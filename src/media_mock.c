/* SPDX-License-Identifier: MIT */
/* host/QEMU tests only, never production backend. */
#define _GNU_SOURCE
#define _POSIX_C_SOURCE 200809L
#include "camera.h"
#include "flight_recorder.h"
#include <signal.h>
#include <sys/mman.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
struct media {uint8_t *data;size_t n;uint64_t next,seq,capture_mono;double fps;unsigned test_fault;struct cam_config config;struct media_health health;};
struct media *media_open(const struct cam_config *c,const char *fixture){
    if(!fixture)return NULL;FILE *f=fopen(fixture,"rb");if(!f)return NULL;
    struct media *m=calloc(1,sizeof *m);if(!m){fclose(f);return NULL;}
    m->data=malloc(CAM_MAX_FRAME);if(!m->data){fclose(f);free(m);return NULL;}
    m->n=fread(m->data,1,CAM_MAX_FRAME,f);int extra=fgetc(f);fclose(f);
    if(!m->n||extra!=EOF){media_close(m);return NULL;}
    /* Test backend only: a sibling .fault file requests a guest-originated
     * signal after ten frames, for end-to-end recorder tests under QEMU.
     * No such trigger is compiled into the production MPP backend or RPC. */
    char fault_path[1024];int length=snprintf(fault_path,sizeof fault_path,"%s.fault",fixture);
    if(length>0&&length<(int)sizeof fault_path){FILE *fault=fopen(fault_path,"r");if(fault){char kind[16]={0};if(fgets(kind,sizeof kind,fault)){if(!strcmp(kind,"ABRT\n"))m->test_fault=1;else if(!strcmp(kind,"SEGV\n"))m->test_fault=2;}fclose(fault);}}
    m->fps=c->fps;m->config=*c;m->next=cam_now(CLOCK_MONOTONIC);return m;
}
int media_poll(struct media *m,struct media_frame *f){
    /* A full VI frame becomes observable after its readout interval. Keep
     * the original capture deadline/PTS; delaying observation must not relabel
     * an arbitrary frame as if it had been captured at a reference edge.
     */
    uint64_t period=(uint64_t)(1000000000.0/m->fps),now=cam_now(CLOCK_MONOTONIC);
    if(now<m->next||now-m->next<period)return 0;
    if(m->test_fault&&m->seq==10){
        flight_record(FR_VENC_ACQUIRE,FR_ENTER,0);
        if(m->test_fault==1)raise(SIGABRT);
        else{void *forbidden=mmap(NULL,4096,PROT_NONE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0);if(forbidden!=MAP_FAILED)*(volatile unsigned char *)forbidden=1;else raise(SIGSEGV);}
    }
    uint64_t captured=m->next;m->next+=period;
    m->capture_mono=captured;m->seq++;
    *f=(struct media_frame){.data=m->data,.size=m->n,.pts=captured/1000,.capture_mono_ns=captured,.exposure_us=m->config.exposure_us,.capture_correlated=1};m->health.captured++;m->health.last_capture_ns=now;return 1;
}
int media_capture_observation(struct media *m,struct capture_observation *observation){
    if(!m->seq)return 0;*observation=(struct capture_observation){.serial=m->seq,.monotonic_ns=m->capture_mono};return 1;
}
void media_release(struct media *m){(void)m;}
void media_close(struct media *m){if(m){free(m->data);free(m);}}
const char *media_name(void){return "MOCK_TEST_ONLY";}
int media_apply(struct media *m,const struct cam_config *c){m->config=*c;m->fps=c->fps;return 0;}
int media_set_fixed_exposure(struct media *m, const struct cam_config *c)
{
    m->config.exposure_level = c->exposure_level;
    m->config.exposure_us = c->exposure_us;
    return 0;
}
int media_set_capture_rate(struct media *m,double fps){if(fps<2.5||fps>30)return -1;m->fps=45000.0/(unsigned)(45000.0/fps);return 0;}
int media_command(struct media *m,const char *cmd){if(!strcmp(cmd,"idr"))return 0;if(!strcmp(cmd,"snapshot")){m->health.snapshot_state=2;return 0;}if(!strcmp(cmd,"raw")){m->health.raw_state=2;return 0;}return -1;}
void media_health(struct media *m,struct media_health *h){*h=m->health;h->sensor_ok=h->isp_ok=1;h->exposure_us=m->config.exposure_us;h->gain_q10=m->config.gain_q10;h->digital_gain_q10=h->isp_gain_q10=1024;h->color_temp=5000;}
