#!/usr/bin/env python3
"""Lightweight monitoring agent for Raspberry Pi.

Exposes system metrics over HTTP on port 9101.
Install psutil: pip3 install psutil
"""

import json
import platform
import shutil
import subprocess
import time
from http.server import HTTPServer, BaseHTTPRequestHandler

import psutil


BOOT_TIME = psutil.boot_time()


def get_pi_model():
    """Read the Pi model from device tree and format it with RAM."""
    model = None
    try:
        with open("/proc/device-tree/model", "r") as f:
            model = f.read().strip().rstrip("\x00")
    except FileNotFoundError:
        return None

    # Simplify "Raspberry Pi 4 Model B Rev 1.4" -> "Pi 4"
    # or "Raspberry Pi 5 Model B Rev 1.0" -> "Pi 5"
    if model:
        import re
        match = re.search(r"Raspberry Pi (\d+)", model)
        short = f"Pi {match.group(1)}" if match else model

        # Append total RAM
        mem_gb = round(psutil.virtual_memory().total / (1024**3))
        return f"{short} ({mem_gb}GB)"

    return None


def get_cpu_temperature():
    """Read CPU temperature (Raspberry Pi specific)."""
    try:
        temps = psutil.sensors_temperatures()
        if "cpu_thermal" in temps:
            return temps["cpu_thermal"][0].current
    except (AttributeError, IndexError, KeyError):
        pass
    # Fallback: read directly from sysfs
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
            return int(f.read().strip()) / 1000.0
    except (FileNotFoundError, ValueError):
        return None


def get_docker_containers():
    """List Docker containers if Docker is available on this host."""
    if not shutil.which("docker"):
        return None

    try:
        result = subprocess.run(
            [
                "docker", "ps", "-a",
                "--format", "{{.Names}}\t{{.Image}}\t{{.State}}\t{{.Status}}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return None

        containers = []
        for line in result.stdout.strip().splitlines():
            parts = line.split("\t")
            if len(parts) >= 4:
                containers.append({
                    "name": parts[0],
                    "image": parts[1],
                    "state": parts[2],   # running, exited, paused, etc.
                    "status": parts[3],  # e.g. "Up 3 days", "Exited (0) 2 hours ago"
                })
        return containers
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None


def get_disk_volumes():
    """Get all real mounted volumes (skip virtual/snap filesystems)."""
    skip_fs = {"tmpfs", "devtmpfs", "squashfs", "overlay", "devfs"}
    skip_mnt = {"/boot", "/boot/firmware", "/boot/efi"}
    volumes = []
    seen_devices = set()

    for part in psutil.disk_partitions(all=False):
        if part.fstype in skip_fs:
            continue
        if part.mountpoint in skip_mnt:
            continue
        if part.device in seen_devices:
            continue
        seen_devices.add(part.device)

        try:
            usage = psutil.disk_usage(part.mountpoint)
            volumes.append({
                "mount": part.mountpoint,
                "device": part.device,
                "fstype": part.fstype,
                "total_gb": round(usage.total / (1024**3), 2),
                "used_gb": round(usage.used / (1024**3), 2),
                "percent": usage.percent,
            })
        except PermissionError:
            continue

    return volumes


def collect_metrics():
    """Collect all system metrics."""
    mem = psutil.virtual_memory()
    uptime_seconds = time.time() - BOOT_TIME
    volumes = get_disk_volumes()

    # Keep top-level disk_percent for the main gauge (use root or largest volume)
    root_vol = next((v for v in volumes if v["mount"] == "/"), volumes[0] if volumes else None)

    data = {
        "hostname": platform.node(),
        "model": get_pi_model(),
        "cpu_percent": psutil.cpu_percent(interval=1),
        "memory_total_gb": round(mem.total / (1024**3), 2),
        "memory_used_gb": round(mem.used / (1024**3), 2),
        "memory_percent": mem.percent,
        "disk_total_gb": root_vol["total_gb"] if root_vol else 0,
        "disk_used_gb": root_vol["used_gb"] if root_vol else 0,
        "disk_percent": root_vol["percent"] if root_vol else 0,
        "volumes": volumes,
        "uptime_seconds": int(uptime_seconds),
        "cpu_temp_c": get_cpu_temperature(),
        "timestamp": int(time.time()),
    }

    containers = get_docker_containers()
    if containers is not None:
        data["containers"] = containers

    return data


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/metrics":
            data = collect_metrics()
            payload = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.write(payload)
        elif self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.write(b"ok")
        else:
            self.send_response(404)
            self.end_headers()

    def write(self, data):
        self.wfile.write(data)

    def log_message(self, format, *args):
        # Suppress default logging noise
        pass


def main():
    port = 9101
    server = HTTPServer(("0.0.0.0", port), MetricsHandler)
    print(f"Pi monitor agent running on port {port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()


if __name__ == "__main__":
    main()
