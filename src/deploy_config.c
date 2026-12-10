#define _POSIX_C_SOURCE 200809L
/* SPDX-License-Identifier: MIT
 * Strict, bounded parser for the external deployment schema. Configuration
 * strings use unescaped ASCII, sufficient for addresses, modes and paths.
 */
#include "camera.h"
#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

struct parser {const char *p;struct cam_config result;unsigned fields,groups;const char *capture_start,*capture_end,*network_start,*network_end;};
static void ws(struct parser *p){while(isspace((unsigned char)*p->p))p->p++;}
static int ch(struct parser *p,char c){ws(p);if(*p->p!=c)return -1;p->p++;return 0;}
static int string(struct parser *p,char *out,size_t cap){
    if(ch(p,'"'))return -1;size_t n=0;
    while(*p->p&&*p->p!='"'){unsigned char c=*p->p++;if(c<32||c>126||c=='\\'||n+1>=cap)return -1;out[n++]=c;}
    if(*p->p!='"')return -1;p->p++;out[n]=0;return 0;
}
static int number(struct parser *p,char *out,size_t cap){
    ws(p);if(!isdigit((unsigned char)*p->p))return -1;
    const char *start=p->p;
    while(isdigit((unsigned char)*p->p))p->p++;
    size_t n=(size_t)(p->p-start);
    if(n>=cap||(n>1&&*start=='0'))return -1;
    memcpy(out,start,n);out[n]=0;return 0;
}
static int boolean(struct parser *p,char *out,size_t cap){
    ws(p);
    if(!strncmp(p->p,"true",4)){p->p+=4;strcpy(out,"1");return 0;}
    if(!strncmp(p->p,"false",5)){p->p+=5;strcpy(out,"0");return 0;}
    return number(p,out,cap);
}
static int field(struct parser *p,const char *group){
    char key[32],value[256];if(string(p,key,sizeof key)||ch(p,':'))return -1;ws(p);
    if(!strcmp(group,"network")){
        const char *keys[]={"interface","ip","netmask","gateway"};unsigned i;
        for(i=0;i<4;i++)if(!strcmp(key,keys[i]))break;
        if(i==4||(p->fields&(1U<<i))||string(p,value,sizeof value)||config_set(&p->result,key,value))return -1;
        p->fields|=1U<<i;return 0;
    }
    if(!strcmp(group,"target")){
        if(!strcmp(key,"factory_ip")){
            struct in_addr addr;if(p->fields&16||string(p,value,sizeof value)||inet_pton(AF_INET,value,&addr)!=1)return -1;p->fields|=16;return 0;
        }
        if(!strcmp(key,"telnet_port")){
            if(p->fields&32||number(p,value,sizeof value))return -1;
            char *end;errno=0;unsigned long port=strtoul(value,&end,10);
            if(errno||*end||port<1||port>65535)return -1;p->fields|=32;return 0;
        }
        return -1;
    }
    if(!strcmp(group,"capture")){
        const char *keys[]={"mode","phase_us","tolerance_us","gate_unsynced","exposure_us","trigger_edge","exposure_level","gain_auto","gain_max_q10","digital_gain_max_q10","isp_gain_max_q10","gop"};
        const char *settings[]={"frame_sync","frame_phase_us","frame_tolerance_us","frame_sync_gate","exposure_us","external_edge","exposure_level","gain_auto","gain_max_q10","digital_gain_max_q10","isp_gain_max_q10","gop"};
        unsigned i;for(i=0;i<12;i++)if(!strcmp(key,keys[i]))break;
        if(i==12||(p->fields&(1U<<(i+6))))return -1;
        if((i==4&&(p->fields&(1U<<12)))||(i==6&&(p->fields&(1U<<10))))return -1;
        if(i==0){
            if(string(p,value,sizeof value))return -1;
            const char *mode=!strcmp(value,"synchronized")?"software":!strcmp(value,"external")?"external":!strcmp(value,"free_running")?"off":NULL;
            if(!mode||config_set(&p->result,"frame_sync",mode))return -1;
            /* Explicit synchronized/external-reference operation uses fixed exposure.
             * Old JSON files without capture retain their existing settings. */
            if(strcmp(mode,"off"))p->result.ae_auto=0;
        }else if(i==5){
            if(string(p,value,sizeof value)||config_set(&p->result,settings[i],value))return -1;
        }else{
            if(((i==3||i==7)?boolean(p,value,sizeof value):number(p,value,sizeof value))||
               config_set(&p->result,settings[i],value))return -1;
        }
        p->fields|=1U<<(i+6);return 0;
    }
    return -1;
}
static int group(struct parser *p){
    char key[32];ws(p);const char *start=p->p;if(string(p,key,sizeof key)||ch(p,':')||ch(p,'{'))return -1;
    unsigned bit=!strcmp(key,"network")?1:!strcmp(key,"target")?2:!strcmp(key,"capture")?4:0;
    if(!bit||(p->groups&bit))return -1;p->groups|=bit;
    ws(p);if(*p->p=='}')p->p++;
    else for(;;){if(field(p,key))return -1;ws(p);if(*p->p=='}'){p->p++;break;}if(ch(p,','))return -1;}
    if(bit==4){p->capture_start=start;p->capture_end=p->p;}
    if(bit==1){p->network_start=start;p->network_end=p->p;}
    return 0;
}
int config_apply_deploy(const char *path,struct cam_config *c){
    FILE *f=fopen(path,"rb");if(!f)return -1;char data[4096];size_t n=fread(data,1,sizeof data-1,f);int more=fgetc(f);int bad=ferror(f);fclose(f);
    if(more!=EOF||bad||memchr(data,0,n))return -1;data[n]=0;
    struct parser p={.p=data,.result=*c};if(ch(&p,'{'))return -1;
    for(;;){if(group(&p))return -1;ws(&p);if(*p.p=='}'){p.p++;break;}if(ch(&p,','))return -1;}
    ws(&p);if(*p.p||(p.fields&15)!=15||((p.groups&4)&&!(p.fields&64)))return -1;
    struct in_addr addr;inet_pton(AF_INET,p.result.netmask,&addr);uint32_t inv=~ntohl(addr.s_addr);
    if((inv&(inv+1))||config_validate(&p.result))return -1;
    *c=p.result;return 0;
}

/* Replace only the selected authority object. Other groups and target details
 * remain byte-for-byte unchanged. Validation precedes the atomic rename. */
int config_patch_deploy(const char *path,const struct cam_config *c,int network){
    if(config_validate(c))return -1;
    struct in_addr mask;if(inet_pton(AF_INET,c->netmask,&mask)!=1)return -1;uint32_t inv=~ntohl(mask.s_addr);if(inv&(inv+1))return -1;
    FILE *f=fopen(path,"rb");if(!f)return -1;char data[4096];size_t n=fread(data,1,sizeof data-1,f);int extra=fgetc(f),bad=ferror(f);fclose(f);
    if(extra!=EOF||bad||memchr(data,0,n))return -1;data[n]=0;
    struct parser p={.p=data,.result=*c};if(ch(&p,'{'))return -1;
    for(;;){if(group(&p))return -1;ws(&p);if(*p.p=='}'){p.p++;break;}if(ch(&p,','))return -1;}
    ws(&p);if(*p.p||(p.fields&15)!=15||((p.groups&4)&&!(p.fields&64)))return -1;
    const char *a=network?p.network_start:p.capture_start,*b=network?p.network_end:p.capture_end;
    char object[1536];int len;
    if(network)len=snprintf(object,sizeof object,"\"network\":{\"interface\":\"%s\",\"ip\":\"%s\",\"netmask\":\"%s\",\"gateway\":\"%s\"}",c->interface,c->ip,c->netmask,c->gateway);
    else {char exposure[80];snprintf(exposure,sizeof exposure,"\"%s\":%u",c->exposure_level?"exposure_level":"exposure_us",c->exposure_level?c->exposure_level:c->exposure_us);
        len=snprintf(object,sizeof object,"\"capture\":{\"mode\":\"%s\",\"phase_us\":%u,\"tolerance_us\":%u,\"gate_unsynced\":%s,%s,\"trigger_edge\":\"%s\",\"gain_auto\":%s,\"gain_max_q10\":%u,\"digital_gain_max_q10\":%u,\"isp_gain_max_q10\":%u,\"gop\":%u}",!strcmp(c->frame_sync,"software")?"synchronized":!strcmp(c->frame_sync,"external")?"external":"free_running",c->frame_phase_us,c->frame_tolerance_us,c->frame_sync_gate?"true":"false",exposure,c->external_edge,c->gain_auto?"true":"false",c->gain_max_q10,c->digital_gain_max_q10,c->isp_gain_max_q10,c->gop);
    }
    if(len<0||(size_t)len>=sizeof object)return -1;
    char output[6144];int size;
    if(a&&b)size=snprintf(output,sizeof output,"%.*s%s%s",(int)(a-data),data,object,b);
    else {const char *end=data+n;while(end>data&&isspace((unsigned char)end[-1]))end--;if(end==data||end[-1]!='}')return -1;size=snprintf(output,sizeof output,"%.*s,%s}\n",(int)(end-data-1),data,object);}
    if(size<0||(size_t)size>=sizeof data)return -1;
    char tmp[512],dir[512];if(strlen(path)>480)return -1;snprintf(tmp,sizeof tmp,"%s.tmp.XXXXXX",path);
    int fd=mkstemp(tmp);if(fd<0)return -1;f=fdopen(fd,"w");if(!f){close(fd);unlink(tmp);return -1;}
    int rc=fwrite(output,1,size,f)!=(size_t)size||fflush(f)||fsync(fd);if(fclose(f))rc=1;
    if(!rc&&rename(tmp,path))rc=1;
    strcpy(dir,path);char *slash=strrchr(dir,'/');if(slash)*slash=0;else strcpy(dir,".");
    if(!rc){int d=open(*dir?dir:"/",O_RDONLY|O_DIRECTORY);if(d<0)rc=1;else {if(fsync(d))rc=1;close(d);}}
    unlink(tmp);return rc?-1:0;
}
