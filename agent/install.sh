#!/bin/bash
# Install the Pi Monitor agent on a Raspberry Pi.
# Run as: sudo bash install.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR="/opt/pi-monitor-agent"
SERVICE_NAME="pi-monitor-agent"

echo "=== Pi Monitor Agent Installer ==="

# Install psutil (skip if already available)
if python3 -c "import psutil" 2>/dev/null; then
    echo "psutil already installed, skipping."
else
    echo "Installing dependencies..."
    pip3 install --timeout 15 psutil 2>/dev/null || pip install --timeout 15 psutil 2>/dev/null || {
        echo "ERROR: Failed to install psutil. Install it manually: pip3 install psutil"
        exit 1
    }
fi

# Copy agent script
echo "Installing agent to ${INSTALL_DIR}..."
mkdir -p "$INSTALL_DIR"
cp "$SCRIPT_DIR/pi_agent.py" "$INSTALL_DIR/pi_agent.py"
chmod +x "$INSTALL_DIR/pi_agent.py"

# If Docker is installed, figure out the group so the agent can list containers
DOCKER_GROUP=""
if command -v docker &>/dev/null; then
    DOCKER_GROUP="$(stat -c '%G' /var/run/docker.sock 2>/dev/null || echo docker)"
    echo "Docker detected — agent will run with group '${DOCKER_GROUP}' for container monitoring."
fi

# Create systemd service
echo "Creating systemd service..."
cat > /etc/systemd/system/${SERVICE_NAME}.service <<EOF
[Unit]
Description=Pi Monitor Agent
After=network.target docker.service
Wants=docker.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${INSTALL_DIR}/pi_agent.py
Restart=always
RestartSec=10
${DOCKER_GROUP:+SupplementaryGroups=${DOCKER_GROUP}}

[Install]
WantedBy=multi-user.target
EOF

# Enable and start
systemctl daemon-reload
systemctl enable "$SERVICE_NAME"
systemctl start "$SERVICE_NAME"

echo ""
echo "Done! Agent is running on port 9101."
echo "Check status: sudo systemctl status ${SERVICE_NAME}"
