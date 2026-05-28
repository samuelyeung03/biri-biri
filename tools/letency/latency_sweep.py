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
import math
import itertools
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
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
RE_BRK  = re.compile(r'\[BRK #(\d+)\] sched\+air=([\d.]+) ms\s+B_fwd=(\d+) us\s+C_echo=(\d+) us\s+B_ret=(\d+) us')
RE_INVL = re.compile(r'INTERVAL_UPDATE ([\d.]+) ms')
RE_GPIO = re.compile(
    r'\[GPIO #(\d+)\]\s+A->B=(-?[\d.]+)\s+B->C=(-?[\d.]+)\s+C->B=(-?[\d.]+)\s+B->A=(-?[\d.]+) ms'
)
RE_SQE = re.compile(r'\bSQE\s+(\d+)\s+(\d+)')
RE_SQA = re.compile(r'\bSQA\s+(\d+)\s+(\d+)')
RE_SQX = re.compile(r'\bSQX\s+(\d+)\s+(\d+)')
RE_SQC = re.compile(r'\bSQC\s+(\d+)\s+(\d+)')
RE_SQT = re.compile(r'\bSQT\s+(\d+)\s+(\d+)')
RE_SQTD = re.compile(r'\bSQTD\s+(\d+)\s+(\d+)')
RE_SQTU = re.compile(r'\bSQTU\s+(\d+)\s+(\d+)')
RE_SQTC = re.compile(r'\bSQTC\s+(\d+)\s+(\d+)')
RE_SCE = re.compile(r'\bSCE\s+(\d+)\s+(\d+)')
RE_SCED = re.compile(r'\bSCED\s+(\d+)\s+(\d+)')
RE_SCEU = re.compile(r'\bSCEU\s+(\d+)\s+(\d+)')
RE_SCEC = re.compile(r'\bSCEC\s+(\d+)\s+(\d+)')
RE_DEBUG = re.compile(
    r'Connected|Disconnected|connect failed|Scanning|Advertising|write failed|relay->|echo err|ready|LE param updated|INTERVAL_UPDATE|ANCHOR_GAP',
    re.IGNORECASE,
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


def send_cmd_wait_ack(
    ser: serial.Serial,
    cmd: str,
    ack_re: re.Pattern[str],
    timeout_s: float = 4.0,
    retries: int = 3,
) -> bool:
    """Send one console command and wait for matching ack line."""
    for attempt in range(1, retries + 1):
        ser.write((cmd + "\n").encode())
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                raw = ser.readline()
            except serial.SerialException:
                return False
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace").strip()
            if ack_re.search(line):
                return True
        if attempt < retries:
            time.sleep(0.2)
    return False


def orchestrate_nodes(
    tx_port: str,
    relay_port: str | None,
    rx_port: str | None,
    topology: str,
    sender_peer: str,
    relay_peer: str,
    receiver_peer: str,
) -> bool:
    """Configure role/peer and START each board via UART console."""
    serials: dict[str, serial.Serial] = {}
    try:
        for p in {tx_port, relay_port, rx_port}:
            if not p:
                continue
            ser = serial.Serial(p, BAUD, timeout=0.1)
            ser.reset_input_buffer()
            serials[p] = ser
    except serial.SerialException as exc:
        print(f"{RED}✗ cannot open serial for orchestration: {exc}{RESET}")
        for ser in serials.values():
            ser.close()
        return False

    steps: list[tuple[str, str, re.Pattern[str]]] = [
        (tx_port, "ROLE SENDER", re.compile(r"\bROLE_OK\s+SENDER\b")),
        (tx_port, f"TOPO {topology}", re.compile(r"\bTOPO_OK\s+" + re.escape(topology) + r"\b")),
        (tx_port, f"PEER {sender_peer}", re.compile(r"\bPEER_OK\s+" + re.escape(sender_peer) + r"\b")),
    ]

    if relay_port:
        steps.extend([
            (relay_port, "ROLE RELAY", re.compile(r"\bROLE_OK\s+RELAY\b")),
            (relay_port, f"TOPO {topology}", re.compile(r"\bTOPO_OK\s+" + re.escape(topology) + r"\b")),
            (relay_port, f"PEER {relay_peer}", re.compile(r"\bPEER_OK\s+" + re.escape(relay_peer) + r"\b")),
        ])

    if rx_port:
        steps.extend([
            (rx_port, "ROLE RECEIVER", re.compile(r"\bROLE_OK\s+RECEIVER\b")),
            (rx_port, f"TOPO {topology}", re.compile(r"\bTOPO_OK\s+" + re.escape(topology) + r"\b")),
            (rx_port, f"PEER {receiver_peer}", re.compile(r"\bPEER_OK\s+" + re.escape(receiver_peer) + r"\b")),
        ])

    for port, cmd, ack in steps:
        ok = send_cmd_wait_ack(serials[port], cmd, ack)
        if not ok:
            print(f"{RED}✗ command failed on {port}: '{cmd}'{RESET}")
            for ser in serials.values():
                ser.close()
            return False

    # Start receiver first, then relay, then sender.
    start_steps: list[tuple[str, str, re.Pattern[str]]] = []
    if rx_port:
        start_steps.append((rx_port, "START", re.compile(r"\bSTART_OK\b")))
    if relay_port:
        start_steps.append((relay_port, "START", re.compile(r"\bSTART_OK\b")))
    start_steps.append((tx_port, "START", re.compile(r"\bSTART_OK\b")))

    for port, cmd, ack in start_steps:
        ok = send_cmd_wait_ack(serials[port], cmd, ack)
        if not ok:
            print(f"{RED}✗ start failed on {port}: '{cmd}'{RESET}")
            for ser in serials.values():
                ser.close()
            return False

    for ser in serials.values():
        ser.close()

    return True


# ── Per-run state (reset between CIs) ────────────────────────────
_samples: list[float] = []          # RTT ms per run
_gpio_ab: list[float] = []          # GPIO A→B per run
_gpio_bc: list[float] = []          # GPIO B→C per run
_gpio_cb: list[float] = []          # GPIO C→B per run
_gpio_ba: list[float] = []          # GPIO B→A per run
_fwd_samples: list[float] = []      # real forward A→C (A→B + B→C) per run
_ret_samples: list[float] = []      # real return  C→A (C→B + B→A) per run
_sq_pending: dict[int, dict[str, int]] = {}  # seq -> stage timestamps us
_sq_total: list[float] = []          # E->T total queue ms
_sq_e2a: list[float] = []            # GATT enqueue -> ATT queue-in ms
_sq_a2x: list[float] = []            # ATT queue wait ms
_sq_x2c: list[float] = []            # ATT send path -> conn dequeue wait ms
_sq_c2t: list[float] = []            # conn dequeue -> tx-submit ms
_sq_enq_phase: list[float] = []      # enqueue phase in CI %
_sq_tx0_phase: list[float] = []      # tx-submit phase in CI %
_ctrl_wait_pending: dict[int, dict[str, int]] = {}  # seq -> {t,s}
_ctrl_wait: list[float] = []          # controller wait from tx-submit to next conn event start (ms)
_sq_total_by_seq: dict[int, float] = {}
_ctrl_wait_by_seq: dict[int, float] = {}
_rtt_by_seq: dict[int, float] = {}
_gpio_by_seq: dict[int, tuple[float, float, float, float]] = {}
_brk_by_seq: dict[int, tuple[int, int, int]] = {}
_relay_sqt_seen_count: dict[int, int] = {}
_relay_ctrl_dn_pending: dict[int, dict[str, int]] = {}
_relay_ctrl_up_pending: dict[int, dict[str, int]] = {}
_ctrl_wait_dn: list[float] = []
_ctrl_wait_up: list[float] = []
_ctrl_wait_dn_by_seq: dict[int, float] = {}
_ctrl_wait_up_by_seq: dict[int, float] = {}
_recv_ctrl_pending: dict[int, dict[str, int]] = {}
_ctrl_wait_cb: list[float] = []
_ctrl_wait_cb_by_seq: dict[int, float] = {}
_ci_us = 0
_samples_lock = threading.Lock()
_interval_confirmed = threading.Event()
_interval_failed    = threading.Event()
_relay_confirmed    = threading.Event()
_relay_failed       = threading.Event()
_rx_confirmed       = threading.Event()
_rx_failed          = threading.Event()
_stop = threading.Event()


def _reset_run_state() -> None:
    global _samples, _gpio_ab, _gpio_bc, _gpio_cb, _gpio_ba, _fwd_samples, _ret_samples
    global _sq_pending, _sq_total, _sq_e2a, _sq_a2x, _sq_x2c, _sq_c2t, _sq_enq_phase, _sq_tx0_phase
    global _ctrl_wait_pending, _ctrl_wait
    global _sq_total_by_seq, _ctrl_wait_by_seq, _rtt_by_seq, _gpio_by_seq, _brk_by_seq
    global _relay_sqt_seen_count, _relay_ctrl_dn_pending, _relay_ctrl_up_pending
    global _ctrl_wait_dn, _ctrl_wait_up, _ctrl_wait_dn_by_seq, _ctrl_wait_up_by_seq
    global _recv_ctrl_pending, _ctrl_wait_cb, _ctrl_wait_cb_by_seq
    with _samples_lock:
        _samples = []
        _gpio_ab = []
        _gpio_bc = []
        _gpio_cb = []
        _gpio_ba = []
        _fwd_samples = []
        _ret_samples = []
        _sq_pending = {}
        _sq_total = []
        _sq_e2a = []
        _sq_a2x = []
        _sq_x2c = []
        _sq_c2t = []
        _sq_enq_phase = []
        _sq_tx0_phase = []
        _ctrl_wait_pending = {}
        _ctrl_wait = []
        _sq_total_by_seq = {}
        _ctrl_wait_by_seq = {}
        _rtt_by_seq = {}
        _gpio_by_seq = {}
        _brk_by_seq = {}
        _relay_sqt_seen_count = {}
        _relay_ctrl_dn_pending = {}
        _relay_ctrl_up_pending = {}
        _ctrl_wait_dn = []
        _ctrl_wait_up = []
        _ctrl_wait_dn_by_seq = {}
        _ctrl_wait_up_by_seq = {}
        _recv_ctrl_pending = {}
        _ctrl_wait_cb = []
        _ctrl_wait_cb_by_seq = {}
    _interval_confirmed.clear()
    _interval_failed.clear()
    _relay_confirmed.clear()
    _relay_failed.clear()
    _rx_confirmed.clear()
    _rx_failed.clear()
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
                if RE_DEBUG.search(line):
                    print(f"  [TX] {line}", flush=True)
                _consume_sq_stage_line(line)
                _consume_sce_line(line)
                m = RE_RTT.search(line)
                if m:
                    seq = int(m.group(1))
                    rtt_ms = float(m.group(2))
                    if rtt_ms > 0:
                        with _samples_lock:
                            _samples.append(rtt_ms)
                            _rtt_by_seq[seq] = rtt_ms
                    continue
                m_gpio = RE_GPIO.search(line)
                if m_gpio:
                    seq = int(m_gpio.group(1))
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
                        _gpio_by_seq[seq] = (ab, bc, cb, ba)
                    continue

                m_brk = RE_BRK.search(line)
                if m_brk:
                    seq = int(m_brk.group(1))
                    db = int(m_brk.group(3))
                    dc = int(m_brk.group(4))
                    db2 = int(m_brk.group(5))
                    with _samples_lock:
                        _brk_by_seq[seq] = (db, dc, db2)
    except serial.SerialException:
        if not _interval_confirmed.is_set():
            _interval_failed.set()


def _phase_pct(t_us: int) -> float | None:
    if _ci_us <= 0:
        return None
    return (100.0 * (t_us % _ci_us)) / _ci_us


def _consume_sq_stage_line(line: str) -> None:
    stage = None
    m = RE_SQE.search(line)
    if m:
        stage = "E"
    else:
        m = RE_SQA.search(line)
        if m:
            stage = "A"
        else:
            m = RE_SQX.search(line)
            if m:
                stage = "X"
            else:
                m = RE_SQC.search(line)
                if m:
                    stage = "C"
                else:
                    m = RE_SQT.search(line)
                    if m:
                        stage = "T"
    if not m or not stage:
        return

    seq = int(m.group(1))
    t_us = int(m.group(2))

    if stage == "T":
        cw = _ctrl_wait_pending.setdefault(seq, {})
        cw["t"] = t_us
        if "s" in cw and cw["s"] >= t_us:
            w = (cw["s"] - t_us) / 1000.0
            _ctrl_wait.append(w)
            _ctrl_wait_by_seq[seq] = w
            _ctrl_wait_pending.pop(seq, None)

    with _samples_lock:
        st = _sq_pending.setdefault(seq, {})
        st[stage] = t_us

        if stage == "E":
            ph = _phase_pct(t_us)
            if ph is not None:
                _sq_enq_phase.append(ph)

        if "E" not in st or "T" not in st:
            return

        e = st["E"]
        t = st["T"]
        total = (t - e) / 1000.0
        if total < 0:
            _sq_pending.pop(seq, None)
            return
        _sq_total.append(total)
        _sq_total_by_seq[seq] = total

        if "A" in st:
            v = (st["A"] - e) / 1000.0
            if v >= 0:
                _sq_e2a.append(v)
        if "A" in st and "X" in st:
            v = (st["X"] - st["A"]) / 1000.0
            if v >= 0:
                _sq_a2x.append(v)
        if "X" in st and "C" in st:
            v = (st["C"] - st["X"]) / 1000.0
            if v >= 0:
                _sq_x2c.append(v)
        if "C" in st:
            v = (t - st["C"]) / 1000.0
            if v >= 0:
                _sq_c2t.append(v)

        ph = _phase_pct(t)
        if ph is not None:
            _sq_tx0_phase.append(ph)

        _sq_pending.pop(seq, None)


def _consume_sce_line(line: str) -> None:
    m = RE_SCE.search(line)
    if not m:
        return

    seq = int(m.group(1))
    s_us = int(m.group(2))

    with _samples_lock:
        cw = _ctrl_wait_pending.setdefault(seq, {})
        cw["s"] = s_us
        if "t" in cw and s_us >= cw["t"]:
            w = (s_us - cw["t"]) / 1000.0
            _ctrl_wait.append(w)
            _ctrl_wait_by_seq[seq] = w
            _ctrl_wait_pending.pop(seq, None)


# ── Relay interval sender thread ────────────────────────────────
def _relay_interval_sender(port: str, interval_units: int) -> None:
    """Send INTERVAL to relay board, confirm, and keep parsing relay markers."""
    try:
        with serial.Serial(port, BAUD, timeout=0.1) as ser:
            for attempt in range(1, MAX_INTERVAL_RETRIES + 1):
                ser.write(f"INTERVAL {interval_units}\n".encode())
                deadline = time.monotonic() + CONFIRM_TIMEOUT_S
                while time.monotonic() < deadline:
                    raw = ser.readline()
                    if raw:
                        line = raw.decode("utf-8", errors="replace").strip()
                        if line and RE_DEBUG.search(line):
                            print(f"  [RELAY] {line}", flush=True)
                        _consume_relay_ctrl_markers(line)
                        if RE_INVL.search(line):
                            _relay_confirmed.set()
                            break
                if _relay_confirmed.is_set():
                    break
                if attempt < MAX_INTERVAL_RETRIES:
                    print(f"  {YELLOW}↻ relay: no confirm, retry {attempt}/{MAX_INTERVAL_RETRIES}…{RESET}",
                          flush=True)

            if not _relay_confirmed.is_set():
                _relay_failed.set()
                return

            # Keep reading relay logs so we can compute ctrlW for downstream/upstream links.
            while not _stop.is_set():
                raw = ser.readline()
                if not raw:
                    continue
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if RE_DEBUG.search(line):
                    print(f"  [RELAY] {line}", flush=True)
                _consume_relay_ctrl_markers(line)
    except serial.SerialException:
        _relay_failed.set()


def _pair_relay_ctrl_wait(
    pending: dict[int, dict[str, int]],
    seq: int,
    out: list[float],
    by_seq: dict[int, float],
) -> None:
    st = pending.get(seq)
    if not st:
        return
    if "t" in st and "s" in st and st["s"] >= st["t"]:
        w = (st["s"] - st["t"]) / 1000.0
        out.append(w)
        by_seq[seq] = w
        pending.pop(seq, None)


def _consume_relay_ctrl_markers(line: str) -> None:
    """Parse relay-side markers:
    - SQTD(seq)=B->C submit time, SQTU(seq)=B->A submit time
    - SCED(seq) = next anchor for downstream link
    - SCEU(seq) = next anchor for upstream link
    """
    m = RE_SQTD.search(line)
    if m:
        seq = int(m.group(1))
        t_us = int(m.group(2))
        with _samples_lock:
            st = _relay_ctrl_dn_pending.setdefault(seq, {})
            st["t"] = t_us
            _pair_relay_ctrl_wait(_relay_ctrl_dn_pending, seq, _ctrl_wait_dn, _ctrl_wait_dn_by_seq)
        return

    m = RE_SQTU.search(line)
    if m:
        seq = int(m.group(1))
        t_us = int(m.group(2))
        with _samples_lock:
            st = _relay_ctrl_up_pending.setdefault(seq, {})
            st["t"] = t_us
            _pair_relay_ctrl_wait(_relay_ctrl_up_pending, seq, _ctrl_wait_up, _ctrl_wait_up_by_seq)
        return

    # Ignore generic SQT lines from host instrumentation on relay; they are
    # ambiguous for link direction. We rely only on explicit SQTD/SQTU.

    m = RE_SCED.search(line)
    if m:
        seq = int(m.group(1))
        s_us = int(m.group(2))
        with _samples_lock:
            st = _relay_ctrl_dn_pending.setdefault(seq, {})
            st["s"] = s_us
            _pair_relay_ctrl_wait(_relay_ctrl_dn_pending, seq, _ctrl_wait_dn, _ctrl_wait_dn_by_seq)
        return

    m = RE_SCEU.search(line)
    if m:
        seq = int(m.group(1))
        s_us = int(m.group(2))
        with _samples_lock:
            st = _relay_ctrl_up_pending.setdefault(seq, {})
            st["s"] = s_us
            _pair_relay_ctrl_wait(_relay_ctrl_up_pending, seq, _ctrl_wait_up, _ctrl_wait_up_by_seq)
        return


def _receiver_reader(port: str) -> None:
    """Parse receiver-side controller wait markers for C->B link."""
    try:
        with serial.Serial(port, BAUD, timeout=0.1) as ser:
            while not _stop.is_set():
                raw = ser.readline()
                if not raw:
                    continue
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if RE_DEBUG.search(line):
                    print(f"  [RX] {line}", flush=True)
                _consume_receiver_ctrl_markers(line)
    except serial.SerialException:
        pass


def _receiver_interval_sender(port: str, interval_units: int) -> None:
    """Send INTERVAL to receiver, confirm, then keep parsing receiver markers."""
    try:
        with serial.Serial(port, BAUD, timeout=0.1) as ser:
            for attempt in range(1, MAX_INTERVAL_RETRIES + 1):
                ser.write(f"INTERVAL {interval_units}\n".encode())
                deadline = time.monotonic() + CONFIRM_TIMEOUT_S
                while time.monotonic() < deadline:
                    raw = ser.readline()
                    if not raw:
                        continue
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line and RE_DEBUG.search(line):
                        print(f"  [RX] {line}", flush=True)
                    _consume_receiver_ctrl_markers(line)
                    if RE_INVL.search(line):
                        _rx_confirmed.set()
                        break
                if _rx_confirmed.is_set():
                    break
                if attempt < MAX_INTERVAL_RETRIES:
                    print(f"  {YELLOW}↻ receiver: no confirm, retry {attempt}/{MAX_INTERVAL_RETRIES}…{RESET}",
                          flush=True)

            if not _rx_confirmed.is_set():
                _rx_failed.set()
                return

            while not _stop.is_set():
                raw = ser.readline()
                if not raw:
                    continue
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if RE_DEBUG.search(line):
                    print(f"  [RX] {line}", flush=True)
                _consume_receiver_ctrl_markers(line)
    except serial.SerialException:
        _rx_failed.set()


def _consume_receiver_ctrl_markers(line: str) -> None:
    m = RE_SQTC.search(line)
    if m:
        seq = int(m.group(1))
        t_us = int(m.group(2))
        with _samples_lock:
            st = _recv_ctrl_pending.setdefault(seq, {})
            st["t"] = t_us
            if "s" in st and st["s"] >= t_us:
                w = (st["s"] - t_us) / 1000.0
                _ctrl_wait_cb.append(w)
                _ctrl_wait_cb_by_seq[seq] = w
                _recv_ctrl_pending.pop(seq, None)
        return

    m = RE_SCEC.search(line)
    if m:
        seq = int(m.group(1))
        s_us = int(m.group(2))
        with _samples_lock:
            st = _recv_ctrl_pending.setdefault(seq, {})
            st["s"] = s_us
            if "t" in st and s_us >= st["t"]:
                w = (s_us - st["t"]) / 1000.0
                _ctrl_wait_cb.append(w)
                _ctrl_wait_cb_by_seq[seq] = w
                _recv_ctrl_pending.pop(seq, None)
        return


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


def phase_lock_score(phases_pct: list[float]) -> float | None:
    """Return circular concentration in [0, 1], where 1 means tightly phase-locked."""
    if not phases_pct:
        return None
    sx = 0.0
    sy = 0.0
    for p in phases_pct:
        ang = 2.0 * math.pi * (p / 100.0)
        sx += math.cos(ang)
        sy += math.sin(ang)
    n = float(len(phases_pct))
    return ((sx / n) ** 2 + (sy / n) ** 2) ** 0.5


# ── Single-CI run ─────────────────────────────────────────────────
def run_ci(
    tx_port: str,
    relay_port: str | None,
    rx_port: str | None,
    topology: str,
    interval_units: int,
    target_n: int,
    ci_timeout_s: float,
) -> dict:
    global _ci_us
    ci_ms = interval_units * 1.25
    _ci_us = int(interval_units * 1250)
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

    if rx_port:
        if topology == "SWAPPED":
            t_rx = threading.Thread(target=_receiver_interval_sender, args=(rx_port, interval_units), daemon=True)
        else:
            t_rx = threading.Thread(target=_receiver_reader, args=(rx_port,), daemon=True)
        t_rx.start()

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
    rx_ok = True
    if rx_port and topology == "SWAPPED":
        rx_ok = _rx_confirmed.is_set()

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

    if rx_port and topology == "SWAPPED" and not rx_ok:
        print(f"  {RED}✗ receiver interval not confirmed after {MAX_INTERVAL_RETRIES} retries — skipping CI{RESET}",
              flush=True)
        _stop.set()
        t.join(timeout=3.0)
        return {"ci_units": interval_units, "ci_ms": ci_ms, "n": 0,
                "rtt_p50": None, "rtt_p95": None, "rtt_p99": None,
                "fwd_p50": None, "fwd_p95": None,
                "ret_p50": None, "ret_p95": None,
                "gpio_n": 0, "gpio_ab_p50": None, "gpio_bc_p50": None,
                "gpio_cb_p50": None, "gpio_ba_p50": None}

    label = "sender + relay"
    if rx_port and topology == "SWAPPED":
        label += " + receiver"
    elif not relay_port:
        label = "sender"
    print(f"  {GREEN}✓ interval confirmed ({label}){RESET}", flush=True)

    # Discard samples collected during the negotiation window
    time.sleep(0.5)
    with _samples_lock:
        _samples.clear()

    # Collect until we have target_n samples or hit per-CI timeout
    collect_start = time.monotonic()
    last_report = time.monotonic()
    while True:
        time.sleep(0.5)
        with _samples_lock:
            n_cur = len(_samples)
        if n_cur >= target_n:
            break
        if ci_timeout_s > 0 and (time.monotonic() - collect_start) >= ci_timeout_s:
            print(f"  {YELLOW}⚠ CI timeout after {ci_timeout_s:.0f}s with {n_cur}/{target_n} samples{RESET}", flush=True)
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
        sq_total = list(_sq_total)
        sq_e2a   = list(_sq_e2a)
        sq_a2x   = list(_sq_a2x)
        sq_x2c   = list(_sq_x2c)
        sq_c2t   = list(_sq_c2t)
        sq_ep    = list(_sq_enq_phase)
        sq_tp    = list(_sq_tx0_phase)
        ctrl_w   = list(_ctrl_wait)
        ctrl_dn  = list(_ctrl_wait_dn)
        ctrl_up  = list(_ctrl_wait_up)
        ctrl_cb  = list(_ctrl_wait_cb)
        ctrl_dn_map = dict(_ctrl_wait_dn_by_seq)
        ctrl_up_map = dict(_ctrl_wait_up_by_seq)
        ctrl_cb_map = dict(_ctrl_wait_cb_by_seq)
        rtt_map  = dict(_rtt_by_seq)
        gpio_map = dict(_gpio_by_seq)
        brk_map  = dict(_brk_by_seq)
        sq_map   = dict(_sq_total_by_seq)
        cw_map   = dict(_ctrl_wait_by_seq)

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
        "sq_n":      len(sq_total),
        "sq_total_p50": round(percentile(sq_total, 50), 3) if sq_total else None,
        "sq_total_p95": round(percentile(sq_total, 95), 3) if sq_total else None,
        "sq_e2a_p50": round(percentile(sq_e2a, 50), 3) if sq_e2a else None,
        "sq_a2x_p50": round(percentile(sq_a2x, 50), 3) if sq_a2x else None,
        "sq_x2c_p50": round(percentile(sq_x2c, 50), 3) if sq_x2c else None,
        "sq_c2t_p50": round(percentile(sq_c2t, 50), 3) if sq_c2t else None,
        "sq_enq_phase_p50": round(percentile(sq_ep, 50), 2) if sq_ep else None,
        "sq_tx0_phase_p50": round(percentile(sq_tp, 50), 2) if sq_tp else None,
        "ctrl_wait_n": len(ctrl_w),
        "ctrl_wait_p50": round(percentile(ctrl_w, 50), 3) if ctrl_w else None,
        "ctrl_wait_p95": round(percentile(ctrl_w, 95), 3) if ctrl_w else None,
        "ctrl_wait_dn_n": len(ctrl_dn),
        "ctrl_wait_dn_p50": round(percentile(ctrl_dn, 50), 3) if ctrl_dn else None,
        "ctrl_wait_dn_p95": round(percentile(ctrl_dn, 95), 3) if ctrl_dn else None,
        "ctrl_wait_up_n": len(ctrl_up),
        "ctrl_wait_up_p50": round(percentile(ctrl_up, 50), 3) if ctrl_up else None,
        "ctrl_wait_up_p95": round(percentile(ctrl_up, 95), 3) if ctrl_up else None,
        "ctrl_wait_cb_n": len(ctrl_cb),
        "ctrl_wait_cb_p50": round(percentile(ctrl_cb, 50), 3) if ctrl_cb else None,
        "ctrl_wait_cb_p95": round(percentile(ctrl_cb, 95), 3) if ctrl_cb else None,
    }

    if result["ctrl_wait_n"] > 0:
        print(f"  {CYAN}CTRL_WAIT (n={result['ctrl_wait_n']})"
              f" p50={result['ctrl_wait_p50']:.2f} ms"
              f" p95={result['ctrl_wait_p95']:.2f} ms{RESET}",
              flush=True)

    if result["ctrl_wait_dn_n"] > 0 or result["ctrl_wait_up_n"] > 0:
        dn_txt = (f"B→C n={result['ctrl_wait_dn_n']} p50={result['ctrl_wait_dn_p50']:.2f}"
                  if result["ctrl_wait_dn_n"] > 0 else "B→C n=0")
        up_txt = (f"B→A n={result['ctrl_wait_up_n']} p50={result['ctrl_wait_up_p50']:.2f}"
                  if result["ctrl_wait_up_n"] > 0 else "B→A n=0")
        print(f"  {CYAN}CTRL_WAIT relay  {dn_txt} ms  |  {up_txt} ms{RESET}", flush=True)

    if result["ctrl_wait_cb_n"] > 0:
        print(f"  {CYAN}CTRL_WAIT rx     C→B n={result['ctrl_wait_cb_n']} p50={result['ctrl_wait_cb_p50']:.2f} ms{RESET}",
              flush=True)

    # Phase-misalignment view: where one-way samples land inside CI and how
    # tightly clustered they are. Lower lock score implies more drift/misalignment.
    if ci_ms > 0 and g_fwd:
        fwd_phase = [((v % ci_ms) * 100.0) / ci_ms for v in g_fwd]
        result["fwd_phase_p50"] = round(percentile(fwd_phase, 50), 2)
        result["fwd_phase_lock"] = round(phase_lock_score(fwd_phase), 3)
    else:
        result["fwd_phase_p50"] = None
        result["fwd_phase_lock"] = None

    if ci_ms > 0 and g_ret:
        ret_phase = [((v % ci_ms) * 100.0) / ci_ms for v in g_ret]
        result["ret_phase_p50"] = round(percentile(ret_phase, 50), 2)
        result["ret_phase_lock"] = round(phase_lock_score(ret_phase), 3)
    else:
        result["ret_phase_p50"] = None
        result["ret_phase_lock"] = None

    # Complete per-sequence breakdown (requires all components present, including
    # relay per-link controller waits, otherwise air terms are over-estimated).
    complete = sorted(
        set(rtt_map.keys())
        & set(gpio_map.keys())
        & set(brk_map.keys())
        & set(sq_map.keys())
        & set(cw_map.keys())
        & set(ctrl_dn_map.keys())
        & set(ctrl_up_map.keys())
        & set(ctrl_cb_map.keys())
    )
    a_host = []
    a_ctrl = []
    a_to_b = []
    b_fwd_proc = []
    b_ctrl_dn = []
    b_to_c = []
    c_proc = []
    c_ctrl_cb = []
    c_to_b = []
    b_ret_proc = []
    b_ctrl_up = []
    b_to_a = []
    node_a_total = []
    node_b_total = []
    node_c_total = []
    recon_sum = []
    recon_err = []

    for seq in complete:
        rtt = rtt_map[seq]
        ab, bc, cb, ba = gpio_map[seq]
        db_us, dc_us, db2_us = brk_map[seq]
        sq = sq_map[seq]
        cw = cw_map[seq]
        cw_dn = ctrl_dn_map[seq]
        cw_up = ctrl_up_map[seq]
        cw_cb = ctrl_cb_map[seq]

        db = db_us / 1000.0
        dc = dc_us / 1000.0
        db2 = db2_us / 1000.0

        comp_a_to_b = ab - sq - cw
        comp_b_to_c = bc - db - cw_dn
        comp_c_to_b = cb - dc - cw_cb
        comp_b_to_a = ba - db2 - cw_up

        a = sq + cw + comp_a_to_b
        b = db + cw_dn + comp_b_to_c + db2 + cw_up + comp_b_to_a
        c = dc + cw_cb + comp_c_to_b
        total = a + b + c

        a_host.append(sq)
        a_ctrl.append(cw)
        a_to_b.append(comp_a_to_b)
        b_fwd_proc.append(db)
        b_ctrl_dn.append(cw_dn)
        b_to_c.append(comp_b_to_c)
        c_proc.append(dc)
        c_ctrl_cb.append(cw_cb)
        c_to_b.append(comp_c_to_b)
        b_ret_proc.append(db2)
        b_ctrl_up.append(cw_up)
        b_to_a.append(comp_b_to_a)
        node_a_total.append(a)
        node_b_total.append(b)
        node_c_total.append(c)
        recon_sum.append(total)
        recon_err.append(rtt - total)

    result["complete_n"] = len(complete)
    result["complete_cov_dn"] = len(ctrl_dn_map)
    result["complete_cov_up"] = len(ctrl_up_map)
    result["nodeA_total_p50"] = round(percentile(node_a_total, 50), 3) if node_a_total else None
    result["nodeB_total_p50"] = round(percentile(node_b_total, 50), 3) if node_b_total else None
    result["nodeC_total_p50"] = round(percentile(node_c_total, 50), 3) if node_c_total else None
    result["A_host_p50"] = round(percentile(a_host, 50), 3) if a_host else None
    result["A_ctrl_p50"] = round(percentile(a_ctrl, 50), 3) if a_ctrl else None
    result["A_toB_p50"] = round(percentile(a_to_b, 50), 3) if a_to_b else None
    result["B_fwd_proc_p50"] = round(percentile(b_fwd_proc, 50), 3) if b_fwd_proc else None
    result["B_ctrl_dn_p50"] = round(percentile(b_ctrl_dn, 50), 3) if b_ctrl_dn else None
    result["B_toC_p50"] = round(percentile(b_to_c, 50), 3) if b_to_c else None
    result["C_proc_p50"] = round(percentile(c_proc, 50), 3) if c_proc else None
    result["C_ctrl_cb_p50"] = round(percentile(c_ctrl_cb, 50), 3) if c_ctrl_cb else None
    result["C_toB_p50"] = round(percentile(c_to_b, 50), 3) if c_to_b else None
    result["B_ret_proc_p50"] = round(percentile(b_ret_proc, 50), 3) if b_ret_proc else None
    result["B_ctrl_up_p50"] = round(percentile(b_ctrl_up, 50), 3) if b_ctrl_up else None
    result["B_toA_p50"] = round(percentile(b_to_a, 50), 3) if b_to_a else None
    result["recon_sum_p50"] = round(percentile(recon_sum, 50), 3) if recon_sum else None
    result["recon_err_p50"] = round(percentile(recon_err, 50), 3) if recon_err else None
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

    if result["sq_n"] > 0:
        print(f"  {CYAN}STACKQ (n={result['sq_n']})  total p50={result['sq_total_p50']:.2f} ms"
              f"  split p50 E→A/A→X/X→C/C→T="
              f"{result['sq_e2a_p50']:.2f}/{result['sq_a2x_p50']:.2f}/{result['sq_x2c_p50']:.2f}/{result['sq_c2t_p50']:.2f} ms"
              f"  phase p50 {result['sq_enq_phase_p50']:.1f}%→{result['sq_tx0_phase_p50']:.1f}%{RESET}",
              flush=True)
    else:
        result.update({"sq_total_p50": None, "sq_total_p95": None,
                       "sq_e2a_p50": None, "sq_a2x_p50": None,
                       "sq_x2c_p50": None, "sq_c2t_p50": None,
                       "sq_enq_phase_p50": None, "sq_tx0_phase_p50": None})

    if result["fwd_phase_p50"] is not None and result["ret_phase_p50"] is not None:
        print(f"  {CYAN}MISALIGN  fwd phase p50={result['fwd_phase_p50']:.1f}%"
              f" lock={result['fwd_phase_lock']:.3f}"
              f"  ret phase p50={result['ret_phase_p50']:.1f}%"
              f" lock={result['ret_phase_lock']:.3f}{RESET}",
              flush=True)

    if result["complete_n"] > 0:
        print(f"  {CYAN}COMPLETE (n={result['complete_n']})"
              f"  A=[{result['A_host_p50']:.2f}+{result['A_ctrl_p50']:.2f}+{result['A_toB_p50']:.2f}]={result['nodeA_total_p50']:.2f}"
              f"  B=[{result['B_fwd_proc_p50']:.2f}+{result['B_ctrl_dn_p50']:.2f}+{result['B_toC_p50']:.2f}+{result['B_ret_proc_p50']:.2f}+{result['B_ctrl_up_p50']:.2f}+{result['B_toA_p50']:.2f}]={result['nodeB_total_p50']:.2f}"
              f"  C=[{result['C_proc_p50']:.2f}+{result['C_ctrl_cb_p50']:.2f}+{result['C_toB_p50']:.2f}]={result['nodeC_total_p50']:.2f}"
              f"  SUM={result['recon_sum_p50']:.2f} ms"
              f"  RTT={result['rtt_p50']:.2f} ms"
              f"  err={result['recon_err_p50']:+.2f} ms{RESET}",
              flush=True)
    else:
        print(f"  {YELLOW}COMPLETE skipped: need seq overlap with A/B/C markers + ctrlW A + cwB→C + cwB→A"
              f" + cwC→B (cov_dn={result['complete_cov_dn']}, cov_up={result['complete_cov_up']}, cov_cb={result['ctrl_wait_cb_n']}){RESET}",
              flush=True)

    return result


# ── Table printer ─────────────────────────────────────────────────
def print_table(results: list[dict]) -> None:
    print(f"\n{BOLD}{'-'*214}")
    print(f"{' CI (ms)':>9}  {'n':>5}  {'rtt_p50':>8}  {'rtt_p95':>8}  {'rtt_p99':>8}  "
        f"{'fwd_p50':>8}  {'ret_p50':>8}  {'sq_tot':>8}  {'E→A':>6}  {'A→X':>6}  {'X→C':>6}  {'C→T':>6}  {'phase':>11}  {'ctrlW':>6}  {'cwB→C':>6}  {'cwB→A':>6}  {'cwC→B':>6}  {'fwdφ':>6}  {'fwdL':>6}  {'retφ':>6}  {'retL':>6}  {'sumRTT':>7}  {'err':>6}")
    print(f"{'-'*238}{RESET}")
    for r in results:
        def _f(v): return f"{v:>8.2f}" if v is not None else "     n/a"
        def _f6(v): return f"{v:>6.2f}" if v is not None else "   n/a"
        def _f63(v): return f"{v:>6.3f}" if v is not None else "   n/a"
        if r["n"] == 0:
            print(f"  {r['ci_ms']:>7.2f}  {r['n']:>5}  " + "  ".join(["     n/a"] * 22))
            continue
        ph = "n/a"
        if r.get("sq_enq_phase_p50") is not None and r.get("sq_tx0_phase_p50") is not None:
            ph = f"{r['sq_enq_phase_p50']:.0f}%→{r['sq_tx0_phase_p50']:.0f}%"
        print(
            f"  {r['ci_ms']:>7.2f}  {r['n']:>5}  "
            f"{_f(r.get('rtt_p50'))}  {_f(r.get('rtt_p95'))}  {_f(r.get('rtt_p99'))}  "
            f"{_f(r.get('fwd_p50'))}  {_f(r.get('ret_p50'))}  "
            f"{(_f(r.get('sq_total_p50')))}  {(_f(r.get('sq_e2a_p50'))).strip():>6}  "
            f"{(_f(r.get('sq_a2x_p50'))).strip():>6}  {(_f(r.get('sq_x2c_p50'))).strip():>6}  "
            f"{(_f(r.get('sq_c2t_p50'))).strip():>6}  {ph:>11}  "
            f"{_f6(r.get('ctrl_wait_p50'))}  "
            f"{_f6(r.get('ctrl_wait_dn_p50'))}  "
            f"{_f6(r.get('ctrl_wait_up_p50'))}  "
            f"{_f6(r.get('ctrl_wait_cb_p50'))}  "
            f"{_f6(r.get('fwd_phase_p50'))}  {_f63(r.get('fwd_phase_lock'))}  "
            f"{_f6(r.get('ret_phase_p50'))}  {_f63(r.get('ret_phase_lock'))}  "
            f"{_f6(r.get('recon_sum_p50')):>7}  {_f6(r.get('recon_err_p50'))}"
        )
    print(f"{BOLD}{'-'*238}{RESET}")

# ── Plotly chart ──────────────────────────────────────────────────
def plot_results(results: list[dict], show: bool = True) -> go.Figure | None:
    valid = [r for r in results if r["n"] > 0]
    if not valid:
        print(f"{RED}No valid results to plot.{RESET}")
        return None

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

    if show:
        fig.show()
        print(f"\n{GREEN}✓ Latency-vs-CI chart opened in browser.{RESET}")

    return fig


def plot_component_breakdown(results: list[dict], show: bool = False) -> go.Figure | None:
    """Horizontal stacked bars per CI where p50 components add up to RTT."""
    valid = [r for r in results if r.get("complete_n", 0) > 0]
    if not valid:
        print(f"{YELLOW}No complete component data available for stacked p50 chart.{RESET}")
        return None

    # Keep bars ordered by CI ascending.
    valid.sort(key=lambda r: r["ci_ms"])
    y_labels = [f"{r['ci_ms']:.2f} ms" for r in valid]

    components = [
        ("A_host_p50", "A hostQ", "#1f77b4"),
        ("A_ctrl_p50", "A ctrlW", "#17becf"),
        ("A_toB_p50", "A→B air", "#aec7e8"),
        ("B_fwd_proc_p50", "B fwd proc", "#ff7f0e"),
        ("B_ctrl_dn_p50", "B ctrlW→C", "#9467bd"),
        ("B_toC_p50", "B→C air", "#ffbb78"),
        ("C_proc_p50", "C proc", "#2ca02c"),
        ("C_ctrl_cb_p50", "C ctrlW→B", "#1b9e77"),
        ("C_toB_p50", "C→B air", "#98df8a"),
        ("B_ret_proc_p50", "B ret proc", "#d62728"),
        ("B_ctrl_up_p50", "B ctrlW→A", "#8c564b"),
        ("B_toA_p50", "B→A air", "#ff9896"),
    ]

    fig = go.Figure()
    custom = [
        [
            r.get("ctrl_wait_p50") or 0.0,
            r.get("ctrl_wait_dn_p50") or 0.0,
            r.get("ctrl_wait_up_p50") or 0.0,
            r.get("ctrl_wait_cb_p50") or 0.0,
            r.get("rtt_p50") or 0.0,
            r.get("recon_sum_p50") or 0.0,
        ]
        for r in valid
    ]

    for key, label, color in components:
        x_vals = [r.get(key) or 0.0 for r in valid]
        fig.add_trace(go.Bar(
            y=y_labels,
            x=x_vals,
            name=label,
            orientation="h",
            marker=dict(color=color),
            customdata=custom,
            hovertemplate=(
                "<b>CI %{y}</b><br>"
                + f"{label}: <b>%{{x:.2f}} ms</b><br>"
                + "ctrlW A/B→C/B→A/C→B: <b>%{customdata[0]:.2f}/%{customdata[1]:.2f}/%{customdata[2]:.2f}/%{customdata[3]:.2f} ms</b><br>"
                + "SUM=%{customdata[5]:.2f} ms  RTT=%{customdata[4]:.2f} ms"
                + "<extra></extra>"
            ),
        ))

    # RTT p50 marker helps visualize residual/reconstruction accuracy.
    fig.add_trace(go.Scatter(
        y=y_labels,
        x=[r.get("rtt_p50") for r in valid],
        mode="markers",
        name="RTT p50",
        marker=dict(color="black", symbol="line-ns-open", size=12),
        hovertemplate="<b>CI %{y}</b><br>RTT p50: <b>%{x:.2f} ms</b><extra></extra>",
    ))

    # Visualize per-link controller waits as markers on the same axis.
    for key, name, color, symbol in [
        ("ctrl_wait_p50", "ctrlW A", "#111111", "diamond-open"),
        ("ctrl_wait_dn_p50", "ctrlW B→C", "#6f42c1", "circle-open"),
        ("ctrl_wait_up_p50", "ctrlW B→A", "#198754", "square-open"),
        ("ctrl_wait_cb_p50", "ctrlW C→B", "#0d6efd", "triangle-up-open"),
    ]:
        x_vals = [r.get(key) for r in valid]
        if any(v is not None for v in x_vals):
            fig.add_trace(go.Scatter(
                y=y_labels,
                x=x_vals,
                mode="markers",
                name=name,
                marker=dict(color=color, symbol=symbol, size=9, line=dict(width=1)),
                hovertemplate=(
                    "<b>CI %{y}</b><br>"
                    + name + ": <b>%{x:.2f} ms</b><extra></extra>"
                ),
            ))

    fig.update_layout(
        title=dict(
            text="RTT p50 Component Breakdown by CI (Stacked) + All-Link ctrlW Markers",
            x=0.5,
        ),
        barmode="stack",
        xaxis=dict(title="Latency (ms)", rangemode="tozero", gridcolor="#e8e8e8"),
        yaxis=dict(title="Connection Interval", autorange="reversed"),
        legend=dict(orientation="v", x=1.01, y=1, xanchor="left"),
        plot_bgcolor="white",
        paper_bgcolor="white",
        width=1100,
        height=max(420, 80 + 70 * len(valid)),
    )

    if show:
        fig.show()
        print(f"{GREEN}✓ Stacked p50 component chart opened in browser.{RESET}")

    return fig


def plot_flow_breakdown(results: list[dict], show: bool = False) -> go.Figure | None:
    """Flow-only stacked chart in packet order: A->B, B->C, C->B, B->A."""
    valid = [r for r in results if r.get("complete_n", 0) > 0]
    if not valid:
        print(f"{YELLOW}No complete flow data available for flow-only chart.{RESET}")
        return None

    valid.sort(key=lambda r: r["ci_ms"])
    y_labels = [f"{r['ci_ms']:.2f} ms" for r in valid]

    comps = [
        ("A_toB_p50", "A→B", "#4c78a8"),
        ("B_toC_p50", "B→C", "#f58518"),
        ("C_toB_p50", "C→B", "#54a24b"),
        ("B_toA_p50", "B→A", "#e45756"),
    ]

    fig = go.Figure()
    for key, label, color in comps:
        fig.add_trace(go.Bar(
            y=y_labels,
            x=[r.get(key) or 0.0 for r in valid],
            name=label,
            orientation="h",
            marker=dict(color=color),
            hovertemplate=f"<b>CI %{{y}}</b><br>{label}: <b>%{{x:.2f}} ms</b><extra></extra>",
        ))

    fig.add_trace(go.Scatter(
        y=y_labels,
        x=[(r.get("A_toB_p50") or 0.0) + (r.get("B_toC_p50") or 0.0) +
           (r.get("C_toB_p50") or 0.0) + (r.get("B_toA_p50") or 0.0) for r in valid],
        mode="markers",
        name="Flow sum",
        marker=dict(color="black", symbol="x", size=10),
        hovertemplate="<b>CI %{y}</b><br>Flow sum: <b>%{x:.2f} ms</b><extra></extra>",
    ))

    fig.update_layout(
        title=dict(text="Flow-Only Hop Breakdown by CI (A→B→C→B→A)", x=0.5),
        barmode="stack",
        xaxis=dict(title="Latency (ms)", rangemode="tozero", gridcolor="#e8e8e8"),
        yaxis=dict(title="Connection Interval", autorange="reversed"),
        legend=dict(orientation="v", x=1.01, y=1, xanchor="left"),
        plot_bgcolor="white",
        paper_bgcolor="white",
        width=980,
        height=max(420, 80 + 70 * len(valid)),
    )

    if show:
        fig.show()
        print(f"{GREEN}✓ Flow-only chart opened in browser.{RESET}")

    return fig


def create_results_dir() -> Path:
    """Create biri-biri/results/<timestamp> and return path."""
    repo_root = Path(__file__).resolve().parents[2]
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = repo_root / "results" / ts
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir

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
    parser.add_argument("--rx", default=None,
                        help="Receiver serial port for C-side ctrl wait markers (auto-detected if omitted)")
    parser.add_argument("--no-orchestrate", action="store_true",
                        help="Do not send ROLE/PEER/START commands before sweep")
    parser.add_argument("--sender-peer", default="LatencyRLY",
                        help="Peer name sender should connect to (default: LatencyRLY)")
    parser.add_argument("--relay-peer", default="LatencyRX",
                        help="Peer name relay should connect to (default: LatencyRX)")
    parser.add_argument("--all-role-combos", action="store_true",
                        help="Try all permutations of (tx,relay,rx) ports and run sweep for valid role matches")
    parser.add_argument("--topology", choices=["CURRENT", "SWAPPED", "BOTH"], default="CURRENT",
                        help="BLE+GATT topology mode to run (default: CURRENT)")
    parser.add_argument("--ci-timeout", type=float, default=120.0, metavar="SEC",
                        help="Max time per CI to wait for samples before continuing (0 disables; default: 120)")
    args = parser.parse_args()

    # Validate intervals
    bad = [v for v in args.intervals if not (6 <= v <= 3200)]
    if bad:
        parser.error(f"Intervals out of range (6–3200): {bad}")

    topo_modes = ["CURRENT", "SWAPPED"] if args.topology == "BOTH" else [args.topology]

    any_success = False
    for topo in topo_modes:
        tx_port = args.tx or find_console_port(_SNR_SENDER)
        if not tx_port:
            print(f"{RED}Cannot find sender board (snr {_SNR_SENDER}) — is it plugged in?{RESET}")
            continue

        relay_port = args.relay or find_console_port(_SNR_RELAY)
        if not relay_port:
            print(f"{YELLOW}⚠ Relay board (snr {_SNR_RELAY}) not found — only sender CI will be updated{RESET}")

        rx_port = args.rx or find_console_port(_SNR_RECEIVER)
        if not rx_port:
            print(f"{YELLOW}⚠ Receiver board (snr {_SNR_RECEIVER}) not found — C→B ctrl wait will be unavailable{RESET}")

        combos: list[tuple[str, str | None, str | None, str]] = []
        if args.all_role_combos and relay_port and rx_port:
            seen: set[tuple[str, str, str]] = set()
            for p_tx, p_relay, p_rx in itertools.permutations([tx_port, relay_port, rx_port], 3):
                key = (p_tx, p_relay, p_rx)
                if key in seen:
                    continue
                seen.add(key)
                combos.append((p_tx, p_relay, p_rx, f"combo tx={p_tx} relay={p_relay} rx={p_rx}"))
        else:
            combos.append((tx_port, relay_port, rx_port, "default"))

        if topo == "CURRENT":
            sender_peer = args.sender_peer
            relay_peer = args.relay_peer
            receiver_peer = "LatencyRLY"
        else:
            sender_peer = "LatencyRLY"
            relay_peer = "LatencyTX"
            receiver_peer = "LatencyRLY"

        for c_tx, c_relay, c_rx, label in combos:
            print(f"\n{BOLD}{'═'*55}")
            print(f"  BLE CI Sweep ({label}, topo={topo})")
            print(f"{'═'*55}{RESET}")
            print(f"  TX port   : {c_tx}")
            print(f"  Relay port: {c_relay or 'not detected'}")
            print(f"  RX port   : {c_rx or 'not detected'}")
            print(f"  Intervals : {[f'{v} ({v*1.25:.2f}ms)' for v in args.intervals]}")
            print(f"  Samples   : {args.samples} per CI")
            print()

            if not args.no_orchestrate:
                ok = orchestrate_nodes(
                    c_tx, c_relay, c_rx,
                    topo,
                    sender_peer,
                    relay_peer,
                    receiver_peer,
                )
                if not ok:
                    print(f"{YELLOW}⚠ Skipping {label}: role orchestration failed{RESET}")
                    continue
                print(f"{GREEN}✓ Role orchestration complete{RESET}")
                time.sleep(1.0)

            results: list[dict] = []
            for units in args.intervals:
                r = run_ci(c_tx, c_relay, c_rx, topo, units, args.samples, args.ci_timeout)
                results.append(r)
                if units != args.intervals[-1]:
                    print(f"  {DIM}Settling 3s before next CI…{RESET}", flush=True)
                    time.sleep(3)

            any_success = True
            print_table(results)

            out_dir = create_results_dir()
            json_path = out_dir / "results.json"
            summary_path = out_dir / "run_summary.json"

            json_path.write_text(json.dumps(results, indent=2))
            summary = {
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "label": label,
                "topology": topo,
                "tx_port": c_tx,
                "relay_port": c_relay,
                "rx_port": c_rx,
                "baud": BAUD,
                "samples_per_ci": args.samples,
                "interval_units": args.intervals,
                "interval_ms": [v * 1.25 for v in args.intervals],
                "sender_peer": sender_peer,
                "relay_peer": relay_peer,
                "receiver_peer": receiver_peer,
                "orchestrated": not args.no_orchestrate,
                "results_file": str(json_path),
            }
            summary_path.write_text(json.dumps(summary, indent=2))

            print(f"\n{GREEN}✓ Results saved to {json_path}{RESET}")
            print(f"{GREEN}✓ Run metadata saved to {summary_path}{RESET}")

            if args.out and len(combos) == 1:
                Path(args.out).write_text(json.dumps(results, indent=2))
                print(f"\n{GREEN}✓ Results saved to {args.out}{RESET}")

            if not HAS_PLOTLY:
                continue

            line_fig = plot_results(results, show=not args.no_plot)
            stacked_fig = plot_component_breakdown(results, show=False)
            flow_fig = plot_flow_breakdown(results, show=False)

            if line_fig is not None:
                line_path = out_dir / "latency_vs_ci.html"
                line_fig.write_html(str(line_path), include_plotlyjs="cdn")
                print(f"{GREEN}✓ Saved chart: {line_path}{RESET}")

            if stacked_fig is not None:
                stacked_path = out_dir / "ci_p50_component_stacked.html"
                stacked_fig.write_html(str(stacked_path), include_plotlyjs="cdn")
                print(f"{GREEN}✓ Saved chart: {stacked_path}{RESET}")

            if flow_fig is not None:
                flow_path = out_dir / "ci_p50_flow_stacked.html"
                flow_fig.write_html(str(flow_path), include_plotlyjs="cdn")
                print(f"{GREEN}✓ Saved chart: {flow_path}{RESET}")

    if not any_success:
        print(f"{RED}No sweep executed successfully. Check board firmware roles and ports.{RESET}")
        return 1

    if not HAS_PLOTLY:
        print(f"\n{YELLOW}Plotly not installed — graph files were not generated (pip install plotly).{RESET}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
