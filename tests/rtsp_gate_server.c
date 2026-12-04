/* SPDX-License-Identifier: MIT */
/* deterministic transport test harness. */
#define _POSIX_C_SOURCE 200809L
#include "camera.h"
#include "rtsp_control.h"
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

uint64_t cam_now(int id)
{
    struct timespec t;
    if(clock_gettime(id,&t))return 0;
    return (uint64_t)t.tv_sec*1000000000ULL+(uint64_t)t.tv_nsec;
}

static void nal(uint8_t *data,size_t *size,unsigned type,int h265,int short_prefix)
{
    data[(*size)++]=0;data[(*size)++]=0;
    if(!short_prefix)data[(*size)++]=0;
    data[(*size)++]=1;
    data[(*size)++]=(uint8_t)(h265?type<<1:0x60|type);
    if(h265)data[(*size)++]=1;
    data[(*size)++]=0x77;
}

static int control(void *ctx,const char *method,const char *body,size_t length,char *out,size_t capacity)
{
    (void)ctx;(void)length;
    if(!strcmp(method,"GET_PARAMETER")){snprintf(out,capacity,"{\"fixture\":true}");return 200;}
    if(strcmp(body,"action: restart\r\n")){snprintf(out,capacity,"{\"error\":\"invalid fixture\"}");return 451;}
    snprintf(out,capacity,"{\"accepted\":true}");return 200;
}
static int authorize(void *ctx,const char *token){(void)ctx;return !strcmp(token,"fixture-token");}
static void flushed(void *ctx){(void)ctx;puts("FLUSHED");fflush(stdout);}

int main(int argc,char **argv)
{
    if(argc!=3)return 2;
    unsigned port=(unsigned)strtoul(argv[1],NULL,10);
    int h265=!strcmp(argv[2],"h265");
    struct rtsp_server *server=rtsp_open(port,h265);
    if(!server)return 1;
    rtsp_set_control(server,control,flushed,NULL);rtsp_set_control_authorizer(server,authorize);
    int flags=fcntl(STDIN_FILENO,F_GETFL);
    if(flags<0||fcntl(STDIN_FILENO,F_SETFL,flags|O_NONBLOCK)){rtsp_close(server);return 1;}
    puts("READY");fflush(stdout);
    uint32_t timestamp=0;
    for(;;){
        rtsp_step(server,cam_now(CLOCK_MONOTONIC));
        char commands[32];ssize_t count=read(STDIN_FILENO,commands,sizeof commands);
        if(!count)break;
        if(count<0&&errno!=EAGAIN&&errno!=EWOULDBLOCK&&errno!=EINTR)break;
        for(ssize_t i=0;i<count;i++){
            char command=commands[i];
            if(command=='\n'||command=='\r')continue;
            if(command=='D'){printf("IDR %d\n",rtsp_take_idr_request(server));fflush(stdout);continue;}
            if(command!='P'&&command!='S'&&command!='I'&&command!='C'&&command!='B')continue;
            uint8_t data[128];size_t size=0;
            if(command!='P'){
                if(h265)nal(data,&size,32,1,1);
                nal(data,&size,h265?33:7,h265,0);
                nal(data,&size,h265?34:8,h265,1);
            }
            if(command!='S')nal(data,&size,command=='P'?1:h265?(command=='C'?21:command=='B'?16:19):5,h265,0);
            timestamp+=3000;
            rtsp_frame(server,data,size,timestamp,cam_now(CLOCK_REALTIME));
            printf("FRAME %c\n",command);fflush(stdout);
        }
        struct timespec pause={0,1000000};nanosleep(&pause,NULL);
    }
    rtsp_close(server);return 0;
}
