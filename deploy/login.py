#!/usr/bin/env python3
"""Sign in to Google and store refresh tokens for GA4 and Search Console.

Each family gets its own variable (GA4_REFRESH_TOKEN, GSC_REFRESH_TOKEN and,
only with --only ads, GOOGLE_ADS_REFRESH_TOKEN), so signing in with another
Google account never breaks the working Google Ads connection. By default
only analytics and search_console are requested. A backup of the env file is
kept as <env>.bak.

Run inside the container:
    /opt/ads-pilot/.venv/bin/python /opt/ads-pilot/deploy/login.py
From the Proxmox host:
    pct exec 102 -- /opt/ads-pilot/.venv/bin/python /opt/ads-pilot/deploy/login.py

Flow (works without a browser on the server):
  1. open the printed link on any device and approve;
  2. the browser ends on an "unable to connect" page at http://127.0.0.1:8765/...
     -- that is expected; copy the WHOLE address from the address bar;
  3. paste it here. The token is written to the env file and the service restarts.

Uses the Desktop OAuth client from GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET.
Before adding analytics/search scopes, enable "Google Analytics Data API",
"Google Analytics Admin API" and "Google Search Console API" in the Cloud project.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys

ENV_FILE = "/etc/ads-mcp/mcp-ads.env"
REDIRECT = "http://127.0.0.1:8765/"

TOKEN_VARS = {
    "ads": "GOOGLE_ADS_REFRESH_TOKEN",
    "analytics": "GA4_REFRESH_TOKEN",
    "search_console": "GSC_REFRESH_TOKEN",
}
DEFAULT_FAMILIES = ["analytics", "search_console"]

# Must be supersets of the scopes the tools send on every token refresh
# (tools/ga4.py GA4_SCOPES, tools/gsc.py GSC_SCOPES); Google rejects a refresh
# that asks for anything the user did not grant. tests/test_login_scopes.py
# keeps them in step.
_ID = ["openid", "https://www.googleapis.com/auth/userinfo.email"]
SCOPES = {
    "ads": ["https://www.googleapis.com/auth/adwords"],
    "analytics": ["https://www.googleapis.com/auth/analytics.edit",
                  "https://www.googleapis.com/auth/analytics.readonly"] + _ID,
    "search_console": ["https://www.googleapis.com/auth/webmasters"] + _ID,
}


def _read_env(path: str) -> dict[str, str]:
    values = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            m = re.match(r"^\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$", line)
            if m:
                values[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return values


def _write_tokens(path: str, values: dict[str, str]) -> None:
    with open(path, encoding="utf-8") as fh:
        lines = fh.readlines()
    shutil.copy2(path, path + ".bak")
    os.chmod(path + ".bak", 0o600)
    out, done = [], set()
    for line in lines:
        m = re.match(r"^\s*#?\s*([A-Z0-9_]+)\s*=", line)
        if m and m.group(1) in values and m.group(1) not in done:
            out.append(f"{m.group(1)}={values[m.group(1)]}\n")
            done.add(m.group(1))
        else:
            out.append(line)
    for key, value in values.items():
        if key not in done:
            if out and not out[-1].endswith("\n"):
                out.append("\n")
            out.append(f"{key}={value}\n")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.writelines(out)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", choices=sorted(SCOPES), action="append",
                        help="families to sign in for (default: analytics and search_console)")
    parser.add_argument("--env-file", default=ENV_FILE)
    parser.add_argument("--no-restart", action="store_true")
    args = parser.parse_args()

    env = _read_env(args.env_file)
    client_id, client_secret = env.get("GOOGLE_CLIENT_ID"), env.get("GOOGLE_CLIENT_SECRET")
    if not client_id or not client_secret:
        print(f"GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET missing in {args.env_file}", file=sys.stderr)
        return 2

    from google_auth_oauthlib.flow import Flow

    families = args.only or DEFAULT_FAMILIES
    scopes = sorted({sc for k in families for sc in SCOPES[k]})
    flow = Flow.from_client_config(
        {"installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [REDIRECT],
        }},
        scopes=scopes,
        redirect_uri=REDIRECT,
    )
    url, _ = flow.authorization_url(access_type="offline", prompt="consent", include_granted_scopes="true")
    print("\n1) Open this link, choose the Google account that owns the ads/analytics, approve:\n")
    print(url)
    print("\n2) The browser will end on an 'unable to connect' page. Copy the full address and paste it here.")
    pasted = input("\nAddress: ").strip()
    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # loopback redirect is plain http by design
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"   # Google may return extra, earlier-granted scopes
    flow.fetch_token(authorization_response=pasted)
    creds = flow.credentials
    if not creds.refresh_token:
        print("Google returned no refresh token; run again (prompt=consent forces one).", file=sys.stderr)
        return 1
    granted = set(creds.granted_scopes or scopes)
    missing = [k for k in families if not set(SCOPES[k]) <= granted]
    saved = {TOKEN_VARS[k]: creds.refresh_token for k in families if k not in missing}
    if not saved:
        print("No access was granted; nothing saved.", file=sys.stderr)
        return 1
    _write_tokens(args.env_file, saved)
    print(f"\nSaved {', '.join(sorted(saved))} to {args.env_file} (backup: {args.env_file}.bak).")
    if missing:
        print(f"Not granted (tick the boxes on the consent screen next time): {', '.join(missing)}")
    if not args.no_restart:
        subprocess.run(["systemctl", "restart", "ads-pilot"], check=False)
        print("ads-pilot restarted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
