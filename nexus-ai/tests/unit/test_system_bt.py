"""The Phase 10 system harness on SYNTHETIC prices (not market data): accounting, timing,
the kill switch, and the difference between the system as built and with its defects
fixed."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from nexus_backtest import system_bt as sb


def synthetic() -> dict[str, pd.DataFrame]:
    idx = pd.date_range("2017-08-17", "2020-06-30", freq="1D", tz="UTC")
    rng = np.random.default_rng(3)
    n, up = len(idx), 800                          # rise for 800 days, then fall
    drift = np.where(np.arange(n) < up, 0.004, -0.008)
    out = {}
    for k, s in enumerate(sb.SYMBOLS):
        close = 100 * (1 + k) * np.exp(np.cumsum(drift + rng.normal(0, 0.01, n)))
        opn = np.concatenate([[close[0]], close[:-1]])
        out[s] = pd.DataFrame({"open": opn, "high": np.maximum(opn, close) * 1.005,
                               "low": np.minimum(opn, close) * 0.995, "close": close,
                               "volume": 1e6}, index=idx)
    return out


@pytest.fixture(scope="module")
def runs() -> dict[str, dict]:
    bars = synthetic()
    return {n: sb.run_system(bars, sb.VARIANTS[n]) for n in ("S1", "S2", "S3")}


def test_as_built_never_sells(runs):
    s1 = runs["S1"]
    assert s1["orders"] and all(o["side"] == "buy" for o in s1["orders"])
    assert any("cannot sell short" in k for k in s1["blocks"])
    assert s1["days"][-1]["w_BTCUSDT"] > 0.3          # still holding after the fall
    assert s1["days"][-1]["rule_BTCUSDT"] < 0.05      # while the rule is out


def test_fixed_system_follows_the_rule(runs):
    s1, s2 = runs["S1"], runs["S2"]
    assert any(o["side"] == "sell" for o in s2["orders"])
    last2 = s2["days"][-1]
    assert last2["w_BTCUSDT"] < 0.05 and last2["rule_BTCUSDT"] < 0.05   # out with the rule
    assert last2["equity"] > s1["days"][-1]["equity"]


def test_every_fill_comes_after_its_decision_and_the_kill_switch_engages(runs):
    for r in runs.values():
        assert all(o["filled_on"] > o["decided_on"] for o in r["orders"])
    assert any(e["event"] == "kill_switch_engaged" for e in runs["S1"]["events"])


def test_metrics_and_periods_are_consistent(runs):
    first = sb.START
    last = pd.Timestamp(runs["S2"]["days"][-1]["date"], tz="UTC")
    summ = sb.summarize(runs["S2"], first, last)
    full = summ["periods"]["full"]
    assert full["return"] == pytest.approx(runs["S2"]["days"][-1]["equity"] / sb.INITIAL - 1,
                                           abs=1e-4)
    assert 0 <= full["max_drawdown"] < 1 and summ["orders"] == len(runs["S2"]["orders"])
    eq = pd.Series([100.0, 110.0, 99.0, 120.0],
                   index=pd.date_range("2020-01-01", periods=4, tz="UTC"))
    m = sb.metrics(eq, eq.index[0], eq.index[-1])
    assert m["max_drawdown"] == pytest.approx(0.1) and m["return"] == pytest.approx(0.2)


def test_cut_and_perturbed_futures_do_not_change_the_past():
    bars = synthetic()
    cut = pd.Timestamp("2019-12-31", tz="UTC")
    ref = sb.run_system(bars, sb.VARIANTS["S2"])
    ok, why = sb._same_until(ref, sb.run_system(sb._cut(bars, cut), sb.VARIANTS["S2"]), cut)
    assert ok, why
    ok, why = sb._same_until(ref, sb.run_system(sb._perturb(bars, cut), sb.VARIANTS["S2"]),
                             cut)
    assert ok, why
