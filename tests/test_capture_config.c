/* SPDX-License-Identifier: MIT */
#define _POSIX_C_SOURCE 200809L
#include "camera.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const char network[] = "\"network\":{\"interface\":\"eth0\",\"ip\":\"192.168.50.21\",\"netmask\":\"255.255.255.0\",\"gateway\":\"0.0.0.0\"}";
static void write_json(const char *path, const char *capture)
{
    FILE *f=fopen(path,"w");assert(f);
    assert(fprintf(f,"{%s%s%s}",network,*capture?",":"",capture)>0);
    assert(!fclose(f));
}
static void rejected(const char *path, struct cam_config *cfg, const char *capture)
{
    struct cam_config before=*cfg;
    write_json(path,capture);
    assert(config_apply_deploy(path,cfg));
    assert(!memcmp(cfg,&before,sizeof before));
}
int main(void)
{
    char path[]="/tmp/cam-capture-config-XXXXXX";
    int fd=mkstemp(path);assert(fd>=0);close(fd);
    struct cam_config c;config_defaults(&c);
    assert(!strcmp(c.frame_sync,"off")&&!c.ae_auto&&!strcmp(c.external_edge,"rising"));
    write_json(path,"");assert(!config_apply_deploy(path,&c));
    assert(!strcmp(c.frame_sync,"off")&&!c.ae_auto);
    write_json(path,"\"capture\":{\"mode\":\"synchronized\",\"phase_us\":33333,\"tolerance_us\":10,\"gate_unsynced\":true,\"exposure_us\":10000}");
    assert(!config_apply_deploy(path,&c));
    assert(!strcmp(c.frame_sync,"software")&&!c.ae_auto&&c.frame_phase_us==33333&&c.frame_sync_gate);
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"phase_us\":33334}");
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"mode\":\"external\"}");
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"typo\":1}");
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"gate_unsynced\":2}");
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"phase_us\":01}");
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"phase_us\":1e2}");
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"exposure_us\":33300}");
    rejected(path,&c,"\"capture\":{\"phase_us\":0}");
    rejected(path,&c,"\"capture\":{}");
    rejected(path,&c,"\"capture\":{\"mode\":\"external\"},\"capture\":{\"mode\":\"external\"}");
    rejected(path,&c,"\"target\":{\"telnet_port\":9999999999999999999999999999999999999999}");
    assert(!config_set(&c,"ptp_mode","off"));
    write_json(path,"\"capture\":{\"mode\":\"external\",\"gate_unsynced\":false,\"exposure_us\":10000,\"trigger_edge\":\"falling\"}");
    assert(!config_apply_deploy(path,&c));
    assert(!strcmp(c.frame_sync,"external")&&!c.ae_auto&&!c.frame_sync_gate&&!strcmp(c.external_edge,"falling"));
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\"}");
    rejected(path,&c,"\"capture\":{\"mode\":\"external\",\"trigger_edge\":\"both\"}");
    rejected(path,&c,"\"capture\":{\"mode\":\"external\",\"trigger_edge\":1}");
    rejected(path,&c,"\"capture\":{\"mode\":\"external\",\"trigger_edge\":\"rising\",\"trigger_edge\":\"falling\"}");
    c.fps=1;
    rejected(path,&c,"\"capture\":{\"mode\":\"external\",\"exposure_us\":10000}");
    c.fps=2;
    rejected(path,&c,"\"capture\":{\"mode\":\"external\",\"exposure_us\":10000}");
    c.fps=3;
    write_json(path,"\"capture\":{\"mode\":\"external\",\"exposure_us\":100000}");
    assert(!config_apply_deploy(path,&c));
    assert(!strcmp(c.frame_sync,"external")&&c.exposure_us==100000&&!strcmp(c.external_edge,"falling"));
    rejected(path,&c,"\"capture\":{\"mode\":\"external\",\"exposure_us\":333000}");
    assert(!config_set(&c,"ptp_mode","software"));
    c.fps=1;
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\"}");
    c.fps=2;
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\"}");
    write_json(path,"\"capture\":{\"mode\":\"free_running\",\"gate_unsynced\":0}");
    assert(!config_apply_deploy(path,&c));
    assert(!strcmp(c.frame_sync,"off"));
    struct cam_config loaded;char error[256];
    assert(!config_save(path,&c));assert(!config_load(path,&loaded,error,sizeof error));
    assert(!strcmp(loaded.frame_sync,"off")&&!loaded.frame_sync_gate&&loaded.fps==2&&!strcmp(loaded.external_edge,"falling"));
    c.fps=30;
    write_json(path,"\"capture\":{\"mode\":\"synchronized\",\"exposure_level\":5,\"gain_auto\":true,\"gain_max_q10\":8192,\"gop\":15}");
    assert(!config_apply_deploy(path,&c)&&c.exposure_level==5&&c.exposure_us==30000&&c.gain_auto&&c.gain_max_q10==8192&&c.gop==15);
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"gop\":0}");
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"gop\":301}");
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"exposure_level\":6}");
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"exposure_level\":3,\"exposure_us\":10000}");
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"exposure_us\":10000,\"exposure_level\":3}");
    rejected(path,&c,"\"capture\":{\"mode\":\"synchronized\",\"gain_auto\":false}");
    assert(!config_save(path,&c)&&!config_load(path,&loaded,error,sizeof error));
    assert(loaded.exposure_level==5&&loaded.exposure_us==30000&&loaded.gain_auto&&loaded.gain_max_q10==8192&&loaded.gop==15);
    unlink(path);
    puts("PASS capture config: legacy JSON, synchronized/GPIO-reference/free-running startup settings, edge selection, fixed exposure, strict schema, atomic rejection");
    return 0;
}
