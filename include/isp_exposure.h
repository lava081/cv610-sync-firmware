/* SPDX-License-Identifier: MIT */
#ifndef CAMERA_ISP_EXPOSURE_H
#define CAMERA_ISP_EXPOSURE_H
#include "camera.h"
#include <string.h>
#include "ot_common_isp.h"
/* Preserve the sensor's calibrated AE target/weighting. Fixed-time AGC never
 * selects a different shutter or lowers the sensor frame rate in low light. */
static inline void camera_isp_exposure(const struct cam_config *c,ot_isp_exposure_attr *ae)
{
    ae->bypass=TD_FALSE;
    ae->op_type=OT_OP_MODE_AUTO;
    ae->manual_attr.exp_time_op_type=ae->manual_attr.a_gain_op_type=
        ae->manual_attr.d_gain_op_type=ae->manual_attr.ispd_gain_op_type=
        OT_OP_MODE_AUTO;
    ae->manual_attr.exp_time=c->exposure_us;ae->manual_attr.a_gain=c->gain_q10;
    ae->manual_attr.d_gain=ae->manual_attr.isp_d_gain=1024;
    if(!c->ae_auto){
        ae->auto_attr.exp_time_range.min=ae->auto_attr.exp_time_range.max=c->exposure_us;
        ae->auto_attr.a_gain_range.min=ae->auto_attr.d_gain_range.min=ae->auto_attr.ispd_gain_range.min=1024;
        ae->auto_attr.a_gain_range.max=c->gain_max_q10;
        ae->auto_attr.d_gain_range.max=c->digital_gain_max_q10;
        ae->auto_attr.ispd_gain_range.max=c->isp_gain_max_q10;
        ae->auto_attr.sys_gain_range.min=1024;
        ae->auto_attr.sys_gain_range.max=(td_u32)((uint64_t)c->gain_max_q10*c->digital_gain_max_q10*c->isp_gain_max_q10/(1024ULL*1024));
        ae->auto_attr.antiflicker.enable=TD_FALSE;
        ae->auto_attr.subflicker.enable=TD_FALSE;
    }
    if(!c->ae_auto||strcmp(c->frame_sync,"off"))ae->auto_attr.ae_mode=OT_ISP_AE_MODE_FIX_FRAME_RATE;
}
#endif
