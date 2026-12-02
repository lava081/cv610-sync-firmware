#!/bin/sh
# SPDX-License-Identifier: MIT
# This is the supported dev1 Telnet deployment path, not a root-MTD eraser.
# Usage: sh telnet-install-app.sh /mounted/persistent/directory VERSION
# The directory must be on an existing writable filesystem, supplied explicitly.
set -eu
base=${1:?persistent destination required}
version=${2:?version required}
case "$base" in /*) ;; *) echo 'absolute destination required' >&2; exit 2;; esac
case "$version" in *[!a-zA-Z0-9._-]*|'') exit 2;; esac
[ -d "$base" ] || { echo 'destination must already exist and be mounted' >&2; exit 1; }
source_dir=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
needed=$(du -sk "$source_dir" | awk '{print $1}')
available=$(df -Pk "$base" | awk 'NR==2 {print $4}')
[ -n "$available" ] && [ "$available" -ge $((needed+1024)) ] || { echo 'insufficient free flash space; no installation performed' >&2; exit 1; }
dest="$base/camera/releases/$version"
[ ! -e "$dest" ] || { echo 'release already exists; no files overwritten' >&2; exit 1; }
mkdir -p "$base/camera/releases"
tmp="$base/camera/releases/.new-$version"
[ ! -e "$tmp" ] || { echo 'stale staging directory; inspect it first' >&2; exit 1; }
mkdir "$tmp"
cp -a "$source_dir/." "$tmp/"
sync
mv "$tmp" "$dest"
sh "$dest/configure-runtime.sh"
# Do not modify factory init, network, account files or a pre-existing current link.
echo "Installed isolated application release: $dest"
echo "Start through Telnet: cd $dest && sh board-run.sh"
