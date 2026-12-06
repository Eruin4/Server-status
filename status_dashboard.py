#!/usr/bin/env python3
import hashlib
import hmac
import json
import logging
import math
import os
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from gpu_metrics import read_snapshot


LOG = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent
PROC = Path("/host/proc")
SYS = Path("/host/sys")
INDEX = (ROOT / "index.html").read_bytes()
INDEX_STAMP = hashlib.sha256(INDEX).hexdigest()[:16]
FONTS = ROOT / "fonts"
FONT_TYPES = {".woff2": "font/woff2", ".woff": "font/woff"}
TOKEN_FILE = Path(os.environ.get("MAIN_PC_TOKEN_FILE", "/run/secrets/main_pc_token"))
MAX_BODY_BYTES = 16 * 1024
# The main PC reports every 5 seconds. Three missed reports means offline.
ONLINE_SECONDS = 15
ROOM_TEMPERATURE_URL = os.environ.get("ROOM_TEMPERATURE_URL", "http://192.168.0.105/")
ROOM_SENSOR_CONFIG = Path(os.environ.get("ROOM_SENSOR_CONFIG", "/run/secrets/room_sensor"))
GPU_SAMPLE_FILE = Path(os.environ.get("GPU_SAMPLE_FILE", "/run/host-gpu/metrics.json"))

STATE_LOCK = threading.Lock()
PROBE_LOCK = threading.Lock()
PENDING_PROBES = {}
PROBE_TIMEOUT = 0.3
MAIN_PC_STATE = {"payload": None, "received_at": None, "received_monotonic": None}
MAIN_PC_HISTORY = deque(maxlen=360)
SERVER_HISTORY = deque(maxlen=360)
NETWORK_STATE = {"received": None, "transmitted": None, "sampled_monotonic": None}
ROOM_STATE = {"celsius": None, "humidity_percent": None, "sampled_monotonic": None}
FILESYSTEMS = (
    ("storage", "MAIN DATA", Path("/host/storage")),
    ("backup", "BACKUP", Path("/host/backup")),
)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def probe(key, read, default=None):
    """Bound waits and keep at most one worker per probe, even if a read hangs."""
    with PROBE_LOCK:
        pending = PENDING_PROBES.get(key)
        if pending is None:
            done, result = threading.Event(), [default]
            pending = (done, result)
            PENDING_PROBES[key] = pending

            def run():
                try:
                    result[0] = read()
                except Exception as error:
                    LOG.warning("Probe %s read failed (%s)", key, type(error).__name__)
                finally:
                    with PROBE_LOCK:
                        PENDING_PROBES.pop(key, None)
                    done.set()

            try:
                threading.Thread(target=run, daemon=True).start()
            except RuntimeError:
                LOG.warning("Unable to start probe %s worker", key)
                PENDING_PROBES.pop(key, None)
                return default
    done, result = pending
    return result[0] if done.wait(PROBE_TIMEOUT) else default


def cpu_times():
    # Guest time is already included in user/nice, so exclude the guest counters.
    values = [int(value) for value in (PROC / "stat").read_text().splitlines()[0].split()[1:9]]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


def cpu_percent():
    total_1, idle_1 = cpu_times()
    time.sleep(0.12)
    total_2, idle_2 = cpu_times()
    total_delta = total_2 - total_1
    idle_delta = idle_2 - idle_1
    if total_delta <= 0 or not 0 <= idle_delta <= total_delta:
        return None
    return round(100 * (total_delta - idle_delta) / total_delta, 1)


def memory():
    values = {}
    for line in (PROC / "meminfo").read_text().splitlines():
        key, raw = line.split(":", 1)
        values[key] = int(raw.strip().split()[0]) * 1024
    total = values["MemTotal"]
    available = values["MemAvailable"]
    if total <= 0 or not 0 <= available <= total:
        raise ValueError("invalid memory counters")
    used = total - available
    return {"total_bytes": total, "used_bytes": used, "percent": round(used * 100 / total, 1)}


def temperatures():
    readings = []
    seen = set()
    for zone in sorted((SYS / "class/thermal").glob("thermal_zone*")):
        try:
            value = float((zone / "temp").read_text().strip()) / 1000
            label = (zone / "type").read_text().strip()
            if 0 < value < 150 and (label, value) not in seen:
                readings.append({"label": label, "celsius": round(value, 1)})
                seen.add((label, value))
        except (OSError, ValueError):
            LOG.warning("Unable to read thermal zone %s", zone.name)
    for hwmon in sorted((SYS / "class/hwmon").glob("hwmon*")):
        try:
            chip = (hwmon / "name").read_text().strip()
        except OSError:
            LOG.warning("Unable to read hwmon chip name for %s", hwmon.name)
            chip = "sensor"
        for source in sorted(hwmon.glob("temp*_input")):
            try:
                value = float(source.read_text().strip()) / 1000
                label_file = source.with_name(source.name.replace("_input", "_label"))
                label = label_file.read_text().strip() if label_file.exists() else source.stem
                key = (f"{chip} {label}", value)
                if 0 < value < 150 and key not in seen:
                    readings.append({"label": key[0], "celsius": round(value, 1)})
                    seen.add(key)
            except (OSError, ValueError):
                LOG.warning("Unable to read hwmon temperature %s", source.name)
    return readings[:12]


def primary_temperature(readings):
    preferred = ("coretemp Package id 0", "x86_pkg_temp", "acpitz")
    for label in preferred:
        for reading in readings:
            if reading["label"] == label:
                return reading
    return readings[0] if readings else None


def filesystem_usage():
    result = []
    for key, label, path in FILESYSTEMS:
        def read(path=path):
            stats = os.statvfs(path)
            total = stats.f_blocks * stats.f_frsize
            available = stats.f_bavail * stats.f_frsize
            used = total - available
            return {
                "total_bytes": total,
                "used_bytes": used,
                "percent": round(used * 100 / total, 1) if total else None,
            }
        usage = probe(f"filesystem:{key}", read)
        result.append({"key": key, "label": label, **(usage or {
            "total_bytes": None, "used_bytes": None, "percent": None,
        })})
    return result


def network_totals():
    received = transmitted = 0
    try:
        lines = (PROC / "net/dev").read_text().splitlines()[2:]
        if not lines:
            return None
        for line in lines:
            interface, values = line.split(":", 1)
            interface = interface.strip()
            if interface == "lo" or interface.startswith(("docker", "br-", "veth")):
                continue
            fields = values.split()
            if int(fields[0]) < 0 or int(fields[8]) < 0:
                return None
            received += int(fields[0])
            transmitted += int(fields[8])
    except (OSError, ValueError, IndexError):
        LOG.warning("Unable to read network counters from host proc")
        return None
    return received, transmitted


def network_rates():
    totals = network_totals()
    now = time.monotonic()
    if totals is None:
        NETWORK_STATE.update(received=None, transmitted=None, sampled_monotonic=None)
        return {"received_bps": None, "transmitted_bps": None}
    received, transmitted = totals
    previous_at = NETWORK_STATE["sampled_monotonic"]
    elapsed = None if previous_at is None else max(0.001, now - previous_at)
    result = {
        "received_bps": None if elapsed is None or received < NETWORK_STATE["received"] else round((received - NETWORK_STATE["received"]) / elapsed),
        "transmitted_bps": None if elapsed is None or transmitted < NETWORK_STATE["transmitted"] else round((transmitted - NETWORK_STATE["transmitted"]) / elapsed),
    }
    NETWORK_STATE.update(received=received, transmitted=transmitted, sampled_monotonic=now)
    return result


def load_average():
    values = [float(value) for value in (PROC / "loadavg").read_text().split()[:3]]
    if len(values) != 3 or any(not math.isfinite(value) or value < 0 for value in values):
        raise ValueError("invalid load average")
    return [round(value, 2) for value in values]


def uptime_seconds():
    value = float((PROC / "uptime").read_text().split()[0])
    if not math.isfinite(value) or value < 0:
        raise ValueError("invalid uptime")
    return int(value)


def collect_server():
    load = probe("load", load_average)
    uptime = probe("uptime", uptime_seconds)
    readings = probe("temperatures", temperatures, [])
    return {
        "machine": "eruinserver",
        "cpu_percent": probe("cpu", cpu_percent),
        "memory": probe("memory", memory),
        "temperature": primary_temperature(readings),
        "temperatures": readings,
        "filesystems": filesystem_usage(),
        "network": probe("network", network_rates),
        "load_average": load,
        "uptime_seconds": uptime,
        **read_snapshot(GPU_SAMPLE_FILE),
    }


def number(value, field, minimum=0, maximum=100):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be numeric")
    try:
        value = float(value)
    except OverflowError:
        raise ValueError(f"{field} is out of range") from None
    if not minimum <= value <= maximum:
        raise ValueError(f"{field} is out of range")
    return round(value, 1)


def optional_number(value, field, minimum, maximum):
    return None if value is None else number(value, field, minimum, maximum)


def room_temperature_value(data):
    if isinstance(data, dict):
        if data.get("success") is True and isinstance(data.get("result"), list):
            for item in data["result"]:
                if isinstance(item, dict) and item.get("code") == "va_temperature":
                    return number(number(item.get("value"), "va_temperature", -300, 700) / 10,
                                  "room temperature", -30, 70)
        for key in ("temperature_celsius", "temperatureCelsius", "temperature", "temp", "celsius"):
            if key in data:
                return number(data[key], key, -30, 70)
        for key in ("data", "sensor", "room"):
            if isinstance(data.get(key), dict):
                try:
                    return room_temperature_value(data[key])
                except ValueError:
                    LOG.debug("No valid room temperature in nested field %s", key)
    if isinstance(data, (int, float)) and not isinstance(data, bool):
        return number(data, "room temperature", -30, 70)
    raise ValueError("room temperature not found")


def room_humidity_value(data):
    if isinstance(data, dict):
        if data.get("success") is True and isinstance(data.get("result"), list):
            for item in data["result"]:
                if isinstance(item, dict) and item.get("code") == "va_humidity":
                    return number(item.get("value"), "va_humidity", 0, 100)
        for key in ("humidity_percent", "humidityPercent", "humidity"):
            if key in data:
                return number(data[key], key, 0, 100)
        for key in ("data", "sensor", "room"):
            if isinstance(data.get(key), dict):
                return room_humidity_value(data[key])
    return None


def read_room_sensor(path=None, factory=None):
    """Read temperature/humidity over Tuya LAN, closing each short session."""
    info = json.loads((ROOM_SENSOR_CONFIG if path is None else Path(path)).read_text())
    if factory is None:
        import tinytuya
        factory = tinytuya.Device
    device = factory(info["id"], info["ip"], info["local_key"],
                     version=info["version"], connection_timeout=3,
                     connection_retry_limit=1)
    try:
        response = device.status()
        dps = response.get("dps") if isinstance(response, dict) else None
        if not isinstance(dps, dict):
            raise ValueError("room sensor status unavailable")
        return {
            "temperature_celsius": number(
                number(dps.get("101"), "room temperature DP", -300, 700) / 10,
                "room temperature", -30, 70),
            "humidity_percent": number(dps.get("102"), "room humidity", 0, 100),
        }
    finally:
        device.close()


def poll_room_temperature():
    while True:
        try:
            if ROOM_SENSOR_CONFIG.exists():
                reading = read_room_sensor()
            else:
                with urllib.request.urlopen(ROOM_TEMPERATURE_URL, timeout=2) as response:
                    raw = response.read(4096)
                reading = json.loads(raw)
            celsius = room_temperature_value(reading)
            humidity = room_humidity_value(reading)
            with STATE_LOCK:
                ROOM_STATE.update(celsius=celsius, humidity_percent=humidity,
                                  sampled_monotonic=time.monotonic())
        except Exception as error:
            LOG.warning("Room temperature poll failed (%s)", type(error).__name__)
        time.sleep(30 if ROOM_SENSOR_CONFIG.exists() else 10)


def room_temperature():
    with STATE_LOCK:
        value = ROOM_STATE["celsius"]
        humidity = ROOM_STATE["humidity_percent"]
        sampled = ROOM_STATE["sampled_monotonic"]
    fresh = sampled is not None and time.monotonic() - sampled < 120
    return {"celsius": value if fresh else None,
            "humidity_percent": humidity if fresh else None}


def normalize_pc_network(data):
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("network is invalid")
    def rate(keys, field):
        for key in keys:
            if key in data:
                return number(data[key], field, 0, 10**11)
        raise ValueError(f"{field} is missing")
    return {
        "received_bps": rate(("receivedBps", "receivedBytesPerSecond", "received_bps"), "network received rate"),
        "transmitted_bps": rate(("transmittedBps", "transmittedBytesPerSecond", "transmitted_bps"), "network transmitted rate"),
    }


def normalize_main_pc_payload(data):
    if not isinstance(data, dict):
        raise ValueError("payload must be an object")
    machine = data.get("machine")
    if not isinstance(machine, str) or not 1 <= len(machine) <= 64:
        raise ValueError("machine is invalid")
    memory_data = data.get("memory")
    if not isinstance(memory_data, dict):
        raise ValueError("memory is invalid")
    total = memory_data.get("totalBytes")
    used = memory_data.get("usedBytes")
    if type(total) is not int or type(used) is not int or total <= 0 or not 0 <= used <= total:
        raise ValueError("memory bytes are invalid")
    gpu = data.get("gpuPercent")
    return {
        "machine": machine,
        "sent_at": str(data.get("sentAt", ""))[:64],
        "agent_version": str(data.get("agentVersion", "unknown"))[:24],
        "cpu_percent": number(data.get("cpuPercent"), "cpuPercent"),
        "memory": {
            "total_bytes": total,
            "used_bytes": used,
            "percent": number(memory_data.get("percent"), "memory.percent"),
        },
        "gpu_percent": None if gpu is None else number(gpu, "gpuPercent"),
        "cpu_temp_celsius": optional_number(data.get("cpuTempCelsius"), "cpuTempCelsius", 0, 150),
        "gpu_temp_celsius": optional_number(data.get("gpuTempCelsius"), "gpuTempCelsius", 0, 150),
        "gpu_power_watts": optional_number(data.get("gpuPowerWatts"), "gpuPowerWatts", 0, 2000),
        "network": normalize_pc_network(data.get("network")),
    }


def accept_main_pc_payload(data):
    payload = normalize_main_pc_payload(data)
    received_at = utc_now()
    received_monotonic = time.monotonic()
    point = {
        "at": received_at,
        "cpu": payload["cpu_percent"],
        "ram": payload["memory"]["percent"],
        "gpu": payload["gpu_percent"],
        "cpu_temp": payload["cpu_temp_celsius"],
        "gpu_temp": payload["gpu_temp_celsius"],
        "gpu_power": payload["gpu_power_watts"],
        "network_down": payload["network"]["received_bps"] if payload["network"] else None,
        "network_up": payload["network"]["transmitted_bps"] if payload["network"] else None,
    }
    with STATE_LOCK:
        MAIN_PC_STATE.update(payload=payload, received_at=received_at, received_monotonic=received_monotonic)
        MAIN_PC_HISTORY.append(point)


def status_payload():
    with STATE_LOCK:
        main_pc = dict(MAIN_PC_STATE["payload"] or {})
        received_at = MAIN_PC_STATE["received_at"]
        received_monotonic = MAIN_PC_STATE["received_monotonic"]
        history = list(MAIN_PC_HISTORY)
    age = None if received_monotonic is None else round(max(0, time.monotonic() - received_monotonic), 1)
    main_pc.update({"online": age is not None and age < ONLINE_SECONDS, "age_seconds": age, "received_at": received_at})
    server = collect_server()
    point = {
        "at": utc_now(),
        "cpu": server.get("cpu_percent"),
        "ram": (server.get("memory") or {}).get("percent"),
        "temperature": server.get("temperature", {}).get("celsius") if server.get("temperature") else None,
        "gpu": server.get("gpu_percent"),
        "gpu_temp": server.get("gpu_temp_celsius"),
        "gpu_power": server.get("gpu_power_watts"),
        "gpu_vram": (server.get("gpu_memory") or {}).get("percent"),
        "network_down": (server.get("network") or {}).get("received_bps"),
        "network_up": (server.get("network") or {}).get("transmitted_bps"),
    }
    with STATE_LOCK:
        SERVER_HISTORY.append(point)
        server_history = list(SERVER_HISTORY)
    return {
        "updated_at": utc_now(),
        "main_pc": main_pc,
        "display_policy": {"online": main_pc["online"] if age is not None else None},
        "server": server,
        "room_temperature": room_temperature(),
        "history": history,
        "server_history": server_history,
    }


def configured_token():
    try:
        return TOKEN_FILE.read_text().strip()
    except (OSError, UnicodeDecodeError):
        LOG.warning("Unable to read main PC authentication token file")
        return ""


class Handler(BaseHTTPRequestHandler):
    server_version = "ServerStatus/3"
    timeout = 5

    def send_payload(self, status, content_type, payload=b""):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self.send_payload(200, "text/html; charset=utf-8", INDEX)
        elif path == "/status.json":
            payload = json.dumps(status_payload(), separators=(",", ":")).encode()
            self.send_payload(200, "application/json", payload)
        elif path == "/ui.stamp":
            self.send_payload(200, "text/plain; charset=utf-8", INDEX_STAMP.encode())
        elif path.startswith("/fonts/"):
            name = path[len("/fonts/"):].lstrip("/")
            if "/" in name or ".." in name:
                self.send_payload(404, "text/plain; charset=utf-8", b"Not found")
                return
            font = FONTS / name
            try:
                payload = font.read_bytes()
            except OSError:
                self.send_payload(404, "text/plain; charset=utf-8", b"Not found")
                return
            self.send_response(200)
            self.send_header("Content-Type", FONT_TYPES.get(font.suffix, "application/octet-stream"))
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "max-age=604800")
            self.end_headers()
            self.wfile.write(payload)
        elif path == "/health":
            self.send_payload(200, "text/plain; charset=utf-8", b"OK")
        else:
            self.send_payload(404, "text/plain; charset=utf-8", b"Not found")

    def do_POST(self):
        if self.path != "/api/v1/main-pc":
            self.send_payload(404, "text/plain; charset=utf-8", b"Not found")
            return
        token = configured_token()
        supplied = self.headers.get("Authorization", "")
        if not token or not hmac.compare_digest(supplied.encode(), f"Bearer {token}".encode()):
            self.send_payload(401, "application/json", b'{"error":"unauthorized"}')
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= MAX_BODY_BYTES:
                raise ValueError("invalid content length")
            data = json.loads(self.rfile.read(length))
            accept_main_pc_payload(data)
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as error:
            payload = json.dumps({"error": str(error)}, separators=(",", ":")).encode()
            self.send_payload(400, "application/json", payload)
            return
        self.send_payload(204, "text/plain")

    def log_message(self, *_):
        pass  # antislop: ignore - intentional override disables HTTP request logs


if __name__ == "__main__":
    threading.Thread(target=poll_room_temperature, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
