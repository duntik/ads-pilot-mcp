# Changelog

## ads-pilot 1.1.0

- Site insights: `report_site_digest`, `gsc_traffic_changes`,
  `gsc_seo_opportunities`, `gsc_content_decay`, `ga4_landing_page_changes`,
  `report_site_ads_vs_organic`, `report_site_connections`.
- `deploy/login.py` requests exactly the scopes the GA4 / Search Console tools
  refresh with (a narrower grant made every refresh fail with invalid_scope)
  and writes per-service tokens only.
- Twice-weekly upstream sync workflow opens a PR; nothing auto-merges.

## ads-pilot 1.0.0 (fork of mcp-ads 1.0.0 @ 24c8cd5)

- 59 Google Ads actions re-implemented for real on GoogleAdsService.Mutate
  (see README); the two stubs that still faked success are refused.
- `gads_mutate` with propose-and-confirm; `gads_gaql_fields` for GAQL field
  discovery.
- `pilot_http.py` HTTP launcher with bearer auth and `/healthz`.
- `deploy/`: installer, hardened systemd unit, self-update with test gate and
  rollback.
- CI runs the offline test suite and the stub check.

## 1.0.0

First public release. The complete MCP Ads server, extracted from the codebase
that runs mcp-ads.com:

- ~3,100 registered actions across Google Ads, Meta Ads, GA4, Search Console,
  Tag Manager, Google Sheets, WordPress (incl. WooCommerce/Elementor/SEO
  plugins), Snapchat Ads, Microsoft Ads, TikTok Ads, LinkedIn Ads, Meta Ad
  Library and OpenAI/ChatGPT Ads, behind 17 category dispatchers.
- Single-user credential backend: env vars plus an optionally-encrypted local
  store. No database required.
- stdio and streamable-HTTP transports; NPX CLI proxy in `cli/`.
- Google Ads Transparency family ships off by default.
