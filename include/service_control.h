/* SPDX-License-Identifier: MIT
 * Private service-side RTSP parameter adapter; included by service.c only. */
#ifndef CAMERA_SERVICE_CONTROL_H
#define CAMERA_SERVICE_CONTROL_H
#include "rtsp_control.h"
#include <stdarg.h>
#include <ctype.h>
#include <errno.h>
struct service_control {
    struct cam_config *active;const char *config_path,*deploy_path,*boot;
    struct media *media;struct frame_meta *frame;char status[2048];
    struct frame_servo *servo;
    unsigned exposure_budget_us;
    int exposure_fault;
    int pending_action,last_action,last_result;char token[257];
    struct frame_meta *frames;uint64_t *frame_count;unsigned frame_capacity;
};
static void service_control_token(struct service_control *s,const char *path){
    FILE *f=fopen(path,"r");if(!f)return;char value[259];size_t n=fread(value,1,sizeof value,f);int bad=ferror(f);fclose(f);
    while(n&&(value[n-1]=='\n'||value[n-1]=='\r'))n--;
    if(bad||n<32||n>256)return;
    for(size_t i=0;i<n;i++)if((unsigned char)value[i]<33||(unsigned char)value[i]>126)return;
    memcpy(s->token,value,n);s->token[n]=0;
}
static int service_control_authorize(void *opaque,const char *token){
    struct service_control *s=opaque;size_t a=strlen(s->token),b=strlen(token);unsigned diff=(unsigned)(a^b);
    for(size_t i=0;i<256;i++){unsigned char x=i<a?(unsigned char)s->token[i]:0,y=i<b?(unsigned char)token[i]:0;diff|=x^y;}
    return a>=32&&diff==0;
}
static int control_append(char *out,size_t cap,size_t *used,const char *format,...){
    if(*used>=cap)return -1;va_list ap;va_start(ap,format);int n=vsnprintf(out+*used,cap-*used,format,ap);va_end(ap);
    if(n<0||(size_t)n>=cap-*used)return -1;*used+=n;return 0;
}
static int control_config_json(char *out,size_t cap,const struct cam_config *c){
    char keys[1024];snprintf(keys,sizeof keys,"%s",config_keys());char *save=NULL;size_t used=0;int first=1;
    if(control_append(out,cap,&used,"{"))return -1;
    for(char *key=strtok_r(keys," ",&save);key;key=strtok_r(NULL," ",&save)){
        char value[128];if(config_get(c,key,value,sizeof value)||control_append(out,cap,&used,"%s\"%s\":\"%s\"",first?"":",",key,value))return -1;first=0;
    }
    return control_append(out,cap,&used,"}");
}
static int control_authority(const char *key){
    if(!strcmp(key,"interface")||!strcmp(key,"ip")||!strcmp(key,"netmask")||!strcmp(key,"gateway"))return 2;
    if(!strcmp(key,"frame_sync")||!strcmp(key,"frame_phase_us")||!strcmp(key,"frame_tolerance_us")||!strcmp(key,"frame_sync_gate")||!strcmp(key,"external_edge")||!strcmp(key,"exposure_level")||!strcmp(key,"exposure_us")||!strcmp(key,"gain_auto")||!strcmp(key,"gain_max_q10")||!strcmp(key,"digital_gain_max_q10")||!strcmp(key,"isp_gain_max_q10"))return 1;
    return 0;
}
static int control_resolved(struct service_control *s,struct cam_config *c){
    char error[256];return config_load(s->config_path,c,error,sizeof error)||(s->deploy_path&&config_apply_deploy(s->deploy_path,c));
}
static char *control_trim(char *p){while(isspace((unsigned char)*p))p++;char *end=p+strlen(p);while(end>p&&isspace((unsigned char)end[-1]))*--end=0;return p;}
static int control_live_exposure(struct service_control *s, const char *value, char *out, size_t cap)
{
    struct cam_config next = *s->active;
    if (s->exposure_fault)
        return 503;
    if (next.ae_auto || config_set(&next, "exposure_level", value) || !next.exposure_level ||
        config_validate(&next))
        return 451;
    if (next.exposure_level != s->active->exposure_level) {
        /* The encoder can still deliver frames from either side of this ISP
         * update. The timestamp has no frame-specific shutter readback. */
        if (s->active->exposure_us > s->exposure_budget_us)
            s->exposure_budget_us = s->active->exposure_us;
        if (next.exposure_us > s->exposure_budget_us)
            s->exposure_budget_us = next.exposure_us;
        int result = media_set_fixed_exposure(s->media, &next);
        if (result) {
            s->exposure_fault = result == -ENOTRECOVERABLE;
            snprintf(out, cap, "{\"error\":\"E_ISP_EXPOSURE\"}");
            return 503;
        }
        *s->active = next;
        /* Presets fit every supported capture rate through 30 Hz. They can
         * only expand the ceiling relative to a longer custom exposure. */
        frame_servo_set_exposure(s->servo, next.exposure_us);
    }
    snprintf(out, cap, "{\"applied\":true,\"live_exposure_level\":%u,\"exposure_us\":%u,\"restart_required\":false}",
        next.exposure_level, next.exposure_us);
    return 200;
}
static int service_parameters(void *opaque,const char *method,const char *body,size_t length,char *out,size_t cap){
    struct service_control *s=opaque;char input[1025];if(length>1024||memchr(body,0,length))return 400;memcpy(input,body,length);input[length]=0;
    int set=!strcmp(method,"SET_PARAMETER");if(set&&s->pending_action)return 455;struct cam_config candidate;
    int have_candidate=0;
    char *save=NULL,*seen[32];unsigned count=0,exposure_fields=0;int authority=-1;size_t used=0;int first=1;
    if(!set&&control_append(out,cap,&used,"{"))return 500;
    for(char *line=strtok_r(input,"\r\n",&save);line;line=strtok_r(NULL,"\r\n",&save)){
        char *key=control_trim(line),*value=NULL;if(!*key)continue;
        uint64_t after=0;unsigned limit=16;
        if(!set&&!strncmp(key,"frames:",7)){
            char *spec=control_trim(key+7),*end=NULL;if(!isdigit((unsigned char)*spec))return 400;errno=0;after=strtoull(spec,&end,10);if(errno)return 400;
            if(*end==','){char *tail=NULL;unsigned long n=strtoul(end+1,&tail,10);if(tail==end+1||*tail||n<1||n>64)return 400;limit=n;}else if(*end)return 400;
            key[6]=0;
        }
        if(count==32)return 400;
        if(set){value=strchr(key,':');if(!value)return 400;*value++=0;key=control_trim(key);value=control_trim(value);}
        for(unsigned i=0;i<count;i++)if(!strcmp(seen[i],key))return 400;seen[count++]=key;
        if(set){
            if(!strcmp(key,"live_exposure_level")){
                if(count!=1||strtok_r(NULL,"\r\n",&save))return 451;
                return control_live_exposure(s,value,out,cap);
            }
            if(!strcmp(key,"action")){
                if(count!=1||strtok_r(NULL,"\r\n",&save)||s->pending_action)return 455;
                int action=!strcmp(value,"restart")?1:!strcmp(value,"reload")?2:!strcmp(value,"idr")?3:!strcmp(value,"snapshot")?4:!strcmp(value,"raw")?5:0;
                if(!action)return 451;s->pending_action=action;snprintf(out,cap,"{\"accepted\":true,\"action\":\"%s\"}",value);return 200;
            }
            if(!strcmp(key,"gain_auto")||!strcmp(key,"gain_q10")){snprintf(out,cap,"{\"error\":\"read-only parameter; automatic gain is always enabled\"}");return 451;}
            if(!have_candidate){if(control_resolved(s,&candidate)){snprintf(out,cap,"{\"error\":\"E_CONFIG\"}");return 500;}have_candidate=1;}
            int a=s->deploy_path?control_authority(key):0;if(authority>=0&&a!=authority){snprintf(out,cap,"{\"error\":\"mixed configuration authorities; split request\"}");return 451;}authority=a;
            if(!strcmp(key,"exposure_level"))exposure_fields|=1;if(!strcmp(key,"exposure_us"))exposure_fields|=2;
            if(exposure_fields==3||config_set(&candidate,key,value))return 451;
        }else{
            char item[4096];
            if(!strcmp(key,"config")){
                if(!have_candidate){if(control_resolved(s,&candidate))return 500;have_candidate=1;}
                if(control_config_json(item,sizeof item,&candidate))return 500;
            }
            else if(!strcmp(key,"active_config")){if(control_config_json(item,sizeof item,s->active))return 500;}
            else if(!strcmp(key,"live_exposure_level")){
                if(s->exposure_fault)return 503;
                snprintf(item,sizeof item,"{\"level\":%u,\"exposure_us\":%u}",s->active->exposure_level,s->active->exposure_us);
            }
            else if(!strcmp(key,"status"))snprintf(item,sizeof item,"%s",*s->status?s->status:"{\"initializing\":true}");
            else if(!strcmp(key,"control_last_result"))snprintf(item,sizeof item,"{\"action_id\":%d,\"result\":%d,\"pending\":%s}",s->last_action,s->last_result,s->pending_action?"true":"false");
            else if(!strcmp(key,"frames")){
                if(count!=1||strtok_r(NULL,"\r\n",&save))return 400;
                uint64_t total=s->frame_count?*s->frame_count:0,first_index=total>s->frame_capacity?total-s->frame_capacity:0,next=after;unsigned emitted=0;int more=0;
                if(control_append(out,cap,&used,"\"frames\":{\"available_first_seq\":%"PRIu64",\"available_count\":%"PRIu64",\"items\":[",total?s->frames[first_index%s->frame_capacity].seq:0,total-first_index))return 500;
                for(uint64_t j=first_index;j<total;j++){
                    const struct frame_meta *f=&s->frames[j%s->frame_capacity];if(f->seq<=after)continue;
                    if(emitted>=limit){more=1;break;}
                    int n=frame_json(item,sizeof item,f,s->active->device_id,s->boot);if(n<0||(size_t)n>=sizeof item)return 500;
                    if(used+(size_t)n+192>=cap){more=1;break;}
                    if(control_append(out,cap,&used,"%s%s",emitted?",":"",item))return 500;emitted++;next=f->seq;
                }
                return control_append(out,cap,&used,"],\"count\":%u,\"next_after_seq\":%"PRIu64",\"has_more\":%s}}",emitted,next,more?"true":"false")?500:200;
            }
            else if(!strcmp(key,"frame")){if(frame_json(item,sizeof item,s->frame,s->active->device_id,s->boot)<0)return 500;}
            else if(!strcmp(key,"health")){
                struct media_health h;media_health(s->media,&h);
                uint64_t gain=(uint64_t)h.gain_q10*h.digital_gain_q10*h.isp_gain_q10/(1024ULL*1024);
                snprintf(item,sizeof item,"{\"sensor_ok\":%s,\"isp_ok\":%s,\"exposure_us\":%u,\"analog_gain_q10\":%u,\"digital_gain_q10\":%u,\"isp_gain_q10\":%u,\"total_gain_q10\":%"PRIu64",\"average_luma\":%u,\"snapshot_state\":%d,\"raw_state\":%d,\"gain_at_minimum\":%s,\"gain_at_limit\":%s,\"captured\":%"PRIu64",\"capture_drops\":%"PRIu64",\"encode_drops_estimate\":%"PRIu64"}",h.sensor_ok?"true":"false",h.isp_ok?"true":"false",h.exposure_us,h.gain_q10,h.digital_gain_q10,h.isp_gain_q10,gain,h.average_luma,h.snapshot_state,h.raw_state,(h.isp_ok&&gain<=1024)?"true":"false",(h.isp_ok&&gain>=(uint64_t)s->active->gain_max_q10*s->active->digital_gain_max_q10*s->active->isp_gain_max_q10/(1024ULL*1024)*95/100)?"true":"false",h.captured,h.capture_drops,h.encode_drops);
            }else if(!strcmp(key,"capabilities"))snprintf(item,sizeof item,"{\"protocol\":\"rtsp-text-parameters-v1\",\"set_keys\":\"%s\",\"read_only_keys\":[\"gain_auto\",\"gain_q10\"],\"automatic_gain_policy\":\"always_enabled\",\"queries\":[\"config\",\"active_config\",\"status\",\"health\",\"frame\",\"frames\",\"control_last_result\",\"capabilities\",\"live_exposure_level\"],\"actions\":[\"restart\",\"reload\",\"idr\",\"snapshot\",\"raw\"],\"exposure_levels_us\":[1000,3000,10000,20000,30000],\"exposure_level_default\":3,\"exposure_level_custom\":0,\"live_exposure_level\":true,\"gain_max_q10_range\":[1024,16384],\"digital_gain_max_q10_range\":[1024,2048],\"isp_gain_max_q10_range\":[1024,4096],\"configuration_restart_required\":true,\"network_requires_reboot\":true,\"active_config_scope\":\"current_runtime_configuration\",\"mixed_authorities\":false}",config_writable_keys());
            else {
                if(!have_candidate){if(control_resolved(s,&candidate))return 500;have_candidate=1;}
                char valuebuf[128];if(config_get(&candidate,key,valuebuf,sizeof valuebuf))return 451;snprintf(item,sizeof item,"\"%s\"",valuebuf);
            }
            if(control_append(out,cap,&used,"%s\"%s\":%s",first?"":",",key,item))return 500;first=0;
        }
    }
    if(!count)return 400;
    if(!set)return control_append(out,cap,&used,"}")?500:200;
    if(config_validate(&candidate))return 451;
    int rc=authority>0?config_patch_deploy(s->deploy_path,&candidate,authority==2):config_save(s->config_path,&candidate);
    if(rc){snprintf(out,cap,"{\"error\":\"E_SAVE\"}");return 500;}
    snprintf(out,cap,"{\"saved\":true,\"restart_required\":%s,\"reboot_required\":%s}",authority==2?"false":"true",authority==2?"true":"false");return 200;
}
static void service_parameters_cancelled(void *opaque){((struct service_control *)opaque)->pending_action=0;}
static void service_parameters_flushed(void *opaque){
    struct service_control *s=opaque;int action=s->pending_action;s->pending_action=0;
    /* Restart/reload close the old stream only after the acknowledgement. New
     * service startup reacquires frame phase and emits IDR before gated RTP. */
    if(action){s->last_action=action;s->last_result=0;}
    if(action==1||action==2)stopping=1;
    else if(action>=3)s->last_result=media_command(s->media,action==3?"idr":action==4?"snapshot":"raw");
}
#endif
