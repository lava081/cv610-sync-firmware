/* SPDX-License-Identifier: MIT
 * Project adapter to the separately fetched CV610 SDK.
 */
#define _POSIX_C_SOURCE 200809L
#include "camera.h"
#include "flight_recorder.h"
#include "sample_comm.h"
#include "ss_mpi_ae.h"
#include "isp_exposure.h"
#include "venc_snapshot.h"
#include "ss_mpi_awb.h"
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

struct media {
    sample_vi_cfg vi;td_bool enabled[OT_VPSS_MAX_PHYS_CHN_NUM];
    int sys,vi_started,vpss,bound_vi,venc,bound_venc,fd,held;
    ot_venc_stream stream;ot_venc_pack packs[256];uint8_t *buffer;
    struct cam_config config;struct media_health health;
    uint64_t vi_pts[64],vi_mono[64],vi_count,last_encoded_pts,debug_deadline;
    int jpeg_created,jpeg_wait,raw_wait;
    int jpeg_stage,jpeg_rc;unsigned jpeg_logs,jpeg_packs;
    ot_size native;
};
static int save_bytes(const char *path,const void *data,size_t n){
    char tmp[128];snprintf(tmp,sizeof tmp,"%s.tmp",path);int fd=open(tmp,O_CREAT|O_TRUNC|O_WRONLY|O_CLOEXEC,0600);if(fd<0)return -1;
    const uint8_t *p=data;size_t at=0;while(at<n){ssize_t k=write(fd,p+at,n-at);if(k<0&&errno==EINTR)continue;if(k<=0){close(fd);unlink(tmp);return -1;}at+=k;}
    int rc=fsync(fd);if(close(fd))rc=-1;if(!rc)rc=rename(tmp,path);if(rc)unlink(tmp);return rc;
}
static int isp_exposure_matches(const struct cam_config *c, const ot_isp_exposure_attr *checked)
{
    return checked->op_type == OT_OP_MODE_AUTO &&
        checked->auto_attr.ae_mode == OT_ISP_AE_MODE_FIX_FRAME_RATE &&
        checked->auto_attr.exp_time_range.min == c->exposure_us &&
        checked->auto_attr.exp_time_range.max == c->exposure_us &&
        checked->auto_attr.a_gain_range.max == c->gain_max_q10 &&
        checked->auto_attr.d_gain_range.max == c->digital_gain_max_q10 &&
        checked->auto_attr.ispd_gain_range.max == c->isp_gain_max_q10;
}
static int isp_apply(const struct cam_config *c){
    ot_isp_exposure_attr ae;ot_isp_wb_attr wb;ot_isp_csc_attr csc;ot_isp_drc_attr drc;ot_isp_nr_attr nr;ot_isp_sharpen_attr sharp;ot_isp_dehaze_attr dehaze;
    if(ss_mpi_isp_get_exposure_attr(0,&ae)||ss_mpi_isp_get_wb_attr(0,&wb)||ss_mpi_isp_get_csc_attr(0,&csc)||
       ss_mpi_isp_get_drc_attr(0,&drc)||ss_mpi_isp_get_nr_attr(0,&nr)||ss_mpi_isp_get_sharpen_attr(0,&sharp)||ss_mpi_isp_get_dehaze_attr(0,&dehaze))return -1;
    camera_isp_exposure(c,&ae);
    wb.op_type=c->awb_auto?OT_OP_MODE_AUTO:OT_OP_MODE_MANUAL;wb.bypass=TD_FALSE;
    wb.manual_attr.r_gain=c->wb_r;wb.manual_attr.gr_gain=wb.manual_attr.gb_gain=c->wb_g;wb.manual_attr.b_gain=c->wb_b;
    csc.enable=TD_TRUE;csc.luma=c->brightness;csc.contr=c->contrast;csc.satu=c->saturation;
    drc.enable=c->drc;nr.enable=c->denoise;sharp.enable=c->sharpen;dehaze.enable=c->dehaze;
    if(ss_mpi_isp_set_exposure_attr(0,&ae)||ss_mpi_isp_set_wb_attr(0,&wb)||ss_mpi_isp_set_csc_attr(0,&csc)||
       ss_mpi_isp_set_drc_attr(0,&drc)||ss_mpi_isp_set_nr_attr(0,&nr)||ss_mpi_isp_set_sharpen_attr(0,&sharp)||ss_mpi_isp_set_dehaze_attr(0,&dehaze))return -1;
    if(!c->ae_auto){
        ot_isp_exposure_attr checked;
        if(ss_mpi_isp_get_exposure_attr(0,&checked)||!isp_exposure_matches(c,&checked))return -1;
    }
    ot_isp_gamma_attr gamma;ot_isp_shading_attr shading;ot_isp_dp_dynamic_attr dp;ot_isp_ldci_attr ldci;
    if(ss_mpi_isp_get_gamma_attr(0,&gamma)||ss_mpi_isp_get_mesh_shading_attr(0,&shading)||ss_mpi_isp_get_dp_dynamic_attr(0,&dp)||ss_mpi_isp_get_ldci_attr(0,&ldci))return -1;
    gamma.enable=c->gamma;shading.enable=c->shading;dp.enable=c->defect_pixel;ldci.enable=c->ldci;
    ot_3dnr_attr nr3;if(ss_mpi_vi_get_pipe_3dnr_attr(0,&nr3))return -1;nr3.enable=c->denoise;
    return ss_mpi_isp_set_gamma_attr(0,&gamma)||ss_mpi_isp_set_mesh_shading_attr(0,&shading)||ss_mpi_isp_set_dp_dynamic_attr(0,&dp)||ss_mpi_isp_set_ldci_attr(0,&ldci)||ss_mpi_vi_set_pipe_3dnr_attr(0,&nr3)?-1:0;
}
static uint64_t correlate_pts(uint64_t pts){
    td_u64 current=0;uint64_t a=cam_now(CLOCK_MONOTONIC);if(ss_mpi_sys_get_cur_pts(&current))return 0;uint64_t b=cam_now(CLOCK_MONOTONIC);
    if(current<pts||current-pts>10000000||b-a>2000000)return 0;uint64_t age=(current-pts)*1000;
    return (a+(b-a)/2)>age?a+(b-a)/2-age:0;
}
static void capture_observe(struct media *m){
    for(int i=0;i<4;i++){
        ot_video_frame_info frame;flight_record(FR_VI_ACQUIRE,FR_ENTER,0);int acquired=ss_mpi_vi_get_chn_frame(0,0,&frame,0);flight_record(FR_VI_ACQUIRE,FR_EXIT,acquired);if(acquired)break;
        uint64_t pts=frame.video_frame.pts,mono=correlate_pts(pts);size_t at=m->vi_count++%64;m->vi_pts[at]=pts;m->vi_mono[at]=mono;
        m->health.captured++;m->health.last_capture_ns=cam_now(CLOCK_MONOTONIC);flight_record(FR_VI_RELEASE,FR_ENTER,0);int released=ss_mpi_vi_release_chn_frame(0,0,&frame);flight_record(FR_VI_RELEASE,FR_EXIT,released);
    }
}
static void jpeg_progress(struct media *m,int stage,int rc){
    if(m->jpeg_logs<8&&(m->jpeg_stage!=stage||m->jpeg_rc!=rc)){
        fprintf(stderr,"MPP_SNAPSHOT stage=%d rc=0x%x packs=%u\n",stage,rc,m->jpeg_packs);m->jpeg_logs++;
    }
    m->jpeg_stage=stage;m->jpeg_rc=rc;
}
static void debug_poll(struct media *m){
    if((m->raw_wait||m->jpeg_wait)&&cam_now(CLOCK_MONOTONIC)>m->debug_deadline){
        if(m->raw_wait){m->health.raw_state=-ETIMEDOUT;m->raw_wait=0;ot_vi_frame_dump_attr off={0};ss_mpi_vi_set_pipe_frame_dump_attr(0,&off);}
        if(m->jpeg_wait){fprintf(stderr,"E_MPP_SNAPSHOT timeout wait=%d stage=%d rc=0x%x packs=%u\n",m->jpeg_wait,m->jpeg_stage,m->jpeg_rc,m->jpeg_packs);m->health.snapshot_state=-ETIMEDOUT;ss_mpi_venc_stop_chn(1);ss_mpi_venc_destroy_chn(1);m->jpeg_wait=m->jpeg_created=0;}
    }
    if(m->raw_wait){
        ot_video_frame_info raw;if(!ss_mpi_vi_get_pipe_frame(0,&raw,0)){
            uint64_t bytes=(uint64_t)raw.video_frame.stride[0]*raw.video_frame.height;int rc=-ENOTSUP;
            if(raw.video_frame.compress_mode==OT_COMPRESS_MODE_NONE&&bytes&&bytes<=16*1024*1024){
                void *data=ss_mpi_sys_mmap(raw.video_frame.phys_addr[0],(td_u32)bytes);if(data){rc=save_bytes("/tmp/camera/raw.bin",data,bytes)?-EIO:2;ss_mpi_sys_munmap(data,bytes);}
                char meta[256];int n=snprintf(meta,sizeof meta,"{\"width\":%u,\"height\":%u,\"stride\":%u,\"pixel_format\":%d,\"raw_pts\":%llu}\n",raw.video_frame.width,raw.video_frame.height,raw.video_frame.stride[0],raw.video_frame.pixel_format,(unsigned long long)raw.video_frame.pts);save_bytes("/tmp/camera/raw.json",meta,n);
            }
            ss_mpi_vi_release_pipe_frame(0,&raw);ot_vi_frame_dump_attr off={0};ss_mpi_vi_set_pipe_frame_dump_attr(0,&off);m->raw_wait=0;m->health.raw_state=rc;
        }
    }
    if(m->jpeg_wait==1){
        ot_video_frame_info frame;int got=ss_mpi_vpss_get_chn_frame(0,0,&frame,0);jpeg_progress(m,1,got);if(!got){
            if(m->jpeg_logs<8){fprintf(stderr,"MPP_SNAPSHOT input %ux%u pixel=%d compress=%d video=%d\n",frame.video_frame.width,frame.video_frame.height,frame.video_frame.pixel_format,frame.video_frame.compress_mode,frame.video_frame.video_format);m->jpeg_logs++;}
            int rc=ss_mpi_venc_send_frame(1,&frame,0);jpeg_progress(m,2,rc);ss_mpi_vpss_release_chn_frame(0,0,&frame);if(!rc)m->jpeg_wait=2;
        }
    }
    if(m->jpeg_wait==2){
        ot_venc_chn_status st={0};int query=ss_mpi_venc_query_status(1,&st);m->jpeg_packs=st.cur_packs;jpeg_progress(m,3,query);if(!query&&st.cur_packs&&st.cur_packs<=256){
            ot_venc_pack packs[256];ot_venc_stream stream={.pack=packs,.pack_cnt=st.cur_packs};
            int fetched=ss_mpi_venc_get_stream(1,&stream,0);jpeg_progress(m,4,fetched);if(!fetched){
                size_t n=0;int rc=0;for(unsigned i=0;i<stream.pack_cnt;i++){ot_venc_pack *p=&packs[i];if(p->offset>p->len||p->len-p->offset>CAM_MAX_FRAME-n){rc=-EOVERFLOW;break;}memcpy(m->buffer+n,p->addr+p->offset,p->len-p->offset);n+=p->len-p->offset;}
                if(!rc)rc=save_bytes("/tmp/camera/snapshot.jpg",m->buffer,n)?-EIO:2;
                ss_mpi_venc_release_stream(1,&stream);ss_mpi_venc_stop_chn(1);ss_mpi_venc_destroy_chn(1);m->jpeg_created=m->jpeg_wait=0;m->health.snapshot_state=rc;
            }
        }
    }
}
#define CHECK(CALL) do{int r=(CALL);if(r!=TD_SUCCESS){fprintf(stderr,"E_MPP_INIT %s: 0x%x\n",#CALL,r);goto fail;}}while(0)
struct media *media_open(const struct cam_config *c,const char *fixture){
    (void)fixture;struct media *m=calloc(1,sizeof *m);if(!m)return NULL;m->fd=-1;
    m->buffer=malloc(CAM_MAX_FRAME);if(!m->buffer)goto fail;m->config=*c;mkdir("/tmp/camera",0700);
    sample_sns_type sns=SC4336P_MIPI_4M_30FPS_10BIT;
    if(!strcmp(c->sensor,"sc450ai"))sns=c->wdr?SC450AI_MIPI_4M_30FPS_10BIT_WDR2TO1:SC450AI_MIPI_4M_30FPS_10BIT;
    else if(!strcmp(c->sensor,"sc500ai"))sns=c->wdr?SC500AI_MIPI_5M_30FPS_10BIT_WDR2TO1:SC500AI_MIPI_5M_30FPS_10BIT;
    else if(!strcmp(c->sensor,"imx662"))sns=SONY_IMX662_MIPI_2M_30FPS_12BIT;
    sample_comm_vi_get_size_by_sns_type(sns,&m->native);
    ot_vb_cfg vb={0};ot_pic_buf_attr buf={0};ot_vb_calc_cfg calc={0};
    /* Keep sensor native 2560x1440@30 and scale one VPSS channel to 1080p.
       This avoids assuming an unconfirmed sensor crop mode. */
    buf.width=m->native.width;buf.height=m->native.height;buf.align=OT_DEFAULT_ALIGN;buf.bit_width=OT_DATA_BIT_WIDTH_8;
    buf.pixel_format=OT_PIXEL_FORMAT_YVU_SEMIPLANAR_420;buf.compress_mode=OT_COMPRESS_MODE_NONE;buf.video_format=OT_VIDEO_FORMAT_LINEAR;
    ot_common_get_pic_buf_cfg(&buf,&calc);vb.max_pool_cnt=2;vb.common_pool[0].blk_size=calc.vb_size;vb.common_pool[0].blk_cnt=4;
    buf.width=c->width;buf.height=c->height;ot_common_get_pic_buf_cfg(&buf,&calc);vb.common_pool[1].blk_size=calc.vb_size;vb.common_pool[1].blk_cnt=4;
    vb.max_pool_cnt=3;vb.common_pool[2].blk_size=m->native.width*m->native.height*2;vb.common_pool[2].blk_cnt=2;
    CHECK(sample_comm_sys_init_with_vb_supplement(&vb,OT_VB_SUPPLEMENT_BNR_MOT_MASK));m->sys=1;
    CHECK(sample_comm_vi_set_vi_vpss_mode(OT_VI_ONLINE_VPSS_OFFLINE,OT_VI_AIISP_MODE_DEFAULT));
    sample_comm_vi_get_default_vi_cfg(sns,&m->vi);
    if(strcmp(c->frame_sync,"off"))m->vi.pipe_info[0].isp_info.isp_pub_attr.frame_rate=(td_float)c->fps;
    m->vi.pipe_info[0].chn_info[0].chn_attr.depth=2;
    m->vi.pipe_info[0].pipe_attr.compress_mode=OT_COMPRESS_MODE_NONE;
    CHECK(sample_comm_vi_start_vi(&m->vi));m->vi_started=1;
    CHECK(isp_apply(c));
    ot_vpss_grp_attr grp={0};sample_vpss_chn_attr channels={0};
    sample_comm_vpss_get_default_grp_attr(&grp);grp.max_width=m->native.width;grp.max_height=m->native.height;
    channels.chn_array_size=OT_VPSS_MAX_PHYS_CHN_NUM;channels.chn_enable[0]=m->enabled[0]=TD_TRUE;
    sample_comm_vpss_get_default_chn_attr(&channels.chn_attr[0]);
    channels.chn_attr[0].width=c->width;channels.chn_attr[0].height=c->height;
    channels.chn_attr[0].depth=1;
    channels.chn_attr[0].frame_rate.src_frame_rate=30;channels.chn_attr[0].frame_rate.dst_frame_rate=c->fps;
    if(strcmp(c->frame_sync,"off"))channels.chn_attr[0].frame_rate.src_frame_rate=channels.chn_attr[0].frame_rate.dst_frame_rate=-1;
    channels.chn_attr[0].mirror_en=c->mirror;channels.chn_attr[0].flip_en=c->flip;
    CHECK(sample_common_vpss_start(0,&grp,&channels));m->vpss=1;
    CHECK(sample_comm_vi_bind_vpss(0,0,0,0));m->bound_vi=1;
    ot_venc_chn_attr a={0};int h265=!strcmp(c->codec,"h265");
    a.venc_attr.type=h265?OT_PT_H265:OT_PT_H264;a.venc_attr.max_pic_width=c->width;a.venc_attr.max_pic_height=c->height;
    a.venc_attr.pic_width=c->width;a.venc_attr.pic_height=c->height;
    td_u32 minimum_stream=((c->width*c->height*3/4)+63U)&~63U;
    a.venc_attr.buf_size=minimum_stream>CAM_MAX_FRAME?minimum_stream:CAM_MAX_FRAME;
    a.venc_attr.profile=h265?0:c->profile;a.venc_attr.is_by_frame=TD_TRUE;
    /* The hardware requires a 70..100 reference-frame buffer ratio; zero
     * initialization is not a valid default for either video encoder. */
    if(h265)a.venc_attr.h265_attr.frame_buf_ratio=SAMPLE_FRAME_BUF_RATIO_DEFAULT;
    else a.venc_attr.h264_attr.frame_buf_ratio=SAMPLE_FRAME_BUF_RATIO_DEFAULT;
    a.gop_attr.gop_mode=OT_VENC_GOP_MODE_NORMAL_P;a.gop_attr.normal_p.ip_qp_delta=2;
    if(h265){a.rc_attr.rc_mode=OT_VENC_RC_MODE_H265_CBR;a.rc_attr.h265_cbr=(ot_venc_h265_cbr){.gop=c->gop,.stats_time=1,.src_frame_rate=c->fps,.dst_frame_rate=c->fps,.bit_rate=c->bitrate_kbps};}
    else{a.rc_attr.rc_mode=OT_VENC_RC_MODE_H264_CBR;a.rc_attr.h264_cbr=(ot_venc_h264_cbr){.gop=c->gop,.stats_time=1,.src_frame_rate=c->fps,.dst_frame_rate=c->fps,.bit_rate=c->bitrate_kbps};}
    if(!strcmp(c->rc_mode,"vbr")){
        if(h265){a.rc_attr.rc_mode=OT_VENC_RC_MODE_H265_VBR;a.rc_attr.h265_vbr=(ot_venc_h265_vbr){.gop=c->gop,.stats_time=1,.src_frame_rate=c->fps,.dst_frame_rate=c->fps,.max_bit_rate=c->bitrate_kbps};}
        else{a.rc_attr.rc_mode=OT_VENC_RC_MODE_H264_VBR;a.rc_attr.h264_vbr=(ot_venc_h264_vbr){.gop=c->gop,.stats_time=1,.src_frame_rate=c->fps,.dst_frame_rate=c->fps,.max_bit_rate=c->bitrate_kbps};}
    }
    CHECK(ss_mpi_venc_create_chn(0,&a));m->venc=1;
    if(c->low_delay){ot_venc_chn_param cp;CHECK(ss_mpi_venc_get_chn_param(0,&cp));cp.in_depth=1;cp.max_stream_cnt=2;cp.poll_wake_up_frame_cnt=1;CHECK(ss_mpi_venc_set_chn_param(0,&cp));}
    ot_venc_start_param start={.recv_pic_num=-1};CHECK(ss_mpi_venc_start_chn(0,&start));
    CHECK(sample_comm_vpss_bind_venc(0,0,0));m->bound_venc=1;
    m->fd=ss_mpi_venc_get_fd(0);if(m->fd<0)goto fail;
    return m;
fail:media_close(m);return NULL;
}
int media_poll(struct media *m,struct media_frame *f){
    capture_observe(m);debug_poll(m);
    struct pollfd poll_fd={.fd=m->fd,.events=POLLIN};int rc=poll(&poll_fd,1,0);if(rc<0)return errno==EINTR?0:-1;if(!rc)return 0;
    ot_venc_chn_status status={0};flight_record(FR_VENC_QUERY,FR_ENTER,0);int queried=ss_mpi_venc_query_status(0,&status);flight_record(FR_VENC_QUERY,FR_EXIT,queried);if(queried)return -1;
    if(!status.cur_packs)return 0;if(status.cur_packs>256)return -1;
    memset(&m->stream,0,sizeof m->stream);m->stream.pack=m->packs;m->stream.pack_cnt=status.cur_packs;
    flight_record(FR_VENC_ACQUIRE,FR_ENTER,0);int acquired=ss_mpi_venc_get_stream(0,&m->stream,0);flight_record(FR_VENC_ACQUIRE,FR_EXIT,acquired);if(acquired)return -1;m->held=1;
    size_t at=0;uint64_t pts=m->packs[0].pts;
    for(unsigned i=0;i<m->stream.pack_cnt;i++){
        ot_venc_pack *p=&m->packs[i];if(p->offset>p->len||p->len-p->offset>CAM_MAX_FRAME-at){media_release(m);return -1;}
        size_t n=p->len-p->offset;memcpy(m->buffer+at,p->addr+p->offset,n);at+=n;
    }
    uint64_t capture=0;for(unsigned i=0;i<64;i++)if(m->vi_pts[i]==pts){capture=m->vi_mono[i];break;}
    *f=(struct media_frame){.data=m->buffer,.size=at,.pts=pts,.capture_mono_ns=capture,.exposure_us=m->health.exposure_us,.capture_correlated=capture!=0};
    if(m->last_encoded_pts&&pts>m->last_encoded_pts){uint64_t period=1000000/m->config.fps,gap=pts-m->last_encoded_pts;if(gap>period+period/2)m->health.encode_drops+=gap/period-1;}m->last_encoded_pts=pts;return at?1:-1;
}
int media_capture_observation(struct media *m,struct capture_observation *observation){
    if(!m->vi_count)return 0;
    *observation=(struct capture_observation){.serial=m->vi_count,.monotonic_ns=m->vi_mono[(m->vi_count-1)%64]};
    return observation->monotonic_ns!=0;
}
void media_release(struct media *m){if(m&&m->held){flight_record(FR_VENC_RELEASE,FR_ENTER,0);int released=ss_mpi_venc_release_stream(0,&m->stream);flight_record(FR_VENC_RELEASE,FR_EXIT,released);m->held=0;}}
void media_close(struct media *m){
    if(!m)return;media_release(m);
    if(m->jpeg_created){ss_mpi_venc_stop_chn(1);ss_mpi_venc_destroy_chn(1);}
    if(m->bound_venc)sample_comm_vpss_un_bind_venc(0,0,0);
    if(m->venc){ss_mpi_venc_stop_chn(0);ss_mpi_venc_destroy_chn(0);}
    if(m->bound_vi)sample_comm_vi_un_bind_vpss(0,0,0,0);
    if(m->vpss)sample_common_vpss_stop(0,m->enabled,OT_VPSS_MAX_PHYS_CHN_NUM);
    if(m->vi_started)sample_comm_vi_stop_vi(&m->vi);
    if(m->sys)sample_comm_sys_exit();free(m->buffer);free(m);
}
const char *media_name(void){return "hi3516cv610-mpp";}
int media_apply(struct media *m,const struct cam_config *c){
    if(isp_apply(c))return -1;ot_vpss_chn_attr attr;if(ss_mpi_vpss_get_chn_attr(0,0,&attr))return -1;attr.mirror_en=c->mirror;attr.flip_en=c->flip;
    if(ss_mpi_vpss_set_chn_attr(0,0,&attr))return -1;m->config=*c;return 0;
}
int media_set_fixed_exposure(struct media *m, const struct cam_config *c)
{
    ot_isp_exposure_attr previous, next, checked;
    if (ss_mpi_isp_get_exposure_attr(0, &previous))
        return -EIO;
    next = previous;
    next.manual_attr.exp_time = c->exposure_us;
    next.auto_attr.exp_time_range.min = c->exposure_us;
    next.auto_attr.exp_time_range.max = c->exposure_us;
    if (ss_mpi_isp_set_exposure_attr(0, &next) || ss_mpi_isp_get_exposure_attr(0, &checked) ||
        !isp_exposure_matches(c, &checked)) {
        if (ss_mpi_isp_set_exposure_attr(0, &previous) || ss_mpi_isp_get_exposure_attr(0, &checked) ||
            !isp_exposure_matches(&m->config, &checked))
            return -ENOTRECOVERABLE;
        return -EIO;
    }
    m->config.exposure_level = c->exposure_level;
    m->config.exposure_us = c->exposure_us;
    return 0;
}
int media_set_capture_rate(struct media *m,double fps){
    if((strcmp(m->config.frame_sync,"software")&&strcmp(m->config.frame_sync,"external"))||fps<2.5||fps>30||fps*(m->config.exposure_us+500)>1000000.0)return -EINVAL;
    ot_isp_pub_attr attr;if(ss_mpi_isp_get_pub_attr(0,&attr))return -EIO;
    attr.frame_rate=(td_float)fps;
    return ss_mpi_isp_set_pub_attr(0,&attr)?-EIO:0;
}
int media_command(struct media *m,const char *cmd){
    if(!strcmp(cmd,"idr"))return ss_mpi_venc_request_idr(0,TD_TRUE);
    if(!strcmp(cmd,"raw")){if(m->raw_wait)return -EBUSY;ot_vi_frame_dump_attr dump={.enable=TD_TRUE,.depth=1};int rc=ss_mpi_vi_set_pipe_frame_dump_attr(0,&dump);if(rc)return rc;m->raw_wait=1;m->health.raw_state=1;m->debug_deadline=cam_now(CLOCK_MONOTONIC)+3000000000ULL;return 0;}
    if(!strcmp(cmd,"snapshot")){
        if(m->jpeg_created)return -EBUSY;ot_venc_chn_attr a;camera_venc_snapshot_attr(&m->config,&a);
        int rc=ss_mpi_venc_create_chn(1,&a);if(rc){fprintf(stderr,"E_MPP_SNAPSHOT create: 0x%x buffer=%u\n",rc,a.venc_attr.buf_size);return rc;}m->jpeg_created=1;
        ot_venc_jpeg_param param;if(!ss_mpi_venc_get_jpeg_param(1,&param)){param.qfactor=m->config.jpeg_quality;rc=ss_mpi_venc_set_jpeg_param(1,&param);}
        ot_venc_start_param start={.recv_pic_num=1};if(!rc)rc=ss_mpi_venc_set_jpeg_enc_mode(1,camera_venc_snapshot_mode());if(!rc)rc=ss_mpi_venc_start_chn(1,&start);
        if(rc){ss_mpi_venc_destroy_chn(1);m->jpeg_created=0;return rc;}m->jpeg_stage=m->jpeg_rc=0;m->jpeg_logs=m->jpeg_packs=0;m->jpeg_wait=1;m->health.snapshot_state=1;m->debug_deadline=cam_now(CLOCK_MONOTONIC)+3000000000ULL;return 0;
    }return -EINVAL;
}
void media_health(struct media *m,struct media_health *h){
    ot_vi_pipe_status vi;ot_isp_exp_info exp;ot_isp_wb_info wb;
    flight_record(FR_MPP_QUERY_VI,FR_ENTER,0);int vi_result=ss_mpi_vi_query_pipe_status(0,&vi);flight_record(FR_MPP_QUERY_VI,FR_EXIT,vi_result);
    m->health.sensor_ok=!vi_result&&vi.enable;
    if(m->health.sensor_ok){m->health.capture_drops=vi.lost_frame_cnt;m->health.captured=vi.interrupt_cnt;}
    flight_record(FR_MPP_QUERY_AE,FR_ENTER,0);int ae_result=ss_mpi_isp_query_exposure_info(0,&exp);flight_record(FR_MPP_QUERY_AE,FR_EXIT,ae_result);
    m->health.isp_ok=!ae_result;
    if(m->health.isp_ok){m->health.exposure_us=exp.exp_time;m->health.gain_q10=exp.a_gain;m->health.digital_gain_q10=exp.d_gain;m->health.isp_gain_q10=exp.isp_d_gain;m->health.average_luma=exp.ave_lum;}
    flight_record(FR_MPP_QUERY_WB,FR_ENTER,0);int wb_result=ss_mpi_isp_query_wb_info(0,&wb);flight_record(FR_MPP_QUERY_WB,FR_EXIT,wb_result);
    if(!wb_result)m->health.color_temp=wb.color_temp;
    *h=m->health;
}
