/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include "watchdog_handoff.h"
#include "watchdog_abi.h"
#include <errno.h>
#include <fcntl.h>
#include <linux/watchdog.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

static int device_open(const char *path){return open(path,O_WRONLY|O_CLOEXEC|O_NOFOLLOW);}
static int device_feed(int fd){return ioctl(fd,CAM_WDIOC_KEEPALIVE,0);}
static int device_disable(int fd){
    int option=WDIOS_DISABLECARD,status=0;
    if(ioctl(fd,CAM_WDIOC_SETOPTIONS,&option)||ioctl(fd,WDIOC_GETSTATUS,&status))return -1;
    if(status!=1){errno=EIO;return -1;}
    return 0;
}
static int device_configure(int fd){
    int timeout=15,confirmed=0,enable=WDIOS_ENABLECARD,status=0;
    if(ioctl(fd,WDIOC_SETTIMEOUT,&timeout)||ioctl(fd,WDIOC_GETTIMEOUT,&confirmed))return -1;
    if(confirmed!=15){errno=EIO;return -1;}
    if(ioctl(fd,CAM_WDIOC_SETOPTIONS,&enable)||device_feed(fd)||ioctl(fd,WDIOC_GETSTATUS,&status))return -1;
    if(status!=2){errno=EIO;return -1;}
    return 0;
}
static void retry_delay(void){struct timespec delay={0,50000000};nanosleep(&delay,NULL);}
const struct watchdog_io watchdog_system_io={device_open,device_configure,device_disable,device_feed,close,retry_delay};

static int message(int fd,const char *request,const char *expected){
    char answer[32];ssize_t n;
    do{n=send(fd,request,strlen(request),MSG_NOSIGNAL);}while(n<0&&errno==EINTR);
    if(n!=(ssize_t)strlen(request)){if(n>=0)errno=EPROTO;return -1;}
    do{n=recv(fd,answer,sizeof answer,MSG_TRUNC);}while(n<0&&errno==EINTR);
    if(n!=(ssize_t)strlen(expected)||memcmp(answer,expected,(size_t)(n<0?0:n))){if(n>=0)errno=EPROTO;return -1;}
    return 0;
}
static int connect_control(const char *path){
    struct sockaddr_un address={.sun_family=AF_UNIX};
    if(strlen(path)>=sizeof address.sun_path){errno=ENAMETOOLONG;return -1;}
    strcpy(address.sun_path,path);
    int fd=socket(AF_UNIX,SOCK_SEQPACKET|SOCK_CLOEXEC,0);if(fd<0)return -1;
    struct timeval timeout={2,0};
    if(setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof timeout)||setsockopt(fd,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof timeout)||
       connect(fd,(struct sockaddr *)&address,sizeof address)){int saved=errno;close(fd);errno=saved;return -1;}
    struct ucred peer;socklen_t length=sizeof peer;
    if(getsockopt(fd,SOL_SOCKET,SO_PEERCRED,&peer,&length)||length!=sizeof peer||peer.uid!=0){close(fd);errno=EACCES;return -1;}
    return fd;
}
int watchdog_acquire(struct watchdog_session *session,const char *device,const char *control,const struct watchdog_io *io){
    session->fd=-1;session->control=-1;session->io=io;session->device=device;
    int channel=connect_control(control);
    if(channel<0&&errno!=ENOENT)return -1;
    if(channel>=0&&message(channel,"TAKE","READY")){int saved=errno;close(channel);errno=saved;return -1;}
    int fd=-1;
    for(unsigned retry=0;retry<40;retry++){
        fd=io->open_device(device);if(fd>=0)break;
        if(channel<0||(errno!=EBUSY&&errno!=EPERM))break;
        io->retry_delay();
    }
    if(fd<0||io->configure(fd)){
        int saved=errno;
        if(fd>=0){io->disable(fd);io->close_fd(fd);}
        if(channel>=0){message(channel,"FAILED","OK");close(channel);}
        errno=saved;return -1;
    }
    if(channel>=0&&message(channel,"ACQUIRED","OK")){
        int saved=errno;
        /* Commit ACK is ambiguous: keep hardware counting. Never silently disable
         * it after the rescue may already have committed APP ownership. */
        io->close_fd(fd);close(channel);errno=saved;return -1;
    }
    session->fd=fd;session->control=channel;return 0;
}
int watchdog_feed(struct watchdog_session *session){return session->io->feed(session->fd);}
int watchdog_finish(struct watchdog_session *session,int clean){
    int result=0,saved=0;
    if(session->fd>=0){
        if(clean&&session->io->disable(session->fd)){
            result=-1;saved=errno;clean=0;
            /* DISABLE may have worked before its status read failed. Re-arm
             * explicitly before an unexpected close; a ping alone is not proof. */
            if(session->io->configure(session->fd))
                fprintf(stderr,"E_WATCHDOG_REARM_FAILED: no verified hardware protection\n");
        }
        if(session->io->close_fd(session->fd)&&!result){result=-1;saved=errno;clean=0;}
        session->fd=-1;
    }
    if(session->control>=0){
        if(clean&&message(session->control,"RELEASE","OK")&&!result){
            result=-1;saved=errno;
            /* No confirmed rescue owner after disabling: arm a countdown if
             * we can reopen. EBUSY means another real owner has the device. */
            int fallback=session->io->open_device(session->device);
            if(fallback>=0){session->io->configure(fallback);session->io->close_fd(fallback);}
        }
        close(session->control);session->control=-1;
    }
    if(result)errno=saved;
    return result;
}
