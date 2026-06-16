"""
timer.py — simplified, robust nightly fallback for the APA102 installation.

This is a deliberately minimal stand-in for the C# TrailTriggerApp. It does NOT
animate trails. It simply:

  * at civil dusk  -> sets the global brightness, then turns every strip fully
                      ON (a solid raw frame), so the passage is lit;
  * at 01:00       -> turns every strip OFF (solid black raw frame).

The ON brightness is taken from config (modes.brightness, e.g. "30%"). Civil
dusk is computed offline from the GPS location in the config (NOAA solar
algorithm) — no internet required. The off time comes from modes.shutdown_time.

Robustness (it's a fallback, so it must just keep working):
  * pure Python standard library, no third-party packages;
  * re-asserts the desired state every few minutes, so a controller that
    rebooted (and came back dark) is re-lit / re-darkened automatically;
  * each packet is sent a few times to survive UDP loss (the firmware
    de-duplicates within 50 ms, so this never double-applies);
  * one bad iteration never kills the loop.

Files (defaults; override with --config / --devices):
    settings/config_animation.json   network, location, brightness, off time
    settings/devices.csv             one row per controller (MAC in column 1)

Usage:
    py -3 timer.py                 # run continuously (the normal fallback mode)
    py -3 timer.py --status        # print today's dusk + computed state, exit
    py -3 timer.py --once          # apply the current state once, then exit
    py -3 timer.py --on            # force ON now, then exit
    py -3 timer.py --off           # force OFF now, then exit
    py -3 timer.py --dry-run       # compute + log, but send no packets

Brightness model (see documentation_cs.md):
    Global brightness (port 1003) is a 0..765 multiplier; a raw frame
    (port 1002) carries the per-pixel value. We set brightness = pct% of 765
    and send an all-255 frame, so the strip shows ~pct% — matching the
    "first set the brightness, then turn the LEDs on" sequence.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import socket
import struct
import sys
import time
from datetime import datetime, timezone, timedelta

# ---------------------------------------------------------------------------
# Protocol constants (see documentation_cs.md). These are fixed in the firmware.
# ---------------------------------------------------------------------------
PORT_RAW       = 1002        # raw pixel frame
PORT_BRIGHT    = 1003        # global brightness
MAX_BRIGHTNESS = 765         # 3 * 255
MAC_LEN        = 6
CIVIL_ANGLE_DEG = -6.0       # sun centre 6° below horizon = civil twilight

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG  = os.path.join(HERE, "settings", "config_animation.json")
DEFAULT_DEVICES = os.path.join(HERE, "settings", "devices.csv")


def log(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}", flush=True)


# ===========================================================================
# Config / devices loading
# ===========================================================================
def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def parse_mac(text: str) -> bytes:
    h = text.strip().replace(":", "").replace("-", "").replace(" ", "")
    if len(h) != 12:
        raise ValueError(f"MAC {text!r} must be 6 bytes (12 hex chars)")
    return bytes.fromhex(h)


def load_devices(path: str) -> list[tuple[bytes, str]]:
    """
    Parse devices.csv (same format as animate.py). Returns (mac_bytes, mac_str)
    per controller. Lines starting with '#', blank lines, and a header row are
    skipped. Only the first column (MAC) is needed here.
    """
    devices: list[tuple[bytes, str]] = []
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            first = line.split(",", 1)[0].strip()
            if first.lower() == "mac":          # header row
                continue
            try:
                devices.append((parse_mac(first), first.upper()))
            except ValueError as e:
                log(f"! skipping bad MAC row: {e}")
    if not devices:
        raise ValueError(f"{path}: no device rows found")
    return devices


def parse_percent(value, default: float = 30.0) -> float:
    """Parse a brightness setting like '30%', '30', or 30 into a float percent."""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        pct = float(value)
    else:
        s = str(value).strip().rstrip("%").strip()
        try:
            pct = float(s)
        except ValueError:
            return default
    return max(0.0, min(100.0, pct))


def parse_hhmm(text: str, default=(1, 0)) -> tuple[int, int]:
    try:
        h, m = str(text).strip().split(":")
        return int(h), int(m)
    except Exception:
        return default


# ===========================================================================
# Civil twilight (NOAA solar algorithm — offline, ported from SolarCalc.cs)
# ===========================================================================
def _julian_day(y: int, m: int, d: int) -> float:
    if m <= 2:
        y -= 1
        m += 12
    a = y // 100
    b = 2 - a + a // 4
    return math.floor(365.25 * (y + 4716)) + math.floor(30.6001 * (m + 1)) + d + b - 1524.5


def _geom_mean_long_sun(t):  # degrees, normalised 0..360
    l0 = 280.46646 + t * (36000.76983 + t * 0.0003032)
    return l0 % 360.0


def _geom_mean_anomaly_sun(t):
    return 357.52911 + t * (35999.05029 - 0.0001537 * t)


def _eccentricity(t):
    return 0.016708634 - t * (0.000042037 + 0.0000001267 * t)


def _sun_eq_of_center(t):
    m = math.radians(_geom_mean_anomaly_sun(t))
    return (math.sin(m) * (1.914602 - t * (0.004817 + 0.000014 * t))
            + math.sin(2 * m) * (0.019993 - 0.000101 * t)
            + math.sin(3 * m) * 0.000289)


def _sun_apparent_long(t):
    o = _geom_mean_long_sun(t) + _sun_eq_of_center(t)
    omega = 125.04 - 1934.136 * t
    return o - 0.00569 - 0.00478 * math.sin(math.radians(omega))


def _obliquity_correction(t):
    e0 = 23.0 + (26.0 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60.0) / 60.0
    omega = 125.04 - 1934.136 * t
    return e0 + 0.00256 * math.cos(math.radians(omega))


def _solar_declination(t):
    e = math.radians(_obliquity_correction(t))
    lam = math.radians(_sun_apparent_long(t))
    return math.degrees(math.asin(math.sin(e) * math.sin(lam)))


def _equation_of_time(t):  # minutes
    eps = math.radians(_obliquity_correction(t))
    l0 = math.radians(_geom_mean_long_sun(t))
    m = math.radians(_geom_mean_anomaly_sun(t))
    e = _eccentricity(t)
    y = math.tan(eps / 2.0) ** 2
    etime = (y * math.sin(2 * l0)
             - 2 * e * math.sin(m)
             + 4 * e * y * math.sin(m) * math.cos(2 * l0)
             - 0.5 * y * y * math.sin(4 * l0)
             - 1.25 * e * e * math.sin(2 * m))
    return math.degrees(etime) * 4.0


def civil_dusk_utc(year: int, month: int, day: int, lat: float, lon: float):
    """
    UTC datetime of civil dusk (sun reaching -6° while setting) for the given
    UTC calendar date and location, or None if it doesn't occur (polar cases).
    """
    jd0 = _julian_day(year, month, day)
    # Refine declination / equation-of-time at solar noon.
    t = (jd0 + 0.5 - 2451545.0) / 36525.0
    eq = _equation_of_time(t)
    solar_noon = 720.0 - 4.0 * lon - eq
    t2 = (jd0 + solar_noon / 1440.0 - 2451545.0) / 36525.0
    decl = _solar_declination(t2)
    eq = _equation_of_time(t2)
    solar_noon = 720.0 - 4.0 * lon - eq

    lat_r = math.radians(lat)
    decl_r = math.radians(decl)
    h = math.radians(CIVIL_ANGLE_DEG)
    cos_h = (math.sin(h) - math.sin(lat_r) * math.sin(decl_r)) / (math.cos(lat_r) * math.cos(decl_r))
    if cos_h > 1.0 or cos_h < -1.0:
        return None  # sun never reaches -6° (polar day / night)
    ha = math.degrees(math.acos(cos_h))
    set_minutes = solar_noon + 4.0 * ha
    base = datetime(year, month, day, tzinfo=timezone.utc)
    return base + timedelta(minutes=set_minutes)


def civil_dusk_local(local_date, lat: float, lon: float):
    """Civil dusk for a local calendar date, as a tz-aware LOCAL datetime."""
    d = civil_dusk_utc(local_date.year, local_date.month, local_date.day, lat, lon)
    return None if d is None else d.astimezone()


# ===========================================================================
# State logic
# ===========================================================================
def desired_on(now_local: datetime, dusk_local, off_hm: tuple[int, int]) -> bool:
    """
    True when the strip should be lit. ON window = civil dusk (evening) until
    off time (default 01:00 the next morning).
    """
    off_today = now_local.replace(hour=off_hm[0], minute=off_hm[1], second=0, microsecond=0)
    if now_local < off_today:
        return True                 # 00:00..01:00 — still on from last evening
    if dusk_local is None:
        return False                # no civil dusk today (e.g. polar summer) -> stay off
    if now_local < dusk_local:
        return False                # daytime, after off time, before dusk
    return True                     # evening, after dusk


# ===========================================================================
# Packet building / sending
# ===========================================================================
def brightness_packet(mac: bytes, target: int) -> bytes:
    return mac + struct.pack("<H", max(0, min(MAX_BRIGHTNESS, target)))


def raw_packet(mac: bytes, value: int, num_leds: int) -> bytes:
    return mac + bytes([value & 0xFF]) * (3 * num_leds)


def make_socket() -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
    except OSError:
        pass
    return s


def send_to_all(sock, devices, build_body, port, target_ip, repeats, gap_s, dry):
    """build_body(mac) -> full packet bytes. Sent to every device, `repeats` times."""
    sent = 0
    for r in range(max(1, repeats)):
        for mac, _ in devices:
            pkt = build_body(mac)
            time.sleep(gap_s)
            if not dry:
                try:
                    sock.sendto(pkt, (target_ip, port))
                    sent += 1
                except OSError as e:
                    log(f"! sendto failed: {e}")
        if r < repeats - 1 and gap_s > 0:
            time.sleep(gap_s)
    return sent


def apply_state(on: bool, ctx) -> None:
    """ON: set brightness, then light all LEDs. OFF: blank all LEDs."""
    sock, devices = ctx["sock"], ctx["devices"]
    ip, num = ctx["target_ip"], ctx["num_leds"]
    rep, gap, dry = ctx["repeats"], ctx["gap_s"], ctx["dry"]

    if on:
        target = ctx["bright_target"]
        # 1) brightness first
        send_to_all(sock, devices, lambda m: brightness_packet(m, target),
                    PORT_BRIGHT, ip, rep, gap, dry)
        time.sleep(0.02)
        # 2) then turn the LEDs on (solid full-white frame; brightness scales it)
        send_to_all(sock, devices, lambda m: raw_packet(m, 255, num),
                    PORT_RAW, ip, rep, gap, dry)
        log(f"{'(dry) ' if dry else ''}ON  -> brightness {target}/{MAX_BRIGHTNESS} "
            f"(~{ctx['bright_pct']:.0f}%) + full frame to {len(devices)} device(s)")
    else:
        send_to_all(sock, devices, lambda m: raw_packet(m, 0, num),
                    PORT_RAW, ip, rep, gap, dry)
        log(f"{'(dry) ' if dry else ''}OFF -> blank frame to {len(devices)} device(s)")


# ===========================================================================
# Main
# ===========================================================================
def build_context(args):
    cfg = load_config(args.config)
    devices = load_devices(args.devices)

    net = cfg.get("network", {})
    modes = cfg.get("modes", {})
    geo = cfg.get("geometry", {})

    bright_pct = parse_percent(modes.get("brightness"), default=30.0)
    bright_target = round(bright_pct / 100.0 * MAX_BRIGHTNESS)
    off_hm = parse_hhmm(modes.get("shutdown_time", "01:00"))
    lat = float(modes.get("latitude", 50.0755))
    lon = float(modes.get("longitude", 14.4378))

    target_ip = args.ip or net.get("target_ip", "192.168.1.255")
    repeats = int(net.get("repeat_count", 6))
    gap_s = float(net.get("repeat_gap_ms", 6)) / 1000.0
    num_leds = int(geo.get("strip_leds", 288))

    return {
        "sock": make_socket(),
        "devices": devices,
        "target_ip": target_ip,
        "num_leds": num_leds,
        "repeats": repeats,
        "gap_s": gap_s,
        "dry": args.dry_run,
        "bright_pct": bright_pct,
        "bright_target": bright_target,
        "off_hm": off_hm,
        "lat": lat,
        "lon": lon,
    }


def print_summary(ctx, args):
    now = datetime.now().astimezone()
    dusk = civil_dusk_local(now.date(), ctx["lat"], ctx["lon"])
    on = desired_on(now, dusk, ctx["off_hm"])
    log("=" * 60)
    log(f" timer.py - nightly fallback")
    log(f"   config        : {args.config}")
    log(f"   devices       : {len(ctx['devices'])}  ->  {args.devices}")
    log(f"   target IP     : {ctx['target_ip']}  (raw {PORT_RAW}, bright {PORT_BRIGHT})")
    log(f"   location      : lat {ctx['lat']:.4f}, lon {ctx['lon']:.4f}")
    log(f"   brightness    : {ctx['bright_pct']:.0f}%  -> target {ctx['bright_target']}/{MAX_BRIGHTNESS}")
    log(f"   civil dusk    : {dusk:%H:%M} local" if dusk else "   civil dusk    : (none today)")
    log(f"   off time      : {ctx['off_hm'][0]:02d}:{ctx['off_hm'][1]:02d} local")
    log(f"   state now     : {'ON' if on else 'OFF'}")
    log("=" * 60)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--devices", default=DEFAULT_DEVICES)
    ap.add_argument("--ip", default=None, help="override network.target_ip")
    ap.add_argument("--poll", type=float, default=20.0, help="seconds between checks (default 20)")
    ap.add_argument("--reassert", type=float, default=300.0,
                    help="re-send the current state every N seconds so rebooted "
                         "controllers recover (default 300)")
    ap.add_argument("--status", action="store_true", help="print state and exit")
    ap.add_argument("--once", action="store_true", help="apply current state once and exit")
    ap.add_argument("--on", action="store_true", help="force ON now and exit")
    ap.add_argument("--off", action="store_true", help="force OFF now and exit")
    ap.add_argument("--dry-run", action="store_true", help="compute + log, send nothing")
    args = ap.parse_args(argv)

    try:
        ctx = build_context(args)
    except Exception as e:
        log(f"!! startup failed: {e}")
        return 2

    print_summary(ctx, args)

    if args.status:
        return 0
    if args.on:
        apply_state(True, ctx)
        return 0
    if args.off:
        apply_state(False, ctx)
        return 0
    if args.once:
        now = datetime.now().astimezone()
        dusk = civil_dusk_local(now.date(), ctx["lat"], ctx["lon"])
        apply_state(desired_on(now, dusk, ctx["off_hm"]), ctx)
        return 0

    # Continuous fallback loop.
    log("running. Ctrl+C to stop.")
    last_state = None
    last_assert = 0.0
    try:
        while True:
            try:
                now = datetime.now().astimezone()
                dusk = civil_dusk_local(now.date(), ctx["lat"], ctx["lon"])
                state = desired_on(now, dusk, ctx["off_hm"])

                transitioned = (state != last_state)
                due_reassert = (time.monotonic() - last_assert) >= args.reassert
                if transitioned or due_reassert:
                    if transitioned and last_state is not None:
                        log(f"transition -> {'ON' if state else 'OFF'}")
                    apply_state(state, ctx)
                    last_assert = time.monotonic()
                    last_state = state
            except Exception as e:
                log(f"! iteration error (continuing): {e}")
            time.sleep(args.poll)
    except KeyboardInterrupt:
        log("stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
