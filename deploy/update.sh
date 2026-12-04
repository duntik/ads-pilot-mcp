#!/usr/bin/env bash
# ads-pilot auto-update: run by ads-pilot-update.timer every 10 minutes.
#
#   1. fetch origin/$BRANCH; stop here if nothing changed
#   2. check the new commit out in a separate worktree, reinstall deps if
#      requirements.txt changed, run the offline tests there
#   3. only then move the live tree, sync the systemd units
#   4. restart the service and wait for /healthz to report the new commit with
#      every ads-pilot action registered; on failure roll back and restart
#
# Safe to run by hand:  /opt/ads-pilot/deploy/update.sh
set -euo pipefail

# git reset below may rewrite this very file; run from a private copy.
if [[ "${ADS_PILOT_UPDATE_COPY:-}" != "1" ]]; then
  tmp="$(mktemp /tmp/ads-pilot-update.XXXXXX)"
  cp "$0" "$tmp"
  chmod 700 "$tmp"
  ADS_PILOT_UPDATE_COPY=1 exec "$tmp" "$@"
fi
trap 'rm -f "$0"' EXIT

APP="${ADS_PILOT_DIR:-/opt/ads-pilot}"
BRANCH="${ADS_PILOT_BRANCH:-main}"
SERVICE="ads-pilot"
ENV_FILE="${ADS_PILOT_ENV_FILE:-/etc/ads-mcp/mcp-ads.env}"
VENV="$APP/.venv"
# A commit that failed tests or health is remembered and skipped until main moves on.
BAD_FILE="${ADS_PILOT_BAD_FILE:-/var/lib/ads-pilot-update/bad-commit}"

exec 9>"${ADS_PILOT_LOCK:-/run/ads-pilot-update.lock}"
flock -n 9 || { echo "another update is running"; exit 0; }

log() { echo "[ads-pilot-update] $*"; }

port="$(grep -E '^MCP_PORT=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"'"'"' ' || true)"
port="${port:-8000}"

cd "$APP"
git fetch -q origin "$BRANCH"
old="$(git rev-parse HEAD)"
new="$(git rev-parse "origin/$BRANCH")"
if [[ "$old" == "$new" && "${1:-}" != "--force" ]]; then
  exit 0
fi
if [[ "${1:-}" != "--force" && -f "$BAD_FILE" && "$(cat "$BAD_FILE")" == "$new" ]]; then
  exit 0  # already failed once; wait for a newer commit (or run with --force)
fi
log "updating ${old:0:7} -> ${new:0:7}"

install_deps() {
  "$VENV/bin/pip" install -q --disable-pip-version-check -r requirements.txt pytest
}

healthy() {
  local want="$1" body
  for _ in $(seq 1 45); do
    sleep 2
    body="$(curl -fsS "http://127.0.0.1:${port}/healthz" 2>/dev/null || true)"
    [[ -z "$body" ]] && continue
    if "$VENV/bin/python" - "$want" "$body" <<'PY'
import json, sys
want, body = sys.argv[1], json.loads(sys.argv[2])
ok = body.get("ok") and body.get("commit") == want and body.get("pilot_ok") is True
sys.exit(0 if ok else 1)
PY
    then
      return 0
    fi
  done
  return 1
}

live_moved=0
rollback() {
  log "ROLLBACK to ${old:0:7}: $1"
  mkdir -p "$(dirname "$BAD_FILE")" && echo "$new" > "$BAD_FILE"
  if [[ $live_moved -eq 0 ]]; then
    log "live tree untouched; service keeps running ${old:0:7}"
    exit 1
  fi
  git reset -q --hard "$old"
  for unit in ads-pilot.service ads-pilot-update.service ads-pilot-update.timer; do
    install -m 644 "deploy/$unit" "/etc/systemd/system/$unit" 2>/dev/null || true
  done
  systemctl daemon-reload || true
  install_deps || true
  systemctl restart "$SERVICE" || true
  if healthy "$(git rev-parse --short HEAD)"; then
    log "rolled back; service healthy on ${old:0:7}"
  else
    log "rolled back but service still unhealthy; check: journalctl -u $SERVICE"
  fi
  exit 1
}

# Test the new commit in a separate worktree; the live tree is untouched
# until the tests pass, so a crash-restart meanwhile still runs tested code.
WT="$(dirname "$BAD_FILE")/wt"
mkdir -p "$(dirname "$WT")"
git worktree remove --force "$WT" 2>/dev/null || rm -rf "$WT"
git worktree prune
git worktree add -q --detach "$WT" "$new"
cleanup_wt() { git -C "$APP" worktree remove --force "$WT" 2>/dev/null || true; }

if ! git diff --quiet "$old" "$new" -- requirements.txt; then
  log "requirements.txt changed; installing"
  (cd "$WT" && install_deps) || { cleanup_wt; rollback "pip install failed"; }
fi

log "running tests"
if ! (cd "$WT" && "$VENV/bin/python" -m pytest -q -p no:cacheprovider tests) >/tmp/ads-pilot-tests.log 2>&1; then
  tail -20 /tmp/ads-pilot-tests.log
  cleanup_wt
  rollback "tests failed"
fi
cleanup_wt

git reset -q --hard "$new"
live_moved=1

# Keep the systemd units in step with the repository.
units_changed=0
for unit in ads-pilot.service ads-pilot-update.service ads-pilot-update.timer; do
  if ! cmp -s "deploy/$unit" "/etc/systemd/system/$unit"; then
    install -m 644 "deploy/$unit" "/etc/systemd/system/$unit"
    units_changed=1
  fi
done
if [[ $units_changed -eq 1 ]]; then
  log "systemd units changed; reloading"
  systemctl daemon-reload
fi

systemctl restart "$SERVICE"
if healthy "$(git rev-parse --short HEAD)"; then
  log "now running ${new:0:7}"
  rm -f "$BAD_FILE"
else
  journalctl -u "$SERVICE" -n 30 --no-pager || true
  rollback "service did not become healthy"
fi
