"""ads-pilot: site insights -- what changed on the website and what to fix.

Read-only analysis on top of Search Console, GA4 and Google Ads. Upstream has
the raw reports (top pages, top queries, side-by-side period lists); these
tools join the periods, rank the movers and attach a plain reason and a next
step, so an assistant can give site and content advice, not just ad advice.

    gsc_traffic_changes          pages / queries that gained or lost search clicks
    gsc_seo_opportunities        page-2 queries, weak titles, pages competing for one query
    gsc_content_decay            pages that used to bring traffic and fade
    gsc_ai_search                links inside AI Overviews / AI Mode, and their share
    gsc_index_audit              pages Google has not indexed, why, and the fix (tools/index_audit.py)
    gsc_branded_split            searches for the business by name vs new demand
    ga4_landing_page_changes     landing pages: visits and leads, period vs period
    report_site_ads_vs_organic   paid search terms vs organic rankings
    report_site_connections      which Google connections work, and how to fix the rest
    report_site_digest           all of the above in one prioritised fix list

Search Console data is final about 3 days later, so periods end 3 days ago.
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from typing import Any, Callable

from tools import google_updates
from tools.google_ads_pilot import _iso_date, _pilot_tool

GSC_LAG_DAYS = 3
_MAX_ROWS = 25000

# Rough organic CTR by position (desktop+mobile blend). Only used to spot
# results that earn far fewer clicks than their position should.
_EXPECTED_CTR = {1: 0.28, 2: 0.15, 3: 0.10, 4: 0.07, 5: 0.05, 6: 0.04, 7: 0.03, 8: 0.025, 9: 0.02, 10: 0.018}


def _expected_ctr(position: float) -> float:
    return _EXPECTED_CTR.get(max(1, round(position)), 0.01)


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------

def _periods(days: int, compare: str, end_date: str = "", lag: int = GSC_LAG_DAYS):
    """(current_start, current_end, previous_start, previous_end) as dates."""
    days = max(1, min(int(days or 28), 480))
    end = date.fromisoformat(_iso_date(end_date)) if end_date else date.today() - timedelta(days=lag)
    start = end - timedelta(days=days - 1)
    mode = (compare or "previous").strip().lower()
    if mode in ("year", "yoy", "last_year"):
        shift = timedelta(days=364)  # same weekdays a year earlier
        return start, end, start - shift, end - shift
    if mode not in ("previous", "prev", "period"):
        raise ValueError("compare must be 'previous' or 'year'")
    return start, end, start - timedelta(days=days), start - timedelta(days=1)


def _label(a: date, b: date) -> str:
    return f"{a.isoformat()} to {b.isoformat()}"


def _pct(new: float, old: float) -> float | None:
    if not old:
        return None
    return round((new - old) / old * 100, 1)


# ---------------------------------------------------------------------------
# Search Console
# ---------------------------------------------------------------------------

def _gsc():
    from tools.gsc import _resolve_site, _svc

    svc = _svc()
    return svc, _resolve_site


def _gsc_rows(svc, site: str, start: date, end: date, dims: list[str], limit: int = 5000,
              search_type: str = "", scope: str = "") -> list[dict]:
    rows: list[dict] = []
    start_row = 0
    limit = max(1, min(int(limit), _MAX_ROWS))
    while True:
        body = {"startDate": start.isoformat(), "endDate": end.isoformat(), "dimensions": dims,
                "rowLimit": min(limit - len(rows), _MAX_ROWS), "startRow": start_row}
        if search_type:
            body["type"] = search_type
        if scope:
            body["scope"] = scope
        batch = svc.searchanalytics().query(siteUrl=site, body=body).execute().get("rows", [])
        for r in batch:
            item = {dims[i]: r["keys"][i] for i in range(len(dims))}
            item.update(clicks=float(r.get("clicks", 0)), impressions=float(r.get("impressions", 0)),
                        ctr=float(r.get("ctr", 0)), position=float(r.get("position", 0)))
            rows.append(item)
        if len(batch) < body["rowLimit"] or len(rows) >= limit:
            return _merge_fragments(rows, dims) if "page" in dims else rows
        start_row += len(batch)


def _merge_fragments(rows: list[dict], dims: list[str]) -> list[dict]:
    """Fold jump-link URLs (page#section, e.g. Elementor's table of contents)
    into their page. Search Console reports each anchor as its own URL, which
    made one page look like several pages competing for the same query.

    Clicks are distinct and add up; one search result showing several anchors
    is one impression, so impressions take the maximum and position the best.
    """
    merged: dict[tuple, dict] = {}
    for r in rows:
        r = dict(r, page=r["page"].split("#", 1)[0])
        key = tuple(r[d] for d in dims)
        m = merged.get(key)
        if m is None:
            merged[key] = r
            continue
        m["clicks"] += r["clicks"]
        m["impressions"] = max(m["impressions"], r["impressions"])
        m["position"] = min(m["position"], r["position"]) if m["position"] and r["position"] else m["position"] or r["position"]
    for m in merged.values():
        m["ctr"] = m["clicks"] / m["impressions"] if m["impressions"] else 0.0
    return list(merged.values())


def _site(svc, resolve, site_url: str) -> str:
    return resolve(svc, site_url)


def _cause(a: dict, b: dict) -> str:
    """Why clicks moved, from impressions / position / CTR (b = current)."""
    imp_change = _pct(b["impressions"], a["impressions"])
    pos_delta = b["position"] - a["position"] if a["position"] and b["position"] else 0
    ctr_change = _pct(b["ctr"], a["ctr"])
    if b["impressions"] == 0:
        return "no longer shown in Google for this (dropped out of the results or the page is gone/not indexed)"
    if pos_delta >= 2:
        return f"ranking fell (average position {a['position']:.1f} -> {b['position']:.1f})"
    if pos_delta <= -2:
        return f"ranking improved (average position {a['position']:.1f} -> {b['position']:.1f})"
    if imp_change is not None and abs(imp_change) >= 25 and abs(pos_delta) < 2:
        return f"search demand changed (impressions {imp_change:+.0f}%, position stable) -- often seasonal"
    if ctr_change is not None and abs(ctr_change) >= 25:
        return f"click-through rate changed ({ctr_change:+.0f}%) at a similar position -- title/description or the results page layout"
    return "mixed small changes"


def _fmt(row: dict) -> dict:
    return {"clicks": round(row["clicks"]), "impressions": round(row["impressions"]),
            "ctr": f"{row['ctr'] * 100:.1f}%", "position": round(row["position"], 1)}


_EMPTY = {"clicks": 0.0, "impressions": 0.0, "ctr": 0.0, "position": 0.0}


def traffic_changes(dimension: str = "page", days: int = 28, compare: str = "previous", site_url: str = "",
                    min_clicks: int = 5, limit: int = 15, end_date: str = "") -> dict:
    dim = {"pages": "page", "queries": "query", "keyword": "query", "keywords": "query"}.get(dimension, dimension)
    if dim not in ("page", "query"):
        raise ValueError("dimension must be 'page' or 'query'")
    cs, ce, ps, pe = _periods(days, compare, end_date)
    svc, resolve = _gsc()
    site = _site(svc, resolve, site_url)
    cur = {r[dim]: r for r in _gsc_rows(svc, site, cs, ce, [dim])}
    prev = {r[dim]: r for r in _gsc_rows(svc, site, ps, pe, [dim])}
    tot = lambda rows, f: sum(r[f] for r in rows.values())  # noqa: E731

    moves = []
    for key in set(cur) | set(prev):
        a, b = prev.get(key, _EMPTY), cur.get(key, _EMPTY)
        if max(a["clicks"], b["clicks"]) < min_clicks:
            continue
        moves.append({dim: key, "clicks_before": round(a["clicks"]), "clicks_now": round(b["clicks"]),
                      "change": round(b["clicks"] - a["clicks"]), "change_pct": _pct(b["clicks"], a["clicks"]),
                      "position_before": round(a["position"], 1) or None, "position_now": round(b["position"], 1) or None,
                      "impressions_before": round(a["impressions"]), "impressions_now": round(b["impressions"]),
                      "why": _cause(a, b) if key in prev else "new: was not getting clicks before"})
    losers = sorted((m for m in moves if m["change"] < 0), key=lambda m: m["change"])[:limit]
    winners = sorted((m for m in moves if m["change"] > 0), key=lambda m: -m["change"])[:limit]
    lost = [m for m in losers if m["clicks_now"] == 0]
    c_clicks, p_clicks = tot(cur, "clicks"), tot(prev, "clicks")
    updates, updates_note = _google_updates((ps, pe), (cs, ce))
    result = {
        "site": site, "dimension": dim,
        "current": _label(cs, ce), "compared_with": _label(ps, pe),
        "totals": {"clicks_now": round(c_clicks), "clicks_before": round(p_clicks),
                   "clicks_change_pct": _pct(c_clicks, p_clicks),
                   "impressions_now": round(tot(cur, "impressions")),
                   "impressions_before": round(tot(prev, "impressions"))},
        "losers": losers, "winners": winners,
        "lost_completely": [m[dim] for m in lost],
        "how_to_read": "why = the most likely reason from impressions/position/CTR. Ranking fell -> refresh and "
                       "expand the page, check it still answers the query, internal links. Demand changed -> "
                       "usually seasonal, compare with compare='year'. CTR changed -> rewrite title/description. "
                       "google_updates = Google's own ranking/indexing updates and incidents near these periods "
                       "(timing: current, previous, both, between, before); a drop that lines up with one is "
                       "often site-wide and not caused by one page.",
        "google_updates": updates,
    }
    if updates_note:
        result["google_updates_note"] = updates_note
    return result


def _google_updates(previous: tuple[date, date], current: tuple[date, date]) -> tuple[list[dict], str | None]:
    """Google updates beside a traffic change; never fails the report."""
    try:
        return google_updates.between(previous, current)
    except Exception as exc:
        return [], f"Google updates could not be checked ({type(exc).__name__})."


def seo_opportunities(days: int = 28, site_url: str = "", min_impressions: int = 30, limit: int = 15,
                      end_date: str = "") -> dict:
    cs, ce, _, _ = _periods(days, "previous", end_date)
    svc, resolve = _gsc()
    site = _site(svc, resolve, site_url)
    rows = _gsc_rows(svc, site, cs, ce, ["query", "page"], limit=_MAX_ROWS)

    by_query: dict[str, list[dict]] = {}
    for r in rows:
        by_query.setdefault(r["query"], []).append(r)

    striking, weak_snippets, competing = [], [], []
    for query, items in by_query.items():
        impressions = sum(i["impressions"] for i in items)
        clicks = sum(i["clicks"] for i in items)
        best = min(items, key=lambda i: i["position"])
        if impressions >= min_impressions and 4 <= best["position"] <= 20:
            gain = impressions * (_expected_ctr(3) - (clicks / impressions if impressions else 0))
            striking.append({"query": query, "page": best["page"], "position": round(best["position"], 1),
                             "impressions": round(impressions), "clicks": round(clicks),
                             "extra_clicks_if_top3": max(0, round(gain))})
        if impressions >= min_impressions and best["position"] <= 5:
            ctr = clicks / impressions if impressions else 0
            exp = _expected_ctr(best["position"])
            if ctr < exp * 0.5:
                weak_snippets.append({"query": query, "page": best["page"], "position": round(best["position"], 1),
                                      "impressions": round(impressions), "ctr": f"{ctr * 100:.1f}%",
                                      "typical_ctr": f"{exp * 100:.0f}%"})
        shown = [i for i in items if i["impressions"] >= max(5, impressions * 0.1)]
        if len(shown) >= 2 and impressions >= min_impressions:
            competing.append({"query": query, "impressions": round(impressions),
                              "pages": [{"page": i["page"], "position": round(i["position"], 1),
                                         "clicks": round(i["clicks"])} for i in sorted(shown, key=lambda i: i["position"])]})

    striking.sort(key=lambda x: -x["extra_clicks_if_top3"])
    weak_snippets.sort(key=lambda x: -x["impressions"])
    competing.sort(key=lambda x: -x["impressions"])
    return {
        "site": site, "period": _label(cs, ce),
        "page_two_queries": striking[:limit],
        "weak_titles": weak_snippets[:limit],
        "pages_competing_for_one_query": competing[:limit],
        "how_to_read": "page_two_queries: already ranking 4-20, so the cheapest wins -- improve that page for the "
                       "query (heading, section answering it, FAQ, internal links from strong pages). "
                       "weak_titles: shown high but rarely clicked -- rewrite title and meta description "
                       "(price, location, benefit). pages_competing_for_one_query: Google splits between pages -- "
                       "pick one main page, merge or link the others to it. Typical CTRs are rough averages.",
    }


def _month_windows(months: int, lag: int = GSC_LAG_DAYS) -> list[tuple[date, date]]:
    """Last `months` complete calendar months, oldest first (GSC keeps ~16)."""
    months = max(4, min(int(months or 12), 16))
    last_day = date.today() - timedelta(days=lag)
    end = last_day.replace(day=1) - timedelta(days=1)  # end of last complete month
    out = []
    for _ in range(months):
        start = end.replace(day=1)
        out.append((start, end))
        end = start - timedelta(days=1)
    return list(reversed(out))


def content_decay(months: int = 12, site_url: str = "", min_peak_clicks: int = 20, drop_pct: int = 30,
                  limit: int = 20) -> dict:
    windows = _month_windows(months)
    svc, resolve = _gsc()
    site = _site(svc, resolve, site_url)
    series: dict[str, list[float]] = {}
    for i, (a, b) in enumerate(windows):
        for r in _gsc_rows(svc, site, a, b, ["page"]):
            series.setdefault(r["page"], [0.0] * len(windows))[i] = r["clicks"]

    def avg3(vals, i):
        return sum(vals[i:i + 3]) / 3

    fading, rising = [], []
    n = len(windows)
    for page, vals in series.items():
        peak_i = max(range(n - 2), key=lambda i: avg3(vals, i))
        peak, recent = avg3(vals, peak_i), avg3(vals, n - 3)
        months_label = [w[0].strftime("%Y-%m") for w in windows]
        trend = dict(zip(months_label, [round(v) for v in vals]))
        if peak * 3 >= min_peak_clicks and peak_i < n - 3 and recent < peak * (1 - drop_pct / 100):
            fading.append({"page": page, "peak_months": f"{months_label[peak_i]}..{months_label[peak_i + 2]}",
                           "clicks_per_month_at_peak": round(peak), "clicks_per_month_now": round(recent),
                           "drop_pct": round((1 - recent / peak) * 100), "monthly_clicks": trend})
        early = avg3(vals, 0)
        if recent * 3 >= min_peak_clicks and recent > max(early, 1) * 1.5:
            rising.append({"page": page, "clicks_per_month_before": round(early),
                           "clicks_per_month_now": round(recent), "monthly_clicks": trend})
    fading.sort(key=lambda x: -(x["clicks_per_month_at_peak"] - x["clicks_per_month_now"]))
    rising.sort(key=lambda x: -(x["clicks_per_month_now"] - x["clicks_per_month_before"]))
    return {
        "site": site, "months": f"{windows[0][0].strftime('%Y-%m')} to {windows[-1][0].strftime('%Y-%m')}",
        "fading_pages": fading[:limit], "rising_pages": rising[:limit],
        "how_to_read": "fading_pages used to bring visitors and now bring far fewer: check with "
                       "gsc_traffic_changes(dimension='query') which queries they lost, then update the content "
                       "(fresh prices, dates, details), add what competitors cover, fix broken links/redirects. "
                       "Seasonal pages fade every year -- compare the same months a year earlier. "
                       "rising_pages: what is working now; link to them and build similar pages.",
    }


# ---------------------------------------------------------------------------
# GA4
# ---------------------------------------------------------------------------

def _ga4_landing(property_id: str, start: date, end: date, channel: str, limit: int) -> dict[str, dict]:
    from tools.ga4 import _parse_report, _run_report

    def body(metrics):
        b: dict[str, Any] = {
            "dateRanges": [{"startDate": start.isoformat(), "endDate": end.isoformat()}],
            "dimensions": [{"name": "landingPage"}],
            "metrics": [{"name": m} for m in metrics],
            "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
            "limit": limit,
        }
        if channel and channel.lower() != "all":
            b["dimensionFilter"] = {"filter": {"fieldName": "sessionDefaultChannelGroup",
                                               "stringFilter": {"value": channel, "matchType": "EXACT"}}}
        return b

    try:
        resp = _run_report(property_id, body(["sessions", "keyEvents", "engagementRate"]))
        lead_metric = "keyEvents"
    except Exception as exc:  # older properties / API versions call them conversions
        if "keyEvents" not in str(exc):
            raise
        resp = _run_report(property_id, body(["sessions", "conversions", "engagementRate"]))
        lead_metric = "conversions"
    out = {}
    for r in _parse_report(resp):
        out[r["landingPage"]] = {"sessions": float(r.get("sessions", 0) or 0),
                                 "leads": float(r.get(lead_metric, 0) or 0),
                                 "engagement": float(r.get("engagementRate", 0) or 0)}
    return out


def landing_page_changes(days: int = 28, compare: str = "previous", property_id: str = "",
                         channel: str = "Organic Search", min_sessions: int = 10, limit: int = 15,
                         end_date: str = "") -> dict:
    cs, ce, ps, pe = _periods(days, compare, end_date, lag=1)
    cur = _ga4_landing(property_id, cs, ce, channel, 1000)
    prev = _ga4_landing(property_id, ps, pe, channel, 1000)
    zero = {"sessions": 0.0, "leads": 0.0, "engagement": 0.0}
    moves = []
    for page in set(cur) | set(prev):
        a, b = prev.get(page, zero), cur.get(page, zero)
        if max(a["sessions"], b["sessions"]) < min_sessions:
            continue
        moves.append({"page": page, "visits_before": round(a["sessions"]), "visits_now": round(b["sessions"]),
                      "change": round(b["sessions"] - a["sessions"]), "change_pct": _pct(b["sessions"], a["sessions"]),
                      "leads_before": round(a["leads"], 1), "leads_now": round(b["leads"], 1),
                      "engaged_now": f"{b['engagement'] * 100:.0f}%"})
    no_leads = sorted(({"page": p, "visits": round(v["sessions"]), "engaged": f"{v['engagement'] * 100:.0f}%"}
                       for p, v in cur.items() if v["sessions"] >= max(min_sessions, 20) and v["leads"] == 0),
                      key=lambda x: -x["visits"])
    total = lambda d, f: round(sum(v[f] for v in d.values()), 1)  # noqa: E731
    return {
        "channel": channel or "all", "current": _label(cs, ce), "compared_with": _label(ps, pe),
        "totals": {"visits_now": total(cur, "sessions"), "visits_before": total(prev, "sessions"),
                   "leads_now": total(cur, "leads"), "leads_before": total(prev, "leads")},
        "losers": sorted((m for m in moves if m["change"] < 0), key=lambda m: m["change"])[:limit],
        "winners": sorted((m for m in moves if m["change"] > 0), key=lambda m: -m["change"])[:limit],
        "visits_but_no_leads": no_leads[:limit],
        "how_to_read": "leads = GA4 key events (form, call click, WhatsApp...). visits_but_no_leads: people arrive "
                       "but do not contact -- make the phone/booking button visible above the fold, add prices, "
                       "reviews and a short form. channel='all' includes ads and direct traffic.",
    }


# ---------------------------------------------------------------------------
# Ads vs organic
# ---------------------------------------------------------------------------

def ads_vs_organic(days: int = 30, customer_id: str = "", site_url: str = "", limit: int = 15) -> dict:
    from tools.google_ads_gads import _search

    cs, ce, _, _ = _periods(days, "previous", lag=GSC_LAG_DAYS)
    rows = _search(
        f"""SELECT search_term_view.search_term, metrics.clicks, metrics.cost_micros, metrics.conversions
            FROM search_term_view
            WHERE segments.date BETWEEN '{cs.isoformat()}' AND '{ce.isoformat()}' AND metrics.clicks > 0""",
        customer_id,
    )
    paid: dict[str, dict] = {}
    for r in rows:
        term = r.search_term_view.search_term.strip().lower()
        p = paid.setdefault(term, {"clicks": 0, "cost": 0.0, "conversions": 0.0})
        p["clicks"] += int(r.metrics.clicks)
        p["cost"] += r.metrics.cost_micros / 1_000_000
        p["conversions"] += float(r.metrics.conversions)

    svc, resolve = _gsc()
    site = _site(svc, resolve, site_url)
    organic = {r["query"].strip().lower(): r for r in _gsc_rows(svc, site, cs, ce, ["query"], limit=_MAX_ROWS)}

    strong_organic, content_gaps, paying_without_results = [], [], []
    for term, p in paid.items():
        o = organic.get(term)
        entry = {"search_term": term, "ad_clicks": p["clicks"], "ad_cost": round(p["cost"], 2),
                 "ad_conversions": round(p["conversions"], 1),
                 "organic_position": round(o["position"], 1) if o else None,
                 "organic_clicks": round(o["clicks"]) if o else 0}
        if o and o["position"] <= 3 and o["clicks"] >= 3:
            strong_organic.append(entry)
        if p["conversions"] > 0 and (not o or o["position"] > 10):
            content_gaps.append(entry)
        if p["conversions"] == 0 and p["cost"] >= 10:
            paying_without_results.append(entry)
    return {
        "period": _label(cs, ce), "site": site,
        "paid_terms_already_top3_organic": sorted(strong_organic, key=lambda x: -x["ad_cost"])[:limit],
        "converting_ad_terms_weak_in_seo": sorted(content_gaps, key=lambda x: -x["ad_conversions"])[:limit],
        "ad_terms_spending_without_leads": sorted(paying_without_results, key=lambda x: -x["ad_cost"])[:limit],
        "how_to_read": "already_top3_organic: you also pay for clicks you might get free -- test lower bids there, "
                       "but keep ads where competitors bid on your name. converting_ad_terms_weak_in_seo: proven "
                       "lead queries with no strong organic page -- write or improve a page for each. "
                       "spending_without_leads: candidates for negatives or better landing pages.",
    }


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------

_FIX = {
    "not connected": "Sign in once on the server: python deploy/login.py (choose the Google account that has access).",
    "invalid_scope": "The saved sign-in lacks permissions; run deploy/login.py again and tick every box.",
    "invalid_grant": "The sign-in expired or was revoked; run deploy/login.py again.",
    "has not been used in project": "Enable this API in the Google Cloud project (the error contains the link), "
                                    "wait a minute, retry.",
    "SERVICE_DISABLED": "Enable this API in the Google Cloud project (the error contains the link).",
    "403": "The signed-in Google account has no access to this property/site; add it as a user, or sign in with "
           "the account that owns it.",
}


_LOGIN_FLAG = {"google_ads": " --only ads", "analytics": " --only analytics",
               "search_console": " --only search_console"}


def _diagnose(exc: Exception, family: str = "") -> dict:
    text = str(exc)
    fix = next((v for k, v in _FIX.items() if k.lower() in text.lower()), "See the error text.")
    fix = fix.replace("deploy/login.py", "deploy/login.py" + _LOGIN_FLAG.get(family, ""))
    return {"ok": False, "error": text[:400], "fix": fix}


def connections() -> dict:
    out: dict[str, dict] = {}

    def check(name: str, fn: Callable[[], dict]):
        try:
            out[name] = {"ok": True, **fn()}
        except Exception as exc:
            out[name] = _diagnose(exc, name)

    def ads():
        from tools.google_ads_gads import _search

        rows = _search("SELECT customer.descriptive_name, customer.currency_code FROM customer LIMIT 1")
        c = rows[0].customer if rows else None
        return {"account": getattr(c, "descriptive_name", ""), "currency": getattr(c, "currency_code", "")}

    def ga4():
        from tools.ga4 import _admin_svc

        admin = _admin_svc()
        props = []
        for acct in admin.accounts().list().execute().get("accounts", []):
            for p in admin.properties().list(filter=f"parent:{acct['name']}").execute().get("properties", []):
                props.append({"property_id": p["name"].split("/")[-1], "name": p.get("displayName", "")})
        default = os.environ.get("GA4_PROPERTY_ID", "")
        return {"properties": props, "default_property": default or (props[0]["property_id"] if props else "")}

    def gsc():
        svc, _ = _gsc()
        sites = [s["siteUrl"] for s in svc.sites().list().execute().get("siteEntry", [])]
        return {"sites": sites, "default_site": os.environ.get("GSC_SITE_URL", "") or (sites[0] if sites else "")}

    check("google_ads", ads)
    check("analytics", ga4)
    check("search_console", gsc)
    out["all_ok"] = all(v.get("ok") for v in out.values() if isinstance(v, dict))
    return out


# ---------------------------------------------------------------------------
# AI answers (AI Overviews / AI Mode) and branded demand
# ---------------------------------------------------------------------------

# First day Google has each kind of data for.
AI_DATA_START = date(2026, 5, 18)
BRANDED_DATA_START = date(2026, 2, 21)
_AI_SEARCH_TYPES = ("web", "webMultimodal", "discover")

# Dated breaks in Google's own data (support.google.com/webmasters/answer/6211453).
_AI_LOGGING_GAP = (date(2026, 11, 9), date(2026, 11, 11))
_BRANDED_RELABEL = date(2026, 12, 5)


def _sum(rows: list[dict]) -> dict:
    clicks = sum(r["clicks"] for r in rows)
    impressions = sum(r["impressions"] for r in rows)
    return {"clicks": clicks, "impressions": impressions, "ctr": clicks / impressions if impressions else 0.0}


def _share(part: float, whole: float) -> float | None:
    return round(part / whole * 100, 1) if whole else None


def _clamp(cs: date, ce: date, ps: date, pe: date, first: date, what: str) -> tuple[date, bool, list[str]]:
    """(current start, previous period usable, notes) for data that begins on `first`."""
    if ce < first:
        raise ValueError(f"Google has {what} from {first.isoformat()} only; choose a later period.")
    notes = []
    if cs < first:
        notes.append(f"The period starts on {first.isoformat()}, the first day Google has {what} for.")
        cs = first
    comparable = ps >= first
    if not comparable:
        notes.append(f"No comparison: the earlier period begins before {first.isoformat()}, "
                     f"the first day Google has {what} for.")
    return cs, comparable, notes


def ai_search(days: int = 28, compare: str = "previous", site_url: str = "", limit: int = 15,
              end_date: str = "", search_type: str = "web") -> dict:
    kind = {t.lower(): t for t in _AI_SEARCH_TYPES}.get((search_type or "web").strip().lower())
    if kind is None:
        raise ValueError(f"search_type must be one of {', '.join(_AI_SEARCH_TYPES)}")
    cs, ce, ps, pe = _periods(days, compare, end_date)
    cs, comparable, notes = _clamp(cs, ce, ps, pe, AI_DATA_START, "AI answer data")
    svc, resolve = _gsc()
    site = _site(svc, resolve, site_url)

    def period(a: date, b: date) -> tuple[dict, dict[str, dict], dict[str, dict]]:
        every = _sum(_gsc_rows(svc, site, a, b, [], search_type=kind))
        ai = _sum(_gsc_rows(svc, site, a, b, [], search_type=kind, scope="generativeAi"))
        # AI numbers are part of the overall ones: subtract, never add.
        rest = {k: max(0.0, every[k] - ai[k]) for k in ("clicks", "impressions")}
        rest["ctr"] = rest["clicks"] / rest["impressions"] if rest["impressions"] else 0.0
        fmt = lambda r: {"clicks": round(r["clicks"]), "impressions": round(r["impressions"]),  # noqa: E731
                         "ctr": f"{r['ctr'] * 100:.1f}%"}
        totals = {"all": fmt(every), "in_ai_answers": fmt(ai), "outside_ai_answers": fmt(rest),
                  "ai_share_of_impressions_pct": _share(ai["impressions"], every["impressions"]),
                  "ai_share_of_clicks_pct": _share(ai["clicks"], every["clicks"])}
        if limit < 1 or not ai["impressions"]:
            return totals, {}, {}
        return (totals,
                {r["page"]: r for r in _gsc_rows(svc, site, a, b, ["page"], search_type=kind, scope="generativeAi")},
                {r["page"]: r for r in _gsc_rows(svc, site, a, b, ["page"], limit=_MAX_ROWS, search_type=kind)})

    now, ai_now, all_now = period(cs, ce)
    before, ai_before, all_before = period(ps, pe) if comparable else (None, {}, {})

    pages = []
    for page, r in ai_now.items():
        item = {"page": page, "ai_impressions": round(r["impressions"]), "ai_clicks": round(r["clicks"]),
                "ai_share_of_impressions_pct": _share(r["impressions"], all_now.get(page, _EMPTY)["impressions"]),
                "all_clicks": round(all_now.get(page, _EMPTY)["clicks"])}
        if comparable:
            item["ai_impressions_before"] = round(ai_before.get(page, _EMPTY)["impressions"])
            item["ai_clicks_before"] = round(ai_before.get(page, _EMPTY)["clicks"])
            item["all_clicks_before"] = round(all_before.get(page, _EMPTY)["clicks"])
        pages.append(item)
    pages.sort(key=lambda p: -p["ai_impressions"])
    gone = sorted((p for p in ai_before if p not in ai_now), key=lambda p: -ai_before[p]["impressions"])

    if any(a <= _AI_LOGGING_GAP[1] and b >= _AI_LOGGING_GAP[0]
           for a, b in [(cs, ce)] + ([(ps, pe)] if comparable else [])):
        notes.append("Google logged too few AI impressions on 9-11 November 2026, so the AI share reads low for those days.")
    if not now["in_ai_answers"]["impressions"]:
        notes.append("Google reports no impressions inside AI answers for this period. That is an answer, not an error.")
    result = {
        "site": site, "search_type": kind, "current": _label(cs, ce),
        "compared_with": _label(ps, pe) if comparable else None,
        "now": now, "before": before,
        "pages_in_ai_answers": pages[:max(0, limit)],
        "no_longer_in_ai_answers": gone[:max(0, limit)],
        "how_to_read": "in_ai_answers = links to this site inside AI Overviews and AI Mode together; it is already "
                       "part of 'all', so never add the two. Google gives no search queries and no position here, "
                       "and counts only AI answers that link to the site, so an AI answer without a link stays "
                       "invisible. A rising AI share beside falling clicks is a hint, not proof, that AI answers "
                       "take the clicks.",
    }
    if notes:
        result["notes"] = notes
    return result


def branded_split(days: int = 28, compare: str = "previous", site_url: str = "", limit: int = 15,
                  end_date: str = "") -> dict:
    cs, ce, ps, pe = _periods(days, compare, end_date)
    cs, comparable, notes = _clamp(cs, ce, ps, pe, BRANDED_DATA_START, "branded query data")
    svc, resolve = _gsc()
    site = _site(svc, resolve, site_url)
    dim = "brandedClassification"

    def totals(a: date, b: date) -> dict[str, dict]:
        rows = {r[dim]: r for r in _gsc_rows(svc, site, a, b, [dim])}
        return {name: rows[key] for name, key in (("branded", "BRANDED"), ("non_branded", "NON_BRANDED")) if key in rows}

    now = totals(cs, ce)
    if not now:
        return {"site": site, "current": _label(cs, ce), "available": False, "notes": notes,
                "how_to_read": "Google returned no branded / non-branded split. It classifies only whole-site "
                               "properties with enough searches, so this means unknown, not zero."}
    before = totals(ps, pe) if comparable else {}
    result: dict[str, Any] = {"site": site, "current": _label(cs, ce),
                              "compared_with": _label(ps, pe) if comparable else None, "available": True}
    for name in ("branded", "non_branded"):
        b, a = now.get(name, _EMPTY), before.get(name, _EMPTY)
        entry = {"now": _fmt(b)}
        if comparable:
            entry.update(before=_fmt(a), clicks_change_pct=_pct(b["clicks"], a["clicks"]),
                         impressions_change_pct=_pct(b["impressions"], a["impressions"]))
        result[name] = entry
    result["branded_share_of_clicks_pct"] = _share(now.get("branded", _EMPTY)["clicks"],
                                                   sum(r["clicks"] for r in now.values()))

    if comparable and limit > 0:
        def pages(a: date, b: date) -> dict[str, dict]:
            rows = _gsc_rows(svc, site, a, b, ["page", dim], limit=_MAX_ROWS)
            return {r["page"]: r for r in rows if r[dim] == "NON_BRANDED"}

        cur, prev = pages(cs, ce), pages(ps, pe)
        moves = []
        for page in set(cur) | set(prev):
            b, a = cur.get(page, _EMPTY), prev.get(page, _EMPTY)
            moves.append({"page": page, "clicks_before": round(a["clicks"]), "clicks_now": round(b["clicks"]),
                          "change": round(b["clicks"] - a["clicks"])})
        result["non_branded_winners"] = sorted((m for m in moves if m["change"] > 0), key=lambda m: -m["change"])[:limit]
        result["non_branded_losers"] = sorted((m for m in moves if m["change"] < 0), key=lambda m: m["change"])[:limit]
    if comparable and ps < _BRANDED_RELABEL <= ce:
        notes.append("Google changed how it labels branded queries on 5 December 2026. Part of the change between "
                     "these periods may be relabelling: read it together with total clicks.")
    if notes:
        result["notes"] = notes
    result["how_to_read"] = ("branded = searches with the business name (people who already know it); non_branded = "
                             "new demand, the part SEO work grows. The labels are Google's own and not perfect: "
                             "one query can appear on both sides.")
    return result


# ---------------------------------------------------------------------------
# Digest
# ---------------------------------------------------------------------------

def digest(days: int = 28, site_url: str = "", property_id: str = "", customer_id: str = "") -> dict:
    parts: dict[str, Any] = {}

    def run(name: str, fn: Callable[[], dict]):
        try:
            parts[name] = fn()
        except Exception as exc:
            parts[name] = _diagnose(exc)

    run("search_pages", lambda: traffic_changes("page", days, "previous", site_url, limit=8))
    run("search_queries", lambda: traffic_changes("query", days, "previous", site_url, limit=8))
    run("opportunities", lambda: seo_opportunities(days, site_url, limit=8))
    run("content_decay", lambda: content_decay(12, site_url, limit=8))
    run("branded_split", lambda: branded_split(days, "previous", site_url, limit=0))
    run("ai_search", lambda: ai_search(days, "previous", site_url, limit=5))
    run("landing_pages", lambda: landing_page_changes(days, "previous", property_id, "all", limit=8))
    run("ads_vs_organic", lambda: ads_vs_organic(min(days, 30), customer_id, site_url, limit=8))

    todo: list[dict] = []

    def add(priority: int, area: str, item: str, detail: Any):
        todo.append({"priority": priority, "area": area, "what": item, "detail": detail})

    sp = parts.get("search_pages", {})
    for m in sp.get("losers", [])[:3]:
        add(1, "seo", f"Page lost search clicks ({m['clicks_before']} -> {m['clicks_now']})", {"page": m["page"], "why": m["why"]})
    for m in parts.get("content_decay", {}).get("fading_pages", [])[:3]:
        add(1, "content", f"Page fading: {m['clicks_per_month_at_peak']} -> {m['clicks_per_month_now']} clicks/month", {"page": m["page"]})
    for m in parts.get("landing_pages", {}).get("visits_but_no_leads", [])[:3]:
        add(1, "site", f"{m['visits']} visits, no leads", {"page": m["page"]})
    for m in parts.get("opportunities", {}).get("page_two_queries", [])[:4]:
        add(2, "seo", f"Ranking {m['position']} for '{m['query']}' -- push to top 3 (~{m['extra_clicks_if_top3']} extra clicks)", {"page": m["page"]})
    for m in parts.get("opportunities", {}).get("weak_titles", [])[:3]:
        add(2, "seo", f"Shown at {m['position']} but CTR {m['ctr']} for '{m['query']}' -- rewrite title/description", {"page": m["page"]})
    for m in parts.get("ads_vs_organic", {}).get("converting_ad_terms_weak_in_seo", [])[:3]:
        add(2, "content", f"Ads convert on '{m['search_term']}' but no strong organic page", m)
    for m in parts.get("ads_vs_organic", {}).get("ad_terms_spending_without_leads", [])[:3]:
        add(3, "ads", f"€{m['ad_cost']} on '{m['search_term']}' without leads", m)
    for m in parts.get("opportunities", {}).get("pages_competing_for_one_query", [])[:2]:
        add(3, "seo", f"{len(m['pages'])} pages compete for '{m['query']}' -- pick one main page", m["pages"])
    ranking_updates = [u for u in sp.get("google_updates", [])
                       if u.get("service") == "Ranking" and u.get("timing") in ("current", "both")]
    change_pct = (sp.get("totals") or {}).get("clicks_change_pct")
    if ranking_updates and change_pct is not None and change_pct < 0:
        names = ", ".join(u["name"] for u in ranking_updates[:3])
        add(1, "seo", f"Search clicks fell during a Google ranking update ({names}) -- compare the drop "
                      "with its dates before rewriting pages", ranking_updates[:3])
    brand = parts.get("branded_split", {})
    new_demand = brand.get("non_branded") or {}
    brand_change = new_demand.get("clicks_change_pct")
    if brand_change is not None and brand_change <= -15 and new_demand["before"]["clicks"] >= 20:
        add(1, "seo", f"Non-branded search clicks fell {brand_change:.0f}% "
                      f"({new_demand['before']['clicks']} -> {new_demand['now']['clicks']})",
            {"tool": "gsc_branded_split", "notes": brand.get("notes", [])})
    ai = parts.get("ai_search", {})
    ai_now, ai_before = ai.get("now") or {}, ai.get("before") or {}
    share_now, share_before = (x.get("ai_share_of_impressions_pct") for x in (ai_now, ai_before))
    if None not in (share_now, share_before, change_pct) and change_pct < 0 and share_now - share_before >= 5:
        add(2, "seo", f"Search clicks fell while the share of impressions inside AI answers rose "
                      f"({share_before}% -> {share_now}%) -- a hint, not proof, that AI answers take clicks",
            {"tool": "gsc_ai_search", "notes": ai.get("notes", [])})
    indexing = None
    try:
        from tools import index_audit

        if sp.get("site"):
            indexing = index_audit.remembered(sp["site"])
    except Exception as exc:
        parts["indexing"] = _diagnose(exc)
    if indexing and indexing["dropped_out_of_google"]:
        add(1, "seo", f"{len(indexing['dropped_out_of_google'])} sitemap pages dropped out of Google's index",
            {"tool": "gsc_index_audit", "pages": indexing["dropped_out_of_google"][:5]})
    if indexing and indexing["not_indexed"]:
        add(2, "seo", f"{indexing['not_indexed']} of {indexing['checked']} checked sitemap pages are not in "
                      f"Google's index (as of {indexing['last_checked']})",
            {"tool": "gsc_index_audit", "reasons": indexing["reasons"]})
    todo.sort(key=lambda t: t["priority"])

    errors = {k: v["error"] for k, v in parts.items() if isinstance(v, dict) and v.get("ok") is False}
    summary = {
        "search_clicks": sp.get("totals"),
        "branded_vs_new_demand": {k: brand[k] for k in ("branded", "non_branded", "branded_share_of_clicks_pct", "notes")
                                  if k in brand} if brand.get("available") else None,
        "ai_answers": {"now": ai_now, "before": ai_before or None, "notes": ai.get("notes", [])} if ai_now else None,
        "indexing": indexing or "Not checked yet: run gsc_index_audit.",
        "landing_totals": parts.get("landing_pages", {}).get("totals"),
        "top_winners": [m.get("page") for m in sp.get("winners", [])[:3]],
        "google_updates": [f"{u['name']} ({u['start']} to {u['end'] or 'ongoing'}, {u['timing']})"
                           for u in sp.get("google_updates", [])[:5]],
    }
    return {"days": days, "summary": summary, "fix_list": todo[:15], "errors": errors,
            "details": parts,
            "how_to_read": "fix_list is ordered by priority (1 = do first). details holds the full reports. "
                           "errors lists sources that could not be read (see report_site_connections)."}


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@_pilot_tool
def gsc_traffic_changes(dimension: str = "page", days: int = 28, compare: str = "previous", site_url: str = "",
                        min_clicks: int = 5, limit: int = 15, end_date: str = "") -> dict:
    """[READ] Which pages (dimension='page') or search queries (dimension='query') gained or lost Google search clicks, joined across two periods with the likely reason (ranking fell, demand changed, CTR changed, dropped out), plus Google's own ranking/indexing updates near those dates (google_updates). compare='previous' (the period before) or 'year' (same weeks last year). Periods end 3 days ago (Search Console lag)."""
    return traffic_changes(dimension, days, compare, site_url, min_clicks, limit, end_date)


@_pilot_tool
def gsc_seo_opportunities(days: int = 28, site_url: str = "", min_impressions: int = 30, limit: int = 15,
                          end_date: str = "") -> dict:
    """[READ] Cheapest SEO wins from Search Console: queries ranking 4-20 (with the extra clicks top 3 would bring), results shown high but rarely clicked (rewrite title/description), and queries where several of your pages compete."""
    return seo_opportunities(days, site_url, min_impressions, limit, end_date)


@_pilot_tool
def gsc_content_decay(months: int = 12, site_url: str = "", min_peak_clicks: int = 20, drop_pct: int = 30,
                      limit: int = 20) -> dict:
    """[READ] Pages that used to bring search visitors and now bring far fewer (peak 3 months vs last 3 complete months), plus pages that are rising. Monthly clicks per page included. Search Console keeps ~16 months."""
    return content_decay(months, site_url, min_peak_clicks, drop_pct, limit)


@_pilot_tool
def gsc_ai_search(days: int = 28, compare: str = "previous", site_url: str = "", limit: int = 15,
                  end_date: str = "", search_type: str = "web") -> dict:
    """[READ] Links to the site inside Google's AI answers (AI Overviews and AI Mode together): clicks, impressions, their share of all search traffic, now vs before, and which pages appear there. Data from 2026-05-18; Google gives no queries and no position. search_type: 'web' (default), 'webMultimodal' (Lens, Circle to Search) or 'discover'."""
    return ai_search(days, compare, site_url, limit, end_date, search_type)


@_pilot_tool
def gsc_index_audit(site_url: str = "", refresh_days: int = 7, seconds: int = 35, limit: int = 25,
                    extra_urls: str = "") -> dict:
    """[READ] Which pages Google has NOT indexed, why, and what to do. Checks every page in the sitemaps and every page Google showed in the last 90 days with the URL Inspection API; separates real problems from normal redirects and copies; shows pages that dropped out of or got into the index since earlier checks. Answers are remembered: when complete is false, call again to continue. refresh_days: re-ask about pages checked longer ago. seconds: time for this call (0 = only show remembered answers). extra_urls: more addresses, separated by spaces or commas, e.g. from a Search Console export."""
    from tools.index_audit import index_audit

    return index_audit(site_url, refresh_days, seconds, limit, extra_urls)


@_pilot_tool
def gsc_branded_split(days: int = 28, compare: str = "previous", site_url: str = "", limit: int = 15,
                      end_date: str = "") -> dict:
    """[READ] Search clicks split into branded (people searching for the business by name) and non-branded (new demand), using Google's own classification, now vs before, plus the pages that gained or lost non-branded clicks. Data from 2026-02-21."""
    return branded_split(days, compare, site_url, limit, end_date)


@_pilot_tool
def ga4_landing_page_changes(days: int = 28, compare: str = "previous", property_id: str = "",
                             channel: str = "Organic Search", min_sessions: int = 10, limit: int = 15,
                             end_date: str = "") -> dict:
    """[READ] GA4 landing pages: visits and leads (key events) now vs before, plus pages with visits but no leads. channel: 'Organic Search' (default), 'Paid Search', 'Direct', ... or 'all'."""
    return landing_page_changes(days, compare, property_id, channel, min_sessions, limit, end_date)


@_pilot_tool
def report_site_ads_vs_organic(days: int = 30, customer_id: str = "", site_url: str = "", limit: int = 15) -> dict:
    """[READ] Google Ads search terms vs Search Console rankings: terms you pay for while already top 3 organically, terms that convert in ads but have no strong organic page (content ideas), and terms spending without leads."""
    return ads_vs_organic(days, customer_id, site_url, limit)


@_pilot_tool
def report_site_connections() -> dict:
    """[READ] Check Google Ads, Analytics (GA4) and Search Console connections: which work, which properties/sites are visible, and how to fix the ones that fail."""
    return connections()


@_pilot_tool
def report_site_digest(days: int = 28, site_url: str = "", property_id: str = "", customer_id: str = "") -> dict:
    """[READ] One call for 'how is the site doing and what should I fix': search traffic winners/losers, fading pages, SEO opportunities, landing pages with visits but no leads, ads vs organic -- merged into a prioritised fix list. Each source that cannot be read is listed in errors instead of failing the whole report."""
    return digest(days, site_url, property_id, customer_id)
