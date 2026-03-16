#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
DEFAULT_BOOTFS="/media/$USER/bootfs"
DEFAULT_BUILD_DIR="$REPO_ROOT/workspaces/rpi5/build/pi_ble_nus_host/zephyr"

BUILD_DIR="$DEFAULT_BUILD_DIR"
BOOTFS_MOUNT="$DEFAULT_BOOTFS"

if [[ $# -ge 1 ]]; then
	if [[ -f "$1/zephyr.bin" && -f "$1/zephyr.dts" ]]; then
		BUILD_DIR="$1"
		BOOTFS_MOUNT="${2:-$DEFAULT_BOOTFS}"
	else
		BOOTFS_MOUNT="$1"
		BUILD_DIR="${2:-$DEFAULT_BUILD_DIR}"
	fi
fi

APP_BIN="$BUILD_DIR/zephyr.bin"
APP_DTB="$BUILD_DIR/bcm2712-rpi-5-b.dtb"
APP_DTS="$BUILD_DIR/zephyr.dts"
CONFIG_SRC="$SCRIPT_DIR/config.txt"

if [[ ! -d "$BOOTFS_MOUNT" ]]; then
	echo "ERROR: bootfs mount path not found: $BOOTFS_MOUNT" >&2
	echo "Usage:" >&2
	echo "  $0 [bootfs_mount_path] [build_zephyr_dir]" >&2
	echo "  $0 [build_zephyr_dir] [bootfs_mount_path]" >&2
	exit 1
fi

if [[ ! -w "$BOOTFS_MOUNT" ]]; then
	echo "ERROR: bootfs mount path is not writable: $BOOTFS_MOUNT" >&2
	echo "Try: sudo $0 $BOOTFS_MOUNT" >&2
	exit 1
fi

if [[ ! -f "$APP_BIN" ]]; then
	echo "ERROR: zephyr image not found: $APP_BIN" >&2
	echo "Build first for your app:" >&2
	echo "  west build -p -b rpi_5/bcm2712 apps/pi_ble_nus_host -d workspaces/rpi5/build/pi_ble_nus_host" >&2
	exit 1
fi

TMP_DTB=""
if [[ ! -f "$APP_DTB" ]]; then
	if [[ ! -f "$APP_DTS" ]]; then
		echo "ERROR: neither DTB nor DTS found in build dir: $BUILD_DIR" >&2
		echo "Expected one of:" >&2
		echo "  $APP_DTB" >&2
		echo "  $APP_DTS" >&2
		exit 1
	fi

	TMP_DTB="$(mktemp /tmp/bcm2712-rpi-5-b.XXXXXX.dtb)"
	dtc -I dts -O dtb -o "$TMP_DTB" "$APP_DTS"
	APP_DTB="$TMP_DTB"
fi

if [[ ! -f "$CONFIG_SRC" ]]; then
	echo "ERROR: config file not found: $CONFIG_SRC" >&2
	exit 1
fi

echo "Deploying to: $BOOTFS_MOUNT"
echo "Using build artifacts from: $BUILD_DIR"

if [[ -f "$BOOTFS_MOUNT/config.txt" ]]; then
	cp "$BOOTFS_MOUNT/config.txt" "$BOOTFS_MOUNT/config.txt.bak.$(date +%Y%m%d-%H%M%S)"
fi

cp "$APP_BIN" "$BOOTFS_MOUNT/zephyr.bin"
cp "$CONFIG_SRC" "$BOOTFS_MOUNT/config.txt"
cp "$APP_DTB" "$BOOTFS_MOUNT/bcm2712-rpi-5-b.dtb"

if [[ -n "$TMP_DTB" ]]; then
	rm -f "$TMP_DTB"
fi

sync

echo "Done. Files updated:"
ls -l "$BOOTFS_MOUNT/zephyr.bin" "$BOOTFS_MOUNT/bcm2712-rpi-5-b.dtb" "$BOOTFS_MOUNT/config.txt"
