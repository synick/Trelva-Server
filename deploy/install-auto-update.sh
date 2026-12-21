#!/usr/bin/env bash
# Install a systemd timer that runs deploy/update.sh every 10 minutes.
# Needs systemd (a Raspberry Pi, or WSL after setup-wsl.sh).
#
#   bash deploy/install-auto-update.sh           # every 10 minutes
#   bash deploy/install-auto-update.sh --remove  # uninstall
set -euo pipefail

cd "$(dirname "$0")/.."
REPO="$PWD"
UNIT=/etc/systemd/system/pico-dash-update

if [ "${1:-}" = "--remove" ]; then
    sudo systemctl disable --now pico-dash-update.timer 2>/dev/null || true
    sudo rm -f "$UNIT.service" "$UNIT.timer"
    sudo systemctl daemon-reload
    echo "Auto-update removed."
    exit 0
fi

sed -e "s|@REPO@|$REPO|g" -e "s|@USER@|$USER|g" deploy/systemd/pico-dash-update.service \
    | sudo tee "$UNIT.service" >/dev/null
sudo cp deploy/systemd/pico-dash-update.timer "$UNIT.timer"
sudo systemctl daemon-reload
sudo systemctl enable --now pico-dash-update.timer
echo "Auto-update installed. Next run:"
systemctl list-timers pico-dash-update.timer --no-pager | sed -n 2p
echo "Run it now:   sudo systemctl start pico-dash-update"
echo "See its log:  journalctl -u pico-dash-update"
