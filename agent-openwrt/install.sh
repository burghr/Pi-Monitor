#!/bin/sh
# Install the OpenWrt monitor agent on a router.
# Run over SSH as root: sh install.sh [bind-ip]
#
# With no argument it lists the router's addresses and asks which one to serve
# on. Pass an IP to skip the prompt (useful for scripted installs).

set -e

# Capture the optional bind-IP argument before `set --` reuses the positionals.
ARG_IP="$1"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR="/usr/lib/pi-monitor-agent"
SERVICE_NAME="pi-monitor-agent"
CONF="/etc/pi-monitor-agent.conf"

echo "=== OpenWrt Monitor Agent Installer ==="

# The agent is stdlib-only, so all we need is the interpreter. Newer OpenWrt
# (24.10+) ships apk; older releases use opkg.
if command -v python3 >/dev/null 2>&1; then
    echo "python3 already installed, skipping package install."
elif command -v apk >/dev/null 2>&1; then
    echo "Installing python3-light via apk..."
    apk update
    apk add python3-light
elif command -v opkg >/dev/null 2>&1; then
    echo "Installing python3-light via opkg..."
    opkg update
    opkg install python3-light
else
    echo "ERROR: no apk or opkg found. Install python3 manually, then rerun."
    exit 1
fi

# --- Choose the address the agent listens on -------------------------------
# List the router's IPv4 addresses (never loopback, never a WAN pick offered
# implicitly) and let the user select one. The choice is bound directly, so the
# agent never accepts connections on the public interface.

CANDIDATES="$(ip -4 addr 2>/dev/null | awk '/inet /{a=$2; sub(/\/.*/,"",a); if (a !~ /^127\./) print a" ("$NF")"}')"

if [ -n "$ARG_IP" ]; then
    BIND_ADDR="$ARG_IP"
    echo "Using address from argument: $BIND_ADDR"
elif [ -z "$CANDIDATES" ]; then
    echo "Could not detect any addresses; the agent will auto-detect the LAN IP at runtime."
    BIND_ADDR=""
elif [ ! -t 0 ]; then
    echo "Non-interactive shell; the agent will auto-detect the LAN IP at runtime."
    BIND_ADDR=""
else
    echo ""
    echo "Which address should the agent listen on?"
    echo "Pick your LAN address. Do NOT pick your WAN/internet address."
    OIFS="$IFS"; IFS='
'
    set -- $CANDIDATES
    IFS="$OIFS"
    i=1
    for entry in "$@"; do
        echo "  $i) $entry"
        i=$((i + 1))
    done
    printf "Enter number [1]: "
    read choice || choice=1
    [ -n "$choice" ] || choice=1
    case "$choice" in
        ''|*[!0-9]*) echo "Invalid selection."; exit 1 ;;
    esac
    if [ "$choice" -lt 1 ] || [ "$choice" -gt "$#" ]; then
        echo "Invalid selection."; exit 1
    fi
    eval "chosen=\$$choice"
    BIND_ADDR="$(echo "$chosen" | awk '{print $1}')"
    echo "Selected: $BIND_ADDR"
fi

echo "Installing agent to ${INSTALL_DIR}..."
mkdir -p "$INSTALL_DIR"
cp "$SCRIPT_DIR/openwrt_agent.py" "$INSTALL_DIR/openwrt_agent.py"
chmod +x "$INSTALL_DIR/openwrt_agent.py"

echo "Writing ${CONF}..."
echo "BIND=\"$BIND_ADDR\"" > "$CONF"

echo "Installing init script..."
cp "$SCRIPT_DIR/pi-monitor-agent.init" "/etc/init.d/${SERVICE_NAME}"
chmod +x "/etc/init.d/${SERVICE_NAME}"

"/etc/init.d/${SERVICE_NAME}" enable
"/etc/init.d/${SERVICE_NAME}" restart

echo ""
if [ -n "$BIND_ADDR" ]; then
    echo "Done! Agent is listening on ${BIND_ADDR}:9101."
    echo "Check it: logread -e ${SERVICE_NAME}; curl http://${BIND_ADDR}:9101/metrics"
else
    echo "Done! Agent is running on port 9101 (LAN address auto-detected at runtime)."
    echo "Check it: logread -e ${SERVICE_NAME}"
fi
