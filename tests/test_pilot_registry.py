"""pilot_registry must list exactly what tools/google_ads_pilot.py registers."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_registry_matches_module():
    import tools.google_ads_pilot as gp
    import tools.site_insights  # noqa: F401  - registers through the same decorator
    from pilot_registry import PILOT_ACTIONS, PILOT_READ_ACTIONS, PILOT_WRITE_ACTIONS

    assert gp.REGISTERED == set(PILOT_ACTIONS)
    assert not (PILOT_READ_ACTIONS & PILOT_WRITE_ACTIONS)


def test_write_actions_blocked_for_viewer():
    from permissions import check_permission
    from pilot_registry import PILOT_READ_ACTIONS, PILOT_WRITE_ACTIONS

    for name in PILOT_WRITE_ACTIONS:
        assert not check_permission(name, "viewer"), name
    for name in PILOT_READ_ACTIONS:
        assert check_permission(name, "viewer"), name
