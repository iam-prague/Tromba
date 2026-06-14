"""
WT32-ETH01 APA102 trail controller — LAN discovery / inventory tool.

Sends a broadcast probe to UDP :1001 (the firmware ignores its MAC filter
on this port and replies for any non-empty datagram), listens on UDP :2001
for JSON discovery replies, and writes the collected info objects to
`settings/devices.json` keyed by MAC.

All config / inventory files live in tools/settings/ (resolved next to this
script), so the inventory is shared with animate.py and the web panels.

Target platform : Python 3.8+ (stdlib only — no pip needed).

Run
----
    py -3 discover_devices.py
        broadcast probe, listen 3 s, write settings/devices.json (overwriting).

    py -3 discover_devices.py --timeout 5 --output settings\\devices.json --merge
        listen 5 s, merge with the existing file (keeping entries for nodes
        that did not reply this run; just updating their `last_seen` is the
        next-run job, not this one).

    py -3 discover_devices.py --target 10.0.1.94
        unicast probe to one device, useful when broadcast is filtered.

    py -3 discover_devices.py --continuous --merge
        probe once a second forever, accumulating every device that ever
        replies into devices.json. Plug nodes in one at a time while this
        runs and the file fills up with the whole bus. Ctrl+C to stop.

    py -3 discover_devices.py --continuous --test
        probe once a second and, after each cycle, fire a short test trail
        (total=9, buildup=3, falloff=3) at every node that replied — a live
        "does every strip light up?" check.

Continuous mode (`--continuous`)
--------------------------------
Re-runs discovery every `--interval` seconds (default 1.0) until interrupted,
re-writing the output file after each cycle. The interval doubles as the
per-cycle listen window, so `--timeout` is ignored in continuous mode.

  * with `--merge`  : devices accumulate across cycles (and across runs, if the
                      file already exists) — the file only ever grows, which is
                      how you populate the full bus while hot-plugging nodes.
  * without `--merge`: each cycle overwrites the file with just the nodes that
                      replied in that window — a live snapshot of who is online.

Test trail (`--test`)
----------------------
After each discovery pass, sends one 14-byte trail packet to UDP :1000 of every
node that replied (unicast to its self-reported IP, prefixed with its MAC so
only that node reacts). Parameters: total=9, buildup=3, falloff=3, black=0,
white=255, speed=16, reverse=0. Works in both one-shot and continuous mode.

Output format
-------------
    {
        "discovered_at": "2026-04-26T12:34:56Z",
        "probe": {
            "target":     "255.255.255.255",
            "port":       1001,
            "reply_port": 2001,
            "timeout_s":  3.0,
            "probes":     3
        },
        "count":   3,
        "devices": [
            {
                "MAC":       "D4:E9:F4:A2:49:0F",
                "ip":        "10.0.1.94",
                "source_ip": "10.0.1.94",
                "last_seen": "2026-04-26T12:34:56Z",
                "info":      { ...full reply JSON as received... }
            },
            ...
        ]
    }

`devices` is an array sorted by `MAC` so the file is diff-friendly across
runs. The MAC is the stable identity across DHCP renewals, hence its use
as the dedup / merge key. `source_ip` is the UDP source the reply arrived
from; `ip` is the self-reported address inside the JSON. They will normally
match — a mismatch is a useful warning sign (NAT, multi-homed master, stale
state).
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import struct
import sys
import time
from datetime import datetime, timezone
from typing import Any


# ----------------------------------------------------------------------
# Protocol constants (mirror of config.h)
# ----------------------------------------------------------------------
PORT_INFO        = 1001       # firmware listens here; any non-empty packet probes
PORT_INFO_REPLY  = 2001       # firmware broadcasts JSON replies here
PORT_TRAIL       = 1000       # firmware trail-trigger port (used by --test)
DEFAULT_TARGET   = "192.168.1.255"

# All config / inventory files live in /settings/ so the tools folder
# itself stays code-only. The default output path is resolved relative to this
# script (not the CWD) so `py -3 discover_devices.py` works from anywhere.
HERE             = os.path.dirname(os.path.abspath(__file__))
SETTINGS_DIR     = os.path.join(HERE, "settings")
DEFAULT_OUTPUT   = os.path.join(SETTINGS_DIR, "devices.json")
DEFAULT_TIMEOUT  = 3.0
DEFAULT_PROBES   = 3
DEFAULT_INTERVAL = 2.0        # seconds between cycles in --continuous mode
PROBE_PAYLOAD    = b"ping"

# Test trail (--test): a short, unambiguous pulse so an operator can see at a
# glance which strips are alive. Wire layout after the 6-byte MAC prefix:
#   uint16 LE total, then uint8 buildup, falloff, black, white, speed, reverse.
# Matches the firmware's 14-byte trail packet (parseTrailPacket / TRAIL_PACKET_SIZE).
TEST_TRAIL_TOTAL    = 1
TEST_TRAIL_BUILDUP  = 0
TEST_TRAIL_FALLOFF  = 0
TEST_TRAIL_BLACK    = 0
TEST_TRAIL_WHITE    = 128
TEST_TRAIL_SPEED    = 8      # pacing-curve index: fast half, ~2 px/frame
TEST_TRAIL_REVERSE  = 1


# ----------------------------------------------------------------------
def _iso_utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _open_listener(port: int) -> socket.socket:
    """Bind a UDP socket on 0.0.0.0:`port` ready to receive broadcasts."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # On Windows SO_REUSEPORT is not defined; SO_REUSEADDR alone is enough
    # to coexist with another listener on a different physical interface.
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind(("0.0.0.0", port))
    return s


def _open_probe_socket() -> socket.socket:
    """UDP socket able to send to a broadcast address."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    return s


def _mac_to_bytes(mac: str) -> bytes | None:
    """Parse 'D4:E9:F4:A2:49:0F' (or with -, or no separators) to 6 bytes.

    Returns None if the string isn't a well-formed 6-byte MAC, so callers can
    skip 'unknown@<ip>' entries that have no usable MAC prefix.
    """
    hexstr = mac.replace(":", "").replace("-", "").strip()
    if len(hexstr) != 12:
        return None
    try:
        raw = bytes.fromhex(hexstr)
    except ValueError:
        return None
    return raw if len(raw) == 6 else None


def _build_test_trail(mac_bytes: bytes) -> bytes:
    """Assemble the 14-byte test-trail packet for one device's MAC.

    Layout: 6-byte MAC prefix + uint16 LE total + 6 × uint8
    (buildup, falloff, black, white, speed, reverse).
    """
    return (mac_bytes
            + struct.pack("<H", TEST_TRAIL_TOTAL)
            + bytes([TEST_TRAIL_BUILDUP, TEST_TRAIL_FALLOFF,
                     TEST_TRAIL_BLACK, TEST_TRAIL_WHITE,
                     TEST_TRAIL_SPEED, TEST_TRAIL_REVERSE]))


def send_test_trails(devices: dict[str, dict[str, Any]],
                     quiet: bool = False) -> int:
    """
    Fire the test trail at every device in `devices`. Each packet is unicast
    to the device's self-reported `ip` and prefixed with its own MAC, so only
    that node reacts. Devices without a parseable MAC (e.g. 'unknown@<ip>'
    entries) are skipped. Returns the number of packets actually sent.
    """
    sent = 0
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for key in sorted(devices.keys()):
            entry = devices[key]
            mac_bytes = _mac_to_bytes(str(entry.get("MAC", "")))
            ip = entry.get("ip")
            if mac_bytes is None or not ip:
                if not quiet:
                    print(f"[test]       skip {key} (no usable MAC/IP)")
                continue
            pkt = _build_test_trail(mac_bytes)
            try:
                tx.sendto(pkt, (ip, PORT_TRAIL))
                sent += 1
                if not quiet:
                    print(f"[test]     -> trail to {key} @ {ip}:{PORT_TRAIL} "
                          f"(total={TEST_TRAIL_TOTAL}, "
                          f"buildup={TEST_TRAIL_BUILDUP}, "
                          f"falloff={TEST_TRAIL_FALLOFF})")
            except OSError as e:
                print(f"[test]     !! sendto({ip}) failed: {e}",
                      file=sys.stderr)
    finally:
        tx.close()
    return sent


# ----------------------------------------------------------------------
def discover(
    target:     str    = DEFAULT_TARGET,
    timeout:    float  = DEFAULT_TIMEOUT,
    probes:     int    = DEFAULT_PROBES,
    probe_gap:  float  = 0.3,
    quiet:      bool   = False,
) -> dict[str, dict[str, Any]]:
    """
    Send `probes` probe datagrams to `target:1001` (one every `probe_gap` s)
    and collect every JSON reply that lands on :2001 within `timeout`
    seconds (measured from the first probe).

    Returns a dict keyed by uppercase MAC string. Replies whose JSON does
    not contain a `mac` field are keyed under `f"unknown@{source_ip}"` so
    they still appear in the output.
    """
    devices: dict[str, dict[str, Any]] = {}

    try:
        rx = _open_listener(PORT_INFO_REPLY)
    except OSError as e:
        print(f"[discover] !! could not bind UDP :{PORT_INFO_REPLY} ({e})",
              file=sys.stderr)
        print(f"[discover]    close any other listener on that port and "
              f"retry (test_client_web.py opens it transiently).",
              file=sys.stderr)
        sys.exit(2)

    tx = _open_probe_socket()
    try:
        deadline = time.monotonic() + timeout
        next_probe = time.monotonic()
        probes_left = max(1, probes)

        if not quiet:
            print(f"[discover] probing {target}:{PORT_INFO} "
                  f"({probes} probe(s), listening {timeout:.1f}s on "
                  f":{PORT_INFO_REPLY})")

        while True:
            now = time.monotonic()

            # Fire scheduled probes (front-loaded then spaced by probe_gap).
            if probes_left > 0 and now >= next_probe:
                try:
                    tx.sendto(PROBE_PAYLOAD, (target, PORT_INFO))
                except OSError as e:
                    print(f"[discover] !! sendto({target}) failed: {e}",
                          file=sys.stderr)
                probes_left -= 1
                next_probe = now + probe_gap

            rem = deadline - now
            if rem <= 0:
                break

            # Block on receive only as long as the next probe / deadline allows.
            if probes_left > 0:
                wait = max(0.0, min(rem, next_probe - now))
            else:
                wait = rem
            rx.settimeout(wait if wait > 0 else 0.001)

            try:
                data, addr = rx.recvfrom(2048)
            except socket.timeout:
                continue

            src_ip = addr[0]
            try:
                parsed = json.loads(data)
                if not isinstance(parsed, dict):
                    raise ValueError("top-level JSON is not an object")
            except (json.JSONDecodeError, ValueError) as e:
                if not quiet:
                    print(f"[discover]   non-JSON from {src_ip}: "
                          f"{data[:60]!r}... ({e})")
                continue

            mac = str(parsed.get("mac", "")).strip().upper()
            key = mac if mac else f"unknown@{src_ip}"
            entry = {
                # MAC and ip live on the same level so `devices[i].MAC` and
                # `devices[i].ip` are symmetric. The internal dict uses MAC
                # as its key purely for in-run dedup; the on-disk format is
                # the array assembled by write_output().
                "MAC":       key,
                "ip":        parsed.get("ip", src_ip),
                "source_ip": src_ip,
                "last_seen": _iso_utc_now(),
                "info":      parsed,
            }

            first_time = key not in devices
            devices[key] = entry

            if not quiet:
                tag = "+ new" if first_time else "  upd"
                print(f"[discover] {tag}  {key:<20} ip={entry['ip']:<15} "
                      f"fps={parsed.get('fps', '?')} "
                      f"heap={parsed.get('free_heap', '?')} "
                      f"v={parsed.get('sketch_version', '?')}")
    finally:
        rx.close()
        tx.close()

    return devices


# ----------------------------------------------------------------------
def merge_with_existing(path: str,
                        fresh:  dict[str, dict[str, Any]]
                        ) -> dict[str, dict[str, Any]]:
    """
    Load `path` (if it exists) and merge fresh entries on top of it. Returns
    the merged dict keyed by MAC; serialisation back to the array shape is
    write_output()'s job.

    Also accepts the legacy `devices: {mac -> entry}` shape so older files
    don't have to be re-discovered from scratch after the format change.
    """
    if not os.path.exists(path):
        return dict(fresh)
    try:
        with open(path, "r", encoding="utf-8") as f:
            old = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"[discover]   ! could not read {path} for merge ({e}); "
              f"writing fresh file", file=sys.stderr)
        return dict(fresh)

    old_field = old.get("devices") if isinstance(old, dict) else None

    old_devices: dict[str, dict[str, Any]] = {}
    if isinstance(old_field, list):
        # Current format: array of entries, each with a "MAC" property.
        for entry in old_field:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("MAC") or entry.get("mac") or "").strip().upper()
            if not key:
                continue
            # Normalise: ensure the in-memory entry has its MAC present so
            # write_output() doesn't have to re-derive it from the dict key.
            entry = dict(entry)
            entry["MAC"] = key
            old_devices[key] = entry
    elif isinstance(old_field, dict):
        # Legacy format: dict keyed by MAC. Inject the MAC field on the way
        # in so existing entries land in the new shape after the next write.
        for key, entry in old_field.items():
            if not isinstance(entry, dict):
                continue
            key = str(key).strip().upper()
            if not key:
                continue
            entry = dict(entry)
            entry.setdefault("MAC", key)
            old_devices[key] = entry

    merged = dict(old_devices)
    merged.update(fresh)            # fresh entries win for keys present in both
    return merged


def write_output(path: str,
                 devices: dict[str, dict[str, Any]],
                 probe_meta: dict[str, Any]) -> None:
    # Convert the in-memory dict to a sorted array for the on-disk shape.
    # Sorted by MAC so re-runs produce diff-friendly output.
    device_list = [devices[k] for k in sorted(devices.keys())]

    payload = {
        "discovered_at": _iso_utc_now(),
        "probe":         probe_meta,
        "count":         len(device_list),
        "devices":       device_list,
    }

    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)

    # Write atomically: temp file in same dir, then rename. Avoids leaving a
    # half-written devices.json behind if the process is killed mid-write.
    # sort_keys=True is fine for the device entries — it just orders the
    # property names ("MAC", "info", "ip", …); the array order is preserved
    # because json.dump never reorders list elements.
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


# ----------------------------------------------------------------------
def _probe_meta(args: argparse.Namespace, listen_window: float) -> dict[str, Any]:
    """Assemble the `probe` metadata block recorded in the output file."""
    return {
        "target":     args.target,
        "port":       PORT_INFO,
        "reply_port": PORT_INFO_REPLY,
        "timeout_s":  listen_window,
        "probes":     args.probes,
        "probe_gap":  args.probe_gap,
        "merged":     bool(args.merge),
        "continuous": bool(args.continuous),
        "test":       bool(args.test),
    }


def _run_cycle(args: argparse.Namespace,
               accumulated: dict[str, dict[str, Any]],
               listen_window: float) -> tuple[dict[str, dict[str, Any]], int]:
    """
    One discovery pass: probe, collect replies, fold into the device set,
    write the output file, and (if --test) fire a test trail at every device.

    `accumulated` is the running merge set, mutated in place when --merge is
    on. Returns (devices_written, fresh_reply_count).
    """
    fresh = discover(
        target    = args.target,
        timeout   = listen_window,
        probes    = args.probes,
        probe_gap = args.probe_gap,
        quiet     = args.quiet,
    )

    if args.merge:
        # Accumulate: fresh replies win for keys present in both, older entries
        # for nodes that didn't reply this pass are preserved.
        accumulated.update(fresh)
        devices = accumulated
    else:
        devices = fresh

    write_output(args.output, devices, _probe_meta(args, listen_window))

    if args.test:
        # Test every device we know about (the full written set), so even nodes
        # that were quiet this pass still get pulsed in continuous --merge runs.
        n = send_test_trails(devices, quiet=args.quiet)
        if not args.quiet:
            print(f"[test]     sent {n} test trail(s)")

    return devices, len(fresh)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Discover WT32-ETH01 LED nodes on the LAN and write "
                    "their info-reply JSON to devices.json.",
    )
    p.add_argument("--target", default=DEFAULT_TARGET,
                   help=f"probe destination (default: {DEFAULT_TARGET}, "
                        f"i.e. limited broadcast). Pass a unicast IP to "
                        f"target one device.")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                   help=f"seconds to listen for replies in one-shot mode "
                        f"(default: {DEFAULT_TIMEOUT}). Ignored with "
                        f"--continuous, which uses --interval as its window.")
    p.add_argument("--probes", type=int, default=DEFAULT_PROBES,
                   help=f"number of probe datagrams to send per pass "
                        f"(default: {DEFAULT_PROBES})")
    p.add_argument("--probe-gap", type=float, default=0.3,
                   help="seconds between probes (default: 0.3)")
    p.add_argument("--output", default=DEFAULT_OUTPUT,
                   help="output JSON path (default: /settings/devices.json)")
    p.add_argument("--merge", action="store_true",
                   help="merge with existing output file instead of "
                        "overwriting (preserves entries for nodes that did "
                        "not reply). In --continuous mode this accumulates "
                        "every device seen across all passes.")
    p.add_argument("--continuous", action="store_true",
                   help="re-run discovery every --interval seconds until "
                        "Ctrl+C, re-writing the output file each pass. Combine "
                        "with --merge to populate the whole bus while plugging "
                        "nodes in one at a time.")
    p.add_argument("--interval", type=float, default=DEFAULT_INTERVAL,
                   help=f"seconds per pass in --continuous mode; doubles as "
                        f"the per-pass listen window (default: "
                        f"{DEFAULT_INTERVAL})")
    p.add_argument("--test", action="store_true",
                   help="after each discovery pass, send a short test trail "
                        f"(total={TEST_TRAIL_TOTAL}, buildup={TEST_TRAIL_BUILDUP}, "
                        f"falloff={TEST_TRAIL_FALLOFF}) to every discovered "
                        "device so you can watch each strip light up")
    p.add_argument("--quiet", action="store_true",
                   help="suppress per-reply progress logging")
    args = p.parse_args(argv)

    if args.timeout <= 0:
        print("[discover] !! --timeout must be > 0", file=sys.stderr)
        return 2
    if args.probes < 1:
        print("[discover] !! --probes must be >= 1", file=sys.stderr)
        return 2
    if args.interval <= 0:
        print("[discover] !! --interval must be > 0", file=sys.stderr)
        return 2

    # Echo the effective configuration so a log / screenshot of a run is
    # self-documenting (which IP was probed, was --merge on, etc.). vars(args)
    # keeps this in lockstep with the argument list above without a hand-kept
    # copy. Shown even under --quiet: it's a single startup block, not per-reply.
    print("[discover] options:")
    for name, value in vars(args).items():
        print(f"[discover]   --{name.replace('_', '-'):<11} {value}")

    # Seed the running set from the existing file when merging, so accumulation
    # continues across separate runs as well as across continuous passes.
    accumulated: dict[str, dict[str, Any]] = {}
    if args.merge:
        accumulated = merge_with_existing(args.output, {})

    # ---- One-shot mode ----------------------------------------------------
    if not args.continuous:
        devices, new_count = _run_cycle(args, accumulated, args.timeout)
        print(f"[discover] {new_count} reply/replies this run; "
              f"wrote {len(devices)} device(s) to {args.output}")
        return 0

    # ---- Continuous mode --------------------------------------------------
    print(f"[discover] continuous mode: 1 pass every {args.interval:.1f}s "
          f"(merge={'on' if args.merge else 'off'}, "
          f"test={'on' if args.test else 'off'}). Ctrl+C to stop.")
    cycle = 0
    try:
        while True:
            cycle += 1
            # discover() listens for the full window, so a pass already takes
            # ~interval seconds — no extra sleep needed to pace the loop.
            devices, new_count = _run_cycle(args, accumulated, args.interval)
            print(f"[discover] pass {cycle}: {new_count} replied this pass, "
                  f"{len(devices)} device(s) known total -> {args.output}")
    except KeyboardInterrupt:
        print(f"\n[discover] stopped after {cycle} pass(es); "
              f"{len(accumulated) if args.merge else 'last-snapshot'} "
              f"device(s) in {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
