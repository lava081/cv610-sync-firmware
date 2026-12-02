/* SPDX-License-Identifier: MIT */
#include "camera.h"
#include <string.h>
static void be32(uint8_t *p,uint32_t n){p[0]=n>>24;p[1]=n>>16;p[2]=n>>8;p[3]=n;}
static size_t prefix(const uint8_t *p,size_t n){if(n>=3&&!p[0]&&!p[1]){if(p[2]==1)return 3;if(n>=4&&!p[2]&&p[3]==1)return 4;}return 0;}
int rtp_packetize(const uint8_t *d,size_t n,int h265,uint32_t ts,uint16_t *seq,uint32_t ssrc,
                 int (*emit)(void *,const uint8_t *,size_t),void *ctx) {
    size_t at=0;int count=0;
    if(!d||!n||n>CAM_MAX_FRAME)return -1;
    while(at<n){
        size_t start=at+prefix(d+at,n-at),end=start;
        while(end<n&&!prefix(d+end,n-end))end++;
        if(end==start){at=end;continue;}
        size_t len=end-start;const uint8_t *nal=d+start;int last=end==n;
        uint8_t p[1400]={0x80,96};be32(p+4,ts);be32(p+8,ssrc);
        if(len<=1388){
            p[1]|=last?0x80:0;p[2]=*seq>>8;p[3]=(*seq)++;memcpy(p+12,nal,len);
            if(emit(ctx,p,12+len))return -1;count++;
        }else{
            if(h265&&len<3)return -1;
            size_t off=h265?2:1,header=h265?3:2;int first=1;
            while(off<len){
                size_t take=len-off;if(take>1388-header)take=1388-header;
                int final=off+take==len;p[1]=96|((last&&final)?0x80:0);p[2]=*seq>>8;p[3]=(*seq)++;
                if(h265){p[12]=(nal[0]&0x81)|(49<<1);p[13]=nal[1];p[14]=((nal[0]>>1)&63)|(first?0x80:0)|(final?0x40:0);}
                else{p[12]=(nal[0]&0xe0)|28;p[13]=(nal[0]&31)|(first?0x80:0)|(final?0x40:0);}
                memcpy(p+12+header,nal+off,take);if(emit(ctx,p,12+header+take))return -1;
                off+=take;first=0;count++;
            }
        }at=end;
    }return count;
}
