"""Offline tests for the 2026-12 upstream review changes.

* subscriptions/listen is not served (mcp_instance.build_mcp)
* executed Google Ads mutates are written to the audit log, dry runs are not
* ga4_realtime sends minuteRanges for the requested window
* the past-metrics status-filter hint is in the server instructions
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("GOOGLE_ADS_CUSTOMER_ID", "1234567890")

import tools.google_ads_pilot as gp  # noqa: E402
from tests.test_pilot_mutate import CID, _Client  # noqa: E402


# ---------------------------------------------------------------------------
# subscriptions/listen
# ---------------------------------------------------------------------------

def test_subscriptions_listen_is_not_served():
    from mcp_instance import build_mcp

    server = build_mcp("test")
    handlers = server._lowlevel_server._request_handlers
    assert "subscriptions/listen" not in handlers
    assert "tools/call" in handlers


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

@pytest.fixture()
def client(monkeypatch, tmp_path):
    c = _Client()
    monkeypatch.setattr(gp, "_get_client", lambda customer_id="": (c, CID))
    monkeypatch.setattr(gp, "require_editor", lambda name="": None)
    log = tmp_path / "audit.jsonl"
    monkeypatch.setenv("ADS_PILOT_AUDIT_LOG", str(log))
    c.log = log
    return c


def _entries(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_executed_change_is_audited(client):
    res = gp.gads_bulk_pause_campaigns(["1", "2"])
    assert res["success"] is True
    (entry,) = _entries(client.log)
    assert entry["status"] == "DONE"
    assert entry["tool"] == "gads_bulk_pause_campaigns"
    assert entry["customer_id"] == CID
    assert len(entry["operations"]) == 2
    assert entry["summary"][0]["operation"] == "campaign.update"
    assert entry["ts"].endswith("Z")


def test_dry_run_and_proposal_are_not_audited(client):
    gp.gads_bulk_pause_campaigns(["1"], validate_only=True)
    gp.gads_remove_campaign("777")  # proposal only
    assert _entries(client.log) == []


def test_failed_execution_is_audited(client, monkeypatch):
    def boom(request):
        raise RuntimeError("transport down")

    monkeypatch.setattr(client.service, "mutate", boom)
    res = gp.gads_bulk_pause_campaigns(["1"])
    assert "error" in res
    (entry,) = _entries(client.log)
    assert entry["status"] == "FAILED"
    assert "transport down" in json.dumps(entry["errors"])


def test_audit_can_be_switched_off(client, monkeypatch):
    monkeypatch.setenv("ADS_PILOT_AUDIT_LOG", "off")
    assert gp._audit_path() is None
    assert gp.gads_bulk_pause_campaigns(["1"])["success"] is True
    assert not client.log.exists()


def test_audit_write_failure_does_not_break_the_change(client, monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("ADS_PILOT_AUDIT_LOG", str(blocker / "audit.jsonl"))
    assert gp.gads_bulk_pause_campaigns(["1"])["success"] is True


def test_default_audit_path_uses_service_home(monkeypatch, tmp_path):
    monkeypatch.delenv("ADS_PILOT_AUDIT_LOG", raising=False)
    monkeypatch.setenv("MCP_ADS_HOME", str(tmp_path))
    assert gp._audit_path() == str(tmp_path / "ads-pilot-audit.jsonl")


# ---------------------------------------------------------------------------
# GA4 realtime window
# ---------------------------------------------------------------------------

class _Exec:
    def __init__(self, payload):
        self.payload = payload

    def execute(self):
        return self.payload


class _Props:
    def __init__(self):
        self.bodies = []

    def runRealtimeReport(self, property, body):  # noqa: A002 - Google's name
        self.bodies.append(body)
        if "dimensions" not in body:
            return _Exec({"rows": [{"metricValues": [{"value": "3"}]}]})
        return _Exec({"dimensionHeaders": [{"name": "x"}], "metricHeaders": [{"name": "activeUsers"}],
                      "rows": [{"dimensionValues": [{"value": "a"}], "metricValues": [{"value": "1"}]}]})


class _Svc:
    def __init__(self):
        self.props = _Props()

    def properties(self):
        return self.props


@pytest.mark.parametrize("minutes,start", [(5, 4), (30, 29), (0, 0), (99, 29), ("bad", 29)])
def test_ga4_realtime_sends_minute_ranges(monkeypatch, minutes, start):
    import tools.ga4 as ga4

    svc = _Svc()
    monkeypatch.setattr(ga4, "_data_svc", lambda: svc)
    monkeypatch.setattr(ga4, "_resolve_property", lambda p: "properties/1")
    out = json.loads(ga4.ga4_realtime(minutes=minutes))
    assert "error" not in out
    assert out["active_users_last_30min"] == "3"
    assert out["window_minutes"] == start + 1
    assert len(svc.props.bodies) == 3
    for body in svc.props.bodies:
        assert body["minuteRanges"] == [{"startMinutesAgo": start, "endMinutesAgo": 0}]


# ---------------------------------------------------------------------------
# Status-filter hint
# ---------------------------------------------------------------------------

def test_instructions_warn_about_status_filter_on_past_metrics():
    import slim_mcp

    text = slim_mcp._build_instructions()
    assert "PAST SPEND INCLUDES PAUSED AND REMOVED ITEMS" in text
    assert "campaign.status = 'ENABLED'" in text


def test_ga4_realtime_is_a_tool_and_no_helper_is():
    """The minutes change once moved @mcp.tool() onto the _realtime_window helper,
    so ga4_realtime disappeared from the server."""
    import mcp_server  # noqa: F401  - registers every tool

    tools = mcp_server.mcp._tool_manager._tools
    assert "ga4_realtime" in tools
    assert "minutes" in str(tools["ga4_realtime"].parameters)
    assert [name for name in tools if name.startswith("_")] == []
