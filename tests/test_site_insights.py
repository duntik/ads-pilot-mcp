"""Offline tests for tools/site_insights.py with fake Search Console / GA4 / Ads data."""

import os
import sys
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("GOOGLE_ADS_CUSTOMER_ID", "1234567890")

import tools.site_insights as si  # noqa: E402

SITE = "sc-domain:example.com"


class _FakeGSC:
    """searchanalytics().query(...).execute() answering from a function of the body."""

    def __init__(self, answer):
        self.answer = answer
        self.bodies = []

    def searchanalytics(self):
        return self

    def sites(self):
        return SimpleNamespace(list=lambda: SimpleNamespace(execute=lambda: {"siteEntry": [{"siteUrl": SITE}]}))

    def query(self, siteUrl, body):
        self.bodies.append(body)
        rows = self.answer(body) if body.get("startRow", 0) == 0 else []
        return SimpleNamespace(execute=lambda: {"rows": rows})


def _row(keys, clicks, impressions, position):
    return {"keys": keys, "clicks": clicks, "impressions": impressions,
            "ctr": clicks / impressions if impressions else 0, "position": position}


@pytest.fixture()
def gsc(monkeypatch):
    holder = {}

    def install(answer):
        fake = _FakeGSC(answer)
        monkeypatch.setattr(si, "_gsc", lambda: (fake, lambda svc, site_url: site_url or SITE))
        holder["fake"] = fake
        return fake

    return install


def test_periods_previous_and_year():
    cs, ce, ps, pe = si._periods(28, "previous", end_date="2026-12-01")
    assert (ce - cs).days == 27 and pe == cs - timedelta(days=1) and (pe - ps).days == 27
    cs, ce, ps, pe = si._periods(28, "year", end_date="2026-12-01")
    assert (cs - ps).days == 364 and cs.weekday() == ps.weekday()
    with pytest.raises(ValueError):
        si._periods(28, "nonsense")


def test_traffic_changes_ranks_losers_and_explains(gsc):
    cur_start = si._periods(28, "previous")[0].isoformat()

    def answer(body):
        now = body["startDate"] == cur_start
        return [
            _row(["/lessons"], 20 if now else 60, 900 if now else 1000, 9.0 if now else 3.0),   # ranking fell
            _row(["/hgv"], 50 if now else 30, 800 if now else 500, 4.0 if now else 4.2),        # demand up
        ] + ([] if now else [_row(["/old"], 15, 200, 5.0)])                                  # gone

    gsc(answer)
    res = si.gsc_traffic_changes(dimension="page")
    assert res["losers"][0]["page"] == "/lessons" and "ranking fell" in res["losers"][0]["why"]
    assert res["winners"][0]["page"] == "/hgv"
    assert "/old" in res["lost_completely"]
    assert res["totals"]["clicks_now"] == 70 and res["totals"]["clicks_before"] == 105


def test_opportunities_find_page_two_weak_title_and_competing_pages(gsc):
    gsc(lambda body: [
        _row(["driving lessons dublin", "/lessons"], 10, 800, 7.0),
        _row(["hgv licence", "/hgv"], 2, 300, 2.0),
        _row(["automatic lessons", "/auto"], 5, 200, 6.0),
        _row(["automatic lessons", "/lessons"], 3, 150, 9.0),
    ])
    res = si.gsc_seo_opportunities()
    assert res["page_two_queries"][0]["query"] == "driving lessons dublin"
    assert res["weak_titles"][0]["query"] == "hgv licence"
    assert res["pages_competing_for_one_query"][0]["query"] == "automatic lessons"


def test_content_decay_flags_fading_and_rising(gsc):
    windows = si._month_windows(12)
    index = {w[0].isoformat(): i for i, w in enumerate(windows)}

    def answer(body):
        i = index[body["startDate"]]
        fading = 100 if i < 5 else 10
        rising = 5 if i < 6 else 80
        return [_row(["/fading"], fading, 1000, 4), _row(["/rising"], rising, 1000, 4)]

    gsc(answer)
    res = si.gsc_content_decay()
    assert res["fading_pages"][0]["page"] == "/fading" and res["fading_pages"][0]["drop_pct"] >= 80
    assert res["rising_pages"][0]["page"] == "/rising"


def test_landing_pages_and_no_lead_pages(monkeypatch):
    import tools.ga4 as ga4

    calls = []

    def fake_run(property_id, body):
        calls.append(body)
        now = len(calls) == 1
        rows = [("/lessons", 200 if now else 120, 0), ("/contact", 30, 6 if now else 2)]
        return {"dimensionHeaders": [{"name": "landingPage"}],
                "metricHeaders": [{"name": "sessions"}, {"name": "keyEvents"}, {"name": "engagementRate"}],
                "rows": [{"dimensionValues": [{"value": p}],
                          "metricValues": [{"value": str(s)}, {"value": str(k)}, {"value": "0.5"}]} for p, s, k in rows]}

    monkeypatch.setattr(ga4, "_run_report", fake_run)
    res = si.ga4_landing_page_changes()
    assert res["winners"][0]["page"] == "/lessons"
    assert res["visits_but_no_leads"][0]["page"] == "/lessons"
    assert calls[0]["dimensionFilter"]["filter"]["stringFilter"]["value"] == "Organic Search"


def test_ads_vs_organic(monkeypatch, gsc):
    import tools.google_ads_gads as gads

    def term(t, clicks, cost, conv):
        return SimpleNamespace(search_term_view=SimpleNamespace(search_term=t),
                               metrics=SimpleNamespace(clicks=clicks, cost_micros=int(cost * 1e6), conversions=conv))

    monkeypatch.setattr(gads, "_search", lambda q, c="": [
        term("epic driving school", 20, 15.0, 2), term("hgv training cork", 10, 30.0, 3),
        term("free driving test", 12, 25.0, 0)])
    gsc(lambda body: [_row(["epic driving school"], 40, 100, 1.2), _row(["hgv training cork"], 0, 50, 18.0)])
    res = si.report_site_ads_vs_organic()
    assert res["paid_terms_already_top3_organic"][0]["search_term"] == "epic driving school"
    assert res["converting_ad_terms_weak_in_seo"][0]["search_term"] == "hgv training cork"
    assert res["ad_terms_spending_without_leads"][0]["search_term"] == "free driving test"


def test_digest_survives_a_broken_source(monkeypatch, gsc):
    gsc(lambda body: [_row(["/a"], 10, 100, 5.0)] if "page" in body["dimensions"] else
        [_row(["q", "/a"], 1, 100, 6.0)] if body["dimensions"] == ["query", "page"] else [_row(["q"], 1, 100, 6.0)])
    monkeypatch.setattr(si, "landing_page_changes", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("invalid_grant")))
    monkeypatch.setattr(si, "ads_vs_organic", lambda *a, **k: {"converting_ad_terms_weak_in_seo": [],
                                                                "ad_terms_spending_without_leads": []})
    res = si.report_site_digest()
    assert "landing_pages" in res["errors"] and "fix_list" in res
    assert res["details"]["landing_pages"]["fix"].startswith("The sign-in expired")


def test_tools_route_to_expected_categories():
    import mcp_server  # noqa: F401
    from tool_registry import _category_for_tool

    assert _category_for_tool("gsc_traffic_changes", "tools.site_insights") == "gsc_action"
    assert _category_for_tool("ga4_landing_page_changes", "tools.site_insights") == "ga4_action"
    assert _category_for_tool("report_site_digest", "tools.site_insights") == "reports_action"
    assert date.today()  # keep the import used


def test_anchor_urls_fold_into_their_page(gsc):
    gsc(lambda body: [
        _row(["driving lessons athy", "/athy/#elementor-toc__heading-anchor-0"], 1, 200, 11.2),
        _row(["driving lessons athy", "/athy/#elementor-toc__heading-anchor-4"], 1, 190, 11.5),
        _row(["driving lessons athy", "/athy/"], 0, 150, 16.5),
    ])
    res = si.gsc_seo_opportunities()
    assert res["pages_competing_for_one_query"] == []
    (row,) = res["page_two_queries"]
    assert row["page"] == "/athy/" and row["impressions"] == 200 and row["clicks"] == 2 and row["position"] == 11.2
