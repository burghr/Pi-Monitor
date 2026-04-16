# Pi Monitor

A lightweight dashboard for monitoring Raspberry Pis on your network. Dark mode UI, runs in Docker.

## Features

- **CPU, memory, disk, uptime, and temperature** monitoring
- **Per-volume disk breakdown** with labeled mount points and usage bars
- **Docker container status** -- auto-detected, shows running/stopped/paused with uptime
- **Pi model auto-detection** -- reads hardware model and RAM from the Pi
- **Home Assistant support** -- polls the HA REST API for Pis running HAOS (no agent needed)
- **Volume labels** -- give friendly names to ugly mount paths in the config
- **Auto-refresh** dashboard updates every 10 seconds

## Architecture

- **Dashboard** -- Docker container running a FastAPI server with a dark-mode web UI (port 8080)
- **Agent** -- Tiny Python script on each Pi, exposes metrics over HTTP (port 9101). No heavy dependencies, just `psutil`
- **Home Assistant** -- For Pis running HAOS (locked-down OS), polls the HA REST API instead

## Quick Start

### 1. Set up the agent on each normal Pi

Copy the `agent/` folder to each Pi and run:

```bash
cd agent
sudo bash install.sh
```

This installs a systemd service that starts automatically on boot.

Verify it's working:
```bash
curl http://localhost:9101/metrics
```

**Note:** If `psutil` is already installed, the script skips the pip install. If the Pi has Docker, the agent auto-detects it and reports container status (the systemd service gets the docker group automatically).

### 2. Set up the Home Assistant Pi

No agent install needed. Instead:

1. In Home Assistant, add the **System Monitor** integration:
   - Settings -> Devices & Services -> Add Integration -> System Monitor
   - Enable these sensors (they may be disabled by default):
     - `sensor.system_monitor_processor_use`
     - `sensor.system_monitor_memory_usage`
     - `sensor.system_monitor_disk_usage`
     - `sensor.system_monitor_disk_use`
     - `sensor.system_monitor_processor_temperature`
     - `sensor.system_monitor_last_boot`

2. Generate a Long-Lived Access Token:
   - Click your profile (bottom-left) -> Long-Lived Access Tokens -> Create Token
   - Copy the token

3. Add it to `server/config.yaml` (see below)

**Note:** HA OS reports temperature in Fahrenheit -- the dashboard converts to Celsius automatically.

### 3. Configure and run the dashboard

Edit `server/config.yaml` with your Pi IPs and HA token:

```yaml
poll_interval: 30

# Optional: friendly names for volume mount paths
volume_labels:
  "/srv/dev-disk-by-uuid-xxxxxxxx": "NAS-Storage"

hosts:
  - name: "Pi 1"
    type: agent
    host: "192.168.1.100"
    port: 9101

  - name: "Home Assistant"
    type: homeassistant
    host: "192.168.1.102"
    port: 8123
    access_token: "YOUR_TOKEN_HERE"
    ssl: false
    model: "Pi 4 (8GB)"
```

Then start the dashboard:

```bash
docker compose up -d
```

Open `http://localhost:8080` in your browser.

### Changing the dashboard port

If port 8080 is already in use, change the left side of the port mapping in `docker-compose.yml`:

```yaml
ports:
  - "9090:8080"
```

## Updating config

The config file is mounted as a volume, so you can edit `server/config.yaml` without rebuilding. Changes take effect within the poll interval (30 seconds by default).

If you change the Python code or HTML, rebuild:

```bash
docker compose up -d --build
```

## Updating the agent

After updating `agent/pi_agent.py`, copy it to each Pi and restart:

```bash
sudo cp pi_agent.py /opt/pi-monitor-agent/pi_agent.py
sudo systemctl restart pi-monitor-agent
```

## Monitoring the Docker host Pi

You can monitor the Pi running the dashboard itself. Install the agent on it and use the Pi's LAN IP in config.yaml (not `localhost`, since the dashboard runs inside Docker).

## Uninstalling the agent

On each Pi:

```bash
sudo systemctl stop pi-monitor-agent
sudo systemctl disable pi-monitor-agent
sudo rm /etc/systemd/system/pi-monitor-agent.service
sudo rm -rf /opt/pi-monitor-agent
```

## Tech Stack

- **Dashboard:** Python, FastAPI, vanilla HTML/CSS/JS
- **Agent:** Python, psutil
- **Deployment:** Docker
