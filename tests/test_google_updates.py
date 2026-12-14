"""Offline tests for tools/google_updates.py and its use in site insights."""

import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("GOOGLE_ADS_CUSTOMER_ID", "1234567890")

import tools.google_updates as gu  # noqa: E402
import tools.site_insights as si  # noqa: E402
from tests.test_site_insights import _row, gsc  # noqa: E402,F401  (fixture)

D = date.fromisoformat


def _reset_cache():
    gu._cache.update(at=0.0, items=None)


def test_bundled_history_is_found_for_its_dates():
    prev, cur = (D("2026-08-27"), D("2026-09-23")), (D("2026-09-24"), D("2026-10-21"))
    found, note = gu.between(prev, cur)
    names = {u["name"]: u for u in found}
    assert "September 2026 spam update" in names
    assert names["September 2026 spam update"]["timing"] == "current"
    assert names["September 2026 spam update"]["url"].startswith("https://status.search.google.com/incidents/")
    assert "disabled" in note
    assert [u["start"] for u in found] == sorted((u["start"] for u in found), reverse=True)


def test_live_feed_adds_newer_updates_in_pacific_days(monkeypatch):
    monkeypatch.setenv("ADS_PILOT_GOOGLE_UPDATES_FEED", "on")
    _reset_cache()
    feed = [{"id": "new1", "external_desc": "December 2026 core update", "service_name": "Ranking",
             "begin": "2026-12-03T02:00:00+00:00", "end": None},  # 2 Dec in Pacific Time
            {"id": "bad"}]
    calls = []
    monkeypatch.setattr(gu, "_fetch_feed", lambda: calls.append(1) or gu.parse_feed(feed))
    found, note = gu.between((D("2026-11-04"), D("2026-12-01")), (D("2026-12-02"), D("2026-12-11")))
    new = [u for u in found if u["name"] == "December 2026 core update"]
    assert new and new[0]["start"] == "2026-12-02" and new[0]["end"] is None and new[0]["timing"] == "current"
    assert note is None
    gu.between((D("2026-11-04"), D("2026-12-01")), (D("2026-12-02"), D("2026-12-11")))
    assert len(calls) == 1  # cached
    _reset_cache()


def test_feed_failure_falls_back_to_bundle(monkeypatch):
    monkeypatch.setenv("ADS_PILOT_GOOGLE_UPDATES_FEED", "on")
    _reset_cache()

    def boom():
        raise OSError("blocked")
    monkeypatch.setattr(gu, "_fetch_feed", boom)
    found, note = gu.between((D("2026-08-27"), D("2026-09-23")), (D("2026-09-24"), D("2026-10-21")))
    assert any(u["name"] == "September 2026 spam update" for u in found)
    assert "could not be read" in note
    _reset_cache()


def test_far_away_updates_are_not_listed():
    found, _ = gu.between((D("2019-01-01"), D("2019-01-28")), (D("2019-01-29"), D("2019-02-25")))
    assert found == []


def test_traffic_changes_and_digest_show_ranking_update(monkeypatch, gsc):
    cur_start = si._periods(28, "previous")[0].isoformat()
    update = {"name": "Test core update", "service": "Ranking", "start": cur_start, "end": None,
              "timing": "current", "url": "https://status.search.google.com/incidents/x"}
    monkeypatch.setattr(gu, "between", lambda prev, cur: ([update], None))

    def answer(body):
        now = body["startDate"] == cur_start
        if body["dimensions"] == ["page"]:
            return [_row(["/lessons"], 20 if now else 60, 900, 9.0 if now else 3.0)]
        if body["dimensions"] == ["query", "page"]:
            return [_row(["q", "/lessons"], 1, 100, 6.0)]
        return [_row(["q"], 1, 100, 6.0)]

    gsc(answer)
    res = si.gsc_traffic_changes(dimension="page")
    assert res["google_updates"] == [update] and "google_updates_note" not in res

    monkeypatch.setattr(si, "landing_page_changes", lambda *a, **k: {})
    monkeypatch.setattr(si, "ads_vs_organic", lambda *a, **k: {})
    digest = si.report_site_digest()
    assert digest["summary"]["google_updates"][0].startswith("Test core update")
    assert any("Google ranking update" in t["what"] for t in digest["fix_list"])


def test_traffic_changes_survives_broken_updates(monkeypatch, gsc):
    monkeypatch.setattr(gu, "between", lambda prev, cur: (_ for _ in ()).throw(RuntimeError("x")))
    gsc(lambda body: [_row(["/a"], 10, 100, 5.0)])
    res = si.gsc_traffic_changes(dimension="page")
    assert res["google_updates"] == [] and "could not be checked" in res["google_updates_note"]


def test_bundle_has_the_open_december_core_update():
    found, _ = gu.between((D("2026-10-20"), D("2026-11-16")), (D("2026-11-17"), D("2026-12-14")))
    dec = [u for u in found if u["name"] == "December 2026 core update"]
    assert dec and dec[0]["end"] is None and dec[0]["timing"] == "current"
