"""
timer_animate.py — nightly fallback for the APA102 installation, with an
optional animated mode. Extended version of timer.py.

Two modes:

  * DEFAULT (solid light, same as timer.py):
        at civil dusk -> set brightness, turn every strip fully ON;
        at the off time (modes.shutdown_time, e.g. 01:00) -> turn OFF.

  * --animate (moving trails):
        continuously REPLAY a trail, re-firing every playback.loop_period_s.
        While it is day (between civil dawn and civil dusk) it sends the
        configured 'day_auto' trail; at night it sends 'night_auto'. The trail
        is swept across the whole installation exactly the way animate.py does
        it (per-strip delays from speed / fps / spacing), so the comet flows
        continuously from strip to strip.

Civil dawn/dusk are computed offline from the GPS location in the config (NOAA
solar algorithm) — no internet required.

Files (defaults; override with --config / --devices):
    settings/config_animation.json   network, location, brightness, trails, playback
    settings/devices.csv             one row per controller (mac, group, index,
                                     orientation, distance_m)

Usage:
    py -3 timer_animate.py                    # solid light fallback (= timer.py)
    py -3 timer_animate.py --animate          # replay day_auto / night_auto trails
    py -3 timer_animate.py --animate --reverse  # reverse the trail direction
    py -3 timer_animate.py --status           # print state and exit
    py -3 timer_animate.py --once             # apply/replay once, then exit
    py -3 timer_animate.py --on / --off       # force solid on/off, then exit
    py -3 timer_animate.py --dry-run          # compute + log, send nothing

The trail-sending logic is reused from animate.py (imported), so this tool and
animate.py stay byte-for-byte consistent on the wire.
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

# Reuse animate.py's proven, tested trail scheduling + sending. It lives in the
# same tools/ folder, so it imports cleanly when this script is run normally.
try:
    import animate
except Exception as _e:  # pragma: no cover - only if animate.py is missing/broken
    animate = None
    _ANIMATE_IMPORT_ERROR = _e

# ---------------------------------------------------------------------------
# Protocol constants (see documentation_cs.md). Fixed in the firmware.
# ---------------------------------------------------------------------------
PORT_RAW        = 1002        # raw pixel frame
PORT_BRIGHT     = 1003        # global brightness
MAX_BRIGHTNESS  = 765         # 3 * 255
MAC_LEN         = 6
CIVIL_ANGLE_DEG = -6.0        # sun centre 6° below horizon = civil twilight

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


def _geom_mean_long_sun(t):
    return (280.46646 + t * (36000.76983 + t * 0.0003032)) % 360.0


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


def civil_events_utc(year: int, month: int, day: int, lat: float, lon: float):
    """
    (civil_dawn_utc, civil_dusk_utc) for the given UTC date and location, as
    tz-aware UTC datetimes. Either is None if it doesn't occur (polar cases).
    Dawn = sun rising through -6°, dusk = sun setting through -6°.
    """
    jd0 = _julian_day(year, month, day)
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
        return None, None  # sun never reaches -6° (polar day / night)
    ha = math.degrees(math.acos(cos_h))
    base = datetime(year, month, day, tzinfo=timezone.utc)
    dawn = base + timedelta(minutes=solar_noon - 4.0 * ha)
    dusk = base + timedelta(minutes=solar_noon + 4.0 * ha)
    return dawn, dusk


def civil_events_local(local_date, lat: float, lon: float):
    """Civil (dawn, dusk) for a local date, as tz-aware LOCAL datetimes (or None)."""
    dawn, dusk = civil_events_utc(local_date.year, local_date.month, local_date.day, lat, lon)
    return (dawn.astimezone() if dawn else None,
            dusk.astimezone() if dusk else None)


# ===========================================================================
# State logic
# ===========================================================================
def desired_on(now_local: datetime, lat: float, lon: float, off_hm: tuple[int, int]) -> bool:
    """
    Solid-mode ON window: from civil dusk until the configured off time.

    Robust to any off time. The window starts at a day's civil dusk and ends at
    the next occurrence of off_hm after that dusk (so off="01:00" crosses
    midnight, while off="22:29" ends the same evening). We test both today's and
    yesterday's dusk windows so early-morning hours that belong to the previous
    night are handled correctly.
    """
    for day_offset in (0, -1):
        d = (now_local + timedelta(days=day_offset)).date()
        _, dusk = civil_events_local(d, lat, lon)
        if dusk is None:
            continue
        off_dt = dusk.replace(hour=off_hm[0], minute=off_hm[1], second=0, microsecond=0)
        if off_dt <= dusk:
            off_dt += timedelta(days=1)
        if dusk <= now_local < off_dt:
            return True
    return False


def is_daytime(now_local: datetime, dawn_local, dusk_local) -> bool:
    """True between civil dawn and civil dusk. Polar/undetermined -> day."""
    if dawn_local is None or dusk_local is None:
        return True
    return dawn_local <= now_local < dusk_local


# ===========================================================================
# Solid-mode packets (turn everything on/off)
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
    sent = 0
    for r in range(max(1, repeats)):
        for mac, _ in devices:
            pkt = build_body(mac)
            if not dry:
                try:
                    sock.sendto(pkt, (target_ip, port))
                    sent += 1
                    time.sleep(gap_s)
                except OSError as e:
                    log(f"! sendto failed: {e}")
        if r < repeats - 1 and gap_s > 0:
            time.sleep(gap_s)
    return sent


def apply_solid(on: bool, ctx) -> None:
    sock, devices = ctx["sock"], ctx["devices"]
    ip, num = ctx["target_ip"], ctx["num_leds"]
    rep, gap, dry = ctx["repeats"], ctx["gap_s"], ctx["dry"]
    if on:
        target = ctx["bright_target"]
        send_to_all(sock, devices, lambda m: brightness_packet(m, target),
                    PORT_BRIGHT, ip, rep, gap, dry)
        time.sleep(0.02)
        send_to_all(sock, devices, lambda m: raw_packet(m, 255, num),
                    PORT_RAW, ip, rep, gap, dry)
        log(f"{'(dry) ' if dry else ''}ON  -> brightness {target}/{MAX_BRIGHTNESS} "
            f"(~{ctx['bright_pct']:.0f}%) + full frame to {len(devices)} device(s)")
    else:
        send_to_all(sock, devices, lambda m: raw_packet(m, 0, num),
                    PORT_RAW, ip, rep, gap, dry)
        log(f"{'(dry) ' if dry else ''}OFF -> blank frame to {len(devices)} device(s)")


def set_global_brightness(ctx, target: int) -> None:
    """Set every controller's global brightness (used once when entering animate mode)."""
    send_to_all(ctx["sock"], ctx["devices"], lambda m: brightness_packet(m, target),
                PORT_BRIGHT, ctx["target_ip"], ctx["repeats"], ctx["gap_s"], ctx["dry"])


# ===========================================================================
# Animated mode (reuses animate.py)
# ===========================================================================
def pick_auto_trail(loaded: dict, is_day: bool):
    """Return (trail_dict, label). Prefers day_auto/night_auto, falls back to day/night/trail."""
    modes = loaded.get("modes", {})
    candidates = ("day_auto", "day") if is_day else ("night_auto", "night")
    for key in candidates:
        t = modes.get(key)
        if isinstance(t, dict):
            return t, key
    if isinstance(loaded.get("trail"), dict):
        return loaded["trail"], "trail"
    raise ValueError("no usable trail in config (day_auto/night_auto/day/night/trail)")


def build_animate_cfg(loaded: dict, trail: dict, reverse: bool, target_ip: str) -> dict:
    """An animate.py-compatible cfg: chosen trail, optional direction flip, target IP."""
    acfg = dict(loaded)
    acfg["trail"] = dict(trail)
    net = dict(loaded.get("network", {}))
    net["target_ip"] = target_ip
    acfg["network"] = net
    direction = dict(loaded.get("direction", {"order_by": "index",
                                              "travel": "forward",
                                              "forward_reverse_byte": 0}))
    if reverse:
        direction["travel"] = "reverse" if direction.get("travel", "forward") == "forward" else "forward"
    acfg["direction"] = direction
    return acfg


def run_trail_sweep(ctx, is_day: bool) -> None:
    loaded = ctx["loaded_cfg"]
    try:
        trail, label = pick_auto_trail(loaded, is_day)
    except ValueError as e:
        log(f"! {e}")
        return
    acfg = build_animate_cfg(loaded, trail, ctx["reverse"], ctx["target_ip"])
    period = "DAY" if is_day else "NIGHT"
    try:
        sched, vmps = animate.build_schedule(ctx["animate_devices"], acfg)
    except Exception as e:
        log(f"! schedule error ({label}): {e}")
        return
    if ctx["dry"]:
        log(f"(dry) {period}: would sweep '{label}' trail — {len(sched)} strips, "
            f"travel={acfg['direction']['travel']}, speed={trail.get('speed')}, "
            f"v={vmps:.2f} m/s")
        return
    animate.run_sweep(sched, acfg, ctx["sock"], verbose=False)
    log(f"{period}: swept '{label}' trail — {len(sched)} strips @ {vmps:.2f} m/s, "
        f"travel={acfg['direction']['travel']}")


# ===========================================================================
# Context / summary
# ===========================================================================
def build_context(args):
    if animate is None:
        raise RuntimeError(f"could not import animate.py (needed for --animate): {_ANIMATE_IMPORT_ERROR}")

    loaded = load_config(args.config)
    net = loaded.get("network", {})
    modes = loaded.get("modes", {})
    geo = loaded.get("geometry", {})
    playback = loaded.get("playback", {})

    default_dist = float(geo.get("default_distance_m", 2.321))
    # One device load (animate.Device list); derive the (mac, str) list for solid mode.
    animate_devices = animate.load_devices(args.devices, default_dist)
    solid_devices = [(d.mac, d.mac_str) for d in animate_devices]

    bright_pct = parse_percent(modes.get("brightness"), default=30.0)
    bright_target = round(bright_pct / 100.0 * MAX_BRIGHTNESS)
    off_hm = parse_hhmm(modes.get("shutdown_time", "01:00"))
    lat = float(modes.get("latitude", 50.0755))
    lon = float(modes.get("longitude", 14.4378))
    loop_period_s = float(playback.get("loop_period_s", 6.0))

    return {
        "sock": make_socket(),
        "loaded_cfg": loaded,
        "devices": solid_devices,
        "animate_devices": animate_devices,
        "target_ip": args.ip or net.get("target_ip", "255.255.255.255"),
        "num_leds": int(geo.get("strip_leds", 288)),
        "repeats": int(net.get("repeat_count", 3)),
        "gap_s": float(net.get("repeat_gap_ms", 6)) / 1000.0,
        "dry": args.dry_run,
        "bright_pct": bright_pct,
        "bright_target": bright_target,
        "off_hm": off_hm,
        "lat": lat,
        "lon": lon,
        "loop_period_s": loop_period_s,
        "animate": args.animate,
        "reverse": args.reverse,
    }


def print_summary(ctx, args):
    now = datetime.now().astimezone()
    dawn, dusk = civil_events_local(now.date(), ctx["lat"], ctx["lon"])
    day = is_daytime(now, dawn, dusk)
    log("=" * 64)
    log(" timer_animate.py - nightly fallback" + ("  [ANIMATE]" if ctx["animate"] else "  [solid]"))
    log(f"   config        : {args.config}")
    log(f"   devices       : {len(ctx['devices'])}  ->  {args.devices}")
    log(f"   target IP     : {ctx['target_ip']}  (raw {PORT_RAW}, bright {PORT_BRIGHT}, trail 1000)")
    log(f"   location      : lat {ctx['lat']:.4f}, lon {ctx['lon']:.4f}")
    log(f"   civil dawn    : {dawn:%H:%M} local" if dawn else "   civil dawn    : (none today)")
    log(f"   civil dusk    : {dusk:%H:%M} local" if dusk else "   civil dusk    : (none today)")
    log(f"   day/night now : {'DAY' if day else 'NIGHT'}")
    if ctx["animate"]:
        try:
            trail, label = pick_auto_trail(ctx["loaded_cfg"], day)
            log(f"   replay period : {ctx['loop_period_s']:.1f} s   reverse={ctx['reverse']}")
            log(f"   active trail  : '{label}'  total={trail.get('total')} speed={trail.get('speed')}")
        except ValueError as e:
            log(f"   active trail  : ! {e}")
    else:
        log(f"   brightness    : {ctx['bright_pct']:.0f}%  -> target {ctx['bright_target']}/{MAX_BRIGHTNESS}")
        log(f"   off time      : {ctx['off_hm'][0]:02d}:{ctx['off_hm'][1]:02d} local")
        log(f"   state now     : {'ON' if desired_on(now, ctx['lat'], ctx['lon'], ctx['off_hm']) else 'OFF'}")
    log("=" * 64)


# ===========================================================================
# Main
# ===========================================================================
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--devices", default=DEFAULT_DEVICES)
    ap.add_argument("--ip", default=None, help="override network.target_ip")
    ap.add_argument("--animate", action="store_true",
                    help="replay day_auto/night_auto trails (every playback.loop_period_s) "
                         "instead of holding a solid light")
    ap.add_argument("--reverse", action="store_true",
                    help="reverse the trail direction (flips direction.travel)")
    ap.add_argument("--poll", type=float, default=20.0,
                    help="seconds between checks in solid mode (default 20)")
    ap.add_argument("--reassert", type=float, default=300.0,
                    help="solid mode: re-send the current state every N seconds so "
                         "rebooted controllers recover (default 300)")
    ap.add_argument("--status", action="store_true", help="print state and exit")
    ap.add_argument("--once", action="store_true",
                    help="apply once (solid) / sweep once (animate), then exit")
    ap.add_argument("--on", action="store_true", help="force solid ON now and exit")
    ap.add_argument("--off", action="store_true", help="force solid OFF now and exit")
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
        apply_solid(True, ctx)
        return 0
    if args.off:
        apply_solid(False, ctx)
        return 0

    now = datetime.now().astimezone()
    dawn, dusk = civil_events_local(now.date(), ctx["lat"], ctx["lon"])

    if args.once:
        if ctx["animate"]:
            run_trail_sweep(ctx, is_daytime(now, dawn, dusk))
        else:
            apply_solid(desired_on(now, ctx["lat"], ctx["lon"], ctx["off_hm"]), ctx)
        return 0

    if ctx["animate"]:
        return _run_animate_loop(ctx, args)
    return _run_solid_loop(ctx, args)


def _run_animate_loop(ctx, args) -> int:
    """Continuously replay the day/night trail every loop_period_s."""
    period = ctx["loop_period_s"]
    # Put global brightness at full so each trail shows at its authored levels
    # (a prior solid-mode run may have left it dimmed). Rebooted modules default
    # to full anyway, so this only needs doing once.
    if not ctx["dry"]:
        set_global_brightness(ctx, MAX_BRIGHTNESS)
        log(f"animate: global brightness set to full ({MAX_BRIGHTNESS}); "
            f"replay every {period:.1f}s. Ctrl+C to stop.")
    else:
        log(f"animate (dry): replay every {period:.1f}s. Ctrl+C to stop.")

    last_day = None
    try:
        while True:
            start = time.monotonic()
            try:
                now = datetime.now().astimezone()
                dawn, dusk = civil_events_local(now.date(), ctx["lat"], ctx["lon"])
                day = is_daytime(now, dawn, dusk)
                if day != last_day and last_day is not None:
                    log(f"period change -> {'DAY' if day else 'NIGHT'}")
                last_day = day
                run_trail_sweep(ctx, day)
            except Exception as e:
                log(f"! iteration error (continuing): {e}")
            # Re-fire every loop_period_s, measured from sweep start. If the
            # sweep itself took longer (long/slow trail), fire again immediately.
            time.sleep(max(0.0, period - (time.monotonic() - start)))
    except KeyboardInterrupt:
        log("stopped.")
    return 0


def _run_solid_loop(ctx, args) -> int:
    """Solid light fallback (identical behaviour to timer.py)."""
    log("running (solid). Ctrl+C to stop.")
    last_state = None
    last_assert = 0.0
    try:
        while True:
            try:
                now = datetime.now().astimezone()
                state = desired_on(now, ctx["lat"], ctx["lon"], ctx["off_hm"])
                transitioned = (state != last_state)
                due_reassert = (time.monotonic() - last_assert) >= args.reassert
                if transitioned or due_reassert:
                    if transitioned and last_state is not None:
                        log(f"transition -> {'ON' if state else 'OFF'}")
                    apply_solid(state, ctx)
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
