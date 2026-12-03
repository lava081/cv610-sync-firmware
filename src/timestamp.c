/* SPDX-License-Identifier: MIT */
#define _POSIX_C_SOURCE 200809L
#include "camera.h"
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
uint64_t cam_now(int id) { struct timespec t; if(clock_gettime(id,&t))return 0; return (uint64_t)t.tv_sec*1000000000ULL+t.tv_nsec; }
const char *sync_name(enum sync_state s) { static const char *n[]={"UNSYNCED","SYNCING","LOCKED","HOLDOVER","FAULT"};return s<=FAULT?n[s]:"FAULT"; }
void clock_update(struct clock_model *c,uint64_t mono,int slave,int64_t offset,uint64_t limit,int confirmed) {
    c->last_sample=mono;c->offset=offset;
    uint64_t absval=offset<0?(uint64_t)(-(offset+1))+1:(uint64_t)offset;
    c->uncertainty=absval;
    if(!slave||!confirmed){c->good_samples=0;c->state=c->state==LOCKED||c->state==HOLDOVER?HOLDOVER:UNSYNCED;return;}
    if(absval>limit){c->good_samples=0;c->state=FAULT;return;}
    if(c->good_samples<5)c->good_samples++;
    c->state=c->good_samples>=5?LOCKED:SYNCING;
}
void clock_expire(struct clock_model *c,uint64_t mono) {
    if(!c->last_sample)return;
    uint64_t age=mono-c->last_sample;
    if(age>3000000000ULL){c->good_samples=0;c->state=age>30000000000ULL?UNSYNCED:HOLDOVER;c->uncertainty=UINT64_MAX;}
}
void frame_stamp(struct timeline *t,struct frame_meta *m,uint64_t raw,uint64_t mono,const struct clock_model *c) {
    memset(m,0,sizeof *m);m->seq=++t->seq;t->frames++;m->raw_pts=raw;m->monotonic_ns=mono;m->encode_ns=mono;
    m->sync=c->state;m->offset=c->offset;m->uncertainty=UINT64_MAX;
    /* SDK examples treat VENC PTS as microseconds. Physical origin is unverified.
       RTP is only a media clock; capture_ns stays 0 until exposure mapping is proven. */
    if(t->initialized&&raw<=t->last_pts){m->discontinuity=1;t->discontinuities++;t->rtp+=3000;}
    else if(t->initialized){uint64_t delta=raw-t->last_pts;if(delta>10000000){m->discontinuity=1;t->discontinuities++;t->rtp+=3000;}else t->rtp+=(uint32_t)((raw/1000000*90000+(raw%1000000)*9/100)-(t->last_pts/1000000*90000+(t->last_pts%1000000)*9/100));}
    else {t->initialized=1;t->rtp=(uint32_t)(raw/1000000*90000+(raw%1000000)*9/100);}
    t->last_pts=raw;m->rtp_ts=t->rtp;
}
int frame_json(char *b,size_t n,const struct frame_meta *m,const char *d,const char *boot) {
    return snprintf(b,n,"{\"device_id\":\"%s\",\"boot_id\":\"%s\",\"frame_seq\":%"PRIu64",\"raw_pts\":%"PRIu64","
        "\"capture_timestamp_ns\":%"PRIu64",\"monotonic_timestamp_ns\":%"PRIu64",\"encode_timestamp_ns\":%"PRIu64","
        "\"send_timestamp_ns\":%"PRIu64",\"rtp_timestamp\":%u,\"clock_offset_ns\":%"PRId64","
        "\"clock_uncertainty_ns\":%"PRIu64",\"timestamp_source\":\"%s\",\"time_scale\":\"%s\","
        "\"sync_state\":\"%s\",\"timestamp_valid\":%s,\"pts_discontinuity\":%s,\"capture_assumed\":%s,\"exposure_time_us\":%u,"
        "\"utc_frame_id\":%"PRIu64",\"target_capture_timestamp_ns\":%"PRIu64",\"capture_phase_error_ns\":%"PRId64","
        "\"frame_sync_state\":\"%s\",\"frame_sync_valid\":%s,\"sync_reference\":\"%s\","
        "\"reference_frame_id\":%"PRIu64",\"reference_epoch\":%"PRIu64",\"reference_age_ns\":%"PRIu64","
        "\"target_capture_monotonic_ns\":%"PRIu64","
        "\"clock_uncertainty_estimated\":true,\"clock_error_bound_valid\":false}",d,boot,m->seq,m->raw_pts,
        m->capture_ns,m->monotonic_ns,m->encode_ns,m->send_ns,m->rtp_ts,m->offset,m->uncertainty,m->capture_assumed?"VI_PTS_ASSUMED_CAPTURE":"MPP_VENC_UNVERIFIED",m->valid?"UTC":"UNKNOWN",sync_name(m->sync),m->valid?"true":"false",m->discontinuity?"true":"false",m->capture_assumed?"true":"false",m->exposure_us,
        m->utc_frame_id,m->target_capture_ns,m->capture_phase_error_ns,frame_phase_name(m->frame_phase),m->frame_sync_valid?"true":"false",
        m->reference_source==REFERENCE_PTP_UTC?"PTP_UTC":m->reference_source==REFERENCE_GPIO_MONOTONIC?"GPIO_MONOTONIC":"NONE",
        m->reference_frame_id,m->reference_epoch,m->reference_age_ns,m->target_capture_mono_ns);
}
