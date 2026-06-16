"""
animate.py — continuous multi-strip trail driver for the APA102 installation.

Press SPACE to sweep one trail across the whole installation. Each controller
plays its own local trail (port 1000); animate.py fires those triggers with a
per-strip delay calculated from the trail speed, the firmware frame rate, and
the physical distance between strips, so the comet appears to flow continuously
from one strip to the next across the gaps.

    py -3 animate.py                 # interactive: SPACE = fire, q/ESC = quit
    py -3 animate.py --dry-run       # print the computed schedule and exit
    py -3 animate.py --fire          # fire one sweep immediately, then exit
    py -3 animate.py --config foo.json --devices bar.csv

Inputs (in tools/settings/, resolved next to this script)
---------------------------------------------------------
    settings/config_animation.json   trail parameters, fps, network, geometry, timing
    settings/devices.csv             one row per controller: mac, group, index,
                                     orientation, distance_m
                                     (resolved relative to the config file; the
                                      config's `devices_csv` may override the name)

This is the reference implementation of the timing math. The same logic is
intended to be ported into a C# .NET DLL later (triggered by a Kinect motion
sensor), so the delay / packet-build code is kept deliberately self-contained
and side-effect-free — see build_schedule() and build_trail_packet().

Wire format (must match firmware packets.cpp / config.h):
    trail packet = MAC(6) + uint16_LE(total) + u8 buildup + u8 falloff
                 + u8 black + u8 white + u8 speed + u8 reverse        = 14 B
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import socket
import struct
import sys
import time
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Firmware-mirrored constants (config.h). Anything that must agree with the
# flashed firmware lives here so a mismatch is easy to spot.
# ---------------------------------------------------------------------------
PORT_TRAIL_DEFAULT = 1000
NUM_LEDS           = 288
MAX_TRAIL_LENGTH   = 16 * NUM_LEDS     # firmware cap: parseTrailPacket drops > this

HERE = os.path.dirname(os.path.abspath(__file__))
# Config / device files live in /settings/ so the tools folder stays
# code-only and the inventory is shared with discover_devices.py + the panels.
SETTINGS_DIR = os.path.join(HERE, "settings")


# ===========================================================================
# Data model
# ===========================================================================
@dataclass
class Device:
    mac: bytes          # 6 raw bytes
    mac_str: str        # pretty AA:BB:.. for logging
    group: str
    index: int
    orientation: int    # 0 normal, 1 reverse
    distance_m: float   # meaning depends on geometry.distance_mode


@dataclass
class ScheduledStrip:
    device: Device
    position_m: float   # absolute position along the path
    delay_s: float      # offset from sweep start when this strip is triggered
    reverse_byte: int   # the firmware `reverse` byte to send for this strip


# ===========================================================================
# Config / CSV loading
# ===========================================================================
def _strip_json_comments(obj):
    """Recursively drop keys beginning with '_' (used as JSON comments)."""
    if isinstance(obj, dict):
        return {k: _strip_json_comments(v) for k, v in obj.items()
                if not k.startswith("_")}
    if isinstance(obj, list):
        return [_strip_json_comments(v) for v in obj]
    return obj


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    return _strip_json_comments(raw)


def _parse_mac(text: str) -> bytes:
    h = text.strip().replace(":", "").replace("-", "").replace(" ", "")
    if len(h) != 12:
        raise ValueError(f"MAC {text!r} must be 6 bytes (12 hex chars)")
    return bytes.fromhex(h)


def load_devices(path: str, default_distance: float) -> list[Device]:
    """
    Parse devices.csv. Lines starting with '#' and blank lines are skipped.
    Columns: mac, group, index, orientation, distance_m. A blank distance
    falls back to `default_distance`.
    """
    devices: list[Device] = []
    with open(path, "r", encoding="utf-8") as f:
        rows = [ln for ln in f
                if ln.strip() and not ln.lstrip().startswith("#")]

    for lineno, fields in enumerate(csv.reader(rows), start=1):
        cells = [c.strip() for c in fields]
        if len(cells) < 4:
            raise ValueError(f"devices.csv row {lineno}: need at least 4 "
                             f"columns (mac, group, index, orientation), "
                             f"got {len(cells)}: {cells}")
        mac_str = cells[0]
        group   = cells[1]
        try:
            index = int(cells[2])
        except ValueError:
            raise ValueError(f"devices.csv row {lineno}: index {cells[2]!r} "
                             f"is not an integer")
        try:
            orientation = int(cells[3])
        except ValueError:
            raise ValueError(f"devices.csv row {lineno}: orientation "
                             f"{cells[3]!r} must be 0 or 1")
        if orientation not in (0, 1):
            raise ValueError(f"devices.csv row {lineno}: orientation must be "
                             f"0 or 1, got {orientation}")

        dist_cell = cells[4] if len(cells) >= 5 else ""
        distance_m = float(dist_cell) if dist_cell else default_distance

        devices.append(Device(
            mac=_parse_mac(mac_str),
            mac_str=mac_str.upper(),
            group=group,
            index=index,
            orientation=orientation,
            distance_m=distance_m,
        ))

    if not devices:
        raise ValueError(f"{path}: no device rows found")
    return devices


# ===========================================================================
# Timing math  (the part that gets ported to C#)
# ===========================================================================
def trail_velocity_px_per_s(speed: int, fps: float) -> float:
    """
    Convert the firmware `speed` pacing-curve index into a pixel velocity.

    Firmware (trail.cpp):
        speed  0..14  (slow half): advance 1 px every (16 - speed) frames
        speed >= 15   (fast half): advance (speed - 14) px every frame
    so 15 is the 1 px/frame crossover. This mirrors that exactly.
    """
    if speed < 0 or speed > 255:
        raise ValueError(f"speed {speed} out of 0..255")
    if speed >= 15:
        return (speed - 14) * fps
    return fps / (16 - speed)


def build_schedule(devices: list[Device], cfg: dict) -> tuple[list[ScheduledStrip], float]:
    """
    Pure function: given the device list and the config, return the per-strip
    schedule (delay + reverse byte) plus the velocity used. No I/O.

    Continuity model
    ----------------
    Every strip plays the same local trail. The comet head moves along the
    path at a constant physical velocity v (m/s). Strip N, whose start sits at
    position p_N metres along the path, must be triggered at the instant the
    head reaches p_N:

        delay_N = (p_N - p_ref) / v

    where p_ref is the path origin (the first strip in travel order). Using
    start-to-start spacing means the dark gap between strips is handled for
    free: while the head is "in the gap", the comet's tail is still lit on the
    previous strip, so as long as the comet (trail.total px) is longer than the
    gap the eye sees one continuous moving shape.
    """
    geo   = cfg["geometry"]
    trail = cfg["trail"]
    fps   = float(cfg["timing"]["firmware_fps"])
    dirn  = cfg["direction"]

    strip_leds     = int(geo["strip_leds"])
    strip_length_m = float(geo["strip_length_m"])
    distance_mode  = geo.get("distance_mode", "relative")

    px_per_m = strip_leds / strip_length_m
    v_px_s   = trail_velocity_px_per_s(int(trail["speed"]), fps)
    v_m_s    = v_px_s / px_per_m
    if v_m_s <= 0:
        raise ValueError("computed trail velocity is zero — check speed/fps")

    # Order strips along the path.
    order_by = dirn.get("order_by", "index")
    if order_by == "index":
        ordered = sorted(devices, key=lambda d: d.index)
    elif order_by == "distance":
        ordered = sorted(devices, key=lambda d: d.distance_m)
    else:
        raise ValueError(f"direction.order_by={order_by!r} not in "
                         f"('index','distance')")

    # Absolute position of each strip's start along the path.
    positions: list[float] = []
    if distance_mode == "relative":
        # distance_m[i] = pitch from the previous strip to this one; the first
        # strip is the origin so its own distance cell is ignored.
        acc = 0.0
        for i, d in enumerate(ordered):
            if i > 0:
                acc += d.distance_m
            positions.append(acc)
    elif distance_mode == "absolute":
        positions = [d.distance_m for d in ordered]
    else:
        raise ValueError(f"geometry.distance_mode={distance_mode!r} not in "
                         f"('relative','absolute')")

    travel = dirn.get("travel", "forward")
    if travel == "forward":
        p_ref = min(positions)
        def delay_of(p): return (p - p_ref) / v_m_s
    elif travel == "reverse":
        p_ref = max(positions)
        def delay_of(p): return (p_ref - p) / v_m_s
    else:
        raise ValueError(f"direction.travel={travel!r} not in "
                         f"('forward','reverse')")

    travel_rev = 1 if travel == "reverse" else 0
    fwd_byte   = int(dirn.get("forward_reverse_byte", 0)) & 1

    sched: list[ScheduledStrip] = []
    for d, p in zip(ordered, positions):
        # The head must always enter each strip from its upstream edge. The
        # firmware `reverse` byte composes three independent flips:
        #   - the configured baseline for a normal strip travelling forward
        #   - the strip's physical wiring (orientation)
        #   - the global travel direction
        reverse_byte = fwd_byte ^ (d.orientation & 1) ^ travel_rev
        sched.append(ScheduledStrip(
            device=d,
            position_m=p,
            delay_s=delay_of(p),
            reverse_byte=reverse_byte,
        ))

    sched.sort(key=lambda s: s.delay_s)
    return sched, v_m_s


# ===========================================================================
# Packet building / sending
# ===========================================================================
def build_trail_packet(mac: bytes, trail: dict, reverse_byte: int) -> bytes:
    """Assemble the 14-byte trail packet exactly as the firmware expects."""
    total   = int(trail["total"])
    buildup = int(trail["buildup"])
    falloff = int(trail["falloff"])
    black   = int(trail["black"])
    white   = int(trail["white"])
    speed   = int(trail["speed"])

    if not 0 <= total <= MAX_TRAIL_LENGTH:
        raise ValueError(f"trail.total={total} out of 0..{MAX_TRAIL_LENGTH}")
    for name, v in (("buildup", buildup), ("falloff", falloff),
                    ("black", black), ("white", white), ("speed", speed),
                    ("reverse", reverse_byte)):
        if not 0 <= v <= 255:
            raise ValueError(f"trail.{name}={v} out of uint8 range")
    if buildup + falloff > total:
        raise ValueError(f"buildup+falloff ({buildup}+{falloff}) > total ({total})")

    body = struct.pack("<H", total) + bytes([buildup, falloff, black, white,
                                             speed, reverse_byte])
    return mac + body


def make_socket(broadcast: bool) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if broadcast:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
    except OSError:
        pass
    return s


def _precise_sleep_until(target: float) -> None:
    """Sleep until perf_counter() reaches `target`, busy-waiting the last ~0.5 ms."""
    while True:
        remaining = target - time.perf_counter()
        if remaining <= 0:
            return
        if remaining > 0.0015:
            time.sleep(remaining - 0.0010)
        # else: tight spin for sub-ms accuracy


def run_sweep(sched: list[ScheduledStrip], cfg: dict, sock: socket.socket,
              verbose: bool = True) -> None:
    """
    Fire the whole installation once. Builds the full event list (each strip
    triggered repeat_count times) and executes it on a single precise timeline.
    """
    net   = cfg["network"]
    trail = cfg["trail"]
    ip    = net["target_ip"]
    port  = int(net.get("port_trail", PORT_TRAIL_DEFAULT))
    repeat_count  = int(net.get("repeat_count", 3))
    repeat_gap_s  = float(net.get("repeat_gap_ms", 8)) / 1000.0

    # Pre-build every datagram + its absolute offset from sweep start.
    # (mac/reverse differ per strip, so packets to different strips never
    #  collide in the firmware's 50 ms dedup window — only the repeat copies
    #  to the SAME strip do, which is exactly the redundancy we want.)
    events: list[tuple[float, bytes, str]] = []
    for s in sched:
        pkt = build_trail_packet(s.device.mac, trail, s.reverse_byte)
        for r in range(repeat_count):
            events.append((s.delay_s + r * repeat_gap_s, pkt, s.device.mac_str))
    events.sort(key=lambda e: e[0])

    t0 = time.perf_counter()
    sent = 0
    for offset, pkt, mac_str in events:
        _precise_sleep_until(t0 + offset)
        try:
            sock.sendto(pkt, (ip, port))
            sent += 1
        except OSError as e:
            print(f"  ! sendto {mac_str} failed: {e}", file=sys.stderr)
    elapsed = time.perf_counter() - t0
    if verbose:
        print(f"  swept {len(sched)} strips, {sent} datagrams in {elapsed:.3f}s")


# ===========================================================================
# Reporting
# ===========================================================================
def animation_duration_s(sched: list[ScheduledStrip], cfg: dict) -> float:
    """Total wall-clock from sweep start until the last strip's trail ends."""
    trail = cfg["trail"]
    fps   = float(cfg["timing"]["firmware_fps"])
    # Local firmware animation length = (NUM_LEDS + total) frames (trail.cpp).
    local_s = (NUM_LEDS + int(trail["total"])) / fps
    last_delay = max((s.delay_s for s in sched), default=0.0)
    return last_delay + local_s


def print_schedule(sched: list[ScheduledStrip], cfg: dict, v_m_s: float) -> None:
    trail = cfg["trail"]
    fps   = float(cfg["timing"]["firmware_fps"])
    px_s  = trail_velocity_px_per_s(int(trail["speed"]), fps)
    print("=" * 68)
    print(f" Installation trail schedule")
    print(f"   strips           : {len(sched)}")
    print(f"   firmware fps      : {fps:g}")
    print(f"   trail speed index : {trail['speed']}  "
          f"-> {px_s:.1f} px/s = {v_m_s:.3f} m/s")
    print(f"   trail length      : {trail['total']} px "
          f"({int(trail['total'])/(int(cfg['geometry']['strip_leds'])/float(cfg['geometry']['strip_length_m'])):.2f} m)")
    print(f"   repeats / strip   : {cfg['network'].get('repeat_count',3)} "
          f"× {cfg['network'].get('repeat_gap_ms',8)} ms")
    print(f"   total sweep       : {animation_duration_s(sched, cfg):.3f} s")
    print("-" * 68)
    print(f"   {'idx':>3}  {'group':<5} {'mac':<17} {'pos(m)':>7} "
          f"{'delay(s)':>9} {'rev':>3}")
    for s in sched:
        print(f"   {s.device.index:>3}  {s.device.group:<5} {s.device.mac_str:<17} "
              f"{s.position_m:>7.3f} {s.delay_s:>9.4f} {s.reverse_byte:>3}")
    print("=" * 68)


# ===========================================================================
# Keyboard handling (SPACE to fire)
# ===========================================================================
class KeyReader:
    """Minimal cross-platform single-key reader (no Enter needed)."""
    def __init__(self):
        self._win = sys.platform.startswith("win")
        if self._win:
            import msvcrt  # noqa
            self._msvcrt = msvcrt
        else:
            import termios, tty  # noqa
            self._termios, self._tty = termios, tty
            self._fd = sys.stdin.fileno()
            self._old = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)

    def get(self) -> str:
        """Block for one keypress; return a normalised name or the char."""
        if self._win:
            ch = self._msvcrt.getch()
        else:
            ch = sys.stdin.read(1).encode()
        if ch in (b" ",):
            return "space"
        if ch in (b"q", b"Q"):
            return "quit"
        if ch in (b"\x1b",):    # ESC
            return "quit"
        if ch in (b"\x03",):    # Ctrl-C
            raise KeyboardInterrupt
        return ch.decode(errors="replace")

    def pending(self) -> bool:
        """True if a key is waiting (non-blocking). Used during loop mode."""
        if self._win:
            return self._msvcrt.kbhit()
        import select
        r, _, _ = select.select([sys.stdin], [], [], 0)
        return bool(r)

    def close(self):
        if not self._win:
            self._termios.tcsetattr(self._fd, self._termios.TCSADRAIN, self._old)


# ===========================================================================
# Main
# ===========================================================================
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.path.join(SETTINGS_DIR, "config_animation.json"),
                    help="animation config JSON (default: /settings/config_animation.json)")
    ap.add_argument("--devices", default=None,
                    help="devices CSV (default: from config, resolved next to it)")
    ap.add_argument("--ip", default=None, help="override network.target_ip")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the computed schedule and exit (no packets sent)")
    ap.add_argument("--fire", action="store_true",
                    help="fire one sweep immediately, then exit (no keyboard)")
    args = ap.parse_args(argv)

    # Best-effort: make stdout tolerate non-ASCII on legacy Windows consoles.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    cfg = load_config(args.config)
    if args.ip:
        cfg["network"]["target_ip"] = args.ip

    # Resolve the devices CSV relative to the config file unless overridden.
    cfg_dir = os.path.dirname(os.path.abspath(args.config))
    devices_path = args.devices or os.path.join(cfg_dir,
                                                 cfg.get("devices_csv", "devices.csv"))
    default_dist = float(cfg["geometry"]["default_distance_m"])
    devices = load_devices(devices_path, default_dist)

    sched, v_m_s = build_schedule(devices, cfg)
    print_schedule(sched, cfg, v_m_s)

    # Loud reminder: the fps in the config MUST equal the flashed firmware's
    # TARGET_FPS or the inter-strip delays drift and continuity breaks.
    print(f"\n[i] timing.firmware_fps = {cfg['timing']['firmware_fps']}. "
          f"This MUST match TARGET_FPS in the flashed config.h, otherwise "
          f"the trail will not stay continuous.\n")

    if args.dry_run:
        return 0

    sock = make_socket(bool(cfg["network"].get("broadcast", True)))

    if args.fire:
        print("[*] firing one sweep…")
        run_sweep(sched, cfg, sock)
        sock.close()
        return 0

    loop        = bool(cfg.get("playback", {}).get("loop", False))
    loop_period = float(cfg.get("playback", {}).get("loop_period_s", 6.0))

    print("Ready. Press SPACE to launch the trail"
          + (" (loop mode — SPACE toggles)." if loop else ".")
          + "  q / ESC to quit.")

    keys = KeyReader()
    try:
        while True:
            k = keys.get()
            if k == "quit":
                break
            if k != "space":
                continue
            if not loop:
                print("[*] SPACE — sweeping installation…")
                run_sweep(sched, cfg, sock)
                print("Ready. SPACE to fire again, q to quit.")
            else:
                print(f"[*] SPACE — looping every {loop_period:.2f}s. "
                      f"Press any key to stop.")
                while True:
                    cycle_start = time.perf_counter()
                    run_sweep(sched, cfg, sock, verbose=False)
                    # Wait out the remainder of the loop period, watching for a stop key.
                    while time.perf_counter() - cycle_start < loop_period:
                        if keys.pending():
                            keys.get()
                            break
                        time.sleep(0.01)
                    else:
                        continue
                    break
                print("[*] loop stopped. SPACE to fire again, q to quit.")
    except KeyboardInterrupt:
        pass
    finally:
        keys.close()
        sock.close()
    print("\nbye.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
