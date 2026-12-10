/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include "camera.h"
#include "clock_check.h"
#include "gpio_reference.h"
#include "watchdog_handoff.h"
#include "flight_recorder.h"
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
#include "service_control.h"
static void stop(int sig){flight_note_signal(sig);stopping=1;}
static int diagnostic_exit(int rc){flight_record(FR_APP_EXIT,rc?FR_EXIT_FAILURE:FR_EXIT_NORMAL,rc);flight_close();return rc;}
static int observe_wall(struct clock_model *clock,struct clock_sample *previous,struct clock_sample *sample){
    int64_t jump=0;int result=clock_sample_now(sample);
    if(!result){result=clock_sample_step(previous,sample,1000000,&jump);*previous=*sample;}
    if(result){
        if(clock->state!=FAULT)fprintf(stderr,"E_CLOCK_STEP_OR_SAMPLE jump_ns=%"PRId64"\n",jump);
        clock->state=FAULT;clock->good_samples=0;
        if(!sample->mono_ns)sample->real_ns=0;
    }return result;
}
static uint64_t capture_utc(uint64_t mono,const struct clock_sample *sample){
    if(!mono||mono>sample->mono_ns||sample->mono_ns-mono>=10000000000ULL||sample->real_ns<=sample->mono_ns-mono)return 0;
    return sample->real_ns-(sample->mono_ns-mono);
}
struct external_reference {
    struct gpio_reference *device;
    struct gpio_reference_tracker mock_tracker;
    struct gpio_reference_sample sample;
    char mock_path[1024];
    uint64_t mock_sequence;
    int active, mock;
};
static int reference_open(struct external_reference *r,const struct cam_config *c,const char *fixture){
    memset(r,0,sizeof *r);
    if(strcmp(c->frame_sync,"external"))return 0;
    r->active=1;r->mock=!strcmp(media_name(),"MOCK_TEST_ONLY");
    if(r->mock){
        if(!fixture||snprintf(r->mock_path,sizeof r->mock_path,"%s.reference",fixture)>=(int)sizeof r->mock_path)return -1;
        if(gpio_reference_tracker_init(&r->mock_tracker,c->fps))return -1;
        r->sample=r->mock_tracker.sample;
    }else{
        r->device=gpio_reference_open("/dev/gpiochip1",4,c->external_edge,c->fps);
        if(!r->device)return -1;
    }
    return 0;
}
static int reference_poll(struct external_reference *r,uint64_t now){
    if(!r->active)return 0;
    if(!r->mock)return gpio_reference_poll(r->device,&r->sample);
    FILE *f=fopen(r->mock_path,"r");
    if(f){
        char line[160];
        for(unsigned i=0;i<GPIO_REFERENCE_HISTORY&&fgets(line,sizeof line,f);i++){
            uint64_t sequence=0,edge=0;int fields=sscanf(line,"%"SCNu64" %"SCNu64,&sequence,&edge);
            if(fields==2&&sequence>r->mock_sequence){
                r->mock_sequence=sequence;
                /* Test transport supplies kernel-like observation timestamps.
                 * A bounded event history models a queued line-event fd. */
                gpio_reference_tracker_observe(&r->mock_tracker,edge&&edge<=now?edge:0,&r->sample);
            }
        }
        fclose(f);
    }else if(errno!=ENOENT)return -1;
    gpio_reference_tracker_expire(&r->mock_tracker,now,&r->sample);
    return 0;
}
static int reference_nearest(const struct external_reference *r,uint64_t mono,unsigned phase,struct gpio_reference_match *match){
    if(!r->active)return 0;
    return r->mock?gpio_reference_tracker_nearest(&r->mock_tracker,mono,phase,match):gpio_reference_nearest(r->device,mono,phase,match);
}
static void reference_close(struct external_reference *r){if(r->device)gpio_reference_close(r->device);r->device=NULL;}
/* Map a recorded edge to an internal rational grid for the generic controller.
 * This private coordinate is not UTC and is never emitted as a timestamp or
 * global frame ID. Physical phase error always uses the original IRQ sample.
 */
static int reference_coordinate(uint64_t capture,const struct gpio_reference_match *match,unsigned fps,uint64_t *coordinate){
    const uint64_t base=1000000000000000000ULL,second=1000000000ULL;
    uint64_t seconds=match->edge.sequence/fps,fraction=match->edge.sequence%fps*second/fps;
    if(seconds>(UINT64_MAX-base)/second)return -1;
    uint64_t value=base+seconds*second;
    if(value>UINT64_MAX-fraction)return -1;value+=fraction;
    uint64_t edge=match->edge.monotonic_ns;
    if(capture>=edge){uint64_t delta=capture-edge;if(value>UINT64_MAX-delta)return -1;value+=delta;}
    else {uint64_t delta=edge-capture;if(value<delta)return -1;value-=delta;}
    *coordinate=value;return 0;
}
static int random_access_frame(const struct media_frame *f,int h265){
    for(size_t i=0;i+4<f->size;i++)if(!f->data[i]&&!f->data[i+1]){
        size_t at=f->data[i+2]==1?i+3:(f->data[i+2]==0&&f->data[i+3]==1?i+4:0);
        if(at&&at<f->size){unsigned type=h265?(f->data[at]>>1)&63:f->data[at]&31;
            if(h265?(type>=16&&type<=21):type==5)return 1;}
    }return 0;
}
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
                   uint64_t last,unsigned errors,int wd,const struct frame_meta *meta,struct media *media,
                   const struct frame_servo *servo,const struct external_reference *reference){
    uint64_t now=cam_now(CLOCK_MONOTONIC);int frozen=now-last>(uint64_t)c->freeze_timeout_ms*1000000;
    struct media_health h;flight_record(FR_HEALTH,FR_ENTER,0);media_health(media,&h);flight_record(FR_HEALTH,FR_EXIT,0);flight_health(h.capture_drops,h.encode_drops,wd>=0);
    snprintf(b,cap,"{\"version\":\""CAM_VERSION"\",\"backend\":\"%s\",\"device_id\":\"%s\",\"uptime_ns\":%"PRIu64","
        "\"frames_encoded\":%"PRIu64",\"pts_discontinuities\":%"PRIu64",\"clients\":%u,\"transport_drops\":%"PRIu64","
        "\"sync_state\":\"%s\",\"clock_offset_ns\":%"PRId64",\"timestamp_valid\":%s,\"media_faults\":%u,"
        "\"frozen\":%s,\"watchdog_active\":%s,\"codec\":\"%s\",\"width\":%u,\"height\":%u,\"fps_target\":%u,"
        "\"capture_drop_count\":%"PRIu64",\"encode_drop_estimate\":%"PRIu64",\"sensor_status\":\"%s\",\"isp_ok\":%s,"
        "\"capture_mode\":\"%s\",\"frame_sync_state\":\"%s\",\"frame_sync_valid\":%s,\"capture_rate_requested\":%.6f,"
        "\"frame_sync_updates\":%"PRIu64",\"external_reference_ready\":%s,\"external_reference_stable\":%s,"
        "\"reference_status\":\"%s\",\"reference_edge_count\":%"PRIu64",\"reference_period_ns\":%"PRIu64","
        "\"reference_age_ns\":%"PRIu64",\"reference_epoch\":%"PRIu64"}",media_name(),c->device_id,now-started,t->frames,
        t->discontinuities,rtsp_clients(rtsp),rtsp_drops(rtsp),sync_name(clock->state),clock->offset,(meta->valid&&clock->state==LOCKED)?"true":"false",errors,
        frozen?"true":"false",wd>=0?"true":"false",c->codec,c->width,c->height,c->fps,h.capture_drops,h.encode_drops,h.sensor_ok?"RUNNING":"FAULT",h.isp_ok?"true":"false",
        c->frame_sync,frame_phase_name(servo->state),(servo->state==PHASE_LOCKED&&meta->frame_sync_valid&&
          (reference->active?reference->sample.stable:clock->state==LOCKED))?"true":"false",servo->rate,servo->updates,
        reference->active?"true":"false",reference->active&&reference->sample.stable?"true":"false",
        reference->active?gpio_reference_status_name(reference->sample.status):"NONE",reference->sample.sequence,reference->sample.period_ns,
        reference->active&&reference->sample.monotonic_ns&&now>=reference->sample.monotonic_ns?now-reference->sample.monotonic_ns:0,reference->sample.generation);
}
static void serve_control(int server,const char *json,const struct frame_meta *m,struct cam_config *c,
                          const char *boot,const struct metadata_ring *ring,struct media *media,const char *config_path,const char *deploy_path,const struct rtsp_server *rtsp){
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
                struct cam_config candidate;char err[256];if(config_load(config_path,&candidate,err,sizeof err)||(deploy_path&&config_apply_deploy(deploy_path,&candidate)))strcpy(out,"{\"error\":\"E_CONFIG\"}\n");
                else if(strcmp(candidate.frame_sync,c->frame_sync)||strcmp(candidate.external_edge,c->external_edge)||candidate.frame_phase_us!=c->frame_phase_us||candidate.frame_tolerance_us!=c->frame_tolerance_us||candidate.frame_sync_gate!=c->frame_sync_gate||
                        (strcmp(c->frame_sync,"off")&&(candidate.exposure_us!=c->exposure_us||candidate.ae_auto!=c->ae_auto||candidate.gain_q10!=c->gain_q10||candidate.gain_auto!=c->gain_auto||candidate.gain_max_q10!=c->gain_max_q10||candidate.digital_gain_max_q10!=c->digital_gain_max_q10||candidate.isp_gain_max_q10!=c->isp_gain_max_q10)))
                    strcpy(out,"{\"restart_required\":true,\"reason\":\"capture configuration applies on service start\"}\n");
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
                snprintf(out,sizeof out,"{\"captured\":%"PRIu64",\"capture_drops\":%"PRIu64",\"encode_drops_estimate\":%"PRIu64",\"sensor_ok\":%s,\"isp_ok\":%s,\"exposure_time_us\":%u,\"gain_q10\":%u,\"digital_gain_q10\":%u,\"isp_gain_q10\":%u,\"average_luma\":%u,\"exposure_level\":%u,\"gain_auto\":%s,\"gain_at_minimum\":%s,\"gain_at_limit\":%s,\"color_temperature\":%u,\"snapshot_state\":%d,\"raw_state\":%d,\"network_carrier\":%d,\"max_rss_kib\":%ld,\"cpu_user_us\":%"PRIu64",\"cpu_system_us\":%"PRIu64",\"rtp_packets\":%"PRIu64",\"rtp_octets\":%"PRIu64",\"rtcp_receiver_reports\":%"PRIu64",\"receiver_jitter_90khz\":%u,\"receiver_cumulative_loss\":%d,\"rtcp_rtt_ns\":%"PRIu64"}\n",h.captured,h.capture_drops,h.encode_drops,h.sensor_ok?"true":"false",h.isp_ok?"true":"false",h.exposure_us,h.gain_q10,h.digital_gain_q10,h.isp_gain_q10,h.average_luma,c->exposure_level,c->gain_auto?"true":"false",(h.isp_ok&&h.gain_q10<=1024&&h.digital_gain_q10<=1024&&h.isp_gain_q10<=1024)?"true":"false",(h.isp_ok&&h.gain_q10>=c->gain_max_q10*95/100&&h.digital_gain_q10>=c->digital_gain_max_q10*95/100&&h.isp_gain_q10>=c->isp_gain_max_q10*95/100)?"true":"false",h.color_temp,h.snapshot_state,h.raw_state,link,usage.ru_maxrss,(uint64_t)usage.ru_utime.tv_sec*1000000+(uint64_t)usage.ru_utime.tv_usec,(uint64_t)usage.ru_stime.tv_sec*1000000+(uint64_t)usage.ru_stime.tv_usec,transport.packets,transport.octets,transport.reports,transport.jitter_90khz,transport.cumulative_loss,transport.rtt_ns);
            }
            else strcpy(out,"{\"error\":\"unknown command\"}\n");
            send(fd,out,strlen(out),MSG_NOSIGNAL);
        }close(fd);
    }
}
int main(int argc,char **argv){
    struct rlimit no_core={0,0};if(setrlimit(RLIMIT_CORE,&no_core))perror("W_CORE_LIMIT");
    const char *config="/etc/camera/camera.conf",*sock=CAM_SOCKET,*fixture=NULL,*deploy=NULL,*diagnostics="/data/config/diagnostics.conf";int check=0;
    for(int i=1;i<argc;i++){
        if(!strcmp(argv[i],"--version")){puts(CAM_VERSION);return 0;}
        else if(!strcmp(argv[i],"--check-config"))check=1;
        else if(!strcmp(argv[i],"-c")&&i+1<argc)config=argv[++i];
        else if(!strcmp(argv[i],"-s")&&i+1<argc)sock=argv[++i];
        else if(!strcmp(argv[i],"--fixture")&&i+1<argc)fixture=argv[++i];
        else if(!strcmp(argv[i],"--deploy")&&i+1<argc)deploy=argv[++i];
        else if(!strcmp(argv[i],"--diagnostics-config")&&i+1<argc)diagnostics=argv[++i];
        else {fprintf(stderr,"usage: camera_service [-c file] [-s socket] [--check-config|--version]\n");return 2;}
    }
    struct cam_config c;char err[256];if(config_load(config,&c,err,sizeof err)){fprintf(stderr,"E_CONFIG %s\n",err);return 2;}
    if(deploy&&(config_apply_deploy(deploy,&c)||config_validate(&c))){fprintf(stderr,"E_DEPLOY_CONFIG %s\n",deploy);return 2;}
    if(check){puts("configuration OK");return 0;}
    char dir[192],path[256],boot[80]="unavailable";if(strlen(sock)>=sizeof dir)return 2;strcpy(dir,sock);char *slash=strrchr(dir,'/');if(!slash)return 2;*slash=0;
    if(mkdir(dir,0755)&&errno!=EEXIST){perror("runtime directory");return diagnostic_exit(1);}
    snprintf(path,sizeof path,"%s/service.lock",dir);int lock=open(path,O_CREAT|O_RDWR|O_CLOEXEC,0600);if(lock<0||flock(lock,LOCK_EX|LOCK_NB)){fprintf(stderr,"E_ALREADY_RUNNING\n");return diagnostic_exit(1);}
    FILE *f=fopen("/proc/sys/kernel/random/boot_id","r");if(f){if(!fgets(boot,sizeof boot,f))strcpy(boot,"unavailable");fclose(f);boot[strcspn(boot,"\r\n")]=0;}
    snprintf(path,sizeof path,"%s/flight-recorder.bin",dir);
    if(flight_open(path,diagnostics,boot))perror("W_FLIGHT_RECORDER_DISABLED");
    int ctl=control_socket(sock);if(ctl<0){perror("E_CONTROL_SOCKET");close(lock);return diagnostic_exit(1);}
    struct rtsp_server *r=rtsp_open(c.rtsp_port,!strcmp(c.codec,"h265"));if(!r){perror("E_RTSP_BIND");close(ctl);unlink(sock);close(lock);return diagnostic_exit(1);}
    signal(SIGTERM,stop);signal(SIGINT,stop);signal(SIGPIPE,SIG_IGN);
    flight_record(FR_MEDIA_INIT,FR_ENTER,0);
    struct media *media=media_open(&c,fixture);flight_record(FR_MEDIA_INIT,FR_EXIT,media?0:-1);if(!media){fprintf(stderr,"E_MEDIA_INIT\n");rtsp_close(r);close(ctl);unlink(sock);close(lock);return diagnostic_exit(1);}
    struct external_reference reference;
    if(reference_open(&reference,&c,fixture)){perror("E_GPIO_REFERENCE");media_close(media);rtsp_close(r);close(ctl);unlink(sock);close(lock);return diagnostic_exit(1);}
    struct watchdog_session watchdog={.fd=-1,.control=-1};
    if(c.watchdog&&strcmp(media_name(),"MOCK_TEST_ONLY")){
        flight_record(FR_WATCHDOG,FR_ENTER,0);
        int acquired=watchdog_acquire(&watchdog,"/dev/watchdog","/proc/1/root/run/rescue/watchdog.sock",&watchdog_system_io);
        flight_record(FR_WATCHDOG,FR_EXIT,acquired?-errno:0);
        if(acquired){
            perror(c.watchdog==1?"E_WATCHDOG_ACQUIRE":"W_WATCHDOG_INACTIVE");
            if(c.watchdog==1){reference_close(&reference);media_close(media);rtsp_close(r);close(ctl);unlink(sock);close(lock);return diagnostic_exit(1);}
        }
    }
    int wd=watchdog.fd;if(wd>=0)flight_watchdog_result(0);
    struct timeline timeline={0};struct frame_meta meta={0};struct clock_model clock={.uncertainty=UINT64_MAX};struct metadata_ring ring={0};uint64_t upper=0;
    struct frame_servo servo;frame_servo_init(&servo,&c);
    struct idr_stagger stagger;idr_stagger_init(&stagger,&c);
    struct service_control remote={.active=&c,.config_path=config,.deploy_path=deploy,.boot=boot,.media=media,.frame=&meta,.servo=&servo,.frames=ring.frame,.frame_count=&ring.count,.frame_capacity=META_CAPACITY};
    rtsp_set_control(r,service_parameters,service_parameters_flushed,&remote);
    rtsp_set_control_cancel(r,service_parameters_cancelled);
    int gate_open=0,await_idr=0;uint64_t capture_observed=0,last_valid_slot=0,reference_generation=0;
    if(lease_sequence(dir,&timeline.seq,&upper)){fprintf(stderr,"E_FRAME_SEQUENCE\n");reference_close(&reference);media_close(media);rtsp_close(r);close(ctl);unlink(sock);close(lock);if(wd>=0)watchdog_finish(&watchdog,0);return diagnostic_exit(1);}
    uint64_t started=cam_now(CLOCK_MONOTONIC),last=started,period=0,hash_changed=started;unsigned errors=0;int rc=0;uint32_t last_hash=0;int content_warning=0;
    struct clock_sample previous_wall={0},wall={0};
    fprintf(stderr,"camera_service "CAM_VERSION" backend=%s rtsp=/live port=%u\n",media_name(),c.rtsp_port);
    while(!stopping){
        uint64_t now=cam_now(CLOCK_MONOTONIC);rtsp_step(r,now);
        if(remote.exposure_fault){fprintf(stderr,"E_ISP_EXPOSURE rollback failed; restarting pipeline\n");rc=1;break;}
        if(rtsp_take_idr_request(r))media_command(media,"idr");
        int refresh=now-period>100000000ULL;
        if(refresh)ptp_read(&clock,dir,now);
        /* Invalidate a stepped clock before capture feedback or frame output,
         * including steps of exactly one frame period (zero phase residual).
         */
        observe_wall(&clock,&previous_wall,&wall);
        struct media_frame frame;int got=media_poll(media,&frame);
        if(got<0){flight_record(FR_VENC_ACQUIRE,FR_ERROR,got);fprintf(stderr,"E_MEDIA_STREAM\n");errors++;rc=1;break;}
        observe_wall(&clock,&previous_wall,&wall);
        if(reference_poll(&reference,cam_now(CLOCK_MONOTONIC))<0){fprintf(stderr,"E_GPIO_REFERENCE_READ\n");errors++;rc=1;break;}
        if(reference.active&&reference.sample.generation!=reference_generation){
            double old_rate=servo.rate;uint64_t updates=servo.updates;
            frame_servo_init(&servo,&c);servo.updates=updates;
            reference_generation=reference.sample.generation;last_valid_slot=0;capture_observed=0;
            if(old_rate!=c.fps){servo.updates++;frame_servo_actuator_result(&servo,media_set_capture_rate(media,c.fps));}
        }
        /* This quality model describes a GPIO phase reference only. It never
         * changes or substitutes the independent PTP/system-clock state. */
        struct clock_model gpio_clock={.state=reference.sample.stable?LOCKED:UNSYNCED};
        const struct clock_model *phase_clock=reference.active?&gpio_clock:&clock;
        frame_servo_clock(&servo,phase_clock);
        if((servo.state==PHASE_WAIT_CLOCK||servo.state==PHASE_WAIT_REFERENCE)&&servo.rate!=c.fps){servo.rate=c.fps;servo.updates++;frame_servo_actuator_result(&servo,media_set_capture_rate(media,c.fps));}
        /* Drive sensor phase from VI observations, before waiting for encoded
         * output. Encoder latency must not become feedback-loop latency.
         */
        if(strcmp(c.frame_sync,"off")){
            struct capture_observation observed;
            if(media_capture_observation(media,&observed)&&observed.serial!=capture_observed){
                capture_observed=observed.serial;
                uint64_t coordinate=0;int correlated=0;
                if(reference.active){
                    struct gpio_reference_match match;
                    int found=reference_nearest(&reference,observed.monotonic_ns,c.frame_phase_us,&match);
                    correlated=found==1&&match.edge.stable&&reference.sample.stable&&
                        !reference_coordinate(observed.monotonic_ns,&match,c.fps,&coordinate);
                }else{coordinate=capture_utc(observed.monotonic_ns,&wall);correlated=coordinate!=0;}
                struct frame_grid ignored;
                if(frame_servo_observe(&servo,coordinate,correlated,phase_clock,&ignored)){
                    int result=media_set_capture_rate(media,servo.rate);frame_servo_actuator_result(&servo,result);
                    if(result)fprintf(stderr,"E_FRAME_SYNC_ACTUATOR result=%d\n",result);
                }
            }
        }
        if(got){
            if(timeline.seq>=upper){flight_record(FR_SEQUENCE,FR_ENTER,0);int leased=lease_sequence(dir,&timeline.seq,&upper);flight_record(FR_SEQUENCE,FR_EXIT,leased);if(leased){flight_record(FR_SEQUENCE,FR_ERROR,leased);media_release(media);rc=1;break;}}
            frame_stamp(&timeline,&meta,frame.pts,cam_now(CLOCK_MONOTONIC),&clock);meta.exposure_us=frame.exposure_us;flight_context(timeline.seq,now);
            if(frame.capture_correlated&&c.capture_pts_assumed&&!meta.discontinuity){
                meta.capture_assumed=1;meta.capture_ns=capture_utc(frame.capture_mono_ns,&wall);
                if(meta.capture_ns){
                    unsigned exposure_budget=frame.exposure_us>remote.exposure_budget_us?frame.exposure_us:remote.exposure_budget_us;
                    meta.monotonic_ns=frame.capture_mono_ns;meta.valid=clock.state==LOCKED;
                    meta.uncertainty=meta.valid?clock.uncertainty+2000000+(uint64_t)exposure_budget*1000:UINT64_MAX;
                }
            }
            struct frame_grid grid={0};
            meta.reference_source=reference.active?REFERENCE_GPIO_MONOTONIC:strcmp(c.frame_sync,"off")?REFERENCE_PTP_UTC:REFERENCE_NONE;
            uint64_t slot=0;int reference_valid=0;
            if(reference.active){
                struct gpio_reference_match match;
                meta.reference_epoch=reference.sample.generation;
                meta.reference_age_ns=reference.sample.monotonic_ns&&now>=reference.sample.monotonic_ns?now-reference.sample.monotonic_ns:0;
                if(frame.capture_correlated&&c.capture_pts_assumed&&!meta.discontinuity&&
                   reference_nearest(&reference,frame.capture_mono_ns,c.frame_phase_us,&match)==1){
                    meta.reference_frame_id=match.edge.sequence;meta.target_capture_mono_ns=match.target_monotonic_ns;
                    meta.capture_phase_error_ns=match.error_ns;slot=match.edge.sequence;
                    reference_valid=reference.sample.stable&&match.edge.stable&&match.edge.generation==reference_generation;
                }
            }else if(!strcmp(c.frame_sync,"software")&&meta.valid){
                if(!frame_grid_nearest(meta.capture_ns,c.fps,c.frame_phase_us,&grid)){
                    meta.utc_frame_id=grid.id;meta.target_capture_ns=grid.target_ns;slot=grid.id;
                    meta.capture_phase_error_ns=grid.error_ns;reference_valid=1;
                }
            }
            meta.frame_phase=servo.state;
            meta.frame_sync_valid=servo.state==PHASE_LOCKED&&reference_valid&&slot>last_valid_slot&&
                meta.capture_phase_error_ns<=(int64_t)c.frame_tolerance_us*1000&&meta.capture_phase_error_ns>=-(int64_t)c.frame_tolerance_us*1000;
            if(meta.frame_sync_valid)last_valid_slot=slot;
            uint32_t hash=2166136261U;size_t stride=frame.size>4096?frame.size/4096:1;for(size_t j=0;j<frame.size;j+=stride)hash=(hash^frame.data[j])*16777619U;
            if(hash!=last_hash){last_hash=hash;hash_changed=now;content_warning=0;}
            else if(!content_warning&&now-hash_changed>2000000000ULL){fprintf(stderr,"W_CONTENT_REPEAT encoded payload repeats; inspect static scene or frozen image\n");content_warning=1;}
            if(observe_wall(&clock,&previous_wall,&wall)){
                meta.sync=clock.state;meta.valid=0;meta.uncertainty=UINT64_MAX;
                if(!reference.active){frame_servo_clock(&servo,&clock);meta.frame_phase=servo.state;meta.frame_sync_valid=0;}
            }
            int is_idr=random_access_frame(&frame,!strcmp(c.codec,"h265"));
            int allow=!strcmp(c.frame_sync,"off")||!c.frame_sync_gate||meta.frame_sync_valid;
            if(allow&&!gate_open){await_idr=1;idr_stagger_init(&stagger,&c);media_command(media,"idr");}
            gate_open=allow;
            if(allow&&await_idr&&is_idr)await_idr=0;
            if(allow&&!await_idr){
                flight_record(FR_RTSP_PUSH,FR_ENTER,0);rtsp_frame(r,frame.data,frame.size,meta.rtp_ts,cam_now(CLOCK_REALTIME));flight_record(FR_RTSP_PUSH,FR_EXIT,0);meta.send_ns=cam_now(CLOCK_MONOTONIC);
                if(idr_stagger_observe(&stagger,slot,meta.frame_sync_valid,is_idr))media_command(media,"idr");
            }
            media_release(media);last=now;
            ring.frame[ring.count++%META_CAPACITY]=meta;
        }
        if(refresh){
            frame_servo_clock(&servo,phase_clock);
            char json[2048];status(json,sizeof json,&c,&timeline,&clock,r,started,last,errors,wd,&meta,media,&servo,&reference);snprintf(remote.status,sizeof remote.status,"%s",json);flight_record(FR_IPC,FR_ENTER,0);serve_control(ctl,json,&meta,&c,boot,&ring,media,config,deploy,r);flight_record(FR_IPC,FR_EXIT,0);period=now;
            if(wd>=0&&now-last<1000000000ULL&&timeline.seq){flight_record(FR_WATCHDOG,FR_ENTER,0);int fed=watchdog_feed(&watchdog);flight_record(FR_WATCHDOG,FR_EXIT,fed?-errno:0);flight_watchdog_result(fed);if(fed){flight_record(FR_WATCHDOG,FR_ERROR,-errno);perror("E_WATCHDOG_KEEPALIVE");rc=1;break;}}
            if(now-last>(uint64_t)c.freeze_timeout_ms*1000000){fprintf(stderr,"E_VIDEO_FREEZE no encoded frames; restarting pipeline\n");rc=1;break;}
        }
        struct timespec delay={0,1000000};nanosleep(&delay,NULL);
    }
    reference_close(&reference);flight_record(FR_MEDIA_CLOSE,FR_ENTER,0);media_close(media);flight_record(FR_MEDIA_CLOSE,FR_EXIT,0);rtsp_close(r);close(ctl);unlink(sock);close(lock);
    if(wd>=0){flight_record(FR_WATCHDOG,FR_ENTER,0);int released=watchdog_finish(&watchdog,!rc);flight_record(FR_WATCHDOG,FR_EXIT,released?-errno:0);if(released){flight_record(FR_WATCHDOG,FR_ERROR,-errno);perror("E_WATCHDOG_RELEASE");rc=1;}}return diagnostic_exit(rc);
}
