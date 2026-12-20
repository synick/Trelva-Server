#!/usr/bin/env bash
# pico-dash on Windows 11: the WSL (Ubuntu) half of the setup.
#
# Run inside Ubuntu, from the pico-dash folder, after setup-windows.ps1:
#
#   bash deploy/windows/setup-wsl.sh
#
# 1. Turns on systemd in WSL (so Docker starts by itself).
# 2. Installs Docker Engine from Docker's apt repository (not Docker Desktop).
# 3. Checks the Pico's broadcasts actually reach WSL.
# 4. Pulls and starts the dashboard with docker compose.
#
# Safe to run again: each step skips what's already done.
set -euo pipefail

cd "$(dirname "$0")/../.."
REPO="$PWD"

if ! grep -qi microsoft /proc/version; then
    echo "This script is meant to run inside WSL." >&2
    exit 1
fi

# ── 1. systemd ──────────────────────────────────────────────────────────────
if ! grep -qs '^systemd=true' /etc/wsl.conf; then
    echo "Enabling systemd in /etc/wsl.conf..."
    sudo tee /etc/wsl.conf >/dev/null <<'EOF'
[boot]
systemd=true
EOF
    echo
    echo "systemd enabled. In Windows PowerShell run:  wsl --shutdown"
    echo "then reopen Ubuntu and run this script again."
    exit 0
fi

# ── 2. Docker Engine ────────────────────────────────────────────────────────
if ! command -v docker >/dev/null; then
    echo "Installing Docker Engine..."
    sudo apt-get update
    sudo apt-get install -y ca-certificates curl
    sudo install -m 0755 -d /etc/apt/keyrings
    sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    sudo chmod a+r /etc/apt/keyrings/docker.asc
    . /etc/os-release
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
        | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
    sudo apt-get update
    sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
sudo systemctl enable --now docker
if ! id -nG "$USER" | grep -qw docker; then
    sudo usermod -aG docker "$USER"
    echo "Added $USER to the docker group (takes effect in new shells; using sudo for now)."
fi
DOCKER="docker"
docker info >/dev/null 2>&1 || DOCKER="sudo docker"

# ── 3. Config ───────────────────────────────────────────────────────────────
if [ ! -f .env ]; then
    cp .env.example .env
    echo "Created .env from .env.example (PICO_IP empty: the first Pico heard, or set it on the setup screen)."
fi

# ── 4. Build, then prove the broadcasts arrive before starting for good ─────
$DOCKER compose pull
echo
echo "Listening for the Pico's broadcast (up to 30 s)..."
PICO_IP=$(grep -E '^PICO_IP=' .env | cut -d= -f2- || true)
if $DOCKER run --rm --network host pico-dash:latest \
        python tools/discover_pico.py --timeout 30 ${PICO_IP:+--ip "$PICO_IP"}; then
    echo "Pico heard."
else
    cat >&2 <<'EOF'

No broadcast from the Pico reached WSL. Check:
  - the PC is on the same network as the Pico;
  - setup-windows.ps1 ran (firewall + Hyper-V firewall rules for UDP 43210);
  - nothing on Windows is holding UDP 43210 (e.g. a Simarine desktop app);
  - `wsl --version` is 2.0 or later and .wslconfig has networkingMode=mirrored.
Starting the dashboard anyway; it will show "Pico unreachable" until readings arrive.
EOF
fi

$DOCKER compose up -d
echo
echo "pico-dash is running: http://localhost:8080 here, or http://<this PC's IP>:8080 on the network."
echo "Logs:  docker compose logs -f     Stop:  docker compose down"
