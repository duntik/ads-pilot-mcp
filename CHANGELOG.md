# Changelog

## ads-pilot 1.5.0

- `gsc_index_audit`: which pages Google has not indexed, why and what to do.
  Checks every sitemap page and every page shown in the last 90 days with the
  URL Inspection API, separates problems from normal redirects and copies, and
  remembers the answers, so the next call continues, and shows pages that
  dropped out of the index. Search Console's own Page indexing report has no
  API; addresses from its export can be passed as `extra_urls`.
- `report_site_digest` includes the remembered result (no extra requests).

## ads-pilot 1.4.0

- `gsc_ai_search`: clicks and impressions inside AI Overviews and AI Mode, their
  share of all search traffic, period against period, and the pages shown there
  (Search Console API `scope=generativeAi`, data from 2026-05-18).
- `gsc_branded_split`: branded vs non-branded search clicks by Google's own
  classification, with the pages that gained or lost non-branded clicks.
- `report_site_digest` includes both, and adds a fix-list item when non-branded
  clicks fall or when clicks fall while the AI share rises.
- A failed action says why again. mcp versions after 2.0 answer unexpected
  exceptions with "Error executing tool" only; the slim server now passes the
  reason on, with credential values removed (`tool_errors.py`).
- `gsc_compare_periods` totals cover the whole site. With `dimensions` set they
  used to add up only the rows shown (`row_limit`, 10 by default).
- Audit and report texts name the account's currency instead of printing "$".

## ads-pilot 1.3.0

- Negative keywords are checked against the account's own active keywords
  before they are added: `gads_add_campaign_negative_keyword`,
  `gads_add_ad_group_negative_keyword`, `gads_add_keywords_to_shared_list` and
  `gads_attach_shared_list_to_campaign` refuse (nothing changed) when a
  negative would block one of them, unless `allow_conflicts=true`. A dry run
  (`validate_only=true`) reports the conflicts. Shared-list additions list the
  campaigns the list applies to.
- `gads_set_campaign_ai_max`, `gads_bulk_set_ai_max_search_campaigns` and
  `gads_set_pmax_auto_created_assets` work again: they built their settings
  with types from another API version (or a type that does not exist) and
  failed before reaching Google.
- `gsc_traffic_changes` lists Google's own ranking/indexing updates and
  incidents near the compared periods (`google_updates`), from a bundled
  history plus Google's live status feed (cached 6 h;
  `ADS_PILOT_GOOGLE_UPDATES_FEED=off` to use the bundle only).
  `report_site_digest` shows them in its summary and adds a first-priority
  item when search clicks fell during a ranking update.
- `ga4_realtime` is a tool again. In 1.2.0 its `@mcp.tool()` ended up on the
  `_realtime_window` helper, so the server listed the helper and not
  `ga4_realtime`. A test now checks that no `_`-prefixed helper is a tool.

## ads-pilot 1.2.0

- Every executed Google Ads change (not dry runs or proposals) is appended to
  an audit log: `$MCP_ADS_HOME/ads-pilot-audit.jsonl` by default,
  `ADS_PILOT_AUDIT_LOG` to move it, `ADS_PILOT_AUDIT_LOG=off` to disable.
- `subscriptions/listen` is no longer served; clients cannot hold a
  long-lived stream open against the stateless server.
- `ga4_realtime` takes `minutes` (1-30) for a shorter look-back window.
- Server instructions and `gads_gaql_fields` warn that a status filter on
  past-period metrics drops spend from paused or removed items.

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
