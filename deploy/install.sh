#!/usr/bin/env bash
# One-time install of ads-pilot into the existing ads-mcp LXC container.
#
# From the Proxmox host shell:
#   pct exec 102 -- bash -c "command -v curl >/dev/null || apt-get install -y curl; \
#     curl -fsSL https://raw.githubusercontent.com/duntik/ads-pilot-mcp/main/deploy/install.sh | bash"
#
# What it does:
#   * clones github.com/duntik/ads-pilot-mcp to /opt/ads-pilot, builds a venv
#   * runs the offline tests
#   * reuses /etc/ads-mcp/mcp-ads.env (same tokens, same connector, same port)
#   * swaps the old `mcp-ads` service for `ads-pilot` (runs as user adspilot);
#     if the new one is not healthy within 90 s, the old one is restored
#   * enables ads-pilot-update.timer: pull + test + restart + rollback every 10 min
set -euo pipefail

# Everything runs inside main(), so a `curl | bash` that is cut off half-way
# executes nothing, and no child process can eat the rest of the script from stdin.
main() {
REPO="${ADS_PILOT_REPO:-https://github.com/duntik/ads-pilot-mcp.git}"
BRANCH="${ADS_PILOT_BRANCH:-main}"
APP=/opt/ads-pilot
STATE=/var/lib/ads-pilot
ENV_FILE=/etc/ads-mcp/mcp-ads.env
OLD_SERVICE=mcp-ads

say() { echo -e "\n==> $*"; }
die() { echo -e "\nERROR: $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run as root (inside the container)"
[[ -f "$ENV_FILE" ]] || die "$ENV_FILE not found; this installer upgrades an existing mcp-ads setup"
grep -q '^MCP_PROXY_TOKEN=.\+' "$ENV_FILE" || die "MCP_PROXY_TOKEN missing in $ENV_FILE"
chown root:root "$ENV_FILE"
chmod 600 "$ENV_FILE"   # systemd reads it as root; it holds every token

# The unit sets HOME and MCP_ADS_HOME to $STATE; values in the env file would
# override that and point the hardened service at a directory it cannot read.
old_home="$(grep -E '^MCP_ADS_HOME=' "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '"'"'"' ' || true)"
if grep -qE '^(HOME|MCP_ADS_HOME)=' "$ENV_FILE"; then
  sed -i -E 's/^(HOME|MCP_ADS_HOME)=/# moved to the ads-pilot unit: &/' "$ENV_FILE"
  echo "HOME / MCP_ADS_HOME commented out in $ENV_FILE (the service uses $STATE)"
fi

# Keep the tunnel reachable: loopback only when cloudflared runs in this
# container, otherwise listen on all interfaces (every request still needs
# the bearer token).
if ! grep -qE '^MCP_BIND=' "$ENV_FILE"; then
  if command -v cloudflared >/dev/null 2>&1; then bind=127.0.0.1; else bind=0.0.0.0; fi
  printf '\n# added by ads-pilot install.sh\nMCP_BIND=%s\n' "$bind" >> "$ENV_FILE"
  echo "MCP_BIND=$bind written to $ENV_FILE"
fi
if ! grep -qE '^ALLOWED_HOSTS=.+' "$ENV_FILE" && ! grep -qiE '^DISABLE_DNS_REBINDING_PROTECTION=true' "$ENV_FILE"; then
  echo "WARNING: ALLOWED_HOSTS is empty in $ENV_FILE; requests through a tunnel hostname will get 421."
  echo "         Add e.g. ALLOWED_HOSTS=your-tunnel.example.com and rerun."
fi

say "Packages"
need=()
for p in git curl python3 python3-venv; do dpkg -s "$p" >/dev/null 2>&1 || need+=("$p"); done
if ((${#need[@]})); then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${need[@]}"
fi

say "Service user and state directory"
id adspilot >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell /usr/sbin/nologin adspilot
mkdir -p "$STATE"
if [[ ! -e "$STATE/.migrated" ]]; then
  for src in "${old_home:-}" /root/.mcp-ads; do
    if [[ -n "$src" && -d "$src" && "$src" != "$STATE" ]]; then
      cp -a "$src/." "$STATE/" 2>/dev/null || true
    fi
  done
  touch "$STATE/.migrated"
fi
chown -R adspilot:adspilot "$STATE"
chmod 700 "$STATE"

say "Code"
if [[ -d "$APP/.git" ]]; then
  git -C "$APP" fetch -q origin "$BRANCH"
  git -C "$APP" reset -q --hard "origin/$BRANCH"
else
  git clone -q --branch "$BRANCH" "$REPO" "$APP"
fi
git config --global --add safe.directory "$APP" 2>/dev/null || true

say "Python environment (a few minutes the first time)"
[[ -x "$APP/.venv/bin/python" ]] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --disable-pip-version-check --upgrade pip
"$APP/.venv/bin/pip" install -q --disable-pip-version-check -r "$APP/requirements.txt" pytest

say "Tests"
(cd "$APP" && .venv/bin/python -m pytest -q -p no:cacheprovider tests)

say "systemd units"
install -m 644 "$APP/deploy/ads-pilot.service" /etc/systemd/system/ads-pilot.service
install -m 644 "$APP/deploy/ads-pilot-update.service" /etc/systemd/system/ads-pilot-update.service
install -m 644 "$APP/deploy/ads-pilot-update.timer" /etc/systemd/system/ads-pilot-update.timer
chmod 755 "$APP/deploy/update.sh" "$APP/deploy/install.sh"
systemctl daemon-reload

port="$(grep -E '^MCP_PORT=' "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '"'"'"' ' || true)"
port="${port:-8000}"

say "Switching $OLD_SERVICE -> ads-pilot on port $port"
systemctl stop "$OLD_SERVICE" 2>/dev/null || true
systemctl restart ads-pilot

ok=0
for _ in $(seq 1 45); do
  sleep 2
  if body="$(curl -fsS "http://127.0.0.1:${port}/healthz" 2>/dev/null)"; then
    if echo "$body" | grep -q '"ok": true' && \
       "$APP/.venv/bin/python" -c 'import json,sys; b=json.loads(sys.argv[1]); sys.exit(b.get("pilot_ok") is not True)' "$body"; then
      ok=1; break
    fi
  fi
done

if [[ $ok -ne 1 ]]; then
  journalctl -u ads-pilot -n 40 --no-pager || true
  systemctl stop ads-pilot || true
  systemctl start "$OLD_SERVICE" 2>/dev/null || true
  die "ads-pilot did not become healthy; the old $OLD_SERVICE service was restarted. Nothing else changed."
fi

systemctl disable "$OLD_SERVICE" 2>/dev/null || true
systemctl enable ads-pilot >/dev/null
systemctl enable --now ads-pilot-update.timer >/dev/null

say "Done"
echo "$body"
echo
echo "  service:   systemctl status ads-pilot        logs: journalctl -u ads-pilot -f"
echo "  updates:   every 10 min from $BRANCH         logs: journalctl -u ads-pilot-update"
echo "  old server ($OLD_SERVICE) is stopped and disabled, files kept in /opt/mcp-ads"
echo "  Analytics + Search Console: $APP/.venv/bin/python $APP/deploy/login.py"
}

main "$@"
