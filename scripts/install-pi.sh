#!/usr/bin/env bash
set -euo pipefail

# Turnkey installer & upgrader for running WattBridge 24/7 on Raspberry Pi OS (Bookworm / Trixie).
# Usage:
#   git clone https://github.com/timothydowney/wattbridge.git
#   cd wattbridge
#   sudo ./scripts/install-pi.sh

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run with sudo: sudo ./scripts/install-pi.sh" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required. Please flash Raspberry Pi OS Lite (64-bit, Bookworm or newer)." >&2
  exit 1
fi

PY_OK="$(python3 -c 'import sys; print(int(sys.version_info >= (3, 10)))')"
if [[ "${PY_OK}" != "1" ]]; then
  PY_VER="$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
  echo "WattBridge requires Python 3.10+ (found ${PY_VER})." >&2
  echo "Please flash Raspberry Pi OS Lite (64-bit, Bookworm or newer) using Raspberry Pi Imager." >&2
  exit 1
fi

TARGET_USER="${SUDO_USER:-pi}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_DIR="/opt/wattbridge"
CONFIG_DIR="/etc/wattbridge"
MDNS_HOST="$(hostname -s 2>/dev/null || echo wattbridge)"

echo "==> Installing system packages (python3-venv, bluez, avahi-daemon, gpiozero/lgpio)..."
apt-get update -qq
apt-get install -y -qq python3-venv python3-pip bluetooth bluez avahi-daemon python3-gpiozero python3-lgpio

echo "==> Adding ${TARGET_USER} to bluetooth and gpio groups..."
usermod -aG bluetooth "${TARGET_USER}"
if getent group gpio >/dev/null 2>&1; then
  usermod -aG gpio "${TARGET_USER}"
fi
systemctl enable --now bluetooth avahi-daemon

echo "==> Installing WattBridge into ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}" "${CONFIG_DIR}"
if [[ ! -d "${INSTALL_DIR}/.venv" ]]; then
  python3 -m venv --system-site-packages "${INSTALL_DIR}/.venv"
elif [[ -f "${INSTALL_DIR}/.venv/pyvenv.cfg" ]]; then
  # Ensure existing venvs can import system python3-gpiozero / python3-lgpio.
  sed -i 's/^include-system-site-packages = false/include-system-site-packages = true/' "${INSTALL_DIR}/.venv/pyvenv.cfg"
fi
"${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip >/dev/null
# Install/update runtime dependencies first, then force-reinstall WattBridge itself so
# `git pull && sudo ./scripts/install-pi.sh` always applies new commits even when the version stays 0.1.0.
"${INSTALL_DIR}/.venv/bin/pip" install "${REPO_DIR}"
"${INSTALL_DIR}/.venv/bin/pip" install --upgrade --force-reinstall --no-deps "${REPO_DIR}"

chown -R "${TARGET_USER}:bluetooth" "${INSTALL_DIR}" "${CONFIG_DIR}"

echo "==> Installing helper command (/usr/local/bin/wattbridge-update)..."
cat >/usr/local/bin/wattbridge-update <<EOF
#!/usr/bin/env bash
set -euo pipefail
exec "${REPO_DIR}/scripts/update-pi.sh" "\$@"
EOF
chmod 0755 /usr/local/bin/wattbridge-update

echo "==> Installing systemd service (wattbridge.service)..."
sed \
  -e "s|__USER__|${TARGET_USER}|g" \
  -e "s|__MDNS_HOST__|${MDNS_HOST}|g" \
  "${REPO_DIR}/deploy/wattbridge.service" > /etc/systemd/system/wattbridge.service

systemctl daemon-reload
systemctl enable wattbridge.service
systemctl restart wattbridge.service

LAN_IP="$(hostname -I | awk '{print $1}')"
echo ""
echo "WattBridge is installed and running 24/7!"
echo "  Phone / Browser UI:  http://${MDNS_HOST}.local:8080"
echo "  Direct LAN IP:       http://${LAN_IP}:8080"
echo "  Config file:         ${CONFIG_DIR}/wattbridge.json"
echo "  Upgrade later:       sudo wattbridge-update"
echo "  View live logs:      journalctl -u wattbridge -f"
