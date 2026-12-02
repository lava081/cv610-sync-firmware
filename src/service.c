/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include "camera.h"
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/watchdog.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/resource.h>
#include <sys/time.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t stopping;
static void stop(int sig){(void)sig;stopping=1;}
#define META_CAPACITY 128
struct metadata_ring {struct frame_meta frame[META_CAPACITY];uint64_t count;};
/* Lease IDs in tmpfs before use. A process crash may leave gaps, but cannot
   reuse (kernel boot_id, frame_seq) in this runtime directory. */
static int lease_sequence(const char *dir,uint64_t *first,uint64_t *upper){
    char path[256],tmp[256];snprintf(path,sizeof path,"%s/frame-seq",dir);snprintf(tmp,sizeof tmp,"%s/frame-seq.tmp",dir);
    uint64_t next=0;FILE *f=fopen(path,"r");if(f){int ok=fscanf(f,"%"SCNu64,&next)==1;fclose(f);if(!ok)return -1;}else if(errno!=ENOENT)return -1;
    if(next>UINT64_MAX-4096)return -1;f=fopen(tmp,"w");if(!f)return -1;
    int bad=fprintf(f,"%"PRIu64"\n",next+4096)<0;if(fflush(f)||fsync(fileno(f)))bad=1;if(fclose(f))bad=1;
    if(bad||rename(tmp,path))return -1;*first=next;*upper=next+4096;return 0;
}
static void ptp_read(struct clock_model *c,const char *dir,uint64_t now){
    char path[256];snprintf(path,sizeof path,"%s/ptp.state",dir);FILE *f=fopen(path,"r");if(!f){clock_expire(c,now);return;}
    uint64_t observed,limit,bound;int slave,confirmed;int64_t offset;
    int fields=fscanf(f,"%"SCNu64" %d %"SCNd64" %"SCNu64" %d %"SCNu64,&observed,&slave,&offset,&limit,&confirmed,&bound);
    if(fields>=5&&
       observed<=now&&now-observed<3000000000ULL&&observed>c->last_sample&&limit&&limit<=2000000)
        {clock_update(c,observed,slave,offset,limit,confirmed);if(fields==6){c->uncertainty=bound;if(bound>limit){c->state=FAULT;c->good_samples=0;}}}
    fclose(f);clock_expire(c,now);
}
static int control_socket(const char *path){
    struct sockaddr_un addr={.sun_family=AF_UNIX};if(strlen(path)>=sizeof addr.sun_path)return -1;
    strcpy(addr.sun_path,path);int fd=socket(AF_UNIX,SOCK_STREAM|SOCK_NONBLOCK|SOCK_CLOEXEC,0);if(fd<0)return -1;
    unlink(path);if(bind(fd,(void*)&addr,sizeof addr)||chmod(path,0660)||listen(fd,4)){close(fd);return -1;}return fd;
}
static void status(char *b,size_t cap,const struct cam_config *c,const struct timeline *t,
                   const struct clock_model *clock,const struct rtsp_server *rtsp,uint64_t started,
                   uint64_t last,unsigned errors,int wd,const struct frame_meta *meta,struct media *media){
    uint64_t now=cam_now(CLOCK_MONOTONIC);int frozen=now-last>(uint64_t)c->freeze_timeout_ms*1000000;
    struct media_health h;media_health(media,&h);
    snprintf(b,cap,"{\"version\":\""CAM_VERSION"\",\"backend\":\"%s\",\"device_id\":\"%s\",\"uptime_ns\":%"PRIu64","
        "\"frames_encoded\":%"PRIu64",\"pts_discontinuities\":%"PRIu64",\"clients\":%u,\"transport_drops\":%"PRIu64","
        "\"sync_state\":\"%s\",\"clock_offset_ns\":%"PRId64",\"timestamp_valid\":%s,\"media_faults\":%u,"
        "\"frozen\":%s,\"watchdog_active\":%s,\"codec\":\"%s\",\"width\":%u,\"height\":%u,\"fps_target\":%u,"
        "\"capture_drop_count\":%"PRIu64",\"encode_drop_estimate\":%"PRIu64",\"sensor_status\":\"%s\",\"isp_ok\":%s}",media_name(),c->device_id,now-started,t->frames,
        t->discontinuities,rtsp_clients(rtsp),rtsp_drops(rtsp),sync_name(clock->state),clock->offset,meta->valid?"true":"false",errors,
        frozen?"true":"false",wd>=0?"true":"false",c->codec,c->width,c->height,c->fps,h.capture_drops,h.encode_drops,h.sensor_ok?"RUNNING":"FAULT",h.isp_ok?"true":"false");
}
static void serve_control(int server,const char *json,const struct frame_meta *m,struct cam_config *c,
                          const char *boot,const struct metadata_ring *ring,struct media *media,const char *config_path,const struct rtsp_server *rtsp){
    for(int i=0;i<4;i++){
        int fd=accept4(server,NULL,NULL,SOCK_NONBLOCK|SOCK_CLOEXEC);if(fd<0)break;
        /* A short receive timeout bounds a local client that connects without sending. */
        int fl=fcntl(fd,F_GETFL);fcntl(fd,F_SETFL,fl&~O_NONBLOCK);
        struct timeval timeout={0,20000};setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof timeout);setsockopt(fd,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof timeout);
        char req[64]={0},out[4096];ssize_t n=recv(fd,req,sizeof req-1,0);
        if(n>0){
            if(!strncmp(req,"frames ",7)){
                char *end;errno=0;uint64_t after=strtoull(req+7,&end,10);
                if(errno||end==req+7||strcmp(end,"\n")){close(fd);continue;}
                uint64_t first=ring->count>META_CAPACITY?ring->count-META_CAPACITY:0;
                snprintf(out,sizeof out,"{\"available_first_seq\":%"PRIu64",\"available_count\":%"PRIu64"}\n",ring->count?ring->frame[first%META_CAPACITY].seq:0,ring->count-first);
                send(fd,out,strlen(out),MSG_NOSIGNAL);
                for(uint64_t j=first;j<ring->count;j++){
                    const struct frame_meta *item=&ring->frame[j%META_CAPACITY];if(item->seq<=after)continue;
                    int len=frame_json(out,sizeof out-2,item,c->device_id,boot);if(len<0||len>=(int)sizeof out-2)break;out[len++]='\n';
                    if(send(fd,out,len,MSG_NOSIGNAL)!=len)break;
                }close(fd);continue;
            }
            if(!strcmp(req,"status\n"))snprintf(out,sizeof out,"%s\n",json);
            else if(!strcmp(req,"frame\n")){int len=frame_json(out,sizeof out-2,m,c->device_id,boot);if(len>0&&len<(int)sizeof out-2)strcpy(out+len,"\n");}
            else if(!strcmp(req,"restart\n")){stopping=1;strcpy(out,"{\"restarting\":true}\n");}
            else if(!strcmp(req,"reload\n")){
                struct cam_config candidate;char err[256];if(config_load(config_path,&candidate,err,sizeof err))strcpy(out,"{\"error\":\"E_CONFIG\"}\n");
                else if(candidate.width!=c->width||candidate.height!=c->height||candidate.fps!=c->fps||strcmp(candidate.codec,c->codec)||strcmp(candidate.sensor,c->sensor)||candidate.wdr!=c->wdr||candidate.watchdog!=c->watchdog||candidate.gop!=c->gop||candidate.bitrate_kbps!=c->bitrate_kbps||candidate.profile!=c->profile||candidate.rtsp_port!=c->rtsp_port||strcmp(candidate.rc_mode,c->rc_mode)||candidate.low_delay!=c->low_delay){stopping=1;strcpy(out,"{\"restarting\":true,\"reason\":\"media configuration\"}\n");}
                else if(media_apply(media,&candidate)){if(media_apply(media,c))stopping=1;strcpy(out,"{\"error\":\"E_APPLY\"}\n");}
                else{*c=candidate;strcpy(out,"{\"applied\":true}\n");}
            }
            else if(!strcmp(req,"idr\n")||!strcmp(req,"snapshot\n")||!strcmp(req,"raw\n")){
                req[strcspn(req,"\n")]=0;int result=media_command(media,req);snprintf(out,sizeof out,"{\"accepted\":%s,\"result\":%d}\n",result?"false":"true",result);
            }
            else if(!strcmp(req,"health\n")){
                struct media_health h;media_health(media,&h);struct rusage usage;getrusage(RUSAGE_SELF,&usage);
                struct transport_stats transport;rtsp_stats(rtsp,&transport);
                char link_path[128];snprintf(link_path,sizeof link_path,"/sys/class/net/%s/carrier",c->interface);FILE *carrier=fopen(link_path,"r");int link=-1;if(carrier){if(fscanf(carrier,"%d",&link)!=1)link=-1;fclose(carrier);}
                snprintf(out,sizeof out,"{\"captured\":%"PRIu64",\"capture_drops\":%"PRIu64",\"encode_drops_estimate\":%"PRIu64",\"sensor_ok\":%s,\"isp_ok\":%s,\"exposure_time_us\":%u,\"gain_q10\":%u,\"color_temperature\":%u,\"snapshot_state\":%d,\"raw_state\":%d,\"network_carrier\":%d,\"max_rss_kib\":%ld,\"cpu_user_us\":%"PRIu64",\"cpu_system_us\":%"PRIu64",\"rtp_packets\":%"PRIu64",\"rtp_octets\":%"PRIu64",\"rtcp_receiver_reports\":%"PRIu64",\"receiver_jitter_90khz\":%u,\"receiver_cumulative_loss\":%d,\"rtcp_rtt_ns\":%"PRIu64"}\n",h.captured,h.capture_drops,h.encode_drops,h.sensor_ok?"true":"false",h.isp_ok?"true":"false",h.exposure_us,h.gain_q10,h.color_temp,h.snapshot_state,h.raw_state,link,usage.ru_maxrss,(uint64_t)usage.ru_utime.tv_sec*1000000+(uint64_t)usage.ru_utime.tv_usec,(uint64_t)usage.ru_stime.tv_sec*1000000+(uint64_t)usage.ru_stime.tv_usec,transport.packets,transport.octets,transport.reports,transport.jitter_90khz,transport.cumulative_loss,transport.rtt_ns);
            }
            else strcpy(out,"{\"error\":\"unknown command\"}\n");
            send(fd,out,strlen(out),MSG_NOSIGNAL);
        }close(fd);
    }
}
int main(int argc,char **argv){
    const char *config="/etc/camera/camera.conf",*sock=CAM_SOCKET,*fixture=NULL;int check=0;
    for(int i=1;i<argc;i++){
        if(!strcmp(argv[i],"--version")){puts(CAM_VERSION);return 0;}
        else if(!strcmp(argv[i],"--check-config"))check=1;
        else if(!strcmp(argv[i],"-c")&&i+1<argc)config=argv[++i];
        else if(!strcmp(argv[i],"-s")&&i+1<argc)sock=argv[++i];
        else if(!strcmp(argv[i],"--fixture")&&i+1<argc)fixture=argv[++i];
        else {fprintf(stderr,"usage: camera_service [-c file] [-s socket] [--check-config|--version]\n");return 2;}
    }
    struct cam_config c;char err[256];if(config_load(config,&c,err,sizeof err)){fprintf(stderr,"E_CONFIG %s\n",err);return 2;}if(check){puts("configuration OK");return 0;}
    char dir[192],path[256],boot[80]="unavailable";if(strlen(sock)>=sizeof dir)return 2;strcpy(dir,sock);char *slash=strrchr(dir,'/');if(!slash)return 2;*slash=0;
    if(mkdir(dir,0755)&&errno!=EEXIST){perror("runtime directory");return 1;}
    snprintf(path,sizeof path,"%s/service.lock",dir);int lock=open(path,O_CREAT|O_RDWR|O_CLOEXEC,0600);if(lock<0||flock(lock,LOCK_EX|LOCK_NB)){fprintf(stderr,"E_ALREADY_RUNNING\n");return 1;}
    FILE *f=fopen("/proc/sys/kernel/random/boot_id","r");if(f){if(!fgets(boot,sizeof boot,f))strcpy(boot,"unavailable");fclose(f);boot[strcspn(boot,"\r\n")]=0;}
    int ctl=control_socket(sock);if(ctl<0){perror("E_CONTROL_SOCKET");close(lock);return 1;}
    struct rtsp_server *r=rtsp_open(c.rtsp_port,!strcmp(c.codec,"h265"));if(!r){perror("E_RTSP_BIND");close(ctl);unlink(sock);close(lock);return 1;}
    signal(SIGTERM,stop);signal(SIGINT,stop);signal(SIGPIPE,SIG_IGN);
    struct media *media=media_open(&c,fixture);if(!media){fprintf(stderr,"E_MEDIA_INIT\n");rtsp_close(r);close(ctl);unlink(sock);close(lock);return 1;}
    int wd=-1;if(c.watchdog&&strcmp(media_name(),"MOCK_TEST_ONLY")){wd=open("/dev/watchdog",O_WRONLY|O_CLOEXEC);if(wd<0&&c.watchdog==1){perror("E_WATCHDOG_OPEN");media_close(media);rtsp_close(r);close(ctl);unlink(sock);close(lock);return 1;}if(wd>=0){int timeout=15;if(ioctl(wd,WDIOC_SETTIMEOUT,&timeout))perror("W_WATCHDOG_TIMEOUT");}}
    struct timeline timeline={0};struct frame_meta meta={0};struct clock_model clock={.uncertainty=UINT64_MAX};struct metadata_ring ring={0};uint64_t upper=0;
    if(lease_sequence(dir,&timeline.seq,&upper)){fprintf(stderr,"E_FRAME_SEQUENCE\n");media_close(media);rtsp_close(r);close(ctl);unlink(sock);close(lock);if(wd>=0)close(wd);return 1;}
    uint64_t started=cam_now(CLOCK_MONOTONIC),last=started,period=0,hash_changed=started,wall_real=0,wall_mono=0;unsigned errors=0;int rc=0;uint32_t last_hash=0;int content_warning=0;
    fprintf(stderr,"camera_service "CAM_VERSION" backend=%s rtsp=/live port=%u\n",media_name(),c.rtsp_port);
    while(!stopping){
        uint64_t now=cam_now(CLOCK_MONOTONIC);rtsp_step(r,now);if(rtsp_take_idr_request(r))media_command(media,"idr");
        struct media_frame frame;int got=media_poll(media,&frame);
        if(got<0){fprintf(stderr,"E_MEDIA_STREAM\n");errors++;rc=1;break;}
        if(got){
            if(timeline.seq>=upper&&lease_sequence(dir,&timeline.seq,&upper)){media_release(media);rc=1;break;}
            frame_stamp(&timeline,&meta,frame.pts,cam_now(CLOCK_MONOTONIC),&clock);meta.exposure_us=frame.exposure_us;
            if(frame.capture_correlated&&c.capture_pts_assumed&&!meta.discontinuity){
                meta.capture_assumed=1;uint64_t mono=cam_now(CLOCK_MONOTONIC),real=cam_now(CLOCK_REALTIME);
                if(frame.capture_mono_ns<=mono&&mono-frame.capture_mono_ns<10000000000ULL&&real>mono-frame.capture_mono_ns){meta.capture_ns=real-(mono-frame.capture_mono_ns);meta.monotonic_ns=frame.capture_mono_ns;meta.valid=clock.state==LOCKED;meta.uncertainty=meta.valid?clock.uncertainty+2000000+(uint64_t)frame.exposure_us*1000:UINT64_MAX;}
            }
            uint32_t hash=2166136261U;size_t stride=frame.size>4096?frame.size/4096:1;for(size_t j=0;j<frame.size;j+=stride)hash=(hash^frame.data[j])*16777619U;
            if(hash!=last_hash){last_hash=hash;hash_changed=now;content_warning=0;}
            else if(!content_warning&&now-hash_changed>2000000000ULL){fprintf(stderr,"W_CONTENT_REPEAT encoded payload repeats; inspect static scene or frozen image\n");content_warning=1;}
            rtsp_frame(r,frame.data,frame.size,meta.rtp_ts,cam_now(CLOCK_REALTIME));meta.send_ns=cam_now(CLOCK_MONOTONIC);media_release(media);last=now;
            ring.frame[ring.count++%META_CAPACITY]=meta;
        }
        if(now-period>100000000ULL){
            uint64_t real=cam_now(CLOCK_REALTIME);
            if(wall_real&&now>wall_mono){int64_t jump=(int64_t)(real-wall_real)-(int64_t)(now-wall_mono);if(jump>1000000||jump< -1000000){clock.state=FAULT;clock.good_samples=0;fprintf(stderr,"E_CLOCK_STEP offset_ns=%"PRId64"\n",jump);}}
            wall_real=real;wall_mono=now;
            ptp_read(&clock,dir,now);char json[2048];status(json,sizeof json,&c,&timeline,&clock,r,started,last,errors,wd,&meta,media);serve_control(ctl,json,&meta,&c,boot,&ring,media,config,r);period=now;
            if(wd>=0&&now-last<1000000000ULL&&timeline.seq)ioctl(wd,WDIOC_KEEPALIVE,0);
            if(now-last>(uint64_t)c.freeze_timeout_ms*1000000){fprintf(stderr,"E_VIDEO_FREEZE no encoded frames; restarting pipeline\n");rc=1;break;}
        }
        struct timespec delay={0,1000000};nanosleep(&delay,NULL);
    }
    media_close(media);rtsp_close(r);close(ctl);unlink(sock);close(lock);
    if(wd>=0){if(!rc){int disable=WDIOS_DISABLECARD;ioctl(wd,WDIOC_SETOPTIONS,&disable);ssize_t ignored=write(wd,"V",1);(void)ignored;}close(wd);}return rc;
}
