/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <mtd/mtd-user.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <unistd.h>
#include <stdint.h>
#include <inttypes.h>
#include <limits.h>
static int scenario,scan_calls,opened_device;
static size_t read_at;
static char sysfs_value[256];
enum {NORMAL,BAD_BLOCK,INFO_ERROR,SCAN_ERROR,NOT_CHAR,WRONG_MINOR,NAME_MISMATCH,SYSFS_MISMATCH,EMPTY_NAME,READ_ERROR};
static int fake_open(const char *path,int flags,...){
    assert((flags&O_ACCMODE)==O_RDONLY);assert(flags&O_NOFOLLOW);
    if(!strncmp(path,"/dev/",5)){assert(!strcmp(path,"/dev/mtd2"));opened_device++;return 10;}
    assert(!strncmp(path,"/sys/class/mtd/mtd2/",20));read_at=0;
    const char *field=strrchr(path,'/')+1;
    if(!strcmp(field,"name"))strcpy(sysfs_value,scenario==NAME_MISMATCH?"rootfs\n":scenario==EMPTY_NAME?"":"kernel\n");
    else if(!strcmp(field,"size"))strcpy(sysfs_value,scenario==SYSFS_MISMATCH?"8388608\n":"4194304\n");
    else if(!strcmp(field,"erasesize"))strcpy(sysfs_value,"131072\n");
    else if(!strcmp(field,"writesize"))strcpy(sysfs_value,"2048\n");
    else if(!strcmp(field,"oobsize"))strcpy(sysfs_value,"64\n");else abort();
    return 20;
}
static int fake_close(int fd){assert(fd==10||fd==20);return 0;}
static int fake_fstat(int fd,struct stat *st){assert(fd==10);memset(st,0,sizeof *st);st->st_mode=scenario==NOT_CHAR?S_IFREG:S_IFCHR;st->st_rdev=makedev(90,scenario==WRONG_MINOR?6:4);return 0;}
static ssize_t fake_read(int fd,void *buffer,size_t size){
    assert(fd==20);if(scenario==READ_ERROR){errno=EIO;return -1;}
    size_t n=strlen(sysfs_value)-read_at;if(n>size)n=size;if(n>3)n=3;memcpy(buffer,sysfs_value+read_at,n);read_at+=n;return (ssize_t)n;
}
static int fake_ioctl(int fd,unsigned long request,...){
    assert(fd==10);va_list args;va_start(args,request);void *arg=va_arg(args,void *);va_end(args);
    if(request==MEMGETINFO){if(scenario==INFO_ERROR){errno=EIO;return -1;}struct mtd_info_user *info=arg;memset(info,0,sizeof *info);info->type=MTD_NANDFLASH;info->size=4194304;info->erasesize=131072;info->writesize=2048;info->oobsize=64;return 0;}
    assert(request==MEMGETBADBLOCK);int64_t offset=*(int64_t *)arg;assert(offset>=0&&offset<4194304&&offset%131072==0);scan_calls++;
    if(scenario==SCAN_ERROR&&scan_calls==7){errno=EIO;return -1;}return scenario==BAD_BLOCK&&offset==131072;
}
#define open fake_open
#define close fake_close
#define fstat fake_fstat
#define read fake_read
#define ioctl fake_ioctl
#define main mtd_preflight_main
#include "../tools/mtd-preflight.c"
#undef open
#undef close
#undef fstat
#undef read
#undef ioctl
#undef main
static void run_case(int which,int argc,char **argv,int success,const char *snippet,int expected_calls){
    scenario=which;scan_calls=0;opened_device=0;FILE *capture=tmpfile();assert(capture);fflush(stdout);int saved=dup(STDOUT_FILENO);assert(saved>=0&&dup2(fileno(capture),STDOUT_FILENO)>=0);
    int rc=mtd_preflight_main(argc,argv);fflush(stdout);assert(dup2(saved,STDOUT_FILENO)>=0);close(saved);
    rewind(capture);char result[8192];size_t n=fread(result,1,sizeof result-1,capture);result[n]=0;fclose(capture);
    assert((rc==0)==success);assert(strstr(result,snippet));assert(scan_calls==expected_calls);
    if(success)assert(strstr(result,"\"status\":\"ok\"")&&strstr(result,"\"expected_name_validated\":true"));
    else assert(strstr(result,"\"status\":\"error\"")&&!strstr(result,"\"blocks\""));
}
int main(void){
    char *base[]={"mtd-preflight","/dev/mtd2","--name","kernel"};
    run_case(NORMAL,4,base,1,"\"good_blocks\":32,\"bad_blocks\":0",32);
    run_case(BAD_BLOCK,4,base,1,"{\"offset\":131072,\"bad\":true}",32);
    run_case(INFO_ERROR,4,base,0,"MEMGETINFO",0);run_case(SCAN_ERROR,4,base,0,"MEMGETBADBLOCK",7);
    run_case(NOT_CHAR,4,base,0,"fstat_device",0);run_case(WRONG_MINOR,4,base,0,"fstat_device",0);
    run_case(NAME_MISMATCH,4,base,0,"expected_name",0);run_case(SYSFS_MISMATCH,4,base,0,"sysfs_geometry",0);
    run_case(EMPTY_NAME,4,base,0,"sysfs_name",0);run_case(READ_ERROR,4,base,0,"sysfs_name",0);
    char *range[]={"mtd-preflight","/dev/mtd2","--name","kernel","--offset","131072","--length","262144"};
    run_case(BAD_BLOCK,8,range,1,"\"good_blocks\":1,\"bad_blocks\":1",2);
    range[5]="4194304";run_case(NORMAL,8,range,0,"scan_range",0);
    range[5]="1";run_case(NORMAL,8,range,0,"scan_range",0);
    range[5]="0";range[7]="4194305";run_case(NORMAL,8,range,0,"scan_range",0);
    char *wrong[]={"mtd-preflight","/dev/mtd02","--name","kernel"};run_case(NORMAL,4,wrong,0,"device_path",0);assert(!opened_device);
    wrong[1]="/dev/mtd2ro";run_case(NORMAL,4,wrong,0,"device_path",0);assert(!opened_device);
    puts("PASS read-only MTD preflight: physical bad-block map, ioctl/identity/name/geometry failures and bounded ranges");return 0;
}
