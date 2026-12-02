/* SPDX-License-Identifier: MIT */
#define _DEFAULT_SOURCE
#include <errno.h>
#include <linux/ethtool.h>
#include <linux/net_tstamp.h>
#include <linux/sockios.h>
#include <net/if.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <unistd.h>
int main(int argc,char **argv){
    int mode=argc==3&&!strcmp(argv[1],"--mode");const char *name=mode?argv[2]:argc==2?argv[1]:NULL;
    if(!name||strlen(name)>=IFNAMSIZ)return 2;int fd=socket(AF_INET,SOCK_DGRAM,0);if(fd<0)return 1;
    struct ethtool_ts_info ts={.cmd=ETHTOOL_GET_TS_INFO,.phc_index=-1};struct ifreq request={0};strcpy(request.ifr_name,name);request.ifr_data=(void*)&ts;
    int rc=ioctl(fd,SIOCETHTOOL,&request);close(fd);
    unsigned need=SOF_TIMESTAMPING_TX_HARDWARE|SOF_TIMESTAMPING_RX_HARDWARE|SOF_TIMESTAMPING_RAW_HARDWARE;
    int hardware=!rc&&ts.phc_index>=0&&(ts.so_timestamping&need)==need&&ts.tx_types&&(ts.rx_filters);
    if(mode){puts(hardware?"hardware":"software");return 0;}
    printf("{\"interface\":\"%s\",\"query_supported\":%s,\"phc_index\":%d,\"hardware_ptp\":%s,\"timestamping_flags\":%u,\"tx_types\":%u,\"rx_filters\":%u}\n",name,rc?"false":"true",ts.phc_index,hardware?"true":"false",ts.so_timestamping,ts.tx_types,ts.rx_filters);return 0;
}
