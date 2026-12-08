"""Historical and out-of-sample test of the integrated system (unified brief, Phase 10).

Pre-registration: docs/research/2026-11-28-system-test-preregistration.md. The variants,
data, periods, costs, the owner model, the leakage checks and the gates were fixed there
before any run.

The Binance daily history is replayed day by day through the PRODUCTION decision path for
the only module allowed to trade, crypto swing trend:
* the forward test's daily record: ``crypto_trends.simulate``, unchanged, as
  ``trend_paper`` records it;
* the swing signal: the band rule of ``orchestrator_worker.swing_signals``;
* ``nexus_decision.orchestrator.orchestrate``: production code, called as is;
* ``orchestrator_worker.proposal_for`` and ``nexus_risk.portfolio_book.approve``:
  production code;
* the ``execute`` rules: kill switch, side, 10 USD minimum, one per coin per day;
* the paper trader:
  * fills at the next open with slippage and fee, and positions;
  * the risk state (``nexus_risk.state.derive``);
  * the losing-streak protection (``nexus_risk.streak``);
  * the 5% drawdown kill switch.

The defect-1 fix lives in the production orchestrator. Each run therefore records its git
commit and which rule that code applies (``code_check``).

Usage::

    python -m nexus_backtest.system_bt run --daily DIR --variants S0,S1 --out FILE
    python -m nexus_backtest.system_bt leakage --daily DIR --fx DIR --crypto-5m DIR --out FILE
    python -m nexus_backtest.system_bt report --inputs A.json B.json --out FILE --md FILE
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from nexus_backtest.crypto_trends import SimConfig, load_archive_dir, simulate

PREREG = "docs/research/2026-11-28-system-test-preregistration.md"
SYMBOLS = ("BTCUSDT", "ETHUSDT")
PAIR = {"BTCUSDT": "BTC/USDT", "ETHUSDT": "ETH/USDT"}
STEP = {"BTCUSDT": 0.00001, "ETHUSDT": 0.0001}
START = pd.Timestamp("2018-08-12", tz="UTC")
INITIAL = 10_000.0
FEE, SLIP = 0.001, 0.0005
OWNER_DAYS = 7
MIN_ORDER_USD = 10.0
SPOT_SHARE = 0.30                   # the 30% spot cap, split in two sleeves
GATES = {"max_drawdown": 0.10, "tracking_error": 0.10}


@dataclass(frozen=True)
class Variant:
    name: str
    held_from_book: bool = False          # defect 2 fixed
    one_position_per_coin: bool = False   # defect 3 fixed
    reductions_under_kill: bool = False   # S3 what-if
    cost_multiplier: float = 1.0
    owner_clears: bool = True
    # Defect 1 as built (commit ada327f): a crypto sell was refused as a short, and any
    # entry blocker blocked it too. The orchestrator has been fixed since, so S1 applies
    # that old rule here; ``as_built_check`` shows it reproduces the recorded S1 run.
    as_built_orchestrator: bool = False
    # Share of the book allowed in spot crypto (the owner's mandate, 30% today; the code's
    # ceiling is 50%). Varied only in the owner's sensitivity table, never in the gates.
    spot_share: float = 0.30


VARIANTS = {
    "S1": Variant("S1", as_built_orchestrator=True),
    "S1_never": Variant("S1_never", owner_clears=False, as_built_orchestrator=True),
    "S2": Variant("S2", True, True),
    "S2x2": Variant("S2x2", True, True, cost_multiplier=2.0),
    "S2_never": Variant("S2_never", True, True, owner_clears=False),
    "S3": Variant("S3", True, True, reductions_under_kill=True),
    # The owner's allocation table (sensitivity, not a test): S2 at other spot shares.
    "S2_40": Variant("S2_40", True, True, spot_share=0.40),
    "S2_50": Variant("S2_50", True, True, spot_share=0.50),
}


# ------------------------------------------------------------------------------ data
def verify_archive(directory: Path) -> int:
    """Every daily zip of both coins must match Binance's published SHA-256."""
    n = 0
    for sym in SYMBOLS:
        for z in sorted(directory.glob(f"{sym}-1d-*.zip")):
            ck = z.with_name(z.name + ".CHECKSUM")
            if hashlib.sha256(z.read_bytes()).hexdigest() != ck.read_text().split()[0]:
                raise ValueError(f"checksum mismatch: {z.name}")
            n += 1
    return n


def load_bars(directory: Path) -> dict[str, pd.DataFrame]:
    return {s: load_archive_dir(directory, s) for s in SYMBOLS}


def git_commit() -> str | None:
    """The checked-out commit, read from ``.git`` (no subprocess)."""
    for d in Path(__file__).resolve().parents:
        git = d / ".git"
        if not git.is_dir():
            continue
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head[:7]
        ref = head[5:]
        f = git / ref
        if f.exists():
            return f.read_text().strip()[:7]
        packed = git / "packed-refs"
        if packed.exists():
            for line in packed.read_text().splitlines():
                if line.endswith(" " + ref):
                    return line.split()[0][:7]
        return None
    return None


# ------------------------------------------------------------------------------ rules
def band_signal(target: float, held: float) -> int:
    """The swing module's band rule (``orchestrator_worker.swing_signals``): buy when the
    target is above what is held by more than the band, sell when below, else 0. Uses the
    production helper when the code has one (S2), else the same rule copied here."""
    from nexus_api import orchestrator_worker as ow

    helper = getattr(ow, "swing_side", None)
    if helper is not None:
        return int(helper(target, held))
    if abs(target - held) > max(ow.SWING_BAND * max(target, held), 0.01):
        return 1 if target > held else -1
    return 0


def code_check() -> dict[str, Any]:
    """Which rules the production code this run uses applies."""
    from nexus_decision import orchestrator as orch

    now = datetime(2026, 1, 1, tzinfo=UTC)
    ev = orch.ModuleEvidence("crypto_swing_trend", "Crypto swing trend momentum", True, None,
                             None, kind="portfolio", summary="passed")
    sell = orch.Signal("crypto_swing_trend", -1, now, None, None, None, "forward_test",
                       meta={"target": 0.0, "held": 0.5})
    v = orch.orchestrate(orch.Inputs("BTC/USDT", "crypto", now, {"as_of": now.isoformat()},
                                     None, "PAPER", False, False, (sell,),
                                     {"crypto_swing_trend": ev}, ("crypto_swing_trend",)))
    from nexus_api import orchestrator_worker as ow

    helper = ("production swing_side" if hasattr(ow, "swing_side")
              else "harness copy of the band rule (production has no pure helper yet)")
    return {"swing_sell_with_entries_blocked": v.action, "swing_signal": helper,
            "commit": git_commit()}


# ------------------------------------------------------------------------------ system
@dataclass
class Row:
    qty: float
    cost: float              # cost basis incl. buy fees (quote)
    realized: float = 0.0


@dataclass
class Sim:
    cash: float = INITIAL
    rows: dict[str, list[Row]] = field(default_factory=lambda: {s: [] for s in SYMBOLS})

    def qty(self, sym: str) -> float:
        return sum(r.qty for r in self.rows[sym])

    def equity(self, px: dict[str, float]) -> float:
        return self.cash + sum(self.qty(s) * px[s] for s in SYMBOLS)


def _floor(x: float, step: float) -> float:
    return math.floor(x / step + 1e-9) * step


def run_system(bars: dict[str, pd.DataFrame], var: Variant) -> dict[str, Any]:
    """The integrated system on ``bars`` (closed daily candles). Deterministic."""
    from nexus_api import orchestrator_worker as ow
    from nexus_config.settings import RiskSettings
    from nexus_decision import orchestrator as orch
    from nexus_risk import portfolio_book as pb
    from nexus_risk.state import RiskInputs, derive, entries_allowed
    from nexus_risk.streak import StreakState, record_trade, risk_multiplier

    rs = RiskSettings(max_portfolio_exposure=Decimal(repr(var.spot_share)))
    lim = pb.Limits.from_settings(rs)
    fw = simulate(bars, SimConfig(), start=START, initial=INITIAL)      # the forward test
    targets, fw_w = fw.extra["targets"], fw.weights
    days = fw.equity.index
    o = {s: bars[s]["open"].reindex(days) for s in SYMBOLS}
    c = {s: bars[s]["close"].reindex(days) for s in SYMBOLS}
    lo_ = {s: bars[s]["low"].reindex(days) for s in SYMBOLS}
    qv = {s: (bars[s]["volume"] * bars[s]["close"]).reindex(days) for s in SYMBOLS}
    fee, slip = FEE * var.cost_multiplier, SLIP * var.cost_multiplier
    ev = orch.ModuleEvidence(ow.SWING, "Crypto swing trend momentum", True, None, None,
                             kind="portfolio", summary="passed its pre-registered test")
    sim = Sim()
    peak = INITIAL
    week0 = INITIAL
    kill = False
    kill_at: pd.Timestamp | None = None
    streak = StreakState()
    paused_at: pd.Timestamp | None = None
    out_days: list[dict[str, Any]] = []
    orders: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    blocks: Counter[str] = Counter()
    costs = 0.0

    def engage(day: pd.Timestamp, why: str) -> None:
        nonlocal kill, kill_at
        kill, kill_at = True, day
        events.append({"date": str(day.date()), "event": "kill_switch_engaged", "why": why})

    for i, day in enumerate(days):
        px_open = {s: float(o[s].iloc[i]) for s in SYMBOLS}
        if i > 0:
            prev = days[i - 1]
            # Owner: clears the kill switch / resets the streak after OWNER_DAYS.
            if kill and var.owner_clears and kill_at is not None and \
                    day >= kill_at + pd.Timedelta(days=OWNER_DAYS):
                kill = False
                events.append({"date": str(day.date()), "event": "owner_cleared_kill_switch"})
            if streak.paused and var.owner_clears and paused_at is not None and \
                    day >= paused_at + pd.Timedelta(days=OWNER_DAYS):
                streak, paused_at = StreakState(), None
                events.append({"date": str(day.date()), "event": "owner_reset_streak"})
            eq_now = sim.equity(px_open)
            if day.weekday() == 0:
                week0 = eq_now
            peak = max(peak, eq_now)
            dd = (peak - eq_now) / peak if peak > 0 else 0.0
            if dd >= float(rs.max_drawdown) and not kill:
                engage(day, f"trader: drawdown {dd:.2%} at the open")
            weekly = (week0 - eq_now) / week0 if week0 > 0 else 0.0
            status = derive(RiskInputs(
                kill_switch=kill, drawdown_shutdown=dd >= float(rs.max_drawdown),
                daily_loss_hit=False, weekly_loss_hit=weekly >= float(rs.weekly_loss_limit),
                loss_warning=(weekly >= 0.8 * float(rs.weekly_loss_limit)
                              or dd >= 0.8 * float(rs.max_drawdown)),
                streak_multiplier=risk_multiplier(streak), unknown_orders=0,
                positions_unmarkable=False, market_data_stale=False,
                reconciliation="not_applicable"))
            allowed = entries_allowed(status.state)
            now = day.to_pydatetime() + timedelta(minutes=5)
            positions = tuple(
                pb.Position("crypto_paper", "crypto", PAIR[s], 1, Decimal(repr(r.qty)),
                            Decimal(repr(r.cost / r.qty)), None, Decimal(repr(px_open[s])))
                for s in SYMBOLS for r in sim.rows[s] if r.qty > 0)
            book = pb.Book((pb.Account("crypto_paper", "crypto", Decimal(repr(eq_now)),
                                       Decimal(repr(eq_now)), Decimal(repr(week0)),
                                       Decimal(repr(peak)), positions, True, "simulated"),),
                           now)
            sleeve = var.spot_share * eq_now / len(SYMBOLS)
            pause = False
            todo: list[tuple[str, int, float]] = []
            for s in SYMBOLS:
                t = float(targets.loc[prev, s]) if not np.isnan(targets.loc[prev, s]) else 0.0
                held = (sim.qty(s) * px_open[s] / sleeve if sleeve > 0 else 0.0) \
                    if var.held_from_book else float(fw_w.loc[prev, s])
                side = band_signal(t, held)
                if side == 0:
                    continue
                reduction = side < 0
                kill_for_orch = kill and not (var.reductions_under_kill and reduction)
                sig = orch.Signal(ow.SWING, side, day.to_pydatetime(), None, None, None,
                                  "forward_test", meta={"target": t, "held": held})
                snap = {"as_of": now.isoformat(), "session": "open",
                        "liquidity": {"quote_volume_24h": float(qv[s].loc[prev])}}
                inputs = orch.Inputs(PAIR[s], "crypto", now, snap, None, "PAPER",
                                     kill_for_orch, allowed, (sig,), {ow.SWING: ev},
                                     (ow.SWING,))
                if var.as_built_orchestrator and side < 0:
                    old_why = orch.blockers(inputs) or ["spot crypto cannot sell short"]
                    blocks[f"orchestrator: {'; '.join(old_why)}"[:120]] += 1
                    continue
                v = orch.orchestrate(inputs)
                if v.action == orch.NO_TRADE:
                    why = "; ".join(v.blockers) or "; ".join(
                        w for cnd in v.candidates for w in cnd["why_not"])
                    blocks[f"orchestrator: {why}"[:120]] += 1
                    continue
                prop = ow.proposal_for(v, px_open[s], book, lim)
                appr = pb.approve(prop, book, lim, kill_switch=kill_for_orch)
                pause = pause or appr.pause
                if not appr.approved:
                    failed = [ck.name for ck in appr.checks if not ck.passed]
                    blocks[f"risk book: {', '.join(failed)}"] += 1
                    continue
                notional = float(prop.notional_usd or 0)
                if kill and not (var.reductions_under_kill and prop.side < 0):
                    blocks["execute: kill switch engaged"] += 1
                elif prop.side != v.side:
                    blocks["execute: the book is already at or beyond the target"] += 1
                elif notional < MIN_ORDER_USD:
                    blocks["execute: below 10 USD"] += 1
                else:
                    todo.append((s, prop.side, notional))
            if pause and not kill:
                engage(day, "risk book: drawdown pause")
            for s, side, notional in todo:          # the trader fills at the open
                if side > 0:
                    px = px_open[s] * (1 + slip)
                    qty = _floor(notional / px, STEP[s])
                    if qty * px * (1 + fee) > sim.cash:
                        qty = _floor(sim.cash / (px * (1 + fee)), STEP[s])
                    if qty <= 0:
                        continue
                    spent = qty * px * (1 + fee)
                    sim.cash -= spent
                    costs += qty * px * (fee + slip / (1 + slip))
                    if var.one_position_per_coin and sim.rows[s] and sim.rows[s][0].qty > 0:
                        sim.rows[s][0].qty += qty
                        sim.rows[s][0].cost += spent
                    else:
                        sim.rows[s].append(Row(qty, spent))
                else:
                    open_rows = [r for r in sim.rows[s] if r.qty > 0]
                    if not open_rows:
                        continue
                    row = open_rows[0]                       # one row per sell (as built)
                    px = px_open[s] * (1 - slip)
                    qty = min(row.qty, _floor(notional / px, STEP[s]))
                    if qty <= 0:
                        continue
                    proceeds = qty * px * (1 - fee)
                    released = row.cost * qty / row.qty
                    row.realized += proceeds - released
                    row.cost -= released
                    row.qty = round(row.qty - qty, 10)
                    sim.cash += proceeds
                    costs += qty * px * fee + qty * px_open[s] * slip
                    if row.qty <= 1e-12:
                        row.qty, row.cost = 0.0, 0.0
                        was = streak.paused
                        streak = record_trade(streak, won=row.realized > 0)
                        if streak.paused and not was:
                            paused_at = day
                            events.append({"date": str(day.date()),
                                           "event": "streak_pause", "losses": streak.losses})
                        sim.rows[s] = [r for r in sim.rows[s] if r.qty > 0]
                orders.append({"decided_on": str(prev.date()), "filled_on": str(day.date()),
                               "symbol": s, "side": "buy" if side > 0 else "sell",
                               "notional": round(notional, 2)})
            if kill:
                blocks["days with the kill switch engaged"] += 1
            if not allowed:
                blocks["days the risk state blocked entries"] += 1
            if streak.paused:
                blocks["days the losing streak paused entries"] += 1
        # Mark at the close; the intraday low checks the drawdown (worst case).
        px_close = {s: float(c[s].iloc[i]) for s in SYMBOLS}
        px_low = {s: float(lo_[s].iloc[i]) for s in SYMBOLS}
        eq_close, eq_low = sim.equity(px_close), sim.equity(px_low)
        if peak > 0 and (peak - eq_low) / peak >= float(rs.max_drawdown) and not kill:
            engage(day, f"trader: drawdown {(peak - eq_low) / peak:.2%} at the day's low")
        peak = max(peak, eq_close)
        sleeve_c = var.spot_share * eq_close / len(SYMBOLS)
        out_days.append({"date": str(day.date()), "equity": eq_close, "kill": kill,
                         **{f"w_{s}": sim.qty(s) * px_close[s] / sleeve_c if sleeve_c > 0
                            else 0.0 for s in SYMBOLS},
                         **{f"rule_{s}": float(fw_w.loc[day, s]) for s in SYMBOLS}})
    return {"days": out_days, "orders": orders, "events": events, "blocks": dict(blocks),
            "costs": costs, "forward_equity": [float(x) for x in fw.equity]}


# ------------------------------------------------------------------------------ metrics
def periods(first: pd.Timestamp, last: pd.Timestamp) -> dict[str, tuple[pd.Timestamp,
                                                                     pd.Timestamp]]:
    mid = first + (last - first) / 2
    mid = pd.Timestamp(mid.date(), tz="UTC")
    return {"full": (first, last), "first_half": (first, mid - pd.Timedelta(days=1)),
            "second_half": (mid, last),
            "nexus_unseen": (pd.Timestamp("2022-11-14", tz="UTC"),
                             pd.Timestamp("2024-11-13", tz="UTC")),
            "after_authors": (pd.Timestamp("2025-04-01", tz="UTC"), last)}


def metrics(eq: pd.Series, a: pd.Timestamp, b: pd.Timestamp) -> dict[str, Any]:
    before = eq[eq.index < a]
    seg = eq[(eq.index >= a) & (eq.index <= b)]
    if seg.empty:
        return {}
    # The period starts from the last value before it, or from its own first value.
    vals = seg.to_numpy(float) if before.empty else \
        np.concatenate([[float(before.iloc[-1])], seg.to_numpy(float)])
    base = float(vals[0])
    rets = vals[1:] / vals[:-1] - 1
    ret = vals[-1] / base - 1
    days = (seg.index[-1] - seg.index[0]).days + 1
    peak = np.maximum.accumulate(vals)
    sd = float(np.std(rets, ddof=1)) if len(rets) > 1 else 0.0
    return {"from": str(seg.index[0].date()), "to": str(seg.index[-1].date()),
            "return": round(float(ret), 4),
            "cagr": round(float((1 + ret) ** (365 / days) - 1), 4) if days > 0 else None,
            "sharpe": round(float(np.mean(rets) / sd * math.sqrt(365)), 2) if sd > 0 else None,
            "max_drawdown": round(float(np.max(1 - vals / peak)), 4)}


def summarize(res: dict[str, Any], first: pd.Timestamp, last: pd.Timestamp) -> dict[str, Any]:
    df = pd.DataFrame(res["days"])
    df.index = pd.DatetimeIndex(pd.to_datetime(df["date"], utc=True))
    eq = df["equity"]
    out: dict[str, Any] = {}
    for name, (a, b) in periods(first, last).items():
        m = metrics(eq, a, b)
        seg = df[(df.index >= a) & (df.index <= b)]
        te = float(np.mean([abs(seg[f"w_{s}"] - seg[f"rule_{s}"]).mean() for s in SYMBOLS]))
        n = sum(1 for x in res["orders"] if a <= pd.Timestamp(x["filled_on"], tz="UTC") <= b)
        m.update({"tracking_error": round(te, 4), "orders": n,
                  "kill_days": int(seg["kill"].sum())})
        out[name] = m
    ev = Counter(e["event"] for e in res["events"])
    return {"periods": out, "events": dict(ev), "first_events": res["events"][:12],
            "blocks": dict(sorted(res["blocks"].items(), key=lambda kv: -kv[1])),
            "costs_usd": round(res["costs"], 2), "orders": len(res["orders"]),
            "final_equity": round(float(eq.iloc[-1]), 2),
            "time_in_market": {s: round(float((df[f"w_{s}"] > 0.001).mean()), 3)
                               for s in SYMBOLS}}


def module_alone(bars: dict[str, pd.DataFrame], first: pd.Timestamp,
                 last: pd.Timestamp) -> dict[str, Any]:
    """S0: module 6 on its own harness (100% sleeves), as tested on 23 Nov."""
    res = simulate(bars, SimConfig(), start=START, initial=INITIAL)
    return {"periods": {n: metrics(res.equity, a, b) for n, (a, b) in
                        periods(first, last).items()},
            "orders": res.trades, "costs_usd": round(res.costs, 2),
            "final_equity": round(float(res.equity.iloc[-1]), 2)}


def run(daily: Path, names: list[str]) -> dict[str, Any]:
    files = verify_archive(daily)
    bars = load_bars(daily)
    first = START
    last = min(b.index[-1] for b in bars.values())
    out: dict[str, Any] = {"run_at": datetime.now(UTC).isoformat(), "preregistration": PREREG,
                           "code_check": code_check(),
                           "data": {"files_verified": files, "first_day": str(first.date()),
                                    "last_day": str(last.date())},
                           "variants": {}}
    for n in names:
        if n == "S0":
            out["variants"]["S0"] = module_alone(bars, first, last)
            continue
        res = run_system(bars, VARIANTS[n])
        out["variants"][n] = summarize(res, first, last)
        out["variants"][n]["l5_fills_after_decision"] = all(
            x["filled_on"] > x["decided_on"] for x in res["orders"])
    return out


# ------------------------------------------------------------------------------ leakage
CUTS_DAILY = [pd.Timestamp(d, tz="UTC") for d in (
    "2019-06-30", "2020-03-12", "2021-01-15", "2021-11-10", "2022-06-18", "2023-09-01",
    "2024-08-05", "2025-10-10")]


def _cut(bars: dict[str, pd.DataFrame], cut: pd.Timestamp) -> dict[str, pd.DataFrame]:
    return {s: b[b.index <= cut] for s, b in bars.items()}


def _perturb(bars: dict[str, pd.DataFrame], cut: pd.Timestamp,
             seed: int = 7) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    out = {}
    for s, b in bars.items():
        b = b.copy()
        after = b.index > cut
        f = np.exp(rng.normal(0, 0.05, int(after.sum())))
        for col in ("open", "high", "low", "close"):
            b.loc[after, col] = b.loc[after, col].to_numpy() * f
        out[s] = b
    return out


def _same_until(a: dict[str, Any], b: dict[str, Any], cut: pd.Timestamp) -> tuple[bool, str]:
    end = str(cut.date())
    da = [(d["date"], round(d["equity"], 6)) for d in a["days"] if d["date"] <= end]
    db = [(d["date"], round(d["equity"], 6)) for d in b["days"] if d["date"] <= end]
    oa = [x for x in a["orders"] if x["filled_on"] <= end]
    ob = [x for x in b["orders"] if x["filled_on"] <= end]
    if da != db:
        diff = next((x, y) for x, y in zip(da, db, strict=False) if x != y) \
            if len(da) == len(db) else (len(da), len(db))
        return False, f"equity differs: {diff}"
    if oa != ob:
        return False, f"orders differ ({len(oa)} vs {len(ob)})"
    return True, f"{len(da)} days and {len(oa)} orders identical"


def leakage(daily: Path, fx_dir: Path, crypto_5m: Path) -> dict[str, Any]:
    from nexus_strategies import modules as mods

    from nexus_backtest.modules_bt import load_crypto, load_fx

    bars = load_bars(daily)
    out: dict[str, Any] = {"run_at": datetime.now(UTC).isoformat(), "code_check": code_check()}
    # L1: every module with a signal function, one symbol each, from 2023-01-01.
    l1: dict[str, Any] = {}
    cuts = pd.date_range("2024-03-01", "2026-09-01", periods=8, tz="UTC").floor("1D")
    fx_m5 = load_fx(fx_dir, "EURUSD")[0]
    fx_m5 = fx_m5[fx_m5.index >= pd.Timestamp("2023-01-01", tz="UTC")]
    cr_m5 = load_crypto(crypto_5m, "BTCUSDT", "2023-01", "2026-10")[0]
    for code, spec in mods.MODULES.items():
        if spec.signals is None:
            continue
        m5 = fx_m5 if spec.market == "forex" else cr_m5
        build = mods.fx_frames if spec.market == "forex" else mods.crypto_frames
        period = pd.Timedelta(seconds={"5m": 300, "1h": 3600, "1d": 86400}[spec.signal_tf])
        full = spec.signals(build(m5), spec.config)
        rows = []
        for cut in cuts:
            part = spec.signals(build(m5[m5.index < cut]), spec.config)
            limit = cut - 2 * period                  # bar closed >= 1 period before the cut
            a, b = full[full.index <= limit], part[part.index <= limit]
            same = len(a) == len(b) and a.index.equals(b.index) and \
                list(a.columns) == list(b.columns) and \
                a.select_dtypes(exclude="number").equals(b.select_dtypes(exclude="number")) \
                and np.allclose(a.select_dtypes("number").to_numpy(float),
                                b.select_dtypes("number").to_numpy(float), rtol=0, atol=1e-12,
                                equal_nan=True)
            rows.append({"cut": str(cut.date()), "signals_compared": len(a), "identical": same})
        l1[code] = {"symbol": "EURUSD" if spec.market == "forex" else "BTCUSDT",
                    "cuts": rows, "pass": all(r["identical"] for r in rows)}
    out["L1"] = {"modules": l1, "pass": all(v["pass"] for v in l1.values())}
    # L2: the trend rule.
    full = simulate(bars, SimConfig(), start=START, initial=INITIAL)
    l2 = []
    for cut in CUTS_DAILY:
        part = simulate(_cut(bars, cut), SimConfig(), start=START, initial=INITIAL)
        n = len(part.equity)
        same = np.allclose(part.equity.to_numpy(), full.equity.iloc[:n].to_numpy(), rtol=0,
                           atol=1e-9) and np.allclose(
            part.extra["targets"].to_numpy(float), full.extra["targets"].iloc[:n].to_numpy(float),
            rtol=0, atol=1e-12, equal_nan=True)
        l2.append({"cut": str(cut.date()), "days": n, "identical": bool(same)})
    out["L2"] = {"cuts": l2, "pass": all(r["identical"] for r in l2)}
    # L3 and L4: the S2 system.
    s2 = VARIANTS["S2"]
    ref = run_system(bars, s2)
    l3, l4 = [], []
    for cut in CUTS_DAILY:
        ok, why = _same_until(ref, run_system(_cut(bars, cut), s2), cut)
        l3.append({"cut": str(cut.date()), "identical": ok, "detail": why})
        ok, why = _same_until(ref, run_system(_perturb(bars, cut), s2), cut)
        l4.append({"cut": str(cut.date()), "identical": ok, "detail": why})
    out["L3"] = {"cuts": l3, "pass": all(r["identical"] for r in l3)}
    out["L4"] = {"cuts": l4, "pass": all(r["identical"] for r in l4)}
    out["L5"] = {"orders": len(ref["orders"]), "pass": all(
        x["filled_on"] > x["decided_on"] for x in ref["orders"])}
    return out


# ------------------------------------------------------------------------------ report
def gates(s2: dict[str, Any], leak: dict[str, Any] | None) -> dict[str, bool | None]:
    full = s2["periods"]["full"]
    return {"net_return_positive": full["return"] > 0,
            "max_drawdown_le_10pct": full["max_drawdown"] <= GATES["max_drawdown"],
            "tracking_error_le_0.10": full["tracking_error"] <= GATES["tracking_error"],
            "leakage_checks_pass": None if leak is None else all(
                leak[k]["pass"] for k in ("L1", "L2", "L3", "L4", "L5"))}


def _p(x: Any) -> str:
    return "—" if x is None else f"{100 * x:+.1f}%"


def render(rep: dict[str, Any]) -> str:
    v = rep["variants"]
    lines = ["| Variant | Period | Return | CAGR | Sharpe | Max DD | Tracking error | Orders |"
             " Kill-switch days |", "|---|---|---|---|---|---|---|---|---|"]
    for name, r in v.items():
        for p, m in r["periods"].items():
            if not m:
                continue
            lines.append(f"| {name} | {p} ({m['from']} to {m['to']}) | {_p(m['return'])} | "
                         f"{_p(m['cagr'])} | {m['sharpe'] if m['sharpe'] is not None else '—'} | "
                         f"{100 * m['max_drawdown']:.1f}% | "
                         f"{m.get('tracking_error', '—')} | {m.get('orders', '—')} | "
                         f"{m.get('kill_days', '—')} |")
    return "\n".join(lines)


def report(inputs: list[Path], out: Path, md: Path | None) -> dict[str, Any]:
    merged: dict[str, Any] = {"preregistration": PREREG, "runs": [], "variants": {}}
    leak = None
    for p in inputs:
        d = json.loads(p.read_text())
        if "L1" in d:
            leak = d
            continue
        merged["runs"].append({k: d[k] for k in ("run_at", "code_check", "data")})
        for name, r in d["variants"].items():
            merged["variants"][name] = {**r, "code_check": d["code_check"]}
    merged["leakage"] = leak
    if "S2" in merged["variants"]:
        merged["gates_S2"] = gates(merged["variants"]["S2"], leak)
        merged["decision"] = "PASS" if all(merged["gates_S2"].values()) else "FAIL"
    out.write_text(json.dumps(merged, indent=2, default=str))
    if md is not None:
        md.write_text(render(merged) + "\n")
    return merged


def main() -> None:   # pragma: no cover - command line
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--daily", type=Path, required=True)
    r.add_argument("--variants", required=True)
    r.add_argument("--out", type=Path, required=True)
    lk = sub.add_parser("leakage")
    lk.add_argument("--daily", type=Path, required=True)
    lk.add_argument("--fx", type=Path, required=True)
    lk.add_argument("--crypto-5m", type=Path, required=True)
    lk.add_argument("--out", type=Path, required=True)
    rp = sub.add_parser("report")
    rp.add_argument("--inputs", type=Path, nargs="+", required=True)
    rp.add_argument("--out", type=Path, required=True)
    rp.add_argument("--md", type=Path)
    a = ap.parse_args()
    if a.cmd == "run":
        res = run(a.daily, a.variants.split(","))
        a.out.write_text(json.dumps(res, indent=2, default=str))
        print(render(res))
    elif a.cmd == "leakage":
        res = leakage(a.daily, a.fx, a.crypto_5m)
        a.out.write_text(json.dumps(res, indent=2, default=str))
        print({k: res[k]["pass"] for k in ("L1", "L2", "L3", "L4", "L5")})
    else:
        rep = report(a.inputs, a.out, a.md)
        print(rep.get("gates_S2"), rep.get("decision"))


if __name__ == "__main__":   # pragma: no cover
    main()
