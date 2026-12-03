/* SPDX-License-Identifier: MIT */
#include "venc_snapshot.h"
#include <assert.h>
#include <stdio.h>
int main(void)
{
    struct cam_config c={.width=2560,.height=1440};
    ot_venc_chn_attr a;camera_venc_snapshot_attr(&c,&a);
    /* The 4M vendor JPEG allocation must not regress to the 2MiB video
     * output-copy limit, nor inherit H264/H265 union attributes. */
    assert(a.venc_attr.type==OT_PT_JPEG);
    assert(camera_venc_snapshot_mode()==OT_VENC_JPEG_ENC_ALL);
    assert(a.venc_attr.buf_size==7372800U&&a.venc_attr.buf_size>CAM_MAX_FRAME);
    assert(a.venc_attr.pic_width==2560&&a.venc_attr.pic_height==1440);
    assert(a.venc_attr.max_pic_width==2560&&a.venc_attr.max_pic_height==1440);
    assert(a.venc_attr.is_by_frame&&!a.venc_attr.jpeg_attr.dcf_en);
    assert(!a.venc_attr.jpeg_attr.mpf_cfg.large_thumbnail_num);
    assert(a.venc_attr.jpeg_attr.recv_mode==OT_VENC_PIC_RECV_SINGLE);
    c.width=1920;c.height=1080;camera_venc_snapshot_attr(&c,&a);
    assert(a.venc_attr.buf_size==4147200U);
    c.width=1280;c.height=720;camera_venc_snapshot_attr(&c,&a);
    assert(a.venc_attr.buf_size==1843200U);
    puts("PASS vendor JPEG snapshot attributes: 4M/1080p/720p buffers and ordinary-frame mode");
    return 0;
}
