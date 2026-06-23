# SpotCrude Strategy — Monte-Carlo Simulation

Simulates the trader's strategy (only-close-in-profit, hold losers) against the
real SpotCrude tick path, to study **performance** and **margin/exposure**.

Files:
- `montecarlo_sim.py` — the simulator (configurable via the `Config` dataclass).
- `sim_results/run_metrics.csv` — one row of metrics per run.
- `sim_results/summary.json` — aggregate summary + the exact config used.
- `sim_results/example_timeseries.csv` — per-minute exposure series for one run.

Run: `.venv/bin/python3 montecarlo_sim.py`

---

## Strategy rules (as implemented)

1. Start balance **60,000 EUR**.
2. **Entries at random times** — modelled as a Poisson process at the *historical
   entry rate* (≈1 attempt per 481 active seconds → ~2,380 attempts over the window).
3. **Direction** (Buy/Sell) is sampled from the historical split: **29% Buy / 71% Sell**.
4. **Size (lots)** is sampled from the historical lot distribution. If free margin is
   insufficient, the size is **scaled down** to the largest affordable multiple of
   0.01 lot; if even 0.01 lot is unaffordable the entry is **blocked** (counted).
5. The trader **only closes a position in profit**. The profit level at which he
   closes — expressed as a fraction of notional, which equals the fractional price
   move — is drawn at entry from the **historical exit distribution, conditioned on
   the position's lot bucket** (smaller lots exit at larger %; see earlier analysis).
6. A position **currently at a loss is never closed voluntarily** — it is held
   indefinitely (until it either reaches its profit target or the account stops out).
7. Margin is **locked at entry**. If **margin level = equity / used_margin < 0.50**,
   the broker **liquidates everything**; the run is flagged *blew_up*, the timestamp
   recorded, and the run terminates.

---

## Key modelling decisions & assumptions

### Price data / scale
- Source: `price_history_detailed.db` (`tick_data`, BID/ASK, millisecond ticks).
- **Stored prices are 100× the real USD price** (~9100 stored = ~$91.00). cTrader
  ticks are integer-scaled by 10⁵ but the fetch divided by 10³. This is a *constant*
  factor and does not corrupt anything; we keep all economics internally consistent
  in stored units.
- Resampled to a **1-second mid-price grid** (`mid = (BID+ASK)/2`), forward-filled.
  Median raw tick gap is ~1 s, so 1 s is a faithful granularity.
- Gaps > 300 s mark **market-closed** periods (overnight / weekend); those steps are
  skipped (no trading, prices frozen). The window has ~1.14M active seconds.

### Economics (kept self-consistent; only `eur_per_usd` is a free assumption)
- Contract size = 100 barrels/lot (cTrader `lotSize=10000`).
- Leverage = **10:1** (cTrader dynamic-leverage tier returned `leverage=1000` → 10×,
  single tier, no volume scaling).
- With `real_price = stored/100` and `contract = 100`, the two factors cancel:
  - `notional_eur = lots * stored_price * fx`
  - `margin_eur   = notional_eur / leverage`
  - `pnl_eur      = direction * (stored_now − stored_entry) * lots * fx`
- `fx = eur_per_usd = 0.91` (USD-quoted instrument, EUR account). This is the **one
  economic knob that matters** — it scales notional/margin/PnL relative to the fixed
  60k balance, i.e. how much leverage the trader carries vs. capital. Easy to sweep.

### Why the exit threshold is derived from realized P&L, not price differencing
The per-trade favourable move (~0.16%) is **smaller than the bid/ask spread (~0.2%)**.
Looking up open/close tick prices and differencing therefore produces noise (we
measured R²≈0.44 and a *negative* multiplier — physically impossible). Instead we use
the reliable realized `Netto_EUR` and only the **entry price level** (robust):
`exit_fraction = Netto_EUR / (lots * entry_mid * fx)`. By construction this equals the
fractional favourable price move, and the simulation reproduces the historical exit
distribution. Calibrated median exit ≈ **0.156%**, p90 ≈ **0.426%**.

### Stop-out rule
Per the chosen setting: liquidate-all when **margin level < 50%** (equity < ½ used
margin). First stop-out is **terminal** ("account closed, all is lost") and recorded.

---

## ⚠️ Most important limitation: single fixed price path

The Monte-Carlo randomizes **entry timing, direction, size, and exit threshold**, but
**every run replays the same real crude path** (25 May → 12 Jun 2026). It is *not* a
distribution over markets. Over this window crude **fell 8.7%** (15% peak-to-trough),
and since 71% of entries are Sells, the dominant side was on the *right* side of the
move — which is why the strategy looks safe here.

**Blow-up risk is therefore understated.** The dangerous scenario for this
hold-the-losers strategy is a *sustained move against the dominant (Sell) side*, i.e.
a strong crude **rally**, which this window does not contain. Natural next steps:
- Run on windows where crude rose, or on a 50/50 (or buy-skewed) direction mix.
- Bootstrap / block-resample the price path to generate many synthetic markets.
- Sweep `eur_per_usd` (leverage vs. capital) and the entry rate.

---

## Metrics captured (per run, in `run_metrics.csv`)

| Field | Meaning |
|---|---|
| `blew_up`, `blowup_time` | Did margin level hit < 50%, and when |
| `final_balance` | Cash balance (realized) at end |
| `final_equity` | Balance + floating P&L of still-open positions (honest equity) |
| `total_return_pct` | Return on the 60k start, on **equity** (incl. open losers) |
| `realized_pnl` / `floating_pnl_end` | Closed-trade profit vs. unrealized on held losers |
| `open_positions_end` | Positions still held (unrealized) at window end |
| `n_attempt` / `n_filled` / `n_blocked_margin` / `n_scaled_down` | Entry funnel |
| `n_closed_winners` | Positions closed in profit |
| `peak_open_positions` | Max concurrent positions (exposure count) |
| `peak_used_margin` | Max EUR margin locked |
| `peak_margin_utilization` | Max used_margin / equity |
| `min_margin_level` | Closest approach to the 0.50 stop-out |
| `max_drawdown_pct` | Max equity drawdown |

`example_timeseries.csv` holds per-minute `open_positions`, `used_margin`, `equity`
for plotting the exposure profile.

---

## Results — 1000 runs (25 May → 12 Jun 2026)

Two direction models were run (1000 paths each, ~10 min on 15 workers, ~1.5 s/run):
- **Historical** — entries are 29% Buy / 71% Sell (the trader's observed split) → `sim_results/`
- **Coin-flip** — entries are 50/50 Buy/Sell → `sim_results_coinflip/`

| Metric (1000 runs) | Historical (29% Buy) | Coin-flip (50/50) |
|---|---|---|
| Blow-up rate | **0 / 1000** | **0 / 1000** |
| Final **equity** mean | €70,860 | €67,391 |
| Final **equity** p5 / min | €65,252 / €52,853 | €59,745 / €42,192 |
| Final **balance** mean | €75,005 | €74,981 |
| Final **balance** min | €71,827 | €71,875 |
| **Return %** mean | 18.1% | 12.3% |
| **Return %** p5 / min | 8.8% / −11.9% | −0.4% / −29.7% |
| Peak open positions (mean / max) | 100 / 126 | 104 / 130 |
| Peak margin utilization (mean / max) | 0.48 / 1.01 | 0.50 / 1.18 |
| Entries blocked by margin | 0 | 0 |

**Reading:**
- **Realized balance is reliably positive and ~identical across both models** (~€75k mean,
  min ~€71.9k = +19.7%). On this choppy-but-falling path *both* Buys and Sells reliably hit
  their tiny ~0.16% profit targets, so the closed-winners book banks the same either way.
- **Direction skew shows up entirely in equity / tail risk, not balance.** Going from 29%
  to 50% Buy drags mean equity down €3.5k, pushes p5 return below zero, and roughly doubles
  the worst case (−29.7% vs −11.9%). That gap is the **unrealized loss in never-closed
  losing positions** — with more Buys fighting the 8.7% decline, more capital sits frozen
  underwater. The balance–equity gap *is* that held-loser drawdown.
- **Margin is essentially never stressed → zero blow-ups in either model.** Worst single run
  reached utilization 1.18 (margin level ≈ 0.85), still above the 0.50 stop-out. The gradual
  decline on this single fixed path isn't steep enough to liquidate anyone.
- Outcome distributions are **tight** because all runs share the same crude path; the only
  randomness is *which* entries each run drew. This isolates sensitivity to entry
  timing/size/direction — **not** to the market, which is fixed (see the limitation above).

---

## How to change / re-run

```bash
# historical 29/71 direction split (default)
.venv/bin/python3 montecarlo_sim.py

# 50/50 coin-flip, separate output dir
.venv/bin/python3 montecarlo_sim.py --direction coinflip --out-dir sim_results_coinflip

# fewer runs for a quick check
.venv/bin/python3 montecarlo_sim.py --n-runs 20 --out-dir /tmp/quick
```

CLI flags: `--direction {historical,coinflip}`, `--out-dir <dir>`, `--n-runs <int>`.
Everything else lives in the `Config` dataclass at the top of `montecarlo_sim.py`:
- `window_start` / `window_end`, `step_seconds`, `gap_seconds`
- `n_runs`, `base_seed`, `n_workers`
- `start_balance`, `leverage`, `eur_per_usd`, `stop_out_level`, `direction_mode`
- `min_lot` / `lot_step` / `max_lot`, `bucket_edges`

Behavioural distributions (lot sizes, direction split, entry rate, exit thresholds)
are re-derived from `model_trading_history.csv` on each run, so editing the history or
the config is enough — no hard-coded numbers to keep in sync.
