#!/usr/bin/env python3
"""BLE connection-interval sweep + Plotly latency percentile graph.

Runs a 60-second capture at each specified CI, collects one-way RTT/2 samples,
then plots p01/p05/p50/p95/p99 vs CI using Plotly.

Usage:
    python3 tools/latency_sweep.py                      # default CIs: 6 8 12 16 24 40 80
    python3 tools/latency_sweep.py --intervals 6 12 24  # custom CIs (BLE units, 1=1.25ms)
    python3 tools/latency_sweep.py --duration 30        # 30s per CI instead of 60s
    python3 tools/latency_sweep.py --no-plot            # print table only, no browser
    python3 tools/latency_sweep.py --out results.json   # also save raw data as JSON

Both A↔B (sender) and B↔C (relay) CIs are updated simultaneously at each step.
Ports are auto-detected by J-Link serial number; override with --tx / --relay.
"""

import argparse
import collections
import glob
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import serial
except ImportError:
    print("ERROR: pyserial not installed.  Run: pip install pyserial")
    sys.exit(1)

try:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    HAS_PLOTLY = True
except ImportError:
    HAS_PLOTLY = False

# ── Board serial numbers ───────────────────────────────────────────
# NOTE: 001057724941 has a broken UART console (flashing works, no serial output).
# Receiver firmware lives there; relay firmware is on 001057794629.
_SNR_SENDER   = "001057706854"
_SNR_RECEIVER = "001057724941"  # broken console
_SNR_RELAY    = "001057794629"

BAUD = 115200

# ── Regexes ───────────────────────────────────────────────────────
RE_RTT  = re.compile(r'\[RTT #(\d+)\] rtt=(-?[\d.]+) ms')
RE_INVL = re.compile(r'INTERVAL_UPDATE ([\d.]+) ms')

# ── ANSI ──────────────────────────────────────────────────────────
RESET  = "\033[0m"
BOLD   = "\033[1m"
GREEN  = "\033[32m"
YELLOW = "\033[33m"
RED    = "\033[31m"
CYAN   = "\033[36m"
DIM    = "\033[2m"


# ── Port detection ────────────────────────────────────────────────
def find_console_port(snr: str) -> str | None:
    matches = []
    for dev in sorted(glob.glob("/dev/ttyACM*")):
        try:
            out = subprocess.check_output(
                ["udevadm", "info", "--query=property", dev],
                stderr=subprocess.DEVNULL, text=True,
            )
            if f"ID_SERIAL_SHORT={snr}" in out:
                matches.append(dev)
        except Exception:
            pass
    if len(matches) >= 2:
        return matches[-1]
    return matches[0] if matches else None


# ── Per-run state (reset between CIs) ────────────────────────────
_samples: list[float] = []          # one-way ms per run
_samples_lock = threading.Lock()
_interval_confirmed = threading.Event()
_relay_confirmed    = threading.Event()
_stop = threading.Event()


def _reset_run_state() -> None:
    global _samples
    with _samples_lock:
        _samples = []
    _interval_confirmed.clear()
    _relay_confirmed.clear()
    _stop.clear()


# ── Serial reader thread ──────────────────────────────────────────
def _sender_reader(port: str, interval_units: int) -> None:
    """Read RTT lines from the sender board; push one-way samples."""
    interval_sent = False
    while not _stop.is_set():
        try:
            with serial.Serial(port, BAUD, timeout=0.1) as ser:
                if not interval_sent:
                    ser.write(f"INTERVAL {interval_units}\n".encode())
                    interval_sent = True
                while not _stop.is_set():
                    raw = ser.readline()
                    if not raw:
                        continue
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    # Detect interval update confirmation
                    if RE_INVL.search(line):
                        _interval_confirmed.set()
                    # Collect RTT samples
                    m = RE_RTT.search(line)
                    if m:
                        rtt_ms = float(m.group(2))
                        if rtt_ms > 0:
                            with _samples_lock:
                                _samples.append(rtt_ms / 2.0)
        except serial.SerialException:
            if not _stop.is_set():
                time.sleep(0.5)


# ── Relay interval sender thread ────────────────────────────────
def _relay_interval_sender(port: str, interval_units: int) -> None:
    """Send INTERVAL to relay board and wait for its INTERVAL_UPDATE confirmation."""
    try:
        with serial.Serial(port, BAUD, timeout=0.1) as ser:
            ser.write(f"INTERVAL {interval_units}\n".encode())
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                raw = ser.readline()
                if not raw:
                    continue
                line = raw.decode("utf-8", errors="replace").strip()
                if RE_INVL.search(line):
                    _relay_confirmed.set()
                    return
    except serial.SerialException:
        pass  # relay port absent — timeout will fire in run_ci()


# ── Percentile helper ─────────────────────────────────────────────
def percentile(data: list[float], p: float) -> float:
    if not data:
        return float("nan")
    s = sorted(data)
    idx = (len(s) - 1) * p / 100.0
    lo, frac = int(idx), idx % 1
    if lo + 1 < len(s):
        return s[lo] + frac * (s[lo + 1] - s[lo])
    return s[lo]


# ── Single-CI run ─────────────────────────────────────────────────
def run_ci(tx_port: str, relay_port: str | None, interval_units: int, duration_s: int) -> dict:
    ci_ms = interval_units * 1.25
    print(f"\n{BOLD}{CYAN}{'─'*55}{RESET}")
    print(f"{BOLD}  CI = {interval_units} units = {ci_ms:.2f} ms  |  capturing {duration_s}s{RESET}")
    print(f"{CYAN}{'─'*55}{RESET}", flush=True)

    _reset_run_state()
    if relay_port is None:
        _relay_confirmed.set()  # nothing to wait for

    t = threading.Thread(target=_sender_reader, args=(tx_port, interval_units), daemon=True)
    t.start()

    if relay_port:
        t_relay = threading.Thread(
            target=_relay_interval_sender, args=(relay_port, interval_units), daemon=True
        )
        t_relay.start()

    # Wait up to 5s for BOTH confirmations
    confirmed_sender = _interval_confirmed.wait(timeout=5.0)
    confirmed_relay  = _relay_confirmed.wait(timeout=5.0)

    if not confirmed_sender:
        print(f"  {YELLOW}⚠ sender interval not confirmed — proceeding anyway{RESET}", flush=True)
    elif relay_port and not confirmed_relay:
        print(f"  {YELLOW}⚠ relay interval not confirmed — proceeding anyway{RESET}", flush=True)
    else:
        label = "sender + relay" if relay_port else "sender"
        print(f"  {GREEN}✓ interval confirmed ({label}){RESET}", flush=True)

    # Discard samples collected during the negotiation window
    time.sleep(0.5)
    with _samples_lock:
        _samples.clear()

    # Collect for the full duration
    deadline = time.monotonic() + duration_s
    last_report = time.monotonic()
    while time.monotonic() < deadline:
        time.sleep(1.0)
        if time.monotonic() - last_report >= 10.0:
            with _samples_lock:
                n = len(_samples)
            remaining = int(deadline - time.monotonic())
            print(f"  {DIM}  {n} samples collected, {remaining}s remaining…{RESET}", flush=True)
            last_report = time.monotonic()

    _stop.set()
    t.join(timeout=3.0)

    with _samples_lock:
        data = list(_samples)

    n = len(data)
    if n == 0:
        print(f"  {RED}✗ No samples collected — board disconnected?{RESET}", flush=True)
        return {"ci_units": interval_units, "ci_ms": ci_ms, "n": 0,
                "p01": None, "p05": None, "p50": None, "p95": None, "p99": None}

    result = {
        "ci_units": interval_units,
        "ci_ms":    ci_ms,
        "n":        n,
        "p01":      round(percentile(data, 1),  3),
        "p05":      round(percentile(data, 5),  3),
        "p50":      round(percentile(data, 50), 3),
        "p95":      round(percentile(data, 95), 3),
        "p99":      round(percentile(data, 99), 3),
        "min":      round(min(data), 3),
        "max":      round(max(data), 3),
    }
    print(f"  {GREEN}✓ {n} samples{RESET}  "
          f"p01={result['p01']:.1f}  p50={result['p50']:.1f}  "
          f"p99={result['p99']:.1f}  ms (one-way)", flush=True)
    return result


# ── Table printer ─────────────────────────────────────────────────
def print_table(results: list[dict]) -> None:
    print(f"\n{BOLD}{'─'*72}")
    print(f"{'CI (ms)':>9}  {'n':>5}  {'min':>7}  {'p01':>7}  {'p05':>7}  "
          f"{'p50':>7}  {'p95':>7}  {'p99':>7}  {'max':>7}")
    print(f"{'─'*72}{RESET}")
    for r in results:
        if r["n"] == 0:
            print(f"  {r['ci_ms']:>7.2f}  {r['n']:>5}  {'—':>7}  " + "  ".join(["       "] * 6))
            continue
        print(
            f"  {r['ci_ms']:>7.2f}  {r['n']:>5}  "
            f"{r['min']:>7.2f}  {r['p01']:>7.2f}  {r['p05']:>7.2f}  "
            f"{r['p50']:>7.2f}  {r['p95']:>7.2f}  {r['p99']:>7.2f}  {r['max']:>7.2f}"
        )
    print(f"{BOLD}{'─'*72}{RESET}")


# ── Plotly chart ──────────────────────────────────────────────────
def plot_results(results: list[dict]) -> None:
    valid = [r for r in results if r["n"] > 0]
    if not valid:
        print(f"{RED}No valid results to plot.{RESET}")
        return

    ci_ms = [r["ci_ms"] for r in valid]
    labels = [f"{r['ci_ms']:.2f} ms<br>(n={r['n']})" for r in valid]

    lines = [
        ("p01", "#e74c3c", "dot",    1),
        ("p05", "#e67e22", "dash",   2),
        ("p50", "#2980b9", "solid",  3),
        ("p95", "#27ae60", "dash",   2),
        ("p99", "#8e44ad", "dot",    1),
    ]

    fig = go.Figure()

    for key, color, dash, width in lines:
        y = [r[key] for r in valid]
        fig.add_trace(go.Scatter(
            x=ci_ms,
            y=y,
            mode="lines+markers",
            name=key,
            line=dict(color=color, dash=dash, width=width),
            marker=dict(size=8, symbol="circle"),
            customdata=labels,
            hovertemplate=(
                "<b>CI = %{x:.2f} ms</b><br>"
                + key + " = <b>%{y:.2f} ms</b><br>"
                "%{customdata}<extra></extra>"
            ),
        ))

    fig.update_layout(
        title=dict(
            text="BLE Relay — One-Way Latency Percentiles vs Connection Interval<br>"
                 "<sup>nRF54L15DK  A → B (relay) → C → B → A  |  one-way ≈ RTT ÷ 2</sup>",
            x=0.5,
            font=dict(size=16),
        ),
        xaxis=dict(
            title="Connection Interval (ms)",
            tickvals=ci_ms,
            ticktext=[f"{v:.2f}" for v in ci_ms],
            gridcolor="#e8e8e8",
            showline=True,
            linecolor="#cccccc",
        ),
        yaxis=dict(
            title="One-Way Latency (ms)",
            gridcolor="#e8e8e8",
            rangemode="tozero",
            showline=True,
            linecolor="#cccccc",
        ),
        legend=dict(
            title="Percentile",
            orientation="v",
            x=1.01, y=1,
            xanchor="left",
        ),
        plot_bgcolor="white",
        paper_bgcolor="white",
        hovermode="x unified",
        width=980,
        height=540,
    )

    fig.show()
    print(f"\n{GREEN}✓ Chart opened in browser.{RESET}")


# ── Main ──────────────────────────────────────────────────────────
def main() -> int:
    parser = argparse.ArgumentParser(
        description="BLE CI sweep — measures one-way latency percentiles at each interval."
    )
    parser.add_argument(
        "--intervals", nargs="+", type=int,
        default=[6, 8, 12, 16, 24, 40, 80],
        metavar="UNITS",
        help="BLE connection intervals to sweep in BLE units (1 unit = 1.25 ms). "
             "Default: 6 8 12 16 24 40 80",
    )
    parser.add_argument("--duration", type=int, default=60,
                        metavar="SECONDS",
                        help="Capture duration per CI in seconds (default: 60)")
    parser.add_argument("--no-plot", action="store_true",
                        help="Skip Plotly chart, print table only")
    parser.add_argument("--out", default=None, metavar="FILE",
                        help="Save raw results as JSON to this file")
    parser.add_argument("--tx", default=None,
                        help="Sender serial port (auto-detected if omitted)")
    parser.add_argument("--relay", default=None,
                        help="Relay serial port (auto-detected if omitted)")
    args = parser.parse_args()

    # Validate intervals
    bad = [v for v in args.intervals if not (6 <= v <= 3200)]
    if bad:
        parser.error(f"Intervals out of range (6–3200): {bad}")

    tx_port = args.tx or find_console_port(_SNR_SENDER)
    if not tx_port:
        print(f"{RED}Cannot find sender board (snr {_SNR_SENDER}) — is it plugged in?{RESET}")
        return 1

    relay_port = args.relay or find_console_port(_SNR_RELAY)
    if not relay_port:
        print(f"{YELLOW}⚠ Relay board (snr {_SNR_RELAY}) not found — only sender CI will be updated{RESET}")

    print(f"\n{BOLD}{'═'*55}")
    print(f"  BLE CI Sweep")
    print(f"{'═'*55}{RESET}")
    print(f"  TX port   : {tx_port}")
    print(f"  Relay port: {relay_port or 'not detected'}")
    print(f"  Intervals : {[f'{v} ({v*1.25:.2f}ms)' for v in args.intervals]}")
    print(f"  Duration  : {args.duration}s per CI")
    total = len(args.intervals) * args.duration
    print(f"  Est. total: ~{total//60}m {total%60}s")
    print()

    results: list[dict] = []
    for units in args.intervals:
        r = run_ci(tx_port, relay_port, units, args.duration)
        results.append(r)
        # Brief cooldown between runs so the board settles on new CI
        if units != args.intervals[-1]:
            print(f"  {DIM}Settling 3s before next CI…{RESET}", flush=True)
            time.sleep(3)

    print_table(results)

    if args.out:
        Path(args.out).write_text(json.dumps(results, indent=2))
        print(f"\n{GREEN}✓ Results saved to {args.out}{RESET}")

    if not args.no_plot:
        if not HAS_PLOTLY:
            print(f"\n{YELLOW}Plotly not installed — run:  pip install plotly{RESET}")
            print("  Re-run with --no-plot to suppress this message.")
        else:
            plot_results(results)

    return 0


if __name__ == "__main__":
    sys.exit(main())
