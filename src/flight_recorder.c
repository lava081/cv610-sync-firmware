/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include "flight_recorder.h"
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <linux/magic.h>
#include <signal.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/vfs.h>
#include <sys/un.h>
#include <time.h>
#include <ucontext.h>
#include <unistd.h>

static _Atomic(struct flight_header *) active;
static size_t mapped_bytes;
static int event_fd=-1;
static struct sockaddr_un event_address;
static uint64_t current_sequence,current_frame;
static unsigned current_stage;
static unsigned char alternate_stack[65536] __attribute__((aligned(16)));
static struct sigaction default_action;
static const int fatal_signals[]={SIGSEGV,SIGBUS,SIGILL,SIGABRT,SIGFPE};
static struct sigaction old_actions[5];
static stack_t old_stack;
static unsigned installed;
#define LOAD(P) __atomic_load_n((P),__ATOMIC_ACQUIRE)
#define STORE(P,V) __atomic_store_n((P),(V),__ATOMIC_RELAXED)
static uint64_t now_ns(clockid_t id){struct timespec t;if(clock_gettime(id,&t))return 0;return (uint64_t)t.tv_sec*1000000000ULL+(uint64_t)t.tv_nsec;}
static void notify(const char *token,size_t length){if(event_fd>=0){ssize_t ignored=sendto(event_fd,token,length,MSG_DONTWAIT|MSG_NOSIGNAL,(void *)&event_address,sizeof event_address);(void)ignored;}}
const char *flight_stage_name(unsigned stage){
    static const char *const names[]={"NONE","BOOT","MEDIA_INIT","LOOP","VI_ACQUIRE","VI_RELEASE","VENC_QUERY","VENC_ACQUIRE","VENC_RELEASE","RTSP_STEP","RTSP_PUSH","IPC","HEALTH","WATCHDOG","SEQUENCE","MEDIA_CLOSE","APP_EXIT","CLOCK","MPP_QUERY_VI","MPP_QUERY_AE","MPP_QUERY_WB"};
    return stage<sizeof names/sizeof names[0]?names[stage]:"UNKNOWN";
}
void flight_context(uint64_t sequence,uint64_t frame){if(active){STORE(&current_sequence,sequence);STORE(&current_frame,frame);}}
void flight_record(unsigned stage,unsigned kind,int error){
    int saved=errno;struct flight_header *header=active;if(!header)return;
    if(kind==FR_ENTER)STORE(&current_stage,stage);
    uint64_t serial=__atomic_add_fetch(&header->next_serial,1,__ATOMIC_RELAXED);
    struct flight_entry *entries=(void *)(header+1),*entry=&entries[(serial-1)%header->capacity];
    __atomic_store_n(&entry->commit,serial*2+1,__ATOMIC_SEQ_CST);
    STORE(&entry->serial,serial);STORE(&entry->mono_ns,now_ns(CLOCK_MONOTONIC));STORE(&entry->raw_ns,now_ns(CLOCK_MONOTONIC_RAW));
    STORE(&entry->frame_seq,LOAD(&current_sequence));STORE(&entry->last_frame_mono_ns,LOAD(&current_frame));
    STORE(&entry->pid,header->pid);STORE(&entry->stage,stage);STORE(&entry->kind,kind);STORE(&entry->error,error);
    STORE(&entry->aux,LOAD(&current_stage));STORE(&entry->signal,kind==FR_STOP?(unsigned)error:0);
    __atomic_store_n(&entry->commit,serial*2,__ATOMIC_RELEASE);
    uint64_t previous=LOAD(&header->published);
    while(previous<serial&&!__atomic_compare_exchange_n(&header->published,&previous,serial,0,__ATOMIC_RELEASE,__ATOMIC_RELAXED)){}
    if(kind==FR_ERROR)notify("ERROR",5);
    else if(kind==FR_EXIT_NORMAL||kind==FR_EXIT_FAILURE)notify("EXIT",4);
    errno=saved;
}
void flight_health(uint64_t capture_drops,uint64_t encode_drops,int watchdog_active){
    int saved=errno;struct flight_header *header=active;if(!header)return;
    unsigned generation=LOAD(&header->summary_commit);__atomic_store_n(&header->summary_commit,generation+1,__ATOMIC_SEQ_CST);
    STORE(&header->heartbeat_mono_ns,now_ns(CLOCK_MONOTONIC));STORE(&header->heartbeat_raw_ns,now_ns(CLOCK_MONOTONIC_RAW));
    STORE(&header->capture_drops,capture_drops);STORE(&header->encode_drops,encode_drops);STORE(&header->watchdog_active,watchdog_active!=0);
    __atomic_store_n(&header->summary_commit,generation+2,__ATOMIC_RELEASE);errno=saved;
}
void flight_watchdog_result(int result){int saved=errno;if(active&&!result)STORE(&active->last_watchdog_feed_mono_ns,now_ns(CLOCK_MONOTONIC));errno=saved;}
void flight_note_signal(int signal){flight_record(LOAD(&current_stage),FR_STOP,signal);}
static void fatal_signal(int signal,siginfo_t *info,void *context){
    struct flight_header *header=active;
    if(header){
        struct flight_fatal *fatal=(void *)((unsigned char *)(header+1)+(size_t)header->capacity*sizeof(struct flight_entry));
        __atomic_store_n(&fatal->commit,1,__ATOMIC_SEQ_CST);
        STORE(&fatal->mono_ns,now_ns(CLOCK_MONOTONIC));STORE(&fatal->raw_ns,now_ns(CLOCK_MONOTONIC_RAW));
        STORE(&fatal->frame_seq,LOAD(&current_sequence));STORE(&fatal->last_frame_mono_ns,LOAD(&current_frame));
        STORE(&fatal->signal,signal);STORE(&fatal->signal_code,info?info->si_code:0);STORE(&fatal->pid,header->pid);STORE(&fatal->last_stage,LOAD(&current_stage));
        uint64_t pc=0,lr=0,sp=0,address=0;
        if(info&&(signal==SIGSEGV||signal==SIGBUS||signal==SIGILL||signal==SIGFPE))address=(uintptr_t)info->si_addr;
#if defined(__arm__)
        ucontext_t *uc=context;if(uc){pc=uc->uc_mcontext.arm_pc;lr=uc->uc_mcontext.arm_lr;sp=uc->uc_mcontext.arm_sp;}
#elif defined(__x86_64__)
        ucontext_t *uc=context;if(uc){pc=uc->uc_mcontext.gregs[REG_RIP];sp=uc->uc_mcontext.gregs[REG_RSP];}
#else
        (void)context;
#endif
        STORE(&fatal->pc,pc);STORE(&fatal->lr,lr);STORE(&fatal->sp,sp);STORE(&fatal->address,address);
        __atomic_store_n(&fatal->commit,2,__ATOMIC_RELEASE);notify("FATAL",5);
    }
    /* Retain the original fatal signal/core semantics. No malloc, locks, IO
     * formatting, stack walking, flash writes, or synthetic normal exit. */
    sigaction(signal,&default_action,NULL);kill(getpid(),signal);
}
static int options(const char *path,unsigned *enabled,unsigned *capacity){
    *enabled=1;*capacity=FLIGHT_DEFAULT_CAPACITY;
    FILE *file=fopen(path,"r");if(!file)return errno==ENOENT?0:-1;
    char line[512];unsigned seen=0;
    while(fgets(line,sizeof line,file)){
        if(!strchr(line,'\n')&&!feof(file)){fclose(file);return -1;}
        char *start=line;while(*start==' '||*start=='\t')start++;
        if(*start=='#'||*start=='\n'||!*start)continue;
        char *equal=strchr(start,'=');if(!equal){fclose(file);return -1;}*equal++=0;
        size_t length=strlen(start);while(length&&(start[length-1]==' '||start[length-1]=='\t'))start[--length]=0;
        if(strncmp(start,"flight_",7))continue;
        unsigned bit=!strcmp(start,"flight_enabled")?1:!strcmp(start,"flight_capacity")?2:0;
        if(!bit||(seen&bit)){fclose(file);return -1;}seen|=bit;
        char *end;errno=0;unsigned long value=strtoul(equal,&end,10);while(*end==' '||*end=='\t'||*end=='\r'||*end=='\n')end++;
        if(errno||end==equal||*end||(bit==1&&value>1)||(bit==2&&(value<64||value>FLIGHT_MAX_CAPACITY))){fclose(file);return -1;}
        if(bit==1)*enabled=(unsigned)value;else *capacity=(unsigned)value;
    }
    int failed=ferror(file);fclose(file);return failed?-1:0;
}
int flight_open(const char *path,const char *config,const char *boot_id){
    unsigned enabled,capacity;if(active){errno=EALREADY;return -1;}
    if(options(config,&enabled,&capacity)){errno=EINVAL;return -1;}
    if(!enabled){unlink(path);return 0;}
    char temporary[512];if(snprintf(temporary,sizeof temporary,"%s.tmp-%ld",path,(long)getpid())>=(int)sizeof temporary){errno=ENAMETOOLONG;return -1;}
    size_t length=sizeof(struct flight_header)+(size_t)capacity*sizeof(struct flight_entry)+sizeof(struct flight_fatal);
    int fd=open(temporary,O_CREAT|O_EXCL|O_RDWR|O_CLOEXEC|O_NOFOLLOW,0600);if(fd<0)return -1;
    struct statfs filesystem;
    if(fstatfs(fd,&filesystem)||(filesystem.f_type!=TMPFS_MAGIC&&filesystem.f_type!=RAMFS_MAGIC)){
        close(fd);unlink(temporary);errno=ENOTSUP;return -1;
    }
    if(ftruncate(fd,(off_t)length)){int saved=errno;close(fd);unlink(temporary);errno=saved;return -1;}
    struct flight_header *header=mmap(NULL,length,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);close(fd);
    if(header==MAP_FAILED){unlink(temporary);return -1;}
    memset(header,0,length);memcpy(header->magic,"CAMFR001",8);header->version=FLIGHT_VERSION;header->header_bytes=sizeof *header;
    header->record_bytes=sizeof(struct flight_entry);header->capacity=capacity;header->pid=(uint32_t)getpid();
    snprintf(header->boot_id,sizeof header->boot_id,"%s",boot_id);header->created_mono_ns=now_ns(CLOCK_MONOTONIC);header->created_raw_ns=now_ns(CLOCK_MONOTONIC_RAW);
    if(rename(temporary,path)){int saved=errno;munmap(header,length);unlink(temporary);errno=saved;return -1;}
    memset(&event_address,0,sizeof event_address);event_address.sun_family=AF_UNIX;
    const char *slash=strrchr(path,'/');size_t directory=slash?(size_t)(slash-path):0;
    if(directory+sizeof "/diagnostics.event"<sizeof event_address.sun_path){memcpy(event_address.sun_path,path,directory);strcpy(event_address.sun_path+directory,"/diagnostics.event");event_fd=socket(AF_UNIX,SOCK_DGRAM|SOCK_NONBLOCK|SOCK_CLOEXEC,0);}
    active=header;mapped_bytes=length;STORE(&current_sequence,0);STORE(&current_frame,0);STORE(&current_stage,FR_BOOT);
    memset(alternate_stack,0,sizeof alternate_stack);stack_t stack={.ss_sp=alternate_stack,.ss_size=sizeof alternate_stack};
    memset(&default_action,0,sizeof default_action);default_action.sa_handler=SIG_DFL;sigemptyset(&default_action.sa_mask);
    if(!sigaltstack(&stack,&old_stack)){
        struct sigaction action={.sa_sigaction=fatal_signal,.sa_flags=SA_SIGINFO|SA_ONSTACK};sigfillset(&action.sa_mask);
        for(unsigned i=0;i<sizeof fatal_signals/sizeof fatal_signals[0];i++)if(!sigaction(fatal_signals[i],&action,&old_actions[i]))installed|=1U<<i;
    }
    flight_record(FR_BOOT,FR_ENTER,0);return 0;
}
void flight_close(void){
    for(unsigned i=0;i<sizeof fatal_signals/sizeof fatal_signals[0];i++)if(installed&(1U<<i))sigaction(fatal_signals[i],&old_actions[i],NULL);
    if(installed)sigaltstack(&old_stack,NULL);installed=0;
    struct flight_header *header=active;active=NULL;if(header){__atomic_store_n(&header->flags,1,__ATOMIC_RELEASE);munmap(header,mapped_bytes);}
    if(event_fd>=0)close(event_fd);event_fd=-1;
}
static int read_entry(const struct flight_entry *source,uint64_t serial,struct flight_entry *entry){
    uint64_t before=LOAD(&source->commit);if(before!=serial*2)return 0;
#define COPY(F) entry->F=LOAD(&source->F)
    COPY(serial);COPY(mono_ns);COPY(raw_ns);COPY(frame_seq);COPY(last_frame_mono_ns);COPY(pid);COPY(stage);COPY(kind);COPY(error);COPY(aux);COPY(signal);
#undef COPY
    __atomic_thread_fence(__ATOMIC_ACQUIRE);
    return LOAD(&source->commit)==before&&entry->serial==serial;
}
static int read_fatal(const struct flight_fatal *source,struct flight_fatal *fatal){
    if(LOAD(&source->commit)!=2)return 0;
#define COPY(F) fatal->F=LOAD(&source->F)
    COPY(mono_ns);COPY(raw_ns);COPY(frame_seq);COPY(last_frame_mono_ns);COPY(pc);COPY(lr);COPY(sp);COPY(address);COPY(signal);COPY(signal_code);COPY(pid);COPY(last_stage);
#undef COPY
    __atomic_thread_fence(__ATOMIC_ACQUIRE);return LOAD(&source->commit)==2;
}
int flight_dump(const char *path,FILE *output,unsigned recent){
    int fd=open(path,O_RDONLY|O_CLOEXEC|O_NOFOLLOW);if(fd<0)return -1;
    struct stat status;if(fstat(fd,&status)||!S_ISREG(status.st_mode)||status.st_size<(off_t)sizeof(struct flight_header)||status.st_size>(off_t)(sizeof(struct flight_header)+FLIGHT_MAX_CAPACITY*sizeof(struct flight_entry)+sizeof(struct flight_fatal))){close(fd);errno=EINVAL;return -1;}
    size_t bytes=(size_t)status.st_size;
    struct flight_header *header=mmap(NULL,bytes,PROT_READ,MAP_SHARED,fd,0);close(fd);if(header==MAP_FAILED)return -1;
    int valid=!memcmp(header->magic,"CAMFR001",8)&&header->version==FLIGHT_VERSION&&header->header_bytes==sizeof *header&&header->record_bytes==sizeof(struct flight_entry)&&header->capacity>=64&&header->capacity<=FLIGHT_MAX_CAPACITY&&bytes==sizeof *header+(size_t)header->capacity*sizeof(struct flight_entry)+sizeof(struct flight_fatal)&&memchr(header->boot_id,0,sizeof header->boot_id);
    for(unsigned i=0;valid&&i<sizeof header->boot_id&&header->boot_id[i];i++){char c=header->boot_id[i];if(!((c>='a'&&c<='z')||(c>='A'&&c<='Z')||(c>='0'&&c<='9')||c=='-'))valid=0;}
    if(!valid){munmap(header,bytes);errno=EINVAL;return -1;}
    uint64_t published=LOAD(&header->published);
    if(published>UINT64_MAX/2){munmap(header,bytes);errno=EINVAL;return -1;}
    int summary_only=recent==UINT_MAX;
    if(summary_only)recent=16;
    if(!recent||recent>header->capacity)recent=header->capacity;
    uint64_t count=summary_only?0:published<recent?published:recent,first=published-count+1;
    struct flight_entry *entries=(void *)(header+1),latest={0};
    for(uint64_t serial=published;serial&&serial+recent>published;serial--)if(read_entry(&entries[(serial-1)%header->capacity],serial,&latest))break;
    unsigned summary_before=LOAD(&header->summary_commit),watchdog_active=LOAD(&header->watchdog_active);
    uint64_t heartbeat_mono=LOAD(&header->heartbeat_mono_ns),heartbeat_raw=LOAD(&header->heartbeat_raw_ns),capture_drops=LOAD(&header->capture_drops),encode_drops=LOAD(&header->encode_drops),watchdog_feed=LOAD(&header->last_watchdog_feed_mono_ns);
    __atomic_thread_fence(__ATOMIC_ACQUIRE);int summary_valid=!(summary_before&1)&&summary_before==LOAD(&header->summary_commit);
    fprintf(output,"{\"schema_version\":1,\"pid\":%u,\"boot_id\":\"%s\",\"capacity\":%u,\"total_records\":%"PRIu64",\"latest_stage\":\"%s\",\"frame_seq\":%"PRIu64",\"last_frame_mono_ns\":%"PRIu64",\"heartbeat_mono_ns\":%"PRIu64",\"heartbeat_raw_ns\":%"PRIu64",\"capture_drops\":%"PRIu64",\"encode_drops\":%"PRIu64",\"watchdog_active\":%s,\"last_watchdog_feed_mono_ns\":%"PRIu64",\"summary_valid\":%s,\"writer_closed\":%s,\"records\":[",header->pid,header->boot_id,header->capacity,published,flight_stage_name(latest.aux),latest.frame_seq,latest.last_frame_mono_ns,heartbeat_mono,heartbeat_raw,capture_drops,encode_drops,watchdog_active?"true":"false",watchdog_feed,summary_valid?"true":"false",LOAD(&header->flags)&1?"true":"false");
    unsigned emitted=0,skipped=0;
    for(uint64_t serial=first;serial<=published&&serial;serial++){
        struct flight_entry entry;if(!read_entry(&entries[(serial-1)%header->capacity],serial,&entry)){skipped++;continue;}
        fprintf(output,"%s{\"serial\":%"PRIu64",\"mono_ns\":%"PRIu64",\"raw_ns\":%"PRIu64",\"frame_seq\":%"PRIu64",\"last_frame_mono_ns\":%"PRIu64",\"stage\":\"%s\",\"kind\":%u,\"error\":%d,\"signal\":%u}",emitted++?",":"",entry.serial,entry.mono_ns,entry.raw_ns,entry.frame_seq,entry.last_frame_mono_ns,flight_stage_name(entry.stage),entry.kind,entry.error,entry.signal);
    }
    struct flight_fatal fatal={0};const struct flight_fatal *source=(void *)((unsigned char *)entries+(size_t)header->capacity*sizeof(struct flight_entry));
    fprintf(output,"],\"skipped_unstable_records\":%u,\"fatal\":",skipped);
    if(read_fatal(source,&fatal))fprintf(output,"{\"signal\":%d,\"si_code\":%d,\"address\":%"PRIu64",\"pc\":%"PRIu64",\"lr\":%"PRIu64",\"sp\":%"PRIu64",\"mono_ns\":%"PRIu64",\"raw_ns\":%"PRIu64",\"frame_seq\":%"PRIu64",\"last_stage\":\"%s\"}",fatal.signal,fatal.signal_code,fatal.address,fatal.pc,fatal.lr,fatal.sp,fatal.mono_ns,fatal.raw_ns,fatal.frame_seq,flight_stage_name(fatal.last_stage));
    else fputs("null",output);
    fputs("}\n",output);int failed=ferror(output);munmap(header,bytes);return failed?-1:0;
}
