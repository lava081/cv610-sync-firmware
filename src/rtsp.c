/* SPDX-License-Identifier: MIT
 * Independent RTSP 1.0 / RFC 3550, 6184, 7798 implementation.
 * One access unit per input; bounded sockets, buffers and client count.
 */
#define _GNU_SOURCE
#include "camera.h"
#include "rtsp_control.h"
#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/random.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define MAX_CLIENTS 4
struct client {
    int fd,udp[2],playing,setup,tcp,channel,waiting_random_access;
    struct sockaddr_in peer,dst[2];
    char request[8192],session[24];size_t used;
    char response[16384];size_t response_size,response_sent;int control_flush;
    uint16_t seq;uint32_t ssrc,packets,octets;
    uint64_t active,last_sr;uint32_t last_ts;uint64_t last_real;
    struct rtsp_server *owner;
};
struct rtsp_server {rtsp_control_authorizer authorize;rtsp_control_handler control;rtsp_control_flushed flushed,cancelled;void *control_context;int fd,h265,need_idr;struct client c[MAX_CLIENTS];uint64_t drops;struct transport_stats stats;};
static uint32_t random32(void){uint32_t n;if(getrandom(&n,sizeof n,0)!=(ssize_t)sizeof n)n=(uint32_t)(cam_now(CLOCK_MONOTONIC)^getpid());return n;}
static int random_access_au(const uint8_t *data,size_t size,int h265){
    for(size_t i=0;i+3<size;i++){
        if(data[i]||data[i+1])continue;
        size_t at=data[i+2]==1?i+3:(data[i+2]==0&&data[i+3]==1?i+4:0);
        if(!at||at>=size||(data[at]&0x80))continue;
        if(h265){
            if(at+1>=size||!(data[at+1]&7))continue;
            unsigned type=(data[at]>>1)&63;
            if(type>=16&&type<=21)return 1; /* BLA, IDR or CRA. */
        }else if((data[at]&31)==5)return 1;
    }return 0;
}
static void be32(uint8_t *p,uint32_t n){p[0]=n>>24;p[1]=n>>16;p[2]=n>>8;p[3]=n;}
static void close_client(struct client *c){if(c->control_flush&&c->owner&&c->owner->cancelled)c->owner->cancelled(c->owner->control_context);if(c->fd>=0)close(c->fd);for(int i=0;i<2;i++)if(c->udp[i]>=0)close(c->udp[i]);memset(c,0,sizeof *c);c->fd=c->udp[0]=c->udp[1]=-1;}
static int send_all(int fd,const void *d,size_t n){ssize_t k=send(fd,d,n,MSG_DONTWAIT|MSG_NOSIGNAL);return k==(ssize_t)n?0:-1;}
static int packet(struct client *c,const uint8_t *d,size_t n,int rtcp){
    if(c->tcp){uint8_t b[1504];if(n>1500)return -1;b[0]='$';b[1]=c->channel+rtcp;b[2]=n>>8;b[3]=n;memcpy(b+4,d,n);return send_all(c->fd,b,n+4);}
    return sendto(c->udp[rtcp],d,n,MSG_DONTWAIT|MSG_NOSIGNAL,(struct sockaddr*)&c->dst[rtcp],sizeof c->dst[rtcp])==(ssize_t)n?0:-1;
}
static int emit(void *ctx,const uint8_t *d,size_t n){struct client *c=ctx;if(packet(c,d,n,0))return -1;c->packets++;c->octets+=n-12;c->owner->stats.packets++;c->owner->stats.octets+=n-12;return 0;}
static uint32_t read32(const uint8_t *p){return (uint32_t)p[0]<<24|(uint32_t)p[1]<<16|(uint32_t)p[2]<<8|p[3];}
static void receiver_report(struct client *c,const uint8_t *data,size_t size){
    for(size_t at=0;at+4<=size;){
        const uint8_t *p=data+at;size_t n=((size_t)p[2]*256+p[3]+1)*4;if((p[0]>>6)!=2||n<4||n>size-at)return;
        unsigned blocks=p[0]&31;size_t base=p[1]==201?8:p[1]==200?28:n;
        if((p[1]==201||p[1]==200)&&base<=n)for(unsigned i=0;i<blocks&&base+24<=n;i++,base+=24){
            const uint8_t *block=p+base;if(read32(block)!=c->ssrc)continue;
            struct transport_stats *st=&c->owner->stats;st->reports++;st->jitter_90khz=read32(block+12);
            uint32_t lost=(uint32_t)block[5]<<16|(uint32_t)block[6]<<8|block[7];st->cumulative_loss=(int32_t)(lost&0x800000?lost|0xff000000:lost);
            uint32_t lsr=read32(block+16),dlsr=read32(block+20);if(lsr){uint64_t now=cam_now(CLOCK_REALTIME);uint32_t short_ntp=(uint32_t)((now/1000000000+2208988800ULL)<<16)|((uint32_t)(((now%1000000000)<<32)/1000000000)>>16);uint32_t delta=short_ntp-lsr-dlsr;if(delta<60U*65536)st->rtt_ns=(uint64_t)delta*1000000000/65536;}
        }at+=n;
    }
}
static int header(const char *req,const char *key,char *out,size_t cap){
    int found=0;size_t k=strlen(key);const char *p=strstr(req,"\r\n");if(!p)return 0;
    while(*(p+=2)&&*p!='\r'){
        const char *end=strstr(p,"\r\n");if(!end)return 0;
        if((size_t)(end-p)>k&&p[k]==':'&&!strncasecmp(p,key,k)){
            p+=k+1;while(p<end&&isspace((unsigned char)*p))p++;size_t n=end-p;if(n>=cap)return -1;
            if(found)return -1;memcpy(out,p,n);out[n]=0;found=1;
        }p=end;
    }return found;
}
static int flush_response(struct client *c){
    while(c->response_sent<c->response_size){
        ssize_t n=send(c->fd,c->response+c->response_sent,c->response_size-c->response_sent,MSG_DONTWAIT|MSG_NOSIGNAL);
        if(n<0&&(errno==EAGAIN||errno==EWOULDBLOCK||errno==EINTR))return 0;
        if(n<=0)return -1;c->response_sent+=(size_t)n;
    }
    c->response_size=c->response_sent=0;
    if(c->control_flush){c->control_flush=0;if(c->owner->flushed)c->owner->flushed(c->owner->control_context);}
    return 0;
}
static int reply(struct client *c,int code,const char *reason,const char *cseq,const char *extra,const char *body){
    if(c->response_size)return -1;
    int n=snprintf(c->response,sizeof c->response,"RTSP/1.0 %d %s\r\nCSeq: %s\r\nServer: cam/" CAM_VERSION "\r\n%sContent-Length: %zu\r\n\r\n%s",code,reason,cseq,extra?extra:"",body?strlen(body):0,body?body:"");
    if(n<0||n>=(int)sizeof c->response)return -1;
    c->response_size=(size_t)n;c->response_sent=0;return 0;
}
static int number(const char *v,unsigned max,unsigned *n){if(!isdigit((unsigned char)*v))return -1;char *e;unsigned long u=strtoul(v,&e,10);if(*e||u>max)return -1;*n=u;return 0;}
static int path_ok(const char *url){const char *p=url;if(!strncmp(p,"rtsp://",7)){p=strchr(p+7,'/');if(!p)return 0;}return !strcmp(p,"/live")||!strcmp(p,"/live/")||!strcmp(p,"/live/trackID=0");}
static int udp_socket(struct sockaddr_in *bound){int fd=socket(AF_INET,SOCK_DGRAM|SOCK_NONBLOCK|SOCK_CLOEXEC,0);if(fd<0)return -1;*bound=(struct sockaddr_in){.sin_family=AF_INET};socklen_t n=sizeof *bound;if(bind(fd,(void*)bound,n)||getsockname(fd,(void*)bound,&n)){close(fd);return -1;}return fd;}
static int setup(struct client *c,const char *t,char *extra,size_t cap){
    unsigned a,b;char tail;struct sockaddr_in bindaddr[2];
    if(c->setup)return 455;
    if(!strncmp(t,"RTP/AVP/TCP",11)){
        const char *p=strstr(t,"interleaved=");if(!p||sscanf(p+12,"%u-%u%c",&a,&b,&tail)<2||a>254||b!=a+1)return 461;
        c->tcp=1;c->channel=a;
        snprintf(extra,cap,"Session: %s;timeout=60\r\nTransport: RTP/AVP/TCP;unicast;interleaved=%u-%u\r\n",c->session,a,b);
    }else if(!strncmp(t,"RTP/AVP",7)&&!strstr(t,"multicast")){
        const char *p=strstr(t,"client_port=");if(!p||sscanf(p+12,"%u-%u%c",&a,&b,&tail)<2||!a||a>65534||b!=a+1)return 461;
        for(int i=0;i<2;i++){c->udp[i]=udp_socket(&bindaddr[i]);if(c->udp[i]<0){for(int j=0;j<=i;j++){if(c->udp[j]>=0)close(c->udp[j]);c->udp[j]=-1;}return 500;}c->dst[i]=c->peer;c->dst[i].sin_port=htons(i?b:a);}
        snprintf(extra,cap,"Session: %s;timeout=60\r\nTransport: RTP/AVP;unicast;client_port=%u-%u;server_port=%u-%u\r\n",c->session,a,b,ntohs(bindaddr[0].sin_port),ntohs(bindaddr[1].sin_port));
    }else return 461;
    c->setup=1;return 200;
}
static int request(struct rtsp_server *s,struct client *c,const char *req,const char *body,size_t body_length){
    char method[32],url[512],version[32],cseq[32],value[512],extra[1024]="";unsigned q;
    if(sscanf(req,"%31s %511s %31s",method,url,version)!=3||strcmp(version,"RTSP/1.0")||header(req,"CSeq",cseq,sizeof cseq)!=1||number(cseq,2147483647,&q))return -1;
    if(!strcmp(method,"OPTIONS"))return reply(c,200,"OK",cseq,"Public: OPTIONS, DESCRIBE, SETUP, PLAY, PAUSE, GET_PARAMETER, SET_PARAMETER, TEARDOWN\r\n",NULL);
    if(!path_ok(url))return reply(c,404,"Not Found",cseq,NULL,NULL);
    if(!strcmp(method,"DESCRIBE")){
        char sdp[1024];snprintf(sdp,sizeof sdp,"v=0\r\no=- 0 0 IN IP4 0.0.0.0\r\ns=CV610 camera\r\nt=0 0\r\na=control:*\r\nm=video 0 RTP/AVP 96\r\nc=IN IP4 0.0.0.0\r\na=rtpmap:96 %s/90000\r\n%s\na=control:trackID=0\r\n",s->h265?"H265":"H264",s->h265?"a=fmtp:96 sprop-max-don-diff=0\r":"a=fmtp:96 packetization-mode=1\r");
        /* Content-Base must be an absolute URI for track URL resolution. */
        if(!strncmp(url,"rtsp://",7))snprintf(extra,sizeof extra,"Content-Type: application/sdp\r\nContent-Base: %s%s\r\n",url,url[strlen(url)-1]=='/'?"":"/");
        else strcpy(extra,"Content-Type: application/sdp\r\n");
        return reply(c,200,"OK",cseq,extra,sdp);
    }
    if(!strcmp(method,"GET_PARAMETER")||!strcmp(method,"SET_PARAMETER")){
        /* Device controls have no media-session prerequisite. Empty GET remains
         * an ordinary RTSP keepalive, including for existing playback clients. */
        int get=!strcmp(method,"GET_PARAMETER");
        if(get&&!body_length)return reply(c,200,"OK",cseq,NULL,NULL);
        if(header(req,"Content-Type",value,sizeof value)!=1||strcasecmp(value,"text/parameters"))return reply(c,415,"Unsupported Media Type",cseq,NULL,NULL);
        if(!get){
            char authorization[264];
            if(header(req,"Authorization",authorization,sizeof authorization)!=1||strncmp(authorization,"Bearer ",7)||!authorization[7]||strchr(authorization+7,' ')||!s->authorize||!s->authorize(s->control_context,authorization+7))
                return reply(c,401,"Unauthorized",cseq,"WWW-Authenticate: Bearer realm=\"camera-control\"\r\n",NULL);
        }
        if(!s->control)return reply(c,501,"Not Implemented",cseq,NULL,NULL);
        for(size_t i=0;i<body_length;i++){
            unsigned char ch=(unsigned char)body[i];
            if((ch<32&&ch!='\r'&&ch!='\n'&&ch!='\t')||ch>126)return reply(c,400,"Bad Request",cseq,NULL,NULL);
        }
        char output[12288]={0};int code=s->control(s->control_context,method,body,body_length,output,sizeof output);
        if(code!=200&&code!=400&&code!=451&&code!=455&&code!=500&&code!=503)code=500;
        output[sizeof output-1]=0;
        int rc=reply(c,code,code==200?"OK":code==451?"Parameter Not Understood":code==455?"Method Not Valid in This State":code==503?"Service Unavailable":code==500?"Internal Server Error":"Bad Request",cseq,"Content-Type: application/json\r\n",output);
        if(!rc&&code==200&&!get)c->control_flush=1;
        return rc;
    }
    if(!strcmp(method,"SETUP")){
        if(header(req,"Transport",value,sizeof value)!=1)return reply(c,461,"Unsupported Transport",cseq,NULL,NULL);
        int rc=setup(c,value,extra,sizeof extra);return reply(c,rc,rc==200?"OK":"Unsupported Transport",cseq,extra,NULL);
    }
    if(!c->setup||header(req,"Session",value,sizeof value)!=1)return reply(c,454,"Session Not Found",cseq,NULL,NULL);
    char *semi=strchr(value,';');if(semi)*semi=0;
    if(strcmp(value,c->session))return reply(c,454,"Session Not Found",cseq,NULL,NULL);
    snprintf(extra,sizeof extra,"Session: %s\r\n",c->session);
    if(!strcmp(method,"PLAY")){c->playing=1;c->waiting_random_access=1;s->need_idr=1;return reply(c,200,"OK",cseq,extra,NULL);}
    if(!strcmp(method,"PAUSE")){c->playing=0;return reply(c,200,"OK",cseq,extra,NULL);}
    if(!strcmp(method,"TEARDOWN")){reply(c,200,"OK",cseq,extra,NULL);flush_response(c);return -1;}
    return reply(c,405,"Method Not Allowed",cseq,NULL,NULL);
}
struct rtsp_server *rtsp_open(unsigned port,int h265){
    struct rtsp_server *s=calloc(1,sizeof *s);if(!s)return NULL;s->fd=-1;s->h265=h265;
    for(int i=0;i<MAX_CLIENTS;i++)s->c[i].fd=s->c[i].udp[0]=s->c[i].udp[1]=-1;
    s->fd=socket(AF_INET,SOCK_STREAM|SOCK_NONBLOCK|SOCK_CLOEXEC,0);if(s->fd<0)goto fail;
    int yes=1;setsockopt(s->fd,SOL_SOCKET,SO_REUSEADDR,&yes,sizeof yes);
#ifdef CAM_RTSP_TEST_LOOPBACK
    /* MOCK/test executables are isolated from the production listener. */
    const uint32_t listen_address=htonl(INADDR_LOOPBACK);
#else
    const uint32_t listen_address=INADDR_ANY;
#endif
    struct sockaddr_in a={.sin_family=AF_INET,.sin_addr.s_addr=listen_address,.sin_port=htons(port)};
    if(bind(s->fd,(void*)&a,sizeof a)||listen(s->fd,MAX_CLIENTS))goto fail;return s;
fail:rtsp_close(s);return NULL;
}
void rtsp_step(struct rtsp_server *s,uint64_t now){
    for(int j=0;j<8;j++){
        struct sockaddr_in peer;socklen_t len=sizeof peer;int fd=accept4(s->fd,(void*)&peer,&len,SOCK_NONBLOCK|SOCK_CLOEXEC);if(fd<0)break;
        int i;for(i=0;i<MAX_CLIENTS;i++)if(s->c[i].fd<0)break;
        if(i==MAX_CLIENTS){close(fd);s->drops++;continue;}
        struct client *c=&s->c[i];c->owner=s;c->fd=fd;c->peer=peer;c->active=now;c->ssrc=random32();c->seq=random32();snprintf(c->session,sizeof c->session,"%08x",random32());
        int size=128*1024;setsockopt(fd,SOL_SOCKET,SO_SNDBUF,&size,sizeof size);
    }
    for(int i=0;i<MAX_CLIENTS;i++){
        struct client *c=&s->c[i];if(c->fd<0)continue;
        if(flush_response(c)){close_client(c);continue;}
        if(c->response_size)continue;
        if(now-c->active>60000000000ULL){close_client(c);continue;}
        ssize_t n=recv(c->fd,c->request+c->used,sizeof c->request-c->used-1,MSG_DONTWAIT);
        if(!n||(n<0&&errno!=EAGAIN&&errno!=EWOULDBLOCK&&errno!=EINTR)){close_client(c);continue;}
        if(n>0){c->used+=n;c->active=now;}
        c->request[c->used]=0;
        while(c->used&&!c->response_size){
            size_t consumed=0;
            if(c->request[0]=='$'){
                if(c->used<4)break;consumed=4+((unsigned char)c->request[2]*256)+(unsigned char)c->request[3];if(consumed>sizeof c->request){close_client(c);break;}if(c->used<consumed)break;
                if(c->setup&&c->tcp&&(unsigned char)c->request[1]==c->channel+1)receiver_report(c,(uint8_t*)c->request+4,consumed-4);
            }else{
                char *end=strstr(c->request,"\r\n\r\n");if(!end){if(c->used>=sizeof c->request-1)close_client(c);break;}
                consumed=(size_t)(end-c->request)+4;char cl[32];int h=header(c->request,"Content-Length",cl,sizeof cl);unsigned body=0;
                if(h<0||(h==1&&number(cl,1024,&body))){close_client(c);break;}
                if(c->used<consumed+body)break;
                char content[1025];memcpy(content,c->request+consumed,body);content[body]=0;
                char save=c->request[consumed];c->request[consumed]=0;int rc=request(s,c,c->request,content,body);c->request[consumed]=save;consumed+=body;
                if(rc){close_client(c);break;}
            }
            memmove(c->request,c->request+consumed,c->used-consumed);c->used-=consumed;c->request[c->used]=0;
        }
        if(c->fd>=0&&flush_response(c)){close_client(c);continue;}
        if(c->fd>=0&&c->setup&&!c->tcp){uint8_t b[1500];struct sockaddr_in from;socklen_t length=sizeof from;ssize_t received=recvfrom(c->udp[1],b,sizeof b,MSG_DONTWAIT,(void*)&from,&length);if(received>0&&from.sin_addr.s_addr==c->peer.sin_addr.s_addr&&from.sin_port==c->dst[1].sin_port){c->active=now;receiver_report(c,b,received);}}
    }
}
void rtsp_frame(struct rtsp_server *s,const uint8_t *d,size_t n,uint32_t ts,uint64_t real){
    int random_access=-1;
    for(int i=0;i<MAX_CLIENTS;i++){
        struct client *c=&s->c[i];if(c->fd<0||!c->playing||c->response_size)continue;
        if(c->waiting_random_access){
            if(random_access<0)random_access=random_access_au(d,n,s->h265);
            /* An IDR request is asynchronous: predicted frames may still
             * arrive first. Gate this client only, including sender reports.
             */
            if(!random_access)continue;
            c->waiting_random_access=0;
        }
        if(rtp_packetize(d,n,s->h265,ts,&c->seq,c->ssrc,emit,c)<0){s->drops++;close_client(c);continue;}
        c->last_ts=ts;c->last_real=real;
        if(real/1000000000ULL!=c->last_sr){
            /* SR maps the most recently sent RTP sample to its wall-clock estimate.
               This is a send-time estimate, not an exposure timestamp. */
            /* Compound RTCP: Sender Report + SDES/CNAME, RFC3550 6.1. */
            uint8_t sr[52]={0x80,200,0,6};be32(sr+4,c->ssrc);be32(sr+8,(uint32_t)(real/1000000000ULL+2208988800ULL));be32(sr+12,(uint32_t)(((real%1000000000ULL)<<32)/1000000000ULL));be32(sr+16,ts);be32(sr+20,c->packets);be32(sr+24,c->octets);
            sr[28]=0x81;sr[29]=202;sr[31]=5;be32(sr+32,c->ssrc);sr[36]=1;sr[37]=12;memcpy(sr+38,"cv610-camera",12);
            if(packet(c,sr,sizeof sr,1)){s->drops++;close_client(c);}else c->last_sr=real/1000000000ULL;
        }
    }
}
void rtsp_close(struct rtsp_server *s){if(!s)return;for(int i=0;i<MAX_CLIENTS;i++)close_client(&s->c[i]);if(s->fd>=0)close(s->fd);free(s);}
unsigned rtsp_clients(const struct rtsp_server *s){unsigned n=0;for(int i=0;i<MAX_CLIENTS;i++)if(s->c[i].fd>=0)n++;return n;}
uint64_t rtsp_drops(const struct rtsp_server *s){return s->drops;}
int rtsp_take_idr_request(struct rtsp_server *s){int value=s->need_idr;s->need_idr=0;return value;}
void rtsp_stats(const struct rtsp_server *s,struct transport_stats *stats){*stats=s->stats;}

void rtsp_set_control(struct rtsp_server *s,rtsp_control_handler handler,rtsp_control_flushed flushed,void *context){s->control=handler;s->flushed=flushed;s->control_context=context;}

void rtsp_set_control_authorizer(struct rtsp_server *s,rtsp_control_authorizer authorizer){s->authorize=authorizer;}

void rtsp_set_control_cancel(struct rtsp_server *s,rtsp_control_flushed cancelled){s->cancelled=cancelled;}
