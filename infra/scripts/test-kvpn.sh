#!/usr/bin/env bash
# Verify the whole path before installing systemd units:
#   KVPN split tunnel -> SSH -> herdr agent list
#
#   sudo bash infra/scripts/test-kvpn.sh
#
# Reads KVPN_* / LAB_SUBNETS / SSH_* / HERDR_* from the environment or from
# /etc/herdr-relay/kvpn.env and the repository .env when present. Prompts for
# the KVPN password (never echoes it, never writes it to disk).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
for env_file in /etc/herdr-relay/kvpn.env "${REPO_DIR}/.env"; do
  if [[ -f "${env_file}" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "${env_file}"
    set +a
  fi
done

: "${KVPN_HOST:?set KVPN_HOST}"
: "${KVPN_USER:?set KVPN_USER}"
: "${LAB_SUBNETS:?set LAB_SUBNETS (e.g. 10.10.0.0/16)}"
: "${SSH_HOST:?set SSH_HOST}"
: "${SSH_USER:?set SSH_USER}"
SSH_PORT="${SSH_PORT:-22}"
HERDR_BIN="${HERDR_BIN:-herdr}"
SSH_KEY_PATH="${SSH_KEY_PATH:-}"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -p "${SSH_PORT}")
if [[ -n "${SSH_KEY_PATH}" ]]; then
  SSH_OPTS+=(-i "${SSH_KEY_PATH}" -o IdentitiesOnly=yes)
fi

if [[ ${EUID} -ne 0 ]]; then
  echo "openconnect and vpn-slice need root: sudo bash $0" >&2
  exit 1
fi

cleanup() {
  if [[ -n "${OPENCONNECT_PID:-}" ]] && kill -0 "${OPENCONNECT_PID}" 2>/dev/null; then
    echo "== stopping openconnect (${OPENCONNECT_PID})"
    kill "${OPENCONNECT_PID}" 2>/dev/null || true
    wait "${OPENCONNECT_PID}" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

read -r -s -p "KVPN password for ${KVPN_USER}: " KVPN_PASSWORD
echo
if [[ -z "${KVPN_PASSWORD}" ]]; then
  echo "empty password" >&2
  exit 1
fi

echo "== starting split tunnel (${LAB_SUBNETS}) to ${KVPN_HOST}"
printf '%s\n' "${KVPN_PASSWORD}" | openconnect \
  --protocol=pulse \
  --user="${KVPN_USER}" \
  --passwd-on-stdin \
  --non-interactive \
  --script="vpn-slice ${LAB_SUBNETS //,/ }" \
  "${KVPN_HOST}" &
OPENCONNECT_PID=$!

wait_for_route() {
  local deadline=$((SECONDS + 30))
  while (( SECONDS < deadline )); do
    if ip route get "${SSH_HOST}" 2>/dev/null | grep -qE 'tun|vpn|ppp'; then
      return 0
    fi
    if ! kill -0 "${OPENCONNECT_PID}" 2>/dev/null; then
      echo "openconnect exited early — check the credentials / 2FA prompt" >&2
      return 1
    fi
    sleep 1
  done
  echo "no tunnel route to ${SSH_HOST} after 30s" >&2
  return 1
}

echo "== waiting for the route to ${SSH_HOST}"
wait_for_route
ip route get "${SSH_HOST}" || true

echo "== testing SSH + herdr"
ssh "${SSH_OPTS[@]}" "${SSH_USER}@${SSH_HOST}" \
  "command -v ${HERDR_BIN} >/dev/null || { echo 'herdr not in PATH on the lab server' >&2; exit 3; }; ${HERDR_BIN} agent list"

echo
echo "OK: KVPN split tunnel, SSH and 'herdr agent list' all work."
echo "You can now enable kvpn-split.service and herdr-relay.service."
