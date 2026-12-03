/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <mtd/mtd-user.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <unistd.h>

static void json_string(const char *value){
    putchar('"');for(const unsigned char *p=(const unsigned char *)value;*p;p++){
        if(*p=='"'||*p=='\\'){putchar('\\');putchar(*p);}
        else if(*p<32||*p>=127)printf("\\u%04x",*p);else putchar(*p);
    }putchar('"');
}
static int failure(const char *operation,int error){
    printf("{\"status\":\"error\",\"operation\":");json_string(operation);printf(",\"errno\":%d}\n",error);return 1;
}
static int number(const char *s,uint64_t *out){
    if(!*s)return -1;for(const char *p=s;*p;p++)if(*p<'0'||*p>'9')return -1;
    errno=0;char *end;unsigned long long n=strtoull(s,&end,10);if(errno||*end)return -1;*out=n;return 0;
}
static int sysfs_read(unsigned index,const char *field,char *data,size_t capacity){
    char path[128];snprintf(path,sizeof path,"/sys/class/mtd/mtd%u/%s",index,field);
    int fd=open(path,O_RDONLY|O_CLOEXEC|O_NOFOLLOW);if(fd<0)return -1;size_t used=0;int error=0;
    for(;;){char chunk[128];ssize_t n=read(fd,chunk,sizeof chunk);if(n<0&&errno==EINTR)continue;
        if(n<0){error=errno;break;}if(!n)break;if((size_t)n>=capacity-used){error=EOVERFLOW;break;}
        memcpy(data+used,chunk,(size_t)n);used+=(size_t)n;
    }
    if(close(fd)&&!error)error=errno;if(error){errno=error;return -1;}if(!used){errno=EIO;return -1;}
    if(data[used-1]=='\n')used--;data[used]=0;if(!used||memchr(data,0,used)||strchr(data,'\n')){errno=EINVAL;return -1;}return 0;
}
static int geometry_field(unsigned index,const char *field,uint64_t expected){
    char value[64];uint64_t actual;if(sysfs_read(index,field,value,sizeof value))return -1;
    if(number(value,&actual)||actual!=expected){errno=EINVAL;return -1;}return 0;
}
int main(int argc,char **argv){
    const char *device=NULL,*expected_name=NULL;uint64_t offset=0,length=0;int offset_seen=0,length_seen=0;
    for(int i=1;i<argc;i++){
        if(!strcmp(argv[i],"--scan"))continue;
        if(!strcmp(argv[i],"--name")&&i+1<argc&&!expected_name){expected_name=argv[++i];continue;}
        if(!strcmp(argv[i],"--offset")&&i+1<argc&&!offset_seen){offset_seen=1;if(number(argv[++i],&offset))return failure("arguments",EINVAL);continue;}
        if(!strcmp(argv[i],"--length")&&i+1<argc&&!length_seen){length_seen=1;if(number(argv[++i],&length)||!length)return failure("arguments",EINVAL);continue;}
        if(!device&&argv[i][0]!='/'){return failure("arguments",EINVAL);}
        if(!device){device=argv[i];continue;}return failure("arguments",EINVAL);
    }
    if(!device||strncmp(device,"/dev/mtd",8))return failure("device_path",EINVAL);
    uint64_t index64;if(number(device+8,&index64)||index64>4095)return failure("device_path",EINVAL);
    unsigned index=(unsigned)index64;char canonical[32];snprintf(canonical,sizeof canonical,"/dev/mtd%u",index);
    if(strcmp(device,canonical))return failure("device_path",EINVAL);
    int fd=open(device,O_RDONLY|O_CLOEXEC|O_NOFOLLOW|O_NONBLOCK);if(fd<0)return failure("open_device",errno);
    int result=1,error=0;const char *operation="fstat_device";unsigned char *bad=NULL;struct stat st;
    if(fstat(fd,&st))goto fail;
    if(!S_ISCHR(st.st_mode)||major(st.st_rdev)!=90||minor(st.st_rdev)!=2*index){errno=EINVAL;goto fail;}
    struct mtd_info_user info={0};operation="MEMGETINFO";if(ioctl(fd,MEMGETINFO,&info))goto fail;
    operation="geometry";
    if((info.type!=MTD_NANDFLASH&&info.type!=MTD_MLCNANDFLASH)||!info.size||!info.erasesize||!info.writesize||!info.oobsize||info.size%info.erasesize||info.erasesize%info.writesize){errno=EINVAL;goto fail;}
    char name[128];operation="sysfs_name";if(sysfs_read(index,"name",name,sizeof name))goto fail;
    operation="expected_name";if(expected_name&&strcmp(name,expected_name)){errno=EINVAL;goto fail;}
    operation="sysfs_geometry";if(geometry_field(index,"size",info.size)||geometry_field(index,"erasesize",info.erasesize)||geometry_field(index,"writesize",info.writesize)||geometry_field(index,"oobsize",info.oobsize))goto fail;
    operation="scan_range";
    if(offset>=info.size||offset%info.erasesize){errno=ERANGE;goto fail;}
    if(!length_seen)length=(uint64_t)info.size-offset;
    if(length>(uint64_t)info.size-offset||length%info.erasesize){errno=ERANGE;goto fail;}
    uint64_t count=length/info.erasesize;operation="scan_allocation";
    if(count>65536){errno=EOVERFLOW;goto fail;}bad=calloc((size_t)count,1);if(!bad)goto fail;
    unsigned good=0,bad_count=0;operation="MEMGETBADBLOCK";
    for(uint64_t i=0;i<count;i++){
        int64_t physical=(int64_t)(offset+i*info.erasesize);int rc=ioctl(fd,MEMGETBADBLOCK,&physical);if(rc<0)goto fail;
        bad[i]=rc>0;if(bad[i])bad_count++;else good++;
    }
    operation="close_device";if(close(fd)){fd=-1;goto fail;}fd=-1;
    printf("{\"status\":\"ok\",\"device\":");json_string(device);printf(",\"name\":");json_string(name);
    printf(",\"expected_name_validated\":%s,\"type\":%u,\"size\":%u,\"writesize\":%u,\"erasesize\":%u,\"oobsize\":%u,\"scan_offset\":%"PRIu64",\"scan_length\":%"PRIu64",\"good_blocks\":%u,\"bad_blocks\":%u,\"blocks\":[",expected_name?"true":"false",info.type,info.size,info.writesize,info.erasesize,info.oobsize,offset,length,good,bad_count);
    for(uint64_t i=0;i<count;i++)printf("%s{\"offset\":%"PRIu64",\"bad\":%s}",i?",":"",offset+i*info.erasesize,bad[i]?"true":"false");
    printf("]}\n");result=ferror(stdout)?1:0;free(bad);return result;
fail:
    error=errno;if(fd>=0)close(fd);free(bad);return failure(operation,error?error:EIO);
}
