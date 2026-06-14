"""
WT32-ETH01 APA102 trail controller — test / debug client.

Target platform : Windows 10, Python 3.12 (stdlib only — no pip needed).
Target device   : 10.0.1.94, MAC D4:E9:F4:A2:49:0F.

Usage
-----
Interactive menu:
    py -3 test_client.py

One-shot CLI:
    py -3 test_client.py info
    py -3 test_client.py trail --total 80 --buildup 15 --falloff 15 \
                               --black 0 --white 255 --speed 16 --reverse 0
    py -3 test_client.py night                   # shorthand: inverted trail
    py -3 test_client.py trail --reverse 1       # enter from pixel 0 instead
    py -3 test_client.py raw gradient
    py -3 test_client.py raw all-on
    py -3 test_client.py raw off
    py -3 test_client.py bright 384
    py -3 test_client.py failsafe 3 8     # link-down fallback: 3 LEDs @ 8 (NVS)
    py -3 test_client.py sweep            # brightness 0 -> 765 -> 0
    py -3 test_client.py dedup            # send 3 identical trails in 10 ms
    py -3 test_client.py monkey                  # 20 s chaos/fuzz on all ports
    py -3 test_client.py monkey --invalid-only   # rejection paths only, no strip changes
    py -3 test_client.py reasonable              # endless "busy LAN" simulation (Ctrl+C)

Protocol (big picture)
----------------------
All packets are prefixed with the device MAC (6 bytes, binary). Port 1001
ignores the MAC so discovery still works from hosts that don't yet know it.
The device's info reply is broadcast to UDP 2001 (UDP_PORT_INFO + 1000)
to avoid a chain reaction between multiple devices on the same subnet.
"""

from __future__ import annotations

import argparse
import json
import random
import socket
import struct
import sys
import time
from typing import Iterable


# ----------------------------------------------------------------------
# Device / protocol constants — mirrors config.h on the firmware side
# ----------------------------------------------------------------------
DEVICE_IP   = "10.0.1.94"
DEVICE_MAC  = bytes.fromhex("D4E9F4A2490F")   # 6 bytes, no separators

PORT_TRAIL       = 1000
PORT_INFO        = 1001
PORT_RAW         = 1002
PORT_BRIGHT      = 1003
PORT_FAILSAFE    = 1004         # link-down fallback config (NVS-persisted)
PORT_INFO_REPLY  = 2001         # device broadcasts its discovery JSON here

NUM_LEDS         = 288
MAX_BRIGHTNESS   = 765

# Firmware cap for trail length (mirror of MAX_TRAIL_LENGTH in config.h).
# The LUT on the device is sized as 2*NUM_LEDS + MAX_TRAIL_LENGTH, so any
# value above this will be rejected by parseTrailPacket on the board.
MAX_TRAIL_LENGTH = 16 * NUM_LEDS   # 4608 px on a 288-px strip


def _fmt_mac(mac: bytes) -> str:
    return ":".join(f"{b:02X}" for b in mac)


# ----------------------------------------------------------------------
# Low-level senders — one UDP socket per call, fire-and-forget
# ----------------------------------------------------------------------
def _udp_send(payload: bytes, port: int, ip: str = DEVICE_IP) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.sendto(payload, (ip, port))


def send_trail(total: int, buildup: int, falloff: int,
               black: int, white: int, speed: int,
               reverse: int = 0) -> None:
    """
    Port 1000 — 8-byte trail packet after the MAC prefix.

    Wire layout (after the 6-byte MAC prefix):
        [0..1] total   uint16 little-endian   (trails longer than 255 px)
        [2]    buildup uint8
        [3]    falloff uint8
        [4]    black   uint8
        [5]    white   uint8
        [6]    speed   uint8  (pacing-curve index, see firmware)
        [7]    reverse uint8  (0 = default, non-zero = flip direction)

    `reverse` flips the playback direction at runtime: 0 = default
    (head enters at pixel NUM_LEDS-1), non-zero = flipped (head enters
    at pixel 0). Use this when a strip is physically rotated 180°
    on the installation and you don't want to reflash firmware.
    """
    if not 0 <= total <= 0xFFFF:
        raise ValueError(f"total={total} out of uint16 range")
    if total > MAX_TRAIL_LENGTH:
        raise ValueError(f"total={total} exceeds firmware MAX_TRAIL_LENGTH "
                         f"({MAX_TRAIL_LENGTH}); widen MAX_TRAIL_LENGTH in "
                         f"config.h and reflash if you really need this.")
    for name, v in dict(buildup=buildup, falloff=falloff,
                        black=black, white=white, speed=speed,
                        reverse=reverse).items():
        if not 0 <= v <= 255:
            raise ValueError(f"{name}={v} out of uint8 range")
    # speed is a pacing-curve index in firmware (0..15 slow half, ≥15 fast
    # half) — 0 is the slowest legal value, not an error.
    if buildup + falloff > total:
        raise ValueError("buildup + falloff must be <= total")

    payload = (DEVICE_MAC
               + struct.pack("<H", total)
               + bytes([buildup, falloff, black, white, speed, reverse]))
    assert len(payload) == 14
    _udp_send(payload, PORT_TRAIL)
    print(f"[TRAIL]  total={total:4d} buildup={buildup:3d} falloff={falloff:3d} "
          f"black={black:3d} white={white:3d} speed={speed} reverse={reverse}")


def send_raw(frame: bytes) -> None:
    """Port 1002 — 3*NUM_LEDS bytes of per-pixel R,G,B after the MAC prefix."""
    if len(frame) != NUM_LEDS * 3:
        raise ValueError(f"raw frame must be {NUM_LEDS * 3} bytes, got {len(frame)}")
    payload = DEVICE_MAC + frame
    _udp_send(payload, PORT_RAW)
    print(f"[RAW]    {len(payload)} bytes sent")


def send_brightness(target: int) -> None:
    """Port 1003 — uint16 LE global brightness target 0..765."""
    target = max(0, min(MAX_BRIGHTNESS, int(target)))
    payload = DEVICE_MAC + struct.pack("<H", target)
    assert len(payload) == 8
    _udp_send(payload, PORT_BRIGHT)
    print(f"[BRIGHT] target={target}")


def send_failsafe(led_count: int, brightness: int) -> None:
    """
    Port 1004 — link-down failsafe config. Body after the MAC prefix:
        [0..1] led_count  uint16 little-endian (capped to NUM_LEDS by firmware)
        [2]    brightness uint8

    The firmware PERSISTS this to NVS and only paints it while the Ethernet
    link is DOWN — it never changes the live strip on receipt. Defaults after
    a clean flash are 0 / 0 (strip stays dark on link loss).
    """
    if not 0 <= led_count <= 0xFFFF:
        raise ValueError(f"led_count={led_count} out of uint16 range")
    if not 0 <= brightness <= 255:
        raise ValueError(f"brightness={brightness} out of uint8 range")
    payload = DEVICE_MAC + struct.pack("<HB", led_count, brightness)
    assert len(payload) == 9
    _udp_send(payload, PORT_FAILSAFE)
    print(f"[FAILSAFE] led_count={led_count} brightness={brightness} "
          f"(NVS write only; applied only while link is down)")


def query_info(timeout: float = 2.0, ip: str = DEVICE_IP) -> list[dict]:
    """
    Fire a discovery packet at port 1001 and listen for JSON replies on the
    broadcast reply port (2001). Returns all parsed replies received before
    the timeout elapses (can be >1 if multiple devices are online).
    """
    replies: list[dict] = []

    # Bind the reply listener BEFORE sending so we don't miss a fast device.
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        rx.bind(("0.0.0.0", PORT_INFO_REPLY))
    except OSError as e:
        print(f"[INFO]   ! could not bind UDP :{PORT_INFO_REPLY} ({e})")
        print(f"[INFO]   Close other listeners on that port and retry.")
        rx.close()
        return replies

    try:
        _udp_send(b"ping", PORT_INFO, ip=ip)
        print(f"[INFO]   query sent to {ip}:{PORT_INFO}; "
              f"listening on :{PORT_INFO_REPLY} for {timeout:.1f}s")

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            rx.settimeout(remaining)
            try:
                data, addr = rx.recvfrom(2048)
            except socket.timeout:
                break
            print(f"[INFO]   reply from {addr[0]}:{addr[1]} ({len(data)} B)")
            try:
                parsed = json.loads(data)
                print(json.dumps(parsed, indent=2))
                replies.append(parsed)
            except json.JSONDecodeError:
                print(f"         non-JSON payload: {data!r}")
    finally:
        rx.close()

    if not replies:
        print("[INFO]   ! no reply (check device IP, firewall, or LAN segment)")
    return replies


# ----------------------------------------------------------------------
# Pre-baked raw frames
# ----------------------------------------------------------------------
def frame_gradient() -> bytes:
    out = bytearray(NUM_LEDS * 3)
    for i in range(NUM_LEDS):
        v = round(i * 255 / (NUM_LEDS - 1))
        out[i * 3 + 0] = v
        out[i * 3 + 1] = v
        out[i * 3 + 2] = v
    return bytes(out)


def frame_solid(value: int) -> bytes:
    v = max(0, min(255, int(value)))
    return bytes([v]) * (NUM_LEDS * 3)


def frame_every_nth_on(n: int = 10, value: int = 255) -> bytes:
    out = bytearray(NUM_LEDS * 3)
    v = max(0, min(255, int(value)))
    for i in range(0, NUM_LEDS, n):
        out[i * 3 + 0] = v
        out[i * 3 + 1] = v
        out[i * 3 + 2] = v
    return bytes(out)


# ----------------------------------------------------------------------
# Test sequences
# ----------------------------------------------------------------------
def seq_brightness_sweep(step: int = 25, dwell_s: float = 0.03) -> None:
    print("[SEQ]    brightness sweep 0 -> 765 -> 0")
    for v in list(range(0, MAX_BRIGHTNESS + 1, step)) + \
             list(range(MAX_BRIGHTNESS, -1, -step)):
        send_brightness(v)
        time.sleep(dwell_s)


def seq_dedup_test() -> None:
    """Send 3 identical trails in <50 ms — device should accept only the first."""
    print("[SEQ]    dedup test — 3 identical trails in ~10 ms")
    for _ in range(3):
        send_trail(60, 10, 10, 0, 255, 2, reverse=0)
        time.sleep(0.005)
    print("         Check serial log: only one 'trigger' should have fired.")


# ----------------------------------------------------------------------
# Crazy-monkey fuzz / chaos mode
# ----------------------------------------------------------------------
# Each packet is drawn from one of these categories. Weight sum controls
# the "mostly-garbage" ratio: ~18% are well-formed packets that the device
# should actually act on, ~82% exercise the rejection paths (MAC filter,
# length check, field validator, unknown port content).
_MONKEY_CATEGORIES: list[tuple[str, int]] = [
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


def _rand_mac(rng: random.Random) -> bytes:
    return bytes(rng.randint(0, 255) for _ in range(6))


def _rand_bytes(rng: random.Random, n: int) -> bytes:
    # Uses rng.randbytes (3.9+) via token_bytes-style fallback for old pythons.
    try:
        return rng.randbytes(n)
    except AttributeError:   # <3.9
        return bytes(rng.randint(0, 255) for _ in range(n))


def _udp_send_silent(sock: socket.socket, payload: bytes, port: int,
                     ip: str = DEVICE_IP) -> bool:
    """Fire-and-forget UDP send on a reused socket; swallows OS errors."""
    try:
        sock.sendto(payload, (ip, port))
        return True
    except OSError:
        return False


def seq_monkey(duration_s: float = 20.0,
               rate_pps: int = 500,
               max_bright: int = 150,
               seed: int | None = None,
               invalid_only: bool = False) -> None:
    """
    Chaos / fuzz test. For `duration_s` seconds, blast a mix of valid and
    invalid UDP packets at all four firmware ports.

    Safety:
        `max_bright` caps the brightness of packets in the *valid* categories.
        Default 150 (per-channel) / 200 (global) avoids triggering brownouts
        on an under-decoupled rig. Raise to 255 for a full-chaos run once you
        trust the power wiring.

        `invalid_only=True` skips every `valid_*` category entirely — the
        firmware will reject 100% of traffic at the MAC filter, length check,
        or field validator, so the render buffer is never mutated and no
        high-current frame can be latched. Use this to exercise rejection
        paths without any brownout risk.

    After the burst, a discovery query verifies the device survived.
    """
    rng = random.Random(seed)
    cats_all = _MONKEY_CATEGORIES
    if invalid_only:
        cats_all = [(c, w) for c, w in cats_all if not c.startswith("valid_")]
    cats    = [c for c, _ in cats_all]
    weights = [w for _, w in cats_all]
    counts  = {c: 0 for c in cats}
    errors  = 0

    # Reuse one socket for the whole burst — new socket per packet would
    # dominate wall-clock at 500 pps on Windows.
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    # Larger send buffer so burst traffic isn't self-throttled by the OS.
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
    except OSError:
        pass

    safe_bright_ch  = max(0, min(255, int(max_bright)))
    safe_bright_tot = max(0, min(MAX_BRIGHTNESS, safe_bright_ch * 3))

    mode_label = "INVALID-ONLY" if invalid_only else "mixed"
    print(f"[MONKEY] target {DEVICE_IP}  duration={duration_s:.0f}s  "
          f"rate={rate_pps} pps (target)  mode={mode_label}")
    if invalid_only:
        print("[MONKEY] valid_* categories disabled — strip state will not change.")
    else:
        print(f"[MONKEY] valid-packet cap: per-channel={safe_bright_ch}  "
              f"global={safe_bright_tot}")
    valid_w = sum(w for c, w in cats_all if c.startswith("valid_"))
    print(f"[MONKEY] seed={seed}  categories={len(cats)}  "
          f"valid-share={valid_w}/{sum(weights)}")

    interval = 1.0 / max(1, rate_pps)
    start    = time.monotonic()
    next_go  = start
    next_log = start + 2.0
    try:
        while True:
            now = time.monotonic()
            if now - start >= duration_s:
                break
            # Pace the sends; sleep absorbs any slack, no busy-wait.
            if now < next_go:
                time.sleep(next_go - now)
            next_go += interval

            cat = rng.choices(cats, weights=weights, k=1)[0]
            ok  = True

            if cat == "valid_trail":
                # total is uint16 LE — exercise short trails, on-strip trails,
                # and long multi-strip trails up to the firmware cap.
                total = rng.randint(2, MAX_TRAIL_LENGTH)
                bu    = rng.randint(0, min(255, total // 2))
                fo    = rng.randint(0, min(255, total - bu))
                blk   = rng.randint(0, safe_bright_ch)
                wht   = rng.randint(0, safe_bright_ch)
                sp    = rng.randint(0, 20)
                rev   = rng.randint(0, 1)
                pkt = (DEVICE_MAC + struct.pack("<H", total)
                       + bytes([bu, fo, blk, wht, sp, rev]))
                ok = _udp_send_silent(sock, pkt, PORT_TRAIL)

            elif cat == "valid_bright":
                tgt = rng.randint(0, safe_bright_tot)
                pkt = DEVICE_MAC + struct.pack("<H", tgt)
                ok = _udp_send_silent(sock, pkt, PORT_BRIGHT)

            elif cat == "valid_raw":
                cap = max(1, safe_bright_ch)
                body = bytes(rng.randint(0, cap) for _ in range(NUM_LEDS * 3))
                ok = _udp_send_silent(sock, DEVICE_MAC + body, PORT_RAW)

            elif cat == "valid_info_query":
                ok = _udp_send_silent(sock, b"ping", PORT_INFO)

            elif cat == "wrong_mac_trail":
                pkt = (_rand_mac(rng) + struct.pack("<H", 80)
                       + bytes([10, 10, 0, safe_bright_ch, 16,
                                rng.randint(0, 1)]))
                ok = _udp_send_silent(sock, pkt, PORT_TRAIL)

            elif cat == "wrong_mac_bright":
                pkt = _rand_mac(rng) + struct.pack("<H",
                                                   rng.randint(0, MAX_BRIGHTNESS))
                ok = _udp_send_silent(sock, pkt, PORT_BRIGHT)

            elif cat == "wrong_mac_raw":
                pkt = _rand_mac(rng) + _rand_bytes(rng, NUM_LEDS * 3)
                ok = _udp_send_silent(sock, pkt, PORT_RAW)

            elif cat == "trail_bad_len":
                # Correct MAC but wrong trail-body length (expected: 8 B).
                n = rng.choice([0, 1, 2, 5, 6, 7, 9, 11, 12, 20, 100, 500])
                pkt = DEVICE_MAC + _rand_bytes(rng, n)
                ok = _udp_send_silent(sock, pkt, PORT_TRAIL)

            elif cat == "trail_bad_fields":
                # Correct length (8 B), values the parser must reject.
                # The reverse byte is never itself invalid — any uint8 is legal.
                # speed has no invalid value now (0..255 all legal pacing-curve
                # indices). Rejection paths are buildup+falloff>total and
                # total > MAX_TRAIL_LENGTH.
                choice = rng.randint(0, 2)
                if choice == 0:
                    # bu+fo > total (both in-range for uint8)
                    body = struct.pack("<H", 20) + bytes([50, 50, 0, 255, 16, 0])
                elif choice == 1:
                    # bu+fo > total (extreme buildup/falloff)
                    body = struct.pack("<H", 10) + bytes([200, 200, 0, 255, 0, 0])
                else:
                    # total > MAX_TRAIL_LENGTH — firmware hard cap.
                    body = struct.pack("<H", MAX_TRAIL_LENGTH + 1) + bytes([0, 0, 0, 255, 16, 0])
                ok = _udp_send_silent(sock, DEVICE_MAC + body, PORT_TRAIL)

            elif cat == "bright_bad_len":
                n = rng.choice([0, 1, 3, 4, 10, 100])
                pkt = DEVICE_MAC + _rand_bytes(rng, n)
                ok = _udp_send_silent(sock, pkt, PORT_BRIGHT)

            elif cat == "raw_bad_len":
                # Anything except exactly NUM_LEDS*3 = 864.
                n = rng.choice([0, 100, 500, 863, 865, 1000, 2000])
                pkt = DEVICE_MAC + _rand_bytes(rng, n)
                ok = _udp_send_silent(sock, pkt, PORT_RAW)

            elif cat == "garbage_random_port":
                port = rng.choice([PORT_TRAIL, PORT_INFO, PORT_RAW, PORT_BRIGHT])
                n = rng.randint(0, 300)
                ok = _udp_send_silent(sock, _rand_bytes(rng, n), port)

            elif cat == "oversize":
                port = rng.choice([PORT_TRAIL, PORT_INFO, PORT_RAW, PORT_BRIGHT])
                n = rng.randint(1500, 4000)
                ok = _udp_send_silent(sock, _rand_bytes(rng, n), port)

            elif cat == "info_weird":
                weird = rng.choice([
                    b"",
                    b"GET / HTTP/1.0\r\n\r\n",
                    b'{"hello":"world"}',
                    _rand_bytes(rng, rng.randint(1, 200)),
                    b"\xff" * 64,
                    b"ping\n" * 10,
                ])
                ok = _udp_send_silent(sock, weird, PORT_INFO)

            counts[cat] += 1
            if not ok:
                errors += 1

            if now >= next_log:
                elapsed = now - start
                total   = sum(counts.values())
                pps     = total / max(0.001, elapsed)
                print(f"[MONKEY] t={elapsed:5.1f}s  sent={total:6d}  "
                      f"actual={pps:4.0f} pps  errors={errors}")
                next_log = now + 2.0
    except KeyboardInterrupt:
        print("\n[MONKEY] interrupted.")
    finally:
        sock.close()

    elapsed    = time.monotonic() - start
    total_sent = sum(counts.values())
    print(f"\n[MONKEY] done. {total_sent} packets in {elapsed:.1f}s "
          f"({total_sent / max(0.001, elapsed):.0f} pps avg), {errors} send errors.")
    print("[MONKEY] breakdown:")
    for cat in cats:
        print(f"   {cat:22s} {counts[cat]:5d}")

    # Health check — is the device still alive and talking?
    print("\n[MONKEY] health check: waiting 0.5 s, then querying info...")
    time.sleep(0.5)
    replies = query_info(timeout=2.0)
    if replies:
        print("[MONKEY] OK — device survived and responded.")
    else:
        print("[MONKEY] ! no info reply — check serial log / power / reboot state.")


# ----------------------------------------------------------------------
# Reasonable monkey — realistic busy-LAN simulation
# ----------------------------------------------------------------------
# Models the expected production environment: the device sits on a LAN with
# ~1000 peer controllers, every one of which is firing trail packets at its
# own address. Each packet hits our port 1000 but with the wrong MAC, so the
# firmware's MAC filter must reject them. Once in a while our own MAC shows
# up, and a discovery master occasionally probes the bus.
#
# Cycle composition: 1000 wrong-MAC trails + 1 valid-MAC trail (3 px) + 1
# info query, shuffled so traffic isn't perfectly periodic. Runs until Ctrl+C.
def seq_reasonable(rate_pps: int = 500, seed: int | None = None) -> None:
    """
    Busy-LAN realistic load. Each cycle of 1002 packets = 1000 wrong-MAC
    trails (other devices' traffic that our MAC filter must drop) + 1 valid
    3-pixel trail to our MAC + 1 discovery ping. Shuffled per cycle. Runs
    until KeyboardInterrupt.

    Exercises the common steady-state path: the filter + dedup must absorb
    ~100% of traffic cheaply while still never missing the rare legit packet.
    Nothing here is hostile, so no brownout risk.
    """
    rng = random.Random(seed)
    counts = {"wrong_mac_trail": 0, "valid_trail": 0, "info": 0}
    cycles = 0

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
    except OSError:
        pass

    # The one "real" trail: 12 px total, 5-px buildup, 5-px falloff, plateau 2,
    # black 0, white 255, speed 16 (= 2 px/frame on the fast-half curve → ~0.8 s
    # to traverse a 288-LED strip at 360 fps). reverse=1 for the deterministic
    # check. Wire layout: MAC + uint16_LE(total) + 6 × uint8.
    valid_trail_pkt = (DEVICE_MAC + struct.pack("<H", 12)
                       + bytes([5, 5, 0, 255, 16, 1]))

    interval = 1.0 / max(1, rate_pps)
    start    = time.monotonic()
    next_go  = start
    next_log = start + 2.0

    # Rate at 500 pps puts one cycle at ~2 s → one "real" trail every ~2 s.
    # That overlaps trail playback (~5 s), which is on purpose — the firmware
    # must correctly ignore re-triggers while a trail is active.
    print(f"[REASONABLE] target {DEVICE_IP}  rate={rate_pps} pps")
    print(f"[REASONABLE] cycle: 1000 wrong-MAC trails + 1 valid 3-px trail "
          f"+ 1 info query")
    print(f"[REASONABLE] Ctrl+C to stop.\n")

    try:
        while True:
            # One cycle worth of categories, shuffled so the real packets
            # don't always land at the same relative phase.
            order = (["wrong_mac_trail"] * 1000) + ["valid_trail", "info"]
            rng.shuffle(order)

            for cat in order:
                now = time.monotonic()
                if now < next_go:
                    time.sleep(next_go - now)
                next_go += interval

                if cat == "wrong_mac_trail":
                    # A distinct-looking trail body for each peer device.
                    # total is uint16 LE — cover the full legal range so the
                    # wire traffic mirrors real multi-strip trail packets even
                    # while dropped on MAC mismatch.
                    total = rng.randint(20, MAX_TRAIL_LENGTH)
                    bu    = rng.randint(0, min(255, total // 3))
                    fo    = rng.randint(0, min(255, total // 3))
                    wht   = rng.randint(128, 255)
                    blk   = rng.randint(0, 64)
                    sp    = rng.randint(0, 20)
                    rev   = rng.randint(0, 1)
                    mac   = bytes(rng.randint(0, 255) for _ in range(6))
                    # Vanishingly unlikely, but be strict: never accidentally
                    # generate our own MAC and turn a "wrong" into a "valid".
                    if mac == DEVICE_MAC:
                        mac = bytes((mac[0] ^ 0x80,) + mac[1:])
                    pkt = (mac + struct.pack("<H", total)
                           + bytes([bu, fo, blk, wht, sp, rev]))
                    try: sock.sendto(pkt, (DEVICE_IP, PORT_TRAIL))
                    except OSError: pass

                elif cat == "valid_trail":
                    try: sock.sendto(valid_trail_pkt, (DEVICE_IP, PORT_TRAIL))
                    except OSError: pass

                elif cat == "info":
                    try: sock.sendto(b"ping", (DEVICE_IP, PORT_INFO))
                    except OSError: pass

                counts[cat] += 1

                now2 = time.monotonic()
                if now2 >= next_log:
                    elapsed = now2 - start
                    total_sent = sum(counts.values())
                    pps = total_sent / max(0.001, elapsed)
                    print(f"[REASONABLE] t={elapsed:6.1f}s  cycles={cycles:4d}  "
                          f"sent={total_sent:7d}  pps={pps:4.0f}  "
                          f"wrong={counts['wrong_mac_trail']}  "
                          f"valid={counts['valid_trail']}  "
                          f"info={counts['info']}")
                    next_log = now2 + 2.0

            cycles += 1
    except KeyboardInterrupt:
        print("\n[REASONABLE] interrupted.")
    finally:
        sock.close()
        elapsed    = time.monotonic() - start
        total_sent = sum(counts.values())
        print(f"[REASONABLE] done. {total_sent} packets in {elapsed:.1f}s "
              f"({total_sent / max(0.001, elapsed):.0f} pps avg), "
              f"{cycles} full cycles.")
        print(f"             wrong_mac_trail={counts['wrong_mac_trail']}  "
              f"valid_trail={counts['valid_trail']}  info={counts['info']}")


# ----------------------------------------------------------------------
# Interactive menu
# ----------------------------------------------------------------------
MENU = f"""
============================================================
 WT32-ETH01 APA102 test client
 Target : {DEVICE_IP}  MAC {_fmt_mac(DEVICE_MAC)}
 Ports  : trail 1000 · info 1001 (reply {PORT_INFO_REPLY}) ·
          raw 1002 · brightness 1003 · failsafe 1004
------------------------------------------------------------
 Trail (port 1000) — default direction (head enters at pixel NUM_LEDS-1)
   1) Day   : bright pulse on dark       (black 0,  white 255)
   2) Night : dark pulse on bright       (black 255, white 0)
   3) Short fast pulse                   (total 30, speed 20)
   4) Long slow plateau                  (total 150, speed 8)
   4b) XL trail, spans 4 strips          (total 1152, speed 16)

 Trail (port 1000) — REVERSED direction (head enters at pixel 0)
   5) Day   REVERSED
   6) Night REVERSED

 Raw pixel frame (port 1002)
   7) Gradient 0 -> 255 across strip
   8) All ON  (every pixel 255,255,255)
   9) All OFF
  10) Every 10th pixel ON (dot pattern)

 Brightness (port 1003)
  11) Set 0
  12) Set 384 (default, ~50%)
  13) Set 765 (max)
  14) Sweep 0 -> 765 -> 0

 Failsafe (port 1004) — shown only while Ethernet link is DOWN (NVS-persisted)
  21) Off  (dark on link loss)          (led_count 0,   brightness 0)
  22) Segment ID (3 LEDs, dim)          (led_count 3,   brightness 8)
  23) All ON / 50%                      (led_count 288, brightness 128)

 Discovery / dedup
  15) Query info (port 1001)
  16) Dedup test (send 3 identical trails fast)

 Stress / fuzz
  17) Crazy monkey (20 s chaos, safe brightness cap)
  18) Crazy monkey (20 s chaos, FULL brightness — risks brownout!)
  19) Crazy monkey (20 s, INVALID-ONLY — no strip state changes)
  20) Reasonable monkey (busy-LAN simulation, runs until Ctrl+C)

   q) Quit
============================================================"""


def menu() -> None:
    while True:
        print(MENU)
        try:
            choice = input("choice> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        try:
            if   choice in ("q", "quit", "exit"):  return
            elif choice == "1":  send_trail(80, 15, 15, 0, 255, 16, reverse=0)
            elif choice == "2":  send_trail(80, 15, 15, 255, 0, 16, reverse=0)
            elif choice == "3":  send_trail(30, 5, 5, 0, 255, 20, reverse=0)
            elif choice == "4":  send_trail(150, 20, 20, 0, 255, 8, reverse=0)
            elif choice == "4b": send_trail(1152, 60, 60, 0, 255, 16, reverse=0)
            elif choice == "5":  send_trail(80, 15, 15, 0, 255, 16, reverse=1)
            elif choice == "6":  send_trail(80, 15, 15, 255, 0, 16, reverse=1)
            elif choice == "7":  send_raw(frame_gradient())
            elif choice == "8":  send_raw(frame_solid(255))
            elif choice == "9":  send_raw(frame_solid(0))
            elif choice == "10": send_raw(frame_every_nth_on(10, 255))
            elif choice == "11": send_brightness(0)
            elif choice == "12": send_brightness(384)
            elif choice == "13": send_brightness(MAX_BRIGHTNESS)
            elif choice == "14": seq_brightness_sweep()
            elif choice == "15": query_info()
            elif choice == "16": seq_dedup_test()
            elif choice == "17": seq_monkey(duration_s=20.0, max_bright=150)
            elif choice == "18": seq_monkey(duration_s=20.0, max_bright=255)
            elif choice == "19": seq_monkey(duration_s=20.0, invalid_only=True)
            elif choice == "20": seq_reasonable()
            elif choice == "21": send_failsafe(0, 0)
            elif choice == "22": send_failsafe(3, 8)
            elif choice == "23": send_failsafe(288, 128)
            else:
                print(f"? unknown choice {choice!r}")
        except Exception as e:
            print(f"! error: {e}")


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="WT32-ETH01 APA102 trail controller test client.")
    p.add_argument("--ip", default=DEVICE_IP, help=f"device IP (default {DEVICE_IP})")
    p.add_argument("--mac", default=DEVICE_MAC.hex().upper(),
                   help="device MAC, hex, no separators "
                        f"(default {DEVICE_MAC.hex().upper()})")
    sub = p.add_subparsers(dest="cmd")

    t = sub.add_parser("trail", help="send a trail animation packet")
    t.add_argument("--total",   type=int, default=80)
    t.add_argument("--buildup", type=int, default=15)
    t.add_argument("--falloff", type=int, default=15)
    t.add_argument("--black",   type=int, default=0)
    t.add_argument("--white",   type=int, default=255)
    t.add_argument("--speed",   type=int, default=16)
    t.add_argument("--reverse", type=int, default=0, choices=[0, 1],
                   help="runtime direction flip (1 = head enters at pixel 0). "
                        "Use when a strip is physically rotated 180°.")

    sub.add_parser("night", help="shorthand: inverted trail (black 255 / white 0)")

    r = sub.add_parser("raw", help="send a raw pixel frame")
    r.add_argument("pattern", choices=["gradient", "all-on", "off", "dots"])
    r.add_argument("--value", type=int, default=255,
                   help="byte value for solid / dots pattern")

    b = sub.add_parser("bright", help="set global brightness target (0..765)")
    b.add_argument("target", type=int)

    fs = sub.add_parser("failsafe",
                        help="set link-down failsafe (NVS): led_count + brightness")
    fs.add_argument("led_count", type=int,
                    help="how many LEDs to light when the link is down (0..288)")
    fs.add_argument("brightness", type=int,
                    help="per-channel brightness of those LEDs (0..255)")

    sub.add_parser("sweep", help="run a brightness 0..765..0 sweep")
    sub.add_parser("dedup", help="send 3 identical trails fast; only 1 should fire")
    sub.add_parser("info",  help="discovery query on port 1001")
    sub.add_parser("menu",  help="open the interactive menu")

    m = sub.add_parser("monkey",
                       help="20 s chaos/fuzz test across all four UDP ports")
    m.add_argument("--duration",   type=float, default=20.0,
                   help="seconds of fuzzing (default 20)")
    m.add_argument("--rate",       type=int,   default=500,
                   help="target packets per second (default 500)")
    m.add_argument("--max-bright", type=int,   default=150,
                   help="per-channel brightness cap for VALID packets (0..255). "
                        "Default 150 avoids brownout; 255 for full chaos.")
    m.add_argument("--seed",       type=int,   default=None,
                   help="RNG seed for reproducible runs (default: random)")
    m.add_argument("--invalid-only", action="store_true",
                   help="only send packets the firmware must reject — no valid "
                        "packets leak through, so the strip state never changes "
                        "(safe for brownout-prone rigs)")

    rm = sub.add_parser("reasonable",
                        help="realistic busy-LAN simulation: 1000 wrong-MAC "
                             "trails + 1 valid trail + 1 info per cycle, "
                             "runs until Ctrl+C")
    rm.add_argument("--rate", type=int, default=500,
                    help="target packets per second (default 500)")
    rm.add_argument("--seed", type=int, default=None,
                    help="RNG seed for reproducible runs (default: random)")

    return p


def main(argv: list[str]) -> int:
    args = _build_parser().parse_args(argv)

    # Allow IP / MAC override without rewriting the senders.
    global DEVICE_IP, DEVICE_MAC
    DEVICE_IP  = args.ip
    try:
        DEVICE_MAC = bytes.fromhex(args.mac.replace(":", "").replace("-", ""))
    except ValueError:
        print(f"! invalid --mac '{args.mac}'", file=sys.stderr)
        return 2
    if len(DEVICE_MAC) != 6:
        print(f"! --mac must be 6 bytes (12 hex chars)", file=sys.stderr)
        return 2

    cmd = args.cmd
    if cmd is None or cmd == "menu":
        menu()
        return 0
    if cmd == "trail":
        send_trail(args.total, args.buildup, args.falloff,
                   args.black, args.white, args.speed, reverse=args.reverse)
    elif cmd == "night":
        send_trail(80, 15, 15, 255, 0, 16, reverse=0)
    elif cmd == "raw":
        if   args.pattern == "gradient": send_raw(frame_gradient())
        elif args.pattern == "all-on":   send_raw(frame_solid(args.value))
        elif args.pattern == "off":      send_raw(frame_solid(0))
        elif args.pattern == "dots":     send_raw(frame_every_nth_on(10, args.value))
    elif cmd == "bright":
        send_brightness(args.target)
    elif cmd == "failsafe":
        send_failsafe(args.led_count, args.brightness)
    elif cmd == "sweep":
        seq_brightness_sweep()
    elif cmd == "dedup":
        seq_dedup_test()
    elif cmd == "info":
        query_info()
    elif cmd == "monkey":
        seq_monkey(duration_s=args.duration,
                   rate_pps=args.rate,
                   max_bright=args.max_bright,
                   seed=args.seed,
                   invalid_only=args.invalid_only)
    elif cmd == "reasonable":
        seq_reasonable(rate_pps=args.rate, seed=args.seed)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
