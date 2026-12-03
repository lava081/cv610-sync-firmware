/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/stat.h>
#include <sys/ioctl.h>
#include <sys/file.h>
#include <sys/types.h>
#include <linux/watchdog.h>
#include "../include/watchdog_abi.h"
#include <poll.h>
#include <signal.h>
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <time.h>

/* Original ot_wdt has no write callback: feed/disable/enable only by ioctl.
 * Successful app ownership is never silently replaced after disconnection. */
#define MAX_CLIENTS 12
static volatile sig_atomic_t stopping;
static const char *socket_path="/run/rescue/watchdog.sock";
static char owned_path[108], hold_path[108];
static void stop_signal(int sig){(void)sig;stopping=1;}
static uint64_t millis(void){struct timespec t;clock_gettime(CLOCK_MONOTONIC,&t);return (uint64_t)t.tv_sec*1000+t.tv_nsec/1000000;}
#ifdef RESCUE_WATCHDOG_TEST
static void trace(const char *s){const char *p=getenv("RESCUE_TEST_TRACE");if(p){FILE *f=fopen(p,"a");if(f){fprintf(f,"%s\n",s);fclose(f);}}}
static int wd_open(void){trace("OPEN");const char *path=getenv("RESCUE_TEST_DEVICE");if(!path)path="/dev/null";int fd=open(path,O_RDWR|O_CREAT|O_CLOEXEC,0600);if(fd>=0&&flock(fd,LOCK_EX|LOCK_NB)){close(fd);return -1;}return fd;}
static int wd_control(int fd,unsigned long op,void *arg){(void)fd;static int status=1,disabled=0,status_fault=0;
 if(op!=0x00005705UL&&op!=0xc0045704UL&&op!=0xc0045706UL&&op!=0x80045707UL&&op!=0x80045701UL){trace("UNKNOWN_IOCTL");errno=ENOTTY;return -1;}
 const char *s=op==0x00005705UL?"FEED":op==WDIOC_SETTIMEOUT?"TIMEOUT":op==WDIOC_GETTIMEOUT?"GETTIMEOUT":op==WDIOC_GETSTATUS?"GETSTATUS":*(int *)arg==WDIOS_DISABLECARD?"DISABLE":"ENABLE";
 trace(s);
 if(op==WDIOC_GETSTATUS&&status==1&&disabled&&!status_fault&&getenv("RESCUE_TEST_DISABLE_STATUS_FAIL")){status_fault=1;errno=EIO;return -1;}
 if(op==CAM_WDIOC_SETOPTIONS&&*(int *)arg==WDIOS_ENABLECARD&&disabled&&getenv("RESCUE_TEST_REARM_FAIL")){errno=EIO;return -1;}
 const char *fail=getenv("RESCUE_TEST_FAIL");if(fail&&!strcmp(s,fail)){errno=EIO;return -1;}
 if(op==WDIOC_GETSTATUS)*(int *)arg=status;
 if(op==WDIOC_GETTIMEOUT)*(int *)arg=60;
 if(op==CAM_WDIOC_SETOPTIONS){status=*(int *)arg==WDIOS_DISABLECARD?1:2;if(status==1)disabled=1;}
 return 0;}
#else
static int wd_open(void){return open("/dev/watchdog",O_RDWR|O_CLOEXEC);}
static int wd_control(int fd,unsigned long op,void *arg){
 int rc=ioctl(fd,op,arg),saved=errno;static uint64_t next_log;
 if(rc<0&&millis()>=next_log){fprintf(stderr,"rescue watchdog ioctl 0x%lx failed: %s\n",op,strerror(saved));next_log=millis()+5000;}
 errno=saved;return rc;
}
#endif
static int exists(const char *p){return access(p,F_OK)==0;}
static int marker(const char *p){int fd=open(p,O_WRONLY|O_CREAT|O_TRUNC|O_CLOEXEC,0600);if(fd<0)return -1;return close(fd);}
static int send_text(int fd,const char *s){return send(fd,s,strlen(s),MSG_NOSIGNAL)==(ssize_t)strlen(s)?0:-1;}
static int configure_fd(int fd){int timeout=60,enable=WDIOS_ENABLECARD,observed=0;
 return wd_control(fd,WDIOC_SETTIMEOUT,&timeout)||wd_control(fd,WDIOC_GETTIMEOUT,&observed)||observed!=60||wd_control(fd,CAM_WDIOC_SETOPTIONS,&enable)||wd_control(fd,CAM_WDIOC_KEEPALIVE,NULL)||wd_control(fd,WDIOC_GETSTATUS,&observed)||observed!=2?-1:0;
}
static int acquire(void){int fd=wd_open();if(fd<0)return -1;
 if(configure_fd(fd)){int disable=WDIOS_DISABLECARD;wd_control(fd,CAM_WDIOC_SETOPTIONS,&disable);close(fd);return -1;}
 return fd;
}
static int disable_close(int *fd){int disable=WDIOS_DISABLECARD;if(*fd<0)return -1;
 int status=0;
 if(wd_control(*fd,CAM_WDIOC_SETOPTIONS,&disable)||wd_control(*fd,WDIOC_GETSTATUS,&status)||status!=1)return -1;
 close(*fd);*fd=-1;return 0;
}
static int connect_server(void){int fd=socket(AF_UNIX,SOCK_SEQPACKET|SOCK_CLOEXEC,0);struct sockaddr_un a={.sun_family=AF_UNIX};
 if(fd<0)return -1;if(strlen(socket_path)>=sizeof a.sun_path){close(fd);errno=ENAMETOOLONG;return -1;}strcpy(a.sun_path,socket_path);
 if(connect(fd,(struct sockaddr *)&a,sizeof a)){close(fd);return -1;}return fd;}
static int request(int fd,const char *command,char *reply,size_t size){if(send_text(fd,command))return -1;
 struct pollfd p={fd,POLLIN,0};if(poll(&p,1,2000)<=0)return -1;ssize_t n=recv(fd,reply,size-1,0);if(n<=0)return -1;reply[n]=0;return 0;}
static int client(const char *command,int wait_rescue){uint64_t deadline=millis()+10000;int sent=0;
 do{int fd=connect_server();char r[64];if(fd>=0){if(!request(fd,sent?"STATUS":command,r,sizeof r)){
   if(!wait_rescue){puts(r);close(fd);return !strcmp(command,"STATUS")?0:strcmp(r,"OK")&&strcmp(r,"RECOVERING")?1:0;}
   sent=1;if(!strcmp(r,"RESCUE")){close(fd);return 0;}}
  close(fd);}usleep(100000);
 }while(millis()<deadline);return 1;}

enum state{WAIT,RESCUE,HANDOFF,APP,APP_LOST,RECOVER};
struct client{int fd;pid_t pid;};
int main(int argc,char **argv){const char *command=NULL;int wait_rescue=0;
 for(int i=1;i<argc;i++){
  if(!strcmp(argv[i],"--socket")&&i+1<argc)socket_path=argv[++i];
  else if(!strcmp(argv[i],"--wait-rescue")){command="STATUS";wait_rescue=1;}
  else if(!strcmp(argv[i],"--recover")){command="RECOVER";wait_rescue=1;}
  else if(!strcmp(argv[i],"--resume"))command="RESUME";
  else if(!strcmp(argv[i],"--status"))command="STATUS";
  else return 2;
 }
 if(command)return client(command,wait_rescue);
 char directory[108];if(strlen(socket_path)>=sizeof directory)return 2;strcpy(directory,socket_path);char *slash=strrchr(directory,'/');if(!slash)return 2;*slash=0;
 if(snprintf(owned_path,sizeof owned_path,"%s/app-owned",directory)>=(int)sizeof owned_path||snprintf(hold_path,sizeof hold_path,"%s/hold",directory)>=(int)sizeof hold_path)return 2;
 umask(0077);if(mkdir(directory,0700)&&errno!=EEXIST){perror("rescue watchdog state");return 1;}
 int listener=socket(AF_UNIX,SOCK_SEQPACKET|SOCK_CLOEXEC|SOCK_NONBLOCK,0);struct sockaddr_un address={.sun_family=AF_UNIX};strcpy(address.sun_path,socket_path);
 if(listener<0)return 1;unlink(socket_path);
 if(bind(listener,(struct sockaddr *)&address,sizeof address)||chmod(socket_path,0600)||listen(listener,MAX_CLIENTS)){perror("rescue watchdog socket");return 1;}
 struct sigaction sa={.sa_handler=stop_signal};sigemptyset(&sa.sa_mask);sigaction(SIGTERM,&sa,NULL);sigaction(SIGINT,&sa,NULL);signal(SIGPIPE,SIG_IGN);
 struct client c[MAX_CLIENTS];for(int i=0;i<MAX_CLIENTS;i++)c[i]=(struct client){-1,0};
 enum state state=exists(owned_path)&&!exists(hold_path)?APP_LOST:WAIT;
 int watchdog=-1,owner=-1;pid_t owner_pid=0;uint64_t next_open=0,next_feed=0,deadline=0,kill_deadline=0;int kill_sent=0;
 while(!stopping){uint64_t now=millis();
  if(state==HANDOFF&&now>=deadline){state=WAIT;owner=-1;owner_pid=0;}
  if(state==RECOVER&&owner_pid>0&&!kill_sent&&now>=kill_deadline){kill(owner_pid,SIGKILL);kill_sent=1;}
  if((state==WAIT||state==RECOVER)&&now>=next_open){watchdog=acquire();next_open=now+250;
   if(watchdog>=0){state=RESCUE;owner=-1;owner_pid=0;unlink(owned_path);next_feed=now+5000;}}
  if(state==RESCUE&&watchdog>=0&&now>=next_feed){if(wd_control(watchdog,CAM_WDIOC_KEEPALIVE,NULL)){perror("rescue watchdog feed");disable_close(&watchdog);if(watchdog>=0){close(watchdog);watchdog=-1;}state=WAIT;}next_feed=now+5000;}
  struct pollfd p[MAX_CLIENTS+1];p[0]=(struct pollfd){listener,POLLIN,0};for(int i=0;i<MAX_CLIENTS;i++)p[i+1]=(struct pollfd){c[i].fd,POLLIN,0};
  int polled=poll(p,MAX_CLIENTS+1,100);if(polled<0){if(errno==EINTR)continue;break;}
  if(p[0].revents&POLLIN){int fd=accept4(listener,NULL,NULL,SOCK_CLOEXEC);if(fd>=0){struct ucred cred;socklen_t len=sizeof cred;
   if(getsockopt(fd,SOL_SOCKET,SO_PEERCRED,&cred,&len)||cred.uid!=0){close(fd);}
   else{int slot=0;while(slot<MAX_CLIENTS&&c[slot].fd>=0)slot++;if(slot==MAX_CLIENTS)close(fd);else c[slot]=(struct client){fd,cred.pid};}}}
  for(int i=0;i<MAX_CLIENTS;i++){if(c[i].fd<0||!p[i+1].revents)continue;char b[64];ssize_t n=recv(c[i].fd,b,sizeof b-1,MSG_DONTWAIT);
   if(n<=0){if(n<0&&(errno==EINTR||errno==EAGAIN))continue;
    if(owner==i){if(state==APP){state=APP_LOST;}else if(state==HANDOFF){state=WAIT;}owner=-1;owner_pid=0;}
    close(c[i].fd);c[i].fd=-1;continue;}
   b[n]=0;b[strcspn(b,"\r\n")]=0;
   if(!strcmp(b,"STATUS")){send_text(c[i].fd,state==RESCUE?"RESCUE":state==APP?"APP":state==APP_LOST?"APP_LOST":state==HANDOFF?"HANDOFF":"WAIT");}
   else if(!strcmp(b,"TAKE")){
    if(exists(hold_path)){send_text(c[i].fd,"HELD");continue;}
    if(state!=RESCUE){send_text(c[i].fd,"UNAVAILABLE");continue;}
    if(disable_close(&watchdog)){
     /* DISABLE may have succeeded even if its status read failed. Feeding alone
      * cannot restart stopped hardware; re-arm and verify before claiming it. */
     if(watchdog<0||configure_fd(watchdog)){if(watchdog>=0)close(watchdog);watchdog=-1;state=WAIT;}
     send_text(c[i].fd,"UNAVAILABLE");continue;
    }
    state=HANDOFF;owner=i;owner_pid=c[i].pid;deadline=millis()+5000;send_text(c[i].fd,"READY");
   }else if(!strcmp(b,"ACQUIRED")&&owner==i&&state==HANDOFF){
    state=APP;marker(owned_path);send_text(c[i].fd,"OK");
   }else if(!strcmp(b,"FAILED")&&((owner==i&&state==HANDOFF)||state==WAIT)){
    state=WAIT;owner=-1;owner_pid=0;send_text(c[i].fd,"OK");
   }else if(!strcmp(b,"RELEASE")&&owner==i&&(state==APP||state==RECOVER)){
    state=WAIT;owner=-1;owner_pid=0;unlink(owned_path);send_text(c[i].fd,"OK");
   }else if(!strcmp(b,"RECOVER")){
    if(marker(hold_path)){send_text(c[i].fd,"ERROR");continue;}
    if(state==APP||state==HANDOFF){if(owner_pid>0)kill(owner_pid,SIGTERM);kill_deadline=millis()+3000;kill_sent=0;}
    else owner_pid=0;
    if(state!=RESCUE)state=RECOVER;
    send_text(c[i].fd,"RECOVERING");
   }else if(!strcmp(b,"RESUME")){if(state!=RESCUE){send_text(c[i].fd,"UNAVAILABLE");}else{unlink(hold_path);send_text(c[i].fd,"OK");}}
   else send_text(c[i].fd,"DENIED");
  }
 }
 if(watchdog>=0){disable_close(&watchdog);if(watchdog>=0)close(watchdog);}close(listener);unlink(socket_path);return 0;
}
