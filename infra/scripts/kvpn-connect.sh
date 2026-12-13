#!/usr/bin/env bash
# systemd entry point for the split-tunnel KVPN connection.
# Credentials come from /etc/herdr-relay/kvpn.env (root, mode 0600).
set -euo pipefail

: "${KVPN_HOST:?KVPN_HOST missing}"
: "${KVPN_USER:?KVPN_USER missing}"
: "${KVPN_PASSWORD:?KVPN_PASSWORD missing}"
: "${LAB_SUBNETS:?LAB_SUBNETS missing}"

# Only the lab subnet goes through the tunnel; everything else keeps the
# Pi's normal route, so apt/SSH/Tailscale continue to work.
exec openconnect \
  --protocol=pulse \
  --user="${KVPN_USER}" \
  --passwd-on-stdin \
  --non-interactive \
  --script="vpn-slice ${LAB_SUBNETS//,/ }" \
  "${KVPN_HOST}" <<<"${KVPN_PASSWORD}"
