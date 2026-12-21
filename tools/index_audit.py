"""ads-pilot: which pages Google has not indexed, why, and what to do about it.

Search Console's "Page indexing" report has no API. This rebuilds the useful
part of it: take every page the site wants indexed (its sitemaps) plus every
page Google showed in the last 90 days, ask the URL Inspection API about each,
and sort the answers into "fix this" and "normal, leave it".

Google allows 2,000 inspections per property per day and 600 per minute, and a
few hundred pages take minutes. So answers are remembered in
$MCP_ADS_HOME/index-audit-<site>.json, one call works for a limited time and
says how many pages are left, and the next call carries on. The memory also
shows what changed: pages that dropped out of the index, pages that got in.

Reads only: nothing is submitted to Google and nothing on the site changes.
"""

from __future__ import annotations

import gzip
import hashlib
import html
import io
import json
import os
import re
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import requests

INSPECT_URL = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"
DAILY_LIMIT = 1900  # Google's is 2,000 per property; leave room for gsc_inspect_url
WORKERS = 8
BATCH_SECONDS = 0.9  # 8 per 0.9 s stays under 600 a minute
REQUEST_TIMEOUT = 15
RECHECK_PROBLEM_DAYS = 2
FORGET_DAYS = 180
MAX_SITEMAPS = 50
MAX_URLS = 5000
_MAX_SITEMAP_BYTES = 50 * 1024 * 1024

_running = threading.Lock()

# reason -> (what it means, what to do when the page should be in Google)
REASONS: dict[str, tuple[str, str]] = {
    "indexed": ("In Google's index.", ""),
    "unknown": ("Google has never seen this address.",
                "Link to it from strong pages, then use Request indexing in Search Console."),
    "discovered": ("Google knows the address but has not opened it yet.",
                   "Add links from strong related pages, then use Request indexing in Search Console."),
    "crawled": ("Google read the page and chose not to index it: usually thin, dated or too close to another page.",
                "Make it clearly more useful than similar pages, merge it into a stronger one with a 301, or drop it."),
    "redirect": ("The address forwards to another page.",
                 "Take it out of the sitemap; only the final address belongs there."),
    "alternate": ("A copy that names another page as the main one.",
                  "Take it out of the sitemap, or fix its canonical tag if it should stand alone."),
    "duplicate": ("Google treats it as a copy and shows a different page.",
                  "Compare it with google_shows: make the page distinct, or merge the two with a 301."),
    "noindex": ("The page itself tells Google not to index it.",
                "Remove the noindex if the page should be found, otherwise take it out of the sitemap."),
    "not_found": ("The address answers 404.",
                  "Redirect (301) to the closest page, or take it out of the sitemap and internal links."),
    "soft_404": ("The page opens but looks empty or like an error page to Google.",
                 "Give it real content, or return a proper 404 or a 301."),
    "robots": ("robots.txt stops Google from reading it.", "Allow it in robots.txt if it should be found."),
    "server_error": ("The site answered with a server error when Google came.",
                     "Check hosting, security plugins and the firewall: they may be turning Googlebot away."),
    "blocked": ("The site refused Google (401/403 or another 4xx).",
                "Check the firewall and security plugins for blocked bots."),
    "redirect_error": ("The redirect loops, is too long or leads nowhere.", "Point it straight at the final page."),
    "other": ("Google gave a reason this tool does not know.", "Open the page in Search Console's URL inspection."),
}
# Normal for an address that is not in the sitemap.
_EXPECTED = {"redirect", "alternate", "noindex", "robots"}
# Most urgent first.
_ORDER = ["server_error", "blocked", "robots", "noindex", "not_found", "redirect_error", "soft_404", "duplicate",
          "unknown", "discovered", "crawled", "redirect", "alternate", "other"]


def classify(status: dict) -> str:
    """Google's coverage text (English) as one of REASONS."""
    text = re.sub(r"[^a-z0-9]+", " ", str(status.get("coverageState", "")).lower()).strip()
    if text.startswith(("submitted and indexed", "indexed")):
        return "indexed"
    for needle, reason in (
        ("unknown to google", "unknown"), ("discovered", "discovered"), ("crawled", "crawled"),
        ("redirect error", "redirect_error"), ("redirect", "redirect"), ("alternat", "alternate"),
        ("duplicate", "duplicate"), ("noindex", "noindex"), ("soft 404", "soft_404"), ("404", "not_found"),
        ("robots", "robots"), ("5xx", "server_error"), ("server error", "server_error"),
        ("unauthorized", "blocked"), ("forbidden", "blocked"), ("4xx", "blocked"),
    ):
        if needle in text:
            return reason
    return "indexed" if status.get("verdict") == "PASS" else "other"


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------

def _state_path(site: str) -> str:
    base = os.environ.get("MCP_ADS_HOME", "").strip() or os.path.expanduser("~/.mcp-ads")
    name = re.sub(r"[^a-z0-9]+", "-", site.lower()).strip("-")[:60]
    return os.path.join(base, f"index-audit-{name}-{hashlib.sha256(site.encode()).hexdigest()[:8]}.json")


def _load(site: str) -> dict:
    try:
        with open(_state_path(site), encoding="utf-8") as fh:
            state = json.load(fh)
        if isinstance(state, dict) and isinstance(state.get("pages"), dict):
            return state
    except (OSError, ValueError):
        pass
    return {"pages": {}, "sitemap": [], "used": {}}


def _save(site: str, state: dict) -> None:
    path = _state_path(site)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".index-audit-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# ---------------------------------------------------------------------------
# Which pages
# ---------------------------------------------------------------------------

def _belongs(url: str, site: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    if site.startswith("sc-domain:"):
        domain = site.split(":", 1)[1].lower()
        return parts.hostname == domain or parts.hostname.endswith("." + domain)
    return url.startswith(site)


def _fetch(url: str) -> str:
    from tools.google_ads_pilot import _check_public_url, _CheckedRedirects

    _check_public_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; ads-pilot-mcp)"})
    with urllib.request.build_opener(_CheckedRedirects).open(req, timeout=REQUEST_TIMEOUT) as resp:  # noqa: S310
        data = resp.read(_MAX_SITEMAP_BYTES + 1)
    if data[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as fh:
            data = fh.read(_MAX_SITEMAP_BYTES + 1)
    if len(data) > _MAX_SITEMAP_BYTES:
        raise ValueError("the sitemap is larger than Google's 50 MB limit")
    return data.decode("utf-8", "replace")


def _locations(xml: str) -> list[str]:
    # A pattern instead of an XML parser: no entity tricks, and broken files still give their addresses.
    # The bare <loc> only; <image:loc> is a picture, not a page.
    found = re.findall(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", xml, re.S | re.I)
    return [html.unescape(u) for u in found]


def sitemap_urls(roots: list[str], site: str) -> tuple[list[str], list[str]]:
    """(page addresses, problems) from the submitted sitemaps, following sitemap indexes."""
    queue, seen, pages, problems = list(roots), set(), {}, []
    while queue and len(seen) < MAX_SITEMAPS and len(pages) < MAX_URLS:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        if not _belongs(url, site):
            problems.append(f"Skipped {url}: not part of this property.")
            continue
        try:
            xml = _fetch(url)
        except Exception as exc:
            problems.append(f"Could not read {url}: {exc}")
            continue
        if re.search(r"<sitemapindex\b", xml, re.I):
            queue.extend(_locations(xml))
        else:
            pages.update(dict.fromkeys(u for u in _locations(xml) if _belongs(u, site)))
    return list(pages)[:MAX_URLS], problems


# ---------------------------------------------------------------------------
# Asking Google
# ---------------------------------------------------------------------------

class _QuotaReached(Exception):
    pass


def _inspect(token: str, site: str, url: str) -> dict:
    resp = requests.post(INSPECT_URL, timeout=REQUEST_TIMEOUT, headers={"Authorization": f"Bearer {token}"},
                         json={"inspectionUrl": url, "siteUrl": site, "languageCode": "en-US"})
    if resp.status_code == 429:
        raise _QuotaReached()
    if resp.status_code != 200:
        try:
            message = resp.json()["error"]["message"]
        except Exception:
            message = "no details"
        raise RuntimeError(f"HTTP {resp.status_code}: {message}"[:300])
    status = resp.json().get("inspectionResult", {}).get("indexStatusResult", {})
    out = {"reason": classify(status), "google_says": status.get("coverageState", "")}
    if status.get("lastCrawlTime"):
        out["last_crawl"] = status["lastCrawlTime"][:10]
    if status.get("googleCanonical") and status["googleCanonical"] != url:
        out["google_shows"] = status["googleCanonical"]
    return out


def _remember(pages: dict, url: str, answer: dict, today: str) -> None:
    old = pages.get(url)
    new = dict(answer, checked=today)
    if old:
        if (old["reason"] == "indexed") != (new["reason"] == "indexed"):
            new.update(was=old["reason"], changed=today)
        elif old.get("changed"):
            new.update(was=old["was"], changed=old["changed"])
    pages[url] = new


def _due(url: str, rec: dict | None, in_sitemap: bool, today: date, refresh_days: int) -> tuple | None:
    """Sort key when the page needs asking about, None when the remembered answer will do."""
    if rec is None:
        return (0 if in_sitemap else 2, "", url)
    age = (today - date.fromisoformat(rec["checked"])).days
    problem = in_sitemap and rec["reason"] != "indexed"
    if age >= (min(RECHECK_PROBLEM_DAYS, refresh_days) if problem else refresh_days):
        return (1 if problem else 3, rec["checked"], url)
    return None


def _run(token: str, site: str, urls: list[str], state: dict, seconds: int, today: date) -> tuple[int, list[str]]:
    """Inspect until done, out of time or out of quota. Returns (asked, notes)."""
    day = datetime.now(timezone.utc).date().isoformat()
    used = state.get("used", {}).get(day, 0)
    asked, failures, notes = 0, [], []
    deadline = time.monotonic() + seconds
    with ThreadPoolExecutor(WORKERS) as pool:
        for i in range(0, len(urls), WORKERS):
            if time.monotonic() >= deadline:
                break
            if used + asked + WORKERS > DAILY_LIMIT:
                notes.append("Today's limit of inspections is used up; call again tomorrow.")
                break
            started = time.monotonic()
            quota = False
            jobs = [(u, pool.submit(_inspect, token, site, u)) for u in urls[i:i + WORKERS]]
            for url, job in jobs:
                try:
                    _remember(state["pages"], url, job.result(), today.isoformat())
                    asked += 1
                except _QuotaReached:
                    quota = True
                except Exception as exc:
                    asked += 1
                    failures.append(f"{url}: {exc}")
            if quota:
                notes.append("Google says the inspection limit is reached; call again in a minute, or tomorrow.")
                break
            if len(failures) >= WORKERS and len(failures) == asked:
                break  # nothing works: a sign-in or permission problem, not single pages
            time.sleep(max(0.0, min(BATCH_SECONDS - (time.monotonic() - started), deadline - time.monotonic())))
    state["used"] = {day: used + asked}
    if failures:
        notes.append(f"{len(failures)} pages could not be checked, for example {failures[0]}")
    return asked, notes


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _report(state: dict, impressions: dict[str, float], limit: int, today: date) -> dict:
    pages, in_sitemap = state["pages"], set(state.get("sitemap", []))
    checked = {u: r for u, r in pages.items() if u in in_sitemap}
    groups: dict[str, list[dict]] = {}
    expected: dict[str, int] = {}
    for url, rec in pages.items():
        reason, shown = rec["reason"], round(impressions.get(url, 0))
        if reason == "indexed":
            continue
        if url not in in_sitemap and (reason in _EXPECTED or not shown):
            expected[reason] = expected.get(reason, 0) + 1
            continue
        item = {"page": url, "in_sitemap": url in in_sitemap, "impressions_90d": shown,
                "last_crawl": rec.get("last_crawl") or "never", "checked": rec["checked"]}
        if rec.get("google_shows"):
            item["google_shows"] = rec["google_shows"]
        groups.setdefault(reason, []).append(item)

    problems = []
    for reason in _ORDER:
        items = sorted(groups.get(reason, []), key=lambda p: (not p["in_sitemap"], -p["impressions_90d"], p["page"]))
        if items:
            problems.append({"reason": reason, "count": len(items), "means": REASONS[reason][0],
                             "do": REASONS[reason][1], "pages": items[:limit]})
    recent = (today - timedelta(days=30)).isoformat()
    moved = [(u, r) for u, r in pages.items() if r.get("changed", "") >= recent and u in in_sitemap]
    return {
        "sitemap_pages": {"total": len(in_sitemap), "checked": len(checked),
                          "indexed": sum(r["reason"] == "indexed" for r in checked.values()),
                          "not_indexed": sum(r["reason"] != "indexed" for r in checked.values())},
        "problems": problems,
        "changes_last_30_days": {
            "dropped_out_of_google": [{"page": u, "since": r["changed"], "reason": r["reason"]}
                                      for u, r in moved if r["reason"] != "indexed"][:limit],
            "got_into_google": [{"page": u, "since": r["changed"]}
                                for u, r in moved if r["reason"] == "indexed"][:limit]},
        "normal_leave_alone": expected,
    }


def index_audit(site_url: str = "", refresh_days: int = 7, seconds: int = 35, limit: int = 25,
                extra_urls: str = "") -> dict:
    from tools.gsc import _creds
    from tools.site_insights import GSC_LAG_DAYS, _gsc, _gsc_rows, _site

    refresh_days, limit = max(1, int(refresh_days)), max(1, int(limit))
    seconds = max(0, min(int(seconds), 100))
    today = date.today()
    svc, resolve = _gsc()
    site = _site(svc, resolve, site_url)
    notes: list[str] = []

    # page#section addresses are folded into their page by _gsc_rows.
    end = today - timedelta(days=GSC_LAG_DAYS)
    shown = {r["page"]: r["impressions"]
             for r in _gsc_rows(svc, site, end - timedelta(days=89), end, ["page"], limit=MAX_URLS)}
    parameters: dict[str, int] = {}
    for url in shown:
        for key in {k for k, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)}:
            parameters[key] = parameters.get(key, 0) + 1

    if not _running.acquire(blocking=False):
        state = _load(site)
        return {"site": site, "complete": False, **_report(state, shown, limit, today),
                "notes": ["Another check is running; these are the answers so far. Call again in a minute."]}
    try:
        state = _load(site)
        roots = [s["path"] for s in svc.sitemaps().list(siteUrl=site).execute().get("sitemap", []) if s.get("path")]
        if roots:
            urls, problems = sitemap_urls(roots, site)
            notes += problems[:5]
            if urls and not problems:
                state["sitemap"] = urls
            else:  # a half-read sitemap must not make known pages vanish from the report
                state["sitemap"] = list(dict.fromkeys(urls + state.get("sitemap", [])))
                notes.append("The sitemap could not be read in full; pages known from earlier checks are included.")
        else:
            notes.append("No sitemap is submitted in Search Console, so only pages Google already showed are checked.")

        in_sitemap = set(state["sitemap"])
        given = [u for u in re.split(r"[\s,]+", extra_urls or "") if u]
        foreign = [u for u in given if not _belongs(u, site)]
        if foreign:
            notes.append(f"{len(foreign)} of the given addresses are not part of {site} and were skipped.")
        wanted = dict.fromkeys([*state["sitemap"], *(u for u in given if _belongs(u, site)),
                                *(u for u in shown if not urlsplit(u).query)])
        due = sorted(k for u in list(wanted)[:MAX_URLS]
                     if (k := _due(u, state["pages"].get(u), u in in_sitemap, today, refresh_days)) is not None)
        queue = [k[2] for k in due]
        asked = 0
        if queue and seconds:
            asked, more = _run(_creds().token, site, queue, state, seconds, today)
            notes += more
        forget = (today - timedelta(days=FORGET_DAYS)).isoformat()
        state["pages"] = {u: r for u, r in state["pages"].items() if u in wanted or r["checked"] >= forget}
        _save(site, state)
    finally:
        _running.release()

    left = max(0, len(queue) - asked)
    result = {"site": site, "complete": left == 0, "checked_now": asked, "left_to_check": left}
    if left:
        result["next_step"] = "Call gsc_index_audit again with the same parameters to continue; answers are remembered."
    result.update(_report(state, shown, limit, today))
    if parameters:
        result["addresses_with_parameters"] = dict(sorted(parameters.items(), key=lambda kv: -kv[1])[:10])
    result["notes"] = notes
    result["how_to_read"] = (
        "problems = pages that are in the sitemap, or that Google recently showed, but are not in its index; most "
        "urgent reason first. normal_leave_alone = redirects, copies and closed pages outside the sitemap: these "
        "belong there. Search Console's own Page indexing report counts more addresses (old ones, copies with "
        "parameters) and has no API; pass addresses from its export as extra_urls to check them too. Request "
        "indexing can only be pressed by a person in Search Console.")
    return result


def remembered(site: str) -> dict[str, Any] | None:
    """What earlier checks found, without asking Google: for report_site_digest."""
    state = _load(site)
    if not state["pages"] or not state.get("sitemap"):
        return None
    report = _report(state, {}, MAX_URLS, date.today())
    dates = [state["pages"][u]["checked"] for u in state["sitemap"] if u in state["pages"]]
    return {**report["sitemap_pages"], "last_checked": max(dates, default=None),
            "reasons": {p["reason"]: p["count"] for p in report["problems"]},
            "dropped_out_of_google": report["changes_last_30_days"]["dropped_out_of_google"]}
