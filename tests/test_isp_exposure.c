/* SPDX-License-Identifier: MIT */
#include "isp_exposure.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>
int main(void){
    struct cam_config c;config_defaults(&c);c.ae_auto=0;
    ot_isp_exposure_attr a;memset(&a,0,sizeof a);
    assert(c.exposure_level==3&&c.exposure_us==10000&&c.gain_auto);
    for(unsigned i=1;i<=5;i++){
        char value[8];snprintf(value,sizeof value,"%u",i);assert(!config_set(&c,"exposure_level",value));
        camera_isp_exposure(&c,&a);
        assert(a.op_type==OT_OP_MODE_AUTO&&a.auto_attr.ae_mode==OT_ISP_AE_MODE_FIX_FRAME_RATE);
        assert(a.auto_attr.exp_time_range.min==c.exposure_us&&a.auto_attr.exp_time_range.max==c.exposure_us);
        assert(a.auto_attr.a_gain_range.min==1024&&a.auto_attr.a_gain_range.max==16384);
        assert(a.auto_attr.d_gain_range.max==1024&&a.auto_attr.ispd_gain_range.max==2048);
        assert(a.auto_attr.sys_gain_range.max==32768&&!a.auto_attr.antiflicker.enable&&!a.auto_attr.subflicker.enable);
        assert(a.manual_attr.exp_time_op_type==OT_OP_MODE_AUTO);
        strcpy(c.frame_sync,"software");assert(!config_validate(&c));
    }
    c.gain_auto=0;assert(config_validate(&c));c.gain_auto=1;
    assert(config_set(&c,"gain_auto","0"));
    camera_isp_exposure(&c,&a);assert(a.op_type==OT_OP_MODE_AUTO);
    assert(config_set(&c,"exposure_level","6"));assert(config_set(&c,"gain_max_q10","16385"));
    assert(!config_set(&c,"exposure_us","12345")&&!c.exposure_level);
    puts("PASS actual CV610 SDK AE attributes: fixed shutter tiers, bounded AGC, fixed frame rate, mandatory automatic gain");
}
