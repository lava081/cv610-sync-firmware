/* SPDX-License-Identifier: MIT */
#ifndef CAMERA_FLIGHT_RECORDER_H
#define CAMERA_FLIGHT_RECORDER_H
#include <stdint.h>
#include <stdio.h>
#define FLIGHT_VERSION 1U
#define FLIGHT_DEFAULT_CAPACITY 256U
#define FLIGHT_MAX_CAPACITY 4096U
/* Native little-endian ARM/host format; fixed layout, aligned lock-free atomics. */
struct flight_header {
    char magic[8];
    uint32_t version,header_bytes,record_bytes,capacity,pid,flags;
    char boot_id[40];
    uint64_t created_mono_ns,created_raw_ns,next_serial,published;
    uint64_t heartbeat_mono_ns,heartbeat_raw_ns,capture_drops,encode_drops,last_watchdog_feed_mono_ns;
    uint32_t watchdog_active,summary_commit;
    uint8_t reserved[40];
};
struct flight_entry {
    uint64_t commit,serial,mono_ns,raw_ns,frame_seq,last_frame_mono_ns;
    uint32_t pid,stage,kind;
    int32_t error;
    uint32_t aux,signal;
};
struct flight_fatal {
    uint64_t commit,mono_ns,raw_ns,frame_seq,last_frame_mono_ns,pc,lr,sp,address;
    int32_t signal,signal_code;
    uint32_t pid,last_stage;
    uint8_t reserved[40];
};
_Static_assert(sizeof(struct flight_header)==192,"flight header layout");
_Static_assert(sizeof(struct flight_entry)==72,"flight entry layout");
_Static_assert(sizeof(struct flight_fatal)==128,"flight fatal layout");
_Static_assert(__atomic_always_lock_free(8,0),"flight requires lock-free aligned 64-bit atomics");
enum flight_stage {
    FR_BOOT=1,FR_MEDIA_INIT,FR_LOOP,FR_VI_ACQUIRE,FR_VI_RELEASE,
    FR_VENC_QUERY,FR_VENC_ACQUIRE,FR_VENC_RELEASE,FR_RTSP_STEP,FR_RTSP_PUSH,
    FR_IPC,FR_HEALTH,FR_WATCHDOG,FR_SEQUENCE,FR_MEDIA_CLOSE,FR_APP_EXIT,FR_CLOCK,
    FR_MPP_QUERY_VI,FR_MPP_QUERY_AE,FR_MPP_QUERY_WB
};
enum flight_kind {FR_ENTER=1,FR_EXIT,FR_ERROR,FR_STOP,FR_EXIT_NORMAL,FR_EXIT_FAILURE};
int flight_open(const char *path,const char *config,const char *boot_id);
void flight_record(unsigned stage,unsigned kind,int error);
void flight_context(uint64_t sequence,uint64_t last_frame_mono_ns);
void flight_note_signal(int signal);
void flight_health(uint64_t capture_drops,uint64_t encode_drops,int watchdog_active);
void flight_watchdog_result(int result);
void flight_close(void);
const char *flight_stage_name(unsigned stage);
int flight_dump(const char *path,FILE *output,unsigned recent);
#endif
