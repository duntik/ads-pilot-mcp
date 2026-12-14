"""Tests never reach the network: Google's live update feed is off by default
(tests that need it replace the fetch)."""

import pytest


@pytest.fixture(autouse=True)
def _no_live_google_updates_feed(monkeypatch):
    monkeypatch.setenv("ADS_PILOT_GOOGLE_UPDATES_FEED", "off")
