"""The Phase 11 paper trial: simultaneous forex and crypto paper trading, recorded once per
closed UTC day in an append-only ledger.

Pre-registration: docs/research/2026-12-08-paper-trial-preregistration.md (start, length,
what trades, the daily record, the gates). Nothing here trades. The Guardian worker calls
``step`` about every 30 minutes; each closed day is written once (``forward_test_events``,
run ``RUN``, kind ``day``) and never rewritten.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any

from nexus_common.logging import get_logger

log = get_logger("nexus.paper_trial")

RUN = "paper-trial-2026-12-09"
START = date(2026, 12, 9)
DAYS = 180
CHECKPOINTS = (90, 180)
RULE_WAIT = timedelta(hours=6)       # wait this long after midnight for the trend record
CHECK_EVERY = timedelta(minutes=30)
CATCH_UP_DAYS = 14                   # closed days rebuilt from stored data if missing
GATES = {"max_drawdown": 0.10, "tracking_error": 0.10, "completeness": 0.95,
         "rule_min_return": -0.066, "rule_max_drawdown": 0.15, "rule_max_gap_days": 3}
SYMBOLS = {"BTC/USDT": "BTCUSDT", "ETH/USDT": "ETHUSDT"}


def day_bounds(d: date) -> tuple[datetime, datetime]:
    start = datetime(d.year, d.month, d.day, tzinfo=UTC)
    return start, start + timedelta(days=1)


def trial_day(d: date) -> int:
    """1 on the first day of the trial."""
    return (d - START).days + 1


def last_day() -> date:
    return START + timedelta(days=DAYS - 1)


def _f(x: Any) -> float | None:
    return None if x is None else float(x)


# ------------------------------------------------------------------------------ record
def crypto_part(s: Any, d: date, spot_share: float) -> dict[str, Any]:
    from nexus_backtest.trend_paper import RUN as TREND_RUN
    from nexus_db import models, repo
    from sqlalchemy import func, select

    start, end = day_bounds(d)
    port = s.scalar(select(models.Portfolio).where(
        models.Portfolio.mode == "paper", models.Portfolio.name == "main")) or s.scalar(
        select(models.Portfolio).where(models.Portfolio.mode == "paper")
        .order_by(models.Portfolio.id).limit(1))
    out: dict[str, Any] = {"equity": None, "equity_start": None, "positions": [],
                           "book_weights": {}, "rule_weights": None, "rule_targets": None,
                           "fills": 0, "intents": {}}
    if port is None:
        return out
    snap = models.PerformanceSnapshot

    def equity_before(t: datetime) -> Decimal | None:
        v: Decimal | None = s.scalar(select(snap.equity).where(
            snap.portfolio_id == port.id, snap.captured_at < t)
            .order_by(snap.captured_at.desc()).limit(1))
        return v

    eq_end, eq_start = equity_before(end), equity_before(start)
    out["equity"] = None if eq_end is None else str(eq_end)
    out["equity_start"] = None if eq_start is None else str(eq_start)
    # Day-end quantity per pair: open now, minus later buys, plus later sells.
    qty: dict[int, Decimal] = {}
    for p in s.scalars(select(models.Position).where(models.Position.portfolio_id == port.id,
                                                     models.Position.status == "open")):
        qty[p.pair_id] = qty.get(p.pair_id, Decimal(0)) + p.quantity
    later = s.execute(select(models.Order.pair_id, models.Order.side,
                             func.sum(models.Trade.amount)).join(
        models.Trade, models.Trade.order_id == models.Order.id).where(
        models.Order.portfolio_id == port.id, models.Trade.executed_at >= end)
        .group_by(models.Order.pair_id, models.Order.side)).all()
    for pid, side, amount in later:
        qty[pid] = qty.get(pid, Decimal(0)) + (-amount if side == "buy" else amount)
    sleeve = spot_share * float(eq_end) / 2 if eq_end else None
    for pid, q in qty.items():
        if q <= 0:
            continue
        sym = s.scalar(select(models.TradingPair.symbol).where(models.TradingPair.id == pid))
        last = repo.load_candles(s, pid, "5m", end=end, limit=1)
        px = float(last[-1].close) if last else None
        value = float(q) * px if px is not None else None
        out["positions"].append({"symbol": sym, "quantity": str(q), "price": px,
                                 "value": value})
        if sym in SYMBOLS and sleeve and value is not None:
            out["book_weights"][SYMBOLS[sym]] = round(value / sleeve, 6)
    for k in SYMBOLS.values():
        out["book_weights"].setdefault(k, 0.0)
    rule = s.scalar(select(models.ForwardTestEvent.data).where(
        models.ForwardTestEvent.run == TREND_RUN, models.ForwardTestEvent.kind == "day",
        models.ForwardTestEvent.key == d.isoformat()))
    if rule:
        out["rule_weights"] = rule.get("weights")
        out["rule_targets"] = rule.get("targets")
        out["rule_equity"] = rule.get("equity")
    out["fills"] = int(s.scalar(select(func.count()).select_from(models.Trade).join(
        models.Order, models.Order.id == models.Trade.order_id).where(
        models.Order.portfolio_id == port.id, models.Trade.executed_at >= start,
        models.Trade.executed_at < end)) or 0)
    it = models.ExecutionIntent
    out["intents"] = {str(k): int(n) for k, n in s.execute(
        select(it.status, func.count()).where(it.venue == "crypto_paper",
                                              it.created_at >= start, it.created_at < end)
        .group_by(it.status)).all()}
    return out


def integrity_part(s: Any, d: date) -> dict[str, Any]:
    from nexus_db import models
    from sqlalchemy import func, select

    start, end = day_bounds(d)
    it = models.ExecutionIntent
    # Two orders active at once for one instrument (the database allows one; verified).
    spans: dict[tuple[str, str], list[tuple[datetime, datetime]]] = {}
    for r in s.scalars(select(it).where(it.created_at < end)):
        sent = next((datetime.fromisoformat(e["at"]) for e in r.events or []
                     if e.get("kind") == "sent"), None)
        if sent is None:
            continue
        done = next((datetime.fromisoformat(e["at"]) for e in r.events or []
                     if e.get("kind") in ("closed", "rejected", "expired")), end)
        if done >= start:
            spans.setdefault((r.venue, r.symbol), []).append((sent, done))
    duplicates = 0
    for xs in spans.values():
        xs.sort()
        duplicates += sum(1 for a, b in pairwise(xs) if b[0] < a[1])
    port_ids = list(s.scalars(select(models.Portfolio.id).where(
        models.Portfolio.mode == "paper", models.Portfolio.name == "main")))
    unapproved = int(s.scalar(select(func.count()).select_from(models.Order).where(
        models.Order.portfolio_id.in_(port_ids), models.Order.purpose == "entry",
        models.Order.created_at >= start, models.Order.created_at < end,
        ~models.Order.details.has_key("intent"))) or 0)
    unprotected = sum(1 for r in s.scalars(select(it).where(it.updated_at >= start))
                      if any(e.get("kind") == "unprotected" and start.isoformat()
                             <= e.get("at", "") < end.isoformat() for e in r.events or []))
    unknown = int(s.scalar(select(func.count()).select_from(models.Order).where(
        models.Order.mode == "paper", models.Order.status == "unknown")) or 0)
    engaged = int(s.scalar(select(func.count()).select_from(models.AuditLog).where(
        models.AuditLog.action == "kill_switch_engaged", models.AuditLog.created_at >= start,
        models.AuditLog.created_at < end)) or 0)
    last_kill = s.scalar(select(models.AuditLog.action).where(
        models.AuditLog.action.in_(("kill_switch_engaged", "kill_switch_cleared")),
        models.AuditLog.created_at < end).order_by(models.AuditLog.id.desc()).limit(1))
    sev = {str(k): int(n) for k, n in s.execute(
        select(models.SystemEvent.severity, func.count()).where(
            models.SystemEvent.component == "guardian", models.SystemEvent.created_at >= start,
            models.SystemEvent.created_at < end).group_by(models.SystemEvent.severity)).all()}
    return {"duplicate_orders": duplicates, "entries_without_approval": unapproved,
            "unprotected_positions": unprotected, "unknown_orders": unknown,
            "kill_switch_engagements": engaged,
            "kill_switch_engaged_at_end": last_kill == "kill_switch_engaged",
            "guardian_critical": sev.get("critical", 0), "guardian_warnings": sev.get("warning", 0)}


def demo_part(s: Any, d: date, history: list[dict[str, Any]],
              currency: str | None) -> dict[str, Any]:
    from nexus_db import models
    from sqlalchemy import select

    start, end = day_bounds(d)
    points = [h for h in history if datetime.fromisoformat(h["t"]) < end]
    day_points = [h for h in points if datetime.fromisoformat(h["t"]) >= start]
    kinds: dict[str, int] = {}
    for det in s.scalars(select(models.AuditLog.details).where(
            models.AuditLog.action == "mt5_demo_instructions",
            models.AuditLog.created_at >= start, models.AuditLog.created_at < end)):
        for ins in (det or {}).get("instructions") or []:
            kinds[str(ins.get("action"))] = kinds.get(str(ins.get("action")), 0) + 1
    before = [h for h in history if datetime.fromisoformat(h["t"]) < start]
    return {"equity": points[-1]["equity"] if points else None,
            "equity_start": before[-1]["equity"] if before else None,
            "balance": points[-1].get("balance") if points else None,
            "currency": currency, "synced_hours": len(day_points), "instructions": kinds}


def record_day(s: Any, d: date, history: list[dict[str, Any]], currency: str | None,
               spot_share: float, now: datetime) -> dict[str, Any]:
    crypto = crypto_part(s, d, spot_share)
    demo = demo_part(s, d, history, currency)
    combined = None
    if crypto["equity"] is not None and demo["equity"] is not None and currency == "USD":
        combined = str(Decimal(crypto["equity"]) + Decimal(str(demo["equity"])))
    return {"day": d.isoformat(), "trial_day": trial_day(d), "crypto": crypto,
            "forex_demo": demo, "integrity": integrity_part(s, d),
            "combined_equity_usd": combined, "recorded_at": now.isoformat()}


async def step(factory: Any, redis: Any, spot_share: float,
               now: datetime | None = None) -> list[str]:
    """Write every closed trial day not yet recorded (the last ``CATCH_UP_DAYS``, rebuilt
    from the stored data after a deploy or an outage); returns the days written. A day
    waits for the trend rule's own record up to ``RULE_WAIT``."""
    import asyncio

    from nexus_backtest.trend_paper import RUN as TREND_RUN
    from nexus_db import models, transaction
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from nexus_api import mt5_demo

    now = now or datetime.now(UTC)
    if now.date() <= START:
        return []
    days = [now.date() - timedelta(days=k) for k in range(CATCH_UP_DAYS, 0, -1)]
    days = [d for d in days if START <= d <= last_day()]
    raw = await redis.zrangebyscore(mt5_demo.EQUITY_KEY, 0, "+inf")
    history = [json.loads(h) for h in raw]
    status = await redis.get(mt5_demo.STATUS_KEY)
    currency = (json.loads(status) if status else {}).get("currency")

    def write() -> list[str]:
        done = []
        for d in days:
            with transaction(factory) as s:
                if s.scalar(select(models.ForwardTestEvent.id).where(
                        models.ForwardTestEvent.run == RUN,
                        models.ForwardTestEvent.kind == "day",
                        models.ForwardTestEvent.key == d.isoformat())) is not None:
                    continue
                rule = s.scalar(select(models.ForwardTestEvent.id).where(
                    models.ForwardTestEvent.run == TREND_RUN,
                    models.ForwardTestEvent.kind == "day",
                    models.ForwardTestEvent.key == d.isoformat()))
                if rule is None and now < day_bounds(d)[1] + RULE_WAIT:
                    continue
                data = record_day(s, d, history, currency, spot_share, now)
            try:
                with transaction(factory) as s:
                    s.add(models.ForwardTestEvent(run=RUN, symbol="PORTFOLIO", kind="day",
                                                  key=d.isoformat(), at=day_bounds(d)[0],
                                                  data=json.loads(json.dumps(data,
                                                                             default=str))))
                done.append(d.isoformat())
            except IntegrityError:          # written by another instance meanwhile
                pass
        return done

    written = await asyncio.to_thread(write)
    if written:
        log.info("paper_trial_recorded", days=written)
    return written


# ------------------------------------------------------------------------------ evaluation
def _max_dd(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    peak, worst = values[0], 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak)
    return worst


def evaluate(records: list[dict[str, Any]], today: date) -> dict[str, Any]:
    """The trial so far against the pre-registered gates (final only at day 180)."""
    recs = sorted(records, key=lambda r: r["day"])
    elapsed = max(0, min(DAYS, (today - START).days))       # closed days so far
    final = elapsed >= DAYS
    crypto = [float(r["crypto"]["equity"]) for r in recs if r["crypto"].get("equity")]
    start_eq = next((float(r["crypto"]["equity_start"]) for r in recs
                     if r["crypto"].get("equity_start")), crypto[0] if crypto else None)
    curve = ([start_eq] if start_eq else []) + crypto
    ret = curve[-1] / curve[0] - 1 if len(curve) >= 2 and curve[0] else None
    dd = _max_dd(curve)
    gaps = [abs(float(r["crypto"]["book_weights"].get(k, 0.0)) - float(w))
            for r in recs if r["crypto"].get("rule_weights")
            for k, w in r["crypto"]["rule_weights"].items()]
    te = sum(gaps) / len(gaps) if gaps else None
    integ = {k: sum(int(r["integrity"].get(k) or 0) for r in recs)
             for k in ("duplicate_orders", "entries_without_approval", "unprotected_positions",
                       "kill_switch_engagements", "guardian_critical")}
    unknown_days = sum(1 for r in recs if r["integrity"].get("unknown_orders"))
    fills = sum(int(r["crypto"].get("fills") or 0) for r in recs)
    rule_eq = [float(r["crypto"]["rule_equity"]) for r in recs if r["crypto"].get("rule_equity")]
    rule_gap_days = sum(1 for r in recs if not r["crypto"].get("rule_weights"))
    demo = [float(r["forex_demo"]["equity"]) for r in recs if r["forex_demo"].get("equity")]
    demo_start = next((float(r["forex_demo"]["equity_start"]) for r in recs
                       if r["forex_demo"].get("equity_start")), demo[0] if demo else None)
    demo_curve = ([demo_start] if demo_start else []) + demo
    gates = {
        "G1_net_return_positive": None if ret is None else (ret > 0 and fills > 0),
        "G2_max_drawdown_le_10pct": None if dd is None else dd <= GATES["max_drawdown"],
        "G3_tracking_le_0.10": None if te is None else te <= GATES["tracking_error"],
        "G4_integrity_zero": (integ["duplicate_orders"] == 0
                              and integ["entries_without_approval"] == 0
                              and integ["unprotected_positions"] == 0 and unknown_days == 0),
        "G5_completeness": (len(recs) / elapsed >= GATES["completeness"]) if elapsed else None,
        "G6_rule_forward_gates": None if len(rule_eq) < 2 else (
            rule_eq[-1] / rule_eq[0] - 1 >= GATES["rule_min_return"]
            and (_max_dd(rule_eq) or 0) <= GATES["rule_max_drawdown"]
            and rule_gap_days <= GATES["rule_max_gap_days"]),
    }
    decided = [v for v in gates.values() if v is not None]
    return {
        "days_elapsed": elapsed, "days_recorded": len(recs), "final": final,
        "next_checkpoint": next((c for c in CHECKPOINTS if c > elapsed), None),
        "crypto": {"return": None if ret is None else round(ret, 6),
                   "max_drawdown": None if dd is None else round(dd, 6),
                   "tracking_error": None if te is None else round(te, 6), "fills": fills,
                   "equity": crypto[-1] if crypto else None},
        "forex_demo": {"return": (round(demo_curve[-1] / demo_curve[0] - 1, 6)
                                  if len(demo_curve) >= 2 and demo_curve[0] else None),
                       "max_drawdown": None if (m := _max_dd(demo_curve)) is None
                       else round(m, 6),
                       "days_synced": sum(1 for r in recs
                                          if r["forex_demo"].get("synced_hours")),
                       "observation_only": True},
        "integrity": {**integ, "days_with_unknown_orders": unknown_days},
        "gates": gates,
        "verdict": ("PASS" if final and decided and all(decided) and len(decided) == len(gates)
                    else "FAIL" if final else "IN PROGRESS"),
        "note": ("Judged at day 180. Before that the gates show the trial so far. A pass "
                 "allows only a discussion of a small live pilot, decided by the owner "
                 "with 2FA; nothing is enabled. Forex demo results are observation only."),
    }

