#!/usr/bin/env bash
set -euo pipefail

# One-command upgrader for an existing Raspberry Pi WattBridge installation.
# Pulls the latest `main` commit (as the repo owner) and re-runs install-pi.sh
# while preserving /etc/wattbridge/wattbridge.json.

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run with sudo: sudo wattbridge-update" >&2
  exit 1
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_USER="${SUDO_USER:-$(stat -c '%U' "${REPO_DIR}")}"

echo "==> Pulling latest WattBridge updates in ${REPO_DIR}..."
if [[ "${TARGET_USER}" != "root" ]]; then
  sudo -u "${TARGET_USER}" git -C "${REPO_DIR}" pull --ff-only
else
  git -C "${REPO_DIR}" pull --ff-only
fi

exec "${REPO_DIR}/scripts/install-pi.sh"
