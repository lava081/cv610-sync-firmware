/* SPDX-License-Identifier: MIT */
#include "flight_recorder.h"
#include <stdio.h>
#include <limits.h>
#include <string.h>
int main(int argc,char **argv){
    unsigned recent=16;const char *path=NULL;
    if(argc==2)path=argv[1];
    else if(argc==3&&!strcmp(argv[1],"--all")){recent=0;path=argv[2];}
    else if(argc==3&&!strcmp(argv[1],"--summary")){recent=UINT_MAX;path=argv[2];}
    else{fprintf(stderr,"usage: camera_flight_dump [--all|--summary] RING\n");return 2;}
    if(flight_dump(path,stdout,recent)){perror("flight snapshot");return 1;}
    return 0;
}
