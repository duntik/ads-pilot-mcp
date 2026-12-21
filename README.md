# ads-pilot-mcp

A self-hosted [MCP](https://modelcontextprotocol.io) server that lets Claude (or any
MCP client) work on a business's own **Google Ads**, **Google Analytics 4** and
**Search Console**: read performance, make real changes to the ads account, and say
what is happening on the website and what to fix.

It is a maintained fork of [MCP Ads](https://github.com/RoyAzran/mcp-ads) by Roy
Azran (MIT), built for one self-hosted account rather than a hosted multi-tenant
service. Upstream's original README is kept in
[`docs/UPSTREAM_README.md`](docs/UPSTREAM_README.md).

## What this fork adds

### Google Ads changes that actually happen
Upstream ships ~220 generated `gads_*` write tools that ignore their parameters and
report success without writing anything; upstream hides and refuses them. ads-pilot
re-implements **55 write actions** under the same names, on `GoogleAdsService.Mutate`
([`tools/google_ads_pilot.py`](tools/google_ads_pilot.py)):

- pause / enable / remove campaigns, ad groups, ads and keywords (single and bulk)
- budgets, bidding strategies (Maximise conversions / value, target CPA / ROAS,
  Maximise clicks with a CPC cap), location targeting (presence vs interest)
- edit responsive search ads in place, final URLs, display paths
- campaign, ad-group and shared negative keyword lists
- image, call and structured-snippet assets, attached to campaigns, ad groups or the account
- campaign and account conversion goals
- `gads_mutate`: any Mutate operation in Google Ads API JSON, for everything else

Plus repaired reads: change history, conversions by action, GAQL field discovery.

### Site insights: answers, not raw tables
[`tools/site_insights.py`](tools/site_insights.py) joins Search Console, GA4 and Google
Ads into plain findings with a likely reason and a next step:

| Action | What it tells you |
|---|---|
| `report_site_digest` | one prioritised fix list from everything below |
| `gsc_traffic_changes` | pages / queries that gained or lost search clicks (vs previous period or last year) and why: ranking fell, demand changed, CTR changed |
| `gsc_seo_opportunities` | page-two queries (with the extra clicks top 3 would bring), results shown high but rarely clicked, pages competing for one query |
| `gsc_content_decay` | pages that used to bring traffic and fade, and pages that rise |
| `gsc_branded_split` | searches for the business by name vs new demand, and the pages that gained or lost new demand |
| `gsc_ai_search` | clicks and impressions inside AI Overviews / AI Mode, their share, and the pages shown there |
| `gsc_index_audit` | pages Google has not indexed, the reason, what to do, and what dropped out since the last check |
| `ga4_landing_page_changes` | visits and leads per landing page, pages with visits but no leads |
| `report_site_ads_vs_organic` | paid terms already top 3 organically, converting ad terms with no strong organic page, terms spending without leads |
| `report_site_connections` | which Google sign-ins work, and how to fix the rest |

Jump-link URLs (`page#section`, e.g. Elementor tables of contents) are folded into
their page.

### Safety
- **Propose, then confirm.** `gads_mutate` and every campaign / ad group / ad removal
  first validate with Google (`validate_only`) and return a checksum: an HMAC under a
  server secret that expires after 15 minutes. Nothing changes until a second call
  with the same parameters and that checksum. Every other write accepts
  `validate_only=true` as a free dry run.
- **The server tells every agent to ask first.** Analyse, list the exact changes,
  act only on the user's explicit yes; scheduled runs only report.
- **Roles.** `MCP_ADS_ROLE=viewer` makes every write refuse; `editor` / `admin` allow them.
- **Guard rails.** Removing a "negative keyword" refuses location and language
  targets. Conversion-goal changes refuse if a goal is missing. Image downloads refuse
  private and loopback addresses.

### Runs itself
- [`pilot_http.py`](pilot_http.py): streamable-HTTP MCP behind a bearer token, `/healthz`
  without auth (upstream's FastAPI mount fails with HTTP 500).
- [`deploy/`](deploy/): installs into a Debian container as an unprivileged, hardened
  systemd service.
- **Self-updating:** every 10 minutes it pulls `main`, runs the test suite in a separate
  worktree, restarts, checks health, and rolls back if anything fails. A failed
  commit is remembered and skipped.
- **Upstream sync:** twice a week a GitHub Action merges new upstream commits into a
  branch, tests them and opens a pull request. Nothing reaches `main` without a
  manual merge.

## Install

Target: a Debian/Ubuntu container or VM (tested on a Proxmox LXC with Debian 13) that
already has an `mcp-ads` environment file at `/etc/ads-mcp/mcp-ads.env` with your
Google credentials and `MCP_PROXY_TOKEN`.

```bash
# inside the container, as root
command -v curl >/dev/null || apt-get install -y curl
curl -fsSL https://raw.githubusercontent.com/duntik/ads-pilot-mcp/main/deploy/install.sh | bash
```

The installer:
1. clones to `/opt/ads-pilot` and builds a venv;
2. runs the tests;
3. swaps the old `mcp-ads` service for `ads-pilot`;
4. starts the update timer.

If the new service is not healthy within 90 seconds, the old one is restored.

| Variable | Purpose |
|---|---|
| `MCP_PROXY_TOKEN` | required; the MCP client sends it as `Authorization: Bearer …` |
| `MCP_BIND` / `MCP_PORT` | listen address (default `127.0.0.1:8000`; the installer picks `0.0.0.0` when the tunnel runs elsewhere) |
| `MCP_ADS_ROLE` | `viewer`, `editor` or `admin` (default) |
| `ALLOWED_HOSTS` | public hostname(s) the server is reached by, e.g. your tunnel |
| `GOOGLE_*` | OAuth client, developer token, refresh tokens (see [`.env.example`](.env.example)) |
| `GA4_PROPERTY_ID`, `GSC_SITE_URL` | optional defaults when your Google account sees several properties / sites |

Logs: `journalctl -u ads-pilot -f`; updates: `journalctl -u ads-pilot-update`.
Force an update now: `bash /opt/ads-pilot/deploy/update.sh --force`.

### Connect Analytics and Search Console
Enable **Google Analytics Data API**, **Google Analytics Admin API** and **Google
Search Console API** in your Cloud project, then run:

```bash
/opt/ads-pilot/.venv/bin/python /opt/ads-pilot/deploy/login.py
```

It works on a headless server: open the link, approve, paste the address back. It
stores `GA4_REFRESH_TOKEN` and `GSC_REFRESH_TOKEN` only, with exactly the scopes
the tools refresh with, so the Google Ads sign-in is never touched. A backup of the
env file is kept.

If Analytics and Search Console live under different Google accounts, run it twice:
once with `--only analytics`, once with `--only search_console`.

Then ask your assistant for `report_site_connections`.

### Connect Claude
Add a custom connector pointing at `https://<your-host>/mcp` with the header
`Authorization: Bearer <MCP_PROXY_TOKEN>`. The server exposes one dispatcher per
platform (`google_ads_action`, `ga4_action`, `gsc_action`, `reports_action`, …) plus
`list_actions` for discovery.

## Development

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest -q tests          # offline, no Google calls
.venv/bin/python scripts/check_gads_stubs.py  # no placeholder tool may be reachable
```

- New Google Ads wrappers go in `tools/google_ads_pilot.py`: use the `@_pilot_tool`
  decorator and `run_mutate`, list the name in [`pilot_registry.py`](pilot_registry.py),
  and add offline tests.
- Never commit account IDs, domains or secrets: everything account-specific lives in
  the env file on the server.
- Changes reach `main` through pull requests. The server deploys `main` automatically.

## Credits and license

- [MCP Ads](https://github.com/RoyAzran/mcp-ads) by Roy Azran, MIT: the base server
  and most of its ~3,000 actions.
- The propose-and-confirm pattern is adapted from Google's
  [google-ads-mcp](https://github.com/googleads/google-ads-mcp) (Apache-2.0).
- ads-pilot additions © 2026 duntik, MIT. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
