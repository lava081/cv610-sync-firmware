#!/bin/sh
# SPDX-License-Identifier: MIT
# External JSON is consumed at execution time, never compiled into the binary.
# Keep the existing primary address and factory files; add a maintenance alias.
set -eu
cd "$(dirname "$0")"
export PATH="$PWD/bin:$PATH"
camera_ctl -c ./camera.conf apply-deploy ./deploy.json
interface=$(camera_ctl -c ./camera.conf get interface)
address=$(camera_ctl -c ./camera.conf get ip)
netmask=$(camera_ctl -c ./camera.conf get netmask)
ifconfig "${interface}:cam" "$address" netmask "$netmask" up
echo "Deployment IP applied: $address; primary factory address and files retained"
echo 'Capture mode changes take effect on the next service start'
