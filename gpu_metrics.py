#!/usr/bin/env python3
"""Read NVIDIA telemetry on the host and share an atomic snapshot with Docker."""
import argparse
import csv
import json
import logging
import math
import os
import subprocess
import time
from pathlib import Path


LOG = logging.getLogger(__name__)
FIELDS = ("uuid", "name", "utilization.gpu", "memory.used", "memory.total",
          "temperature.gpu", "power.draw", "power.limit")


def metric(value, maximum):
    if value in (None, "N/A", "[N/A]", "[Not Supported]"):
        return None
    if isinstance(value, bool):
        raise ValueError("GPU metric must be numeric")
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= maximum:
        raise ValueError("GPU metric out of range")
    return round(number, 2)


def normalize_gpu(data):
    if not isinstance(data, dict):
        raise ValueError("GPU snapshot must be an object")
    memory = data.get("gpu_memory")
    if memory is not None:
        used, total = memory["used_bytes"], memory["total_bytes"]
        if type(used) is not int or type(total) is not int or not 0 <= used <= total or total <= 0:
            raise ValueError("GPU memory bytes are invalid")
        memory = {"used_bytes": used, "total_bytes": total, "percent": round(100 * used / total, 1)}
    return {
        "gpu_name": str(data.get("gpu_name", ""))[:128],
        "gpu_uuid": str(data.get("gpu_uuid", ""))[:128],
        "gpu_percent": metric(data.get("gpu_percent"), 100),
        "gpu_temp_celsius": metric(data.get("gpu_temp_celsius"), 150),
        "gpu_power_watts": metric(data.get("gpu_power_watts"), 2000),
        "gpu_power_limit_watts": metric(data.get("gpu_power_limit_watts"), 2000),
        "gpu_memory": memory,
    }


def parse_nvidia_csv(output):
    rows = list(csv.reader(output.strip().splitlines(), skipinitialspace=True))
    if len(rows) != 1 or len(rows[0]) != len(FIELDS):
        raise ValueError("Expected one NVIDIA GPU telemetry row")
    uuid, name, load, used, total, temperature, power, limit = (v.strip() for v in rows[0])
    used, total = metric(used, 1048576), metric(total, 1048576)
    memory = None if used is None or total is None else {
        "used_bytes": int(used * 1048576), "total_bytes": int(total * 1048576),
    }
    return normalize_gpu({
        "gpu_uuid": uuid, "gpu_name": name, "gpu_percent": load,
        "gpu_temp_celsius": temperature, "gpu_power_watts": power,
        "gpu_power_limit_watts": limit, "gpu_memory": memory,
    })


def read_snapshot(path, max_age=10):
    try:
        data = json.loads(Path(path).read_text())
        sampled = data["sampled_at"]
        if isinstance(sampled, bool) or not isinstance(sampled, (int, float)):
            raise ValueError("Invalid GPU snapshot timestamp")
        age = time.time() - sampled
        if not math.isfinite(age) or not -5 <= age <= max_age:
            return {}  # Expired data must not look like a current sensor reading.
        return normalize_gpu(data["gpu"]) if data["gpu"] is not None else {}
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        LOG.debug("GPU snapshot unavailable (%s)", type(error).__name__)
        return {}


def collect_once(output, device):
    gpu = None
    try:
        result = subprocess.run([
            "nvidia-smi", "-i", device, "--query-gpu=" + ",".join(FIELDS),
            "--format=csv,noheader,nounits",
        ], check=True, capture_output=True, text=True, timeout=2)
        gpu = parse_nvidia_csv(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        LOG.warning("NVIDIA telemetry query unavailable (%s)", type(error).__name__)
    output = Path(output)
    temporary = output.with_name(f".{output.name}.{os.getpid()}.tmp")
    with temporary.open("w") as stream:
        os.chmod(temporary, 0o600)
        json.dump({"sampled_at": time.time(), "gpu": gpu}, stream, allow_nan=False)
    temporary.replace(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--device", default="0000:01:00.0")
    parser.add_argument("--interval", type=float, default=3)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval < 1:
        parser.error("interval must be at least one second")
    logging.basicConfig(level=logging.INFO)
    while True:
        started = time.monotonic()
        collect_once(args.output, args.device)
        if args.once:
            break
        time.sleep(max(0, args.interval - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
