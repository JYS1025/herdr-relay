#!/usr/bin/env bash
# Prepare a Raspberry Pi 5 (64-bit Raspberry Pi OS) as a herdr-relay.
#
#   curl -fsSL .../setup-pi.sh | bash      # or: sudo bash infra/scripts/setup-pi.sh
#
# Installs the KVPN client, split-tunnel helper, Python and SQLite, creates the
# virtualenv and prints the remaining optional steps (Tailscale / Cloudflare
# Tunnel). It never stores credentials.
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "please run with sudo: sudo bash $0" >&2
  exit 1
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VENV_DIR="${REPO_DIR}/.venv"
PI_USER="${SUDO_USER:-pi}"

echo "== herdr-relay: repository ${REPO_DIR}, service user ${PI_USER}"

echo "== apt packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  openconnect \
  vpn-slice \
  python3 \
  python3-venv \
  python3-pip \
  sqlite3 \
  ca-certificates \
  curl \
  iproute2 \
  openssh-client

echo "== python virtualenv"
if [[ ! -d "${VENV_DIR}" ]]; then
  sudo -u "${PI_USER}" python3 -m venv "${VENV_DIR}"
fi
sudo -u "${PI_USER}" "${VENV_DIR}/bin/pip" install --upgrade pip wheel
sudo -u "${PI_USER}" "${VENV_DIR}/bin/pip" install -r "${REPO_DIR}/backend/requirements.txt"

echo "== directories"
install -d -m 0755 "${REPO_DIR}/data"
chown -R "${PI_USER}:${PI_USER}" "${REPO_DIR}/data"

echo "== installing helper scripts to /usr/local/bin"
install -m 0755 "${REPO_DIR}/infra/scripts/kvpn-connect.sh" /usr/local/bin/kvpn-connect.sh

cat <<EOF

Done. Next steps
----------------
1. cp ${REPO_DIR}/.env.example ${REPO_DIR}/.env   # then edit it
2. sudo install -d -m 0700 /etc/herdr-relay
   sudo install -m 0600 ${REPO_DIR}/infra/kvpn.env.example /etc/herdr-relay/kvpn.env
   sudoedit /etc/herdr-relay/kvpn.env              # KVPN password, chmod 600
3. Test the tunnel and herdr before enabling services:
   sudo bash ${REPO_DIR}/infra/scripts/test-kvpn.sh
4. Install the units:
   sudo cp ${REPO_DIR}/infra/systemd/kvpn-split.service /etc/systemd/system/
   sudo cp ${REPO_DIR}/infra/systemd/herdr-relay.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now kvpn-split.service
   sudo systemctl enable --now herdr-relay.service
   systemctl status herdr-relay --no-pager

Optional remote access (pick one)
---------------------------------
* Tailscale (easiest, private):  curl -fsSL https://tailscale.com/install.sh | sh
  sudo tailscale up ; then browse http://<pi-tailscale-ip>:8787/frontend/
* Cloudflare Tunnel (HTTPS + Access):
  curl -fsSL https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64.deb -o cloudflared.deb
  sudo dpkg -i cloudflared.deb
  cloudflared tunnel login && cloudflared tunnel create herdr-relay
  # ~/.cloudflared/config.yml: ingress herdr.example.com -> http://127.0.0.1:8787
  # then: cloudflared tunnel route dns herdr-relay herdr.example.com
  # and add a Cloudflare Access policy for your own email.
  # Set RELAY_TOKEN in .env as a second lock.

EOF
