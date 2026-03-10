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


# J-Link serial numbers for each role
# NOTE: 001057724941 has a broken UART console (flashing works, no serial output).
# Receiver firmware is flashed there since receiver console is not needed.
# Relay firmware is on 001057794629 which has a working console.
_SNR_SENDER   = "001057706854"
_SNR_RECEIVER = "001057724941"  # broken console → auto-detect returns None → fallback port used
_SNR_RELAY    = "001057794629"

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
# Relay logs: [B FWD #NNNN] and [B RET #NNNN]
RE_B_FWD = re.compile(r'\[B FWD #(\d+)\]')
RE_B_RET = re.compile(r'\[B RET #(\d+)\]')
# Receiver logs: [C RX #NNNN]
RE_C_RX  = re.compile(r'\[C RX #(\d+)\]')

# ── Shared state ───────────────────────────────────────────────────
lock           = threading.Lock()
latencies_all  : list[int] = []     # one-way estimates (rtt/2)
rtt_all        : list[float] = []   # full round-trip times (ms, 2dp)
window         : collections.deque  # filled in main()

# ── Stats printer ─────────────────────────────────────────────────
def print_stats(rtt_ms: float) -> None:
    one_way = rtt_ms / 2
    with lock:
        rtt_all.append(rtt_ms)
        latencies_all.append(one_way)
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
        f"rtt={col}{rtt_ms:>7.2f} ms{RESET}  one_way~{col}{one_way:>6.2f} ms{RESET}  |  "
        f"win({len(w_list)}): "
        f"min={w_min:.2f} max={w_max:.2f} avg={w_mean:.2f} σ={w_stdev:.2f} ms",
        flush=True,
    )

# ── Bar chart helper ───────────────────────────────────────────────
BAR_BUCKETS = [0, 5, 10, 15, 20, 30, 50, 100, 200]

def print_histogram() -> None:
    with lock:
        data = list(rtt_all)
    if not data:
        return

    counts = [0] * len(BAR_BUCKETS)
    for v in data:
        for i in range(len(BAR_BUCKETS) - 1, -1, -1):
            if v >= BAR_BUCKETS[i]:
                counts[i] += 1
                break

    total = len(data)
    bar_width = 40
    cprint(BOLD, "\n── RTT histogram (one-way ≈ RTT÷2) ───────────────────")
    for i, bucket in enumerate(BAR_BUCKETS):
        label_lo = bucket
        label_hi = BAR_BUCKETS[i + 1] if i + 1 < len(BAR_BUCKETS) else "∞"
        pct  = counts[i] / total if total else 0
        bar  = "█" * int(pct * bar_width)
        print(f"  {label_lo:>4}–{str(label_hi):>4} ms │{CYAN}{bar:<{bar_width}}{RESET}│ {counts[i]:>4} ({pct*100:5.1f}%)")

    p50  = statistics.median(data)
    p95  = sorted(data)[int(0.95 * len(data)) - 1] if len(data) >= 20 else "n/a"
    p99  = sorted(data)[int(0.99 * len(data)) - 1] if len(data) >= 100 else "n/a"
    ow50 = p50 / 2 if isinstance(p50, (int, float)) else "n/a"
    p95_s  = f"{p95:.2f}" if isinstance(p95, float) else p95
    p99_s  = f"{p99:.2f}" if isinstance(p99, float) else p99
    cprint(BOLD, f"\n  RTT  p50={p50:.2f} ms  p95={p95_s} ms  p99={p99_s} ms  (n={total})")
    cprint(BOLD, f"  Est. one-way p50≈{ow50:.2f} ms\n")

# ── TX command queue (Python → sender board) ──────────────────────
# Other threads push  "INTERVAL 20\n"  style strings here;
# read_sender drains and writes them to the serial port.
tx_cmd_queue: queue.Queue = queue.Queue()


def send_interval(units: int) -> None:
    """Validate and enqueue an INTERVAL command for the sender board."""
    if units < 6 or units > 3200:
        cprint(RED, f"  {units} out of range (6\u20133200 BLE units, 1 unit = 1.25 ms)")
        return
    cmd = f"INTERVAL {units}\n"
    tx_cmd_queue.put(cmd)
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

def read_relay(port: str, baud: int) -> None:
    cprint(CYAN, f"[RL port] opening {port} @ {baud}")
    while True:
        try:
            with serial.Serial(port, baud, timeout=1) as ser:
                cprint(GREEN, f"[RL port] {port} open")
                while True:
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
    parser.add_argument("--baud",     default=115200, type=int)
    parser.add_argument("--window",   default=50,     type=int,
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
        t_relay = threading.Thread(target=read_relay, args=(args.relay, args.baud),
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
