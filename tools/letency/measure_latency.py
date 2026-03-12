#!/usr/bin/env python3
"""
BLE One-Way Latency Measurement Tool
=====================================
Reads serial output from the two nRF54L15DK boards and computes one-way BLE
latency from timestamps embedded in each NUS message.

How it works:
  Sender  logs: [TX @ <tx_ms> ms] #NNNN  msg: PING#NNNN ts=<tx_ms>
  Receiver logs: [RX @ <rx_ms> ms] len=N msg: PING#NNNN ts=<tx_ms>

  latency = rx_ms - tx_ms   (both boards use k_uptime_get() from boot)

NOTE: Boot both boards at the same time for an unbiased reading.
      The clocks are not hardware-synced; any offset from unequal boot
      times will be a constant additive bias on every measurement.

Usage:
  python3 tools/measure_latency.py [--tx <port>] [--rx <port>] [--baud <N>]
                                   [--interval <units>]

  --tx        Serial port for the Sender board   (default: /dev/ttyACM2)
  --rx        Serial port for the Receiver board (default: /dev/ttyACM3)
  --baud      Baud rate (default: 115200)
  --window    Rolling window size for stats (default: 50)
  --interval  Initial BLE connection interval in BLE units (1 unit = 1.25 ms).
              Range 6–3200  (6=7.5 ms, 8=10 ms, 40=50 ms, 400=500 ms).
              Sent to the sender board on startup.
              You can also type  INTERVAL <units>  interactively while running.

Example:
  python3 tools/measure_latency.py --tx /dev/ttyACM0 --rx /dev/ttyACM2 --interval 20
"""

import argparse
import re
import threading
import time
import collections
import statistics
import sys
import queue
import configparser
from pathlib import Path

try:
    import serial
except ImportError:
    print("ERROR: pyserial not installed.  Run: pip install pyserial")
    sys.exit(1)


def _find_console_port(snr: str) -> str | None:
    """Return the console ttyACM port for a J-Link by serial number, or None."""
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
        return matches[-1]   # second port = cpuapp console
    return matches[0] if matches else None


# ── Load shared config ────────────────────────────────────────────────────────────────────────────────────
_CFG_PATH = Path(__file__).resolve().parent / "config.ini"
_cfg = configparser.ConfigParser()
_cfg.read(_CFG_PATH)

_SNR_SENDER   = _cfg["boards"]["snr_sender"]
_SNR_RECEIVER = _cfg["boards"]["snr_receiver"]
_SNR_RELAY    = _cfg["boards"]["snr_relay"]
BAUD_DEFAULT  = int(_cfg["serial"]["baud"])
DEFAULT_WINDOW = int(_cfg["measurement"]["default_window"])

# ── ANSI colour helpers ────────────────────────────────────────────
RESET  = "\033[0m"
BOLD   = "\033[1m"
GREEN  = "\033[32m"
CYAN   = "\033[36m"
YELLOW = "\033[33m"
RED    = "\033[31m"
DIM    = "\033[2m"

def cprint(colour, msg):
    print(f"{colour}{msg}{RESET}", flush=True)

# ── Regexes ────────────────────────────────────────────────────────
# Sender logs: [RTT #0001] rtt=8.75 ms  one_way~4.37 ms  (7.5 ms interval)
RE_RTT = re.compile(r'\[RTT #(\d+)\] rtt=(-?[\d.]+) ms\s+one_way~(-?[\d.]+) ms')
# Sender logs: [BRK #0001] sched+air=X.XX ms  B_fwd=N us  C_echo=N us  B_ret=N us
RE_BRK = re.compile(r'\[BRK #(\d+)\] sched\+air=([\d.]+) ms\s+B_fwd=(\d+) us\s+C_echo=(\d+) us\s+B_ret=(\d+) us')
# Sender logs: [GPIO #0001] A->B=X.XX B->C=X.XX C->B=X.XX B->A=X.XX ms
RE_GPIO = re.compile(
    r'\[GPIO #(\d+)\]\s+A->B=(-?[\d.]+)\s+B->C=(-?[\d.]+)\s+C->B=(-?[\d.]+)\s+B->A=(-?[\d.]+) ms'
)
# Relay logs: [B FWD #NNNN] and [B RET #NNNN]
RE_B_FWD = re.compile(r'\[B FWD #(\d+)\]')
RE_B_RET = re.compile(r'\[B RET #(\d+)\]')
# Receiver logs: [C RX #NNNN]
RE_C_RX  = re.compile(r'\[C RX #(\d+)\]')

# ── Shared state ───────────────────────────────────────────────────
lock        = threading.Lock()
rtt_all     : list[float] = []   # full round-trip times (ms)
window      : collections.deque  # filled in main()

# GPIO per-hop samples
gpio_ab_all  : list[float] = []
gpio_bc_all  : list[float] = []
gpio_cb_all  : list[float] = []
gpio_ba_all  : list[float] = []
gpio_fwd_all : list[float] = []  # real forward A→C (A→B + B→C)
gpio_ret_all : list[float] = []  # real return  C→A (C→B + B→A)

# ── Stats printer ─────────────────────────────────────────────────
def print_stats(rtt_ms: float) -> None:
    with lock:
        rtt_all.append(rtt_ms)
        window.append(rtt_ms)
        n       = len(rtt_all)
        w_list  = list(window)

    w_min   = min(w_list)
    w_max   = max(w_list)
    w_mean  = statistics.mean(w_list)
    w_stdev = statistics.stdev(w_list) if len(w_list) > 1 else 0.0

    if rtt_ms < 15:
        col = GREEN
    elif rtt_ms < 40:
        col = YELLOW
    else:
        col = RED

    print(
        f"  #{n:>5}  "
        f"rtt={col}{rtt_ms:>7.2f} ms{RESET}  |  "
        f"win({len(w_list)}): "
        f"min={w_min:.2f} max={w_max:.2f} avg={w_mean:.2f} σ={w_stdev:.2f} ms",
        flush=True,
    )

# ── Bar chart helper ───────────────────────────────────────────────
BAR_BUCKETS = [0, 5, 10, 15, 20, 30, 50, 100, 200]

def _draw_histogram(title: str, data: list, color: str = CYAN, buckets: list | None = None) -> None:
    """Print a single bar-chart histogram to stdout."""
    if not data:
        cprint(BOLD, f"\n{title}")
        print("  (no data)")
        return
    src = buckets if buckets is not None else BAR_BUCKETS
    counts = [0] * len(src)
    for v in data:
        for i in range(len(src) - 1, -1, -1):
            if v >= src[i]:
                counts[i] += 1
                break
    total = len(data)
    bar_width = 40
    cprint(BOLD, f"\n{title}")
    for i, bucket in enumerate(src):
        label_lo = bucket
        label_hi = src[i + 1] if i + 1 < len(src) else "∞"
        pct = counts[i] / total if total else 0
        bar = "█" * int(pct * bar_width)
        print(f"  {label_lo:>4}–{str(label_hi):>4} ms │{color}{bar:<{bar_width}}{RESET}│ {counts[i]:>4} ({pct*100:5.1f}%)")


def print_histogram() -> None:
    with lock:
        rtt  = list(rtt_all)
        fwd  = list(gpio_fwd_all)
        ret  = list(gpio_ret_all)
        ab   = list(gpio_ab_all)
        bc   = list(gpio_bc_all)
        cb   = list(gpio_cb_all)
        ba   = list(gpio_ba_all)
    if not rtt:
        return

    # ─ RTT histogram
    _draw_histogram("── RTT (round-trip) histogram ───────────────────────────────", rtt, CYAN)
    p50  = statistics.median(rtt)
    p95  = sorted(rtt)[int(0.95 * len(rtt)) - 1] if len(rtt) >= 20 else "n/a"
    p99  = sorted(rtt)[int(0.99 * len(rtt)) - 1] if len(rtt) >= 100 else "n/a"
    p95_s = f"{p95:.2f}" if isinstance(p95, float) else p95
    p99_s = f"{p99:.2f}" if isinstance(p99, float) else p99
    cprint(BOLD, f"\n  RTT  p50={p50:.2f} ms  p95={p95_s} ms  p99={p99_s} ms  (n={len(rtt)})")

    # ─ GPIO fwd / ret histograms
    if fwd:
        _draw_histogram("── fwd A→C  (A→B + B→C) histogram ─────────────────────────", fwd, GREEN)
        fwd_p50 = statistics.median(fwd)
        fwd_p95 = sorted(fwd)[int(0.95 * len(fwd)) - 1] if len(fwd) >= 20 else "n/a"
        fwd_p95_s = f"{fwd_p95:.2f}" if isinstance(fwd_p95, float) else fwd_p95
        cprint(BOLD, f"\n  fwd(A→C)  p50={fwd_p50:.2f} ms  p95={fwd_p95_s} ms  (n={len(fwd)})")

        _draw_histogram("── ret C→A  (C→B + B→A) histogram ─────────────────────────", ret, YELLOW)
        ret_p50 = statistics.median(ret)
        ret_p95 = sorted(ret)[int(0.95 * len(ret)) - 1] if len(ret) >= 20 else "n/a"
        ret_p95_s = f"{ret_p95:.2f}" if isinstance(ret_p95, float) else ret_p95
        cprint(BOLD, f"\n  ret(C→A)  p50={ret_p50:.2f} ms  p95={ret_p95_s} ms  (n={len(ret)})")

        # per-hop breakdown
        def _p50(d): return statistics.median(d)
        def _p95(d): return sorted(d)[int(0.95 * len(d)) - 1] if len(d) >= 20 else float('nan')
        cprint(BOLD, f"\n  GPIO per-hop p50 (n={len(ab)} samples):")
        print(f"    A→B  p50={_p50(ab):.2f} ms  p95={_p95(ab):.2f} ms  min={min(ab):.2f} max={max(ab):.2f}")
        print(f"    B→C  p50={_p50(bc):.2f} ms  p95={_p95(bc):.2f} ms  min={min(bc):.2f} max={max(bc):.2f}")
        print(f"    C→B  p50={_p50(cb):.2f} ms  p95={_p95(cb):.2f} ms  min={min(cb):.2f} max={max(cb):.2f}")
        print(f"    B→A  p50={_p50(ba):.2f} ms  p95={_p95(ba):.2f} ms  min={min(ba):.2f} max={max(ba):.2f}")
    print()

# ── Command queues (Python → boards) ─────────────────────────────
# tx_cmd_queue  → sender serial port  (A-B link CI owner)
# rl_cmd_queue  → relay  serial port  (B-C link CI owner)
tx_cmd_queue: queue.Queue = queue.Queue()
rl_cmd_queue: queue.Queue = queue.Queue()


def send_interval(units: int) -> None:
    """Validate and enqueue an INTERVAL command for BOTH sender and relay."""
    if units < 6 or units > 3200:
        cprint(RED, f"  {units} out of range (6\u20133200 BLE units, 1 unit = 1.25 ms)")
        return
    cmd = f"INTERVAL {units}\n"
    tx_cmd_queue.put(cmd)
    rl_cmd_queue.put(cmd)
    cprint(CYAN, f"  \u2192 queued: {cmd.strip()}  ({units * 1.25:.2f} ms)")


# ── Serial reader threads ──────────────────────────────────────────
def read_receiver(port: str, baud: int) -> None:
    cprint(CYAN, f"[RX port] opening {port} @ {baud}")
    while True:
        try:
            with serial.Serial(port, baud, timeout=1) as ser:
                cprint(GREEN, f"[RX port] {port} open")
                while True:
                    raw = ser.readline()
                    if not raw:
                        continue
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    m = RE_C_RX.search(line)
                    if m:
                        print(f"  {CYAN}RX>{RESET} {GREEN}← C received #{int(m.group(1)):04d}{RESET}", flush=True)
                    else:
                        print(f"  {DIM}RX>{RESET} {line}", flush=True)
        except serial.SerialException as e:
            cprint(RED, f"[RX port] {e} — retrying in 2 s")
            time.sleep(2)

def read_relay(port: str, baud: int, initial_interval_units: int | None) -> None:
    cprint(CYAN, f"[RL port] opening {port} @ {baud}")
    while True:
        try:
            with serial.Serial(port, baud, timeout=0.1) as ser:
                cprint(GREEN, f"[RL port] {port} open")

                # Send initial B-C interval right after port opens
                if initial_interval_units is not None:
                    cmd = f"INTERVAL {initial_interval_units}\n"
                    ser.write(cmd.encode())
                    cprint(CYAN, f"  → sent relay initial: {cmd.strip()}")

                while True:
                    # Drain queued interval commands
                    while not rl_cmd_queue.empty():
                        try:
                            cmd = rl_cmd_queue.get_nowait()
                            ser.write(cmd.encode())
                            cprint(CYAN, f"  → relay: {cmd.strip()}")
                        except queue.Empty:
                            break

                    raw = ser.readline()
                    if not raw:
                        continue
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    m_fwd = RE_B_FWD.search(line)
                    m_ret = RE_B_RET.search(line)
                    if m_fwd:
                        print(f"  {CYAN}RL>{RESET} {YELLOW}→ B forwarding #{int(m_fwd.group(1)):04d} to C{RESET}", flush=True)
                    elif m_ret:
                        print(f"  {CYAN}RL>{RESET} {YELLOW}← B returning  #{int(m_ret.group(1)):04d} to A{RESET}", flush=True)
                    else:
                        print(f"  {DIM}RL>{RESET} {line}", flush=True)
        except serial.SerialException as e:
            cprint(RED, f"[RL port] {e} \u2014 retrying in 2 s")
            time.sleep(2)

def read_sender(port: str, baud: int, initial_interval_units: int | None) -> None:
    cprint(CYAN, f"[TX port] opening {port} @ {baud}")
    while True:
        try:
            with serial.Serial(port, baud, timeout=0.1) as ser:
                cprint(GREEN, f"[TX port] {port} open")

                # Send initial interval right after the port opens
                if initial_interval_units is not None:
                    cmd = f"INTERVAL {initial_interval_units}\n"
                    ser.write(cmd.encode())
                    cprint(CYAN, f"  → sent initial: {cmd.strip()}")

                while True:
                    # Drain any queued commands first
                    while not tx_cmd_queue.empty():
                        try:
                            cmd = tx_cmd_queue.get_nowait()
                            ser.write(cmd.encode())
                            cprint(CYAN, f"  → sent: {cmd.strip()}")
                        except queue.Empty:
                            break

                    raw = ser.readline()
                    if not raw:
                        continue
                    line = raw.decode("utf-8", errors="replace").strip()
                    # BRK breakdown line — render compactly, no TX> prefix
                    m_brk = RE_BRK.search(line)
                    if m_brk:
                        sched_ms = float(m_brk.group(2))
                        b_fwd  = int(m_brk.group(3))
                        c_echo = int(m_brk.group(4))
                        b_ret  = int(m_brk.group(5))
                        proc_us = b_fwd + c_echo + b_ret
                        print(
                            f"  {DIM}    ├ sched+air={sched_ms:.2f}ms"
                            f"  B_fwd={b_fwd}µs  C_echo={c_echo}µs  B_ret={b_ret}µs"
                            f"  process={proc_us}µs{RESET}",
                            flush=True,
                        )
                        continue
                    m_gpio = RE_GPIO.search(line)
                    if m_gpio:
                        seq  = int(m_gpio.group(1))
                        ab   = float(m_gpio.group(2))
                        bc   = float(m_gpio.group(3))
                        cb   = float(m_gpio.group(4))
                        ba   = float(m_gpio.group(5))
                        fwd  = ab + bc
                        ret  = cb + ba
                        with lock:
                            gpio_ab_all.append(ab)
                            gpio_bc_all.append(bc)
                            gpio_cb_all.append(cb)
                            gpio_ba_all.append(ba)
                            gpio_fwd_all.append(fwd)
                            gpio_ret_all.append(ret)
                        print(
                            f"  {CYAN}GPIO #{seq:04d}{RESET}"
                            f"  fwd(A→C)={GREEN}{fwd:.2f}{RESET} ms"
                            f"  ret(C→A)={GREEN}{ret:.2f}{RESET} ms"
                            f"  {DIM}|{RESET}"
                            f"  A→B={ab:.2f}  B→C={bc:.2f}  C→B={cb:.2f}  B→A={ba:.2f} ms",
                            flush=True,
                        )
                        continue
                    if line:
                        print(f"  {DIM}TX>{RESET} {line}", flush=True)
                    # RTT is logged by the sender board
                    m = RE_RTT.search(line)
                    if m:
                        rtt_ms = float(m.group(2))
                        if rtt_ms >= 0:  # ignore negatives (shouldn't happen)
                            print_stats(rtt_ms)
        except serial.SerialException as e:
            cprint(RED, f"[TX port] {e} — retrying in 2 s")
            time.sleep(2)


def stdin_thread() -> None:
    """Read commands typed by the user and forward them to the sender board.

    Supported interactive commands:
      INTERVAL <ms>   — update BLE connection interval
      help            — show available commands
    """
    while True:
        try:
            line = input()
        except EOFError:
            break
        line = line.strip()
        if not line:
            continue
        if line.lower() in ("help", "?"):
            cprint(BOLD, "  Interactive commands:")
            cprint(BOLD, "    INTERVAL <units>  set BLE connection interval in units (6–3200, 1 unit=1.25 ms)")
            cprint(BOLD, "    help            show this message")
            continue
        parts = line.split()
        if parts[0].upper() == "INTERVAL" and len(parts) == 2:
            try:
                send_interval(int(parts[1]))
            except ValueError:
                cprint(RED, "  Usage: INTERVAL <integer BLE units>  (e.g. 6=7.5ms, 8=10ms, 80=100ms)")
        else:
            cprint(RED, f"  Unknown command: {line}  (type 'help' for list)")


# ── Entry point ───────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Measure BLE one-way latency from nRF54L15DK boards."
    )
    default_tx    = _find_console_port(_SNR_SENDER)   or "/dev/ttyACM3"
    default_rx    = _find_console_port(_SNR_RECEIVER) or "/dev/ttyACM1"
    default_relay = _find_console_port(_SNR_RELAY)
    parser.add_argument("--tx",       default=default_tx,    help=f"Sender serial port   (auto-detected: {default_tx})")
    parser.add_argument("--rx",       default=default_rx,    help=f"Receiver serial port (auto-detected: {default_rx})")
    parser.add_argument("--relay",    default=default_relay, help=f"Relay board serial port (auto-detected: {default_relay})")
    parser.add_argument("--baud",     default=BAUD_DEFAULT, type=int)
    parser.add_argument("--window",   default=DEFAULT_WINDOW,     type=int,
                        help="Rolling window size for stats (default 50)")
    parser.add_argument("--interval", default=None,   type=int,
                        metavar="UNITS",
                        help="Initial BLE connection interval in BLE units (1 unit = 1.25 ms). "
                             "Range 6\u20133200 (6=7.5 ms, 8=10 ms, 40=50 ms, 400=500 ms). "
                             "Sent to the sender board when the port opens.")
    args = parser.parse_args()

    if args.interval is not None and not (6 <= args.interval <= 3200):
        parser.error("--interval must be between 6 and 3200 BLE units  "
                     "(1 unit = 1.25 ms, so 6=7.5 ms, 8=10 ms, 80=100 ms)")

    global window
    window = collections.deque(maxlen=args.window)

    cprint(BOLD, "═══════════════════════════════════════════════════════")
    cprint(BOLD, "  BLE Round-Trip Latency Meter  (one-way ≈ RTT÷2)")
    cprint(BOLD, "═══════════════════════════════════════════════════════")
    print(f"  TX port  : {args.tx}")
    print(f"  RX port  : {args.rx}")
    if args.relay:
        print(f"  Relay    : {args.relay}")
    print(f"  Baud     : {args.baud}")
    print(f"  Window   : {args.window} samples")
    if args.interval:
        print(f"  Interval : {args.interval} units = {args.interval * 1.25:.2f} ms (sent on connect)")
    else:
        print(f"  Interval : stack default")
    cprint(BOLD, "  Type  INTERVAL <units>  to change live  (1 unit = 1.25 ms)  |  Ctrl-C for histogram\n")

    t_rx    = threading.Thread(target=read_receiver, args=(args.rx, args.baud),
                               daemon=True)
    t_tx    = threading.Thread(target=read_sender,
                               args=(args.tx, args.baud, args.interval),
                               daemon=True)
    t_stdin = threading.Thread(target=stdin_thread, daemon=True)

    t_rx.start()
    t_tx.start()
    t_stdin.start()

    if args.relay:
        t_relay = threading.Thread(target=read_relay,
                                   args=(args.relay, args.baud, args.interval),
                                   daemon=True)
        t_relay.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass

    print_histogram()
    cprint(BOLD, "Done.")


if __name__ == "__main__":
    main()
