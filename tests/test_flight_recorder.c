/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include "flight_recorder.h"
#include "watchdog_handoff.h"
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static unsigned mock_feeds;
static int mock_open(const char *path){(void)path;return 777;}
static int mock_fd(int fd){assert(fd==777);return 0;}
static int mock_feed(int fd){assert(fd==777);mock_feeds++;return 0;}
static void mock_pause(void){}
static const struct watchdog_io mock_watchdog={mock_open,mock_fd,mock_fd,mock_feed,mock_fd,mock_pause};
static char *snapshot(const char *path,unsigned recent){
    char *text=NULL;size_t length=0;FILE *stream=open_memstream(&text,&length);assert(stream);
    int result=flight_dump(path,stream,recent);assert(!fclose(stream));assert(!result);return text;
}
static void write_config(const char *path,const char *text){FILE *file=fopen(path,"w");assert(file);assert(fputs(text,file)>=0);assert(!fclose(file));}
static uint64_t raw_time(void){struct timespec t;assert(!clock_gettime(CLOCK_MONOTONIC_RAW,&t));return (uint64_t)t.tv_sec*1000000000ULL+t.tv_nsec;}
static void benchmark(const char *path,const char *config){
    write_config(config,"flight_enabled=1\nflight_capacity=256\n");assert(!flight_open(path,config,"benchmark"));
    const unsigned count=100000;uint64_t start=raw_time();
    for(unsigned i=0;i<count;i++)flight_record(FR_VENC_ACQUIRE,(i&1)?FR_EXIT:FR_ENTER,0);
    uint64_t elapsed=raw_time()-start;flight_close();
    printf("BENCH flight recorder architecture=%s events=%u elapsed_raw_ns=%"PRIu64" mean_ns_per_event=%.1f default_ring_bytes=%zu (host/QEMU is not board precision)\n",
#if defined(__arm__)
           "ARM",
#else
           "native",
#endif
           count,elapsed,(double)elapsed/count,sizeof(struct flight_header)+256*sizeof(struct flight_entry)+sizeof(struct flight_fatal));
}
int main(int argc,char **argv){
    struct rlimit limit={0,0};assert(!setrlimit(RLIMIT_CORE,&limit));
    char directory[]="/dev/shm/camera-flight-XXXXXX";assert(mkdtemp(directory));char path[256],config[256];
    snprintf(path,sizeof path,"%s/ring",directory);snprintf(config,sizeof config,"%s/config",directory);
    if(argc==2&&!strcmp(argv[1],"--benchmark")){benchmark(path,config);unlink(path);unlink(config);rmdir(directory);return 0;}
    assert(argc==1);
    write_config(config,"flight_enabled=1\nflight_capacity=64\nremote_host=DO_NOT_SERIALIZE_CREDENTIAL\n");
    assert(!flight_open(path,config,"test-boot"));flight_context(42,123456);flight_record(FR_VI_ACQUIRE,FR_ENTER,0);flight_record(FR_VI_ACQUIRE,FR_EXIT,-7);
    flight_health(3,4,1);flight_watchdog_result(0);
    char *text=snapshot(path,16);assert(strstr(text,"\"frame_seq\":42"));assert(strstr(text,"\"stage\":\"VI_ACQUIRE\""));assert(strstr(text,"\"error\":-7"));assert(strstr(text,"\"watchdog_active\":true"));assert(strstr(text,"\"capture_drops\":3"));assert(!strstr(text,"DO_NOT_SERIALIZE"));assert(strlen(text)<12000);free(text);
    for(unsigned i=0;i<1000;i++){flight_context(i,100000+i);flight_record(FR_RTSP_PUSH,FR_ENTER,0);}
    text=snapshot(path,0);assert(strstr(text,"\"total_records\":1003"));assert(strstr(text,"\"serial\":940,"));assert(!strstr(text,"\"serial\":1,"));free(text);
    text=snapshot(path,UINT_MAX);assert(strstr(text,"\"records\":[]"));assert(strlen(text)<1500);free(text);
    /* A real concurrent process reads the actual mapped producer, no fake JSON. */
    pid_t reader=fork();assert(reader>=0);
    if(!reader){for(unsigned i=0;i<200;i++){FILE *sink=fopen("/dev/null","w");assert(sink);assert(!flight_dump(path,sink,16));assert(!fclose(sink));}_exit(0);}
    for(unsigned i=0;i<30000;i++){flight_context(i,200000+i);flight_record(FR_VENC_QUERY,FR_ENTER,0);flight_record(FR_VENC_QUERY,FR_EXIT,0);}
    int status;assert(waitpid(reader,&status,0)==reader&&WIFEXITED(status)&&WEXITSTATUS(status)==0);
    flight_record(FR_APP_EXIT,FR_EXIT_NORMAL,0);flight_close();text=snapshot(path,16);assert(strstr(text,"\"stage\":\"APP_EXIT\""));assert(strstr(text,"\"kind\":5"));free(text);
    /* Broken/truncated headers must fail closed, without producer side effects. */
    int fd=open(path,O_RDWR);assert(fd>=0);assert(!ftruncate(fd,10));close(fd);FILE *sink=fopen("/dev/null","w");assert(sink);assert(flight_dump(path,sink,16)<0);fclose(sink);
    write_config(config,"flight_enabled=0\nflight_capacity=64\n");assert(!flight_open(path,config,"disabled"));assert(access(path,F_OK)<0);flight_record(FR_WATCHDOG,FR_ENTER,0);flight_close();
    write_config(config,"flight_capacity=63\n");assert(flight_open(path,config,"bad")<0);errno=EBUSY;flight_record(FR_WATCHDOG,FR_EXIT,0);assert(errno==EBUSY);flight_close();
    /* Exercise the actual watchdog session API across a failed trace sink.
     * Only its IO seam is synthetic; no host watchdog device is opened. */
    struct watchdog_session watchdog;assert(!watchdog_acquire(&watchdog,"fake-watchdog",path,&mock_watchdog));
    for(unsigned i=0;i<100;i++){flight_record(FR_WATCHDOG,FR_ENTER,0);assert(!watchdog_feed(&watchdog));flight_record(FR_WATCHDOG,FR_EXIT,0);}
    assert(mock_feeds==100&&watchdog.fd==777);assert(!watchdog_finish(&watchdog,1));
    /* Fatal breadcrumb must preserve the real terminating signal. */
    write_config(config,"flight_enabled=1\nflight_capacity=64\n");pid_t crashing=fork();assert(crashing>=0);
    if(!crashing){assert(!flight_open(path,config,"fatal-boot"));flight_context(777,888);flight_record(FR_VENC_ACQUIRE,FR_ENTER,0);raise(SIGABRT);_exit(99);}
    assert(waitpid(crashing,&status,0)==crashing&&WIFSIGNALED(status)&&WTERMSIG(status)==SIGABRT);
    text=snapshot(path,16);assert(strstr(text,"\"fatal\":{\"signal\":6"));assert(strstr(text,"\"last_stage\":\"VENC_ACQUIRE\""));assert(strstr(text,"\"frame_seq\":777"));free(text);
    pid_t segfaulting=fork();assert(segfaulting>=0);
    if(!segfaulting){assert(!flight_open(path,config,"segv-boot"));flight_context(999,1111);flight_record(FR_RTSP_PUSH,FR_ENTER,0);
        void *forbidden=mmap(NULL,4096,PROT_NONE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0);assert(forbidden!=MAP_FAILED);*(volatile unsigned char *)forbidden=1;_exit(99);}
    assert(waitpid(segfaulting,&status,0)==segfaulting&&WIFSIGNALED(status)&&WTERMSIG(status)==SIGSEGV);
    text=snapshot(path,16);assert(strstr(text,"\"fatal\":{\"signal\":11"));assert(strstr(text,"\"last_stage\":\"RTSP_PUSH\""));assert(strstr(text,"\"frame_seq\":999"));assert(!strstr(text,"\"pc\":0,"));free(text);
    benchmark(path,config);unlink(path);unlink(config);rmdir(directory);
    puts("PASS flight recorder: phase/error/heartbeat, bounded wrap, concurrent real snapshots, malformed/disabled/config failures, fatal signal semantics and secret exclusion");return 0;
}
