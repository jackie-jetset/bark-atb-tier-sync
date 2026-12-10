from decimal import Decimal

import main


def t(x):
    return main.tier_for(Decimal(str(x)))


def test_no_addons():
    r = t(0)
    assert (r["tier"], r["next_tier"], r["to_next"]) == (0, 1, None)


def test_tier1():
    r = t(19.99)
    assert (r["tier"], r["next_tier"], r["to_next"]) == (1, 2, Decimal("15.01"))


def test_exact_35_is_tier2():
    r = t(35)
    assert (r["tier"], r["next_tier"], r["to_next"]) == (2, 3, Decimal("20.00"))


def test_tier2_sample():
    r = t(37.0)
    assert (r["tier"], r["to_next"]) == (2, Decimal("18.00"))


def test_just_under_55():
    r = t(54.99)
    assert (r["tier"], r["to_next"]) == (2, Decimal("0.01"))


def test_tier3_all_unlocked():
    r = t(73.98)
    assert (r["tier"], r["next_tier"], r["to_next"]) == (3, None, None)


def test_latest_event_wins():
    events = [
        {"attributes": {"datetime": "2026-12-08T11:20:00+00:00"},
         "relationships": {"profile": {"data": {"id": "A"}}}, "tag": "old"},
        {"attributes": {"datetime": "2026-12-09T11:20:00+00:00"},
         "relationships": {"profile": {"data": {"id": "A"}}}, "tag": "new"},
    ]
    assert main.latest_per_profile(iter(events))["A"]["tag"] == "new"


def test_properties_shape():
    props = main.to_properties(t(37), "2026-12-10")
    assert props["ATB Promo Tier"] == 2
    assert "ATB Promo $ To Next Tier" not in props
    assert props["ATB Promo Add-On Subtotal"] == 37.0
    assert props["ATB Promo Updated At"] == "2026-12-10"


def test_max_profiles_and_test_profile(monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setattr(main, "TEST_PROFILE_ID", "TESTPROFILE")
    monkeypatch.setattr(main, "TEST_SUBTOTAL", "43.98")
    rows = main.build_rows(None, datetime.now(timezone.utc), "2026-12-10", None)
    assert rows == [("TESTPROFILE", main.to_properties(t(43.98), "2026-12-10"))]
    assert rows[0][1]["ATB Promo Tier"] == 2


def test_cleanup_dry_run_sends_nothing(monkeypatch):
    class Boom:
        def unset_properties(self, *a):
            raise AssertionError("should not be called in dry run")
    monkeypatch.setattr(main, "DRY_RUN", True)
    assert main.cleanup(Boom(), ["A", "B"]) == 0
