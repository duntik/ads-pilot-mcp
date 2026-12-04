"""ga4_link_google_ads must send the GA4 Admin v1beta GoogleAdsLink shape."""

import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _fake_admin(captured):
    def create(parent, body):
        captured.update(parent=parent, body=body)
        return SimpleNamespace(execute=lambda: {"name": f"{parent}/googleAdsLinks/1", **body})

    links = SimpleNamespace(create=create)
    props = SimpleNamespace(googleAdsLinks=lambda: links)
    return SimpleNamespace(properties=lambda: props)


def test_link_sends_customer_id_string(monkeypatch):
    import tools.ga4_agency as ga

    captured = {}
    monkeypatch.setattr(ga, "_admin_svc", lambda: _fake_admin(captured))
    monkeypatch.setattr(ga, "_resolve_property", lambda p: f"properties/{p}")
    monkeypatch.setattr(ga, "require_editor", lambda name="": None)
    res = json.loads(ga.ga4_link_google_ads("464-805-2207", property_id="1"))
    assert res["success"] is True
    assert captured["parent"] == "properties/1"
    assert captured["body"] == {"customerId": "4648052207", "adsPersonalizationEnabled": True}


def test_link_rejects_bad_id_and_respects_role(monkeypatch):
    import tools.ga4_agency as ga

    monkeypatch.setattr(ga, "_admin_svc", lambda: (_ for _ in ()).throw(AssertionError("no API call")))
    monkeypatch.setattr(ga, "_resolve_property", lambda p: "properties/1")
    monkeypatch.setattr(ga, "require_editor", lambda name="": None)
    assert json.loads(ga.ga4_link_google_ads("123"))["success"] is False
    monkeypatch.setattr(ga, "require_editor", lambda name="": json.dumps({"error": "Access denied"}))
    assert "Access denied" in ga.ga4_link_google_ads("4648052207")
