/* SPDX-License-Identifier: MIT */
/* scheduling probe for the supplied musl ABI. */
#define _POSIX_C_SOURCE 200809L
#include "camera.h"
#include <errno.h>
#include <inttypes.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
static int compare(const void *a,const void *b){uint64_t x=*(const uint64_t*)a,y=*(const uint64_t*)b;return (x>y)-(x<y);}
int main(int argc,char **argv){
    unsigned count=10000,priority=0,interval_us=1000;
    for(int i=1;i<argc;i++){
        if(i+1>=argc)return 2;char *e;unsigned long n=strtoul(argv[i+1],&e,10);if(*e||n>200000)return 2;
        if(!strcmp(argv[i],"-n"))count=n;else if(!strcmp(argv[i],"-p"))priority=n;else if(!strcmp(argv[i],"-i"))interval_us=n;else return 2;i++;
    }
    if(!count||!interval_us||priority>90)return 2;
    if(priority){struct sched_param p={.sched_priority=(int)priority};if(sched_setscheduler(0,SCHED_FIFO,&p)){perror("sched_setscheduler");return 1;}}
    uint64_t *lat=calloc(count,sizeof *lat);if(!lat)return 1;uint64_t next=cam_now(CLOCK_MONOTONIC),sum=0;
    puts("sample,latency_ns");
    for(unsigned i=0;i<count;i++){
        next+=(uint64_t)interval_us*1000;struct timespec t={next/1000000000,next%1000000000};int rc;
        do{rc=clock_nanosleep(CLOCK_MONOTONIC,TIMER_ABSTIME,&t,NULL);}while(rc==EINTR);
        if(rc){free(lat);return 1;}uint64_t now=cam_now(CLOCK_MONOTONIC);lat[i]=now>next?now-next:0;sum+=lat[i];printf("%u,%"PRIu64"\n",i,lat[i]);
    }
    qsort(lat,count,sizeof *lat,compare);fprintf(stderr,"{\"samples\":%u,\"policy\":\"%s\",\"priority\":%u,\"mean_ns\":%"PRIu64",\"p99_ns\":%"PRIu64",\"max_ns\":%"PRIu64"}\n",count,priority?"FIFO":"OTHER",priority,sum/count,lat[(count-1)*99/100],lat[count-1]);free(lat);return 0;
}
