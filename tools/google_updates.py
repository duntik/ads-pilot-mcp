"""Google Search updates and incidents, to set beside a change in search traffic.

Two sources: the history bundled in google_updates.json and Google's live
status feed (status.search.google.com), which adds anything newer. The feed is
cached for a few hours; when it cannot be read the bundled history is used and
a note says so. Nothing here may fail a report.

Adapted from open-gsc-mcp (https://github.com/onlymoein/google-search-console-mcp),
Copyright (c) 2026 Moein Saharkhiz, MIT License; see NOTICE. The bundled history
comes from the same project, which builds it from Google's status dashboard.

ADS_PILOT_GOOGLE_UPDATES_FEED=off skips the live feed (bundled history only).
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

FEED_URL = "https://status.search.google.com/incidents.json"
INCIDENT_URL = "https://status.search.google.com/incidents/{id}"
CACHE_SECONDS = 6 * 3600
FETCH_TIMEOUT = 6
# An update that finished shortly before the compared periods can still be settling during them.
LEAD_DAYS = 14
# Search Console days are Pacific Time; the feed's timestamps are UTC.
PACIFIC = ZoneInfo("America/Los_Angeles")

_BUNDLED_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "google_updates.json")
_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "items": None}


def _bundled() -> list[dict]:
    with open(_BUNDLED_PATH, encoding="utf-8") as fh:
        return [
            {"id": i["id"], "name": i["name"], "service": i["service"],
             "start": date.fromisoformat(i["start"]),
             "end": date.fromisoformat(i["end"]) if i.get("end") else None}
            for i in json.load(fh)
        ]


def _pacific_day(timestamp: str) -> date:
    return datetime.fromisoformat(str(timestamp).replace("Z", "+00:00")).astimezone(PACIFIC).date()


def parse_feed(feed: Any) -> list[dict]:
    """Incidents from Google's live feed; malformed entries are skipped."""
    if not isinstance(feed, list):
        raise ValueError("the feed is not a list of incidents")
    out = []
    for item in feed:
        if not isinstance(item, dict):
            continue
        try:
            out.append({"id": str(item["id"]), "name": str(item["external_desc"]).strip(),
                        "service": str(item.get("service_name") or "Search"),
                        "start": _pacific_day(item["begin"]),
                        "end": _pacific_day(item["end"]) if item.get("end") else None})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _fetch_feed() -> list[dict]:
    req = urllib.request.Request(FEED_URL, headers={"User-Agent": "ads-pilot-mcp"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:  # noqa: S310 - fixed https URL
        return parse_feed(json.loads(resp.read().decode("utf-8")))


def _live() -> list[dict]:
    with _lock:
        if _cache["items"] is None or time.monotonic() - _cache["at"] > CACHE_SECONDS:
            _cache["items"] = _fetch_feed()
            _cache["at"] = time.monotonic()
        return _cache["items"]


def _timing(u: dict, previous: tuple[date, date], current: tuple[date, date]) -> str:
    end = u["end"] or date.max

    def overlaps(p: tuple[date, date]) -> bool:
        return u["start"] <= p[1] and end >= p[0]

    in_prev, in_cur = overlaps(previous), overlaps(current)
    if in_prev and in_cur:
        return "both"
    if in_cur:
        return "current"
    if in_prev:
        return "previous"
    return "before" if end < min(previous[0], current[0]) else "between"


def between(previous: tuple[date, date], current: tuple[date, date]) -> tuple[list[dict], str | None]:
    """Updates overlapping the two periods (or ending up to LEAD_DAYS before),
    newest first, and a note when the live feed could not be read."""
    note = None
    merged = {u["id"]: u for u in _bundled()}
    if os.environ.get("ADS_PILOT_GOOGLE_UPDATES_FEED", "").strip().lower() in {"off", "0", "false", "no"}:
        note = "Live feed disabled; only the bundled history of Google updates was checked."
    else:
        try:
            merged.update({u["id"]: u for u in _live()})
        except Exception as exc:  # network, JSON, anything: fall back to the bundle
            note = (f"Google's live update feed could not be read ({type(exc).__name__}), so updates "
                    "newer than the bundled history may be missing.")
    window_start = min(previous[0], current[0]) - timedelta(days=LEAD_DAYS)
    window_end = max(previous[1], current[1])
    found = [
        {"name": u["name"], "service": u["service"], "start": u["start"].isoformat(),
         "end": u["end"].isoformat() if u["end"] else None,
         "timing": _timing(u, previous, current), "url": INCIDENT_URL.format(id=u["id"])}
        for u in merged.values()
        if u["start"] <= window_end and (u["end"] or window_end) >= window_start
    ]
    found.sort(key=lambda g: g["start"], reverse=True)
    return found, note
