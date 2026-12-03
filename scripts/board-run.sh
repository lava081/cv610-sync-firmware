#!/bin/sh
# SPDX-License-Identifier: MIT
# Run a new application without overwriting factory network/account/boot files.
set -eu
cd "$(dirname "$0")"
for process in sample_venc sample_uvc sample_kol camera_service; do
    if pidof "$process" >/dev/null; then
        echo "MPP owner $process is running; stop it deliberately before this test" >&2
        exit 1
    fi
done
case "$(uname -r)" in
    5.10.221)
        for module in ot_sys ot_vi ot_isp ot_vpss ot_venc ot_h264e ot_mipi_rx; do
            [ -d "/sys/module/$module" ] || { echo "Missing factory MPP module $module" >&2; exit 1; }
        done
        [ ! -d /sys/module/open_venc ] || { echo 'Mixed module stacks rejected' >&2; exit 1; }
        ;;
    5.10.221-rt113)
        camera-media-ready || { echo 'Initialize the verified RT media stack first' >&2; exit 1; }
        ;;
    *) echo 'Unsupported kernel ABI; refusing MPP application startup' >&2; exit 1;;
esac
mkdir -p /run/camera-app
export PATH="$PWD/bin:$PATH"
camera_ctl -c ./camera.conf apply-deploy ./deploy.json
echo 'Factory IP/accounts/boot config are preserved; RTSP uses port from ./camera.conf'
echo 'Control: camera_ctl -s /run/camera-app/control.sock status'
exec ./bin/camera_service -c ./camera.conf --deploy ./deploy.json -s /run/camera-app/control.sock
