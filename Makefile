# SPDX-License-Identifier: MIT
SHELL := /bin/bash
TOOLCHAIN ?= $(CURDIR)/gcc-20250305-arm-v01c02-linux-musleabi/arm-v01c02-linux-musleabi-gcc
CROSS_COMPILE ?= $(TOOLCHAIN)/bin/arm-linux-musleabi-
SDK ?= $(CURDIR)/third_party/mpp-sdk
CC_HOST ?= cc
WARN := -Wall -Wextra -Wformat=2 -Wshadow -Wno-misleading-indentation
COMMON_FLAGS := -std=c11 -O2 -g $(WARN) -Werror -Iinclude -D_FORTIFY_SOURCE=2 -fstack-protector-strong
ARM_FLAGS := -mcpu=cortex-a7 -mfloat-abi=softfp -mfpu=neon-vfpv4 -mthumb -DUSER_BIT_32 -DKERNEL_BIT_32 -Dhi3516cv610
LDFLAGS := -Wl,-z,relro,-z,now,-z,noexecstack -Wl,--build-id=sha1
CORE := src/config.c src/deploy_config.c src/timestamp.c src/clock_check.c src/frame_sync.c src/gpio_reference.c src/watchdog_handoff.c src/flight_recorder.c src/rtp.c src/rtsp.c
PROJECT_HEADERS := $(wildcard include/*.h)
SDK_COMMON := sample_comm_sys sample_comm_isp sample_comm_vi sample_comm_vpss
SDK_OBJECTS := $(addprefix build/sdk/,$(addsuffix .o,$(SDK_COMMON)))
SDK_LIB_NAMES := ss_mpi ss_mpi_sysbind ss_mpi_sysmem ss_mpi_ae ss_mpi_isp ot_mpi_isp ss_mpi_awb dehaze extend_stats drc ldci bnr calcflicker ir_auto acs sns_hy006_3814_0011 sns_sc233hgs sns_sc233hgs_2l sns_sc4336p sns_sc450ai sns_sc500ai sns_imx662 sns_imx662_2l ss_mpi_aibnr svp_acl ss_mpi_km protobuf-c securec
SDK_LIBS := $(addprefix $(SDK)/lib/hisilicon/lib,$(addsuffix .a,$(SDK_LIB_NAMES)))
SDK_INCLUDES := -isystem $(SDK)/include/hisilicon -isystem $(SDK)/include/hisilicon/exp_inc -isystem $(SDK)/include/hisilicon/module -I$(SDK)/src/common
.PHONY: all host arm test test-mtd-preflight system kernel rt-media-experimental firmware clean
all: host arm
host: build/host/camera_flight_dump build/host/camera_diagnostics build/host/test_flight_recorder build/host/camera_service build/host/camera_ctl build/host/test_core build/host/test_frame_sync build/host/test_capture_config build/host/test_gpio_reference build/host/test_clock_check
arm: build/arm/camera_flight_dump build/arm/camera_diagnostics build/arm/test_flight_recorder build/arm/camera_service build/arm/camera_ctl build/arm/camera_service-sim build/arm/camera_latency build/arm/camera_netprobe build/arm/mtd-preflight build/arm/test_frame_sync build/arm/test_capture_config build/arm/test_gpio_reference build/arm/test_clock_check
build/host build/arm build/sdk:
	mkdir -p $@
build/host/mtd-preflight: tools/mtd-preflight.c | build/host
	$(CC_HOST) $(COMMON_FLAGS) $< $(LDFLAGS) -o $@
build/arm/mtd-preflight: tools/mtd-preflight.c | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) -static $< $(LDFLAGS) -o $@
build/host/test_mtd_preflight: tests/test_mtd_preflight.c tools/mtd-preflight.c | build/host
	$(CC_HOST) $(COMMON_FLAGS) $< $(LDFLAGS) -o $@
test-mtd-preflight: build/host/test_mtd_preflight
	build/host/test_mtd_preflight
build/host/camera_service build/arm/camera_service build/arm/camera_service-sim build/host/test_core: $(PROJECT_HEADERS)
build/host/camera_service: $(CORE) src/service.c src/media_mock.c include/camera.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) -DCAM_RTSP_TEST_LOOPBACK $(filter %.c,$^) $(LDFLAGS) -o $@
build/host/camera_ctl: src/config.c src/deploy_config.c src/ctl.c include/camera.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/host/test_core: $(CORE) tests/test_core.c include/camera.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/sdk/%.o: $(SDK)/src/common/%.c | build/sdk
	$(CROSS_COMPILE)gcc $(ARM_FLAGS) -Os -ffunction-sections -fdata-sections -fPIC -DBOARD_TYPE=DMEB_QFN -DSENSOR0_TYPE=SC4336P_MIPI_4M_30FPS_10BIT -DSENSOR1_TYPE=SC4336P_MIPI_4M_30FPS_10BIT $(SDK_INCLUDES) -c $< -o $@
build/arm/camera_service: $(CORE) src/service.c src/media_mpp.c include/camera.h $(SDK_OBJECTS) | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(SDK_INCLUDES) -ffunction-sections -fdata-sections $(filter %.c %.o,$^) -Wl,--gc-sections $(LDFLAGS) -Wl,--start-group $(SDK_LIBS) -lm -lpthread -ldl -Wl,--end-group -o $@
build/arm/camera_service-sim: $(CORE) src/service.c src/media_mock.c include/camera.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) -DCAM_RTSP_TEST_LOOPBACK $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/camera_ctl: src/config.c src/deploy_config.c src/ctl.c include/camera.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/camera_latency: src/timestamp.c src/frame_sync.c src/latency.c include/camera.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/camera_netprobe: src/netprobe.c | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $< $(LDFLAGS) -o $@
build/host/test_frame_sync: src/config.c src/frame_sync.c tests/test_frame_sync.c include/camera.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -lm -o $@
build/arm/test_frame_sync: src/config.c src/frame_sync.c tests/test_frame_sync.c include/camera.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -lm -o $@
build/host/test_isp_exposure: src/config.c tests/test_isp_exposure.c include/camera.h include/isp_exposure.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(SDK_INCLUDES) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/test_isp_exposure: src/config.c tests/test_isp_exposure.c include/camera.h include/isp_exposure.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(SDK_INCLUDES) $(filter %.c,$^) $(LDFLAGS) -o $@
build/host/test_venc_snapshot: tests/test_venc_snapshot.c include/venc_snapshot.h include/camera.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(SDK_INCLUDES) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/test_venc_snapshot: tests/test_venc_snapshot.c include/venc_snapshot.h include/camera.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(SDK_INCLUDES) $(filter %.c,$^) $(LDFLAGS) -o $@
build/host/test_service_control: src/config.c src/deploy_config.c src/frame_sync.c tests/test_service_control.c include/camera.h include/service_control.h include/rtsp_control.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/test_service_control: src/config.c src/deploy_config.c src/frame_sync.c tests/test_service_control.c include/camera.h include/service_control.h include/rtsp_control.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/host/test_capture_config: src/config.c src/deploy_config.c tests/test_capture_config.c include/camera.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/test_capture_config: src/config.c src/deploy_config.c tests/test_capture_config.c include/camera.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/host/test_gpio_reference: src/gpio_reference.c tests/test_gpio_reference.c include/gpio_reference.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/test_gpio_reference: src/gpio_reference.c tests/test_gpio_reference.c include/gpio_reference.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/host/test_clock_check: src/clock_check.c tests/test_clock_check.c include/clock_check.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/test_clock_check: src/clock_check.c tests/test_clock_check.c include/clock_check.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/host/rtsp_gate_server: src/rtsp.c src/rtp.c tests/rtsp_gate_server.c include/camera.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) -DCAM_RTSP_TEST_LOOPBACK $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/rtsp_gate_server: src/rtsp.c src/rtp.c tests/rtsp_gate_server.c include/camera.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) -DCAM_RTSP_TEST_LOOPBACK $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/host/test_watchdog_handoff: src/watchdog_handoff.c tests/test_watchdog_handoff.c include/watchdog_handoff.h include/watchdog_abi.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -Wl,--wrap=ioctl -o $@
build/arm/test_watchdog_handoff: src/watchdog_handoff.c tests/test_watchdog_handoff.c include/watchdog_handoff.h include/watchdog_abi.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -Wl,--wrap=ioctl -o $@
build/host/camera_flight_dump: src/flight_recorder.c src/flight_dump.c include/flight_recorder.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) -ffunction-sections -fdata-sections $(filter %.c,$^) $(LDFLAGS) -Wl,--gc-sections -o $@
build/arm/camera_flight_dump: src/flight_recorder.c src/flight_dump.c include/flight_recorder.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) -ffunction-sections -fdata-sections $(filter %.c,$^) $(LDFLAGS) -Wl,--gc-sections -o $@
build/host/camera_diagnostics: src/diagnostics.c include/flight_recorder.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $< $(LDFLAGS) -o $@
build/arm/camera_diagnostics: src/diagnostics.c include/flight_recorder.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $< $(LDFLAGS) -o $@
build/host/test_flight_recorder: src/flight_recorder.c src/watchdog_handoff.c tests/test_flight_recorder.c include/flight_recorder.h include/watchdog_handoff.h | build/host
	$(CC_HOST) $(COMMON_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
build/arm/test_flight_recorder: src/flight_recorder.c src/watchdog_handoff.c tests/test_flight_recorder.c include/flight_recorder.h include/watchdog_handoff.h | build/arm
	$(CROSS_COMPILE)gcc $(COMMON_FLAGS) $(ARM_FLAGS) $(filter %.c,$^) $(LDFLAGS) -o $@
test: build/host/test_venc_snapshot build/arm/test_venc_snapshot build/host/test_isp_exposure build/arm/test_isp_exposure build/host/test_service_control build/arm/test_service_control host build/arm/test_flight_recorder build/arm/camera_flight_dump build/arm/camera_diagnostics build/host/test_watchdog_handoff build/arm/test_watchdog_handoff build/arm/camera_service-sim build/arm/test_frame_sync build/arm/test_capture_config build/arm/test_gpio_reference build/arm/test_clock_check build/host/rtsp_gate_server build/arm/rtsp_gate_server
	build/host/test_venc_snapshot
	qemu-arm -L rootfs build/arm/test_venc_snapshot
	build/host/test_isp_exposure
	qemu-arm -L rootfs build/arm/test_isp_exposure
	build/host/test_service_control
	qemu-arm -L rootfs build/arm/test_service_control
	build/host/test_core
	build/host/test_flight_recorder
	qemu-arm -L rootfs build/arm/test_flight_recorder
	build/host/test_watchdog_handoff
	qemu-arm -L rootfs build/arm/test_watchdog_handoff
	python3 tests/test_rescue_watchdog.py
	build/host/test_frame_sync
	build/host/test_capture_config
	build/host/test_gpio_reference
	build/host/test_clock_check
	qemu-arm -L rootfs build/arm/test_frame_sync
	qemu-arm -L rootfs build/arm/test_capture_config
	qemu-arm -L rootfs build/arm/test_gpio_reference
	qemu-arm -L rootfs build/arm/test_clock_check
	python3 tests/test_flash_geometry.py
	python3 tests/test_factory_preserve.py
	python3 tests/test_rt_variant.py
	python3 tests/test_rt_package_cli.py
	python3 tests/test_runtime_data_preserve.py
	python3 tests/test_kernel_board.py
	python3 tests/config_persistence.py
	python3 tests/media_startup_gate.py
	python3 tests/supervisor_hold.py
	python3 tests/flight_integration.py
	python3 tests/diagnostics.py
	python3 tests/integration.py
	python3 tests/capture_integration.py
	python3 tests/rtsp_service_control.py
	python3 tests/frame_sync_integration.py
	python3 tests/gpio_reference_integration.py
	python3 tests/rtsp_gate_integration.py
system:
	bash scripts/build-system.sh
kernel:
	bash scripts/build-kernel.sh
rt-media-experimental:
	bash scripts/build-rt-media.sh
firmware: arm
	python3 scripts/package-firmware.py
clean:
	rm -rf build/host build/arm build/sdk
