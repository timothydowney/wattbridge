#!/usr/bin/env bash
set -euo pipefail

# Turnkey installer for running WattBridge 24/7 on Raspberry Pi OS (Bookworm / Trixie).
# Usage:
#   git clone https://github.com/timothydowney/wattbridge.git
#   cd wattbridge
#   sudo ./scripts/install-pi.sh

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run with sudo: sudo ./scripts/install-pi.sh" >&2
  exit 1
fi

TARGET_USER="${SUDO_USER:-pi}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_DIR="/opt/wattbridge"
CONFIG_DIR="/etc/wattbridge"
MDNS_HOST="$(hostname -s 2>/dev/null || echo wattbridge)"

echo "==> Installing system packages (python3-venv, bluez, avahi-daemon)..."
apt-get update -qq
apt-get install -y -qq python3-venv python3-pip bluetooth bluez avahi-daemon

echo "==> Adding ${TARGET_USER} to bluetooth group..."
usermod -aG bluetooth "${TARGET_USER}"
systemctl enable --now bluetooth avahi-daemon

echo "==> Installing WattBridge into ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}" "${CONFIG_DIR}"
if [[ ! -d "${INSTALL_DIR}/.venv" ]]; then
  python3 -m venv "${INSTALL_DIR}/.venv"
fi
"${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip >/dev/null
"${INSTALL_DIR}/.venv/bin/pip" install "${REPO_DIR}"

chown -R "${TARGET_USER}:bluetooth" "${INSTALL_DIR}" "${CONFIG_DIR}"

echo "==> Installing systemd service (wattbridge.service)..."
sed \
  -e "s|__USER__|${TARGET_USER}|g" \
  -e "s|__MDNS_HOST__|${MDNS_HOST}|g" \
  "${REPO_DIR}/deploy/wattbridge.service" > /etc/systemd/system/wattbridge.service

systemctl daemon-reload
systemctl enable --now wattbridge.service

LAN_IP="$(hostname -I | awk '{print $1}')"
echo ""
echo "WattBridge is installed and running 24/7!"
echo "  Phone / Browser UI:  http://${MDNS_HOST}.local:8080"
echo "  Direct LAN IP:       http://${LAN_IP}:8080"
echo "  Config file:         ${CONFIG_DIR}/wattbridge.json"
echo "  View live logs:      journalctl -u wattbridge -f"
