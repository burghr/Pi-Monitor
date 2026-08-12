#!/usr/bin/env python3
"""Lightweight monitoring agent for Raspberry Pi.

Exposes system metrics over HTTP on port 9101.
Install psutil: pip3 install psutil

If Docker is present, a background thread periodically compares each local
image digest against its registry (the same check `docker compose pull` does)
and reports whether a newer image is available.
"""

import json
import platform
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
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


# --- Docker image update checks -------------------------------------------
#
# Refreshed by a background thread so /metrics never waits on a registry.
# Works anonymously against public registries (Docker Hub, ghcr.io, lscr.io,
# quay.io, ...); private images just report update_available = null.

UPDATE_CHECK_INTERVAL = 6 * 3600

REGISTRY_ACCEPT = ", ".join([
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
])

# image ref -> {"version": str|None, "update_available": bool|None}
_image_info: dict = {}
_image_info_lock = threading.Lock()


def parse_image_ref(image):
    """Split an image ref into (registry, repository, tag).

    Returns None for digest-pinned refs (name@sha256:...) since those can
    never have an update by definition.
    """
    if "@" in image:
        return None

    registry = ""
    remainder = image
    first, _, rest = image.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, remainder = first, rest

    if ":" in remainder.rsplit("/", 1)[-1]:
        remainder, _, tag = remainder.rpartition(":")
    else:
        tag = "latest"

    if registry in ("", "docker.io", "index.docker.io"):
        registry = "registry-1.docker.io"
        if "/" not in remainder:
            remainder = "library/" + remainder

    return registry, remainder, tag


def _fetch_bearer_token(www_auth):
    """Get an anonymous pull token from the auth server a registry points at."""
    fields = dict(re.findall(r'(\w+)="([^"]*)"', www_auth))
    realm = fields.get("realm", "")
    if not realm.startswith("http"):
        return None
    params = {k: fields[k] for k in ("service", "scope") if k in fields}
    url = realm + ("?" + urllib.parse.urlencode(params) if params else "")
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            payload = json.loads(resp.read())
        return payload.get("token") or payload.get("access_token")
    except (urllib.error.URLError, ValueError, OSError):
        return None


def fetch_remote_digest(registry, repo, tag):
    """HEAD the manifest for a tag and return its digest (no download).

    Docker Hub does not count HEAD manifest requests against pull limits.
    """
    url = f"https://{registry}/v2/{repo}/manifests/{tag}"
    headers = {"Accept": REGISTRY_ACCEPT}
    for attempt in (1, 2):
        req = urllib.request.Request(url, method="HEAD", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.headers.get("Docker-Content-Digest")
        except urllib.error.HTTPError as e:
            if attempt == 1 and e.code == 401:
                token = _fetch_bearer_token(e.headers.get("WWW-Authenticate", ""))
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                    continue
            return None
        except (urllib.error.URLError, OSError):
            return None
    return None


def inspect_local_image(image):
    """Return (repo_digests, oci_version_label) for a local image."""
    try:
        result = subprocess.run(
            [
                "docker", "image", "inspect", "--format",
                '{{json .RepoDigests}}\t{{index .Config.Labels "org.opencontainers.image.version"}}',
                image,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return [], None
    if result.returncode != 0:
        return [], None

    digests_json, _, label = result.stdout.strip().partition("\t")
    try:
        digests = json.loads(digests_json) or []
    except ValueError:
        digests = []
    return digests, label.strip() or None


def check_image(image):
    """Build the version/update info dict for one image ref."""
    parsed = parse_image_ref(image)
    digests, label = inspect_local_image(image)

    # Prefer a meaningful tag; fall back to the OCI version label when the
    # tag is just "latest"/"stable" (or the ref is digest-pinned).
    tag = parsed[2] if parsed else None
    if tag and tag not in ("latest", "stable"):
        version = tag
    else:
        version = label or tag

    info = {"version": version, "update_available": None}
    if not parsed or not digests:
        # Digest-pinned, locally built, or unknown image: nothing to compare.
        return info

    local = {d.split("@", 1)[1] for d in digests if "@" in d}
    remote = fetch_remote_digest(*parsed)
    if remote and local:
        info["update_available"] = remote not in local
    return info


def update_check_loop():
    """Background thread: refresh version/update info for all container images."""
    while True:
        if shutil.which("docker"):
            try:
                result = subprocess.run(
                    ["docker", "ps", "-a", "--format", "{{.Image}}"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                images = (
                    sorted(set(result.stdout.strip().splitlines()))
                    if result.returncode == 0 else []
                )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
                images = []

            fresh = {img: check_image(img) for img in images if img}
            with _image_info_lock:
                _image_info.clear()
                _image_info.update(fresh)

        time.sleep(UPDATE_CHECK_INTERVAL)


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

        with _image_info_lock:
            image_info = dict(_image_info)

        containers = []
        for line in result.stdout.strip().splitlines():
            parts = line.split("\t")
            if len(parts) >= 4:
                entry = {
                    "name": parts[0],
                    "image": parts[1],
                    "state": parts[2],   # running, exited, paused, etc.
                    "status": parts[3],  # e.g. "Up 3 days", "Exited (0) 2 hours ago"
                }
                info = image_info.get(parts[1])
                if info:
                    entry["version"] = info["version"]
                    entry["update_available"] = info["update_available"]
                containers.append(entry)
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


# --- Software RAID -------------------------------------------------------
#
# Parsed from /proc/mdstat, which is world-readable and reflects the host
# kernel's md state. Hosts with no md arrays report nothing at all.

MDSTAT_PATH = "/proc/mdstat"

# "6000798720 blocks super 1.2 512k chunk, algorithm 2 [4/3] [UU_U]"
RAID_COUNT_RE = re.compile(r"\[(\d+)/(\d+)\]")
RAID_FLAGS_RE = re.compile(r"\[([U_]+)\]")

# "[====>....]  recovery = 49.9% (999728640/2000266240) finish=80.6min speed=206865K/sec"
RAID_SYNC_RE = re.compile(r"\b(recovery|resync|reshape|check|repair)\s*=\s*([\d.]+)%")
RAID_FINISH_RE = re.compile(r"finish=([\d.]+)min")
RAID_SPEED_RE = re.compile(r"speed=(\d+)K/sec")

# "sdc[2]", "sdd[3](S)", "sda[0](F)"
RAID_MEMBER_RE = re.compile(r"^(.+?)\[(\d+)\]((?:\([A-Z]\))*)$")


def _parse_md_header(line):
    """Parse an "md0 : active raid5 sdc[2] sdd[3] ..." line."""
    name, _, rest = line.partition(":")
    tokens = rest.split()
    if not tokens:
        return None

    array = {
        "name": name.strip(),
        "status": tokens[0],          # active / inactive
        "level": None,
        "members": [],
        "failed": [],
        "spares": [],
    }

    for token in tokens[1:]:
        # "(auto-read-only)" and friends sit between status and level.
        if token.startswith("("):
            continue
        match = RAID_MEMBER_RE.match(token)
        if not match:
            # First non-member token is the raid level.
            if array["level"] is None:
                array["level"] = token
            continue
        dev, _slot, flags = match.groups()
        array["members"].append(dev)
        if "(F)" in flags:
            array["failed"].append(dev)
        elif "(S)" in flags:
            array["spares"].append(dev)

    return array


def get_raid_arrays():
    """Summarize every md array on this host, or None if there are none."""
    try:
        with open(MDSTAT_PATH, "r") as f:
            content = f.read()
    except (FileNotFoundError, PermissionError, OSError):
        return None

    arrays = []
    current = None

    for line in content.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            # A new array block, or a header line we don't care about.
            current = _parse_md_header(line) if line.startswith("md") else None
            if current:
                arrays.append(current)
            continue
        if current is None:
            continue

        # Continuation lines: the geometry line, then optional sync/bitmap.
        count = RAID_COUNT_RE.search(line)
        if count:
            current["devices_total"] = int(count.group(1))
            current["devices_active"] = int(count.group(2))
        flags = RAID_FLAGS_RE.search(line)
        if flags:
            current["flags"] = flags.group(1)

        sync = RAID_SYNC_RE.search(line)
        if sync:
            finish = RAID_FINISH_RE.search(line)
            speed = RAID_SPEED_RE.search(line)
            current["sync"] = {
                "action": sync.group(1),
                "percent": float(sync.group(2)),
                "finish_min": float(finish.group(1)) if finish else None,
                "speed_mb_s": round(int(speed.group(1)) / 1024, 1) if speed else None,
            }

    for array in arrays:
        flags = array.get("flags", "")
        total = array.get("devices_total")
        active = array.get("devices_active")

        # The position of each "_" in the flags string is the raid slot that
        # has no device in it, which is what you want to know at 3am.
        array["missing_slots"] = [i for i, c in enumerate(flags) if c == "_"]

        if array["status"] != "active":
            array["state"] = "inactive"
        elif array["failed"] or "_" in flags:
            array["state"] = "degraded"
        elif total is not None and active is not None and active < total:
            array["state"] = "degraded"
        else:
            array["state"] = "clean"

        array.setdefault("flags", None)
        array.setdefault("sync", None)
        array.setdefault("devices_total", None)
        array.setdefault("devices_active", None)

    return arrays or None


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

    raid = get_raid_arrays()
    if raid is not None:
        data["raid"] = raid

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
    threading.Thread(target=update_check_loop, daemon=True).start()
    server = HTTPServer(("0.0.0.0", port), MetricsHandler)
    print(f"Pi monitor agent running on port {port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()


if __name__ == "__main__":
    main()
