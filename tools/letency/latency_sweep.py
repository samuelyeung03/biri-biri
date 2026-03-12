#!/usr/bin/env python3
"""BLE connection-interval sweep + Plotly latency percentile graph.

Runs a 60-second capture at each specified CI, collects RTT samples and real
fwd/ret one-way GPIO measurements, then plots RTT + fwd + ret vs CI using Plotly.

Usage:
    python3 tools/latency_sweep.py                      # default CIs: 6 8 12 16 24 40 80
    python3 tools/latency_sweep.py --intervals 6 12 24  # custom CIs (BLE units, 1=1.25ms)
    python3 tools/latency_sweep.py --samples 50         # 50 samples per CI instead of 100
    python3 tools/latency_sweep.py --no-plot            # print table only, no browser
    python3 tools/latency_sweep.py --out results.json   # also save raw data as JSON

Both A↔B (sender) and B↔C (relay) CIs are updated simultaneously at each step.
Ports are auto-detected by J-Link serial number; override with --tx / --relay.
"""

import argparse
import collections
import configparser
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

# ── Load shared config ─────────────────────────────────────────────
_CFG_PATH = Path(__file__).resolve().parent / "config.ini"
_cfg = configparser.ConfigParser()
_cfg.read(_CFG_PATH)

_SNR_SENDER   = _cfg["boards"]["snr_sender"]
_SNR_RECEIVER = _cfg["boards"]["snr_receiver"]
_SNR_RELAY    = _cfg["boards"]["snr_relay"]
BAUD = int(_cfg["serial"]["baud"])

_DEFAULT_INTERVALS = [int(x) for x in _cfg["sweep"]["default_intervals"].split()]
_DEFAULT_SAMPLES   = int(_cfg["sweep"]["default_samples"])

# ── Regexes ───────────────────────────────────────────────────────
RE_RTT  = re.compile(r'\[RTT #(\d+)\] rtt=(-?[\d.]+) ms')
RE_INVL = re.compile(r'INTERVAL_UPDATE ([\d.]+) ms')
RE_GPIO = re.compile(
    r'\[GPIO #(\d+)\]\s+A->B=(-?[\d.]+)\s+B->C=(-?[\d.]+)\s+C->B=(-?[\d.]+)\s+B->A=(-?[\d.]+) ms'
)

# ── ANSI ──────────────────────────────────────────────────────────
RESET  = "\033[0m"
BOLD   = "\033[1m"
GREEN  = "\033[32m"
YELLOW = "\033[33m"
RED    = "\033[31m"
CYAN   = "\033[36m"
DIM    = "\033[2m"

MAX_INTERVAL_RETRIES = 3   # attempts per board before giving up
CONFIRM_TIMEOUT_S    = 5.0 # seconds to wait per attempt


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
_samples: list[float] = []          # RTT ms per run
_gpio_ab: list[float] = []          # GPIO A→B per run
_gpio_bc: list[float] = []          # GPIO B→C per run
_gpio_cb: list[float] = []          # GPIO C→B per run
_gpio_ba: list[float] = []          # GPIO B→A per run
_fwd_samples: list[float] = []      # real forward A→C (A→B + B→C) per run
_ret_samples: list[float] = []      # real return  C→A (C→B + B→A) per run
_samples_lock = threading.Lock()
_interval_confirmed = threading.Event()
_interval_failed    = threading.Event()
_relay_confirmed    = threading.Event()
_relay_failed       = threading.Event()
_stop = threading.Event()


def _reset_run_state() -> None:
    global _samples, _gpio_ab, _gpio_bc, _gpio_cb, _gpio_ba, _fwd_samples, _ret_samples
    with _samples_lock:
        _samples = []
        _gpio_ab = []
        _gpio_bc = []
        _gpio_cb = []
        _gpio_ba = []
        _fwd_samples = []
        _ret_samples = []
    _interval_confirmed.clear()
    _interval_failed.clear()
    _relay_confirmed.clear()
    _relay_failed.clear()
    _stop.clear()


# ── Serial reader thread ──────────────────────────────────────────
def _sender_reader(port: str, interval_units: int) -> None:
    """Send INTERVAL (with retries), then collect RTT samples until _stop."""
    try:
        with serial.Serial(port, BAUD, timeout=0.1) as ser:
            # Phase 1: send INTERVAL and wait for confirmation, retry up to MAX_INTERVAL_RETRIES
            for attempt in range(1, MAX_INTERVAL_RETRIES + 1):
                ser.write(f"INTERVAL {interval_units}\n".encode())
                deadline = time.monotonic() + CONFIRM_TIMEOUT_S
                while time.monotonic() < deadline:
                    raw = ser.readline()
                    if raw:
                        line = raw.decode("utf-8", errors="replace").strip()
                        if RE_INVL.search(line):
                            _interval_confirmed.set()
                            break
                if _interval_confirmed.is_set():
                    break
                if attempt < MAX_INTERVAL_RETRIES:
                    print(f"  {YELLOW}↻ sender: no confirm, retry {attempt}/{MAX_INTERVAL_RETRIES}…{RESET}",
                          flush=True)
            if not _interval_confirmed.is_set():
                _interval_failed.set()
                return

            # Phase 2: collect samples until _stop
            while not _stop.is_set():
                raw = ser.readline()
                if not raw:
                    continue
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                m = RE_RTT.search(line)
                if m:
                    rtt_ms = float(m.group(2))
                    if rtt_ms > 0:
                        with _samples_lock:
                            _samples.append(rtt_ms)
                    continue
                m_gpio = RE_GPIO.search(line)
                if m_gpio:
                    ab = float(m_gpio.group(2))
                    bc = float(m_gpio.group(3))
                    cb = float(m_gpio.group(4))
                    ba = float(m_gpio.group(5))
                    with _samples_lock:
                        _gpio_ab.append(ab)
                        _gpio_bc.append(bc)
                        _gpio_cb.append(cb)
                        _gpio_ba.append(ba)
                        _fwd_samples.append(ab + bc)
                        _ret_samples.append(cb + ba)
    except serial.SerialException:
        if not _interval_confirmed.is_set():
            _interval_failed.set()


# ── Relay interval sender thread ────────────────────────────────
def _relay_interval_sender(port: str, interval_units: int) -> None:
    """Send INTERVAL to relay board (with retries) and confirm."""
    try:
        with serial.Serial(port, BAUD, timeout=0.1) as ser:
            for attempt in range(1, MAX_INTERVAL_RETRIES + 1):
                ser.write(f"INTERVAL {interval_units}\n".encode())
                deadline = time.monotonic() + CONFIRM_TIMEOUT_S
                while time.monotonic() < deadline:
                    raw = ser.readline()
                    if raw:
                        line = raw.decode("utf-8", errors="replace").strip()
                        if RE_INVL.search(line):
                            _relay_confirmed.set()
                            return
                if _relay_confirmed.is_set():
                    return
                if attempt < MAX_INTERVAL_RETRIES:
                    print(f"  {YELLOW}↻ relay: no confirm, retry {attempt}/{MAX_INTERVAL_RETRIES}…{RESET}",
                          flush=True)
            _relay_failed.set()
    except serial.SerialException:
        _relay_failed.set()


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
def run_ci(tx_port: str, relay_port: str | None, interval_units: int, target_n: int) -> dict:
    ci_ms = interval_units * 1.25
    print(f"\n{BOLD}{CYAN}{'─'*55}{RESET}")
    print(f"{BOLD}  CI = {interval_units} units = {ci_ms:.2f} ms  |  target {target_n} samples{RESET}")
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

    # Wait until each board either confirms or exhausts all retries
    max_wait = MAX_INTERVAL_RETRIES * CONFIRM_TIMEOUT_S + 2.0
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        sender_done = _interval_confirmed.is_set() or _interval_failed.is_set()
        relay_done  = _relay_confirmed.is_set()    or _relay_failed.is_set()
        if sender_done and relay_done:
            break
        time.sleep(0.1)

    sender_ok = _interval_confirmed.is_set()
    relay_ok  = _relay_confirmed.is_set()

    if not sender_ok:
        print(f"  {RED}✗ sender interval not confirmed after {MAX_INTERVAL_RETRIES} retries — skipping CI{RESET}",
              flush=True)
        _stop.set()
        t.join(timeout=3.0)
        return {"ci_units": interval_units, "ci_ms": ci_ms, "n": 0,
                "rtt_p50": None, "rtt_p95": None, "rtt_p99": None,
                "fwd_p50": None, "fwd_p95": None,
                "ret_p50": None, "ret_p95": None,
                "gpio_n": 0, "gpio_ab_p50": None, "gpio_bc_p50": None,
                "gpio_cb_p50": None, "gpio_ba_p50": None}

    if relay_port and not relay_ok:
        print(f"  {RED}✗ relay interval not confirmed after {MAX_INTERVAL_RETRIES} retries — skipping CI{RESET}",
              flush=True)
        _stop.set()
        t.join(timeout=3.0)
        return {"ci_units": interval_units, "ci_ms": ci_ms, "n": 0,
                "rtt_p50": None, "rtt_p95": None, "rtt_p99": None,
                "fwd_p50": None, "fwd_p95": None,
                "ret_p50": None, "ret_p95": None,
                "gpio_n": 0, "gpio_ab_p50": None, "gpio_bc_p50": None,
                "gpio_cb_p50": None, "gpio_ba_p50": None}

    label = "sender + relay" if relay_port else "sender"
    print(f"  {GREEN}✓ interval confirmed ({label}){RESET}", flush=True)

    # Discard samples collected during the negotiation window
    time.sleep(0.5)
    with _samples_lock:
        _samples.clear()

    # Collect until we have target_n samples
    last_report = time.monotonic()
    while True:
        time.sleep(0.5)
        with _samples_lock:
            n_cur = len(_samples)
        if n_cur >= target_n:
            break
        if time.monotonic() - last_report >= 10.0:
            print(f"  {DIM}  {n_cur}/{target_n} samples collected…{RESET}", flush=True)
            last_report = time.monotonic()

    _stop.set()
    t.join(timeout=3.0)

    with _samples_lock:
        data     = list(_samples)
        g_fwd    = list(_fwd_samples)
        g_ret    = list(_ret_samples)
        g_ab     = list(_gpio_ab)
        g_bc     = list(_gpio_bc)
        g_cb     = list(_gpio_cb)
        g_ba     = list(_gpio_ba)

    n = len(data)
    if n == 0:
        print(f"  {RED}✗ No samples collected — board disconnected?{RESET}", flush=True)
        return {"ci_units": interval_units, "ci_ms": ci_ms, "n": 0,
                "rtt_p50": None, "rtt_p95": None, "rtt_p99": None,
                "fwd_p50": None, "fwd_p95": None,
                "ret_p50": None, "ret_p95": None,
                "gpio_n": 0, "gpio_ab_p50": None, "gpio_bc_p50": None,
                "gpio_cb_p50": None, "gpio_ba_p50": None}

    result = {
        "ci_units":  interval_units,
        "ci_ms":     ci_ms,
        "n":         n,
        "rtt_p50":   round(percentile(data, 50), 3),
        "rtt_p95":   round(percentile(data, 95), 3),
        "rtt_p99":   round(percentile(data, 99), 3),
        "rtt_min":   round(min(data), 3),
        "rtt_max":   round(max(data), 3),
        "fwd_p50":   round(percentile(g_fwd, 50), 3) if g_fwd else None,
        "fwd_p95":   round(percentile(g_fwd, 95), 3) if g_fwd else None,
        "fwd_p99":   round(percentile(g_fwd, 99), 3) if g_fwd else None,
        "ret_p50":   round(percentile(g_ret, 50), 3) if g_ret else None,
        "ret_p95":   round(percentile(g_ret, 95), 3) if g_ret else None,
        "ret_p99":   round(percentile(g_ret, 99), 3) if g_ret else None,
    }
    print(f"  {GREEN}✓ {n} RTT samples{RESET}  "
          f"rtt p50={result['rtt_p50']:.1f}  p99={result['rtt_p99']:.1f} ms", flush=True)

    # GPIO per-hop stats (optional)
    ng = len(g_ab)
    if ng > 0:
        result.update({
            "gpio_n":       ng,
            "gpio_ab_p50":  round(percentile(g_ab, 50), 3),
            "gpio_bc_p50":  round(percentile(g_bc, 50), 3),
            "gpio_cb_p50":  round(percentile(g_cb, 50), 3),
            "gpio_ba_p50":  round(percentile(g_ba, 50), 3),
        })
        fwd_p50_s = f"{result['fwd_p50']:.2f}" if result["fwd_p50"] is not None else "n/a"
        ret_p50_s = f"{result['ret_p50']:.2f}" if result["ret_p50"] is not None else "n/a"
        print(f"  {CYAN}GPIO (n={ng})  "
              f"fwd(A→C) p50={fwd_p50_s} ms  "
              f"ret(C→A) p50={ret_p50_s} ms{RESET}", flush=True)
    else:
        result.update({"gpio_n": 0, "gpio_ab_p50": None, "gpio_bc_p50": None,
                       "gpio_cb_p50": None, "gpio_ba_p50": None})

    return result


# ── Table printer ─────────────────────────────────────────────────
def print_table(results: list[dict]) -> None:
    print(f"\n{BOLD}{'-'*90}")
    print(f"{' CI (ms)':>9}  {'n':>5}  {'rtt_p50':>8}  {'rtt_p95':>8}  {'rtt_p99':>8}  "
          f"{'fwd_p50':>8}  {'fwd_p95':>8}  {'ret_p50':>8}  {'ret_p95':>8}")
    print(f"{'-'*90}{RESET}")
    for r in results:
        def _f(v): return f"{v:>8.2f}" if v is not None else "     n/a"
        if r["n"] == 0:
            print(f"  {r['ci_ms']:>7.2f}  {r['n']:>5}  " + "  ".join(["     n/a"] * 7))
            continue
        print(
            f"  {r['ci_ms']:>7.2f}  {r['n']:>5}  "
            f"{_f(r.get('rtt_p50'))}  {_f(r.get('rtt_p95'))}  {_f(r.get('rtt_p99'))}  "
            f"{_f(r.get('fwd_p50'))}  {_f(r.get('fwd_p95'))}  "
            f"{_f(r.get('ret_p50'))}  {_f(r.get('ret_p95'))}"
        )
    print(f"{BOLD}{'-'*90}{RESET}")

# ── Plotly chart ──────────────────────────────────────────────────
def plot_results(results: list[dict]) -> None:
    valid = [r for r in results if r["n"] > 0]
    if not valid:
        print(f"{RED}No valid results to plot.{RESET}")
        return

    ci_ms  = [r["ci_ms"] for r in valid]
    labels = [f"{r['ci_ms']:.2f} ms<br>(n={r['n']})" for r in valid]

    fig = go.Figure()

    # RTT percentiles
    for key, color, dash, width, name in [
        ("rtt_p50", "#2980b9", "solid", 3, "RTT p50"),
        ("rtt_p95", "#27ae60", "dash",  2, "RTT p95"),
        ("rtt_p99", "#8e44ad", "dot",   1, "RTT p99"),
    ]:
        y = [r.get(key) for r in valid]
        if any(v is not None for v in y):
            fig.add_trace(go.Scatter(
                x=ci_ms, y=y, mode="lines+markers", name=name,
                line=dict(color=color, dash=dash, width=width),
                marker=dict(size=8, symbol="circle"),
                customdata=labels,
                hovertemplate=(
                    "<b>CI = %{x:.2f} ms</b><br>"
                    + name + " = <b>%{y:.2f} ms</b><br>"
                    "%{customdata}<extra></extra>"
                ),
            ))

    # Real forward A→C
    for key, color, dash, width, name in [
        ("fwd_p50", "#e67e22", "solid", 3, "fwd A→C p50"),
        ("fwd_p95", "#e74c3c", "dash",  2, "fwd A→C p95"),
    ]:
        y = [r.get(key) for r in valid]
        if any(v is not None for v in y):
            fig.add_trace(go.Scatter(
                x=ci_ms, y=y, mode="lines+markers", name=name,
                line=dict(color=color, dash=dash, width=width),
                marker=dict(size=9, symbol="diamond"),
                customdata=labels,
                hovertemplate=(
                    "<b>CI = %{x:.2f} ms</b><br>"
                    + name + " = <b>%{y:.2f} ms</b><br>"
                    "%{customdata}<extra></extra>"
                ),
            ))

    # Real return C→A
    for key, color, dash, width, name in [
        ("ret_p50", "#00bcd4", "solid", 3, "ret C→A p50"),
        ("ret_p95", "#009688", "dash",  2, "ret C→A p95"),
    ]:
        y = [r.get(key) for r in valid]
        if any(v is not None for v in y):
            fig.add_trace(go.Scatter(
                x=ci_ms, y=y, mode="lines+markers", name=name,
                line=dict(color=color, dash=dash, width=width),
                marker=dict(size=9, symbol="square"),
                customdata=labels,
                hovertemplate=(
                    "<b>CI = %{x:.2f} ms</b><br>"
                    + name + " = <b>%{y:.2f} ms</b><br>"
                    "%{customdata}<extra></extra>"
                ),
            ))

    fig.update_layout(
        title=dict(
            text="BLE Relay — Latency vs Connection Interval<br>"
                 "<sup>RTT (round-trip) · fwd A→C (real one-way) · ret C→A (real return)  |  nRF54L15DK</sup>",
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
            title="Latency (ms)",
            gridcolor="#e8e8e8",
            rangemode="tozero",
            showline=True,
            linecolor="#cccccc",
        ),
        legend=dict(
            title="Series",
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
        default=_DEFAULT_INTERVALS,
        metavar="UNITS",
        help="BLE connection intervals to sweep in BLE units (1 unit = 1.25 ms). "
             f"Default: {' '.join(str(v) for v in _DEFAULT_INTERVALS)}",
    )
    parser.add_argument("--samples", type=int, default=_DEFAULT_SAMPLES,
                        metavar="N",
                        help="Number of RTT samples to collect per CI (default: 100)")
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
    print(f"  Samples   : {args.samples} per CI")
    print()

    results: list[dict] = []
    for units in args.intervals:
        r = run_ci(tx_port, relay_port, units, args.samples)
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
