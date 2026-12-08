"""Strategy orchestrator worker (unified brief, section E).

Every 5 minutes it decides BUY / SELL / NO_TRADE for each instrument with
``nexus_decision.orchestrator`` and publishes the board in Redis for the dashboard:
* crypto: the configured Binance pairs;
* forex and gold: the Exness symbols with stored bars.

A decision row (``orchestrator_decisions``) is written when an instrument's decision
changes, and at least once an hour. Rows are pruned after 180 days.

Inputs:
* the market-intelligence snapshot from stored candles; higher-timeframe bars are
  cached until a new bar can have closed, so the database is not re-read every cycle;
* the economic-event blackout;
* the market switches, the kill switch (Redis or the durable audit log) and the paper
  risk state;
* the strategy modules' test results;
* their signals:
  * the crypto swing module's daily target from its forward paper test;
  * the forward observation records of modules switched to OBSERVE.

Nothing here places an order; a BUY or SELL is a proposal for the risk engine.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
from nexus_common.logging import get_logger
from nexus_common.timeutil import utcnow
from nexus_config import Settings
from nexus_decision import orchestrator as orch

log = get_logger("nexus.orchestrator")

STATUS_KEY = "nexus:orchestrator:board"
RISK_KEY = "nexus:risk:state:paper"
INTERVAL = 300
HEARTBEAT = timedelta(hours=1)
RETENTION = timedelta(days=180)
SWING = "crypto_swing_trend"
SWING_BAND = 0.20                 # the trend rule's own rebalancing band (20% of target)
TF_SECONDS = {"1h": 3600, "4h": 14_400, "1d": 86_400}


class FrameCache:
    """Stored candles per (venue, symbol, timeframe), re-read only when a newer bar can
    exist: a new period has started, or the newest stored bar is behind and 4 minutes
    have passed since the last read (bars from the Exness bridge arrive late)."""

    def __init__(self) -> None:
        self._d: dict[tuple[str, str, str], tuple[datetime, int, pd.DataFrame]] = {}

    def get(self, s: Any, venue: str, symbol: str, tf: str, limit: int,
            now: datetime) -> pd.DataFrame:
        from nexus_db import repo
        from nexus_strategies.frames import to_frame

        step = TF_SECONDS[tf]
        bucket = int(now.timestamp()) // step
        key = (venue, symbol, tf)
        hit = self._d.get(key)
        if hit is not None:
            read_at, b, df = hit
            behind = df.empty or (df.index[-1] + pd.Timedelta(seconds=2 * step)
                                  <= pd.Timestamp(now))
            if b == bucket and not (behind and now - read_at > timedelta(minutes=4)):
                return df
        try:
            pid = repo.pair_id(s, venue, symbol)
            df = to_frame(repo.load_candles(s, pid, tf, limit=limit))
        except LookupError:
            df = to_frame([])
        self._d[key] = (now, bucket, df)
        return df


def instruments(settings: Settings) -> list[tuple[str, str, str]]:
    """(market, NEXUS symbol, module symbol)."""
    from nexus_market import fx_bars

    out = [("crypto", p, p.replace("/", "")) for p in settings.trading_pairs]
    out += [("forex", s, s) for s in fx_bars.INTRADAY_SYMBOLS]
    return out


def evidence(rows: list[Any]) -> dict[str, orch.ModuleEvidence]:
    out = {}
    for r in rows:
        v = r.validation or {}
        if r.code == SWING:
            summary = (f"passed its pre-registered test (Sharpe {v.get('sharpe', 0):.2f}, "
                       f"worst drop {100 * (v.get('max_drawdown') or 0):.0f}%) and runs as "
                       "a forward paper test")
            out[r.code] = orch.ModuleEvidence(r.code, r.name, v.get("passed"), None, None,
                                              kind="portfolio", summary=summary)
        else:
            out[r.code] = orch.ModuleEvidence(r.code, r.name, v.get("passed"),
                                              v.get("mean_r"), v.get("trades"))
    return out


def swing_side(target: float, held: float) -> int:
    """The swing module's band rule: buy (+1) when its target is above what is held by
    more than the band (20% of the larger, at least 1% of the sleeve), sell (-1) when
    below, else 0."""
    if abs(target - held) > max(SWING_BAND * max(target, held), 0.01):
        return 1 if target > held else -1
    return 0


def book_weights(book: Any, lim: Any) -> dict[str, float]:
    """What the crypto paper BOOK holds per coin, as a fraction of the coin's sleeve
    (30% spot cap x equity / 2), keyed like the forward test (``BTCUSDT``)."""
    acct = book.account("crypto_paper")
    if acct is None or acct.equity <= 0:
        return {}
    sleeve = float(lim.max_spot_crypto_exposure * acct.equity / 2)
    out: dict[str, float] = {}
    for q in acct.positions:
        key = q.symbol.replace("/", "")
        out[key] = out.get(key, 0.0) + float(q.notional_usd()) / sleeve
    return out


def swing_signals(s: Any, now: datetime, held: dict[str, float]) -> dict[str, orch.Signal]:
    """The crypto swing module's stance per coin: its latest forward-test day gives the
    target; ``held`` is what the paper BOOK holds (``book_weights``), so a missed order is
    caught up on the next cycle (Phase 10 fix: it used to compare with the forward test's
    own holdings). A record older than 26 hours gives no signal."""
    from nexus_backtest.trend_paper import RUN
    from nexus_db import models
    from sqlalchemy import select

    row = s.scalar(select(models.ForwardTestEvent).where(
        models.ForwardTestEvent.run == RUN, models.ForwardTestEvent.kind == "day")
        .order_by(models.ForwardTestEvent.at.desc()).limit(1))
    if row is None:
        return {}
    close = row.at + timedelta(days=1)
    if now - close > timedelta(hours=26):
        return {}
    out = {}
    for sym, target in (row.data.get("targets") or {}).items():
        t, h = float(target), float(held.get(sym, 0.0))
        side = swing_side(t, h)
        if side:
            out[sym] = orch.Signal(SWING, side, close, None, None, None, "forward_test",
                                   f"trend rule target {t:.0%} of its sleeve vs {h:.0%} held "
                                   "by the paper book", {"target": t, "held": h})
    return out


def observer_signals(s: Any, now: datetime) -> dict[str, list[orch.Signal]]:
    """Fresh signals recorded by the forward observer (modules on OBSERVE)."""
    from nexus_db import models
    from nexus_strategies import modules as mods
    from sqlalchemy import select

    sig = models.StrategyModuleSignal
    rows = s.scalars(select(sig).where(sig.signal_time >= now - timedelta(days=2)))
    out: dict[str, list[orch.Signal]] = {}
    for r in rows:
        spec = mods.MODULES.get(r.module_code)
        if spec is None:
            continue
        close = r.signal_time + timedelta(seconds={"5m": 300, "1h": 3600, "1d": 86400}
                                          [spec.signal_tf])
        if now - close > orch.DEFAULT.fresh_signal:
            continue
        out.setdefault(r.symbol, []).append(orch.Signal(
            r.module_code, int(r.side), close, float(r.entry) if r.entry else None,
            float(r.stop), float(r.rr), "observer"))
    return out


def fingerprint(v: orch.Verdict) -> str:
    key = json.dumps([v.action, v.module, v.side, v.regime, sorted(v.blockers),
                      sorted((c["module"], c["eligible"]) for c in v.candidates),
                      (v.risk or {}).get("approved")])
    return hashlib.sha256(key.encode()).hexdigest()


def proposal_for(v: orch.Verdict, price: float | None, book: Any, lim: Any) -> Any:
    """The risk engine's view of a BUY/SELL: a bracket trade (entry at the latest price
    when the signal has none, the strategy's stop, its reward/risk) or, for the crypto
    swing module, an allocation change of its sleeve (half of the 30% spot cap per coin)."""
    from decimal import Decimal

    from nexus_risk import portfolio_book as pb

    account = "crypto_paper" if v.market == "crypto" else "exness_demo"
    side = int(v.side or 0)
    if v.module == SWING:
        # Sized from what the paper BOOK holds (not the forward test's own ledger), so a
        # filled change is not repeated: target share of the sleeve minus the holding.
        acct = book.account(account)
        equity = acct.equity if acct else Decimal(0)
        sleeve = lim.max_spot_crypto_exposure * equity / 2
        held = sum((q.notional_usd() for q in (acct.positions if acct else ())
                    if q.symbol == v.symbol), Decimal(0))
        change = Decimal(repr(v.meta.get("target", 0.0))) * sleeve - held
        return pb.Proposal(v.market, v.symbol, 1 if change > 0 else -1, v.module, account,
                           kind="allocation", notional_usd=abs(change))
    entry = v.entry_ref if v.entry_ref is not None else price
    if entry is None or v.stop is None or v.reward_risk is None:
        return pb.Proposal(v.market, v.symbol, side, v.module or "", account)
    target = entry + side * v.reward_risk * abs(entry - v.stop)
    return pb.Proposal(v.market, v.symbol, side, v.module or "", account,
                       entry=Decimal(repr(entry)), stop=Decimal(repr(v.stop)),
                       target=Decimal(repr(target)))


MIN_ALLOCATION_USD = 10      # below this an allocation change is not worth an order


def execute(s: Any, v: orch.Verdict, prop: Any, approval: Any, op: Any,
            switches: dict[str, Any], killed: bool, now: datetime) -> dict[str, Any]:
    """Turn an APPROVED proposal into a pending execution intent for the paper/demo
    broker, if the market's switch is PAPER and the operating mode places paper orders.
    Returns what happened (the intent's client ID, or why nothing was sent)."""
    from nexus_common.markets import Market, combine, effective
    from nexus_common.opmode import places_orders
    from nexus_db import models
    from nexus_execution import intents as ix
    from sqlalchemy import select

    mk = Market.CRYPTO if v.market == "crypto" else (
        Market.COMMODITIES if v.symbol.startswith(("XAU", "XAG")) else Market.FOREX)
    auto = effective(mk, switches)
    if killed:
        return {"sent": False, "why": "kill switch engaged"}
    if not places_orders(combine(op, auto), "paper"):
        return {"sent": False, "why": f"{mk.value} switch is {auto.value} and the operating "
                                      f"mode is {op.value}: paper orders need PAPER"}
    venue = "crypto_paper" if v.market == "crypto" else "exness_demo"
    if prop.kind == "allocation":
        if prop.side != v.side:
            return {"sent": False, "why": "the paper book is already at or beyond the target"}
        if (prop.notional_usd or 0) < MIN_ALLOCATION_USD:
            return {"sent": False, "why": "the paper book is already at the target allocation"}
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        done = s.scalar(select(models.ExecutionIntent.id).where(
            models.ExecutionIntent.venue == venue, models.ExecutionIntent.symbol == v.symbol,
            models.ExecutionIntent.module == v.module,
            models.ExecutionIntent.created_at >= today))
        if done is not None:
            return {"sent": False, "why": "one allocation change per coin per day (done)"}
    it = ix.create(s, venue=venue, market=v.market, symbol=v.symbol, side=prop.side,
                   kind=prop.kind, module=v.module or "", now=now,
                   quantity=approval.quantity, notional_usd=approval.notional_usd,
                   entry_ref=prop.entry, stop=prop.stop, target=prop.target,
                   note=f"{v.action} approved: " + "; ".join(v.reasons[:1]))
    if it is None:
        return {"sent": False, "why": "an order for this instrument is already active"}
    return {"sent": True, "client_id": it.client_id, "venue": venue, "status": it.status}


def step_sync(factory: Any, cache: FrameCache, settings: Settings, killed_redis: bool,
              risk: dict[str, Any] | None, spreads: dict[str, float], now: datetime,
              demo: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]],
                                                           dict[str, Any], bool]:
    """(board, portfolio-risk summary, pause): pause means the combined drawdown reached
    the limit and the kill switch must be engaged."""
    from decimal import Decimal

    from nexus_analysis.intelligence import snapshot
    from nexus_backtest.module_observer import sync_registry
    from nexus_common import opmode
    from nexus_common.markets import Market, effective
    from nexus_db import models, repo, transaction
    from nexus_news import calendar as econ
    from nexus_risk import portfolio_book as pb
    from nexus_strategies import modules as mods
    from nexus_strategies.modules.base import FX_DAY_OFFSET, resample
    from sqlalchemy import delete, func, select

    from nexus_api import portfolio_risk as pr

    cal = econ.load()
    lim = pb.Limits.from_settings(settings.risk)
    board: list[dict[str, Any]] = []
    with transaction(factory) as s:
        sync_registry(s)
        ev = evidence(list(s.scalars(select(models.StrategyModule))))
        switches = repo.market_autonomy_db_state(s)
        killed = killed_redis or repo.kill_switch_db_state(s) is not None
        book = pr.build_book(s, demo, now)
        swing = swing_signals(s, now, book_weights(book, lim))
        observed = observer_signals(s, now)
        last = {sym: at for sym, at in s.execute(
            select(models.OrchestratorDecision.symbol,
                   func.max(models.OrchestratorDecision.decided_at))
            .where(models.OrchestratorDecision.decided_at >= now - 2 * HEARTBEAT)
            .group_by(models.OrchestratorDecision.symbol)).all()}
        last_fp = {r.symbol: r.fingerprint for r in s.scalars(
            select(models.OrchestratorDecision).where(
                models.OrchestratorDecision.decided_at >= now - 2 * HEARTBEAT)
            .order_by(models.OrchestratorDecision.decided_at))}
        decided: list[tuple[orch.Verdict, dict[str, Any]]] = []
        daily: dict[str, pd.DataFrame] = {}
        for market, sym, msym in instruments(settings):
            venue = settings.signal_exchange if market == "crypto" else "exness"
            if market == "crypto":
                frames = {tf: cache.get(s, venue, sym, tf, 600, now) for tf in ("1h", "4h", "1d")}
            else:
                h1 = cache.get(s, venue, sym, "1h", 2500, now)
                frames = {"1h": h1}
                if not h1.empty:
                    frames["1d"] = resample(h1, "1D", offset=FX_DAY_OFFSET, min_bars=6)
            if frames.get("1d") is not None and not frames["1d"].empty:
                daily[sym] = frames["1d"]
            snap = snapshot(sym, market, frames, "1h", now, spread=spreads.get(sym),
                            event_risk=econ.event_risk(sym, market, now, cal))
            covering = tuple(c for c, m in mods.MODULES.items() if msym in m.symbols)
            signals = list(observed.get(msym, []))
            if msym in swing:
                signals.append(swing[msym])
            mk = Market.CRYPTO if market == "crypto" else Market.FOREX
            if sym.startswith(("XAU", "XAG")):
                mk = Market.COMMODITIES
            inp = orch.Inputs(sym, market, now, snap, snap.get("event_risk"),
                              effective(mk, switches).value, killed,
                              None if risk is None else bool(risk.get("entries_allowed")),
                              tuple(signals), ev, covering)
            v = orch.orchestrate(inp)
            decided.append((v, {k: snap.get(k) for k in (
                "price", "as_of", "session", "regime", "liquidity", "volatility")}))
        corr = pr.correlations(daily)
        checks, pause = pb.portfolio_checks(book, lim, kill_switch=killed)
        op = opmode.parse((repo.operating_mode_db_state(s) or {}).get("mode"))
        for v, snap_d in decided:
            if v.action != orch.NO_TRADE:
                prop = proposal_for(v, snap_d.get("price"), book, lim)
                approval = pb.approve(prop, book, lim, kill_switch=killed, correlations=corr)
                v.risk = approval.as_dict()
                v.reasons.append("risk engine: " + ("APPROVED" if approval.approved else
                                                    "REJECTED: " + "; ".join(approval.reasons)))
                if approval.approved:
                    v.execution = execute(s, v, prop, approval, op, switches, killed, now)
            fp = fingerprint(v)
            d = v.as_dict() | {"snapshot": snap_d}
            board.append(d)
            prev = last.get(v.symbol)
            if prev is None or last_fp.get(v.symbol) != fp or now - prev >= HEARTBEAT:
                s.add(models.OrchestratorDecision(
                    decided_at=now, market=v.market, symbol=v.symbol, action=v.action,
                    module=v.module, side=v.side,
                    entry_ref=Decimal(repr(v.entry_ref)) if v.entry_ref is not None else None,
                    stop=Decimal(repr(v.stop)) if v.stop is not None else None,
                    target=Decimal(repr(v.target)) if v.target is not None else None,
                    reward_risk=Decimal(repr(v.reward_risk)) if v.reward_risk else None,
                    expected_r=Decimal(repr(round(v.expected_r, 6)))
                    if v.expected_r is not None else None,
                    regime=v.regime, reasons=v.reasons, blockers=v.blockers,
                    candidates=v.candidates, context=json.loads(json.dumps(
                        snap_d | {"risk": v.risk, "execution": v.execution}, default=str)),
                    fingerprint=fp))
        if now.hour == 3 and now.minute < 5:
            s.execute(delete(models.OrchestratorDecision).where(
                models.OrchestratorDecision.decided_at < now - RETENTION))
    return board, pr.summary(book, lim, checks, corr), pause and not killed


async def fx_spreads(redis: Any) -> dict[str, float]:
    from nexus_backtest.module_observer import fx_spreads as spreads

    return await spreads(redis)


async def step(factory: Any, redis: Any, settings: Settings, cache: FrameCache,
               now: datetime | None = None) -> list[dict[str, Any]]:
    from nexus_db import repo, transaction
    from nexus_risk.kill_switch import KillSwitch

    from nexus_api import portfolio_risk as pr
    from nexus_api.mt5_demo import STATUS_KEY as DEMO_KEY

    now = now or utcnow()
    kill = KillSwitch(redis)
    killed = await kill.status() is not None
    raw = await redis.get(RISK_KEY)
    risk = json.loads(raw) if raw else None
    raw_demo = await redis.get(DEMO_KEY)
    demo = json.loads(raw_demo) if raw_demo else None
    spreads = await fx_spreads(redis)
    board, book, pause = await asyncio.to_thread(step_sync, factory, cache, settings, killed,
                                                 risk, spreads, now, demo)
    if pause:   # combined drawdown at the limit: pause everything (owner clears it)
        reason = (f"cross-market portfolio drawdown {float(book['drawdown'] or 0):.2%} "
                  f"reached the {float(book['limits']['drawdown_pause']):.0%} pause")
        await kill.engage(reason, actor="system:portfolio-risk")
        with transaction(factory) as s:
            repo.record_audit(s, actor="system:portfolio-risk", action="kill_switch_engaged",
                              details={"reason": reason})
    await redis.set(STATUS_KEY, json.dumps({"at": now.isoformat(), "board": board},
                                           default=str), ex=1800)
    await redis.set(pr.STATUS_KEY, pr.dumps(book), ex=1800)
    trades = [b["symbol"] for b in board if b["action"] != orch.NO_TRADE]
    if trades:
        log.info("orchestrator_proposals", symbols=trades)
    return board


async def serve(settings: Settings, stop: asyncio.Event) -> None:
    from nexus_common.redisutil import connect as connect_redis
    from nexus_db import make_engine, make_session_factory

    engine = make_engine(settings.database_url.get_secret_value(), pooled=False)
    factory = make_session_factory(engine)
    redis = connect_redis(settings.redis_url.get_secret_value(), max_connections=1)
    cache = FrameCache()
    try:
        while not stop.is_set():
            try:
                await step(factory, redis, settings, cache)
            except Exception as exc:
                log.error("orchestrator_failed", error=f"{type(exc).__name__}: {exc}"[:300])
            now = datetime.now(UTC)
            wait = INTERVAL - (now.timestamp() % INTERVAL) + 50
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
            except TimeoutError:
                pass
    finally:
        await redis.aclose()
        engine.dispose()


def main() -> None:   # pragma: no cover - process entry point
    import signal

    from nexus_common.logging import configure_logging
    from nexus_config import get_settings

    settings = get_settings()
    configure_logging(settings.log_level, json=settings.log_json)

    async def run() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await serve(settings, stop)

    asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    main()
