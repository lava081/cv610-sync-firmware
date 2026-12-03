/* SPDX-License-Identifier: MIT */
#define _POSIX_C_SOURCE 200809L
#include "camera.h"
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>
int main(int argc,char **argv){
    const char *sock=CAM_SOCKET,*config="/data/config/camera.conf";int i=1;
    while(i+1<argc&&argv[i][0]=='-'){if(!strcmp(argv[i],"-s"))sock=argv[i+1];else if(!strcmp(argv[i],"-c"))config=argv[i+1];else return 2;i+=2;}
    if(i>=argc)return 2;
    if(!strcmp(argv[i],"apply-deploy")&&i+2==argc){
        struct cam_config c;char err[256];if(config_load(config,&c,err,sizeof err)){fprintf(stderr,"%s\n",err);return 1;}
        if(config_apply_deploy(argv[i+1],&c)){fprintf(stderr,"invalid deploy.json; configuration unchanged\n");return 2;}
        if(config_save(config,&c)){perror("save");return 1;}puts("runtime deployment configuration applied; capture mode takes effect on next service start");return 0;
    }
    if(!strcmp(argv[i],"set")&&i+3==argc){struct cam_config c;char err[256];if(config_load(config,&c,err,sizeof err)){fprintf(stderr,"%s\n",err);return 1;}if(config_set(&c,argv[i+1],argv[i+2]))return 2;if(config_save(config,&c)){perror("save");return 1;}puts("{\"saved\":true,\"restart_required\":true,\"note\":\"deploy.json capture settings override camera.conf on startup\"}");return 0;}
    if(!strcmp(argv[i],"get")&&i+2==argc){
        struct cam_config c;char err[256];if(config_load(config,&c,err,sizeof err))return 1;
#define GET(F) if(!strcmp(argv[i+1],#F)){puts(c.F);return 0;}
        GET(interface) GET(ip) GET(netmask) GET(gateway) GET(device_id) GET(sensor) GET(codec) GET(ptp_mode) GET(frame_sync) GET(external_edge)
#undef GET
        if(!strcmp(argv[i+1],"ptp_domain")){printf("%u\n",c.ptp_domain);return 0;}
#define GET_NUM(F) if(!strcmp(argv[i+1],#F)){printf("%u\n",c.F);return 0;}
        GET_NUM(fps) GET_NUM(frame_phase_us) GET_NUM(frame_tolerance_us) GET_NUM(frame_sync_gate) GET_NUM(exposure_us) GET_NUM(exposure_level) GET_NUM(gain_auto) GET_NUM(gain_max_q10) GET_NUM(digital_gain_max_q10) GET_NUM(isp_gain_max_q10) GET_NUM(ae_auto) GET_NUM(gain_q10)
#undef GET_NUM
        return 2;
    }
    int frames=!strcmp(argv[i],"frames");
    if(frames){if(i+2!=argc)return 2;for(const char *p=argv[i+1];*p;p++)if(*p<'0'||*p>'9')return 2;}
    else if(i+1!=argc||(strcmp(argv[i],"status")&&strcmp(argv[i],"frame")&&strcmp(argv[i],"restart")&&strcmp(argv[i],"reload")&&strcmp(argv[i],"idr")&&strcmp(argv[i],"snapshot")&&strcmp(argv[i],"raw")&&strcmp(argv[i],"health")))return 2;
    struct sockaddr_un a={.sun_family=AF_UNIX};if(strlen(sock)>=sizeof a.sun_path)return 2;strcpy(a.sun_path,sock);
    int fd=socket(AF_UNIX,SOCK_STREAM,0);struct timeval timeout={2,0};setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof timeout);
    if(fd<0||connect(fd,(void*)&a,sizeof a)){perror("camera_ctl");return 1;}char req[64];int len=frames?snprintf(req,sizeof req,"frames %s\n",argv[i+1]):snprintf(req,sizeof req,"%s\n",argv[i]);if(len<=0||len>=(int)sizeof req||write(fd,req,len)!=len){close(fd);return 1;}
    char buf[4096];ssize_t n;while((n=read(fd,buf,sizeof buf))>0)if(fwrite(buf,1,n,stdout)!=(size_t)n){close(fd);return 1;}close(fd);return n<0?1:0;
}
