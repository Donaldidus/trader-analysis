# SpotCrude Strategy Study — Project Overview

Single entry point for picking this work back up later. Goal: understand a copy-trader's
SpotCrude strategy from his trade history, then Monte-Carlo simulate it against real
tick data to measure **performance** and **margin/exposure / blow-up risk**.

> Scope note: everything here is **SpotCrude only**. Other symbols in the trade history
> are intentionally ignored.

---

## TL;DR of findings

1. **When does he sell?** Not at a fixed % — the exit threshold **scales inversely with
   position size**. Smaller lots are held for a larger % gain; larger lots are cut almost
   immediately once green. Median exit ≈ **+0.16%** price move; p90 ≈ +0.43%. He **only ever
   closes in profit** and holds losers.
2. **Simulated performance (1000 paths, 25 May–12 Jun 2026):** realized **balance is
   reliably ~+25%** (€75k from €60k start) and never went negative; mark-to-market **equity
   return averaged +18% (historical split) / +12% (coin-flip)** with a left tail to −12% /
   −30% from held losers. **Zero blow-ups** in either direction model — but only because this
   one price path (crude −8.7%) favors the sell-skewed book and never moves sharply enough to
   breach the 50% margin stop-out.
3. **Biggest open caveat:** the simulation replays a *single fixed crude path*. It measures
   sensitivity to entry timing/size/direction, **not** to the market. Blow-up risk is
   understated. Varying the price path is the obvious next step.

---

## Data assets

| File | What | Notes |
|---|---|---|
| `price_history_detailed.db` | **1,239,640 millisecond ticks** for SpotCrude (BID + ASK), 24 May–17 Jun 2026 | Built by `fetch_spotcrude_history.py`. Table `tick_data(symbol, timestamp_ms, quote_type, price)`. **Prices are 100× real USD** (see gotcha #1). |
| `model_trading_history.csv` | The trader's closed trades (all symbols). 3,002 are SpotCrude. | Columns: Order-ID, Symbol, Dir, Open, Close, Dur_min, Lots, Pips, Netto_EUR, Balance_EUR. `Netto_EUR` is reliable; `Pips` is all-zero/unused. |
| `price_history.db` (362 MB) | Older/coarser price DB from earlier work | Pre-existing, **not** used by the simulation. |

---

## Scripts (the pipeline)

| Script | Purpose | Run |
|---|---|---|
| `fetch_spotcrude_history.py` | Pull tick data from cTrader Open API → `price_history_detailed.db`. OAuth refresh-token flow, paginates newest-first. | `.venv/bin/python3 fetch_spotcrude_history.py` |
| `fetch_symbol_spec.py` | One-off: print the SpotCrude symbol spec + dynamic-leverage tier (how we learned contract size & 10:1 leverage). | `.venv/bin/python3 fetch_symbol_spec.py` |
| `analyze_sell_behavior.py` | The "when does he sell?" analysis — exit % by lot bucket. | `.venv/bin/python3 analyze_sell_behavior.py` |
| `montecarlo_sim.py` | **The simulator.** Calibrates behaviour from the CSV, runs N parallel paths, writes metrics. | `.venv/bin/python3 montecarlo_sim.py [--direction …] [--out-dir …] [--n-runs …]` |

Pre-existing (earlier exploration, not part of this study): `level1_entry_edge_test.py`,
`level2_entry_timing_test.py`, `report.md`, `report.html`.

---

## Docs

- **`montecarlo_sim.md`** — full simulator write-up: strategy rules as implemented, every
  modelling assumption, the economics algebra, metrics captured, and the 1000-run results
  for both direction models. Read this before changing the simulator.
- **`PROJECT.md`** (this file) — the map.

## Outputs

- `sim_results/` — historical 29/71 direction split (1000 runs).
- `sim_results_coinflip/` — 50/50 coin-flip (1000 runs).
- Each holds `run_metrics.csv` (one row/run), `summary.json` (aggregate + exact config),
  `example_timeseries.csv` (per-minute open_positions / used_margin / equity for one run).

---

## Calibrated facts (from history + cTrader API)

- SpotCrude: 3,002 trades, **29% Buy / 71% Sell**, lots 0.01–12.8 (median 0.20).
- Contract size **100 barrels/lot** (`lotSize=10000`); leverage **10:1** (dynamic-leverage
  tier returned 1000, single tier, no volume scaling).
- Entry rate ≈ **1 attempt per 481 active seconds** (Poisson, from the historical count).
- Exit threshold (fractional favourable move at close), by lot bucket — smaller = larger %:

  | Lot bucket | n | p50 exit | p90 exit |
  |---|---|---|---|
  | 0.01–0.05 | 278 | 0.345% | 0.992% |
  | 0.05–0.10 | 382 | 0.240% | 3.433%* |
  | 0.10–0.20 | 778 | 0.169% | 0.365% |
  | 0.20–0.40 | 777 | 0.138% | 0.275% |
  | 0.40–12.8 | 696 | 0.119% | 0.236% |

  *small bucket, fat upper tail.

---

## Gotchas / non-obvious decisions (read before trusting numbers)

1. **Price scale is 100× real.** cTrader ticks are integer-scaled by 10⁵ but the fetch
   divided by 10³, so stored ~9,100 = real ~$91.00. It's a constant factor; the simulator
   keeps all economics in stored units and stays self-consistent. Don't "fix" the DB without
   re-checking the sim.
2. **Exit thresholds come from realized P&L, NOT tick differencing.** Per-trade moves
   (~0.16%) are *smaller than the bid/ask spread* (~0.2%), so looking up open/close tick
   prices and differencing gives garbage (we measured R²≈0.44, negative multiplier). Instead:
   `exit_fraction = Netto_EUR / (lots · entry_mid · fx)`, using only the robust entry *level*.
3. **`eur_per_usd = 0.91` is an assumption** (USD instrument, EUR account). It's the one
   economic knob that scales notional/margin/P&L vs. the fixed €60k balance. Sweep it for
   sensitivity. It cancels in the realized-P&L round-trip, so it only affects margin headroom.
4. **Single fixed price path** (the #1 limitation, see TL;DR #3).
5. **CSV ↔ tick timestamp alignment is loose** (likely a timezone/clock offset); only price
   *levels* are trusted, never tiny open→close differences.

### Decisions locked with the user
- Window **25 May → 12 Jun 2026**. Entries **Poisson at historical rate**. Stop-out at
  **margin level < 50%** (equity < ½ used margin) → liquidate all, run terminates ("blown up").
- Position size sampled from historical lots; scaled down to fit free margin (else entry blocked).
- Only-close-in-profit; losers held indefinitely.

---

## Environment / reproduce

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt   # numpy, pandas, ctrader-open-api, python-dotenv
# .env holds cTrader creds (see .env.example) — only needed for the fetch scripts, not the sim.
.venv/bin/python3 montecarlo_sim.py            # historical split, 1000 runs -> sim_results/
```

Note: `service_identity` is not installed → a harmless Twisted TLS warning on the fetch
scripts; ignore it.

---

## Suggested next steps (where we'd continue)

- **Vary the market** (addresses the main limitation): run on windows where crude *rose* or
  ranged; bootstrap / block-resample the tick path to generate many synthetic markets. This
  is what would actually surface blow-up risk for the hold-the-losers rule.
- **Sweep parameters:** `eur_per_usd` (leverage vs. capital), entry rate, stop-out level.
- **Direction sensitivity** beyond 29/71 and 50/50 (e.g. buy-skewed).
- **Per-path equity curves / exposure plots** from the `example_timeseries.csv` files.
