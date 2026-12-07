"""Offline tests for tools/google_ads_pilot.py.

A real GoogleAdsClient (dummy credentials, never used for a network call) builds
the proto requests; GoogleAdsService is replaced by a fake that records what
would have been sent.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("GOOGLE_ADS_CUSTOMER_ID", "1234567890")

from google.ads.googleads.client import GoogleAdsClient  # noqa: E402

import tools.google_ads_pilot as gp  # noqa: E402

CID = "1234567890"


class _FakeService:
    def __init__(self, client):
        self.client = client
        self.requests = []

    def mutate(self, request):
        self.requests.append(request)
        response = self.client.get_type("MutateGoogleAdsResponse")
        for op in request.mutate_operations:
            pb = type(op).pb(op)
            field = pb.WhichOneof("operation")
            result_field = field.replace("_operation", "_result")
            item = self.client.get_type("MutateOperationResponse")
            item_pb = type(item).pb(item)
            body = getattr(pb, field)
            action = body.WhichOneof("operation")
            name = getattr(body, action)
            name = name if isinstance(name, str) else getattr(name, "resource_name", "") or "customers/1/x/new"
            getattr(item_pb, result_field).resource_name = name
            response.mutate_operation_responses.append(item)
        return response


class _Client:
    """Wrap a real client but hand out the fake GoogleAdsService."""

    def __init__(self):
        from google.auth.credentials import AnonymousCredentials

        self.real = GoogleAdsClient(AnonymousCredentials(), developer_token="x", use_proto_plus=True)
        self.service = _FakeService(self.real)

    def get_type(self, name):
        return self.real.get_type(name)

    def get_service(self, name):
        assert name == "GoogleAdsService"
        return self.service

    @property
    def enums(self):
        return self.real.enums


@pytest.fixture()
def client(monkeypatch, tmp_path):
    # Keep the audit log of executed changes out of the real home directory.
    monkeypatch.setenv("ADS_PILOT_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    c = _Client()
    monkeypatch.setattr(gp, "_get_client", lambda customer_id="": (c, CID))
    monkeypatch.setattr(gp, "require_editor", lambda name="": None)
    return c


def _ops(request):
    out = []
    for op in request.mutate_operations:
        pb = type(op).pb(op)
        out.append((pb.WhichOneof("operation"), pb))
    return out


def test_geo_target_type_presence_builds_update_with_mask(client):
    res = gp.gads_set_campaign_geo_target_type("555", positive_geo_target_type="presence")
    assert res["success"] is True
    req = client.service.requests[0]
    assert req.customer_id == CID and not req.validate_only
    (field, pb), = _ops(req)
    assert field == "campaign_operation"
    upd = pb.campaign_operation.update
    assert upd.resource_name == f"customers/{CID}/campaigns/555"
    assert list(pb.campaign_operation.update_mask.paths) == ["geo_target_type_setting.positive_geo_target_type"]
    assert client.real.enums.PositiveGeoTargetTypeEnum(upd.geo_target_type_setting.positive_geo_target_type).name == "PRESENCE"


def test_geo_target_type_rejects_interest(client):
    res = gp.gads_set_campaign_geo_target_type("555", positive_geo_target_type="INTEREST")
    assert "error" in res and not client.service.requests


def test_bulk_pause_keywords_accepts_strings_and_resource_names(client):
    res = gp.gads_bulk_pause_keywords(["1~2", f"customers/{CID}/adGroupCriteria/3~4"])
    assert res["success"]
    names = [pb.ad_group_criterion_operation.update.resource_name for _, pb in _ops(client.service.requests[0])]
    assert names == [f"customers/{CID}/adGroupCriteria/1~2", f"customers/{CID}/adGroupCriteria/3~4"]


def test_bulk_remove_keywords_with_ad_group_id(client):
    res = gp.gads_bulk_remove_keywords("10,11", ad_group_id="99")
    assert res["success"]
    removes = [pb.ad_group_criterion_operation.remove for _, pb in _ops(client.service.requests[0])]
    assert removes == [f"customers/{CID}/adGroupCriteria/99~10", f"customers/{CID}/adGroupCriteria/99~11"]


def test_validate_only_sets_flag_and_returns_proposal(client):
    res = gp.gads_bulk_pause_campaigns(["1", "2"], validate_only=True)
    assert res["status"] == "PROPOSED" and "checksum" not in res
    assert client.service.requests[0].validate_only is True


def test_remove_campaign_requires_checksum(client):
    first = gp.gads_remove_campaign("777")
    assert first["status"] == "PROPOSED" and len(first["checksum"].split(".")[1]) == 64
    assert client.service.requests[-1].validate_only is True

    bad = gp.gads_remove_campaign("777", validate_only=False, checksum="0" * 64)
    assert "error" in bad and len(client.service.requests) == 1

    # A checksum for one campaign must not authorise removing another.
    other = gp.gads_remove_campaign("778", validate_only=False, checksum=first["checksum"])
    assert "error" in other and len(client.service.requests) == 1

    ok = gp.gads_remove_campaign("777", validate_only=False, checksum=first["checksum"])
    assert ok["success"] and client.service.requests[-1].validate_only is False
    (_, pb), = _ops(client.service.requests[-1])
    assert pb.campaign_operation.remove == f"customers/{CID}/campaigns/777"


def test_generic_mutate_without_checksum_only_validates(client):
    ops = [{"campaign_operation": {"update": {
        "resource_name": "customers/{customer_id}/campaigns/1", "name": "New name"}}}]
    res = gp.gads_mutate(ops, validate_only=False)
    assert res["status"] == "PROPOSED"
    assert client.service.requests[0].validate_only is True
    done = gp.gads_mutate(ops, validate_only=False, checksum=res["checksum"])
    assert done["success"] and done["operations"][0]["fields"] == ["name"]


def test_generic_mutate_rejects_malformed_operation(client):
    res = gp.gads_mutate([{"campaign": {"update": {}}}])
    assert "error" in res


def test_switch_to_maximize_conversions_without_target(client):
    gp.gads_set_maximize_conversions("5")
    (_, pb), = _ops(client.service.requests[0])
    assert list(pb.campaign_operation.update_mask.paths) == ["maximize_conversions"]
    assert pb.campaign_operation.update.HasField("maximize_conversions")


def test_maximize_clicks_with_ceiling(client):
    gp.gads_set_maximize_clicks("5", max_cpc=1.25)
    (_, pb), = _ops(client.service.requests[0])
    assert pb.campaign_operation.update.target_spend.cpc_bid_ceiling_micros == 1_250_000
    assert list(pb.campaign_operation.update_mask.paths) == ["target_spend.cpc_bid_ceiling_micros"]


def test_update_ad_replaces_headlines_with_pins(client):
    res = gp.gads_update_ad("12~345", headlines=["A", {"text": "B", "pin": 1}, "C"],
                            descriptions=["d1", "d2"], path1="lessons")
    assert res["success"]
    (_, pb), = _ops(client.service.requests[0])
    upd = pb.ad_operation.update
    assert upd.resource_name == f"customers/{CID}/ads/345"
    assert [h.text for h in upd.responsive_search_ad.headlines] == ["A", "B", "C"]
    pinned = client.real.enums.ServedAssetFieldTypeEnum(upd.responsive_search_ad.headlines[1].pinned_field).name
    assert pinned == "HEADLINE_1"
    assert sorted(pb.ad_operation.update_mask.paths) == [
        "responsive_search_ad.descriptions", "responsive_search_ad.headlines", "responsive_search_ad.path1"]


def test_shared_negative_list_uses_temporary_id(client):
    res = gp.gads_create_shared_negative_list("Junk", ["theory", {"text": "jobs", "match_type": "exact"}])
    assert res["success"]
    ops = _ops(client.service.requests[0])
    assert ops[0][0] == "shared_set_operation"
    assert ops[1][1].shared_criterion_operation.create.shared_set == f"customers/{CID}/sharedSets/-1"
    assert client.real.enums.KeywordMatchTypeEnum(
        ops[2][1].shared_criterion_operation.create.keyword.match_type).name == "EXACT"


def test_attach_and_detach_campaign_asset(client):
    gp.gads_attach_asset_to_campaign("1", "customers/123/assets/9", "sitelink")
    (_, pb), = _ops(client.service.requests[0])
    c = pb.campaign_asset_operation.create
    assert c.asset == f"customers/{CID}/assets/9"
    assert client.real.enums.AssetFieldTypeEnum(c.field_type).name == "SITELINK"
    gp.gads_detach_asset_from_campaign("1", "9", "SITELINK")
    (_, pb2), = _ops(client.service.requests[1])
    assert pb2.campaign_asset_operation.remove == f"customers/{CID}/campaignAssets/1~9~SITELINK"


def test_update_budget_by_id(client):
    gp.gads_update_budget(15, budget_id="42")
    (_, pb), = _ops(client.service.requests[0])
    assert pb.campaign_budget_operation.update.amount_micros == 15_000_000


def test_image_asset_rejects_non_image(client, monkeypatch):
    monkeypatch.setattr(gp, "_fetch_image", lambda url: (_ for _ in ()).throw(ValueError("not an image")))
    res = gp.gads_create_image_asset("https://example.com/x.html")
    assert "error" in res and not client.service.requests


def test_image_asset_sends_bytes(client, monkeypatch):
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
    monkeypatch.setattr(gp, "_fetch_image", lambda url: png)
    res = gp.gads_create_image_asset("https://example.com/pic.png")
    assert res["success"], res
    (_, pb), = _ops(client.service.requests[0])
    assert pb.asset_operation.create.image_asset.data == png
    asset_type = pb.asset_operation.create.type_  # the proto field really is named type_
    assert client.real.enums.AssetTypeEnum(asset_type).name == "IMAGE"


def test_mask_paths():
    assert gp._mask_paths({"resource_name": "x", "a": {"b": 1, "c": {}}, "d": [1]}) == ["a.b", "a.c", "d"]


# --- review fixes -----------------------------------------------------------

from types import SimpleNamespace  # noqa: E402


def test_plain_sha256_checksum_is_not_accepted(client):
    import hashlib

    ops = gp._remove_ops("campaign_operation", "campaigns", ["777"])
    forged = hashlib.sha256(gp._canonical(CID, gp._substitute(ops, CID), False)).hexdigest()
    res = gp.gads_remove_campaign("777", validate_only=False, checksum=forged)
    assert "error" in res and not client.service.requests


def test_expired_checksum_is_refused(client, monkeypatch):
    first = gp.gads_remove_campaign("777")
    real_time = gp.time.time
    monkeypatch.setattr(gp.time, "time", lambda: real_time() + gp.CONFIRM_TTL_S + 5)
    res = gp.gads_remove_campaign("777", validate_only=False, checksum=first["checksum"])
    assert "expired" in res["error"] and len(client.service.requests) == 1


def test_proposal_reports_partial_validation_errors(client, monkeypatch):
    monkeypatch.setattr(gp, "_partial_errors", lambda c, r: [{"code": "x", "message": "bad"}])
    ops = [{"campaign_operation": {"update": {
        "resource_name": "customers/{customer_id}/campaigns/1", "name": "N"}}}]
    res = gp.gads_mutate(ops, partial_failure=True)
    assert res["status"] == "INVALID" and "checksum" not in res


def test_rsa_paths_only_touch_given_path(client):
    gp.gads_update_rsa_paths("345", path1="cork")
    (_, pb), = _ops(client.service.requests[0])
    assert list(pb.ad_operation.update_mask.paths) == ["responsive_search_ad.path1"]
    assert "error" in gp.gads_update_rsa_paths("345")


def test_update_campaign_end_date_uses_end_date_time(client):
    res = gp.gads_update_campaign("5", end_date="2027-01-31")
    assert res["success"], res
    (_, pb), = _ops(client.service.requests[0])
    assert pb.campaign_operation.update.end_date_time == "2027-01-31 23:59:59"
    assert "error" in gp.gads_update_campaign("5", end_date="31/01/2027")


def _criterion_rows(*items):
    return [SimpleNamespace(campaign_criterion=SimpleNamespace(
        criterion_id=i, type_=SimpleNamespace(name=t), negative=n)) for i, t, n in items]


def test_remove_campaign_negative_refuses_location(client, monkeypatch):
    monkeypatch.setattr(gp, "_search", lambda q, c="": _criterion_rows((1, "KEYWORD", True), (2, "LOCATION", False)))
    res = gp.gads_remove_campaign_negative_keyword("5", ["1", "2"])
    assert "Refused" in res["error"] and not client.service.requests
    monkeypatch.setattr(gp, "_search", lambda q, c="": _criterion_rows((1, "KEYWORD", True)))
    ok = gp.gads_remove_campaign_negative_keyword("5", ["1"])
    assert ok["success"]


def test_numeric_ids_and_free_text_lists_in_schema():
    import inspect

    sig = inspect.signature(gp.gads_pause_campaign)
    assert sig.parameters["campaign_id"].annotation == (str | int)
    assert gp.gads_pause_campaign.__name__ == "gads_pause_campaign"
    sig = inspect.signature(gp.gads_update_ad)
    assert "str" in str(sig.parameters["headlines"].annotation)


def test_numeric_id_is_coerced(client):
    res = gp.gads_pause_campaign(555)
    assert res["success"]


def test_free_text_list_keeps_commas():
    assert gp._list("Driving Lessons, Cork|Book Today") == ["Driving Lessons, Cork", "Book Today"]


def test_bad_input_returns_error_not_exception(client):
    res = gp.gads_bulk_update_keyword_bids([{"oops": 1}])
    assert "error" in res


@pytest.mark.parametrize("url", ["http://127.0.0.1/x.png", "http://192.168.55.1/x.jpg",
                                 "http://169.254.169.254/latest", "file:///etc/passwd"])
def test_image_fetch_refuses_internal_addresses(url):
    with pytest.raises(ValueError):
        gp._fetch_image(url)


def test_conversion_goals_refuse_missing_goal(client, monkeypatch):
    monkeypatch.setattr(gp, "_goal_pairs_for_actions", lambda ids, c="": {("PHONE_CALL_LEAD", "CALL_FROM_ADS")})
    row = SimpleNamespace(campaign_conversion_goal=SimpleNamespace(
        resource_name="r", category=SimpleNamespace(name="SUBMIT_LEAD_FORM"),
        origin=SimpleNamespace(name="WEBSITE"), biddable=True))
    monkeypatch.setattr(gp, "_search", lambda q, c="": [row])
    res = gp.gads_set_campaign_conversion_goals("5", ["9"])
    assert res.get("missing_goals") and not client.service.requests
