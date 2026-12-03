/* SPDX-License-Identifier: MIT */
#define _POSIX_C_SOURCE 200809L
#include "camera.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
struct sink {uint8_t data[20000];size_t n;unsigned count,markers;uint16_t last;int h265;};
static int collect(void *ctx,const uint8_t *p,size_t n){
    struct sink *s=ctx;assert(n<=1400&&n>=13);assert(p[0]==0x80);assert(p[1]%128==96);
    uint16_t seq=(uint16_t)(p[2]*256+p[3]);if(s->count)assert(seq==(uint16_t)(s->last+1));s->last=seq;s->count++;s->markers+=(p[1]&0x80)!=0;
    size_t at=12;int type=s->h265?(p[12]>>1)&63:p[12]&31;
    if((!s->h265&&type==28)||(s->h265&&type==49)){
        if(s->h265){if(p[14]&0x80){s->data[s->n++]=(p[12]&0x81)|((p[14]&63)<<1);s->data[s->n++]=p[13];}at=15;}
        else{if(p[13]&0x80)s->data[s->n++]=(p[12]&0xe0)|(p[13]&31);at=14;}
    }
    memcpy(s->data+s->n,p+at,n-at);s->n+=n-at;return 0;
}
int main(void){
    for(int h=0;h<2;h++){
        uint8_t data[10004]={0,0,0,1};for(size_t i=4;i<sizeof data;i++)data[i]=(uint8_t)(i%250+3);
        data[4]=h?0x26:0x65;data[5]=1;struct sink s={.h265=h};uint16_t seq=65534;
        assert(rtp_packetize(data,sizeof data,h,123456,&seq,1,collect,&s)>1);
        assert(s.n==10000&&!memcmp(s.data,data+4,10000)&&s.markers==1);
    }
    uint8_t multi[]={0,0,1,0x67,9,9,0,0,0,1,0x68,8,8,0,0,1,0x65,7,7};struct sink s={0};uint16_t seq=0;
    assert(rtp_packetize(multi,sizeof multi,0,0,&seq,1,collect,&s)==3&&s.markers==1);
    struct clock_model c={.uncertainty=UINT64_MAX};for(int i=1;i<=5;i++)clock_update(&c,i*1000000000ULL,1,-999,2000000,1);assert(c.state==LOCKED);
    clock_expire(&c,9000000001ULL);assert(c.state==HOLDOVER);clock_expire(&c,40000000000ULL);assert(c.state==UNSYNCED);
    clock_update(&c,41000000000ULL,1,2000001,2000000,1);assert(c.state==FAULT);
    clock_update(&c,42000000000ULL,1,0,2000000,0);assert(c.state==UNSYNCED);
    struct timeline t={0};struct frame_meta m;
    frame_stamp(&t,&m,1000000,50,&c);assert(m.seq==1&&m.capture_ns==0&&!m.valid&&m.rtp_ts==90000);
    frame_stamp(&t,&m,1033333,60,&c);assert(m.rtp_ts==92999);frame_stamp(&t,&m,1033333,70,&c);assert(m.discontinuity&&t.discontinuities==1&&m.seq==3);
    struct timeline continuous={0};
    frame_stamp(&continuous,&m,1000000,600,&c);
    frame_stamp(&continuous,&m,11000000,700,&c);assert(!m.discontinuity);
    frame_stamp(&continuous,&m,21000001,800,&c);assert(m.discontinuity&&continuous.discontinuities==1);
    char json[2048];frame_json(json,sizeof json,&m,"test","boot");assert(strstr(json,"\"timestamp_valid\":false"));
    assert(strstr(json,"\"clock_uncertainty_estimated\":true")&&strstr(json,"\"clock_error_bound_valid\":false"));
    struct cam_config cfg,reloaded;config_defaults(&cfg);assert(config_set(&cfg,"fps","0"));assert(config_set(&cfg,"codec","jpeg"));assert(config_set(&cfg,"ip","1;reboot"));assert(config_set(&cfg,"device_id","$(id)"));assert(config_set(&cfg,"wat","1"));assert(!config_set(&cfg,"fps","25"));
    char path[]="/tmp/cam-config-XXXXXX";int fd=mkstemp(path);assert(fd>=0);close(fd);assert(!config_save(path,&cfg));char err[256];assert(!config_load(path,&reloaded,err,sizeof err));assert(reloaded.fps==25);unlink(path);
    puts("PASS core: RTP H264/H265 reassembly, marker, sequence wrap, PTP state, PTS discontinuity, atomic config");return 0;
}
