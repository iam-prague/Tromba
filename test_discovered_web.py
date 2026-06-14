"""
test_discovered_web.py — per-device control panel built from devices.json.

Reads the inventory that discover_devices.py writes (tools/settings/devices.json)
and serves a small web UI: one table row per discovered device showing its MAC,
IP and firmware version, with action buttons that target THAT device.

    py -3 test_discovered_web.py
        load /settings/devices.json, serve on http://127.0.0.1:8081/

    py -3 test_discovered_web.py --devices settings/devices.json --port 9000
    py -3 test_discovered_web.py --host 0.0.0.0          # expose on the LAN

Targeting model (matches the shipping firmware's UDP contract)
-------------------------------------------------------------
Every packet is prefixed with the 6-byte device MAC. The firmware filters by
MAC on the state ports, so we can reach a device without knowing its exact
current IP:

  * Trail (1000), Brightness (1003), Raw on/off (1002) — MAC-filtered. Sent to
    the device's SUBNET BROADCAST address (e.g. 192.168.1.55 -> 192.168.1.255)
    with the device MAC prefixed. Only the device whose MAC matches reacts, so
    this survives DHCP lease changes — the MAC is the stable identity, the IP
    is only used to derive the /24 broadcast.

  * Info request (1001) — the firmware IGNORES the MAC filter on this port (it
    is the discovery port; any inbound datagram triggers a reply). We therefore
    send it UNICAST to the device's last-known IP so only that one device
    answers. Replies are collected on UDP 2001 and used to refresh the row's
    live stats (fps / brightness / heap / version).

Stdlib only — no pip required. Python 3.8+.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import struct
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse


# ----------------------------------------------------------------------
# Protocol constants — mirror of config.h
# ----------------------------------------------------------------------
PORT_TRAIL       = 1000
PORT_INFO        = 1001
PORT_RAW         = 1002
PORT_BRIGHT      = 1003
PORT_INFO_REPLY  = 2001

NUM_LEDS         = 288
MAX_BRIGHTNESS   = 765                  # 3 * 255
MAX_TRAIL_LENGTH = 16 * NUM_LEDS        # firmware LUT cap (config.h)

# Brightness for the "50%" button. The firmware brightness range is 0..765.
BRIGHT_50        = round(MAX_BRIGHTNESS / 2)     # 382
BRIGHT_25        = round(MAX_BRIGHTNESS / 4)     # 

# Fixed trail used by the per-row "Trail" button: a bright day-pulse that
# enters one end and exits the other. speed 16 = 2 px/frame on the firmware's
# fast-half pacing curve.
TRAIL_TOTAL   = 80
TRAIL_BUILDUP = 15
TRAIL_FALLOFF = 15
TRAIL_BLACK   = 0
TRAIL_WHITE   = 255
TRAIL_SPEED   = 16
TRAIL_REVERSE = 0


# ======================================================================
# Helpers
# ======================================================================
def _mac_bytes(mac_str: str) -> bytes:
    """'20:E7:C8:6C:7D:E3' (any separators) -> 6 raw bytes."""
    stripped = mac_str.replace(":", "").replace("-", "").replace(" ", "")
    b = bytes.fromhex(stripped)
    if len(b) != 6:
        raise ValueError(f"MAC {mac_str!r} is not 6 bytes (got {len(b)})")
    return b


def _norm_mac(mac_str: str) -> str:
    """Canonical upper-case colon form, used as the device key everywhere."""
    return ":".join(f"{b:02X}" for b in _mac_bytes(mac_str))


def derive_broadcast(ip: str) -> str:
    """
    192.168.1.55 -> 192.168.1.255  (assume a /24, which the installation uses).
    Falls back to the limited broadcast 255.255.255.255 for anything that
    doesn't parse as a dotted-quad.
    """
    parts = ip.split(".")
    if len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        return ".".join(parts[:3] + ["255"])
    return "255.255.255.255"


def _ip_sort_key(ip: str):
    try:
        return tuple(int(x) for x in ip.split("."))
    except (ValueError, AttributeError):
        return (999, 999, 999, 999)


# ======================================================================
# Device inventory (loaded from devices.json, reloadable at runtime)
# ======================================================================
class Inventory:
    """Thread-safe store of the discovered devices + their latest live stats."""

    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        self._path = path
        self._devices: list[dict] = []          # normalised, sorted by IP
        self._by_mac: dict[str, dict] = {}       # MAC -> device dict
        self._live: dict[str, dict] = {}         # MAC -> last info reply stats
        self._meta: dict = {}                    # discovered_at / count / path

    # ---- loading -----------------------------------------------------
    def reload(self) -> tuple[int, str]:
        """(count, message). Never raises — returns a friendly error string."""
        path = self._path
        if not os.path.exists(path):
            with self._lock:
                self._devices, self._by_mac = [], {}
                self._meta = {"path": path, "error": "file not found"}
            return 0, f"{path} not found"
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            with self._lock:
                self._meta = {"path": path, "error": str(e)}
            return 0, f"could not read {path}: {e}"

        raw = doc.get("devices") if isinstance(doc, dict) else None
        devices: list[dict] = []
        if isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                d = self._normalise(entry)
                if d:
                    devices.append(d)

        devices.sort(key=lambda d: _ip_sort_key(d["ip"]))
        by_mac = {d["mac"]: d for d in devices}

        with self._lock:
            self._devices = devices
            self._by_mac  = by_mac
            self._meta = {
                "path":          path,
                "discovered_at": doc.get("discovered_at") if isinstance(doc, dict) else None,
                "count":         len(devices),
                "error":         None,
            }
        return len(devices), f"loaded {len(devices)} device(s) from {path}"

    @staticmethod
    def _normalise(entry: dict) -> dict | None:
        info = entry.get("info") if isinstance(entry.get("info"), dict) else {}
        mac_raw = entry.get("MAC") or entry.get("mac") or info.get("mac")
        ip      = entry.get("ip") or info.get("ip") or entry.get("source_ip")
        if not mac_raw or not ip:
            return None
        try:
            mac = _norm_mac(str(mac_raw))
        except ValueError:
            return None
        return {
            "mac":       mac,
            "ip":        str(ip),
            "broadcast": derive_broadcast(str(ip)),
            "version":   info.get("sketch_version", "?"),
            "serial":    info.get("serial", "?"),
            "num_leds":  info.get("num_leds", NUM_LEDS),
            "last_seen": entry.get("last_seen", "?"),
        }

    # ---- accessors ---------------------------------------------------
    def list(self) -> list[dict]:
        with self._lock:
            # Merge any live stats into a shallow copy for the client.
            out = []
            for d in self._devices:
                row = dict(d)
                row["live"] = self._live.get(d["mac"])
                out.append(row)
            return out

    def get(self, mac: str) -> dict | None:
        try:
            key = _norm_mac(mac)
        except ValueError:
            return None
        with self._lock:
            d = self._by_mac.get(key)
            return dict(d) if d else None

    def all_devices(self) -> list[dict]:
        with self._lock:
            return [dict(d) for d in self._devices]

    def meta(self) -> dict:
        with self._lock:
            return dict(self._meta)

    def set_live(self, mac: str, stats: dict) -> None:
        try:
            key = _norm_mac(mac)
        except ValueError:
            return
        with self._lock:
            self._live[key] = stats

    def live(self) -> dict:
        with self._lock:
            return dict(self._live)


# ======================================================================
# Rolling log (browser polls /log?since=<seq>)
# ======================================================================
class LogBuffer:
    def __init__(self, max_lines: int = 4000) -> None:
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
                self._lines = self._lines[-(self._max // 2):]

    def since(self, seq: int) -> tuple[list[str], int]:
        with self._lock:
            return ([ln for (s, ln) in self._lines if s >= seq], self._next)


INV: Inventory             # set in main()
LOG = LogBuffer()
_INFO_LOCK = threading.Lock()   # only one :2001 listener at a time


# ======================================================================
# UDP senders
# ======================================================================
def _udp_socket() -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    return s


def _send(dst_ip: str, port: int, payload: bytes, tag: str) -> None:
    with _udp_socket() as s:
        s.sendto(payload, (dst_ip, port))
    LOG.append(f"[TX] {tag} -> {dst_ip}:{port} len={len(payload)} "
               f"hex={payload.hex()}")


def send_trail(dev: dict) -> None:
    body = (struct.pack("<H", TRAIL_TOTAL)
            + bytes([TRAIL_BUILDUP, TRAIL_FALLOFF, TRAIL_BLACK,
                     TRAIL_WHITE, TRAIL_SPEED, TRAIL_REVERSE]))
    payload = _mac_bytes(dev["mac"]) + body
    _send(dev["broadcast"], PORT_TRAIL, payload,
          f"TRAIL mac={dev['mac']} total={TRAIL_TOTAL} speed={TRAIL_SPEED}")


def send_brightness(dev: dict, target: int) -> None:
    target = max(0, min(MAX_BRIGHTNESS, int(target)))
    payload = _mac_bytes(dev["mac"]) + struct.pack("<H", target)
    _send(dev["broadcast"], PORT_BRIGHT, payload,
          f"BRIGHT mac={dev['mac']} target={target}")


def send_raw_solid(dev: dict, value: int) -> None:
    value = max(0, min(255, int(value)))
    payload = _mac_bytes(dev["mac"]) + bytes([value]) * (NUM_LEDS * 3)
    label = "ALL-ON" if value else "ALL-OFF"
    _send(dev["broadcast"], PORT_RAW, payload,
          f"{label} mac={dev['mac']} value={value}")


def _open_info_rx() -> socket.socket | None:
    """Bind the :2001 reply socket. Returns the socket, or None on failure
    (after logging a friendly message)."""
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        rx.bind(("0.0.0.0", PORT_INFO_REPLY))
    except OSError as e:
        LOG.append(f"[INFO] ! bind :{PORT_INFO_REPLY} failed ({e}) — close "
                   f"discover_devices.py / test_client_web.py and retry")
        rx.close()
        return None
    return rx


def _collect_info_replies(rx: socket.socket, timeout: float) -> int:
    """Listen on `rx` for `timeout` seconds, updating each replying device's
    live stats. Returns the number of replies parsed."""
    n = 0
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
        try:
            parsed = json.loads(data)
        except json.JSONDecodeError:
            LOG.append(f"[INFO] non-JSON from {addr[0]}: {data[:60]!r}")
            continue
        n += 1
        mac = str(parsed.get("mac", "")).upper()
        stats = {
            "ip":                parsed.get("ip", addr[0]),
            "src_ip":            addr[0],
            "fps":               parsed.get("fps"),
            "brightness":        parsed.get("brightness"),
            "brightness_target": parsed.get("brightness_target"),
            "free_heap":         parsed.get("free_heap"),
            "version":           parsed.get("sketch_version"),
            "link_up":           parsed.get("link_up"),
            "rx_ts":             time.strftime("%H:%M:%S"),
        }
        if mac:
            INV.set_live(mac, stats)
        LOG.append(f"[INFO] {addr[0]}: mac={mac or '?'} "
                   f"v={stats['version']} fps={stats['fps']} "
                   f"br={stats['brightness']}->{stats['brightness_target']} "
                   f"heap={stats['free_heap']}")
    return n


def send_info(dev: dict, timeout: float = 2.0) -> None:
    """
    Unicast a 'ping' to the device's IP:1001 and listen on :2001 for the JSON
    reply, updating that device's live stats. Serialised via _INFO_LOCK so two
    concurrent clicks don't fight over the :2001 bind.
    """
    if not _INFO_LOCK.acquire(blocking=False):
        LOG.append("[INFO] busy — another info request is already listening "
                   "on :2001; try again in a moment")
        return
    try:
        rx = _open_info_rx()
        if rx is None:
            return
        try:
            ip = dev["ip"]
            with _udp_socket() as s:
                s.sendto(b"ping", (ip, PORT_INFO))
            LOG.append(f"[INFO] query -> {ip}:{PORT_INFO} (unicast); "
                       f"listening {timeout:.1f}s on :{PORT_INFO_REPLY}")
            n = _collect_info_replies(rx, timeout)
            LOG.append(f"[INFO] {n} reply/replies for {dev['mac']}.")
        finally:
            rx.close()
    finally:
        _INFO_LOCK.release()


# ----------------------------------------------------------------------
# Bulk "all devices" actions
# ----------------------------------------------------------------------
def _bulk(label: str, fn) -> None:
    """Apply `fn(device)` to every device in the inventory, logging failures
    individually so one bad row doesn't abort the rest."""
    devs = INV.all_devices()
    LOG.append(f"[{label}] -> {len(devs)} device(s)")
    for d in devs:
        try:
            fn(d)
        except Exception as e:
            LOG.append(f"! {label} {d.get('mac')}: {e}")


def all_trail()  -> None: _bulk("ALL-TRAIL",  send_trail)
def all_bright() -> None: _bulk("ALL-BRIGHT", lambda d: send_brightness(d, BRIGHT_25))
def all_on()     -> None: _bulk("ALL-ON",     lambda d: send_raw_solid(d, 255))
def all_off()    -> None: _bulk("ALL-OFF",    lambda d: send_raw_solid(d, 0))


def all_info(timeout: float = 2.5) -> None:
    """
    Enumerate every device at once: port 1001 ignores the MAC filter, so a
    single 'ping' per unique subnet broadcast triggers a reply from every
    device on that subnet. Replies land on :2001 and refresh each row's live
    stats. Serialised via _INFO_LOCK so it can't collide with a per-row Info.
    """
    if not _INFO_LOCK.acquire(blocking=False):
        LOG.append("[INFO] busy — another info request is already listening "
                   "on :2001; try again in a moment")
        return
    try:
        rx = _open_info_rx()
        if rx is None:
            return
        try:
            devs = INV.all_devices()
            bcasts = sorted({d["broadcast"] for d in devs}) or ["255.255.255.255"]
            with _udp_socket() as s:
                for b in bcasts:
                    s.sendto(b"ping", (b, PORT_INFO))
            targets = ", ".join(f"{b}:{PORT_INFO}" for b in bcasts)
            LOG.append(f"[INFO] broadcast query -> {targets}; "
                       f"listening {timeout:.1f}s on :{PORT_INFO_REPLY}")
            n = _collect_info_replies(rx, timeout)
            LOG.append(f"[INFO] {n} reply/replies (all devices).")
        finally:
            rx.close()
    finally:
        _INFO_LOCK.release()


# ======================================================================
# HTTP server
# ======================================================================
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_a) -> None:   # silence default stderr spam
        pass

    # ---- response helpers -------------------------------------------
    def _send_json(self, code: int, obj) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length", "0") or "0")
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except (json.JSONDecodeError, ValueError):
            return {}

    # ---- GET --------------------------------------------------------
    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path == "/":
            self._send_html(INDEX_HTML)
        elif url.path == "/devices":
            self._send_json(200, {"meta": INV.meta(), "devices": INV.list()})
        elif url.path == "/live":
            self._send_json(200, INV.live())
        elif url.path == "/log":
            from urllib.parse import parse_qs
            q = parse_qs(url.query)
            try:
                since = int(q.get("since", ["0"])[0])
            except ValueError:
                since = 0
            lines, nxt = LOG.since(since)
            self._send_json(200, {"lines": lines, "next": nxt})
        else:
            self.send_error(404)

    # ---- POST -------------------------------------------------------
    def do_POST(self) -> None:
        url  = urlparse(self.path)
        body = self._read_json()
        try:
            self._dispatch(url.path, body)
        except Exception as e:
            LOG.append(f"! {url.path}: {e}")
            self._send_json(400, {"error": str(e)})

    def _dispatch(self, path: str, body: dict) -> None:
        if path == "/reload":
            count, msg = INV.reload()
            LOG.append(f"[RELOAD] {msg}")
            self._send_json(200, {"ok": True, "count": count, "msg": msg})
            return

        # Bulk "all devices" actions — each runs on a worker thread so the
        # POST returns immediately even while fanning out to every device.
        _BULK = {
            "/all/trail":  all_trail,
            "/all/bright": all_bright,
            "/all/info":   all_info,
            "/all/on":     all_on,
            "/all/off":    all_off,
            "/all_off":    all_off,     # back-compat with the original route
        }
        if path in _BULK:
            threading.Thread(target=_BULK[path], daemon=True).start()
            self._send_json(200, {"ok": True})
            return

        # Per-device actions: body must carry the target MAC.
        if path in ("/action/trail", "/action/bright",
                    "/action/info", "/action/raw"):
            mac = str(body.get("mac", ""))
            dev = INV.get(mac)
            if dev is None:
                raise ValueError(f"unknown device MAC {mac!r}")

            if path == "/action/trail":
                send_trail(dev)
            elif path == "/action/bright":
                send_brightness(dev, BRIGHT_25)
            elif path == "/action/raw":
                pat = str(body.get("pattern", "off"))
                send_raw_solid(dev, 255 if pat == "all-on" else 0)
            elif path == "/action/info":
                # Worker thread so the POST returns immediately.
                threading.Thread(target=lambda: send_info(dev),
                                 daemon=True).start()
            self._send_json(200, {"ok": True})
            return

        self.send_error(404)


# ======================================================================
# Embedded single-page UI
# ======================================================================
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WT32-ETH01 discovered-device panel</title>
<style>
  :root {
    --bg:#1a1a1a; --fg:#e0e0e0; --muted:#888; --card:#222; --border:#333;
    --accent:#2a6a9a; --danger:#9a3a3a; --warn:#9a6a2a; --ok:#3a8a3a;
  }
  * { box-sizing:border-box; }
  body { font-family:-apple-system,system-ui,"Segoe UI",sans-serif; margin:0;
         padding:16px; background:var(--bg); color:var(--fg); }
  h1 { margin:0 0 4px; font-size:18px; font-weight:600; }
  .sub { color:var(--muted); font-size:12px; margin-bottom:12px; }
  .toolbar { margin-bottom:6px; display:flex; gap:8px; align-items:center;
             flex-wrap:wrap; }
  .allbar { display:inline-flex; gap:4px; align-items:center; flex-wrap:wrap;
            padding:4px 8px; border:1px solid var(--border); border-radius:6px;
            background:#1f1f1f; }
  .alllabel { color:var(--muted); font-size:11px; text-transform:uppercase;
              letter-spacing:0.06em; margin-right:2px; }
  button { background:#3a3a3a; color:var(--fg); border:1px solid #4a4a4a;
           padding:5px 10px; border-radius:4px; cursor:pointer;
           font-family:inherit; font-size:12px; }
  button:hover { background:#4a4a4a; }
  button.primary { background:var(--accent); border-color:#3a7aaa; color:#fff; }
  button.primary:hover { background:#3a7aaa; }
  button.warn { background:var(--warn); border-color:#aa7a3a; color:#fff; }
  button.danger { background:var(--danger); border-color:#aa4a4a; color:#fff; }
  button.danger:hover { background:#aa4a4a; }
  table { border-collapse:collapse; width:100%; font-size:13px; }
  th,td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--border);
          white-space:nowrap; }
  th { position:sticky; top:0; background:#262626; color:var(--muted);
       font-size:11px; text-transform:uppercase; letter-spacing:0.06em; }
  tr:hover td { background:#262626; }
  .mono { font-family:ui-monospace,Menlo,Consolas,monospace; }
  .acts { display:flex; gap:4px; flex-wrap:wrap; }
  .live { color:var(--muted); font-size:12px; }
  .live.fresh { color:var(--ok); }
  .dot { display:inline-block; width:8px; height:8px; border-radius:50%;
         background:#555; margin-right:5px; vertical-align:middle; }
  .dot.up { background:var(--ok); }
  .card { background:var(--card); border:1px solid var(--border); border-radius:6px;
          padding:10px; margin-top:14px; }
  #log { font-family:ui-monospace,Menlo,Consolas,monospace; font-size:12px;
         white-space:pre-wrap; word-break:break-all; max-height:34vh;
         overflow:auto; background:#111; border:1px solid var(--border);
         border-radius:4px; padding:8px; line-height:1.45; }
  .hint { color:var(--muted); font-size:11px; }
</style>
</head>
<body>

<h1>WT32-ETH01 discovered-device panel</h1>
<div class="sub" id="meta">loading devices…</div>

<div class="toolbar">
  <button class="primary" onclick="reload()">Reload devices.json</button>
  <span class="allbar">
    <span class="alllabel">All devices:</span>
    <button class="primary" onclick="allAct('trail')">Trail</button>
    <button onclick="allAct('bright')">Bright 50%</button>
    <button onclick="allAct('info')">Info</button>
    <button onclick="allAct('on')">All ON</button>
    <button class="danger" onclick="allAct('off')">All OFF</button>
  </span>
</div>
<div class="sub hint">State commands broadcast to each device's <b>.255</b> with its
  MAC prefix; Info is unicast to the device IP (the “All devices → Info” button
  broadcasts one probe per subnet, since port 1001 ignores the MAC filter).</div>

<table>
  <thead>
    <tr>
      <th>#</th><th>MAC</th><th>IP</th><th>Broadcast</th><th>FW</th>
      <th>Live (after Info)</th><th>Actions</th>
    </tr>
  </thead>
  <tbody id="rows"></tbody>
</table>

<div class="card">
  <h2 style="margin:0 0 6px; font-size:11px; color:var(--muted);
             text-transform:uppercase; letter-spacing:0.06em;">Log</h2>
  <div id="log"></div>
</div>

<script>
function esc(s){ return String(s).replace(/[&<>"']/g,
  c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

function macId(mac){ return "live_" + mac.replace(/[^0-9A-Fa-f]/g,""); }

async function post(path, body){
  try{
    const r = await fetch(path, {method:"POST",
      headers:{"Content-Type":"application/json"},
      body: JSON.stringify(body||{})});
    return await r.json();
  }catch(e){ console.error(e); return {error:String(e)}; }
}

function fmtLive(l){
  if(!l) return '<span class="live">—</span>';
  const dot = '<span class="dot'+(l.link_up?' up':'')+'"></span>';
  const fps = (l.fps==null?'?':(Math.round(l.fps*10)/10));
  const heap = (l.free_heap==null?'?':Math.round(l.free_heap/1024)+'k');
  return dot+'<span class="live fresh">v'+esc(l.version??'?')+
         '  fps '+esc(fps)+'  br '+esc(l.brightness??'?')+'→'+
         esc(l.brightness_target??'?')+'  heap '+esc(heap)+
         '  <span class="hint">@'+esc(l.rx_ts||'')+'</span></span>';
}

let DEVICES = [];
function renderRows(){
  const tb = document.getElementById("rows");
  if(!DEVICES.length){
    tb.innerHTML = '<tr><td colspan="7" class="hint">No devices. Run '+
      'discover_devices.py, then click “Reload devices.json”.</td></tr>';
    return;
  }
  tb.innerHTML = DEVICES.map((d,i)=>{
    const m = esc(d.mac);
    return '<tr>'+
      '<td class="hint">'+(i+1)+'</td>'+
      '<td class="mono">'+m+'</td>'+
      '<td class="mono">'+esc(d.ip)+'</td>'+
      '<td class="mono hint">'+esc(d.broadcast)+'</td>'+
      '<td class="mono">'+esc(d.version)+'</td>'+
      '<td id="'+macId(d.mac)+'">'+fmtLive(d.live)+'</td>'+
      '<td><div class="acts">'+
        '<button class="primary" onclick="act(\''+m+'\',\'trail\')">Trail</button>'+
        '<button onclick="act(\''+m+'\',\'bright\')">Bright 50%</button>'+
        '<button onclick="act(\''+m+'\',\'info\')">Info</button>'+
        '<button onclick="actRaw(\''+m+'\',\'all-on\')">All ON</button>'+
        '<button onclick="actRaw(\''+m+'\',\'off\')">All OFF</button>'+
      '</div></td>'+
    '</tr>';
  }).join("");
}

async function loadDevices(){
  try{
    const r = await fetch("/devices");
    const obj = await r.json();
    DEVICES = obj.devices || [];
    const meta = obj.meta || {};
    let s = (meta.count||DEVICES.length)+" device(s)";
    if(meta.path) s += "  ·  "+esc(meta.path);
    if(meta.discovered_at) s += "  ·  discovered "+esc(meta.discovered_at);
    if(meta.error) s += "  ·  ⚠ "+esc(meta.error);
    document.getElementById("meta").innerHTML = s;
    renderRows();
  }catch(e){ console.error(e); }
}

function act(mac, kind){ post("/action/"+kind, {mac:mac}); }
function actRaw(mac, pattern){ post("/action/raw", {mac:mac, pattern:pattern}); }
async function reload(){ await post("/reload",{}); await loadDevices(); }
// Bulk actions across every device in the inventory: trail | bright | info | on | off
function allAct(kind){ post("/all/"+kind, {}); }

// Merge live stats into the rows without a full re-render.
async function pollLive(){
  try{
    const r = await fetch("/live");
    const live = await r.json();
    for(const d of DEVICES){
      const l = live[d.mac];
      if(l){
        d.live = l;
        const cell = document.getElementById(macId(d.mac));
        if(cell) cell.innerHTML = fmtLive(l);
      }
    }
  }catch(e){}
  setTimeout(pollLive, 2000);
}

// Log tail.
let logSince = 0;
async function pollLog(){
  try{
    const r = await fetch("/log?since="+logSince);
    const obj = await r.json();
    logSince = obj.next;
    if(obj.lines && obj.lines.length){
      const el = document.getElementById("log");
      const atBottom = el.scrollTop+el.clientHeight >= el.scrollHeight-20;
      el.textContent += (el.textContent?"\n":"")+obj.lines.join("\n");
      if(atBottom) el.scrollTop = el.scrollHeight;
    }
  }catch(e){}
  setTimeout(pollLog, 1000);
}

loadDevices();
pollLive();
pollLog();
</script>
</body>
</html>
"""


# ======================================================================
def _resolve_devices_path(arg: str | None) -> str:
    if arg:
        return arg
    here = os.path.dirname(os.path.abspath(__file__))
    # Inventory lives in /settings/ (written by discover_devices.py).
    # Fall back to the legacy /devices.json and then the CWD so an older
    # layout still loads. settings/ comes first so a fresh discovery run wins.
    for cand in (os.path.join(here, "settings", "devices.json"),
                 os.path.join(here, "devices.json")):
        if os.path.exists(cand):
            return cand
    # Nothing on disk yet: point at the canonical settings/ location so the
    # "file not found" message names where discover_devices.py will write.
    return os.path.join(here, "settings", "devices.json")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description="Per-device web control panel built from devices.json.")
    ap.add_argument("--devices", default=None,
                    help="path to devices.json (default: /settings/devices.json, "
                         "falling back to /devices.json)")
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (default 127.0.0.1; 0.0.0.0 to expose)")
    ap.add_argument("--port", type=int, default=8081,
                    help="TCP port for the web UI (default 8081)")
    ap.add_argument("--no-browser", action="store_true",
                    help="don't auto-open the default browser")
    args = ap.parse_args(argv)

    global INV
    INV = Inventory(_resolve_devices_path(args.devices))
    count, msg = INV.reload()
    print(f"[INIT] {msg}")
    LOG.append(msg)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"[SERVE] listening on {url}  (Ctrl+C to stop)")
    LOG.append(f"server ready on {url}")

    if not args.no_browser:
        threading.Timer(0.4, lambda: _safe_open(url)).start()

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
