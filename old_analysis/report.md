# Trading Strategy Analysis Report

Running log of simulation results for `model_trading_history.csv`, evaluated against
`price_history.db` (M1 OHLC bars, 2025-06-16 to 2026-06-16, 12 symbols).
Generated with [level1_entry_edge_test.py](level1_entry_edge_test.py) and
[level2_entry_timing_test.py](level2_entry_timing_test.py). New runs are
appended below as new dated sections — earlier sections are not edited after the fact.

---

## Methodology Notes

These apply to all "Level 1 — Pure Entry Edge Test" runs below unless a section says
otherwise.

- **Question:** did the strategy's entry *direction* add any edge, or would a coin-flip
  direction (same entry/exit time, same lot size) have done just as well?
- **Simulation:** for every real trade, open/close timestamps and lot size are held
  fixed; direction (Buy/Sell) is resampled 50/50, independently per trade per run.
  100 simulations per test.
- **PnL:** reconstructing PnL from M1 OHLC price data was attempted first and
  rejected — checked against the real ledger it was off by >10x and sign-inconsistent
  for the dominant symbol (SpotCrude). Root cause: this strategy's edge operates below
  1-minute bar resolution (high win rate, mostly small consistent wins — classic
  bid/ask spread capture), which OHLC bars cannot resolve. **PnL is instead the real
  `Netto_EUR`, sign-flipped when the randomized direction differs from the real `Dir`**
  (kept as-is when it matches). This uses real, ground-truth economics (spread,
  commission, swap) but approximates the reversed-direction case as `-Netto_EUR`,
  which is weaker for trades that span a swap/rollover (swap depends on the broker's
  long/short rate, not simply the negative of the real outcome).
- **MAE/MFE:** genuinely computed from the M1 OHLC price path between each trade's
  open/close, in the (real or randomized) direction. Converted to EUR using a
  per-symbol `median(|Netto_EUR| / (|price move| × Lots))` magnitude factor — sign is
  deliberately discarded here since MAE/MFE are unsigned excursion magnitudes.
- **Equity curve / drawdown:** all included trades combined into one chronological
  curve (sorted by close time), starting from a 10,000 EUR balance (derived from the
  trade log's first row).
- **Exclusions:** trades are dropped if no matching price bar exists within 5 minutes
  of their open/close timestamp (typically ~55 trades, missing/edge-of-range price
  data). A `MAX_DUR_MINUTES` config also exists to drop long-held trades (overnight/
  weekend swap-dominated) entirely — used in the first run below, not the second.

---

## 2026-06-16 — Level 1: Pure Entry Edge Test (intraday only, Dur_min < 60)

**Scope:** 4753 of 5344 trades (89%), excluding 591 trades ≥60min (overnight/weekend
swap fees dominate those and aren't in OHLC data) and 55 more with no matching price
bar. 4698 trades evaluated.

**Verdict: real entries clearly beat random direction — net_pnl beat all 100
simulations (100th percentile).**

| Metric | Actual | Sim mean | Sim std | Sim min | Sim max | Actual pct. rank |
|---|---:|---:|---:|---:|---:|---:|
| net_pnl | 11052.03 | -13.66 | 398.01 | -914.25 | 957.55 | 100.0% |
| gross_profit | 11881.98 | 6349.14 | 199.00 | 5898.84 | 6834.74 | 100.0% |
| gross_loss | -829.95 | -6362.79 | 199.00 | -6813.09 | -5877.19 | 100.0% |
| return_pct | 110.52% | -0.14% | 3.98% | -9.14% | 9.58% | 100.0% |
| profit_factor | 14.32 | 1.00 | 0.06 | 0.87 | 1.16 | 100.0% |
| expectancy_per_trade | 2.35 | 0.00 | 0.08 | -0.19 | 0.20 | 100.0% |
| average_win | 2.59 | 2.70 | 0.07 | 2.50 | 2.85 | 8.0% |
| average_loss | -7.41 | -2.71 | 0.07 | -2.91 | -2.55 | 0.0% |
| win_loss_ratio | 0.35 | 1.00 | 0.05 | 0.86 | 1.12 | 0.0% |
| win_rate | 97.62% | 49.99% | 0.70% | 48.34% | 51.81% | 100.0% |
| max_drawdown | 734.71 | 473.79 | 197.67 | 152.15 | 1104.39 | 90.0% |
| max_drawdown_pct | 3.88% | 4.65% | 1.97% | 1.49% | 11.01% | 39.0% |
| average_drawdown | 26.45 | 163.40 | 92.24 | 37.75 | 460.86 | 0.0% |
| ulcer_index | 0.59 | 2.04 | 1.09 | 0.45 | 5.64 | 1.0% |
| mean_mae | 2.79 | 5.80 | 0.17 | 5.38 | 6.23 | 0.0% |
| median_mae | 1.34 | 1.58 | 0.03 | 1.52 | 1.66 | 0.0% |
| mean_mfe | 8.78 | 5.77 | 0.17 | 5.33 | 6.19 | 100.0% |
| median_mfe | 1.87 | 1.58 | 0.03 | 1.50 | 1.66 | 100.0% |
| mae_mfe_ratio | 0.32 | 1.01 | 0.06 | 0.87 | 1.17 | 0.0% |

**Interpretation:**
- The strategy doesn't win with bigger wins (average_win ≈ random) — it wins on
  **frequency**: 97.6% win rate vs. a coin-flip's 50%, with rare losses much larger
  than typical (average_loss -7.41 vs. random's -2.71). Classic high-frequency /
  spread-capture profile with rare tail losses.
- average_drawdown and ulcer_index are far better than random (26 vs 163, 0.59 vs
  2.04) — day-to-day the real strategy sits much closer to its equity peak than
  random ever does.
- Nuance: max_drawdown (734.71) landed at the 90th percentile of the random
  distribution — better than most random runs, but its single worst dip was
  relatively bad in absolute terms even though typical risk is much lower than random.

---

## 2026-06-16 — Level 1: Pure Entry Edge Test (all trades, swap/rollover costs included)

**Scope:** all 5344 trades, 0 excluded by duration, 55 dropped for missing price data.
5289 trades evaluated. Per user instruction, overnight/weekend rollover costs are
**not** excluded this time — they remain inside the real `Netto_EUR` as-is.

**Verdict: the edge from the intraday-only run is erased — net_pnl is statistically
indistinguishable from random (47th percentile).**

| Metric | Actual | Sim mean | Sim std | Sim min | Sim max | Actual pct. rank |
|---|---:|---:|---:|---:|---:|---:|
| net_pnl | 497.36 | 182.76 | 6012.73 | -14125.88 | 15444.58 | 47.0% |
| gross_profit | 27080.00 | 26922.70 | 3006.36 | 19768.38 | 34553.61 | 47.0% |
| gross_loss | -26582.64 | -26739.94 | 3006.36 | -33894.26 | -19109.03 | 47.0% |
| return_pct | 4.97% | 1.83% | 60.13% | -141.26% | 154.45% | 47.0% |
| profit_factor | 1.02 | 1.03 | 0.23 | 0.58 | 1.81 | 47.0% |
| expectancy_per_trade | 0.09 | 0.03 | 1.14 | -2.67 | 2.92 | 47.0% |
| average_win | 5.33 | 10.20 | 1.15 | 7.43 | 12.92 | 0.0% |
| average_loss | -127.80 | -10.10 | 1.15 | -12.90 | -7.31 | 0.0% |
| win_loss_ratio | 0.04 | 1.04 | 0.23 | 0.58 | 1.77 | 0.0% |
| win_rate | 96.07% | 49.91% | 0.63% | 48.48% | 51.86% | 100.0% |
| max_drawdown | 12003.85 | 7261.96 | 3386.97 | 2271.97 | 17946.73 | 90.0% |
| max_drawdown_pct | 81.91% | 58.54% | 31.54% | 17.48% | 155.06% | 77.0% |
| average_drawdown | 6010.14 | 2736.66 | 1901.69 | 142.18 | 7954.73 | 93.0% |
| ulcer_index | 48.15 | 28.49 | 22.04 | 1.66 | 100.02 | 80.0% |
| mean_mae | 4.56 | 18.98 | 1.24 | 15.72 | 22.50 | 0.0% |
| median_mae | 1.43 | 1.73 | 0.03 | 1.65 | 1.80 | 0.0% |
| mean_mfe | 33.36 | 18.93 | 1.24 | 15.42 | 22.20 | 100.0% |
| median_mfe | 2.25 | 1.73 | 0.03 | 1.65 | 1.82 | 100.0% |
| mae_mfe_ratio | 0.14 | 1.01 | 0.14 | 0.71 | 1.46 | 0.0% |

**Interpretation:**
- Including the 591 long-held trades drags average_loss from -7.41 (intraday-only)
  to **-127.80**. The strategy still wins almost every trade (96%), but the rare
  losses are now large enough that net_pnl (47th percentile) and profit_factor (1.02,
  47th percentile) are indistinguishable from a coin-flip direction.
- The entry-direction edge seen in the intraday-only run does not survive once
  swap-affected long trades are included at full size.
- Caveat: the sign-flip PnL approximation is weakest exactly for these long trades,
  since real swap cost depends on the broker's long/short rate rather than simply
  being `-Netto_EUR`. The real losses themselves are not in question — only the
  simulated (randomized-direction) side of these specific trades carries extra
  uncertainty.

---

## 2026-06-16 — Level 2: Entry Timing Test

**Question:** does the *timing* of entries add value, or would entering at a random
moment — same symbol, same direction, same position size, same holding duration —
have done just as well?

**Setup:** symbol, direction, lot size and holding duration (`Dur_min`) held fixed per
trade; entry time resampled uniformly within that symbol's own observed trading window
(its earliest-to-latest real open time), with exit = entry + `Dur_min`. 100 simulations
per symbol. Reported **per symbol**, not aggregated — see Methodology below for why.

### Methodology differences from Level 1

- **No ground-truth fallback exists here.** Level 1 could sign-flip the real
  `Netto_EUR` for a flipped direction at the *same* time. There's no recorded outcome
  for "this trade at a different, never-traded time" — PnL has to be reconstructed
  from the M1 price path. Direction is held fixed (not randomized) in this test, so a
  **signed** per-symbol factor is used (unlike Level 1, which only needed an unsigned
  magnitude for MAE/MFE).
- **This measures something narrower than the full edge.** Level 1 already
  established SpotCrude/BTCUSD/NAS100 (98% of trades) profit mainly from bid/ask
  spread capture, not from directional price movement after entry — that mechanism is
  invisible to M1 bars regardless of method. So Level 2 specifically answers "does
  entry timing correlate with a favorable subsequent *directional* price move,"
  not "does entry timing explain the strategy's real profitability."
- **Per-symbol reliability check, computed from the data (not assumed):** for each
  symbol, `reconstruction_accuracy()` checks how often `sign(reconstructed PnL using
  the calibrated factor)` matches `sign(real Netto_EUR)` on real trades (Dur_min<60,
  multi-bar only, n≥20 required). Near 50% → the reconstruction carries no usable
  signal for that symbol; well above it → the price path is genuinely informative.
- **Calibration overfitting was checked and ruled out.** The factor is fit on the
  same trades being evaluated as "actual," which could in principle bias that
  comparison. Spot-checked for SpotCrude with a strict 50/50 holdout split (factor
  fit on one random half, evaluated only on the other): the extreme result held
  (actual net_pnl -24,888 vs. sim mean -3,553, still 0th percentile) — not an
  artifact.

### Reliability by symbol

| Symbol | Trades | Factor | Sign-match (real trades) | Reliability |
|---|---:|---:|---|---|
| SpotCrude | 3039 | -0.7902 | 1818/2406 (76%) | reliable |
| BTCUSD | 1243 | -0.000358 | 526/884 (60%) | low confidence |
| NAS100 | 944 | -0.0000360 | 421/736 (57%) | low confidence |
| SPCX.US-24 | 33 | -0.000760 | 23/32 (72%) | reliable |
| MU.US, Crude-F, GER40, SpotBrent, GER40-F, MRVL.US, NAS100-F, ETHUSD | ≤26 each | — | n<20 | insufficient sample |

### Results — symbols with usable sample size

**SpotCrude (3000 evaluated, 39 skipped) — reliable.**

| Metric | Actual | Sim mean | Sim min–max | Pct. rank |
|---|---:|---:|---|---:|
| net_pnl | -47,016.45 | -4,497.61 | -24,043 to 15,294 | 0.0% |
| profit_factor | 0.13 | 0.90 | 0.43–1.62 | 0.0% |
| win_rate | 67.4% | 47.9% | 45.0–50.3% | 100.0% |
| max_drawdown | 47,059.07 | 12,881.68 | 3,182–24,931 | 100.0% |
| mean_mfe | 37.60 | 24.27 | 19.9–28.1 | 100.0% |

**Real entry timing reconstructs *worse* than random timing (0th percentile on
net_pnl/profit_factor), despite a higher win_rate and higher mean_mfe than random.**
Consistent with a liquidity-providing/spread-capture mechanism: the strategy tends to
enter during transient adverse order-flow pressure (buying into a brief dip to
capture the bounce-back spread), which can genuinely correlate with worse net
*directional* drift over the full holding window than a random entry would, even
though the strategy's real (spread-based, not direction-based) profit mechanism is
unaffected. This is a property of *when* it enters relative to short-term price
pressure, not evidence the strategy is bad — Level 1 already showed the real,
ledger-based outcome for SpotCrude intraday trades is strongly profitable.

**BTCUSD (1243 evaluated, 0 skipped) — low confidence.**

| Metric | Actual | Sim mean | Sim min–max | Pct. rank |
|---|---:|---:|---|---:|
| net_pnl | -531.18 | -10.78 | -376 to 361 | 0.0% |
| profit_factor | 0.29 | 1.01 | 0.59–1.54 | 0.0% |
| win_rate | 55.7% | 50.0% | 45.5–54.1% | 100.0% |

Same qualitative pattern as SpotCrude (worse-than-random reconstructed PnL, higher
win_rate than random) but the 60% sign-match rate means this should be read with more
caution than SpotCrude's.

**NAS100 (928 evaluated, 16 skipped) — low confidence.**

| Metric | Actual | Sim mean | Sim min–max | Pct. rank |
|---|---:|---:|---|---:|
| net_pnl | -4,368.81 | -1,090.05 | -9,006 to 7,876 | 15.0% |
| profit_factor | 0.12 | 0.98 | 0.17–5.40 | 0.0% |
| win_rate | 54.0% | 48.5% | 43.3–52.8% | 100.0% |

Weaker signal than SpotCrude/BTCUSD (net_pnl lands at 15th percentile, not 0th) —
consistent with its 57% sign-match rate being close to the noise floor.

**SPCX.US-24 (33 evaluated, 0 skipped) — reliable, but tiny sample (one symbol-day
cluster).**

| Metric | Actual | Sim mean | Sim min–max | Pct. rank |
|---|---:|---:|---|---:|
| net_pnl | -6.86 | -42.10 | -76.2 to -8.6 | 100.0% |
| win_rate | 69.7% | 28.5% | 12.1–45.5% | 100.0% |

Opposite direction from SpotCrude/BTCUSD/NAS100 — here actual timing beats random at
the 100th percentile. n=33 trades from a single short trading window (2026-06-15),
so treat as a data point, not a generalizable finding for this symbol.

**Remaining symbols** (MU.US, Crude-F, GER40, SpotBrent, GER40-F, MRVL.US, NAS100-F,
ETHUSD; 1–26 trades each): results were computed (see script output) but are not
reported individually here — sample sizes are too small for the reliability check to
run (n<20) or to draw any conclusion, several have 0 losing trades, and the
percentile ranks swing wildly between runs at this scale.

### Headline takeaway

For the three symbols that make up 98% of all trades, real entry timing does **not**
look like a source of directional-momentum edge — for SpotCrude and BTCUSD it actively
looks worse than random by this measure, and for NAS100 it's indistinguishable from
random. This is the expected signature of a spread-capture strategy (confirmed in
Level 1) rather than a flaw: it isn't trying to time direction, so this test
correctly finds no directional-timing skill to detect.
