/* SPDX-License-Identifier: MIT */
#ifndef CAMERA_H
#define CAMERA_H
#include <stddef.h>
#include <stdint.h>

#define CAM_VERSION "0.1.0-dev1"
#define CAM_MAX_FRAME (2 * 1024 * 1024)
#define CAM_SOCKET "/run/camera/control.sock"
struct cam_config {
    char device_id[64], sensor[32], codec[8], interface[16];
    char ip[16], netmask[16], gateway[16], ptp_mode[16], rc_mode[8];
    unsigned width, height, fps, bitrate_kbps, gop, rtsp_port;
    unsigned ptp_domain, freeze_timeout_ms, watchdog, mirror, flip;
    unsigned ae_auto, exposure_us, gain_q10, awb_auto, wb_r, wb_g, wb_b;
    unsigned drc, denoise, sharpen, dehaze, brightness, contrast, saturation;
    unsigned low_delay, profile, jpeg_quality, capture_pts_assumed;
    unsigned wdr, gamma, shading, defect_pixel, ldci;
};
void config_defaults(struct cam_config *c);
int config_load(const char *path, struct cam_config *c, char *err, size_t cap);
int config_set(struct cam_config *c, const char *key, const char *value);
int config_save(const char *path, const struct cam_config *c);
int config_apply_deploy(const char *path, struct cam_config *c);
uint64_t cam_now(int clock_id);
enum sync_state { UNSYNCED, SYNCING, LOCKED, HOLDOVER, FAULT };
const char *sync_name(enum sync_state s);
struct clock_model {
    enum sync_state state;
    unsigned good_samples;
    int64_t offset;
    uint64_t uncertainty, last_sample;
};
void clock_update(struct clock_model *c, uint64_t mono, int slave,
                  int64_t offset, uint64_t limit, int system_clock_confirmed);
void clock_expire(struct clock_model *c, uint64_t mono);
struct frame_meta {
    uint64_t seq, raw_pts, capture_ns, monotonic_ns, encode_ns, send_ns;
    uint64_t uncertainty;
    int64_t offset;
    uint32_t rtp_ts;
    enum sync_state sync;
    int valid, discontinuity, capture_assumed;unsigned exposure_us;
};
struct timeline { uint64_t seq, frames, last_pts, discontinuities; uint32_t rtp; int initialized; };
void frame_stamp(struct timeline *t, struct frame_meta *m, uint64_t raw_pts,
                 uint64_t mono, const struct clock_model *clock);
int frame_json(char *buf, size_t cap, const struct frame_meta *m,
               const char *device, const char *boot);

struct media;
struct media_frame { const uint8_t *data; size_t size; uint64_t pts, capture_mono_ns; unsigned exposure_us; int capture_correlated; };
struct media_health {uint64_t captured, capture_drops, encode_drops, last_capture_ns;unsigned exposure_us,gain_q10,color_temp;int sensor_ok,isp_ok,snapshot_state,raw_state;};
struct media *media_open(const struct cam_config *c, const char *fixture);
int media_poll(struct media *m, struct media_frame *f); /* 1 frame, 0 wait, -1 fault */
void media_release(struct media *m);
void media_close(struct media *m);
const char *media_name(void);
int media_apply(struct media *m,const struct cam_config *c);
int media_command(struct media *m,const char *cmd);
void media_health(struct media *m,struct media_health *h);

struct rtsp_server;
struct rtsp_server *rtsp_open(unsigned port, int h265);
void rtsp_step(struct rtsp_server *s, uint64_t mono);
void rtsp_frame(struct rtsp_server *s, const uint8_t *data, size_t n,
                uint32_t timestamp, uint64_t realtime_ns);
void rtsp_close(struct rtsp_server *s);
unsigned rtsp_clients(const struct rtsp_server *s);
uint64_t rtsp_drops(const struct rtsp_server *s);
int rtsp_take_idr_request(struct rtsp_server *s);
struct transport_stats {uint64_t packets,octets,reports,rtt_ns;uint32_t jitter_90khz;int32_t cumulative_loss;};
void rtsp_stats(const struct rtsp_server *s,struct transport_stats *stats);
int rtp_packetize(const uint8_t *data, size_t n, int h265, uint32_t ts,
                  uint16_t *seq, uint32_t ssrc,
                  int (*emit)(void *, const uint8_t *, size_t), void *ctx);
#endif
