#!/usr/bin/env python3
"""Lightweight monitoring agent for OpenWrt routers.

Exposes system metrics over HTTP on port 9101, in the same JSON shape the
Pi agent uses, so the dashboard treats it as a normal `type: agent` host.

Stdlib only. Everything is read straight from /proc and statvfs, so the only
dependency on the router is the Python interpreter itself (`python3-light`).
No psutil, no systemd, no Docker.
"""

import json
import os
import socket
import sys
import time


SKIP_FS = {
    "tmpfs", "devtmpfs", "ramfs", "proc", "sysfs", "debugfs", "devpts",
    "cgroup", "cgroup2", "pstore", "bpf", "tracefs", "mqueue", "configfs",
    "squashfs", "nsfs", "fusectl", "efivarfs", "autofs", "binfmt_misc",
}

# Pseudo/read-only mounts a router user does not care about. The writable
# flash shows up as the overlay mounted at "/", which we keep.
SKIP_MNT = {"/rom", "/tmp", "/dev", "/proc", "/sys", "/overlay"}


def get_model(mem_total_bytes):
    """Read the board model OpenWrt writes to /tmp/sysinfo, append RAM."""
    name = None
    for path in ("/tmp/sysinfo/model", "/proc/device-tree/model"):
        try:
            with open(path, "r") as f:
                name = f.read().strip().rstrip("\x00")
            if name:
                break
        except OSError:
            continue

    if not name:
        return None

    mem_mb = round(mem_total_bytes / (1024 * 1024))
    if mem_mb >= 1024:
        return f"{name} ({round(mem_mb / 1024)}GB)"
    return f"{name} ({mem_mb}MB)"


def _cpu_times():
    """Return (total_jiffies, idle_jiffies) from the aggregate /proc/stat line."""
    with open("/proc/stat", "r") as f:
        fields = [int(x) for x in f.readline().split()[1:]]
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)  # idle + iowait
    return sum(fields), idle


def get_cpu_percent(interval=1.0):
    """Busy percentage sampled across `interval` seconds."""
    try:
        total1, idle1 = _cpu_times()
        time.sleep(interval)
        total2, idle2 = _cpu_times()
    except (OSError, ValueError, IndexError):
        return 0.0

    dt = total2 - total1
    di = idle2 - idle1
    if dt <= 0:
        return 0.0
    return round((1 - di / dt) * 100, 1)


def get_memory():
    """Return (total_bytes, used_bytes, percent) from /proc/meminfo."""
    info = {}
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                key, _, value = line.partition(":")
                info[key.strip()] = int(value.split()[0]) * 1024  # kB -> bytes
    except OSError:
        return 0, 0, 0

    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable")
    if avail is None:  # very old kernels
        avail = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)

    used = total - avail
    percent = round(used / total * 100, 1) if total else 0
    return total, used, percent


def get_uptime():
    try:
        with open("/proc/uptime", "r") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError):
        return 0.0


def get_load_avg():
    try:
        with open("/proc/loadavg", "r") as f:
            return [float(x) for x in f.read().split()[:3]]
    except (OSError, ValueError):
        return None


def get_cpu_temperature():
    """Read the first thermal zone. Many routers have no sensor -> None."""
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
            return round(int(f.read().strip()) / 1000.0, 1)
    except (FileNotFoundError, ValueError):
        return None


def _unescape_mount(path):
    """/proc/mounts encodes spaces etc. as octal escapes like \\040."""
    try:
        return path.encode("latin-1").decode("unicode_escape")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return path


def get_disk_volumes():
    """Real writable filesystems: the overlay at / plus any USB/external mounts."""
    volumes = []
    seen_devices = set()

    try:
        with open("/proc/mounts", "r") as f:
            lines = f.read().splitlines()
    except OSError:
        return volumes

    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        device, mount, fstype = parts[0], _unescape_mount(parts[1]), parts[2]

        if fstype in SKIP_FS or mount in SKIP_MNT or device in seen_devices:
            continue
        seen_devices.add(device)

        try:
            st = os.statvfs(mount)
        except OSError:
            continue

        total = st.f_blocks * st.f_frsize
        avail = st.f_bavail * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        if total == 0:
            continue

        volumes.append({
            "mount": mount,
            "device": device,
            "fstype": fstype,
            "total_gb": round(total / (1024**3), 2),
            "used_gb": round(used / (1024**3), 2),
            "percent": round(used / (used + avail) * 100, 1) if (used + avail) else 0,
        })

    return volumes


def collect_metrics():
    """Collect all system metrics in the dashboard's expected shape."""
    mem_total, mem_used, mem_percent = get_memory()
    volumes = get_disk_volumes()
    root_vol = next((v for v in volumes if v["mount"] == "/"), None)
    if root_vol is None and volumes:
        root_vol = volumes[0]

    return {
        "hostname": socket.gethostname(),
        "model": get_model(mem_total),
        "cpu_percent": get_cpu_percent(1.0),
        "memory_total_gb": round(mem_total / (1024**3), 2),
        "memory_used_gb": round(mem_used / (1024**3), 2),
        "memory_percent": mem_percent,
        "disk_total_gb": root_vol["total_gb"] if root_vol else 0,
        "disk_used_gb": root_vol["used_gb"] if root_vol else 0,
        "disk_percent": root_vol["percent"] if root_vol else 0,
        "volumes": volumes,
        "uptime_seconds": int(get_uptime()),
        "cpu_temp_c": get_cpu_temperature(),
        "load_avg": get_load_avg(),
        "timestamp": int(time.time()),
    }


# --- Minimal HTTP server ---------------------------------------------------
#
# A tiny hand-rolled server instead of http.server, so the only package
# needed is python3-light. It answers GET /metrics and GET /health, one
# connection at a time (a monitor polled every 30s needs no concurrency).

def _respond(conn, code, content_type, body):
    reason = {200: "OK", 404: "Not Found"}.get(code, "OK")
    headers = (
        f"HTTP/1.1 {code} {reason}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Access-Control-Allow-Origin: *\r\n"
        "Connection: close\r\n\r\n"
    ).encode()
    conn.sendall(headers + body)


def _handle(conn):
    conn.settimeout(5)
    try:
        data = conn.recv(4096)
        if not data:
            return
        request_line = data.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        fields = request_line.split()
        path = fields[1] if len(fields) >= 2 else "/"

        if path == "/metrics":
            _respond(conn, 200, "application/json", json.dumps(collect_metrics()).encode())
        elif path == "/health":
            _respond(conn, 200, "text/plain", b"ok")
        else:
            _respond(conn, 404, "text/plain", b"not found")
    except (OSError, ValueError):
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _parse_bind(argv):
    """Address to listen on, from `--bind ADDR`.

    The init script resolves the selected LAN IP and passes it here. The
    default is loopback, not 0.0.0.0, so a launch with no address fails closed
    (unreachable) rather than open (exposed on the WAN interface).
    """
    if "--bind" in argv:
        i = argv.index("--bind")
        if i + 1 < len(argv):
            return argv[i + 1]
    return "127.0.0.1"


def main():
    port = 9101
    bind = _parse_bind(sys.argv[1:])

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    # At boot the LAN interface may not have its address yet. Retry the bind so
    # procd does not have to crash-respawn the agent just to win that race.
    for attempt in range(30):
        try:
            server.bind((bind, port))
            break
        except OSError:
            if attempt == 29:
                raise
            time.sleep(2)

    server.listen(8)
    print(f"OpenWrt monitor agent listening on {bind}:{port}")
    try:
        while True:
            conn, _ = server.accept()
            _handle(conn)
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        server.close()


if __name__ == "__main__":
    main()
