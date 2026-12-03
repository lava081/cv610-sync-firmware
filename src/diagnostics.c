/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dirent.h>
#include <errno.h>
#include <elf.h>
#include <stddef.h>
#include "flight_recorder.h"
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/vfs.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

/* Append-only CRC records: 'CDG1', payload length LE32, CRC32 LE32,
 * followed by UTF-8 JSON. Only incomplete/corrupt tails of this boot are
 * truncated; historical raw evidence is retained until bounded rotation. */
#define RECORD_MAX 16384
#define BATCH_MAX 65536
#define SEGMENT_MAX 65536
#define MAX_FILES 512
struct config { int enabled, budget_kib, retained_boots, flush_seconds, sample_seconds, remote_port; char remote_host[64]; };
struct entry { char path[1024], boot[64]; off_t size; unsigned long generation; };
static struct config cfg={1,4096,4,10,1,0,""};
static char storage[512]="/data/diagnostics", runtime[512]="/run/camera", procroot[512]="/proc", boot[64], bootdir[1024];
static char dump_tool[512]="/usr/bin/camera_flight_dump", kmsg_path[512]="/dev/kmsg";
static unsigned char batch[BATCH_MAX];
static size_t pending;
#define IDENTITY_MAX 24576
static unsigned char identity_batch[IDENTITY_MAX];
static size_t identity_size;
static int identity_capture,identity_truncated,last_app_pid;
static int logfile=-1, eventfd=-1, remote=-1, kmsg=-1, pmsg=-1;
static off_t logsize;
static unsigned segment;
static unsigned long generation;
static int persistent_storage;
static volatile sig_atomic_t stopping;
static uint64_t raw_ns(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC_RAW,&t); return (uint64_t)t.tv_sec*1000000000+(uint64_t)t.tv_nsec; }
static uint64_t mono_ns(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC,&t); return (uint64_t)t.tv_sec*1000000000+(uint64_t)t.tv_nsec; }
static void pathcat(char *out,size_t n,const char *a,const char *b) { if(snprintf(out,n,"%s/%s",a,b)>=(int)n) { fputs("E_DIAGNOSTICS_PATH\n",stderr); exit(2); } }
static void signal_stop(int n) { (void)n; stopping=1; }
static int safe_dir(const char *path) { struct stat s; if(mkdir(path,0700)<0&&errno!=EEXIST)return -1; if(lstat(path,&s)<0||!S_ISDIR(s.st_mode))return -1; return 0; }
static int regular(const char *path) { struct stat s; return lstat(path,&s)==0&&S_ISREG(s.st_mode); }
static int id_ok(const char *s) { size_t n=strlen(s); if(n<8||n>40)return 0; for(size_t i=0;i<n;i++)if(!((s[i]>='a'&&s[i]<='f')||(s[i]>='0'&&s[i]<='9')||s[i]=='-'))return 0; return 1; }
static uint32_t crc32_data(const unsigned char *p,size_t n) { uint32_t c=~0U; while(n--){c^=*p++;for(int i=0;i<8;i++)c=(c>>1)^(0xedb88320U&-(c&1U));}return ~c; }
static uint32_t get32(const unsigned char *p) { return (uint32_t)p[0]|((uint32_t)p[1]<<8)|((uint32_t)p[2]<<16)|((uint32_t)p[3]<<24); }
static void put32(unsigned char *p,uint32_t v) { for(int i=0;i<4;i++)p[i]=(unsigned char)(v>>(8*i)); }
static int writeall(int fd,const void *buf,size_t n) { const char *p=buf; while(n){ssize_t r=write(fd,p,n);if(r<0&&errno==EINTR)continue;if(r<=0)return -1;p+=r;n-=(size_t)r;}return 0; }
static ssize_t readall(int fd,void *buf,size_t n) { size_t have=0;while(have<n){ssize_t r=read(fd,(char*)buf+have,n-have);if(r<0&&errno==EINTR)continue;if(r<0)return -1;if(!r)break;have+=(size_t)r;}return (ssize_t)have; }
static void quote(char *out,size_t n,const char *s) { size_t j=0;if(n<3)return;out[j++]='"';for(size_t i=0;s[i]&&j+7<n;i++){unsigned char c=(unsigned char)s[i];if(c=='"'||c=='\\'){out[j++]='\\';out[j++]=(char)c;}else if(c<32||c>126){int z=snprintf(out+j,n-j,"\\u%04x",c);j+=(size_t)z;}else out[j++]=(char)c;}out[j++]='"';out[j]=0; }
static int load_config(const char *path) {
    int configfd=open(path,O_RDONLY|O_CLOEXEC|O_NOFOLLOW);if(configfd<0)return errno==ENOENT?0:-1;struct stat metadata;if(fstat(configfd,&metadata)||!S_ISREG(metadata.st_mode)||metadata.st_size>16384){close(configfd);return -1;}FILE *f=fdopen(configfd,"r");if(!f){close(configfd);return -1;}
    char line[256];unsigned seen=0;int flight_enabled=1,flight_capacity=256;
    while(fgets(line,sizeof(line),f)){
        char *end=strchr(line,'\n');if(end)*end=0;else if(!feof(f)){fclose(f);return -1;}
        if(!line[0]||line[0]=='#')continue;
        char *eq=strchr(line,'=');if(!eq){fclose(f);return -1;}*eq++=0;
        const char *keys[]={"enabled","budget_kib","retained_boots","flush_seconds","sample_seconds","remote_host","remote_port","flight_enabled","flight_capacity"};
        int which=-1;for(int i=0;i<9;i++)if(!strcmp(line,keys[i]))which=i;
        if(which<0||(seen&(1U<<which))){fclose(f);return -1;}seen|=1U<<which;
        if(which==5){if(strlen(eq)>=sizeof(cfg.remote_host)){fclose(f);return -1;}strcpy(cfg.remote_host,eq);continue;}
        char *tail;errno=0;long v=strtol(eq,&tail,10);if(errno||!*eq||*tail||v<0||v>65535){fclose(f);return -1;}
        int *fields[]={&cfg.enabled,&cfg.budget_kib,&cfg.retained_boots,&cfg.flush_seconds,&cfg.sample_seconds,NULL,&cfg.remote_port,&flight_enabled,&flight_capacity};
        *fields[which]=(int)v;
    }
    int failed=ferror(f);fclose(f);
    struct in_addr ip;
    if(failed||flight_enabled>1||flight_capacity<64||flight_capacity>4096||cfg.enabled>1||cfg.budget_kib<256||cfg.budget_kib>4096||cfg.retained_boots<2||cfg.retained_boots>16||cfg.flush_seconds<1||cfg.flush_seconds>60||cfg.sample_seconds<1||cfg.sample_seconds>10||(cfg.remote_host[0]&&(!cfg.remote_port||inet_pton(AF_INET,cfg.remote_host,&ip)!=1)))return -1;
    return 0;
}
static int entry_cmp(const void *aa,const void *bb) { const struct entry *a=aa,*b=bb;if(a->generation!=b->generation)return a->generation<b->generation?-1:1;return strcmp(a->path,b->path); }
static int scan(struct entry *entries,int cap) {
    DIR *d=opendir(storage);if(!d)return 0;struct dirent *e;int count=0;
    while((e=readdir(d))&&count<cap){if(!id_ok(e->d_name))continue;char dir[1024];pathcat(dir,sizeof(dir),storage,e->d_name);struct stat st;if(lstat(dir,&st)||!S_ISDIR(st.st_mode))continue;
        char sequence_path[1024];pathcat(sequence_path,sizeof(sequence_path),dir,"generation");unsigned long order=0;FILE *sequence=fopen(sequence_path,"r");if(sequence){if(fscanf(sequence,"%lu",&order)!=1)order=0;fclose(sequence);}
        DIR *bd=opendir(dir);if(!bd)continue;char stale[1024];pathcat(stale,sizeof(stale),dir,"process.tmp");if(regular(stale))unlink(stale);struct dirent *be;
        while((be=readdir(bd))&&count<cap){int process_file=!strcmp(be->d_name,"process.log")||!strcmp(be->d_name,"process.previous.log");if(!process_file){if(strlen(be->d_name)!=10||strcmp(be->d_name+6,".log"))continue;int valid=1;for(int i=0;i<6;i++)if(be->d_name[i]<'0'||be->d_name[i]>'9')valid=0;if(!valid)continue;}
            struct entry *r=&entries[count];pathcat(r->path,sizeof(r->path),dir,be->d_name);if(lstat(r->path,&st)||!S_ISREG(st.st_mode))continue;
            snprintf(r->boot,sizeof(r->boot),"%.40s",e->d_name);r->size=st.st_size;r->generation=order;count++;
        }closedir(bd);
    }closedir(d);qsort(entries,(size_t)count,sizeof(*entries),entry_cmp);return count;
}
static void prune(size_t extra) {
    struct entry *entries=calloc(MAX_FILES,sizeof(*entries));if(!entries)return;
    int n=scan(entries,MAX_FILES);off_t total=(off_t)extra;for(int i=0;i<n;i++)total+=entries[i].size;
    /* Persisted boot generation establishes retention order without trusting UTC.
     * Prefer the latest record of the latest observed unclean boot. */
    char protected_path[1024]="",protected_boot[64]="";
    for(int i=n-1;i>=0;i--){if(!strcmp(entries[i].boot,boot)||strstr(entries[i].path,"/process."))continue;char mark[1024],dir[1024];pathcat(dir,sizeof(dir),storage,entries[i].boot);pathcat(mark,sizeof(mark),dir,"planned-shutdown");if(!regular(mark)&&entries[i].size<=SEGMENT_MAX){strcpy(protected_path,entries[i].path);strcpy(protected_boot,entries[i].boot);break;}}
    int boot_count=0;char boots[16][64];strcpy(boots[boot_count++],boot);if(protected_boot[0]&&strcmp(protected_boot,boot))strcpy(boots[boot_count++],protected_boot);
    for(int i=n-1;i>=0;i--){int found=0;for(int j=0;j<boot_count;j++)if(!strcmp(boots[j],entries[i].boot))found=1;if(!found&&boot_count<cfg.retained_boots)strcpy(boots[boot_count++],entries[i].boot);}
    for(int i=0;i<n;i++){
        int keep=0;for(int j=0;j<boot_count;j++)if(!strcmp(boots[j],entries[i].boot))keep=1;
        if(!strcmp(entries[i].path,protected_path))continue;
        if(strstr(entries[i].path,"/process.")&&entries[i].size<=IDENTITY_MAX&&(!strcmp(entries[i].boot,boot)||!strcmp(entries[i].boot,protected_boot)))continue;
        char current[1024],name[32];snprintf(name,sizeof(name),"%06u.log",segment);pathcat(current,sizeof(current),bootdir,name);
        if(!strcmp(entries[i].path,current))continue;
        if(!keep||total>(off_t)cfg.budget_kib*1024-8192){if(unlink(entries[i].path)==0)total-=entries[i].size;}
    }
    /* Remove empty historical boot directories and their small shutdown markers. */
    DIR *d=opendir(storage);if(d){struct dirent *e;while((e=readdir(d))){if(!id_ok(e->d_name)||!strcmp(e->d_name,boot))continue;char dir[1024];pathcat(dir,sizeof(dir),storage,e->d_name);DIR *bd=opendir(dir);if(!bd)continue;int logs=0;struct dirent *be;while((be=readdir(bd)))if(strstr(be->d_name,".log"))logs++;closedir(bd);if(!logs){char mark[1024];pathcat(mark,sizeof(mark),dir,"planned-shutdown");unlink(mark);pathcat(mark,sizeof(mark),dir,"generation");unlink(mark);rmdir(dir);}}closedir(d);}
    free(entries);
}
static off_t validate_log(int fd,int output) {
    unsigned char header[12],payload[RECORD_MAX];off_t good=0;if(lseek(fd,0,SEEK_SET)<0)return -1;
    for(;;){ssize_t n=readall(fd,header,12);if(!n)break;if(n!=12||memcmp(header,"CDG1",4))break;uint32_t size=get32(header+4);if(!size||size>=RECORD_MAX||readall(fd,payload,size)!=(ssize_t)size||get32(header+8)!=crc32_data(payload,size))break;
        if(output){if(writeall(STDOUT_FILENO,payload,size)<0||writeall(STDOUT_FILENO,"\n",1)<0)return -1;}good+=12+size;
    }return good;
}
static int open_segment(void) {
    char name[32],path[1024];snprintf(name,sizeof(name),"%06u.log",segment);pathcat(path,sizeof(path),bootdir,name);
    int fd=open(path,O_RDWR|O_CREAT|O_CLOEXEC|O_NOFOLLOW,0600);if(fd<0)return -1;
    off_t good=validate_log(fd,0);if(good<0||ftruncate(fd,good)<0||lseek(fd,good,SEEK_SET)<0){close(fd);return -1;}
    logfile=fd;logsize=good;return 0;
}
static void runtime_status(int ok) {
    char path[1024],data[512];pathcat(path,sizeof(path),runtime,"diagnostics.status");
    int n=snprintf(data,sizeof(data),"{\"schema_version\":1,\"boot_id\":\"%s\",\"raw_ns\":%llu,\"last_flush_ok\":%s,\"persistent_filesystem\":%s,\"pending_bytes\":%zu}\n",boot,(unsigned long long)raw_ns(),ok?"true":"false",persistent_storage?"true":"false",pending);
    if(n>0){int fd=open(path,O_WRONLY|O_CREAT|O_TRUNC|O_CLOEXEC|O_NOFOLLOW,0600);if(fd>=0){int written=writeall(fd,data,(size_t)n);(void)written;close(fd);}}
}
static int flush_batch(void) {
    if(!pending)return 0;
    if(safe_dir(storage)||safe_dir(bootdir)){runtime_status(0);return -1;}
    if(logfile<0&&open_segment()){runtime_status(0);return -1;}
    if(logsize+(off_t)pending>SEGMENT_MAX){close(logfile);logfile=-1;segment++;if(segment>999999)return -1;if(open_segment())return -1;}
    prune(pending);
    off_t before=logsize;
    if(writeall(logfile,batch,pending)<0||fdatasync(logfile)<0){int truncated=ftruncate(logfile,before);(void)truncated;close(logfile);logfile=-1;runtime_status(0);return -1;}
    logsize+=(off_t)pending;pending=0;
    int dirfd=open(bootdir,O_RDONLY|O_DIRECTORY|O_CLOEXEC);int synced=dirfd>=0?fsync(dirfd):-1;if(dirfd>=0)close(dirfd);runtime_status(!synced);return synced? -1:0;
}
static void record(const char *kind,const char *data,int immediate) {
    char payload[RECORD_MAX];int n=snprintf(payload,sizeof(payload),"{\"boot_id\":\"%s\",\"raw_ns\":%llu,\"kind\":\"%s\",\"data\":%s}",boot,(unsigned long long)raw_ns(),kind,data);
    if(n<=0||n>=(int)sizeof(payload))return;
    size_t size=(size_t)n+12;if(identity_capture){if(identity_size+size>sizeof(identity_batch)){identity_truncated=1;return;}memcpy(identity_batch+identity_size,"CDG1",4);put32(identity_batch+identity_size+4,(uint32_t)n);put32(identity_batch+identity_size+8,crc32_data((unsigned char*)payload,(size_t)n));memcpy(identity_batch+identity_size+12,payload,(size_t)n);identity_size+=size;return;}if(pending+size>sizeof(batch)){if(flush_batch())pending=0;}
    memcpy(batch+pending,"CDG1",4);put32(batch+pending+4,(uint32_t)n);put32(batch+pending+8,crc32_data((unsigned char*)payload,(size_t)n));memcpy(batch+pending+12,payload,(size_t)n);pending+=size;
    if(remote>=0)(void)send(remote,payload,(size_t)n,MSG_DONTWAIT|MSG_NOSIGNAL);
    if(immediate&&flush_batch())fputs("W_DIAGNOSTICS_STORAGE: records retained only in bounded RAM\n",stderr);
}
static int atomic_text(const char *path,const char *text) {
    char tmp[1100];if(snprintf(tmp,sizeof(tmp),"%s.tmp.%ld",path,(long)getpid())>=(int)sizeof(tmp))return -1;
    int fd=open(tmp,O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW,0600);if(fd<0)return -1;int ok=writeall(fd,text,strlen(text));if(!ok)ok=fdatasync(fd);close(fd);if(!ok)ok=rename(tmp,path);if(ok)unlink(tmp);
    char dir[1100];snprintf(dir,sizeof(dir),"%s",path);char *slash=strrchr(dir,'/');if(slash){*slash=0;fd=open(dir,O_RDONLY|O_DIRECTORY|O_CLOEXEC);if(fd>=0){if(fsync(fd))ok=-1;close(fd);}}return ok;
}
static void elf_build_id(const char *path,char *out,size_t capacity) {
    out[0]=0;int fd=open(path,O_RDONLY|O_CLOEXEC);if(fd<0)return;unsigned char header[64];
    if(pread(fd,header,sizeof(header),0)!=(ssize_t)sizeof(header)||memcmp(header,ELFMAG,SELFMAG)||header[EI_DATA]!=ELFDATA2LSB){close(fd);return;}
    uint64_t phoff=0;unsigned phnum=0,phsize=0;int is64=header[EI_CLASS]==ELFCLASS64;
    if(is64){Elf64_Ehdr eh;memcpy(&eh,header,sizeof(eh));phoff=eh.e_phoff;phnum=eh.e_phnum;phsize=eh.e_phentsize;if(phsize!=sizeof(Elf64_Phdr))phnum=0;}
    else if(header[EI_CLASS]==ELFCLASS32){Elf32_Ehdr eh;memcpy(&eh,header,sizeof(eh));phoff=eh.e_phoff;phnum=eh.e_phnum;phsize=eh.e_phentsize;if(phsize!=sizeof(Elf32_Phdr))phnum=0;}
    if(phnum>64)phnum=64;
    for(unsigned i=0;i<phnum&&!out[0];i++){
        unsigned char ph[sizeof(Elf64_Phdr)];if(pread(fd,ph,phsize,(off_t)(phoff+(uint64_t)i*phsize))!=(ssize_t)phsize)break;uint64_t offset=0,bytes=0;unsigned type;
        if(is64){Elf64_Phdr p;memcpy(&p,ph,sizeof(p));type=p.p_type;offset=p.p_offset;bytes=p.p_filesz;}else{Elf32_Phdr p;memcpy(&p,ph,sizeof(p));type=p.p_type;offset=p.p_offset;bytes=p.p_filesz;}
        if(type!=PT_NOTE||bytes>4096||bytes<12)continue;unsigned char notes[4096];if(pread(fd,notes,(size_t)bytes,(off_t)offset)!=(ssize_t)bytes)continue;
        size_t at=0;while(at+12<=bytes){uint32_t names=get32(notes+at),desc=get32(notes+at+4),kind=get32(notes+at+8);at+=12;uint64_t name_pad=((uint64_t)names+3)&~3ULL,desc_pad=((uint64_t)desc+3)&~3ULL;if(name_pad+desc_pad>bytes-at)break;
            if(kind==NT_GNU_BUILD_ID&&names==4&&!memcmp(notes+at,"GNU",4)&&desc>0&&desc<64&&(size_t)desc*2+1<capacity){static const char hex[]="0123456789abcdef";for(uint32_t j=0;j<desc;j++){unsigned char v=notes[at+(size_t)name_pad+j];out[j*2]=hex[v>>4];out[j*2+1]=hex[v&15];}out[desc*2]=0;break;}at+=(size_t)(name_pad+desc_pad);
        }
    }close(fd);
}
static void process_file_identity(int pid,const char *path,const char *label) {
    struct stat st;char quoted[2200],id[160],data[3000];quote(quoted,sizeof(quoted),label);
    if(stat(path,&st)||!S_ISREG(st.st_mode)){snprintf(data,sizeof(data),"{\"pid\":%d,\"path\":%s,\"available\":false}",pid,quoted);record("APP_FILE",data,0);return;}
    elf_build_id(path,id,sizeof(id));snprintf(data,sizeof(data),"{\"pid\":%d,\"path\":%s,\"device\":%llu,\"inode\":%llu,\"size\":%llu,\"stat_mtime\":%lld,\"gnu_build_id\":\"%s\",\"sha256_available\":false,\"stat_identity_cryptographic\":false}",pid,quoted,(unsigned long long)st.st_dev,(unsigned long long)st.st_ino,(unsigned long long)st.st_size,(long long)st.st_mtime,id);record("APP_FILE",data,0);
}
static void process_snapshot(int pid) {
    if(pid<=0||pid>4194304||pid==last_app_pid)return;last_app_pid=pid;identity_capture=1;identity_size=0;identity_truncated=0;
    char relative[80],path[1024],line[4096],text[8200],data[8500],exe[1024];snprintf(relative,sizeof(relative),"%d/exe",pid);pathcat(path,sizeof(path),procroot,relative);ssize_t n=readlink(path,exe,sizeof(exe)-1);if(n>0){exe[n]=0;process_file_identity(pid,path,exe);}
    snprintf(relative,sizeof(relative),"%d/maps",pid);pathcat(path,sizeof(path),procroot,relative);FILE *maps=fopen(path,"r");unsigned lines=0,total=0,files=0;char seen[16][512];
    if(maps){while(fgets(line,sizeof(line),maps)&&lines<128&&total<32768&&identity_size<IDENTITY_MAX-4096){size_t length=strlen(line);total+=(unsigned)length;lines++;line[strcspn(line,"\r\n")]=0;quote(text,sizeof(text),line);snprintf(data,sizeof(data),"{\"pid\":%d,\"line\":%s}",pid,text);record("APP_MAP",data,0);
            unsigned long long low,high,offset,inode;unsigned major,minor;char perms[5];int pos=0;if(sscanf(line,"%llx-%llx %4s %llx %x:%x %llu %n",&low,&high,perms,&offset,&major,&minor,&inode,&pos)!=7||pos<=0||!strchr(perms,'x'))continue;const char *name=line+pos;if(*name!='/'||strlen(name)>=sizeof(seen[0]))continue;int duplicate=0;for(unsigned i=0;i<files;i++)if(!strcmp(seen[i],name))duplicate=1;if(duplicate||files>=16)continue;strcpy(seen[files++],name);
            char target[1600];snprintf(relative,sizeof(relative),"%d/root",pid);pathcat(path,sizeof(path),procroot,relative);if(snprintf(target,sizeof(target),"%s%s",path,name)<(int)sizeof(target))process_file_identity(pid,target,name);
        }if(!feof(maps))identity_truncated=1;fclose(maps);}
    snprintf(data,sizeof(data),"{\"pid\":%d,\"maps_available\":%s,\"lines\":%u,\"executable_files\":%u,\"truncated\":%s,\"limit_bytes\":%d}",pid,maps?"true":"false",lines,files,identity_truncated?"true":"false",IDENTITY_MAX);record("APP_MAP_END",data,0);identity_capture=0;
    if(!identity_size||safe_dir(storage)||safe_dir(bootdir))return;prune(identity_size);
    char temporary[1100],destination[1100],previous[1100];pathcat(destination,sizeof(destination),bootdir,"process.log");pathcat(previous,sizeof(previous),bootdir,"process.previous.log");pathcat(temporary,sizeof(temporary),bootdir,"process.tmp");int fd=open(temporary,O_WRONLY|O_CREAT|O_TRUNC|O_NOFOLLOW|O_CLOEXEC,0600);if(fd<0)return;int ok=writeall(fd,identity_batch,identity_size);if(!ok)ok=fdatasync(fd);close(fd);if(!ok&&regular(destination)){if(rename(destination,previous))ok=-1;}if(!ok)ok=rename(temporary,destination);if(ok)unlink(temporary);fd=open(bootdir,O_RDONLY|O_DIRECTORY|O_CLOEXEC);if(fd>=0){int synced=fsync(fd);(void)synced;close(fd);}
}
static void rescue_owner(char *out,size_t size) {
    snprintf(out,size,"UNKNOWN");char path[1024];pathcat(path,sizeof(path),procroot,"1/root/run/rescue/watchdog.sock");
    struct sockaddr_un addr={.sun_family=AF_UNIX};if(strlen(path)>=sizeof(addr.sun_path))return;strcpy(addr.sun_path,path);
    int fd=socket(AF_UNIX,SOCK_SEQPACKET|SOCK_NONBLOCK|SOCK_CLOEXEC,0);if(fd<0)return;
    if(connect(fd,(struct sockaddr*)&addr,sizeof(addr))<0){close(fd);return;}struct ucred peer;socklen_t len=sizeof(peer);
    if(getsockopt(fd,SOL_SOCKET,SO_PEERCRED,&peer,&len)||peer.uid!=0){close(fd);return;}
    if(send(fd,"STATUS",6,MSG_DONTWAIT|MSG_NOSIGNAL)==6){struct pollfd poller={fd,POLLIN,0};if(poll(&poller,1,20)>0){char result[32];ssize_t n=recv(fd,result,sizeof(result)-1,MSG_DONTWAIT);if(n>0){result[n]=0;if(!strcmp(result,"RESCUE")||!strcmp(result,"APP")||!strcmp(result,"APP_LOST")||!strcmp(result,"HANDOFF")||!strcmp(result,"WAIT"))snprintf(out,size,"%s",result);}}}close(fd);
}
static void snapshot(int full) {
    char path[1024],line[256],data[1024];long avail=-1,free_kb=-1,oom=-1;
    pathcat(path,sizeof(path),procroot,"meminfo");FILE *f=fopen(path,"r");if(f){while(fgets(line,sizeof(line),f)){long value;if(sscanf(line,"MemAvailable: %ld",&value)==1)avail=value;if(sscanf(line,"MemFree: %ld",&value)==1)free_kb=value;}fclose(f);}
    pathcat(path,sizeof(path),procroot,"vmstat");f=fopen(path,"r");if(f){while(fgets(line,sizeof(line),f))if(sscanf(line,"oom_kill %ld",&oom)==1)break;fclose(f);}
    char owner[32];rescue_owner(owner,sizeof(owner));snprintf(data,sizeof(data),"{\"mem_available_kib\":%ld,\"mem_free_kib\":%ld,\"oom_kill\":%ld,\"watchdog_rescue_owner_observation\":\"%s\"}",avail,free_kb,oom,owner);record("SYSTEM",data,0);
    int pipes[2];if(pipe2(pipes,O_CLOEXEC))return;if(fcntl(pipes[0],F_SETFL,O_NONBLOCK)<0){close(pipes[0]);close(pipes[1]);return;}pid_t pid=fork();if(pid==0){dup2(pipes[1],STDOUT_FILENO);close(pipes[0]);close(pipes[1]);int null=open("/dev/null",O_WRONLY);if(null>=0){dup2(null,STDERR_FILENO);close(null);}pathcat(path,sizeof(path),runtime,"flight-recorder.bin");if(full)execl(dump_tool,dump_tool,path,(char*)NULL);else execl(dump_tool,dump_tool,"--summary",path,(char*)NULL);_exit(127);}close(pipes[1]);
    if(pid<0){close(pipes[0]);return;}
    char dump[12000];size_t used=0;uint64_t until=mono_ns()+150000000ULL;int status=0,done=0;
    while(mono_ns()<until){ssize_t n=read(pipes[0],dump+used,sizeof(dump)-1-used);if(n>0)used+=(size_t)n;if(waitpid(pid,&status,WNOHANG)==pid){done=1;while(used<sizeof(dump)-1&&(n=read(pipes[0],dump+used,sizeof(dump)-1-used))>0)used+=(size_t)n;break;}if(used==sizeof(dump)-1)break;struct pollfd pf={pipes[0],POLLIN,0};(void)poll(&pf,1,5);}
    if(!done){kill(pid,SIGKILL);waitpid(pid,&status,0);}close(pipes[0]);dump[used]=0;
    if(done&&WIFEXITED(status)&&WEXITSTATUS(status)==0&&used&&dump[0]=='{'){while(used&&(dump[used-1]=='\n'||dump[used-1]=='\r'))dump[--used]=0;if(used&&dump[used-1]=='}'){record("APP",dump,0);const char *pid_text=strstr(dump,"\"pid\":");if(pid_text){char *end;long app_pid=strtol(pid_text+6,&end,10);if(end!=pid_text+6&&app_pid>0&&app_pid<=4194304){process_snapshot((int)app_pid);snprintf(path,sizeof(path),"%s/%ld",procroot,app_pid);struct stat observed;int present=!stat(path,&observed);int observed_errno=errno;const char *beat=strstr(dump,"\"heartbeat_raw_ns\":");unsigned long long heartbeat=beat?strtoull(beat+19,NULL,10):0;uint64_t now_raw=raw_ns();int age_valid=heartbeat>0&&now_raw>=heartbeat;snprintf(data,sizeof(data),"{\"pid\":%ld,\"proc_pid_present\":%s,\"proc_observation_valid\":%s,\"heartbeat_age_valid\":%s,\"heartbeat_age_ns\":%llu}",app_pid,present?"true":"false",present||observed_errno==ENOENT?"true":"false",age_valid?"true":"false",(unsigned long long)(age_valid?now_raw-heartbeat:0));record("APP_OBSERVATION",data,0);}}}}
    else record("APP_UNAVAILABLE","{\"snapshot_available\":false}",0);
    if(pmsg>=0){int n=snprintf(data,sizeof(data),"camdiag boot=%s RAW=%llu mem=%ld pending=%zu\n",boot,(unsigned long long)raw_ns(),avail,pending);if(n>0){ssize_t written=write(pmsg,data,(size_t)n);(void)written;}}
}
static int sensitive(const char *s) { return strcasestr(s,"password")||strcasestr(s,"passwd")||strcasestr(s,"secret")||strcasestr(s,"credential")||strcasestr(s,"token=")||strcasestr(s,"authorization"); }
/* Fixed bounded suppression state: no record-rate flash amplification under
 * repeated driver/app errors. Counts and the final observed message survive
 * the next ordinary batch flush; fatal/exit have a shorter one-second window. */
struct suppression { uint32_t fingerprint; uint64_t first,last; unsigned repeats; char source[16],label[96]; };
static struct suppression suppressed[16];
static uint64_t immediate_window;static unsigned immediate_count;
static uint64_t suppressed_overflow,kernel_dropped;static char last_kernel_dropped[256];
static int event_policy(const char *source,const char *label,int critical) {
    uint64_t now=mono_ns();uint32_t fingerprint=crc32_data((const unsigned char*)label,strlen(label))^crc32_data((const unsigned char*)source,strlen(source));
    unsigned slot=0;for(unsigned i=0;i<16;i++){if(suppressed[i].first&&suppressed[i].fingerprint==fingerprint){if(now-suppressed[i].first<(critical>0?1000000000ULL:10000000000ULL)){suppressed[i].last=raw_ns();suppressed[i].repeats++;return 0;}slot=i;goto fresh;}if(!suppressed[i].first||suppressed[i].first<suppressed[slot].first)slot=i;}
fresh:
    suppressed_overflow+=suppressed[slot].repeats;memset(&suppressed[slot],0,sizeof(suppressed[slot]));suppressed[slot].fingerprint=fingerprint;suppressed[slot].first=now;suppressed[slot].last=raw_ns();snprintf(suppressed[slot].source,sizeof(suppressed[slot].source),"%.15s",source);snprintf(suppressed[slot].label,sizeof(suppressed[slot].label),"%.95s",label);
    if(critical>0)return 2;if(critical<0)return 1;if(now-immediate_window>=1000000000ULL){immediate_window=now;immediate_count=0;}return immediate_count++<4?2:1;
}
static void suppression_report(void) {
    char data[1400],label[700];for(unsigned i=0;i<16;i++){struct suppression *s=&suppressed[i];if(!s->repeats)continue;quote(label,sizeof(label),s->label);snprintf(data,sizeof(data),"{\"source\":\"%s\",\"fingerprint\":%u,\"repeated_notifications\":%u,\"last_raw_ns\":%llu,\"label_prefix\":%s}",s->source,s->fingerprint,s->repeats,(unsigned long long)s->last,label);record("REPEATED_EVENT",data,0);s->repeats=0;}
    if(suppressed_overflow||kernel_dropped){quote(label,sizeof(label),last_kernel_dropped);snprintf(data,sizeof(data),"{\"evicted_repeat_count\":%llu,\"kernel_records_dropped\":%llu,\"last_kernel_message_prefix\":%s}",(unsigned long long)suppressed_overflow,(unsigned long long)kernel_dropped,label);record("DIAGNOSTICS_SUPPRESSED",data,0);suppressed_overflow=kernel_dropped=0;last_kernel_dropped[0]=0;}
}
static void kernel_records(void) {
    static uint64_t window;static unsigned retained;uint64_t now=mono_ns();if(now-window>=(uint64_t)cfg.flush_seconds*1000000000ULL){window=now;retained=0;}int urgent=0;char buf[4096],text[8200],data[8600];for(int count=0;count<8&&kmsg>=0;count++){ssize_t n=read(kmsg,buf,sizeof(buf)-1);if(n<0){if(errno==EPIPE)record("KERNEL_GAP","{\"overrun\":true}",1);else if(errno!=EAGAIN&&errno!=EINTR){close(kmsg);kmsg=-1;}break;}if(!n){close(kmsg);kmsg=-1;break;}buf[n]=0;char *semi=strchr(buf,';');if(!semi)continue;char *end;long pri=strtol(buf,&end,10);if(end==buf||*end!=','||pri<0||(pri>>3)!=0)continue;
        if(sensitive(semi+1))strcpy(text,"\"[redacted credential-like kernel message]\"");else quote(text,sizeof(text),semi+1);
        int policy=event_policy("KERNEL",text,(pri&7)<=4?0:-1);if(!policy)continue;if(retained>=64){kernel_dropped++;snprintf(last_kernel_dropped,sizeof(last_kernel_dropped),"%.255s",text);continue;}retained++;unsigned long long sequence=0,kernel_us=0;long parsed_pri=0;if(sscanf(buf,"%ld,%llu,%llu,",&parsed_pri,&sequence,&kernel_us)!=3)continue;int used=snprintf(data,sizeof(data),"{\"priority\":%ld,\"kernel_sequence\":%llu,\"kernel_monotonic_us\":%llu,\"message\":%s}",pri,sequence,kernel_us,text);if(used>0&&used<(int)sizeof(data))record("KERNEL",data,0);if((pri&7)<=4&&policy==2)urgent=1;
    }if(urgent)(void)flush_batch();
}
static int setup_socket(void) {
    char path[1024];pathcat(path,sizeof(path),runtime,"diagnostics.event");if(strlen(path)>=sizeof(((struct sockaddr_un*)0)->sun_path))return -1;
    int fd=socket(AF_UNIX,SOCK_DGRAM|SOCK_NONBLOCK|SOCK_CLOEXEC,0);if(fd<0)return -1;
    struct sockaddr_un addr={.sun_family=AF_UNIX};strcpy(addr.sun_path,path);unlink(path);if(bind(fd,(struct sockaddr*)&addr,sizeof(addr))<0){close(fd);return -1;}chmod(path,0600);return fd;
}
static int clean_shutdown(void) {
    suppression_report();record("PLANNED_SHUTDOWN","{\"request_observed\":true,\"reset_cause_proven\":false}",0);
    if(flush_batch()||pending||logfile<0)return -1;char path[1024];pathcat(path,sizeof(path),bootdir,"planned-shutdown");return atomic_text(path,"planned shutdown requested; not proof of reset cause\n");
}
static unsigned event_writer_pid(void) {
    char path[1024];pathcat(path,sizeof(path),runtime,"flight-recorder.bin");int fd=open(path,O_RDONLY|O_CLOEXEC|O_NOFOLLOW);if(fd<0)return 0;unsigned char prefix[32];ssize_t n=read(fd,prefix,sizeof(prefix));close(fd);if(n!=(ssize_t)sizeof(prefix)||memcmp(prefix,"CAMFR001",8)||get32(prefix+8)!=FLIGHT_VERSION)return 0;return get32(prefix+offsetof(struct flight_header,pid));
}
static void events(void) {
    char buf[512],text[1100];struct sockaddr_un from;socklen_t len=sizeof(from);
    for(int i=0;i<16;i++){len=sizeof(from);ssize_t n=recvfrom(eventfd,buf,sizeof(buf)-1,MSG_DONTWAIT,(struct sockaddr*)&from,&len);if(n<0)break;buf[n]=0;
        if(!strcmp(buf,"PLANNED_SHUTDOWN")){int ok=clean_shutdown();if(len>sizeof(sa_family_t))(void)sendto(eventfd,ok?"ERROR":"OK",ok?5:2,MSG_DONTWAIT,(struct sockaddr*)&from,len);continue;}
        /* App events are fixed printable tokens, never arbitrary diagnostics/config. */
        int safe=n>0&&n<128;for(ssize_t j=0;j<n;j++)if(!((buf[j]>='A'&&buf[j]<='Z')||(buf[j]>='0'&&buf[j]<='9')||buf[j]=='_'||buf[j]=='-'))safe=0;
        if(safe&&!strncmp(buf,"APP_START_PID_",14))last_app_pid=0;const char *label=safe?buf:"REDACTED_EVENT";int critical=!strcmp(label,"FATAL")||!strcmp(label,"EXIT");char key[160];snprintf(key,sizeof(key),"%.127s_PID_%u",label,event_writer_pid());int policy=event_policy("EVENT",critical?key:label,critical);if(!policy)continue;quote(text,sizeof(text),label);record("EVENT",text,0);if(policy==2){snapshot(1);(void)flush_batch();}
    }
}
static int event_command(const char *token) {
    size_t size=strlen(token);if(!size||size>=128)return 2;for(size_t i=0;i<size;i++)if(!((token[i]>='A'&&token[i]<='Z')||(token[i]>='0'&&token[i]<='9')||token[i]=='_'||token[i]=='-'))return 2;
    char path[1024];pathcat(path,sizeof(path),runtime,"diagnostics.event");struct sockaddr_un addr={.sun_family=AF_UNIX};if(strlen(path)>=sizeof(addr.sun_path))return 2;strcpy(addr.sun_path,path);
    int fd=socket(AF_UNIX,SOCK_DGRAM|SOCK_NONBLOCK|SOCK_CLOEXEC,0);if(fd<0)return 1;ssize_t n=sendto(fd,token,size,MSG_DONTWAIT|MSG_NOSIGNAL,(struct sockaddr*)&addr,sizeof(addr));close(fd);return n==(ssize_t)size?0:1;
}
static int shutdown_command(void) {
    int fd=socket(AF_UNIX,SOCK_DGRAM|SOCK_CLOEXEC|SOCK_NONBLOCK,0);if(fd<0)return 1;char local[1024],path[1024];snprintf(local,sizeof(local),"%s/diag-client-%ld",runtime,(long)getpid());pathcat(path,sizeof(path),runtime,"diagnostics.event");
    struct sockaddr_un src={.sun_family=AF_UNIX},dst={.sun_family=AF_UNIX};if(strlen(local)>=sizeof(src.sun_path)||strlen(path)>=sizeof(dst.sun_path)){close(fd);return 1;}strcpy(src.sun_path,local);strcpy(dst.sun_path,path);unlink(local);
    int ok=-1;if(!bind(fd,(struct sockaddr*)&src,sizeof(src))&&sendto(fd,"PLANNED_SHUTDOWN",16,0,(struct sockaddr*)&dst,sizeof(dst))==16){struct pollfd p={fd,POLLIN,0};if(poll(&p,1,1500)>0){char reply[16];ssize_t n=recv(fd,reply,sizeof(reply),0);if(n==2&&!memcmp(reply,"OK",2))ok=0;}}
    unlink(local);close(fd);return ok?1:0;
}
static void kernel_identity_record(void) {
    /* The packaged identity carries the FIT SHA even when uname is unchanged.
     * This is rootfs provenance, not a claim to hash the running kernel RAM. */
    int fd=open("/etc/camera/rt-media.identity.json",O_RDONLY|O_CLOEXEC|O_NOFOLLOW);char text[4096],data[2200];ssize_t n=fd>=0?read(fd,text,sizeof(text)-1):-1;if(fd>=0)close(fd);
    if(n>0){text[n]=0;char *key=strstr(text,"\"kernel\"");char *start=key?strchr(key,'{'):NULL,*end=start?strchr(start,'}'):NULL;if(start&&end&&(size_t)(end-start)<1600){end[1]=0;if(strstr(start,"\"sha256\"")){snprintf(data,sizeof(data),"{\"source\":\"/etc/camera/rt-media.identity.json\",\"packaged_kernel_identity\":%s}",start);record("KERNEL_IDENTITY",data,0);return;}}}
    record("KERNEL_IDENTITY","{\"available\":false}",0);
}
static int daemon_main(void) {
    if(!cfg.enabled)return 0;char path[1024];pathcat(path,sizeof(path),procroot,"sys/kernel/random/boot_id");FILE *f=fopen(path,"r");if(!f||!fgets(boot,sizeof(boot),f)){if(f)fclose(f);return 1;}fclose(f);boot[strcspn(boot,"\r\n")]=0;if(!id_ok(boot))return 1;pathcat(bootdir,sizeof(bootdir),storage,boot);
    if(safe_dir(runtime))return 1;
    /* A second recorder must not unlink/replace the running event socket. */
    pathcat(path,sizeof(path),runtime,"diagnostics.lock");int lock=open(path,O_RDWR|O_CREAT|O_CLOEXEC|O_NOFOLLOW,0600);if(lock<0)return 1;struct flock fl={.l_type=F_WRLCK,.l_whence=SEEK_SET};if(fcntl(lock,F_SETLK,&fl)<0){close(lock);return 1;}
    eventfd=setup_socket();if(eventfd<0)return 1;
    struct stat st;if(lstat(kmsg_path,&st)==0&&(S_ISCHR(st.st_mode)||S_ISFIFO(st.st_mode)))kmsg=open(kmsg_path,(S_ISFIFO(st.st_mode)?O_RDWR:O_RDONLY)|O_NONBLOCK|O_CLOEXEC|O_NOFOLLOW);
    if(lstat("/dev/pmsg0",&st)==0&&S_ISCHR(st.st_mode))pmsg=open("/dev/pmsg0",O_WRONLY|O_NONBLOCK|O_CLOEXEC|O_NOFOLLOW);
    if(cfg.remote_host[0]){remote=socket(AF_INET,SOCK_DGRAM|SOCK_NONBLOCK|SOCK_CLOEXEC,0);struct sockaddr_in dst={.sin_family=AF_INET,.sin_port=htons((uint16_t)cfg.remote_port)};inet_pton(AF_INET,cfg.remote_host,&dst.sin_addr);if(remote>=0&&connect(remote,(struct sockaddr*)&dst,sizeof(dst))<0){close(remote);remote=-1;}}
    char previous[64]="",status[128]="unknown";int writable=!safe_dir(storage)&&!safe_dir(bootdir);
    if(writable){
        char seqpath[1024],seqtext[64];pathcat(seqpath,sizeof(seqpath),bootdir,"generation");FILE *seq=fopen(seqpath,"r");if(seq){if(fscanf(seq,"%lu",&generation)!=1)generation=0;fclose(seq);}
        if(!generation){pathcat(seqpath,sizeof(seqpath),storage,"boot-generation");seq=fopen(seqpath,"r");if(seq){if(fscanf(seq,"%lu",&generation)!=1)generation=0;fclose(seq);}if(generation<~0UL)generation++;snprintf(seqtext,sizeof(seqtext),"%lu\n",generation);(void)atomic_text(seqpath,seqtext);pathcat(seqpath,sizeof(seqpath),bootdir,"generation");(void)atomic_text(seqpath,seqtext);}
        struct statfs fs;if(!statfs(storage,&fs)){unsigned long type=(unsigned long)fs.f_type;persistent_storage=type==0x24051905UL||type==0x72b6UL||type==0xef53UL||type==0xf2f52010UL||type==0x58465342UL||type==0x9123683eUL;}
        pathcat(path,sizeof(path),storage,"last-boot");f=fopen(path,"r");if(f){if(fgets(previous,sizeof(previous),f))previous[strcspn(previous,"\r\n")]=0;fclose(f);}
        if(id_ok(previous)){char prior[1024],marker[1024];pathcat(prior,sizeof(prior),storage,previous);pathcat(marker,sizeof(marker),prior,"planned-shutdown");snprintf(status,sizeof(status),"%s",!strcmp(previous,boot)?"same_boot_recorder_restart":regular(marker)?"planned_shutdown_observed":"unclean_cause_unknown");}
        DIR *d=opendir(bootdir);if(d){struct dirent *e;while((e=readdir(d))){unsigned v;char tail;if(sscanf(e->d_name,"%6u.log%c",&v,&tail)==1&&strlen(e->d_name)==10&&v>=segment)segment=v;}closedir(d);}
        (void)atomic_text(path,boot); /* path remains /storage/last-boot */
    }
    char quoted[300];quote(quoted,sizeof(quoted),status);record("BOOT",quoted,1);kernel_identity_record();if(!persistent_storage)record("STORAGE_VOLATILE","{\"survives_reboot_verified\":false}",1);
    signal(SIGTERM,signal_stop);signal(SIGINT,signal_stop);signal(SIGPIPE,SIG_IGN);
    uint64_t next_kernel=0,next_sample=0,next_flush=mono_ns()+(uint64_t)cfg.flush_seconds*1000000000;
    while(!stopping){uint64_t now=mono_ns();if(now>=next_sample){snapshot(0);next_sample=now+(uint64_t)cfg.sample_seconds*1000000000;}
        if(now>=next_kernel){kernel_records();next_kernel=now+100000000ULL;}events();if(now>=next_flush){suppression_report();if(flush_batch())fputs("W_DIAGNOSTICS_STORAGE: persistence unavailable\n",stderr);next_flush=now+(uint64_t)cfg.flush_seconds*1000000000;}
        struct pollfd p[2]={{eventfd,POLLIN,0},{kmsg,0,0}};(void)poll(p,2,100);
    }
    suppression_report();record("RECORDER_STOP","{\"planned_system_shutdown\":false}",1);close(lock);return 0;
}
int main(int argc,char **argv) {
    const char *config="/data/config/diagnostics.conf",*command="run",*decode=NULL,*event_token=NULL;int check_config=0;
    for(int i=1;i<argc;i++){
        if(!strcmp(argv[i],"event")&&i+1<argc){event_token=argv[++i];continue;}
        if(!strcmp(argv[i],"run")||!strcmp(argv[i],"shutdown")){command=argv[i];continue;}
        if(i+1>=argc){fputs("usage: camera_diagnostics [run|shutdown] [--config FILE] [--storage DIR] [--runtime DIR] [--proc DIR] [--dump-tool FILE] [--kmsg FILE] | --decode LOG\n",stderr);return 2;}
        const char *key=argv[i],*value=argv[++i];char *target=NULL;size_t n=0;
        if(!strcmp(key,"--config")){config=value;continue;}if(!strcmp(key,"--check-config")){config=value;check_config=1;continue;}if(!strcmp(key,"--decode")){decode=value;continue;}
        if(!strcmp(key,"--storage")){target=storage;n=sizeof(storage);}if(!strcmp(key,"--runtime")){target=runtime;n=sizeof(runtime);}if(!strcmp(key,"--proc")){target=procroot;n=sizeof(procroot);}if(!strcmp(key,"--dump-tool")){target=dump_tool;n=sizeof(dump_tool);}if(!strcmp(key,"--kmsg")){target=kmsg_path;n=sizeof(kmsg_path);}
        if(!target||strlen(value)>=n){fputs("E_DIAGNOSTICS_ARGUMENT\n",stderr);return 2;}strcpy(target,value);
    }
    if(decode){int fd=open(decode,O_RDONLY|O_CLOEXEC|O_NOFOLLOW);if(fd<0)return 1;off_t valid=validate_log(fd,1);struct stat s;int complete=!fstat(fd,&s)&&valid==s.st_size;close(fd);if(!complete)fputs("W_DIAGNOSTICS_CRC: ignored incomplete/corrupt tail\n",stderr);return complete?0:1;}
    if(event_token)return event_command(event_token);
    if(!strcmp(command,"shutdown"))return shutdown_command();
    if((check_config&&!regular(config))||load_config(config)){fputs("E_DIAGNOSTICS_CONFIG: recorder disabled; media unaffected\n",stderr);return 2;}
    if(check_config)return 0;
    return daemon_main();
}
