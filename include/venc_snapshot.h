/* SPDX-License-Identifier: MIT */
#ifndef CAMERA_VENC_SNAPSHOT_H
#define CAMERA_VENC_SNAPSHOT_H
#include "camera.h"
#include "ot_common_venc.h"
/* Match the vendor snapshot channel configuration. JPEG has no video
 * reference-frame ratio field; its stream buffer is two bytes per pixel. */
static inline void camera_venc_snapshot_attr(const struct cam_config *c,ot_venc_chn_attr *a)
{
    *a=(ot_venc_chn_attr){0};
    a->venc_attr.type=OT_PT_JPEG;
    a->venc_attr.pic_width=a->venc_attr.max_pic_width=c->width;
    a->venc_attr.pic_height=a->venc_attr.max_pic_height=c->height;
    a->venc_attr.buf_size=c->width*c->height*2U;
    a->venc_attr.is_by_frame=TD_TRUE;
    a->venc_attr.jpeg_attr.dcf_en=TD_FALSE;
    a->venc_attr.jpeg_attr.mpf_cfg.large_thumbnail_num=0;
    a->venc_attr.jpeg_attr.recv_mode=OT_VENC_PIC_RECV_SINGLE;
}
/* Ordinary VPSS frames have no flashed-picture marker. SNAP is reserved
 * for the sensor flash/snapshot path; manual send_frame needs ALL. */
static inline ot_venc_jpeg_enc_mode camera_venc_snapshot_mode(void)
{
    return OT_VENC_JPEG_ENC_ALL;
}
#endif
