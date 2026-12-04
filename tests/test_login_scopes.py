"""deploy/login.py must ask for every scope the GA4 / GSC tools send on refresh.

google-auth sends the credential's scopes with each refresh; if the refresh
token was not granted all of them, Google answers invalid_scope and every
GA4 / Search Console call fails.
"""

import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _login():
    spec = importlib.util.spec_from_file_location("login", os.path.join(ROOT, "deploy", "login.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_login_scopes_cover_tool_scopes():
    from tools.ga4 import GA4_SCOPES
    from tools.gsc import GSC_SCOPES

    login = _login()
    assert set(GA4_SCOPES) <= set(login.SCOPES["analytics"])
    assert set(GSC_SCOPES) <= set(login.SCOPES["search_console"])


def test_login_never_writes_the_ads_token_by_default(tmp_path):
    login = _login()
    assert "ads" not in login.DEFAULT_FAMILIES
    env = tmp_path / "env"
    env.write_text("GOOGLE_REFRESH_TOKEN=ADS\n# GA4_REFRESH_TOKEN=\n")
    login._write_tokens(str(env), {"GA4_REFRESH_TOKEN": "g", "GSC_REFRESH_TOKEN": "s"})
    text = env.read_text()
    assert "GOOGLE_REFRESH_TOKEN=ADS" in text and "GA4_REFRESH_TOKEN=g" in text and "GSC_REFRESH_TOKEN=s" in text
    assert (tmp_path / "env.bak").exists()
