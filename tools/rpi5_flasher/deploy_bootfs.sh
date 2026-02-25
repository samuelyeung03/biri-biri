#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
BOOTFS_MOUNT="${1:-/media/$USER/bootfs}"
APP_BIN="$REPO_ROOT/workspaces/rpi5/build/zephyr/zephyr.bin"
CONFIG_SRC="$SCRIPT_DIR/config.txt"
DTB_URL="https://github.com/raspberrypi/firmware/raw/master/boot/bcm2712-rpi-5-b.dtb"

if [[ ! -d "$BOOTFS_MOUNT" ]]; then
	echo "ERROR: bootfs mount path not found: $BOOTFS_MOUNT" >&2
	echo "Usage: $0 [bootfs_mount_path]" >&2
	exit 1
fi

if [[ ! -w "$BOOTFS_MOUNT" ]]; then
	echo "ERROR: bootfs mount path is not writable: $BOOTFS_MOUNT" >&2
	echo "Try: sudo $0 $BOOTFS_MOUNT" >&2
	exit 1
fi

if [[ ! -f "$APP_BIN" ]]; then
	echo "ERROR: zephyr image not found: $APP_BIN" >&2
	echo "Build first:" >&2
	echo "  cd $REPO_ROOT/workspaces/rpi5 && source .venv/bin/activate && west build -p -b rpi_5 ../../apps/pi_uart_tx" >&2
	exit 1
fi

if [[ ! -f "$CONFIG_SRC" ]]; then
	echo "ERROR: config file not found: $CONFIG_SRC" >&2
	exit 1
fi

echo "Deploying to: $BOOTFS_MOUNT"

if [[ -f "$BOOTFS_MOUNT/config.txt" ]]; then
	cp "$BOOTFS_MOUNT/config.txt" "$BOOTFS_MOUNT/config.txt.bak.$(date +%Y%m%d-%H%M%S)"
fi

cp "$APP_BIN" "$BOOTFS_MOUNT/zephyr.bin"
cp "$CONFIG_SRC" "$BOOTFS_MOUNT/config.txt"
curl -L "$DTB_URL" -o "$BOOTFS_MOUNT/bcm2712-rpi-5-b.dtb"

sync

echo "Done. Files updated:"
ls -l "$BOOTFS_MOUNT/zephyr.bin" "$BOOTFS_MOUNT/bcm2712-rpi-5-b.dtb" "$BOOTFS_MOUNT/config.txt"
