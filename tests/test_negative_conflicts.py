"""Offline tests: negative keywords are checked against the account's own
active keywords before they are added."""

import json
import os
import sys
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("GOOGLE_ADS_CUSTOMER_ID", "1234567890")

import tools.google_ads_pilot as gp  # noqa: E402
from tests.test_pilot_mutate import client  # noqa: E402,F401  (fixture)


def _kw_row(text, match="PHRASE", camp=(10, "Dublin lessons"), group=(20, "Lessons")):
    return NS(campaign=NS(id=camp[0], name=camp[1]), ad_group=NS(id=group[0], name=group[1]),
              ad_group_criterion=NS(keyword=NS(text=text, match_type=NS(name=match))))


class _Search:
    """Fake _search: answers by the FROM table and records every query."""

    def __init__(self, keywords=(), attached=(), account_lists=(), shared_keywords=()):
        self.queries = []
        self.keywords, self.attached = list(keywords), list(attached)
        self.account_lists, self.shared_keywords = list(account_lists), list(shared_keywords)

    def __call__(self, gaql, customer_id="", login_customer_id=""):
        self.queries.append(" ".join(gaql.split()))
        if "FROM ad_group_criterion" in gaql:
            return self.keywords
        if "FROM campaign_shared_set" in gaql:
            return self.attached
        if "FROM customer_negative_criterion" in gaql:
            return self.account_lists
        if "FROM shared_criterion" in gaql:
            return self.shared_keywords
        raise AssertionError(f"unexpected query: {gaql}")


@pytest.mark.parametrize("neg,match,pos,blocked", [
    ("driving lessons", "PHRASE", "cheap driving lessons dublin", True),
    ("lessons driving", "PHRASE", "cheap driving lessons dublin", False),
    ("lessons driving", "BROAD", "cheap driving lessons dublin", True),
    ("driving lessons", "EXACT", "driving lessons dublin", False),
    ("Driving Lessons", "EXACT", "driving lessons", True),
    ("free", "BROAD", "driving lessons", False),
])
def test_matching_rules(neg, match, pos, blocked):
    assert gp._negative_blocks(neg, match, pos) is blocked


def test_campaign_negative_refused_when_it_blocks_own_keyword(client, monkeypatch):
    fake = _Search(keywords=[_kw_row("driving lessons dublin"), _kw_row("driving test")])
    monkeypatch.setattr(gp, "_search", fake)
    res = gp.gads_add_campaign_negative_keyword("10", ["lessons dublin", "jobs"])
    assert res["status"] == "BLOCKED_BY_CONFLICTS"
    assert client.service.requests == []  # nothing sent
    (c,) = res["conflicts"]
    assert c["negative"] == "lessons dublin" and c["blocks_count"] == 1
    assert c["blocks"][0]["keyword"] == "driving lessons dublin"
    assert "campaign.id IN (10)" in fake.queries[0]


def test_campaign_negative_allowed_with_flag(client, monkeypatch):
    monkeypatch.setattr(gp, "_search", _Search(keywords=[_kw_row("driving lessons dublin")]))
    res = gp.gads_add_campaign_negative_keyword("10", ["lessons dublin"], allow_conflicts=True)
    assert res["status"] == "DONE"
    assert len(client.service.requests) == 1
    assert res["conflicts"][0]["negative"] == "lessons dublin"


def test_dry_run_reports_conflicts_without_refusing(client, monkeypatch):
    monkeypatch.setattr(gp, "_search", _Search(keywords=[_kw_row("driving lessons dublin")]))
    res = gp.gads_add_campaign_negative_keyword("10", ["dublin"], validate_only=True)
    assert res["status"] == "PROPOSED"
    assert res["conflicts"] and "refused" in res["conflicts_note"]
    assert client.service.requests[0].validate_only is True


def test_no_conflict_runs_normally(client, monkeypatch):
    monkeypatch.setattr(gp, "_search", _Search(keywords=[_kw_row("driving lessons dublin")]))
    res = gp.gads_add_campaign_negative_keyword("10", ["jobs", "free"])
    assert res["status"] == "DONE" and "conflicts" not in res


def test_check_failure_refuses_unless_allowed(client, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("quota")
    monkeypatch.setattr(gp, "_search", broken)
    res = gp.gads_add_campaign_negative_keyword("10", ["jobs"])
    assert res["status"] == "BLOCKED_BY_CONFLICTS" and "quota" in json.dumps(res["conflict_check_error"])
    assert client.service.requests == []
    ok = gp.gads_add_campaign_negative_keyword("10", ["jobs"], allow_conflicts=True)
    assert ok["status"] == "DONE" and "conflict_check_error" in ok


def test_non_numeric_id_rejected_before_any_query(client, monkeypatch):
    fake = _Search()
    monkeypatch.setattr(gp, "_search", fake)
    res = gp.gads_add_campaign_negative_keyword("10 OR 1=1", ["jobs"])
    assert "error" in res and fake.queries == []


def test_ad_group_negative_checks_only_that_ad_group(client, monkeypatch):
    fake = _Search(keywords=[_kw_row("intensive driving course")])
    monkeypatch.setattr(gp, "_search", fake)
    res = gp.gads_add_ad_group_negative_keyword("20", [{"text": "intensive", "match_type": "BROAD"}])
    assert res["status"] == "BLOCKED_BY_CONFLICTS"
    assert "ad_group.id = 20" in fake.queries[0]


def test_shared_list_add_lists_affected_campaigns(client, monkeypatch):
    attached = [NS(campaign=NS(id=10, name="Dublin lessons", status=NS(name="ENABLED"))),
                NS(campaign=NS(id=11, name="Cork", status=NS(name="PAUSED")))]
    fake = _Search(keywords=[_kw_row("driving lessons cork", camp=(11, "Cork"))], attached=attached)
    monkeypatch.setattr(gp, "_search", fake)
    res = gp.gads_add_keywords_to_shared_list("77", ["cork"])
    assert res["status"] == "BLOCKED_BY_CONFLICTS"
    assert [c["campaign_id"] for c in res["affects_campaigns"]] == ["10", "11"]
    assert "campaign.id IN (10, 11)" in fake.queries[-1]

    ok = gp.gads_add_keywords_to_shared_list("77", ["jobs"])
    assert ok["status"] == "DONE" and len(ok["affects_campaigns"]) == 2


def test_shared_list_attached_to_account_checks_all_campaigns(client, monkeypatch):
    account = [NS(customer_negative_criterion=NS(
        negative_keyword_list=NS(shared_set="customers/1234567890/sharedSets/77")))]
    fake = _Search(keywords=[_kw_row("driving lessons")], account_lists=account)
    monkeypatch.setattr(gp, "_search", fake)
    res = gp.gads_add_keywords_to_shared_list("77", ["lessons"])
    assert res["status"] == "BLOCKED_BY_CONFLICTS" and res["affects_whole_account"] is True
    assert "campaign.status = 'ENABLED'" in fake.queries[-1]


def test_attach_shared_list_checks_its_keywords(client, monkeypatch):
    shared = [NS(shared_criterion=NS(keyword=NS(text="test", match_type=NS(name="BROAD"))))]
    fake = _Search(keywords=[_kw_row("driving test booking")], shared_keywords=shared)
    monkeypatch.setattr(gp, "_search", fake)
    res = gp.gads_attach_shared_list_to_campaign("10", "77")
    assert res["status"] == "BLOCKED_BY_CONFLICTS"
    assert res["conflicts"][0]["blocks"][0]["keyword"] == "driving test booking"
    assert client.service.requests == []
