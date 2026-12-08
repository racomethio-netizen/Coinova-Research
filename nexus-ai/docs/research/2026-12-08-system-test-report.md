# Report: historical and out-of-sample test of the integrated system (unified brief, Phase 10)

Pre-registration: `2026-11-28-system-test-preregistration.md`, committed (018d482) before
any run. Every variant was run once.

Full output:
* `research/backtesting/nexus_backtest/results/system_test_2026-12.json`;
* the as-built run alone (`..._as_built.json`, recorded before any fix);
* the leakage checks (`..._leakage.json`).

## Decision: PASS for S2 (the system with the three defects fixed)

| Gate (S2, full period) | Result | Required |
|---|---|---|
| Net return | **+41.6%** | > 0 |
| Max drawdown of the book | **5.2%** | <= 10% |
| Tracking error vs the tested rule | **0.0125** of a sleeve | <= 0.10 |
| Leakage checks L1-L5 | **all pass** | all pass |

Per the decision rule:
* the S2 fixes stay in production;
* crypto paper trading may continue, once deployed and with the crypto switch at PAPER.

This is a paper-trading decision only. Live trading is not on the table.

## Data and runs

* **Data.** Binance spot daily archives, BTCUSDT and ETHUSDT. All 266 files were checked
  against Binance's SHA-256. Evaluation from 2018-08-12 to 2026-11-22.
* **Costs.** 0.10% fee and 0.05% slippage per side; double in S2x2.
* **Book.** 10,000 USD of paper equity. Crypto is capped at 30% of the book (15% per coin
  sleeve), so at least 70% of the book is always cash.
* **Code versions.**
  * S0 and S1: commit 6f6b952 (as built, before any fix).
  * The rest: commit c780da0 (with the fixes). On that commit, S1 applies the old sell
    rule, and a re-run reproduced the recorded S1 exactly (every day, order and count).

## Results

| Variant | Period | Return | CAGR | Sharpe | Max DD | Tracking error | Orders | Kill-switch days |
|---|---|---|---|---|---|---|---|---|
| S0 module alone (100% sleeves) | full | +197.3% | +14.1% | 1.11 | 15.6% | — | 1,817 | — |
| S0 | NEXUS unseen (2022-11 to 2024-11) | +44.3% | +20.1% | 1.35 | 11.3% | — | — | — |
| S0 | after the authors' sample (2025-04 to 2026-11) | +0.2% | +0.1% | 0.06 | 14.9% | — | — | — |
| **S1 system as built** | full | +12.8% | +1.5% | 0.26 | 13.5% | 0.233 | **3** | **1,356** |
| S1 | after the authors' sample | -3.7% | -2.2% | -0.25 | 13.5% | 0.428 | 0 | 411 |
| **S2 system, fixed** | full | **+41.6%** | +4.3% | **1.13** | **5.2%** | **0.0125** | 1,201 | 84 |
| S2 | first half | +27.1% | +6.0% | 1.51 | 4.3% | 0.008 | 625 | 0 |
| S2 | second half | +11.4% | +2.6% | 0.73 | 4.5% | 0.017 | 576 | 84 |
| S2 | NEXUS unseen | +12.3% | +6.0% | 1.38 | 3.4% | 0.021 | 241 | 78 |
| S2 | after the authors' sample | **+0.8%** | +0.5% | **0.19** | 4.5% | 0.010 | 276 | 0 |
| S2x2 double costs | full | +39.8% | +4.1% | 1.09 | 5.7% | 0.013 | 1,187 | 98 |
| S2x2 | after the authors' sample | +0.3% | +0.2% | 0.08 | 4.8% | 0.010 | 276 | 0 |
| S2, owner never clears | full | -0.3% | -0.0% | -0.26 | 0.4% | 0.162 | 15 | 0 |
| S3 what-if: sells allowed under the kill switch | full | +26.1% | +2.8% | 1.03 | 5.1% | 0.105 | 664 | 1,445 |

## What the test found

1. **The system as built could not run the strategy that passed.** In S1 it:
   * bought three times in 2018;
   * had every later sell refused as a "short" (299 times);
   * had every increase refused by the 3-position limit (136 times).

   It became a frozen 30% buy-and-hold. After the May 2021 crash the kill switch engaged
   194 times; it re-engaged each time the owner cleared it, because the drawdown from the
   never-reset peak stayed above 5%. That cost 1,356 days with trading stopped.
2. **With the three fixes (S2), the system follows the rule closely.**
   * Tracking error is 1.25% of a sleeve.
   * Its Sharpe (1.13) matches the strategy's own (1.11).
   * Its drawdown is about a third, because at most 30% of the book is invested.
   * Double costs barely change it (Sharpe 1.09).
3. **The returns are small, because most of the book is cash.** About 4% a year
   historically: the 30% spot cap, the owner's mandate, puts at most 30% of the book in
   crypto and the rest earns nothing. This is a low-risk paper book, not a growth engine.
4. **Since the authors' sample ended (April 2025), the strategy has been flat.**
   * The module alone: +0.2%.
   * The system: +0.8%, with a Sharpe of 0.19.

   This 20-month period is the only data nobody had seen. The edge measured earlier has not
   shown up in it. It is consistent with a strategy that loses little in a flat market, but
   it is not evidence of a working edge now.
5. **The losing-streak protection depends on you.**
   * The trader pauses entries after 4 losing exits in a row, until the owner resets it.
   * A trend rule exits at small losses often (that is part of its tested result), so this
     fired 32 times in 8 years, about 4 times a year.
   * With a reset 7 days later, the system tracked the rule. Without resets (S2, owner never
     clears), it stopped in September 2018 and stayed in cash: -0.3%.
6. **Selling while the kill switch is engaged would be worse (S3).**
   * It sells into the drop, then stays in cash.
   * In cash, the drawdown from the peak can never recover, so the switch re-engages every
     week: 1,445 days stopped, and +26% instead of +42%.
   * The current behaviour (positions kept, new orders blocked) is better for this strategy.
     **No change is recommended.**
7. **No forex trade is possible.** No forex module passed its test, so the system places no
   forex orders, by construction.

## Look-ahead and leakage checks (all pass)

| Check | What | Result |
|---|---|---|
| L1 | All 5 signal modules, 8 cuts each (EURUSD M5 and BTCUSDT 5m from 2023) | identical up to every cut (up to 1,133 signals compared per cut) |
| L2 | Trend rule: targets and equity, 8 cuts | identical |
| L3 | S2 system cut at 8 points | identical days and orders (up to 2,617 days and 996 orders) |
| L4 | S2 with every later price randomly perturbed | identical up to every cut |
| L5 | Every fill at an open after its decision | 1,201 of 1,201 |

## Bugs found and fixed

**In the system (pre-registered, fixed in production with tests):**
* sells were treated as shorts;
* the signal was compared with the wrong holdings;
* one allocation was split into several positions.

**In the harness, before any market-data run:**
* the period metrics started from 10,000 when a series had no earlier value. This was found
  by the synthetic test; it did not affect any system run, which all start at 10,000.

## Limits

* **Daily granularity:**
  * one decision a day, at the open;
  * the drawdown check uses the day's low, a worst case;
  * intraday retries are not modelled.
* **The owner model is an assumption:** clears and resets 7 days after a pause.
* **Not simulated:**
  * the Exness demo account's own plans, which are outside the orchestrator but in the
    combined 5% pause;
  * outages;
  * interest on cash.
* **Overlap with the authors' sample:** the authors' sample (2015 to March 2025) overlaps
  most of this period. Only April 2025 onwards is unseen by everyone.

## Decisions for the owner

1. **The losing-streak protection for the swing allocation.**
   * Keep it, which means about 4 resets a year.
   * Or exempt this module's exits, since its tested result already includes those losses.
   * Risk controls change only by your mandate. Nothing was changed.
2. **Deploy.** The fixes are needed before crypto paper orders start: deploy Phases 7 to 10
   together.
3. **Live.** Not before a positive forward paper record (Phase 11). The flat 2025-2026
   period is a reason for caution.
