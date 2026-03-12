#!/usr/bin/env python3
"""Build and flash all 3 nRF54L15DK boards for the BLE latency test.

Board map:
  001057794629  → ble_latency_receiver  (Receiver C)
  001057706854  → ble_latency_sender    (Sender A)
  001057724941  → ble_latency_relay     (Relay B)

Console ports are auto-detected by J-Link serial number at runtime.

Usage:
  python3 tools/flash_all.py              # build + flash all 3
  python3 tools/flash_all.py --build-only # build only, skip flash
  python3 tools/flash_all.py --flash-only # skip build, flash only
  python3 tools/flash_all.py receiver     # build + flash one board by role name
  python3 tools/flash_all.py sender relay # build + flash two boards
"""

import argparse
import subprocess
import sys
import os
import configparser
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WORKSPACE = REPO_ROOT / "workspaces" / "nrf54l15dk"
VENV_ACTIVATE = WORKSPACE.parent / "rpi5" / ".venv" / "bin" / "activate"

# ── Load shared config ────────────────────────────────────────────
_CFG_PATH = Path(__file__).resolve().parent / "config.ini"
_cfg = configparser.ConfigParser()
_cfg.read(_CFG_PATH)

_SNR_SENDER   = _cfg["boards"]["snr_sender"]
_SNR_RECEIVER = _cfg["boards"]["snr_receiver"]
_SNR_RELAY    = _cfg["boards"]["snr_relay"]

BOARD = "nrf54l15dk/nrf54l15/cpuapp"

TARGETS = {
    "receiver": {
        "app": "apps/ble_latency_receiver",
        "build_dir": "build/ble_latency_receiver",
        "snr": _SNR_RECEIVER,
        "console": "/dev/ttyACM1",
    },
    "sender": {
        "app": "apps/ble_latency_sender",
        "build_dir": "build/ble_latency_sender",
        "snr": _SNR_SENDER,
        "console": "/dev/ttyACM3",
    },
    "relay": {
        "app": "apps/ble_latency_relay",
        "build_dir": "build/ble_latency_relay",
        "snr": _SNR_RELAY,
        "console": "/dev/ttyACM6",
    },
}

GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RESET = "\033[0m"
BOLD = "\033[1m"


def find_console_port(snr: str) -> str:
    """Return the console ttyACM port for a J-Link by serial number.

    Each nRF54L15DK J-Link exposes two CDC ACM ports: the first is the
    J-Link interface, the second (higher number) is the cpuapp UART console.
    We find all /dev/ttyACM* whose udev ID_SERIAL_SHORT matches *snr*, sort
    them, and return the last one.
    """
    import glob
    import subprocess as _sp
    matches = []
    for dev in sorted(glob.glob("/dev/ttyACM*")):
        try:
            out = _sp.check_output(
                ["udevadm", "info", "--query=property", dev],
                stderr=_sp.DEVNULL, text=True,
            )
            if f"ID_SERIAL_SHORT={snr}" in out:
                matches.append(dev)
        except Exception:
            pass
    if len(matches) >= 2:
        return matches[-1]   # second port = console
    if matches:
        return matches[0]
    return "(not found)"


def banner(msg: str, color: str = CYAN) -> None:
    width = 60
    print(f"\n{color}{BOLD}{'─' * width}")
    print(f"  {msg}")
    print(f"{'─' * width}{RESET}")


def run(cmd: str, cwd: Path) -> int:
    """Run a shell command (sourcing venv) and stream output. Returns exit code."""
    full_cmd = f'bash -c "source {VENV_ACTIVATE} && {cmd}"'
    print(f"{YELLOW}$ {cmd}{RESET}")
    result = subprocess.run(full_cmd, shell=True, cwd=cwd)
    return result.returncode


def build(name: str, target: dict) -> bool:
    # west needs the path relative to its own cwd (the workspace)
    app_path = os.path.relpath(REPO_ROOT / target["app"], WORKSPACE)
    build_dir = target["build_dir"]
    banner(f"BUILD  {name}  ({target['app']})")
    rc = run(
        f"west build -b {BOARD} -d {build_dir} {app_path}",
        cwd=WORKSPACE,
    )
    if rc != 0:
        print(f"{RED}✗ Build failed for {name} (exit {rc}){RESET}")
        return False
    print(f"{GREEN}✓ Build OK  →  {name}{RESET}")
    return True


def flash(name: str, target: dict) -> bool:
    build_dir = target["build_dir"]
    snr = target["snr"]
    banner(f"FLASH  {name}  (snr {snr})")
    rc = run(
        f"west flash -d {build_dir} --snr {snr}",
        cwd=WORKSPACE,
    )
    if rc != 0:
        print(f"{RED}✗ Flash failed for {name} (exit {rc}){RESET}")
        return False
    print(f"{GREEN}✓ Flash OK  →  {name}  (console: {target['console']}){RESET}")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and flash nRF latency boards")
    parser.add_argument(
        "targets",
        nargs="*",
        choices=list(TARGETS.keys()),
        metavar="TARGET",
        help=f"Which board(s) to process: {', '.join(TARGETS)}. Default: all.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--build-only", action="store_true", help="Build only, skip flash")
    mode.add_argument("--flash-only", action="store_true", help="Flash only, skip build")

    args = parser.parse_args()

    selected = args.targets if args.targets else list(TARGETS.keys())
    do_build = not args.flash_only
    do_flash = not args.build_only

    if not VENV_ACTIVATE.exists():
        print(f"{RED}venv not found at {VENV_ACTIVATE}{RESET}")
        return 1

    results: dict[str, bool] = {}

    for name in selected:
        target = TARGETS[name]
        ok = True
        if do_build:
            ok = build(name, target)
        if ok and do_flash:
            ok = flash(name, target)
        results[name] = ok

    # Summary
    banner("SUMMARY", BOLD)
    for name, ok in results.items():
        status = f"{GREEN}✓ OK{RESET}" if ok else f"{RED}✗ FAILED{RESET}"
        snr = TARGETS[name]["snr"]
        console = TARGETS[name]["console"]
        print(f"  {name:<10}  snr={snr}  console={console}  {status}")

    failed = [n for n, ok in results.items() if not ok]
    if failed:
        print(f"\n{RED}Failed: {', '.join(failed)}{RESET}")
        return 1

    print(f"\n{GREEN}{BOLD}All done!{RESET}")
    # Show current port assignments after flash
    print(f"\n{CYAN}Current console ports:{RESET}")
    for name in selected:
        snr = TARGETS[name]["snr"]
        port = find_console_port(snr)
        print(f"  {name:<10}  snr={snr}  console={port}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
