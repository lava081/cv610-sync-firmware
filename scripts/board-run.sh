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
[ -d /sys/module/ot_venc ] || { echo 'Load the existing factory MPP modules first' >&2; exit 1; }
mkdir -p /run/camera-app
export PATH="$PWD/bin:$PATH"
camera_ctl -c ./camera.conf apply-deploy ./deploy.json
echo 'Factory IP/accounts/boot config are preserved; RTSP uses port from ./camera.conf'
echo 'Control: camera_ctl -s /run/camera-app/control.sock status'
exec ./bin/camera_service -c ./camera.conf --deploy ./deploy.json -s /run/camera-app/control.sock
