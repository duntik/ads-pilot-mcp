"""Offline tests for tools/index_audit.py with a fake site and a fake Google."""

import gzip
import json
import os
import sys
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("GOOGLE_ADS_CUSTOMER_ID", "1234567890")

import tools.gsc as gsc_module  # noqa: E402
import tools.index_audit as ia  # noqa: E402
import tools.site_insights as si  # noqa: E402

SITE = "sc-domain:example.com"
B = "https://example.com"
INDEX = f"<sitemapindex><sitemap><loc>{B}/pages.xml</loc></sitemap></sitemapindex>"


def _pages_xml(*paths):
    return "<urlset>" + "".join(
        f"<url><loc>{B}{p}</loc><image:image><image:loc>{B}/pic.jpg</image:loc></image:image></url>" for p in paths
    ) + "</urlset>"


@pytest.fixture()
def world(monkeypatch, tmp_path):
    w = SimpleNamespace(
        files={f"{B}/sitemap.xml": INDEX, f"{B}/pages.xml": _pages_xml("/", "/new", "/thin")},
        shown=[("/", 100), ("/old", 40), ("/gone", 7), ("/?nocache=1", 3)],
        states={"/": "Submitted and indexed", "/new": "URL is unknown to Google",
                "/thin": "Crawled - currently not indexed", "/old": "Page with redirect", "/gone": "Not found (404)"},
        asked=[], roots=[f"{B}/sitemap.xml"])
    monkeypatch.setenv("MCP_ADS_HOME", str(tmp_path))
    monkeypatch.setattr(ia, "BATCH_SECONDS", 0)

    class Service:
        def sitemaps(self):
            return SimpleNamespace(list=lambda siteUrl: SimpleNamespace(
                execute=lambda: {"sitemap": [{"path": r} for r in w.roots]}))

        def searchanalytics(self):
            rows = [{"keys": [B + p], "clicks": 0, "impressions": n, "ctr": 0, "position": 9} for p, n in w.shown]
            return SimpleNamespace(query=lambda siteUrl, body: SimpleNamespace(execute=lambda: {"rows": rows}))

    def fetch(url):
        if url not in w.files:
            raise OSError("HTTP Error 503")
        return w.files[url]

    def post(url, timeout, headers, json):
        assert url == ia.INSPECT_URL and json["siteUrl"] == SITE and json["languageCode"] == "en-US"
        path = json["inspectionUrl"].removeprefix(B)
        w.asked.append(path)
        state = w.states.get(path, "Submitted and indexed")
        if isinstance(state, int):
            return SimpleNamespace(status_code=state, json=lambda: {"error": {"message": "denied"}})
        return SimpleNamespace(status_code=200, json=lambda: {"inspectionResult": {"indexStatusResult": {
            "coverageState": state, "verdict": "PASS" if "ndexed" in state and "not" not in state else "NEUTRAL"}}})

    monkeypatch.setattr(si, "_gsc", lambda: (Service(), lambda svc, site_url: site_url or SITE))
    monkeypatch.setattr(gsc_module, "_creds", lambda: SimpleNamespace(token="t"))
    monkeypatch.setattr(ia, "_fetch", fetch)
    monkeypatch.setattr(ia.requests, "post", post)
    return w


def _age(days):
    path = ia._state_path(SITE)
    state = json.load(open(path))
    for rec in state["pages"].values():
        rec["checked"] = (date.today() - timedelta(days=days)).isoformat()
    json.dump(state, open(path, "w"))


@pytest.mark.parametrize("text,reason", [
    ("Submitted and indexed", "indexed"), ("Indexed, not submitted in sitemap", "indexed"),
    ("Indexed, though blocked by robots.txt", "indexed"), ("URL is unknown to Google", "unknown"),
    ("Discovered – currently not indexed", "discovered"), ("Crawled - currently not indexed", "crawled"),
    ("Page with redirect", "redirect"), ("Redirect error", "redirect_error"),
    ("Alternate page with proper canonical tag", "alternate"),
    ("Alternative page with proper canonical tag", "alternate"),
    ("Duplicate, Google chose different canonical than user", "duplicate"),
    ("Duplicate without user-selected canonical", "duplicate"), ("Excluded by ‘noindex’ tag", "noindex"),
    ("Not found (404)", "not_found"), ("Soft 404", "soft_404"), ("Blocked by robots.txt", "robots"),
    ("Server error (5xx)", "server_error"), ("Blocked due to access forbidden (403)", "blocked"),
    ("Something new", "other"),
])
def test_classify(text, reason):
    assert ia.classify({"coverageState": text}) == reason
    assert reason in ia.REASONS and (reason == "indexed" or reason in ia._ORDER)


def test_separates_problems_from_normal(world):
    res = si.gsc_index_audit()
    assert res["complete"] and res["checked_now"] == 5
    assert res["sitemap_pages"] == {"total": 3, "checked": 3, "indexed": 1, "not_indexed": 2}
    reasons = {p["reason"]: [i["page"] for i in p["pages"]] for p in res["problems"]}
    # /gone is outside the sitemap but people still saw it; /old is an ordinary redirect
    assert reasons == {"not_found": [f"{B}/gone"], "unknown": [f"{B}/new"], "crawled": [f"{B}/thin"]}
    assert all(p["means"] and p["do"] for p in res["problems"])
    assert res["normal_leave_alone"] == {"redirect": 1}
    assert res["addresses_with_parameters"] == {"nocache": 1} and "/?nocache=1" not in world.asked
    assert "/pic.jpg" not in world.asked


def test_remembers_and_shows_what_changed(world):
    si.gsc_index_audit()
    world.asked.clear()
    assert si.gsc_index_audit()["checked_now"] == 0 and world.asked == []

    _age(3)  # problems are asked about again after 2 days, the rest after refresh_days
    world.states["/new"] = "Submitted and indexed"
    res = si.gsc_index_audit()
    assert sorted(world.asked) == ["/new", "/thin"]
    assert [p["page"] for p in res["changes_last_30_days"]["got_into_google"]] == [f"{B}/new"]

    _age(8)
    world.states["/"] = "Crawled - currently not indexed"
    res = si.gsc_index_audit()
    assert [p["page"] for p in res["changes_last_30_days"]["dropped_out_of_google"]] == [f"{B}/"]


def test_stops_on_time_and_continues(world, monkeypatch):
    world.files[f"{B}/pages.xml"] = _pages_xml(*[f"/p{i}" for i in range(20)])
    world.shown = []
    clock = iter(range(0, 10_000, 10))  # every look at the clock costs ten seconds
    monkeypatch.setattr(ia.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(ia.time, "sleep", lambda s: None)
    first = si.gsc_index_audit(seconds=15)
    assert not first["complete"] and first["checked_now"] == 8 and first["left_to_check"] == 12 and first["next_step"]
    second = si.gsc_index_audit(seconds=100)
    assert second["complete"] and second["checked_now"] == 12 and second["sitemap_pages"]["checked"] == 20
    assert len(world.asked) == len(set(world.asked)) == 20


def test_quota_and_denied(world):
    world.states = dict.fromkeys(world.states, 429)
    res = si.gsc_index_audit()
    assert res["checked_now"] == 0 and res["left_to_check"] == 5 and any("limit" in n for n in res["notes"])
    world.states = dict.fromkeys(world.states, 403)
    res = si.gsc_index_audit()
    assert any("HTTP 403: denied" in n for n in res["notes"]) and res["sitemap_pages"]["checked"] == 0


def test_daily_limit(world, monkeypatch):
    monkeypatch.setattr(ia, "DAILY_LIMIT", 4)
    res = si.gsc_index_audit()
    assert world.asked == [] and any("tomorrow" in n for n in res["notes"])


def test_unreadable_sitemap_keeps_known_pages(world):
    si.gsc_index_audit()
    del world.files[f"{B}/pages.xml"]
    res = si.gsc_index_audit()
    assert res["sitemap_pages"]["total"] == 3 and any("503" in n for n in res["notes"])


def test_page_removed_from_sitemap_leaves_the_problem_list(world):
    si.gsc_index_audit()
    world.files[f"{B}/pages.xml"] = _pages_xml("/", "/new")
    assert "crawled" not in {p["reason"] for p in si.gsc_index_audit()["problems"]}


def test_extra_urls_only_for_this_site(world):
    res = si.gsc_index_audit(extra_urls=f"{B}/more, https://evil.test/x https://notexample.com/y")
    assert "/more" in world.asked and not any("evil" in a or "notexample" in a for a in world.asked)
    assert any("2 of the given" in n for n in res["notes"])


def test_sitemap_reading(monkeypatch):
    files = {f"{B}/i.xml": f"<sitemapindex><loc>{B}/a.xml</loc><loc>{B}/i.xml</loc><loc>https://evil.test/s.xml</loc>"
                           "</sitemapindex>",
             f"{B}/a.xml": f"<urlset><loc><![CDATA[ {B}/x?a=1&b=2 ]]></loc><loc>{B}/y?a=1&amp;b=2</loc></urlset>"}
    monkeypatch.setattr(ia, "_fetch", files.__getitem__)
    urls, problems = ia.sitemap_urls([f"{B}/i.xml"], SITE)
    assert urls == [f"{B}/x?a=1&b=2", f"{B}/y?a=1&b=2"] and len(problems) == 1 and "evil" in problems[0]


def test_fetch_refuses_private_addresses_and_reads_gzip(monkeypatch):
    with pytest.raises(ValueError, match="non-public"):
        ia._fetch("http://127.0.0.1/sitemap.xml")
    import tools.google_ads_pilot as pilot

    monkeypatch.setattr(pilot, "_check_public_url", lambda url: None)

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return gzip.compress(b"<urlset/>")

    monkeypatch.setattr(ia.urllib.request, "build_opener", lambda *a: SimpleNamespace(open=lambda r, timeout: Response()))
    assert ia._fetch(f"{B}/s.xml.gz") == "<urlset/>"


def test_digest_uses_remembered_answers_only(world, monkeypatch):
    for name in ("landing_page_changes", "ads_vs_organic", "content_decay", "seo_opportunities", "branded_split",
                 "ai_search"):
        monkeypatch.setattr(si, name, lambda *a, **k: {})
    assert "run gsc_index_audit" in si.report_site_digest()["summary"]["indexing"]
    si.gsc_index_audit()
    world.asked.clear()
    res = si.report_site_digest()
    assert world.asked == [] and res["summary"]["indexing"]["not_indexed"] == 2
    assert any("2 of 3 checked sitemap pages" in t["what"] for t in res["fix_list"])


def test_registered_as_a_read():
    import mcp_server  # noqa: F401
    from permissions import WRITE_TOOLS, _looks_like_write_tool
    from tool_registry import _get_registry

    assert "gsc_index_audit" in _get_registry()["gsc_action"]
    assert "gsc_index_audit" not in WRITE_TOOLS and not _looks_like_write_tool("gsc_index_audit")
