#!/usr/bin/env python3
"""Sign in to Google once and store a refresh token for every Google tool family.

One token covers Google Ads, GA4 and Search Console (the tools fall back to
GOOGLE_REFRESH_TOKEN when no per-service token is set).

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
import subprocess
import sys

ENV_FILE = "/etc/ads-mcp/mcp-ads.env"
REDIRECT = "http://127.0.0.1:8765/"

SCOPES = {
    "ads": "https://www.googleapis.com/auth/adwords",
    "analytics": "https://www.googleapis.com/auth/analytics.readonly",
    "search_console": "https://www.googleapis.com/auth/webmasters",
}


def _read_env(path: str) -> dict[str, str]:
    values = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            m = re.match(r"^\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$", line)
            if m:
                values[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return values


def _write_token(path: str, token: str) -> None:
    with open(path, encoding="utf-8") as fh:
        lines = fh.readlines()
    out, done = [], False
    for line in lines:
        if re.match(r"^\s*GOOGLE_REFRESH_TOKEN\s*=", line):
            out.append(f"GOOGLE_REFRESH_TOKEN={token}\n")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"GOOGLE_REFRESH_TOKEN={token}\n")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.writelines(out)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", choices=sorted(SCOPES), action="append",
                        help="limit to some families (default: all)")
    parser.add_argument("--env-file", default=ENV_FILE)
    parser.add_argument("--no-restart", action="store_true")
    args = parser.parse_args()

    env = _read_env(args.env_file)
    client_id, client_secret = env.get("GOOGLE_CLIENT_ID"), env.get("GOOGLE_CLIENT_SECRET")
    if not client_id or not client_secret:
        print(f"GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET missing in {args.env_file}", file=sys.stderr)
        return 2

    from google_auth_oauthlib.flow import Flow

    scopes = [SCOPES[k] for k in (args.only or SCOPES)]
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
    flow.fetch_token(authorization_response=pasted)
    creds = flow.credentials
    if not creds.refresh_token:
        print("Google returned no refresh token; run again (prompt=consent forces one).", file=sys.stderr)
        return 1
    granted = set(creds.granted_scopes or scopes)
    missing = [k for k, v in SCOPES.items() if v in scopes and v not in granted]
    _write_token(args.env_file, creds.refresh_token)
    print(f"\nSaved to {args.env_file}.")
    if missing:
        print(f"Not granted (tick the boxes on the consent screen next time): {', '.join(missing)}")
    if not args.no_restart:
        subprocess.run(["systemctl", "restart", "ads-pilot"], check=False)
        print("ads-pilot restarted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
