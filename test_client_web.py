"""
WT32-ETH01 APA102 trail controller — web-based test / debug client.

Target platform : Windows 10, Python 3.12 (stdlib only — no pip needed).

Run
----
    py -3 test_client_web.py
        starts a local server on http://127.0.0.1:8080/ and opens your
        browser. Every action button is exposed on the page, plus a live,
        scrollable log.

Optional flags
--------------
    --port 8080       listen on a different port
    --host 0.0.0.0    listen on all interfaces (e.g. test from another PC)
    --no-browser      don't auto-open the browser

Fan-out semantics
-----------------
The page has an IP input and a MAC textarea (one per line). Every button
sends one packet PER MAC in the list. Discovery (port 1001) ignores the
MAC on the firmware side so it's sent once regardless. The monkey / fuzz
modes pick a random MAC per packet so the total packet rate matches the
configured --rate regardless of MAC count.

Long-running tasks (sweep, monkey, reasonable) cooperate with a single
TaskManager so you can start/stop them from the UI. Quick actions
(trail, raw, bright, info, dedup) run on the HTTP worker and never block
a running background task.
"""

from __future__ import annotations

import argparse
import json
import random
import socket
import struct
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


# ----------------------------------------------------------------------
# Protocol constants (mirror of config.h + test_client.py)
# ----------------------------------------------------------------------
PORT_TRAIL       = 1000
PORT_INFO        = 1001
PORT_RAW         = 1002
PORT_BRIGHT      = 1003
PORT_FAILSAFE    = 1004
PORT_INFO_REPLY  = 2001
NUM_LEDS         = 288
MAX_BRIGHTNESS   = 765
# Firmware caps a trail's total length at MAX_TRAIL_LENGTH (config.h).
MAX_TRAIL_LENGTH = 16 * NUM_LEDS

# Firmware cap for trail length (mirror of MAX_TRAIL_LENGTH in config.h).
# The device LUT is sized 2*NUM_LEDS + MAX_TRAIL_LENGTH; packets above this
# get dropped by parseTrailPacket on the board.
MAX_TRAIL_LENGTH = 16 * NUM_LEDS   # 4608 px on a 288-px strip

DEFAULT_IP  = "10.0.1.94"
DEFAULT_MAC = "D4:E9:F4:A2:49:0F"


# ======================================================================
# State — thread-safe containers shared across HTTP workers and tasks
# ======================================================================
class Config:
    """Device IP + list of MACs, stored server-side so tabs stay in sync."""
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ip   = DEFAULT_IP
        self._macs: list[bytes] = [_parse_mac(DEFAULT_MAC)]

    def get(self) -> tuple[str, list[bytes]]:
        with self._lock:
            return self._ip, list(self._macs)

    def set(self, ip: str, mac_strings: list[str]) -> None:
        ip = ip.strip()
        if not ip:
            raise ValueError("IP is required")
        parsed: list[bytes] = []
        for m in mac_strings:
            m = m.strip()
            if not m:
                continue
            parsed.append(_parse_mac(m))
        if not parsed:
            raise ValueError("at least one MAC is required")
        with self._lock:
            self._ip   = ip
            self._macs = parsed


def _parse_mac(s: str) -> bytes:
    stripped = s.replace(":", "").replace("-", "").replace(" ", "")
    try:
        b = bytes.fromhex(stripped)
    except ValueError as e:
        raise ValueError(f"bad MAC {s!r}: {e}") from None
    if len(b) != 6:
        raise ValueError(f"MAC {s!r} is not 6 bytes (got {len(b)})")
    return b


def _fmt_mac(m: bytes) -> str:
    return ":".join(f"{b:02X}" for b in m)


class LogBuffer:
    """
    Append-only ring of timestamped lines. Each line has a monotonic seq.
    The browser polls /log?since=<seq> and appends new lines to the UI.
    """
    def __init__(self, max_lines: int = 5000) -> None:
        self._lock  = threading.Lock()
        self._lines: list[tuple[int, str]] = []
        self._next  = 0
        self._max   = max_lines

    def append(self, line: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self._lines.append((self._next, f"[{ts}] {line}"))
            self._next += 1
            if len(self._lines) > self._max:
                # Drop the oldest half when capped.
                self._lines = self._lines[-(self._max // 2):]

    def since(self, seq: int) -> tuple[list[str], int]:
        with self._lock:
            return ([ln for (s, ln) in self._lines if s >= seq], self._next)


class TaskManager:
    """One background task at a time, cooperatively stoppable via Event."""
    def __init__(self) -> None:
        self._lock   = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop   = threading.Event()
        self._name   = ""
        self._start  = 0.0

    def start(self, name: str, fn) -> tuple[bool, str]:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False, f"busy: {self._name}"
            self._stop.clear()
            self._name  = name
            self._start = time.monotonic()
            ev = self._stop

            def _run() -> None:
                try:
                    fn(ev)
                except Exception as e:
                    LOG.append(f"! task {name} crashed: {e!r}")
                finally:
                    LOG.append(f"[task] {name} finished")

            self._thread = threading.Thread(target=_run, daemon=True)
            self._thread.start()
            LOG.append(f"[task] {name} started")
            return True, "started"

    def stop(self) -> tuple[bool, str]:
        with self._lock:
            if not self._thread or not self._thread.is_alive():
                return False, "no task running"
            self._stop.set()
            return True, f"stopping {self._name}"

    def status(self) -> dict:
        with self._lock:
            running = bool(self._thread and self._thread.is_alive())
            return {
                "running": running,
                "name":    self._name if running else "",
                "elapsed": (time.monotonic() - self._start) if running else 0.0,
            }


class InfoResults:
    """
    Latest parsed /action/info replies — a dedicated store so the UI can
    render them in a structured table instead of only as log lines.
    """
    def __init__(self) -> None:
        self._lock    = threading.Lock()
        self._seq     = 0
        self._state   = "idle"        # "idle" | "polling" | "done"
        self._started = 0.0
        self._ended   = 0.0
        self._query   = ""            # ip that was queried
        self._items: list[dict] = []  # parsed replies

    def begin(self, ip: str) -> None:
        with self._lock:
            self._seq    += 1
            self._state   = "polling"
            self._started = time.monotonic()
            self._ended   = 0.0
            self._query   = ip
            self._items   = []

    def add(self, src_ip: str, parsed: dict | None, raw: bytes) -> None:
        with self._lock:
            self._items.append({
                "src_ip":   src_ip,
                "parsed":   parsed,
                "raw_hex":  raw[:200].hex() if parsed is None else None,
                "rx_ts":    time.strftime("%H:%M:%S"),
            })

    def finish(self) -> None:
        with self._lock:
            self._state = "done"
            self._ended = time.monotonic()

    def snapshot(self) -> dict:
        with self._lock:
            dur = (self._ended if self._ended else time.monotonic()) - self._started
            return {
                "seq":     self._seq,
                "state":   self._state,
                "query":   self._query,
                "elapsed": max(0.0, dur),
                "items":   list(self._items),
            }


CONFIG = Config()
LOG    = LogBuffer()
TASK   = TaskManager()
INFO   = InfoResults()


# ======================================================================
# Low-level UDP senders with multi-MAC fan-out
# ======================================================================
def _udp_socket() -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
    except OSError:
        pass
    return s


def fan_trail(ip: str, macs: list[bytes],
              total: int, buildup: int, falloff: int,
              black: int, white: int, speed: int,
              reverse: int = 0) -> None:
    """Port 1000 — 8-byte trail body after the 6-byte MAC prefix.

    Wire layout: uint16_LE(total) + uint8×6 (buildup, falloff, black, white,
    speed, reverse). `total` is uint16 so a single board can be driven with
    trails longer than 255 px (up to 2*NUM_LEDS on the receiver).
    """
    if not 0 <= total <= 0xFFFF:
        raise ValueError(f"total={total} out of uint16 range")
    if total > MAX_TRAIL_LENGTH:
        raise ValueError(f"total={total} exceeds firmware MAX_TRAIL_LENGTH "
                         f"({MAX_TRAIL_LENGTH}); widen MAX_TRAIL_LENGTH in "
                         f"config.h and reflash if you really need this.")
    for n, v in dict(buildup=buildup, falloff=falloff,
                     black=black, white=white, speed=speed,
                     reverse=reverse).items():
        if not 0 <= v <= 255:
            raise ValueError(f"{n}={v} out of uint8 range")
    # speed is a firmware pacing-curve index (0..15 = slow half,
    # ≥15 = fast half), so 0 is the slowest legal value, not an error.
    if buildup + falloff > total:
        raise ValueError("buildup + falloff must be <= total")
    body = (struct.pack("<H", total)
            + bytes([buildup, falloff, black, white, speed, reverse]))
    with _udp_socket() as s:
        for m in macs:
            pkt = m + body
            s.sendto(pkt, (ip, PORT_TRAIL))
            LOG.append(f"[TX] port={PORT_TRAIL} dst={ip} "
                       f"len={len(pkt)} hex={pkt.hex()}")
    LOG.append(f"[TRAIL] total={total} bu={buildup} fo={falloff} "
               f"black={black} white={white} speed={speed} rev={reverse}  → "
               f"{len(macs)} MAC(s) @ {ip}")


def fan_bright(ip: str, macs: list[bytes], target: int) -> None:
    target = max(0, min(MAX_BRIGHTNESS, int(target)))
    body   = struct.pack("<H", target)
    with _udp_socket() as s:
        for m in macs:
            pkt = m + body
            s.sendto(pkt, (ip, PORT_BRIGHT))
            LOG.append(f"[TX] port={PORT_BRIGHT} dst={ip} "
                       f"len={len(pkt)} hex={pkt.hex()}")
    LOG.append(f"[BRIGHT] target={target}  → {len(macs)} MAC(s) @ {ip}")


def fan_raw(ip: str, macs: list[bytes], frame: bytes) -> None:
    if len(frame) != NUM_LEDS * 3:
        raise ValueError(f"frame must be {NUM_LEDS * 3} bytes, got {len(frame)}")
    with _udp_socket() as s:
        for m in macs:
            pkt = m + frame
            s.sendto(pkt, (ip, PORT_RAW))
            LOG.append(f"[TX] port={PORT_RAW} dst={ip} "
                       f"len={len(pkt)} hex={pkt.hex()}")
    LOG.append(f"[RAW] {NUM_LEDS * 3} B  → {len(macs)} MAC(s) @ {ip}")


def fan_failsafe(ip: str, macs: list[bytes],
                 led_count: int, brightness: int) -> None:
    """
    Port 1004 — link-down fallback config. Body: uint16 LE led_count +
    uint8 brightness (3 B). Firmware persists the value to NVS and only
    applies it while the Ethernet link is down; the live strip does NOT
    change on receipt.
    """
    if not 0 <= led_count <= NUM_LEDS:
        raise ValueError(f"led_count={led_count} must be 0..{NUM_LEDS}")
    if not 0 <= brightness <= 255:
        raise ValueError(f"brightness={brightness} must be 0..255")
    body = struct.pack("<HB", led_count, brightness)
    with _udp_socket() as s:
        for m in macs:
            pkt = m + body
            s.sendto(pkt, (ip, PORT_FAILSAFE))
            LOG.append(f"[TX] port={PORT_FAILSAFE} dst={ip} "
                       f"len={len(pkt)} hex={pkt.hex()}")
    LOG.append(f"[FAILSAFE] led_count={led_count} brightness={brightness}  → "
               f"{len(macs)} MAC(s) @ {ip}  (NVS write only; not applied to strip)")


def send_info(ip: str, timeout: float = 2.0) -> None:
    """
    Send one 'ping' to ip:1001 and collect all JSON replies broadcast on :2001
    within `timeout` seconds. Port 1001 ignores the MAC filter on the firmware
    side, so a single packet enumerates every device on the subnet.
    """
    INFO.begin(ip)
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        rx.bind(("0.0.0.0", PORT_INFO_REPLY))
    except OSError as e:
        LOG.append(f"[INFO] ! bind :{PORT_INFO_REPLY} failed ({e}) — "
                   f"close other listeners and retry")
        rx.close()
        INFO.finish()
        return

    n = 0
    try:
        with _udp_socket() as s:
            s.sendto(b"ping", (ip, PORT_INFO))
        LOG.append(f"[INFO] query → {ip}:{PORT_INFO}; listening {timeout:.1f}s")
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            rx.settimeout(rem)
            try:
                data, addr = rx.recvfrom(2048)
            except socket.timeout:
                break
            n += 1
            try:
                parsed = json.loads(data)
                INFO.add(addr[0], parsed, data)
                LOG.append(f"[INFO] {addr[0]}: mac={parsed.get('mac', '?')} "
                           f"ip={parsed.get('ip', '?')} "
                           f"fps={parsed.get('fps', '?')} "
                           f"heap={parsed.get('free_heap', '?')} "
                           f"br={parsed.get('brightness', '?')}→"
                           f"{parsed.get('brightness_target', '?')}")
            except json.JSONDecodeError:
                INFO.add(addr[0], None, data)
                LOG.append(f"[INFO] non-JSON from {addr[0]}: {data!r}")
    finally:
        rx.close()
        INFO.finish()
    LOG.append(f"[INFO] {n} reply/replies.")


# Prebuilt raw frames ---------------------------------------------------
def frame_gradient() -> bytes:
    out = bytearray(NUM_LEDS * 3)
    for i in range(NUM_LEDS):
        v = round(i * 255 / (NUM_LEDS - 1))
        out[i*3] = out[i*3+1] = out[i*3+2] = v
    return bytes(out)


def frame_solid(v: int) -> bytes:
    v = max(0, min(255, int(v)))
    return bytes([v]) * (NUM_LEDS * 3)


def frame_every_nth(n: int, v: int) -> bytes:
    out = bytearray(NUM_LEDS * 3)
    v = max(0, min(255, int(v)))
    for i in range(0, NUM_LEDS, n):
        out[i*3] = out[i*3+1] = out[i*3+2] = v
    return bytes(out)


# ======================================================================
# Background tasks (cooperatively stoppable)
# ======================================================================
def task_sweep(stop: threading.Event) -> None:
    ip, macs = CONFIG.get()
    LOG.append(f"[SWEEP] 0 → 765 → 0  ({len(macs)} MACs)")
    vals = list(range(0, MAX_BRIGHTNESS + 1, 25)) + \
           list(range(MAX_BRIGHTNESS, -1, -25))
    for v in vals:
        if stop.is_set():
            return
        try:
            fan_bright(ip, macs, v)
        except Exception as e:
            LOG.append(f"! {e}")
        time.sleep(0.03)


def task_dedup(stop: threading.Event) -> None:
    ip, macs = CONFIG.get()
    LOG.append(f"[DEDUP] 3 identical trails in ~10 ms → {len(macs)} MAC(s)")
    for _ in range(3):
        if stop.is_set():
            return
        try:
            fan_trail(ip, macs, 60, 10, 10, 0, 255, 16, reverse=0)
        except Exception as e:
            LOG.append(f"! {e}")
        time.sleep(0.005)
    LOG.append("[DEDUP] serial log should show only one trigger per MAC")


def _rand_mac(rng: random.Random) -> bytes:
    return bytes(rng.randint(0, 255) for _ in range(6))


def _rand_bytes(rng: random.Random, n: int) -> bytes:
    try:
        return rng.randbytes(n)
    except AttributeError:
        return bytes(rng.randint(0, 255) for _ in range(n))


# Same 14-category model as test_client.py (weights tuned identically).
_MONKEY_CATS: list[tuple[str, int]] = [
    ("valid_trail",          2),
    ("valid_bright",         2),
    ("valid_raw",            1),
    ("valid_info_query",     2),
    ("wrong_mac_trail",      3),
    ("wrong_mac_bright",     3),
    ("wrong_mac_raw",        2),
    ("trail_bad_len",        4),
    ("trail_bad_fields",     3),
    ("bright_bad_len",       3),
    ("raw_bad_len",          3),
    ("garbage_random_port",  5),
    ("oversize",             2),
    ("info_weird",           3),
]


def task_monkey(duration_s: float, rate_pps: int, max_bright: int,
                invalid_only: bool, seed: int | None):
    def _run(stop: threading.Event) -> None:
        ip, macs = CONFIG.get()
        rng = random.Random(seed)
        cats_all = _MONKEY_CATS
        if invalid_only:
            cats_all = [(c, w) for c, w in cats_all if not c.startswith("valid_")]
        cats    = [c for c, _ in cats_all]
        weights = [w for _, w in cats_all]
        counts  = {c: 0 for c in cats}
        errors  = 0

        safe_ch  = max(0, min(255, int(max_bright)))
        safe_tot = max(0, min(MAX_BRIGHTNESS, safe_ch * 3))

        sock = _udp_socket()
        LOG.append(f"[MONKEY] ip={ip}  macs={len(macs)}  "
                   f"duration={duration_s:.0f}s  rate={rate_pps}pps  "
                   f"mode={'INVALID-ONLY' if invalid_only else 'mixed'}  "
                   f"cap={safe_ch}/{safe_tot}")

        interval = 1.0 / max(1, rate_pps)
        start    = time.monotonic()
        next_go  = start
        next_log = start + 2.0

        try:
            while True:
                if stop.is_set():
                    LOG.append("[MONKEY] stopped by user")
                    break
                now = time.monotonic()
                if now - start >= duration_s:
                    break
                if now < next_go:
                    time.sleep(next_go - now)
                next_go += interval

                # Valid categories address a randomly-picked configured MAC,
                # so aggregate rate stays at rate_pps regardless of list size.
                mac = rng.choice(macs)
                cat = rng.choices(cats, weights=weights, k=1)[0]
                try:
                    if cat == "valid_trail":
                        # total is uint16 LE — cover short, on-strip, and
                        # multi-strip trails up to the firmware cap.
                        total = rng.randint(2, MAX_TRAIL_LENGTH)
                        bu    = rng.randint(0, min(255, total // 2))
                        fo    = rng.randint(0, min(255, total - bu))
                        blk   = rng.randint(0, safe_ch)
                        wht   = rng.randint(0, safe_ch)
                        sp    = rng.randint(17, 20)
                        rev   = rng.randint(0, 1)
                        sock.sendto(mac + struct.pack("<H", total)
                                    + bytes([bu, fo, blk, wht, sp, rev]),
                                    (ip, PORT_TRAIL))
                    elif cat == "valid_bright":
                        sock.sendto(mac + struct.pack("<H", rng.randint(0, safe_tot)),
                                    (ip, PORT_BRIGHT))
                    elif cat == "valid_raw":
                        cap = max(1, safe_ch)
                        body = bytes(rng.randint(0, cap) for _ in range(NUM_LEDS * 3))
                        sock.sendto(mac + body, (ip, PORT_RAW))
                    elif cat == "valid_info_query":
                        sock.sendto(b"ping", (ip, PORT_INFO))
                    elif cat == "wrong_mac_trail":
                        sock.sendto(_rand_mac(rng) + struct.pack("<H", 80)
                                    + bytes([10, 10, 0, safe_ch, 16, 0]),
                                    (ip, PORT_TRAIL))
                    elif cat == "wrong_mac_bright":
                        sock.sendto(_rand_mac(rng) + struct.pack("<H",
                                        rng.randint(0, MAX_BRIGHTNESS)),
                                    (ip, PORT_BRIGHT))
                    elif cat == "wrong_mac_raw":
                        sock.sendto(_rand_mac(rng) + _rand_bytes(rng, NUM_LEDS * 3),
                                    (ip, PORT_RAW))
                    elif cat == "trail_bad_len":
                        n = rng.choice([0, 1, 2, 5, 7, 9, 11, 13, 20, 100, 500])
                        sock.sendto(mac + _rand_bytes(rng, n), (ip, PORT_TRAIL))
                    elif cat == "trail_bad_fields":
                        # Correct length (8 B), values the parser must reject.
                        # speed has no invalid value now (0..255 all legal
                        # pacing-curve indices). Rejection paths:
                        # buildup+falloff > total, or total > MAX_TRAIL_LENGTH.
                        c = rng.randint(0, 2)
                        if c == 0:
                            body = struct.pack("<H", 20) + bytes([50, 50, 0, 255, 16, 0])                 # bu+fo>total
                        elif c == 1:
                            body = struct.pack("<H", 10) + bytes([200, 200, 0, 255, 0, 0])                # bu+fo>total (extreme)
                        else:
                            body = struct.pack("<H", MAX_TRAIL_LENGTH + 1) + bytes([0, 0, 0, 255, 16, 0]) # total > MAX_TRAIL_LENGTH
                        sock.sendto(mac + body, (ip, PORT_TRAIL))
                    elif cat == "bright_bad_len":
                        n = rng.choice([0, 1, 3, 4, 10, 100])
                        sock.sendto(mac + _rand_bytes(rng, n), (ip, PORT_BRIGHT))
                    elif cat == "raw_bad_len":
                        n = rng.choice([0, 100, 500, 863, 865, 1000, 2000])
                        sock.sendto(mac + _rand_bytes(rng, n), (ip, PORT_RAW))
                    elif cat == "garbage_random_port":
                        p = rng.choice([PORT_TRAIL, PORT_INFO, PORT_RAW, PORT_BRIGHT])
                        sock.sendto(_rand_bytes(rng, rng.randint(0, 300)), (ip, p))
                    elif cat == "oversize":
                        p = rng.choice([PORT_TRAIL, PORT_INFO, PORT_RAW, PORT_BRIGHT])
                        sock.sendto(_rand_bytes(rng, rng.randint(1500, 4000)), (ip, p))
                    elif cat == "info_weird":
                        weird = rng.choice([
                            b"", b"GET / HTTP/1.0\r\n\r\n",
                            b'{"hello":"world"}',
                            _rand_bytes(rng, rng.randint(1, 200)),
                            b"\xff" * 64, b"ping\n" * 10,
                        ])
                        sock.sendto(weird, (ip, PORT_INFO))
                    counts[cat] += 1
                except OSError:
                    errors += 1

                now2 = time.monotonic()
                if now2 >= next_log:
                    elapsed = now2 - start
                    total   = sum(counts.values())
                    LOG.append(f"[MONKEY] t={elapsed:.1f}s  sent={total}  "
                               f"({total/max(0.001, elapsed):.0f}pps)  "
                               f"errs={errors}")
                    next_log = now2 + 2.0
        finally:
            sock.close()

        elapsed    = time.monotonic() - start
        total_sent = sum(counts.values())
        LOG.append(f"[MONKEY] done. {total_sent} pkts in {elapsed:.1f}s "
                   f"({total_sent/max(0.001, elapsed):.0f}pps avg), "
                   f"{errors} send errors")
        brk = "  ".join(f"{c}={counts[c]}" for c in cats)
        LOG.append(f"[MONKEY] {brk}")

    return _run


def task_reasonable(rate_pps: int, seed: int | None):
    def _run(stop: threading.Event) -> None:
        ip, macs = CONFIG.get()
        rng   = random.Random(seed)
        counts = {"wrong_mac_trail": 0, "valid_trail": 0, "info": 0}
        cycles = 0
        # 8-byte trail body: uint16_LE(total=12) + bu=5, fo=5, black=0, white=255,
        # speed=16, reverse=1 (matches test_client.py's reasonable-monkey valid
        # packet — speed 16 ≈ 2 px/frame on the firmware's fast-half pacing curve).
        valid_body = struct.pack("<H", 12) + bytes([5, 5, 0, 255, 16, 1])

        sock     = _udp_socket()
        interval = 1.0 / max(1, rate_pps)
        start    = time.monotonic()
        next_go  = start
        next_log = start + 2.0

        LOG.append(f"[REASONABLE] ip={ip}  macs={len(macs)}  rate={rate_pps}pps"
                   f"  (1000 wrong-MAC + 1 valid-fanout + 1 info per cycle)")
        try:
            while not stop.is_set():
                order = (["wrong_mac_trail"] * 1000) + ["valid_trail", "info"]
                rng.shuffle(order)
                for cat in order:
                    if stop.is_set():
                        break
                    now = time.monotonic()
                    if now < next_go:
                        time.sleep(next_go - now)
                    next_go += interval

                    try:
                        if cat == "wrong_mac_trail":
                            # Mix short and long trails so wire traffic covers
                            # both halves of the uint16 total encoding up to
                            # the firmware cap.
                            total = rng.randint(20, MAX_TRAIL_LENGTH)
                            bu    = rng.randint(0, min(255, total // 3))
                            fo    = rng.randint(0, min(255, total // 3))
                            wht   = rng.randint(128, 255)
                            blk   = rng.randint(0, 64)
                            sp    = rng.randint(16, 20)
                            rev   = rng.randint(0, 1)
                            m     = _rand_mac(rng)
                            if m in macs:
                                m = bytes((m[0] ^ 0x80,)) + m[1:]
                            sock.sendto(m + struct.pack("<H", total)
                                        + bytes([bu, fo, blk, wht, sp, rev]),
                                        (ip, PORT_TRAIL))
                        elif cat == "valid_trail":
                            # Fan out the real one to every configured MAC.
                            for m in macs:
                                sock.sendto(m + valid_body, (ip, PORT_TRAIL))
                        elif cat == "info":
                            sock.sendto(b"ping", (ip, PORT_INFO))
                    except OSError:
                        pass

                    counts[cat] += 1

                    now2 = time.monotonic()
                    if now2 >= next_log:
                        elapsed = now2 - start
                        total   = sum(counts.values())
                        LOG.append(f"[REASONABLE] t={elapsed:.1f}s  "
                                   f"cycles={cycles}  sent={total}  "
                                   f"pps={total/max(0.001, elapsed):.0f}  "
                                   f"wrong={counts['wrong_mac_trail']}  "
                                   f"valid={counts['valid_trail']}  "
                                   f"info={counts['info']}")
                        next_log = now2 + 2.0
                cycles += 1
        finally:
            sock.close()
        elapsed = time.monotonic() - start
        total   = sum(counts.values())
        LOG.append(f"[REASONABLE] done. {total} pkts in {elapsed:.1f}s, "
                   f"{cycles} cycles")

    return _run


# ======================================================================
# HTTP server
# ======================================================================
class Handler(BaseHTTPRequestHandler):
    # Silence the default access log — we have our own logging.
    def log_message(self, fmt, *args): return

    # -------- response helpers --------
    def _send_json(self, code: int, obj) -> None:
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length", "0") or "0")
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except (json.JSONDecodeError, ValueError):
            return {}

    # -------- GET --------
    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path == "/":
            self._send_html(INDEX_HTML)
        elif url.path == "/log":
            q = parse_qs(url.query)
            try:
                since = int(q.get("since", ["0"])[0])
            except ValueError:
                since = 0
            lines, nxt = LOG.since(since)
            self._send_json(200, {"lines": lines, "next": nxt})
        elif url.path == "/status":
            self._send_json(200, TASK.status())
        elif url.path == "/info_results":
            self._send_json(200, INFO.snapshot())
        elif url.path == "/config":
            ip, macs = CONFIG.get()
            self._send_json(200, {"ip": ip,
                                  "macs": [_fmt_mac(m) for m in macs]})
        else:
            self.send_error(404)

    # -------- POST --------
    def do_POST(self) -> None:
        url  = urlparse(self.path)
        body = self._read_json()
        try:
            self._dispatch(url.path, body)
        except Exception as e:
            LOG.append(f"! {url.path}: {e}")
            self._send_json(400, {"error": str(e)})

    def _dispatch(self, path: str, body: dict) -> None:
        ip, macs = CONFIG.get()

        if path == "/config":
            CONFIG.set(str(body.get("ip", "")),
                       [str(s) for s in body.get("macs", [])])
            ip2, macs2 = CONFIG.get()
            LOG.append(f"[CFG] ip={ip2}  macs={len(macs2)} "
                       f"({', '.join(_fmt_mac(m) for m in macs2)})")
            self._send_json(200, {"ok": True,
                                  "ip": ip2,
                                  "macs": [_fmt_mac(m) for m in macs2]})
            return

        # --- Quick fire-and-forget actions (run on the HTTP worker) ---
        if path == "/action/trail":
            fan_trail(ip, macs,
                      int(body["total"]),   int(body["buildup"]),
                      int(body["falloff"]), int(body["black"]),
                      int(body["white"]),   int(body["speed"]),
                      reverse=int(body.get("reverse", 0)))
            self._send_json(200, {"ok": True}); return

        if path == "/action/raw":
            pat = str(body.get("pattern", "all-on"))
            val = int(body.get("value", 255))
            if   pat == "gradient": frame = frame_gradient()
            elif pat == "all-on":   frame = frame_solid(val)
            elif pat == "off":      frame = frame_solid(0)
            elif pat == "dots":     frame = frame_every_nth(10, val)
            else: raise ValueError(f"unknown pattern {pat!r}")
            fan_raw(ip, macs, frame)
            self._send_json(200, {"ok": True}); return

        if path == "/action/bright":
            fan_bright(ip, macs, int(body["target"]))
            self._send_json(200, {"ok": True}); return

        if path == "/action/info":
            # Fire-and-forget on a worker thread so the POST returns fast.
            threading.Thread(target=lambda: send_info(ip),
                             daemon=True).start()
            self._send_json(200, {"ok": True}); return

        if path == "/action/failsafe":
            fan_failsafe(ip, macs,
                         int(body["led_count"]),
                         int(body["brightness"]))
            self._send_json(200, {"ok": True}); return

        # --- Long-running, TaskManager-managed (exclusive) ---
        if path == "/action/sweep":
            ok, msg = TASK.start("sweep", task_sweep)
            self._send_json(200, {"ok": ok, "msg": msg}); return
        if path == "/action/dedup":
            ok, msg = TASK.start("dedup", task_dedup)
            self._send_json(200, {"ok": ok, "msg": msg}); return
        if path == "/action/monkey":
            dur  = float(body.get("duration", 20.0))
            rate = int(body.get("rate", 500))
            maxb = int(body.get("max_bright", 150))
            inv  = bool(body.get("invalid_only", False))
            seed = body.get("seed")
            seed = int(seed) if (seed is not None and str(seed) != "") else None
            ok, msg = TASK.start("monkey",
                                 task_monkey(dur, rate, maxb, inv, seed))
            self._send_json(200, {"ok": ok, "msg": msg}); return
        if path == "/action/reasonable":
            rate = int(body.get("rate", 500))
            seed = body.get("seed")
            seed = int(seed) if (seed is not None and str(seed) != "") else None
            ok, msg = TASK.start("reasonable", task_reasonable(rate, seed))
            self._send_json(200, {"ok": ok, "msg": msg}); return
        if path == "/action/stop":
            ok, msg = TASK.stop()
            self._send_json(200, {"ok": ok, "msg": msg}); return

        self.send_error(404)


# ======================================================================
# Embedded single-page UI
# ======================================================================
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WT32-ETH01 test client</title>
<style>
  :root {
    --bg: #1a1a1a; --fg: #e0e0e0; --muted: #888;
    --card: #222; --border: #333; --input-bg: #111;
    --accent: #2a6a9a; --accent-fg: #fff;
    --danger: #9a3a3a; --warn: #9a6a2a; --ok: #3a8a3a;
  }
  * { box-sizing: border-box; }
  body { font-family: -apple-system, system-ui, "Segoe UI", sans-serif;
         margin: 0; padding: 16px; background: var(--bg); color: var(--fg); }
  h1 { margin: 0 0 12px; font-size: 18px; font-weight: 600; }
  h2 { margin: 0 0 8px; font-size: 11px; font-weight: 600;
       text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); }
  .card { background: var(--card); border: 1px solid var(--border);
          border-radius: 6px; padding: 12px; margin-bottom: 12px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit,minmax(320px,1fr));
          gap: 12px; }
  button { background: #3a3a3a; color: var(--fg); border: 1px solid #4a4a4a;
           padding: 6px 12px; border-radius: 4px; cursor: pointer;
           font-family: inherit; font-size: 13px; margin: 2px; }
  button:hover { background: #4a4a4a; }
  button:active { background: #555; }
  button.primary { background: var(--accent); border-color: #3a7aaa; color: var(--accent-fg); }
  button.primary:hover { background: #3a7aaa; }
  button.danger  { background: var(--danger); border-color: #aa4a4a; color: #fff; }
  button.danger:hover { background: #aa4a4a; }
  button.warn    { background: var(--warn); border-color: #aa7a3a; color: #fff; }
  button.warn:hover { background: #aa7a3a; }
  input, textarea, select {
    background: var(--input-bg); color: var(--fg); border: 1px solid #444;
    padding: 5px 7px; border-radius: 4px; font-family: inherit; font-size: 13px;
  }
  input[type=number] { width: 72px; }
  input[type=range] { width: 180px; vertical-align: middle; }
  label { display: inline-block; font-size: 12px; margin: 2px 8px 2px 0; color: #ccc; }
  textarea { width: 100%; font-family: Consolas, monospace; font-size: 12px; }
  .row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
  .pill { display: inline-block; padding: 2px 10px; border-radius: 10px;
          background: #333; font-size: 11px; font-weight: 600;
          vertical-align: middle; margin-left: 8px; }
  .pill.running { background: var(--accent); }
  .pill.idle    { background: #444; color: #bbb; }
  #log { background: #080808; border: 1px solid #333; padding: 6px 8px;
         height: 360px; overflow-y: scroll; font-family: Consolas, monospace;
         font-size: 12px; line-height: 1.45; border-radius: 4px;
         white-space: pre-wrap; word-break: break-all; }
  #info-panel { background: #080808; border: 1px solid #333; padding: 6px 8px;
                max-height: 260px; overflow-y: auto; font-family: Consolas, monospace;
                font-size: 12px; border-radius: 4px; }
  #info-panel table { width: 100%; border-collapse: collapse; }
  #info-panel th, #info-panel td { text-align: left; padding: 3px 8px;
                                   border-bottom: 1px solid #222; }
  #info-panel th { color: #9bd; font-weight: 600; position: sticky; top: 0;
                   background: #0c0c0c; }
  #info-panel tr:hover td { background: #131313; }
  #info-panel .empty { color: var(--muted); font-style: italic; padding: 6px 4px; }
  .info-meta { color: var(--muted); font-size: 11px; margin-bottom: 6px; }
  #log .line { }
  .log-head { display:flex; justify-content:space-between; align-items:center;
              margin-bottom: 6px; }
  .hint { font-size: 11px; color: var(--muted); margin-top: 4px; }
  .sep  { border-top: 1px dashed #333; margin: 8px 0; }
</style>
</head>
<body>

<h1>TrombaTera – Hrzanska pasaz – WT32-ETH01 APA102 test client <span class="pill idle" id="status">idle</span></h1>

<div class="card">
  <h2>Device</h2>
  <div class="row">
    <label>IP: <input id="ip" value="10.0.1.94" size="18"></label>
    <label style="margin-left:16px">MACs (one per line):</label>
  </div>
  <textarea id="macs" rows="3" placeholder="D4:E9:F4:A2:49:0F&#10;... one more per line"></textarea>
  <div class="row" style="margin-top:6px">
    <button class="primary" onclick="saveConfig()">Apply</button>
    <span class="hint" id="cfgHint">every packet is sent once per MAC in this list</span>
  </div>
</div>

<div class="grid">

  <div class="card">
    <h2>Trail (port 1000)</h2>
    <div class="row">
      <button class="primary" onclick="trailPreset('day')">Day pulse</button>
      <button onclick="trailPreset('night')">Night pulse</button>
      <button onclick="trailPreset('short')">Short fast</button>
      <button onclick="trailPreset('long')">Long slow</button>
      <button onclick="trailPreset('xl')">XL (&gt;255)</button>
    </div>
    <div class="sep"></div>
    <div class="row">
      <label>total <input id="t_total" type="number" value="80" min="1" max="4608"></label>
      <label>buildup <input id="t_bu" type="number" value="15" min="0" max="255"></label>
      <label>falloff <input id="t_fo" type="number" value="15" min="0" max="255"></label>
    </div>
    <div class="row">
      <label>black <input id="t_bk" type="number" value="0" min="0" max="255"></label>
      <label>white <input id="t_wh" type="number" value="255" min="0" max="255"></label>
      <label>speed <input id="t_sp" type="number" value="16" min="0" max="255"></label>
      <label>reverse
        <select id="t_rev">
          <option value="0" selected>0</option>
          <option value="1">1</option>
        </select>
      </label>
      <button class="primary" onclick="sendTrailForm()">Send custom</button>
    </div>
  </div>

  <div class="card">
    <h2>Raw pixel frame (port 1002)</h2>
    <button onclick="sendRaw('gradient')">Gradient 0→255</button>
    <button onclick="sendRaw('all-on')">All on (255)</button>
    <button onclick="sendRaw('off')">All off</button>
    <button onclick="sendRaw('dots')">Every 10th pixel</button>
    <div class="hint">Overrides trail/idle until the next 1000-port trigger.</div>
  </div>

  <div class="card">
    <h2>Brightness (port 1003)</h2>
    <div class="row">
      <input id="b_slider" type="range" min="0" max="765" value="384"
             oninput="document.getElementById('b_val').textContent=this.value">
      <span id="b_val">384</span> / 765
      <button class="primary" onclick="sendBright(brightSlider())">Send</button>
    </div>
    <div class="sep"></div>
    <button onclick="sendBright(0)">Set 0 (off)</button>
    <button onclick="sendBright(384)">Set 384 (50%)</button>
    <button onclick="sendBright(765)">Set 765 (max)</button>
    <button onclick="post('/action/sweep')">Sweep 0→765→0</button>
  </div>

  <div class="card">
    <h2>Discovery / dedup</h2>
    <button class="primary" onclick="post('/action/info')">Query info</button>
    <button onclick="post('/action/dedup')">Dedup test (3× same trail)</button>
    <div class="hint">Info replies arrive on UDP 2001 within ~2 s.</div>
  </div>

  <div class="card">
    <h2>Failsafe (port 1004) — link-down fallback</h2>
    <div class="hint" style="margin-bottom:6px">
      Persisted in NVS on each device. Only takes effect when the Ethernet
      link is down — sending here does NOT change what the strip is showing
      right now. Use Query info to read back stored values.
    </div>
    <div class="row">
      <label>led_count <input id="fs_count" type="number" value="3" min="0" max="288"></label>
      <label>brightness <input id="fs_bright" type="number" value="8" min="0" max="255"></label>
      <button class="primary" onclick="sendFailsafe()">Store</button>
    </div>
    <div class="sep"></div>
    <div class="row">
      <button onclick="failsafePreset(0,0)">Off (dark on link loss)</button>
      <button onclick="failsafePreset(3,8)">3 LEDs / dim (segment ID)</button>
      <button onclick="failsafePreset(288,128)">All / 50%</button>
      <button class="warn" onclick="failsafePreset(288,255)">All / max</button>
    </div>
  </div>

</div>

<div class="card">
  <h2>Stress / fuzz</h2>
  <div class="row">
    <button onclick="startMonkey(150,false)">Crazy monkey (safe cap, 20s)</button>
    <button class="danger" onclick="startMonkey(255,false)">Crazy monkey (FULL, 20s) — brownout risk!</button>
    <button onclick="startMonkey(150,true)">Crazy monkey (invalid-only, 20s)</button>
    <button onclick="startReasonable()">Reasonable monkey (until stop)</button>
    <button class="warn" onclick="post('/action/stop')">Stop task</button>
  </div>
  <div class="hint">
    Monkey: random mix of well-formed and malformed packets targeted at random
    configured MACs. Reasonable: 1000 wrong-MAC trails + 1 valid trail (fanout
    to every configured MAC) + 1 info query per cycle, runs until stopped.
  </div>
</div>

<div class="card">
  <div class="log-head">
    <h2 style="margin:0">Info responses <span class="pill idle" id="infoPill">idle</span></h2>
    <div>
      <button onclick="post('/action/info')">Refresh</button>
    </div>
  </div>
  <div class="info-meta" id="infoMeta">No query sent yet.</div>
  <div id="info-panel"><div class="empty">Click "Query info" or "Refresh" to enumerate devices.</div></div>
</div>

<div class="card">
  <div class="log-head">
    <h2 style="margin:0">Log</h2>
    <div>
      <label><input id="autoscroll" type="checkbox" checked> auto-scroll</label>
      <button onclick="clearLog()">Clear</button>
    </div>
  </div>
  <div id="log"></div>
</div>

<script>
"use strict";
let logCursor = 0;

async function post(url, body) {
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    });
    const txt = await res.text();
    let obj = null;
    try { obj = JSON.parse(txt); } catch (_) {}
    if (!res.ok) local("! HTTP " + res.status + " on " + url +
                       (obj && obj.error ? " — " + obj.error : ""));
    return obj;
  } catch (e) {
    local("! network: " + e);
    return null;
  }
}

function local(line) {
  const el  = document.getElementById("log");
  const div = document.createElement("div");
  div.className = "line"; div.textContent = line;
  el.appendChild(div); maybeScroll();
}

function maybeScroll() {
  if (document.getElementById("autoscroll").checked) {
    const el = document.getElementById("log");
    el.scrollTop = el.scrollHeight;
  }
}

function clearLog() {
  document.getElementById("log").innerHTML = "";
}

async function pollLog() {
  try {
    const res = await fetch("/log?since=" + logCursor);
    const obj = await res.json();
    for (const line of obj.lines) {
      const div = document.createElement("div");
      div.className = "line"; div.textContent = line;
      document.getElementById("log").appendChild(div);
    }
    if (obj.lines.length > 0) maybeScroll();
    logCursor = obj.next;
  } catch (_) {}
}

async function pollStatus() {
  try {
    const res  = await fetch("/status");
    const obj  = await res.json();
    const pill = document.getElementById("status");
    if (obj.running) {
      pill.className   = "pill running";
      pill.textContent = obj.name + " · " + obj.elapsed.toFixed(1) + "s";
    } else {
      pill.className   = "pill idle";
      pill.textContent = "idle";
    }
  } catch (_) {}
}

function saveConfig() {
  const ip   = document.getElementById("ip").value.trim();
  const macs = document.getElementById("macs").value
               .split("\n").map(s => s.trim()).filter(s => s.length > 0);
  post("/config", { ip: ip, macs: macs });
}

function trailPreset(kind) {
  // total field is uint16 LE on the wire. "xl" exercises a trail longer
  // than a single 288-px strip — the kind used for multi-strip continuity
  // where each board renders 4 strips' worth of trail through its own
  // 288-px window. The legacy presets stay in the <=255 range so older
  // logs / captures are still directly comparable.
  const p = { day:   [80,   15, 15, 0,   255, 16, 0],
              night: [80,   15, 15, 255, 0,   16, 0],
              short: [30,   5,  5,  0,   255, 19, 0],
              long:  [150,  20, 20, 0,   255, 16, 0],
              xl:    [1152, 60, 60, 0,   255, 16, 0] }[kind];
  post("/action/trail", {
    total: p[0], buildup: p[1], falloff: p[2],
    black: p[3], white:   p[4], speed:   p[5], reverse: p[6]
  });
}

function sendTrailForm() {
  post("/action/trail", {
    total:   +document.getElementById("t_total").value,
    buildup: +document.getElementById("t_bu").value,
    falloff: +document.getElementById("t_fo").value,
    black:   +document.getElementById("t_bk").value,
    white:   +document.getElementById("t_wh").value,
    speed:   +document.getElementById("t_sp").value,
    reverse: +document.getElementById("t_rev").value
  });
}

function sendRaw(pattern) { post("/action/raw", { pattern: pattern }); }
function sendBright(v)    { post("/action/bright", { target: +v }); }
function brightSlider()   { return document.getElementById("b_slider").value; }

function sendFailsafe() {
  post("/action/failsafe", {
    led_count:  +document.getElementById("fs_count").value,
    brightness: +document.getElementById("fs_bright").value
  });
}
function failsafePreset(c, b) {
  document.getElementById("fs_count").value  = c;
  document.getElementById("fs_bright").value = b;
  post("/action/failsafe", { led_count: c, brightness: b });
}

function startMonkey(maxBright, invalidOnly) {
  post("/action/monkey", {
    duration: 20, rate: 500,
    max_bright: maxBright, invalid_only: invalidOnly
  });
}

function startReasonable() {
  post("/action/reasonable", { rate: 500 });
}

// Load initial config from server on page load.
fetch("/config").then(r => r.json()).then(obj => {
  document.getElementById("ip").value   = obj.ip;
  document.getElementById("macs").value = obj.macs.join("\n");
}).catch(() => {});

function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({
    "&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"
  }[c]));
}

let lastInfoSeq = -1;
let lastInfoItemCount = -1;
async function pollInfo() {
  try {
    const res = await fetch("/info_results");
    const obj = await res.json();

    const pill = document.getElementById("infoPill");
    if (obj.state === "polling") {
      pill.className = "pill running";
      pill.textContent = "polling " + obj.elapsed.toFixed(1) + "s";
    } else if (obj.state === "done") {
      pill.className = "pill idle";
      pill.textContent = obj.items.length + " reply(s)";
    } else {
      pill.className = "pill idle";
      pill.textContent = "idle";
    }

    // Re-render only when the snapshot changes.
    if (obj.seq === lastInfoSeq && obj.items.length === lastInfoItemCount
        && obj.state !== "polling") return;
    lastInfoSeq = obj.seq;
    lastInfoItemCount = obj.items.length;

    const meta = document.getElementById("infoMeta");
    if (obj.seq === 0) {
      meta.textContent = "No query sent yet.";
    } else {
      meta.textContent = "query → " + obj.query + " · "
                       + obj.state + " · " + obj.elapsed.toFixed(1) + "s";
    }

    const panel = document.getElementById("info-panel");
    if (!obj.items.length) {
      panel.innerHTML = '<div class="empty">'
        + (obj.state === "polling" ? "Waiting for replies…" : "No replies received.")
        + '</div>';
      return;
    }
    const rows = obj.items.map(it => {
      if (it.parsed) {
        const p = it.parsed;
        // Failsafe shown as "<count>@<brightness>" so "0@0" reads as off.
        const fs = (p.failsafe_leds ?? "?") + "@"
                 + (p.failsafe_brightness ?? "?");
        const link = (p.link_up === undefined) ? "?"
                   : (p.link_up ? "up" : "DOWN");
        return "<tr>"
          + "<td>" + esc(it.src_ip) + "</td>"
          + "<td>" + esc(p.mac ?? "?") + "</td>"
          + "<td>" + esc(p.ip ?? "?") + "</td>"
          + "<td>" + esc(p.sketch_version ?? "?") + "</td>"
          + "<td>" + esc(p.num_leds ?? "?") + "</td>"
          + "<td>" + esc(p.fps ?? "?") + "</td>"
          + "<td>" + esc((p.brightness ?? "?") + " → " + (p.brightness_target ?? "?")) + "</td>"
          + "<td>" + esc(link) + "</td>"
          + "<td>" + esc(fs) + "</td>"
          + "<td>" + esc(p.free_heap ?? "?") + "</td>"
          + "<td>" + esc(p.uptime_ms ?? "?") + "</td>"
          + "<td>" + esc(it.rx_ts) + "</td>"
          + "</tr>";
      }
      return '<tr><td>' + esc(it.src_ip)
           + '</td><td colspan="10"><span style="color:#c77">non-JSON: '
           + esc(it.raw_hex || "") + '</span></td><td>' + esc(it.rx_ts) + '</td></tr>';
    }).join("");
    panel.innerHTML = '<table>'
      + '<thead><tr>'
      + '<th>src</th><th>mac</th><th>ip</th><th>ver</th>'
      + '<th>leds</th><th>fps</th><th>bright</th>'
      + '<th>link</th><th>fsafe</th>'
      + '<th>heap</th><th>uptime ms</th><th>rx</th>'
      + '</tr></thead><tbody>' + rows + '</tbody></table>';
  } catch (_) {}
}

setInterval(pollLog,    500);
setInterval(pollStatus, 1000);
setInterval(pollInfo,   500);
pollLog(); pollStatus(); pollInfo();
</script>
</body>
</html>
"""


# ======================================================================
# Entry point
# ======================================================================
def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description="Web-based test client for the WT32-ETH01 trail controller.")
    ap.add_argument("--host",       default="127.0.0.1",
                    help="bind address (default 127.0.0.1; use 0.0.0.0 to expose)")
    ap.add_argument("--port",       type=int, default=8080,
                    help="TCP port for the web UI (default 8080)")
    ap.add_argument("--no-browser", action="store_true",
                    help="don't auto-open the default browser")
    args = ap.parse_args(argv)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"[SERVE] listening on {url}  (Ctrl+C to stop)")
    LOG.append(f"server ready on {url}")

    if not args.no_browser:
        # Open the UI after the server is actually accepting connections.
        t = threading.Timer(0.4, lambda: _safe_open(url))
        t.daemon = True
        t.start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[SERVE] shutting down.")
    finally:
        server.server_close()
    return 0


def _safe_open(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception as e:
        print(f"[SERVE] could not auto-open browser: {e}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
