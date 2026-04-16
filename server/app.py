"""Pi Monitor Server — polls agents and Home Assistant for system metrics."""

import asyncio
import time
from pathlib import Path

import httpx
import yaml
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="Pi Monitor")

BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.yaml"

# In-memory metrics store: { host_name: { metrics_dict } }
metrics_store: dict[str, dict] = {}


def load_config() -> dict:
    with open(CONFIG_PATH, "r") as f:
        return yaml.safe_load(f)


async def poll_agent(client: httpx.AsyncClient, host_cfg: dict) -> dict | None:
    """Poll a Pi running the lightweight agent."""
    url = f"http://{host_cfg['host']}:{host_cfg.get('port', 9101)}/metrics"
    try:
        resp = await client.get(url, timeout=10)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


async def poll_homeassistant(client: httpx.AsyncClient, host_cfg: dict) -> dict | None:
    """Poll Home Assistant's API for system metrics.

    Requires the 'systemmonitor' integration enabled in HA and a long-lived
    access token. Reads sensor entities like:
      sensor.processor_use, sensor.memory_use_percent,
      sensor.disk_use_percent, sensor.last_boot
    """
    scheme = "https" if host_cfg.get("ssl") else "http"
    base = f"{scheme}://{host_cfg['host']}:{host_cfg.get('port', 8123)}"
    token = host_cfg.get("access_token", "")
    headers = {"Authorization": f"Bearer {token}"}

    # Map of HA entity_id -> our metric key
    sensor_map = {
        "sensor.system_monitor_processor_use": "cpu_percent",
        "sensor.system_monitor_memory_usage": "memory_percent",
        "sensor.system_monitor_processor_temperature": "cpu_temp_c",
        "sensor.system_monitor_last_boot": "last_boot",
    }

    # Disk sensors
    disk_usage_sensor = "sensor.system_monitor_disk_usage"  # percentage
    disk_use_sensor = "sensor.system_monitor_disk_use"      # GiB used

    metrics = {
        "hostname": host_cfg["name"],
        "timestamp": int(time.time()),
    }

    try:
        for entity_id, key in sensor_map.items():
            url = f"{base}/api/states/{entity_id}"
            resp = await client.get(url, headers=headers, timeout=10)
            if resp.status_code == 200:
                state = resp.json().get("state")
                if state and state not in ("unknown", "unavailable"):
                    if key == "last_boot":
                        from datetime import datetime, timezone
                        boot = datetime.fromisoformat(state.replace("Z", "+00:00"))
                        metrics["uptime_seconds"] = int(
                            (datetime.now(timezone.utc) - boot).total_seconds()
                        )
                    elif key == "cpu_temp_c":
                        # HA reports in Fahrenheit, convert to Celsius
                        metrics[key] = round((float(state) - 32) * 5 / 9, 1)
                    else:
                        metrics[key] = float(state)

        # Fetch disk usage (percent + GiB)
        disk_pct = None
        disk_used = None

        url = f"{base}/api/states/{disk_usage_sensor}"
        resp = await client.get(url, headers=headers, timeout=10)
        if resp.status_code == 200:
            state = resp.json().get("state")
            if state and state not in ("unknown", "unavailable"):
                disk_pct = float(state)

        url = f"{base}/api/states/{disk_use_sensor}"
        resp = await client.get(url, headers=headers, timeout=10)
        if resp.status_code == 200:
            state = resp.json().get("state")
            if state and state not in ("unknown", "unavailable"):
                disk_used = round(float(state), 2)

        if disk_pct is not None:
            metrics["disk_percent"] = disk_pct
            total_gb = round(disk_used / (disk_pct / 100), 2) if disk_used and disk_pct > 0 else None
            metrics["volumes"] = [{
                "mount": "/",
                "device": "HA OS",
                "fstype": "",
                "total_gb": total_gb,
                "used_gb": disk_used,
                "percent": disk_pct,
            }]

        # Fill in defaults for missing values
        metrics.setdefault("cpu_percent", 0)
        metrics.setdefault("memory_percent", 0)
        metrics.setdefault("disk_percent", 0)
        metrics.setdefault("cpu_temp_c", None)
        metrics.setdefault("uptime_seconds", 0)
        metrics.setdefault("memory_total_gb", None)
        metrics.setdefault("memory_used_gb", None)
        metrics.setdefault("disk_total_gb", None)
        metrics.setdefault("disk_used_gb", None)

        return metrics
    except Exception:
        return None


async def poll_all():
    """Poll all configured hosts once."""
    config = load_config()
    async with httpx.AsyncClient() as client:
        for host_cfg in config.get("hosts", []):
            name = host_cfg["name"]
            host_type = host_cfg.get("type", "agent")

            if host_type == "homeassistant":
                data = await poll_homeassistant(client, host_cfg)
            else:
                data = await poll_agent(client, host_cfg)

            if data:
                data["status"] = "online"
                data["_type"] = host_type
                # Apply manual model from config if not reported by agent
                if "model" in host_cfg and not data.get("model"):
                    data["model"] = host_cfg["model"]
                # Apply friendly volume labels from config
                volume_labels = config.get("volume_labels", {})
                if volume_labels and "volumes" in data:
                    for vol in data["volumes"]:
                        if vol["mount"] in volume_labels:
                            vol["label"] = volume_labels[vol["mount"]]
            else:
                data = metrics_store.get(name, {"hostname": name, "_type": host_type})
                data["status"] = "offline"

            data["name"] = name
            metrics_store[name] = data


async def polling_loop():
    """Background task that polls all hosts on an interval."""
    config = load_config()
    interval = config.get("poll_interval", 30)
    while True:
        await poll_all()
        await asyncio.sleep(interval)


@app.on_event("startup")
async def startup():
    asyncio.create_task(polling_loop())


@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = BASE_DIR / "static" / "index.html"
    return HTMLResponse(html_path.read_text())


@app.get("/api/metrics")
async def api_metrics():
    """Return current metrics for all hosts."""
    return list(metrics_store.values())


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
