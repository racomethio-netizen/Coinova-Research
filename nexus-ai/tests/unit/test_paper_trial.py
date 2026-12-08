"""The Phase 11 paper trial's evaluation against its pre-registered gates."""

from __future__ import annotations

from datetime import timedelta

from nexus_api import paper_trial as pt


def rec(day: int, equity: float, *, book: float = 0.4, rule: float | None = 0.4,
        fills: int = 1, demo: float | None = 10_000.0, **integrity: int) -> dict:
    d = pt.START + timedelta(days=day - 1)
    return {"day": d.isoformat(), "trial_day": day,
            "crypto": {"equity": str(equity), "equity_start": "10000" if day == 1 else None,
                       "book_weights": {"BTCUSDT": book, "ETHUSDT": 0.0}, "fills": fills,
                       "rule_weights": None if rule is None else
                       {"BTCUSDT": rule, "ETHUSDT": 0.0},
                       "rule_equity": 10_000 + day if rule is not None else None},
            "forex_demo": {"equity": None if demo is None else str(demo),
                           "equity_start": "10000" if day == 1 else None,
                           "synced_hours": 24 if demo is not None else 0},
            "integrity": {"duplicate_orders": 0, "entries_without_approval": 0,
                          "unprotected_positions": 0, "unknown_orders": 0,
                          "kill_switch_engagements": 0, "guardian_critical": 0, **integrity}}


def test_in_progress_then_pass_at_day_180():
    recs = [rec(d, 10_000 + 5 * d) for d in range(1, 31)]
    e = pt.evaluate(recs, pt.START + timedelta(days=30))
    assert e["verdict"] == "IN PROGRESS" and e["days_elapsed"] == 30 and e["next_checkpoint"] == 90
    assert e["crypto"]["return"] == 0.015 and e["crypto"]["tracking_error"] == 0.0
    assert all(e["gates"].values())
    full = [rec(d, 10_000 + 5 * d) for d in range(1, 181)]
    done = pt.evaluate(full, pt.START + timedelta(days=200))
    assert done["final"] and done["verdict"] == "PASS" and done["days_elapsed"] == 180


def test_failures_are_named():
    recs = [rec(d, 10_000 - 20 * d, book=0.9, fills=0) for d in range(1, 181)]
    recs[50] = rec(51, 9_000, unknown_orders=1)
    e = pt.evaluate(recs[:170], pt.START + timedelta(days=181))
    assert e["verdict"] == "FAIL"
    g = e["gates"]
    assert g["G1_net_return_positive"] is False                  # a loss
    assert g["G3_tracking_le_0.10"] is False                     # 0.9 vs 0.4 held
    assert g["G4_integrity_zero"] is False                       # an unknown order
    assert g["G5_completeness"] is False                         # 170 of 180 days
    no_trades = [rec(d, 10_000, fills=0) for d in range(1, 181)]
    assert pt.evaluate(no_trades, pt.START + timedelta(days=181))["gates"][
        "G1_net_return_positive"] is False                       # no evidence without trades


def test_forex_demo_is_observation_only_and_missing_days_stay_missing():
    recs = [rec(d, 10_000, demo=None if d % 2 else 10_000 + d) for d in range(1, 11)]
    e = pt.evaluate(recs, pt.START + timedelta(days=10))
    assert e["forex_demo"]["observation_only"] is True and e["forex_demo"]["days_synced"] == 5
    assert e["gates"]["G6_rule_forward_gates"] is True
    gap = [rec(d, 10_000, rule=None) for d in range(1, 11)]
    assert pt.evaluate(gap, pt.START + timedelta(days=10))["gates"][
        "G6_rule_forward_gates"] is None
