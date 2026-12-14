"""Offline tests: AI Max and PMax auto-asset tools build their campaign
operations with types of the client's own Google Ads API version.

They used to import AssetAutomationSetting from v23 (rejected on append by a
newer client) or ask the client for a top-level AssetAutomationSetting type
(which does not exist), so these calls failed before reaching Google.
"""

import json
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("GOOGLE_ADS_CUSTOMER_ID", "1234567890")

from google.ads.googleads.client import GoogleAdsClient  # noqa: E402

import tools.google_ads_gads as gg  # noqa: E402

CID = "1234567890"


class _CampaignService:
    def __init__(self):
        self.operations = []

    def mutate_campaigns(self, customer_id, operations):
        self.operations.extend(operations)
        return SimpleNamespace(results=[SimpleNamespace(resource_name=f"customers/{customer_id}/campaigns/1")])


@pytest.fixture()
def service(monkeypatch):
    client = GoogleAdsClient(credentials=None, developer_token="test", use_proto_plus=True)
    svc = _CampaignService()
    client.get_service = lambda name, **kw: svc
    monkeypatch.setattr(gg, "_get_client", lambda customer_id="", login_customer_id="": (client, CID))
    return svc


def _settings(op):
    return [(s.asset_automation_type.name, s.asset_automation_status.name)
            for s in op.update.asset_automation_settings]


def test_set_campaign_ai_max_builds_operation(service):
    out = json.loads(gg.gads_set_campaign_ai_max("111", True, text_asset_automation=True,
                                                 final_url_expansion=False, customer_id=CID))
    assert "error" not in out, out
    (op,) = service.operations
    assert op.update.ai_max_setting.enable_ai_max is True
    assert _settings(op) == [
        ("TEXT_ASSET_AUTOMATION", "OPTED_IN"),
        ("FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION", "OPTED_OUT"),
    ]


def test_bulk_ai_max_builds_operations(service, monkeypatch):
    row = SimpleNamespace(campaign=SimpleNamespace(id=222, name="Search",
                                                   ai_max_setting=SimpleNamespace(enable_ai_max=False)))
    monkeypatch.setattr(gg, "_search", lambda q, customer_id="", login_customer_id="": [row])
    out = json.loads(gg.gads_bulk_set_ai_max_search_campaigns(True, customer_id=CID))
    assert out.get("updated_count") == 1, out
    assert out["failed"] == []
    assert len(service.operations) == 1


def test_pmax_auto_created_assets_builds_operation(service):
    out = json.loads(gg.gads_set_pmax_auto_created_assets("333", True, customer_id=CID))
    assert "error" not in out, out
    (op,) = service.operations
    assert _settings(op) == [("TEXT_ASSET_AUTOMATION", "OPTED_OUT")]


def test_no_hardcoded_api_version_imports():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "tools", "google_ads_gads.py"), encoding="utf-8") as fh:
        assert "google.ads.googleads.v2" not in fh.read()
