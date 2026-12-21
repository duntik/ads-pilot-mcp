"""Names of the Google Ads actions that ads-pilot implements for real.

Kept in a dependency-free module so tool_registry.py and permissions.py can read
it at import time without pulling in the Google Ads client.

Upstream mcp-ads ships ~220 generated `gads_*` write stubs that run an unrelated
SELECT and report success; upstream hides and refuses them. Every name below is
re-registered by tools/google_ads_pilot.py with a real implementation, so the
registry must stop treating it as broken. tests/test_pilot_registry.py fails if
this list and the module drift apart.
"""

# Actions that write to the account (blocked for the "viewer" role).
PILOT_WRITE_ACTIONS: frozenset[str] = frozenset({
    # generic
    "gads_mutate",
    # campaigns
    "gads_pause_campaign",
    "gads_bulk_pause_campaigns",
    "gads_bulk_enable_campaigns",
    "gads_remove_campaign",
    "gads_bulk_remove_campaigns",
    "gads_update_campaign",
    "gads_set_campaign_geo_target_type",
    "gads_update_budget",
    "gads_set_maximize_conversions",
    "gads_set_target_cpa",
    "gads_set_maximize_conversion_value",
    "gads_set_target_roas",
    "gads_set_maximize_clicks",
    # ad groups
    "gads_pause_ad_group",
    "gads_enable_ad_group",
    "gads_remove_ad_group",
    "gads_bulk_pause_ad_groups",
    "gads_bulk_enable_ad_groups",
    "gads_bulk_remove_ad_groups",
    "gads_update_ad_group",
    # ads
    "gads_pause_ad",
    "gads_enable_ad",
    "gads_remove_ad",
    "gads_bulk_pause_ads",
    "gads_bulk_enable_ads",
    "gads_bulk_remove_ads",
    "gads_bulk_update_ad_status",
    "gads_update_ad",
    "gads_set_ad_final_urls",
    "gads_update_rsa_paths",
    "gads_bulk_set_ad_final_urls",
    # keywords
    "gads_bulk_pause_keywords",
    "gads_bulk_enable_keywords",
    "gads_bulk_remove_keywords",
    "gads_remove_keyword",
    "gads_update_keyword",
    "gads_bulk_update_keyword_bids",
    # negatives
    "gads_add_campaign_negative_keyword",
    "gads_remove_campaign_negative_keyword",
    "gads_add_ad_group_negative_keyword",
    "gads_create_shared_negative_list",
    "gads_add_keywords_to_shared_list",
    "gads_attach_shared_list_to_campaign",
    # assets
    "gads_create_image_asset",
    "gads_create_call_asset",
    "gads_create_structured_snippet_asset",
    "gads_attach_asset_to_campaign",
    "gads_detach_asset_from_campaign",
    "gads_attach_asset_to_ad_group",
    "gads_detach_asset_from_ad_group",
    "gads_attach_asset_to_customer",
    "gads_detach_asset_from_customer",
    # conversion goals
    "gads_set_campaign_conversion_goals",
    "gads_set_customer_conversion_goals",
})

# Read-only actions ads-pilot adds or repairs.
PILOT_READ_ACTIONS: frozenset[str] = frozenset({
    "gads_change_history",
    "google_ads_change_history",
    "google_ads_conversion_performance_by_action",
    "gads_gaql_fields",
})

# Site insights (tools/site_insights.py): Search Console + GA4 + Ads analysis.
PILOT_SITE_ACTIONS: frozenset[str] = frozenset({
    "gsc_traffic_changes",
    "gsc_seo_opportunities",
    "gsc_content_decay",
    "gsc_ai_search",
    "gsc_index_audit",
    "gsc_branded_split",
    "ga4_landing_page_changes",
    "report_site_ads_vs_organic",
    "report_site_connections",
    "report_site_digest",
})

PILOT_READ_ACTIONS = PILOT_READ_ACTIONS | PILOT_SITE_ACTIONS

PILOT_ACTIONS: frozenset[str] = PILOT_WRITE_ACTIONS | PILOT_READ_ACTIONS

# Upstream stubs that were still callable and answered "success" without
# writing anything, and that ads-pilot does not implement. They are refused by
# dispatch() like the rest of upstream's broken set.
FAKE_SUCCESS_STUBS: frozenset[str] = frozenset({
    "gads_promote_campaign_draft",
    "gads_link_merchant_center",
})
