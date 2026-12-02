# SPDX-License-Identifier: MIT
SHELL := /bin/bash
TOOLCHAIN ?= $(CURDIR)/gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc
CROSS_COMPILE ?= $(TOOLCHAIN)/bin/arm-linux-musleabi-
SDK ?= $(CURDIR)/third_party/mpp-sdk
CC_HOST ?= cc
WARN := -Wall -Wextra -Wformat=2 -Wshadow -Wno-misleading-indentation
COMMON_FLAGS := -std=c11 -O2 -g $(WARN) -Werror -Iinclude -D_FORTIFY_SOURCE=2 -fstack-protector-strong
ARM_FLAGS := -mcpu=cortex-a7 -mfloat-abi=softfp -mfpu=neon-vfpv4 -mthumb -DUSER_BIT_32 -DKERNEL_BIT_32 -Dhi3516cv610
LDFLAGS := -Wl,-z,relro,-z,now,-z,noexecstack
CORE := src/config.c src/deploy_config.c src/timestamp.c src/rtp.c src/rtsp.c
SDK_COMMON := sample_comm_sys sample_comm_isp sample_comm_vi sample_comm_vpss
SDK_OBJECTS := $(addprefix build/sdk/,$(addsuffix .o,$(SDK_COMMON)))
SDK_LIB_NAMES := ss_mpi ss_mpi_sysbind ss_mpi_sysmem ss_mpi_ae ss_mpi_isp ot_mpi_isp ss_mpi_awb dehaze extend_stats drc ldci bnr calcflicker ir_auto acs sns_hy006_3814_0011 sns_sc233hgs sns_sc233hgs_2l sns_sc4336p sns_sc450ai sns_sc500ai sns_imx662 sns_imx662_2l ss_mpi_aibnr svp_acl ss_mpi_km protobuf-c securec
SDK_LIBS := $(addprefix $(SDK)/lib/hisilicon/lib,$(addsuffix .a,$(SDK_LIB_NAMES)))
SDK_INCLUDES := -isystem $(SDK)/include/hisilicon -isystem $(SDK)/include/hisilicon/exp_inc -isystem $(SDK)/include/hisilicon/module -I$(SDK)/src/common
.PHONY: all host arm test system kernel firmware clean
all: host arm
host: build/host/camera_service build/host/camera_ctl build/host/test_core
arm: build/arm/camera_service build/arm/camera_ctl build/arm/camera_service-sim build/arm/camera_latency build/arm/camera_netprobe
build/host build/arm build/sdk:
	mkdir -p $@
build/host/camera_service: $(CORE) src/service.c src/media_mock.c include/camera.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/host/camera_ctl: src/config.c src/deploy_config.c src/ctl.c include/camera.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/host/test_core: $(CORE) tests/test_core.c include/camera.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/sdk/%.o: $(SDK)/src/common/%.c | build/sdk
	$(CROSS_COMPILE)gcc $(ARM_FLAGS) -Os -ffunction-sections -fdata-sections -fPIC -DBOARD_TYPE=DMEB_QFN -DSENSOR0_TYPE=SC4336P_MIPI_4M_30FPS_10BIT -DSENSOR1_TYPE=SC4336P_MIPI_4M_30FPS_10BIT $(SDK_INCLUDES) -c $< -o $@
build/arm/camera_service: $(CORE) src/service.c src/media_mpp.c include/camera.h $(SDK_OBJECTS) | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(SDK_INCLUDES) -ffunction-sections -fdata-sections $(filter %.c %.o,$^) -Wl,--gc-sections $(LDFLAGS) -Wl,--start-group $(SDK_LIBS) -lm -lpthread -ldl -Wl,--end-group -o $@
build/arm/camera_service-sim: $(CORE) src/service.c src/media_mock.c include/camera.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/camera_ctl: src/config.c src/deploy_config.c src/ctl.c include/camera.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/camera_latency: src/timestamp.c src/latency.c include/camera.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/camera_netprobe: src/netprobe.c | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $< $(LDFLAGS) -o $@
test: host
	build/host/test_core
	python3 tests/integration.py
system:
	bash scripts/build-system.sh
kernel:
	bash scripts/build-kernel.sh
firmware: arm
	python3 scripts/package-firmware.py
clean:
	rm -rf build/host build/arm build/sdk
