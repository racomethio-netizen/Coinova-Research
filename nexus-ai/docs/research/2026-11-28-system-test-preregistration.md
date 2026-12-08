# Pre-registration: historical and out-of-sample test of the integrated system (unified brief, Phase 10)

Written 28 Nov 2026, before any run of the system harness on market data. Nothing in this
document is changed after a run; a harness bug found later is fixed, re-run and both
results are reported.

## 1. What was already tested, and what is new

* **Each strategy, alone (Phase 3; pre-registered 27 Nov).** The 5 new modules failed
  (mean R after costs between -0.130 and -0.046). Module 6, *crypto swing trend momentum*
  (the "Catching Crypto Trends" rule), passed for the second time (Sharpe 1.11). Those
  tests are not repeated: a repeat on the same data adds no information.
* **The ML filters (Phase 4; pre-registered 28 Nov)** failed (AUC 0.485 and 0.514).
* **New here: the integrated system.** The same history is replayed through the decision
  path that runs in production:
  * the forward test's daily targets;
  * the orchestrator's swing signal and its rules;
  * the cross-market risk book (`approve`, `portfolio_checks`);
  * the execution rules (`execute`: kill switch, side, minimum 10 USD, one per coin per
    UTC day);
  * the paper trader: fills, positions, the trader's risk state, the losing-streak
    protection, and the 5% drawdown kill switch.

  Only module 6 can trade: the system lets only modules that passed their test propose.
  No forex module passed, so the system places **no forex trade**, by construction. This
  is reported, not simulated.

## 2. Defects found by reading the code (before any run)

Reading the production code against the tested rule shows that the paper system, **as
built at commit ada327f**, cannot follow module 6:

1. **It never sells.**
   * `orchestrator.assess` rejects every crypto signal with side -1 as "spot crypto
     cannot sell short". The trend rule's sell signal only reduces an allocation it
     holds; it is not a short.
   * Entry blockers (the risk state, events, stale data) also block such reductions.
2. **It compares the target with the wrong holdings.**
   * `swing_signals` compares the forward test's target with the forward test's own
     weight, not with what the paper book holds.
   * One missed paper order is therefore never caught up until the rule rebalances again.
3. **It splits one allocation into several positions.**
   * Every allocation buy opens a new position row for the same coin.
   * The risk book counts rows against the 3-position limit, so after three fills every
     increase is rejected.
   * A reduction sells from one row only.

Because these were found before any result, both the system as built and the system with
these defects fixed are pre-registered here.

## 3. Variants (each run exactly once)

| Code | What |
|---|---|
| **S0** | Module 6 alone: its own unchanged harness (`crypto_trends.simulate`, 100% sleeves). The reference; it must reproduce the 23 Nov result (Sharpe 1.11). |
| **S1** | The system **as built** (commit ada327f): defects 1-3 as they are. |
| **S2** | The system with defects 1-3 fixed (the fixes to be implemented in production after this pre-registration). |
| **S2x2** | S2 with double costs. |
| **S3** | What-if, not to be implemented without the owner: S2, but allocation reductions are also allowed while the kill switch is engaged. |

**The S2 fixes, exactly:**
* **Defect 1.**
  * A crypto swing SELL is a reduction, not a short.
  * Reductions are blocked only by the market switch OFF or the kill switch, not by
    entry blockers.
* **Defect 2.** The signal compares the forward test's target with the **paper book's**
  weight: held notional divided by the coin's sleeve, which is 30% x equity / 2. The
  band is unchanged: |target - held| > max(20% x max(target, held), 1%).
* **Defect 3.**
  * An allocation buy adds to the coin's open position, so a coin is one position.
  * The 3-position limit therefore counts coins, and a reduction sells from that
    position.

Every risk limit is unchanged:
* 0.25% / 1% / 2.5% / 5% drawdown;
* 3 positions;
* 30% spot exposure;
* the streak protection (2 losses: reduced risk; 4: entries paused);
* the kill switch, which only the owner clears.

## 4. Simulation (daily, causal)

**Data**
* Binance spot daily archives, BTCUSDT and ETHUSDT: the same 266 files as on 23 Nov,
  verified against Binance's SHA-256 checksums.

**Book**
* 10,000 USD of paper equity, starting 2018-08-12 (when both coins have 360 days of
  history).
* Each coin's sleeve is 30% x equity / 2.

**Daily timing**
* On day d+1 the system sees the forward-test record of day d (closes up to d).
* It decides at the open of d+1; any order fills at d+1's open.

**Order of each day (as in production)**
1. **Swing signal** (S1: the forward test's own weight; S2: the book's weight), then the
   orchestrator.
   * Blockers: kill switch; the trader's risk state (entries allowed or not); 24-hour
     quote volume below 20 million USDT, computed from the archive's volume x close.
   * Assess (S1: side -1 rejected).
2. **`proposal_for`**: change = target x sleeve - held notional.
3. **`approve`**: the portfolio checks, then the allocation checks.
4. **`execute` rules**: kill switch; the side must match; at least 10 USD; one per coin
   per day.
5. **Fill** at d+1's open:
   * buys at open x (1 + 0.05%) and sells at open x (1 - 0.05%), with a 0.10% fee;
   * quantities floored to Binance's step (BTC 0.00001, ETH 0.0001);
   * a sell is at most what is held.
6. **Mark** at the close.
   * Peak, and day and week start equity (the week starts Monday 00:00 UTC), are
     recorded for the next day's checks.
   * The trader's drawdown check uses each held coin's daily **low** (the worst case
     within the day). If the drawdown from the all-time peak is 5% or more, the kill
     switch engages, exactly as `Trader.cycle` and the risk book do.
7. **Closed positions** feed the streak protection (`nexus_risk.streak`).

**The owner's behaviour (an assumption, fixed now)**
* The owner reviews and clears the kill switch, and resets the streak pause, **7 days**
  after it starts.
* As in production, a kill switch cleared while the drawdown is still 5% or more
  re-engages at the next check: the peak is never reset.
* Sensitivity, reported: the owner never clears.

**Not modelled, stated as limits**
* Intraday decisions after the first attempt of the day.
* The Exness demo account in the combined book. Its own built-in plans are outside the
  orchestrator, and a demo loss could also trip the combined 5% pause.
* Exchange outages.
* Cash interest.

## 5. Periods (out-of-sample views)

Each is reported for every variant:
* **Full:** 2018-08-12 to 2026-11-22.
* **First and second half.**
* **NEXUS's primary unseen period:** 2022-11-14 to 2024-11-13.
* **After the authors' sample:** 2025-04-01 to 2026-11-22. The paper's data end in March
  2025, so this is the only period unseen by everyone.

The system's own parameters (risk limits, the 30% cap, the sleeve split, the owner model)
were set by the owner's mandate or fixed here, never fitted to this data.

## 6. Metrics

* Net return, CAGR, Sharpe (daily, x sqrt(365)), max drawdown of the book.
* Orders, costs, and days blocked by: the kill switch, the risk state, the streak pause,
  and the position limit.
* **Tracking error:** the mean of |book weight - rule weight| per coin per day, as a
  fraction of the sleeve.
* Kill-switch engagements.

## 7. Look-ahead and leakage checks (deterministic; all must pass)

* **L1 (module signals):** for each of the six strategy modules, signals computed on data
  cut at 8 points are identical to those on the full data, up to each cut.
  * Data: one symbol per module, from 2023-01-01, so the warm-up is identical in both.
  * Only signals whose bar closed at least one signal-bar period before the cut are
    compared. A bar still forming at the cut exists only in the cut data; live trading
    reads closed bars only.
* **L2 (trend rule):** the targets and equity of `crypto_trends.simulate` up to a cut are
  identical with and without the later data.
* **L3 (system):** the S2 replay cut at 8 points is identical (every order and the daily
  equity) to the full replay, up to each cut.
* **L4 (future perturbation):** multiplying every price after a cut by random noise
  (seeded) changes nothing in the S2 replay up to the cut.
* **L5 (fill timing):** every simulated fill happens at an open strictly after the close
  it was decided on.

## 8. Gates (for S2, the configuration that would keep paper trading)

1. Net return > 0 over the full period.
2. Max drawdown of the book <= 10% (the hard ceiling).
3. Tracking error <= 0.10 of the sleeve (the system follows the rule it tested).
4. L1-L5 all pass.

**Reported, not gating now:** net return in the period after the authors' sample. Before
any live consideration, the brief also requires a positive forward paper record (Phase 11).

## 9. Decision rule

* **S2 passes:** the S2 fixes stay in production and crypto paper trading continues. S1
  is reported as what the system as built would have done.
* **S2 fails:** this is reported. The recommendation is to switch the crypto market to
  RESEARCH (no paper orders) until the owner decides. Nothing is re-tuned.
* **S3** is information for the owner: the kill-switch semantics change only with the
  owner's approval.
