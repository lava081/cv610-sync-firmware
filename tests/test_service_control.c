/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include "camera.h"
#include <inttypes.h>
#include <assert.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
static int stopping;
static int commands;
static int exposure_writes, exposure_result;
int media_set_fixed_exposure(struct media *m,const struct cam_config *c){(void)m;(void)c;exposure_writes++;return exposure_result;}
void media_health(struct media *m,struct media_health *h){(void)m;memset(h,0,sizeof *h);h->isp_ok=1;h->gain_q10=2048;h->digital_gain_q10=h->isp_gain_q10=1024;h->exposure_us=10000;}
int media_command(struct media *m,const char *cmd){(void)m;(void)cmd;commands++;return 0;}
int frame_json(char *out,size_t n,const struct frame_meta *f,const char *d,const char *b){(void)f;(void)d;(void)b;return snprintf(out,n,"{}");}
#include "service_control.h"
static int request(struct service_control *s,const char *method,const char *body,char *out){out[0]=0;return service_parameters(s,method,body,strlen(body),out,8192);}
int main(void){
    char dir[]="/tmp/cam-control-XXXXXX";assert(mkdtemp(dir));char config[256],deploy[256],token[256];
    snprintf(config,sizeof config,"%s/camera.conf",dir);snprintf(deploy,sizeof deploy,"%s/deploy.json",dir);snprintf(token,sizeof token,"%s/token",dir);
    FILE *f=fopen(config,"w");assert(f);fputs("ae_auto=0\n",f);fclose(f);
    const char *prefix="{\"target\":{\"factory_ip\":\"192.168.1.168\",\"telnet_port\":23}, \"network\":{\"interface\":\"eth0\",\"ip\":\"192.168.50.22\",\"netmask\":\"255.255.255.0\",\"gateway\":\"0.0.0.0\"}";
    f=fopen(deploy,"w");assert(f);fprintf(f,"%s,\"capture\":{\"mode\":\"synchronized\",\"exposure_us\":10000}}",prefix);fclose(f);
    struct cam_config c;char err[256],out[8192];assert(!config_load(config,&c,err,sizeof err));assert(!config_apply_deploy(deploy,&c));
    struct frame_servo servo;frame_servo_init(&servo,&c);
    struct service_control s={.active=&c,.config_path=config,.deploy_path=deploy,.boot="test",.servo=&servo};
    assert(!service_control_authorize(&s,""));f=fopen(token,"w");assert(f);fputs("0123456789abcdef0123456789abcdef\n",f);fclose(f);service_control_token(&s,token);
    assert(service_control_authorize(&s,"0123456789abcdef0123456789abcdef"));assert(!service_control_authorize(&s,"bad"));
    assert(request(&s,"SET_PARAMETER","exposure_level: 5\r\ngain_max_q10: 8192\r\n",out)==200&&strstr(out,"restart_required"));
    struct cam_config updated;assert(!control_resolved(&s,&updated)&&updated.exposure_level==5&&updated.exposure_us==30000&&updated.gain_max_q10==8192);
    f=fopen(deploy,"r");assert(f);char data[4096];size_t n=fread(data,1,sizeof data-1,f);data[n]=0;fclose(f);assert(!strncmp(data,prefix,strlen(prefix)));
    assert(request(&s,"SET_PARAMETER","exposure_level: 3\r\nexposure_us: 10000\r\n",out)==451);
    assert(request(&s,"SET_PARAMETER","exposure_level: 6\r\n",out)==451);
    assert(request(&s,"SET_PARAMETER","exposure_level: 3\r\nwidth: 1280\r\n",out)==451);
    assert(request(&s,"SET_PARAMETER","exposure_level: 3\r\nexposure_level: 4\r\n",out)==400);
    assert(request(&s,"SET_PARAMETER","ae_auto: 1\r\n",out)==451);
    assert(request(&s,"SET_PARAMETER","gain_auto: 0\r\n",out)==451);
    assert(request(&s,"SET_PARAMETER","gain_auto: 1\r\n",out)==451);
    assert(request(&s,"SET_PARAMETER","gain_q10: 2048\r\n",out)==451);
    assert(!strstr(config_writable_keys()," gain_auto ")&&!strstr(config_writable_keys()," gain_q10 "));
    assert(request(&s,"GET_PARAMETER","gain_auto\r\ngain_q10\r\n",out)==200&&strstr(out,"\"gain_auto\":\"1\""));
    assert(request(&s,"GET_PARAMETER","capabilities\r\n",out)==200&&strstr(out,"always_enabled")&&strstr(out,"read_only_keys"));
    assert(request(&s,"GET_PARAMETER","config\r\nactive_config\r\nhealth\r\ncapabilities\r\n",out)==200&&strstr(out,"total_gain_q10\":2048")&&!strstr(out,s.token));
    assert(request(&s,"SET_PARAMETER","live_exposure_level: 0\r\n",out)==451);
    assert(request(&s,"SET_PARAMETER","live_exposure_level: 6\r\n",out)==451);
    assert(request(&s,"SET_PARAMETER","live_exposure_level: 1\r\ngain_max_q10: 8192\r\n",out)==451);
    assert(request(&s,"SET_PARAMETER","gain_max_q10: 8192\r\nlive_exposure_level: 1\r\n",out)==451);
    assert(exposure_writes==0);
    assert(request(&s,"SET_PARAMETER","live_exposure_level: 1\r\n",out)==200&&strstr(out,"\"restart_required\":false"));
    assert(c.exposure_level==1&&c.exposure_us==1000&&c.gain_max_q10==16384&&servo.max_rate==30);
    assert(request(&s,"SET_PARAMETER","live_exposure_level: 1\r\n",out)==200&&exposure_writes==1);
    assert(request(&s,"GET_PARAMETER","live_exposure_level\r\n",out)==200&&strstr(out,"\"level\":1,\"exposure_us\":1000"));
    assert(!control_resolved(&s,&updated)&&updated.exposure_level==5&&updated.exposure_us==30000);
    exposure_result=-EIO;
    assert(request(&s,"SET_PARAMETER","live_exposure_level: 4\r\n",out)==503);
    assert(c.exposure_level==1&&s.exposure_budget_us==20000&&!s.exposure_fault);
    exposure_result=-ENOTRECOVERABLE;
    assert(request(&s,"SET_PARAMETER","live_exposure_level: 4\r\n",out)==503&&s.exposure_fault);
    assert(request(&s,"GET_PARAMETER","live_exposure_level\r\n",out)==503);
    assert(request(&s,"SET_PARAMETER","ip: 192.168.50.23\r\n",out)==200&&strstr(out,"\"reboot_required\":true")&&strstr(out,"\"restart_required\":false"));
    assert(request(&s,"SET_PARAMETER","action: restart\r\n",out)==200&&!stopping);
    assert(request(&s,"SET_PARAMETER","gain_auto: 0\r\n",out)==455);service_parameters_flushed(&s);assert(stopping);
    stopping=0;assert(request(&s,"SET_PARAMETER","action: restart\r\n",out)==200);service_parameters_cancelled(&s);assert(!stopping&&!s.pending_action);
    assert(request(&s,"SET_PARAMETER","action: idr\r\n",out)==200&&!commands);service_parameters_flushed(&s);assert(commands==1);
    unlink(config);unlink(deploy);unlink(token);rmdir(dir);
    puts("PASS service RTSP semantics: atomic persistent capture, authority separation, validation, token exclusion, deferred actions");
}
