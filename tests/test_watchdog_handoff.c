/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include "watchdog_handoff.h"
#include "watchdog_abi.h"
#include <assert.h>
#include <errno.h>
#include <linux/watchdog.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

static int driver_status=2,driver_timeout=15;
static unsigned long fail_ioctl;
int __wrap_ioctl(int fd,unsigned long request,...){
    assert(fd==8888);
    if(request==fail_ioctl){errno=EIO;return -1;}
    if(request==0x80045704UL||request==0x80045705UL){errno=EPERM;return -1;}
    if(request==0x00005705UL)return 0;
    va_list args;va_start(args,request);int *value=va_arg(args,int *);va_end(args);
    if(request==WDIOC_GETSTATUS)*value=driver_status;
    else if(request==WDIOC_GETTIMEOUT)*value=driver_timeout;
    else if(request==WDIOC_SETTIMEOUT)assert(*value==15);
    else if(request==0xc0045704UL)assert(*value==WDIOS_ENABLECARD||*value==WDIOS_DISABLECARD);
    else assert(0);
    return 0;
}
static int opens,closes,configures,disables,feeds,delays,busy,fail_config,fail_disable,armed,closed_armed;
static int fake_open(const char *path){assert(!strcmp(path,"fixture-watchdog"));opens++;if(busy){busy--;errno=EBUSY;return -1;}return 9999;}
static int fake_config(int fd){assert(fd==9999);configures++;if(fail_config){errno=EIO;return -1;}armed=1;return 0;}
static int fake_disable(int fd){assert(fd==9999);disables++;armed=0;if(fail_disable){errno=EIO;return -1;}return 0;}
static int fake_feed(int fd){assert(fd==9999);feeds++;return 0;}
static int fake_close(int fd){assert(fd==9999);closes++;closed_armed=armed;return 0;}
static void fake_delay(void){delays++;}
static const struct watchdog_io fake={fake_open,fake_config,fake_disable,fake_feed,fake_close,fake_delay};
static void reset(void){opens=closes=configures=disables=feeds=delays=busy=fail_config=fail_disable=armed=closed_armed=0;}
struct exchange {const char *request,*answer;};
static pid_t server(const char *path,const struct exchange *steps,size_t count){
    int fd=socket(AF_UNIX,SOCK_SEQPACKET,0);assert(fd>=0);
    struct sockaddr_un address={.sun_family=AF_UNIX};assert(strlen(path)<sizeof address.sun_path);strcpy(address.sun_path,path);
    unlink(path);assert(!bind(fd,(struct sockaddr *)&address,sizeof address));assert(!listen(fd,1));
    pid_t child=fork();assert(child>=0);
    if(!child){
        alarm(10);int connection=accept(fd,NULL,NULL);assert(connection>=0);
        char packet[64];
        for(size_t i=0;i<count;i++){
            ssize_t n=recv(connection,packet,sizeof packet,0);
            assert(n==(ssize_t)strlen(steps[i].request));assert(!memcmp(packet,steps[i].request,(size_t)n));
            if(!steps[i].answer){close(connection);close(fd);_exit(0);}
            assert(send(connection,steps[i].answer,strlen(steps[i].answer),MSG_NOSIGNAL)==(ssize_t)strlen(steps[i].answer));
        }
        assert(recv(connection,packet,sizeof packet,0)==0);close(connection);close(fd);_exit(0);
    }
    close(fd);return child;
}
static void reap(pid_t child){int status;assert(waitpid(child,&status,0)==child);assert(WIFEXITED(status)&&WEXITSTATUS(status)==0);}
int main(void){
    int enable=WDIOS_ENABLECARD;
    assert(__wrap_ioctl(8888,0x80045704UL,&enable)<0&&errno==EPERM);
    assert(__wrap_ioctl(8888,0x80045705UL,0)<0&&errno==EPERM);
    assert(!watchdog_system_io.configure(8888));
    driver_status=1;assert(watchdog_system_io.configure(8888)<0);
    driver_status=2;driver_timeout=60;assert(watchdog_system_io.configure(8888)<0);
    driver_timeout=15;
    const unsigned long failures[]={WDIOC_SETTIMEOUT,WDIOC_GETTIMEOUT,CAM_WDIOC_SETOPTIONS,CAM_WDIOC_KEEPALIVE,WDIOC_GETSTATUS};
    for(size_t i=0;i<sizeof failures/sizeof failures[0];i++){fail_ioctl=failures[i];assert(watchdog_system_io.configure(8888)<0);}
    fail_ioctl=0;assert(watchdog_system_io.disable(8888)<0);driver_status=1;assert(!watchdog_system_io.disable(8888));
    char directory[]="/tmp/camera-watchdog-XXXXXX";assert(mkdtemp(directory));
    char path[108];assert(snprintf(path,sizeof path,"%s/control",directory)>0);
    struct watchdog_session session;
    reset();assert(!watchdog_acquire(&session,"fixture-watchdog",path,&fake));assert(session.fd==9999&&session.control==-1);
    assert(!watchdog_feed(&session));assert(feeds==1);assert(!watchdog_finish(&session,1));assert(disables==1&&closes==1);
    reset();fail_config=1;assert(watchdog_acquire(&session,"fixture-watchdog",path,&fake)<0);assert(session.fd==-1&&closes==1);
    if(!geteuid()){
        const struct exchange success[]={{"TAKE","READY"},{"ACQUIRED","OK"},{"RELEASE","OK"}};
        reset();busy=2;pid_t child=server(path,success,3);
        assert(!watchdog_acquire(&session,"fixture-watchdog",path,&fake));assert(opens==3&&delays==2&&session.fd>=0);
        assert(!watchdog_finish(&session,1));assert(disables==1);reap(child);
        const struct exchange failed[]={{"TAKE","READY"},{"FAILED","OK"}};
        reset();fail_config=1;child=server(path,failed,2);
        assert(watchdog_acquire(&session,"fixture-watchdog",path,&fake)<0);assert(session.fd==-1&&disables==1&&closes==1);reap(child);
        reset();busy=40;child=server(path,failed,2);
        assert(watchdog_acquire(&session,"fixture-watchdog",path,&fake)<0);assert(opens==40&&delays==40&&session.fd==-1);reap(child);
        const struct exchange reject[]={{"TAKE","FAILED"}};
        reset();child=server(path,reject,1);assert(watchdog_acquire(&session,"fixture-watchdog",path,&fake)<0);assert(!opens);reap(child);
        const struct exchange lost_ack[]={{"TAKE","READY"},{"ACQUIRED",NULL}};
        reset();child=server(path,lost_ack,2);assert(watchdog_acquire(&session,"fixture-watchdog",path,&fake)<0);
        assert(!disables&&closes==1&&session.fd==-1);reap(child);
        const struct exchange crash[]={{"TAKE","READY"},{"ACQUIRED","OK"}};
        reset();child=server(path,crash,2);assert(!watchdog_acquire(&session,"fixture-watchdog",path,&fake));
        assert(!watchdog_finish(&session,0));assert(!disables&&closes==1);reap(child);
        reset();child=server(path,crash,2);assert(!watchdog_acquire(&session,"fixture-watchdog",path,&fake));
        fail_disable=1;assert(watchdog_finish(&session,1)<0);assert(disables==1&&closes==1&&configures==2&&closed_armed);reap(child);
        reset();child=server(path,crash,2);assert(!watchdog_acquire(&session,"fixture-watchdog",path,&fake));
        fail_disable=fail_config=1;assert(watchdog_finish(&session,1)<0);
        assert(configures==2&&!closed_armed);reap(child);
        const struct exchange release_lost[]={{"TAKE","READY"},{"ACQUIRED","OK"},{"RELEASE",NULL}};
        reset();child=server(path,release_lost,3);assert(!watchdog_acquire(&session,"fixture-watchdog",path,&fake));
        assert(watchdog_finish(&session,1)<0);assert(opens==2&&configures==2&&closes==2);reap(child);
        unlink(path);
    }
    rmdir(directory);
    puts("PASS watchdog handoff policy: real-fd qualification, bounded retry, rescue failure recovery, commit ambiguity, clean release and crash countdown (mock IO; not hardware proof)");
    return 0;
}
