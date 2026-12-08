# Pre-registration: simultaneous forex and crypto paper trial (unified brief, Phase 11)

Written 8 Dec 2026, before the trial starts. Nothing here changes after the start.
Results are reported at the checkpoints whatever they are.

## 1. The trial

| | |
|---|---|
| Name | `paper-trial-2026-12-09` |
| Start | 2026-12-09 00:00 UTC (the first full day after the Phases 7-10 deploy) |
| Length | 180 days: day 1 is 2026-12-09, day 180 is 2027-06-06 |
| Checkpoints | Day 90 (2027-03-08) and day 180 (2027-06-06), reported whatever the result |
| Money | None. Crypto is the paper book (simulated fills on Binance prices); forex and gold are an Exness **demo** account (virtual money). Live trading stays off; nothing here enables it. |

**What trades, exactly as deployed (commit ad6eb8a):**
* **Crypto:** the strategy orchestrator, the risk book and the paper trader.
  * Only the crypto swing trend module can trade: the only module that passed its test, and
    the system that passed the Phase 10 test (S2).
  * 30% spot cap. Every risk limit as it is.
* **Forex and gold:** the Exness demo account's two built-in plans: gold volatility-control
  and EURUSD NQS-1.
  * **Both failed their tests narrowly.** They run so the owner can watch them; their
    results are **observation only** and can never qualify for live trading.
  * They trade only while the owner's forex/gold switch is PAPER and the demo trader runs
    on the owner's PC. Days without it are recorded as missing, never filled in.
* No module that failed its test can trade through the orchestrator.

**Nothing is changed during the trial:**
* no parameter, limit, switch default or strategy;
* a bug fix is allowed only if it is reported with the day it took effect.

The owner's own actions (kill switch, resets, switches) are recorded, not prevented.

## 2. The daily record (append-only)

Once per closed UTC day, a record is written to `forward_test_events`:
* run `paper-trial-2026-12-09`, kind `day`, key = the date;
* never rewritten (a unique key);
* a day that could not be recorded stays missing.

| Part | Content |
|---|---|
| Crypto | Equity at the day's end (the last paper snapshot before midnight); positions at the day's end (open positions corrected by fills after midnight); each coin's weight in its sleeve; the trend rule's own weight and target that day; fills; execution intents by status |
| Forex demo | Equity at the day's end (the last hourly sync point); hours synced that day; demo instructions by kind |
| Integrity | Duplicate orders (two orders active at once for one instrument); entry orders without an approved proposal; positions whose stop could not be verified; orders in an unknown state; kill-switch engagements; Guardian critical alerts and warnings |
| Combined | Crypto + demo equity in USD (when the demo account is in USD) |

## 3. Gates (judged at day 180, shown as "so far" before)

**Crypto, the only candidate for any later live discussion:**

| Gate | Required |
|---|---|
| G1 net return of the crypto paper book over the trial | > 0 |
| G2 max drawdown of the crypto book (daily ends) | <= 10% |
| G3 tracking: mean of book weight minus rule weight, per coin per day | <= 0.10 of a sleeve |
| G4 integrity: duplicates, unapproved entries, unprotected positions, unknown orders | 0 each, on every day |
| G5 completeness: days recorded | >= 95% of the trial days |
| G6 the trend rule's own forward-test gates (2026-11-23 forward pre-registration): 180-day return >= -6.6%, max drawdown <= 15%, at most 3 gap days | all met |

* A trial in which the rule never invests has no evidence: G1 then fails ("no
  trades").
* **Passing allows only a discussion** of a small live pilot, decided by the owner with
  2FA. It does not enable anything.
* 180 days of a trend rule cannot prove an edge statistically. This is a check that the
  system runs correctly and the rule still behaves as tested, not a proof of profit.

**Forex demo:** reported (equity, return, drawdown, sync coverage, trades); no gates.

## 4. Limits

* Day-end positions are rebuilt from open positions and later fills. The equity is the last
  paper snapshot before midnight (every 5 minutes).
* The demo account's equity is NEXUS's hourly record of the demo trader's syncs; MT5 holds
  the full history.
* If the server is down at midnight, the record is written when it is back, from the
  stored data.
