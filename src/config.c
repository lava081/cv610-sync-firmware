/* SPDX-License-Identifier: MIT */
#define _POSIX_C_SOURCE 200809L
#include "camera.h"
#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

unsigned config_exposure_level_us(unsigned level) {
    static const unsigned levels[]={0,1000,3000,10000,20000,30000};
    return level<sizeof levels/sizeof levels[0]?levels[level]:0;
}
void config_defaults(struct cam_config *c) {
    *c=(struct cam_config){.device_id="cv610-camera",.sensor="sc4336p",.codec="h264",
        .interface="eth0",.ip="192.168.1.168",.netmask="255.255.255.0",.gateway="192.168.1.1",
        .width=1920,.height=1080,.fps=30,.bitrate_kbps=6000,.gop=30,.rtsp_port=554,
        .freeze_timeout_ms=5000,.watchdog=2,.ptp_mode="software",.rc_mode="cbr",.ae_auto=0,.exposure_us=10000,.exposure_level=3,.gain_auto=1,.gain_max_q10=16384,.digital_gain_max_q10=1024,.isp_gain_max_q10=2048,.gain_q10=1024,
        .awb_auto=1,.wb_r=256,.wb_g=256,.wb_b=256,.drc=1,.denoise=1,.sharpen=1,.brightness=50,.contrast=50,.saturation=50,
        .low_delay=1,.profile=0,.jpeg_quality=80,.capture_pts_assumed=1,.gamma=1,.shading=1,.defect_pixel=1,.ldci=1,
        .frame_sync="off",.external_edge="rising",.frame_tolerance_us=50,.frame_sync_gate=1};
}
static int safe_id(const char *v, size_t max) {
    if(!*v || strlen(v)>=max) return 0;
    for(;*v;v++) if(!isalnum((unsigned char)*v)&&*v!='_'&&*v!='-'&&*v!='.') return 0;
    return 1;
}
static int in_range(unsigned long n,unsigned long min,unsigned long max){return n>=min&&n<=max;}
int config_set(struct cam_config *c,const char *k,const char *v) {
    char *e; unsigned long n; struct in_addr addr;
#define STR(KEY,FIELD,CHECK) if(!strcmp(k,KEY)) { if(!(CHECK)||strlen(v)>=sizeof(c->FIELD)) return -1; strcpy(c->FIELD,v); return 0; }
    STR("device_id",device_id,safe_id(v,64))
    STR("sensor",sensor,!strcmp(v,"sc4336p")||!strcmp(v,"sc450ai")||!strcmp(v,"sc500ai")||!strcmp(v,"imx662"))
    STR("codec",codec,!strcmp(v,"h264")||!strcmp(v,"h265"))
    STR("ptp_mode",ptp_mode,!strcmp(v,"software")||!strcmp(v,"off"))
    STR("rc_mode",rc_mode,!strcmp(v,"cbr")||!strcmp(v,"vbr"))
    STR("frame_sync",frame_sync,!strcmp(v,"off")||!strcmp(v,"software")||!strcmp(v,"external"))
    STR("external_edge",external_edge,!strcmp(v,"rising")||!strcmp(v,"falling"))
    STR("interface",interface,safe_id(v,16))
    STR("ip",ip,inet_pton(AF_INET,v,&addr)==1)
    STR("netmask",netmask,inet_pton(AF_INET,v,&addr)==1)
    STR("gateway",gateway,inet_pton(AF_INET,v,&addr)==1)
#undef STR
    if(!*v || !isdigit((unsigned char)*v)) return -1;
    errno=0; n=strtoul(v,&e,10); if(errno||*e||n>10000000) return -1;
#define NUM(KEY,FIELD,MIN,MAX) if(!strcmp(k,KEY)) { if(!in_range(n,MIN,MAX)) return -1; c->FIELD=(unsigned)n; return 0; }
    NUM("width",width,640,2560) NUM("height",height,360,1440)
    NUM("fps",fps,1,30) NUM("bitrate_kbps",bitrate_kbps,64,20000)
    NUM("gop",gop,1,300) NUM("rtsp_port",rtsp_port,1,65535)
    NUM("ptp_domain",ptp_domain,0UL,127) NUM("freeze_timeout_ms",freeze_timeout_ms,1000,60000)
    NUM("watchdog",watchdog,0UL,2) NUM("mirror",mirror,0UL,1) NUM("flip",flip,0UL,1)
    if(!strcmp(k,"exposure_level")){if(n>5)return -1;c->exposure_level=n;if(n)c->exposure_us=config_exposure_level_us(n);return 0;}
    if(!strcmp(k,"exposure_us")){if(!in_range(n,1,1000000))return -1;c->exposure_us=n;c->exposure_level=0;return 0;}
    NUM("gain_auto",gain_auto,1UL,1) NUM("gain_max_q10",gain_max_q10,1024,16384)
    NUM("digital_gain_max_q10",digital_gain_max_q10,1024,2048) NUM("isp_gain_max_q10",isp_gain_max_q10,1024,4096)
    NUM("ae_auto",ae_auto,0UL,1) NUM("gain_q10",gain_q10,1024,262144)
    NUM("awb_auto",awb_auto,0UL,1) NUM("wb_r",wb_r,1,4095) NUM("wb_g",wb_g,1,4095) NUM("wb_b",wb_b,1,4095)
    NUM("drc",drc,0UL,1) NUM("denoise",denoise,0UL,1) NUM("sharpen",sharpen,0UL,1) NUM("dehaze",dehaze,0UL,1)
    NUM("brightness",brightness,0UL,100) NUM("contrast",contrast,0UL,100) NUM("saturation",saturation,0UL,100)
    NUM("low_delay",low_delay,0UL,1) NUM("profile",profile,0UL,2) NUM("jpeg_quality",jpeg_quality,1,99)
    NUM("capture_pts_assumed",capture_pts_assumed,0UL,1)
    NUM("wdr",wdr,0UL,1) NUM("gamma",gamma,0UL,1) NUM("shading",shading,0UL,1)
    NUM("defect_pixel",defect_pixel,0UL,1) NUM("ldci",ldci,0UL,1)
    NUM("frame_phase_us",frame_phase_us,0UL,999999)
    NUM("frame_tolerance_us",frame_tolerance_us,10,2000)
    NUM("frame_sync_gate",frame_sync_gate,0UL,1)
#undef NUM
    return -1;
}
const char *config_keys(void) {
    return "device_id sensor codec interface ip netmask gateway ptp_mode rc_mode frame_sync external_edge width height fps bitrate_kbps gop rtsp_port ptp_domain freeze_timeout_ms watchdog mirror flip ae_auto exposure_us exposure_level gain_auto gain_max_q10 digital_gain_max_q10 isp_gain_max_q10 gain_q10 awb_auto wb_r wb_g wb_b drc denoise sharpen dehaze brightness contrast saturation low_delay profile jpeg_quality capture_pts_assumed wdr gamma shading defect_pixel ldci frame_phase_us frame_tolerance_us frame_sync_gate";
}
const char *config_writable_keys(void) {
    /* gain_auto is policy, gain_q10 is a retained legacy value, not a manual
     * runtime gain control. Both remain readable for compatibility. */
    return "device_id sensor codec interface ip netmask gateway ptp_mode rc_mode frame_sync external_edge width height fps bitrate_kbps gop rtsp_port ptp_domain freeze_timeout_ms watchdog mirror flip ae_auto exposure_us exposure_level gain_max_q10 digital_gain_max_q10 isp_gain_max_q10 awb_auto wb_r wb_g wb_b drc denoise sharpen dehaze brightness contrast saturation low_delay profile jpeg_quality capture_pts_assumed wdr gamma shading defect_pixel ldci frame_phase_us frame_tolerance_us frame_sync_gate";
}
int config_get(const struct cam_config *c,const char *key,char *out,size_t cap) {
#define STR(F) if(!strcmp(key,#F))return snprintf(out,cap,"%s",c->F)>=(int)cap?-1:0;
    STR(device_id) STR(sensor) STR(codec) STR(interface) STR(ip) STR(netmask) STR(gateway) STR(ptp_mode) STR(rc_mode) STR(frame_sync) STR(external_edge)
#undef STR
#define NUM(F) if(!strcmp(key,#F))return snprintf(out,cap,"%u",c->F)>=(int)cap?-1:0;
    NUM(width) NUM(height) NUM(fps) NUM(bitrate_kbps) NUM(gop) NUM(rtsp_port) NUM(ptp_domain) NUM(freeze_timeout_ms) NUM(watchdog) NUM(mirror) NUM(flip)
    NUM(ae_auto) NUM(exposure_us) NUM(exposure_level) NUM(gain_auto) NUM(gain_max_q10) NUM(digital_gain_max_q10) NUM(isp_gain_max_q10) NUM(gain_q10)
    NUM(awb_auto) NUM(wb_r) NUM(wb_g) NUM(wb_b) NUM(drc) NUM(denoise) NUM(sharpen) NUM(dehaze) NUM(brightness) NUM(contrast) NUM(saturation)
    NUM(low_delay) NUM(profile) NUM(jpeg_quality) NUM(capture_pts_assumed) NUM(wdr) NUM(gamma) NUM(shading) NUM(defect_pixel) NUM(ldci)
    NUM(frame_phase_us) NUM(frame_tolerance_us) NUM(frame_sync_gate)
#undef NUM
    return -1;
}
static char *trim(char *s) {
    while(isspace((unsigned char)*s)) s++;
    char *e=s+strlen(s); while(e>s && isspace((unsigned char)e[-1])) *--e=0;
    return s;
}
int config_validate(const struct cam_config *c){
    if(!in_range(c->gain_max_q10,1024,16384)||!in_range(c->digital_gain_max_q10,1024,2048)||!in_range(c->isp_gain_max_q10,1024,4096)||c->gain_auto!=1||c->exposure_level>5||(c->exposure_level&&c->exposure_us!=config_exposure_level_us(c->exposure_level))||
       !c->fps||c->fps>30||(c->width&1)||(c->height&1)||
       (strcmp(c->external_edge,"rising")&&strcmp(c->external_edge,"falling"))||
       (!c->ae_auto&&c->exposure_us>1000000/c->fps)||
       (c->wdr&&strcmp(c->sensor,"sc450ai")&&strcmp(c->sensor,"sc500ai")))return -1;
    if(!strcmp(c->frame_sync,"off"))return 0;
    if(strcmp(c->sensor,"sc4336p")||c->wdr||c->ae_auto||c->fps<3||
       c->exposure_us+500>=1000000/c->fps||!c->capture_pts_assumed||
       (uint64_t)c->frame_phase_us*c->fps>=1000000||
       (uint64_t)c->frame_tolerance_us*c->fps>=250000)return -1;
    if(!strcmp(c->frame_sync,"external"))return 0;
    if(strcmp(c->frame_sync,"software")||strcmp(c->ptp_mode,"software"))return -1;
    return 0;
}
int config_load(const char *path,struct cam_config *c,char *err,size_t cap) {
    FILE *f=fopen(path,"r"); char line[256]; unsigned row=0;
    if(!f) {snprintf(err,cap,"open %s: %s",path,strerror(errno));return -1;}
    config_defaults(c);
    while(fgets(line,sizeof line,f)) {
        row++; if(!strchr(line,'\n')&&!feof(f)) goto bad;
        char *s=trim(line); if(!*s||*s=='#')continue;
        char *e=strchr(s,'='); if(!e)goto bad; *e++=0;
        if(config_set(c,trim(s),trim(e)))goto bad;
    }
    if(ferror(f))goto bad;
    if(config_validate(c))goto bad;
    fclose(f); return 0;
bad: snprintf(err,cap,"invalid configuration at %s:%u",path,row);fclose(f);return -1;
}
int config_save(const char *path,const struct cam_config *c) {
    char tmp[512],dir[512]; int fd=-1,d=-1,rc=-1; FILE *f=NULL;
    if(strlen(path)>480||config_validate(c)) return -1;
    snprintf(tmp,sizeof tmp,"%s.tmp.XXXXXX",path);
    if((fd=mkstemp(tmp))<0)return -1;
    if(!(f=fdopen(fd,"w"))){close(fd);unlink(tmp);return -1;}
#define OUT(FIELD) fprintf(f,#FIELD "=%u\n",c->FIELD)
    fprintf(f,"device_id=%s\nsensor=%s\ncodec=%s\ninterface=%s\nip=%s\nnetmask=%s\ngateway=%s\n",
            c->device_id,c->sensor,c->codec,c->interface,c->ip,c->netmask,c->gateway);
    OUT(width);OUT(height);OUT(fps);OUT(bitrate_kbps);OUT(gop);OUT(rtsp_port);OUT(ptp_domain);
    OUT(freeze_timeout_ms);OUT(watchdog);OUT(mirror);OUT(flip);
    fprintf(f,"ptp_mode=%s\nrc_mode=%s\n",c->ptp_mode,c->rc_mode);
    OUT(ae_auto);OUT(exposure_us);OUT(exposure_level);OUT(gain_auto);OUT(gain_max_q10);OUT(digital_gain_max_q10);OUT(isp_gain_max_q10);OUT(gain_q10);OUT(awb_auto);OUT(wb_r);OUT(wb_g);OUT(wb_b);
    OUT(drc);OUT(denoise);OUT(sharpen);OUT(dehaze);OUT(brightness);OUT(contrast);OUT(saturation);
    OUT(low_delay);OUT(profile);OUT(jpeg_quality);OUT(capture_pts_assumed);
    OUT(wdr);OUT(gamma);OUT(shading);OUT(defect_pixel);OUT(ldci);
    fprintf(f,"frame_sync=%s\nexternal_edge=%s\n",c->frame_sync,c->external_edge);OUT(frame_phase_us);OUT(frame_tolerance_us);OUT(frame_sync_gate);
#undef OUT
    if(fflush(f)||fsync(fd))goto end;
    if(fclose(f)){f=NULL;goto end;} f=NULL;
    if(rename(tmp,path))goto end;
    strcpy(dir,path);char *slash=strrchr(dir,'/');if(slash)*slash=0;else strcpy(dir,".");
    d=open(*dir?dir:"/",O_RDONLY|O_DIRECTORY);
    if(d>=0 && fsync(d)==0)rc=0;
end: if(f)fclose(f);if(d>=0)close(d);unlink(tmp);return rc;
}
