"""Offline tests for the 2026-12-21 upstream review: AI answers, branded split,
readable tool errors, whole-site totals and account currency."""

import asyncio
import json
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("GOOGLE_ADS_CUSTOMER_ID", "1234567890")

import tools.site_insights as si  # noqa: E402
from tool_errors import explain, redact  # noqa: E402

SITE = "sc-domain:example.com"
END = "2026-12-18"  # current 2026-11-21..12-18, previous 2026-10-24..11-20


class _FakeGSC:
    def __init__(self, answer):
        self.answer, self.bodies = answer, []

    def searchanalytics(self):
        return self

    def query(self, siteUrl, body):
        self.bodies.append(body)
        rows = self.answer(body)
        return SimpleNamespace(execute=lambda: {"rows": rows} if rows else {})


def _row(keys, clicks, impressions, position=None):
    row = {"clicks": clicks, "impressions": impressions, "ctr": clicks / impressions if impressions else 0}
    if keys:
        row["keys"] = keys
    if position is not None:
        row["position"] = position
    return row


@pytest.fixture()
def gsc(monkeypatch):
    def install(answer):
        fake = _FakeGSC(answer)
        monkeypatch.setattr(si, "_gsc", lambda: (fake, lambda svc, site_url: site_url or SITE))
        return fake
    return install


def _ai_answer(body):
    now, ai = body["startDate"] >= "2026-11-21", body.get("scope") == "generativeAi"
    if body["dimensions"] == ["page"]:
        if ai:
            return [_row(["/hgv"], 4, 200)] if now else [_row(["/hgv"], 1, 50), _row(["/old"], 0, 20)]
        return [_row(["/hgv"], 20, 800, 9.0), _row(["/other"], 60, 200, 3.0)]
    if ai:
        return [_row([], 10, 300)] if now else [_row([], 5, 100)]
    return [_row([], 80, 1000, 8.0)] if now else [_row([], 100, 1000, 8.0)]


# --- AI answers -------------------------------------------------------------

def test_ai_search_splits_and_never_adds(gsc):
    fake = gsc(_ai_answer)
    res = si.gsc_ai_search(end_date=END)
    assert res["now"]["all"]["clicks"] == 80
    assert res["now"]["in_ai_answers"]["clicks"] == 10
    assert res["now"]["outside_ai_answers"] == {"clicks": 70, "impressions": 700, "ctr": "10.0%"}
    assert (res["before"]["ai_share_of_impressions_pct"], res["now"]["ai_share_of_impressions_pct"]) == (10.0, 30.0)
    page = res["pages_in_ai_answers"][0]
    assert page["page"] == "/hgv" and page["ai_share_of_impressions_pct"] == 25.0 and page["ai_impressions_before"] == 50
    assert res["no_longer_in_ai_answers"] == ["/old"]
    assert "position" not in json.dumps(res["pages_in_ai_answers"])
    assert any("9-11 November" in n for n in res["notes"])
    ai_bodies = [b for b in fake.bodies if b.get("scope")]
    assert ai_bodies and all(b["scope"] == "generativeAi" and b["type"] == "web" for b in ai_bodies)
    assert not any(d in b["dimensions"] for b in ai_bodies for d in ("query", "searchAppearance", "brandedClassification"))


def test_ai_search_respects_the_first_day_of_data(gsc):
    fake = gsc(_ai_answer)
    res = si.gsc_ai_search(days=28, end_date="2026-06-01")
    assert res["current"].startswith("2026-05-18") and res["before"] is None and res["compared_with"] is None
    assert min(b["startDate"] for b in fake.bodies) == "2026-05-18"
    with pytest.raises(Exception, match="2026-05-18"):
        si.ai_search(end_date="2026-05-01")
    with pytest.raises(ValueError, match="search_type"):
        si.ai_search(end_date=END, search_type="image")


def test_ai_search_without_ai_rows_is_an_answer(gsc):
    gsc(lambda body: [] if body.get("scope") else [_row([], 5, 100, 4.0)])
    res = si.gsc_ai_search(end_date=END)
    assert res["now"]["in_ai_answers"]["impressions"] == 0 and res["pages_in_ai_answers"] == []
    assert any("not an error" in n for n in res["notes"])


# --- Branded split ----------------------------------------------------------

def _brand_answer(now_clicks, before_clicks):
    def answer(body):
        now = body["startDate"] >= "2026-11-21"
        clicks = now_clicks if now else before_clicks
        if body["dimensions"] == ["brandedClassification"]:
            return [_row(["NON_BRANDED"], clicks, 5000, 19.0), _row(["BRANDED"], 60, 270, 3.0)]
        return [_row(["/", "BRANDED"], 50, 260, 2.0), _row(["/hgv", "NON_BRANDED"], clicks, 1800, 12.0)]
    return answer


def test_branded_split(gsc):
    gsc(_brand_answer(360, 225))
    res = si.gsc_branded_split(end_date=END)
    assert res["non_branded"]["clicks_change_pct"] == 60.0 and res["branded"]["clicks_change_pct"] == 0.0
    assert res["branded_share_of_clicks_pct"] == 14.3
    assert res["non_branded_winners"] == [{"page": "/hgv", "clicks_before": 225, "clicks_now": 360, "change": 135}]
    assert any("5 December 2026" in n for n in res["notes"])


def test_branded_split_unavailable_is_unknown_not_zero(gsc):
    gsc(lambda body: [])
    res = si.gsc_branded_split(end_date=END)
    assert res["available"] is False and "non_branded" not in res


# --- Digest -----------------------------------------------------------------

def test_digest_reports_new_demand_and_ai_share(gsc, monkeypatch):
    monkeypatch.setattr(si, "landing_page_changes", lambda *a, **k: {})
    monkeypatch.setattr(si, "ads_vs_organic", lambda *a, **k: {})
    monkeypatch.setattr(si, "content_decay", lambda *a, **k: {})
    monkeypatch.setattr(si, "seo_opportunities", lambda *a, **k: {})
    monkeypatch.setattr(si, "traffic_changes", lambda *a, **k: {"totals": {"clicks_change_pct": -20.0}})
    real = si._periods
    monkeypatch.setattr(si, "_periods", lambda days, compare, end="", lag=3: real(days, compare, end or END, lag))
    brand = _brand_answer(100, 225)
    gsc(lambda body: brand(body) if "brandedClassification" in body["dimensions"] else _ai_answer(body))
    res = si.report_site_digest()
    assert not res["errors"]
    items = [t["what"] for t in res["fix_list"]]
    assert any(i.startswith("Non-branded search clicks fell -56%") for i in items)
    assert any("inside AI answers rose (10.0% -> 30.0%)" in i for i in items)
    assert res["summary"]["ai_answers"]["now"]["ai_share_of_impressions_pct"] == 30.0
    assert res["summary"]["branded_vs_new_demand"]["non_branded"]["now"]["clicks"] == 100


def test_new_tools_are_registered_as_reads():
    import mcp_server  # noqa: F401
    from permissions import WRITE_TOOLS, _looks_like_write_tool
    from tool_registry import _category_for_tool, _get_registry

    for name in ("gsc_ai_search", "gsc_branded_split"):
        assert name in _get_registry()["gsc_action"]
        assert _category_for_tool(name, "tools.site_insights") == "gsc_action"
        assert name not in WRITE_TOOLS and not _looks_like_write_tool(name)


# --- gsc_compare_periods ----------------------------------------------------

def test_compare_periods_totals_cover_the_whole_site(monkeypatch):
    import tools.gsc as g

    def answer(body):
        now = body["startDate"] == "2026-11-21"
        if not body.get("dimensions"):
            return [_row([], 426 if now else 286, 51302 if now else 25789, 19.0)]
        return [_row(["/"], 79 if now else 91, 1348, 14.0)]

    monkeypatch.setattr(g, "_svc", lambda: _FakeGSC(answer))
    args = ("2026-10-24", "2026-11-20", "2026-11-21", "2026-12-18", SITE)
    for dims in ("page", ""):
        res = json.loads(g.gsc_compare_periods(*args, dimensions=dims, row_limit=1))
        assert "error" not in res
        assert (res["summary"]["period1"]["total_clicks"], res["summary"]["period2"]["total_clicks"]) == (286, 426)
        assert res["summary"]["clicks_change_pct"] == 49.0
        assert ("note" in res["summary"]) is bool(dims)
    assert json.loads(g.gsc_compare_periods(*args, dimensions="page"))["period1_rows"][0]["page"] == "/"


# --- Errors -----------------------------------------------------------------

def _call_slim(tool, args):
    from auth import current_user_ctx
    from slim_mcp import slim_mcp

    async def run():
        token = current_user_ctx.set(SimpleNamespace(id=1, email="test@example.com", role="admin"))
        try:
            return await slim_mcp.call_tool(tool, args)
        finally:
            current_user_ctx.reset(token)

    try:
        return str(asyncio.run(run()))
    except Exception as exc:  # call_tool raises here; the protocol layer turns it into an error result
        return str(exc)


def test_slim_errors_carry_the_reason(monkeypatch):
    assert "does not support it" in _call_slim("gsc_action", {"action": "gsc_core_web_vitals"})
    assert "gsc_no_such_action" in _call_slim("gsc_action", {"action": "gsc_no_such_action"})

    async def boom(*args):
        raise RuntimeError("invalid_grant for refresh_token=1//0abcdefghijklmnop")
    monkeypatch.setattr("slim_mcp.dispatch", boom)
    text = _call_slim("gsc_action", {"action": "gsc_branded_split", "params": {}})
    assert "invalid_grant" in text and "0abcdefghijklmnop" not in text


def test_redact(monkeypatch):
    monkeypatch.setenv("MCP_PROXY_TOKEN", "plain-looking-value-42")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "another-odd-value")
    for leak in ("plain-looking-value-42", "another-odd-value", "ya29.a0AfB_byC-1", "1//0gabcdefghijkl",
                 "GOCSPX-abc_DEF", "Bearer abcdefgh12345", "access_token=qwertyuiop",
                 '"client_secret": "zxcvbnm123"', "developer-token: AbCdEf123456"):
        secret = leak.split("=")[-1].split(": ")[-1].split(" ")[-1].strip('"')
        assert secret not in redact(f"call failed ({leak}) for customer 123"), leak
    keep = "match_type must be BROAD, PHRASE or EXACT, got 'broadd'"
    assert redact(keep) == keep
    # A secret sitting on the length cut must not survive in part.
    long = explain("x", ValueError("a" * 790 + " plain-looking-value-42"))
    assert "plain" not in long


def test_explain_reads_google_ads_failures():
    class GoogleAdsException(Exception):
        failure = SimpleNamespace(errors=[SimpleNamespace(message="Budget is too low.")])
        request_id = "abc"

    assert explain("gads_x", GoogleAdsException(1, 2)) == "gads_x failed: Budget is too low. (request abc)"
    assert explain("x", KeyError("spend")) == "x failed: KeyError: 'spend'"


# --- Currency ---------------------------------------------------------------

def test_health_audit_names_the_account_currency(monkeypatch):
    import tools.agency as ag

    customer = SimpleNamespace(currency_code="EUR")

    def search(customer_id, query):
        assert "customer.currency_code" in query
        metrics = SimpleNamespace(cost_micros=80_000_000, impressions=10, conversions=0)
        if "search_term_view" in query:
            return [SimpleNamespace(customer=customer, metrics=metrics,
                                    search_term_view=SimpleNamespace(search_term="free test"))]
        return [SimpleNamespace(customer=customer, metrics=metrics, ad_group_criterion=SimpleNamespace(
            quality_info=SimpleNamespace(quality_score=3)))]

    monkeypatch.setattr(ag, "_google_ads_client",
                        lambda cid: SimpleNamespace(get_service=lambda name: SimpleNamespace(search=search)))
    res = asyncio.run(ag.agency_account_health_audit(google_ads_customer_id="123"))
    assert "errors_google" not in res
    text = " ".join(res["quick_wins"])
    assert "EUR 80/mo" in text and "EUR 80 wasted" in text and "$" not in text


def test_no_dollar_sign_before_amounts():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in ("agency.py", "reports.py", "google_ads_management.py"):
        with open(os.path.join(root, "tools", name), encoding="utf-8") as fh:
            assert "${" not in fh.read(), name

