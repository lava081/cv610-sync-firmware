/* SPDX-License-Identifier: MIT
 * A small strict parser for the external deployment schema. Keys and values
 * deliberately accept only unescaped ASCII: addresses/names need no escapes.
 */
#include "camera.h"
#include <arpa/inet.h>
#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
struct parser {const char *p;struct cam_config result;unsigned fields,groups;};
static void ws(struct parser *p){while(isspace((unsigned char)*p->p))p->p++;}
static int ch(struct parser *p,char c){ws(p);if(*p->p!=c)return -1;p->p++;return 0;}
static int string(struct parser *p,char *out,size_t cap){
    if(ch(p,'"'))return -1;size_t n=0;
    while(*p->p&&*p->p!='"'){unsigned char c=*p->p++;if(c<32||c>126||c=='\\'||n+1>=cap)return -1;out[n++]=c;}
    if(*p->p!='"')return -1;p->p++;out[n]=0;return 0;
}
static int field(struct parser *p,const char *group){
    char key[32],value[64];if(string(p,key,sizeof key)||ch(p,':'))return -1;ws(p);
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
            if(p->fields&32||!isdigit((unsigned char)*p->p))return -1;
            char *end;unsigned long port=strtoul(p->p,&end,10);if(port<1||port>65535)return -1;p->p=end;p->fields|=32;return 0;
        }
    }return -1;
}
static int group(struct parser *p){
    char key[32];if(string(p,key,sizeof key)||ch(p,':')||ch(p,'{'))return -1;
    unsigned bit=!strcmp(key,"network")?1:!strcmp(key,"target")?2:0;
    if(!bit||(p->groups&bit))return -1;p->groups|=bit;
    ws(p);if(*p->p=='}'){p->p++;return 0;}
    for(;;){if(field(p,key))return -1;ws(p);if(*p->p=='}'){p->p++;return 0;}if(ch(p,','))return -1;}
}
int config_apply_deploy(const char *path,struct cam_config *c){
    FILE *f=fopen(path,"rb");if(!f)return -1;char data[4096];size_t n=fread(data,1,sizeof data-1,f);int more=fgetc(f);int bad=ferror(f);fclose(f);
    if(more!=EOF||bad||memchr(data,0,n))return -1;data[n]=0;
    struct parser p={.p=data,.result=*c};if(ch(&p,'{'))return -1;
    for(;;){if(group(&p))return -1;ws(&p);if(*p.p=='}'){p.p++;break;}if(ch(&p,','))return -1;}
    ws(&p);if(*p.p||(p.fields&15)!=15)return -1;
    /* Require a contiguous IPv4 netmask. */
    struct in_addr addr;inet_pton(AF_INET,p.result.netmask,&addr);uint32_t inv=~ntohl(addr.s_addr);
    if(inv&(inv+1))return -1;*c=p.result;return 0;
}
