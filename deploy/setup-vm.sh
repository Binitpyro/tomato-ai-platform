#!/usr/bin/env bash
# Prepares a fresh Ubuntu 24.04 server: Docker, swap and automatic security updates.
#
#   sudo bash deploy/setup-vm.sh
#
# Run it once. Running it again changes nothing that is already in place.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "This needs root. Run: sudo bash deploy/setup-vm.sh"
    exit 1
fi
export DEBIAN_FRONTEND=noninteractive # apt must not stop to ask questions

echo "== 1/3 Docker, from Docker's own package source"
# The steps of https://docs.docker.com/engine/install/ubuntu/
apt-get update -q
apt-get install -qy ca-certificates curl
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
# shellcheck disable=SC1091 # os-release exists on the server, not where the script is checked
cat > /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $(. /etc/os-release && echo "$VERSION_CODENAME")
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
apt-get update -q
apt-get install -qy docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
# Start Docker now and after every reboot. Docker then starts the containers again by itself,
# because docker-compose.yml says `restart: unless-stopped`.
systemctl enable --now docker
# Lets the login user run docker without sudo, from the next login on.
if [ -n "${SUDO_USER:-}" ]; then usermod -aG docker "$SUDO_USER"; fi

echo "== 2/3 Swap, 2 GB"
# Room for a short memory peak, such as a build next to the running platform.
if ! grep -q '^/swapfile ' /proc/swaps; then
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
fi
# This line switches it on again after a reboot.
if ! grep -q '^/swapfile ' /etc/fstab; then echo '/swapfile none swap sw 0 0' >> /etc/fstab; fi

echo "== 3/3 Automatic security updates"
# By default it installs security updates only, and never reboots by itself.
apt-get install -qy unattended-upgrades
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF

echo
echo "Done: $(docker --version), $(docker compose version)"
echo "Now log out and in again, so that docker works without sudo."
