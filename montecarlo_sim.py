#!/usr/bin/env python
"""Monte-Carlo simulation of the SpotCrude trading strategy.

Strategy rules (see montecarlo_sim.md for the full write-up):
  * Start with START_BALANCE EUR.
  * Entries happen at random times (Poisson process at the historical rate).
  * Each position's direction (Buy/Sell) is sampled from the historical split.
  * Position size (lots) is sampled from the historical lot distribution; if free
    margin is insufficient the size is scaled down (never below MIN_LOT, else the
    entry is blocked and recorded).
  * The trader ONLY ever closes a position in profit. The profit level at which he
    closes (as a fraction of notional == fractional price move) is drawn at entry
    from the historical exit distribution, conditioned on the position's lot bucket.
  * A position currently at a loss is held indefinitely (never closed voluntarily).
  * Margin is locked at entry. If the account's margin level (equity / used_margin)
    falls below STOP_OUT_LEVEL the broker liquidates everything: the run is marked
    blown-up and terminated (documented with timestamp).

All prices are the DB "stored" units (= real USD price * 100). Economics are kept
self-consistent in those units; see calibrate() and the .md doc for the algebra.
"""

import json
import sqlite3
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone

import numpy as np
import pandas as pd

# --------------------------------------------------------------------------- #
# Configuration                                                               #
# --------------------------------------------------------------------------- #


@dataclass
class Config:
    db_path: str = "price_history_detailed.db"
    csv_path: str = "model_trading_history.csv"
    symbol: str = "SpotCrude"

    start_balance: float = 60_000.0        # EUR
    leverage: float = 10.0                 # 10:1 (cTrader dynamic-leverage tier = 1000 -> 10x)
    eur_per_usd: float = 0.91              # FX assumption (USD-quoted instrument, EUR account)
    stop_out_level: float = 0.50           # liquidate all when equity/used_margin < this

    # Direction model: "historical" (use the 29% Buy / 71% Sell split) or "coinflip" (50/50)
    direction_mode: str = "historical"

    # Position sizing limits (cTrader: minVolume=100 -> 0.01 lot, step 0.01)
    min_lot: float = 0.01
    lot_step: float = 0.01
    max_lot: float = 50.0

    # Lot buckets (quintile edges from history) used to condition the exit threshold
    bucket_edges: tuple = (0.0, 0.05, 0.10, 0.20, 0.40, np.inf)

    # Simulation window
    window_start: str = "2026-05-25"
    window_end: str = "2026-06-12"
    step_seconds: int = 1                  # grid granularity
    gap_seconds: int = 300                 # >this gap between ticks => market closed (skip)

    n_runs: int = 1000
    base_seed: int = 12345
    n_workers: int = 0                     # 0 => os.cpu_count()-1

    # Outputs (paths are derived from out_dir in __post_init__)
    out_dir: str = "sim_results"
    metrics_csv: str = ""
    summary_json: str = ""
    example_timeseries_csv: str = ""
    timeseries_every: int = 60             # record exposure series every N steps (seconds)

    def __post_init__(self):
        self.metrics_csv = f"{self.out_dir}/run_metrics.csv"
        self.summary_json = f"{self.out_dir}/summary.json"
        self.example_timeseries_csv = f"{self.out_dir}/example_timeseries.csv"


# --------------------------------------------------------------------------- #
# Price grid                                                                   #
# --------------------------------------------------------------------------- #


def build_price_grid(conn, cfg: Config):
    """Build a uniform `step_seconds` mid-price grid plus an 'active' mask.

    Returns dict with:
      sec      : int64 array of epoch-seconds (uniform grid, full tick range)
      mid      : float64 mid price per grid step (forward-filled)
      active   : bool array, True where the market was open (recent tick)
    """
    q = "SELECT timestamp_ms, quote_type, price FROM tick_data WHERE symbol=? ORDER BY timestamp_ms"
    df = pd.read_sql_query(q, conn, params=(cfg.symbol,))
    df["sec"] = df["timestamp_ms"] // 1000

    bid = df[df.quote_type == "BID"].groupby("sec")["price"].last()
    ask = df[df.quote_type == "ASK"].groupby("sec")["price"].last()

    sec0, sec1 = int(df.sec.min()), int(df.sec.max())
    grid = np.arange(sec0, sec1 + 1, cfg.step_seconds, dtype=np.int64)

    bid_g = bid.reindex(grid).ffill()
    ask_g = ask.reindex(grid).ffill()
    mid = ((bid_g.values + ask_g.values) / 2.0)

    # active = a real tick landed within `gap_seconds` before this grid step
    have_tick = np.zeros(len(grid), dtype=bool)
    tick_secs = np.unique(df.sec.values)
    idx = np.searchsorted(grid, tick_secs)
    idx = idx[(idx >= 0) & (idx < len(grid))]
    have_tick[idx] = True
    last_tick_pos = np.where(have_tick, grid, np.nan)
    last_tick_pos = pd.Series(last_tick_pos).ffill().values
    active = (~np.isnan(mid)) & (~np.isnan(last_tick_pos)) & ((grid - np.nan_to_num(last_tick_pos)) <= cfg.gap_seconds)

    return {"sec": grid, "mid": mid, "active": active}


def lookup_mid(grid, sec_values):
    """Nearest grid mid at-or-before each second in sec_values (for calibration)."""
    pos = np.searchsorted(grid["sec"], sec_values, side="right") - 1
    pos = np.clip(pos, 0, len(grid["sec"]) - 1)
    return grid["mid"][pos]


# --------------------------------------------------------------------------- #
# Calibration from trade history                                              #
# --------------------------------------------------------------------------- #


def calibrate(conn, cfg: Config, grid):
    """Derive the behavioural distributions from the trade history."""
    df = pd.read_csv(cfg.csv_path)
    df = df[df.Symbol == cfg.symbol].copy()
    df["open_sec"] = (
        pd.to_datetime(df.Open, utc=True).astype("int64") // 1_000_000_000
    )

    lots_all = df.Lots.values.astype(float)
    n_trades = len(df)

    # direction split
    p_buy = float((df.Dir == "Buy").mean())

    # entry rate per active grid-step (Poisson)
    active_steps_total = int(grid["active"].sum())
    lam = n_trades / active_steps_total  # prob of an entry attempt per active step

    # exit-threshold distribution (profitable trades only), conditioned on lot bucket.
    # fraction = realized_profit / notional ; notional_eur = lots * entry_mid * fx
    prof = df[df.Netto_EUR > 0].copy()
    entry_mid = lookup_mid(grid, prof.open_sec.values)
    notional = prof.Lots.values * entry_mid * cfg.eur_per_usd
    frac = prof.Netto_EUR.values / notional            # == fractional favourable price move
    frac = np.clip(frac, 1e-6, None)

    bucket = np.digitize(prof.Lots.values, cfg.bucket_edges[1:-1], right=False)
    exit_frac_by_bucket = {}
    for b in range(len(cfg.bucket_edges) - 1):
        vals = frac[bucket == b]
        exit_frac_by_bucket[b] = vals if len(vals) else frac  # fallback to global

    return {
        "lots_all": lots_all,
        "p_buy": p_buy,
        "lam": lam,
        "n_trades": n_trades,
        "active_steps_total": active_steps_total,
        "exit_frac_by_bucket": exit_frac_by_bucket,
        "frac_median": float(np.median(frac)),
        "frac_p90": float(np.percentile(frac, 90)),
    }


# --------------------------------------------------------------------------- #
# Single simulation run                                                       #
# --------------------------------------------------------------------------- #


def _bucket_of(lot, edges):
    return int(np.digitize([lot], edges[1:-1], right=False)[0])


def run_once(cfg: Config, grid, calib, seed: int):
    """One simulation path.

    Performance: the per-second margin mark and the close-trigger test are kept
    O(1) by maintaining running sums (A, B, used) and the nearest pending target
    on each side; the O(N_open) work only runs on steps where a close actually
    fires. Entry randomness is pre-drawn (vectorized) outside the hot loop.
    """
    rng = np.random.default_rng(seed)

    # restrict to the simulation window
    w0 = int(datetime.fromisoformat(cfg.window_start).replace(tzinfo=timezone.utc).timestamp())
    w1 = int(datetime.fromisoformat(cfg.window_end).replace(tzinfo=timezone.utc).timestamp())
    in_win = (grid["sec"] >= w0) & (grid["sec"] <= w1)
    idxs = np.nonzero(in_win & grid["active"])[0]
    mid_all = grid["mid"]
    sec_all = grid["sec"]
    n_steps = len(idxs)

    fx = cfg.eur_per_usd
    inv_lev = 1.0 / cfg.leverage
    edges = cfg.bucket_edges
    inner_edges = np.asarray(edges[1:-1])
    lots_pool = calib["lots_all"]
    exit_by_bucket = calib["exit_frac_by_bucket"]
    p_buy = 0.5 if cfg.direction_mode == "coinflip" else calib["p_buy"]
    stop_out = cfg.stop_out_level

    # ---- pre-draw entry events and their randomness (vectorized) -------------
    entry_mask = rng.random(n_steps) < calib["lam"]
    entry_ks = np.nonzero(entry_mask)[0]
    n_entries = len(entry_ks)
    want_lots_arr = rng.choice(lots_pool, size=n_entries)
    is_buy_arr = rng.random(n_entries) < p_buy
    exit_u_arr = rng.random(n_entries)                 # uniform -> sample exit fraction
    next_entry_pos = 0
    next_entry_k = entry_ks[0] if n_entries else -1

    balance = cfg.start_balance
    # open-position parallel arrays (touched only on entry/close events)
    o_dir = np.empty(0)
    o_entry = np.empty(0)
    o_lots = np.empty(0)
    o_margin = np.empty(0)
    o_target = np.empty(0)

    # running aggregates so the hot loop stays O(1):
    #   float_pnl = fx * (mid * A - B);  A = sum(dir*lots), B = sum(dir*lots*entry)
    A = 0.0
    B = 0.0
    used = 0.0
    n_open = 0
    min_buy_target = np.inf      # lowest target among buys  -> closes first as mid rises
    max_sell_target = -np.inf    # highest target among sells -> closes first as mid falls

    n_attempt = n_filled = n_blocked = n_scaled = n_closed = 0
    realized_pnl = 0.0
    peak_open = 0
    peak_used = 0.0
    peak_util = 0.0
    min_level = np.inf
    equity_peak = balance
    max_dd = 0.0

    blew_up = False
    blowup_sec = None
    ts_step, ts_open, ts_used, ts_equity = [], [], [], []

    for k in range(n_steps):
        mid = mid_all[idxs[k]]

        # ---- voluntary closes (only when the nearest target is breached) -----
        if mid >= min_buy_target or mid <= max_sell_target:
            hit = ((o_dir > 0) & (mid >= o_target)) | ((o_dir < 0) & (mid <= o_target))
            pnl = float((o_dir[hit] * (mid - o_entry[hit]) * o_lots[hit]).sum() * fx)
            realized_pnl += pnl
            balance += pnl
            n_closed += int(hit.sum())
            keep = ~hit
            o_dir, o_entry, o_lots, o_margin, o_target = (
                o_dir[keep], o_entry[keep], o_lots[keep], o_margin[keep], o_target[keep],
            )
            A = float((o_dir * o_lots).sum())
            B = float((o_dir * o_lots * o_entry).sum())
            used = float(o_margin.sum())
            n_open = o_dir.size
            buys = o_dir > 0
            sells = ~buys & (o_dir < 0)
            min_buy_target = float(o_target[buys].min()) if buys.any() else np.inf
            max_sell_target = float(o_target[sells].max()) if sells.any() else -np.inf

        # ---- mark to market / margin check (O(1)) ----------------------------
        float_pnl = fx * (mid * A - B)
        equity = balance + float_pnl
        if used > 0.0:
            level = equity / used
            if level < min_level:
                min_level = level
            util = used / equity if equity > 0 else np.inf
            if util > peak_util:
                peak_util = util
            if level < stop_out:                       # stop-out: liquidate all, terminate
                realized_pnl += float_pnl
                balance = equity
                blew_up = True
                blowup_sec = int(sec_all[idxs[k]])
                n_closed += n_open
                o_dir = np.empty(0)
                n_open = 0
                break
            if used > peak_used:
                peak_used = used
        if n_open > peak_open:
            peak_open = n_open
        if equity > equity_peak:
            equity_peak = equity
        dd = (equity_peak - equity) / equity_peak if equity_peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

        # ---- entry attempt (pre-scheduled step) ------------------------------
        if k == next_entry_k:
            n_attempt += 1
            free = equity - used
            margin_per_lot = mid * fx * inv_lev
            max_affordable = free / margin_per_lot if margin_per_lot > 0 else 0.0
            lots = float(want_lots_arr[next_entry_pos])
            if lots > max_affordable:
                lots = np.floor(max_affordable / cfg.lot_step) * cfg.lot_step
                if lots >= cfg.min_lot:
                    n_scaled += 1
            lots = min(lots, cfg.max_lot)

            if lots >= cfg.min_lot:
                direction = 1.0 if is_buy_arr[next_entry_pos] else -1.0
                b = int(np.digitize(lots, inner_edges, right=False))
                farr = exit_by_bucket[b]
                f = float(farr[int(exit_u_arr[next_entry_pos] * len(farr))])
                target = mid * (1.0 + direction * f)
                margin = lots * margin_per_lot
                o_dir = np.append(o_dir, direction)
                o_entry = np.append(o_entry, mid)
                o_lots = np.append(o_lots, lots)
                o_margin = np.append(o_margin, margin)
                o_target = np.append(o_target, target)
                A += direction * lots
                B += direction * lots * mid
                used += margin
                n_open += 1
                if direction > 0:
                    if target < min_buy_target:
                        min_buy_target = target
                elif target > max_sell_target:
                    max_sell_target = target
                n_filled += 1
            else:
                n_blocked += 1

            next_entry_pos += 1
            next_entry_k = entry_ks[next_entry_pos] if next_entry_pos < n_entries else -1

        # ---- record exposure time-series
        if k % cfg.timeseries_every == 0:
            ts_step.append(int(sec_all[idxs[k]]))
            ts_open.append(n_open)
            ts_used.append(used)
            ts_equity.append(equity)

    # ---- finalize (positions still open at window end are marked, not closed)
    if not blew_up and o_dir.size:
        final_mid = mid_all[idxs[-1]]
        float_pnl_end = fx * (final_mid * A - B)
    else:
        float_pnl_end = 0.0
    final_equity = balance + float_pnl_end

    metrics = {
        "seed": seed,
        "blew_up": blew_up,
        "blowup_time": datetime.fromtimestamp(blowup_sec, timezone.utc).isoformat() if blowup_sec else "",
        "final_balance": round(balance, 2),
        "final_equity": round(final_equity, 2),
        "total_return_pct": round((final_equity - cfg.start_balance) / cfg.start_balance * 100, 3),
        "realized_pnl": round(realized_pnl, 2),
        "floating_pnl_end": round(float_pnl_end, 2),
        "open_positions_end": int(o_dir.size),
        "n_attempt": n_attempt,
        "n_filled": n_filled,
        "n_closed_winners": n_closed,
        "n_blocked_margin": n_blocked,
        "n_scaled_down": n_scaled,
        "peak_open_positions": peak_open,
        "peak_used_margin": round(peak_used, 2),
        "peak_margin_utilization": round(peak_util, 3),
        "min_margin_level": round(float(min_level), 3) if np.isfinite(min_level) else None,
        "max_drawdown_pct": round(max_dd * 100, 2),
    }
    timeseries = pd.DataFrame(
        {"sec": ts_step, "open_positions": ts_open, "used_margin": ts_used, "equity": ts_equity}
    )
    return metrics, timeseries


# --------------------------------------------------------------------------- #
# Harness (parallel)                                                           #
# --------------------------------------------------------------------------- #

# worker globals (set once per process via initializer to avoid re-pickling)
_W = {}


def _init_worker(cfg, grid, calib):
    _W["cfg"], _W["grid"], _W["calib"] = cfg, grid, calib


def _run_seed(seed):
    m, _ = run_once(_W["cfg"], _W["grid"], _W["calib"], seed)
    return m


def _pct(series, ps=(5, 25, 50, 75, 95)):
    return {f"p{p}": round(float(np.percentile(series, p)), 2) for p in ps}


def main():
    import argparse
    import os
    from multiprocessing import Pool

    ap = argparse.ArgumentParser(description="SpotCrude strategy Monte-Carlo")
    ap.add_argument("--direction", choices=["historical", "coinflip"], default=None,
                    help="entry direction model (default: Config.direction_mode)")
    ap.add_argument("--out-dir", default=None, help="output directory")
    ap.add_argument("--n-runs", type=int, default=None)
    args = ap.parse_args()

    overrides = {}
    if args.direction:
        overrides["direction_mode"] = args.direction
    if args.out_dir:
        overrides["out_dir"] = args.out_dir
    if args.n_runs:
        overrides["n_runs"] = args.n_runs
    cfg = Config(**overrides)
    print(f"Direction mode: {cfg.direction_mode}   out_dir: {cfg.out_dir}")
    os.makedirs(os.path.dirname(cfg.metrics_csv), exist_ok=True)

    conn = sqlite3.connect(cfg.db_path)
    print("Building 1-second price grid ...")
    grid = build_price_grid(conn, cfg)
    print(f"  grid steps: {len(grid['sec']):,}  active: {int(grid['active'].sum()):,}")

    print("Calibrating from trade history ...")
    calib = calibrate(conn, cfg, grid)
    conn.close()
    print(f"  historical trades: {calib['n_trades']}  p(Buy)={calib['p_buy']:.3f}")
    print(f"  entry rate lambda/active-step: {calib['lam']:.5f}  "
          f"(~1 per {1/calib['lam']:.0f} s active)")
    print(f"  exit fraction median={calib['frac_median']*100:.4f}%  p90={calib['frac_p90']*100:.4f}%")

    # one example run (in-process) to keep its exposure time-series
    _, example_ts = run_once(cfg, grid, calib, seed=cfg.base_seed)
    example_ts.to_csv(cfg.example_timeseries_csv, index=False)

    n_workers = cfg.n_workers or max(1, (os.cpu_count() or 2) - 1)
    seeds = [cfg.base_seed + r for r in range(cfg.n_runs)]
    print(f"\nRunning {cfg.n_runs} simulations on {n_workers} workers ...")
    t0 = time.time()
    with Pool(n_workers, initializer=_init_worker, initargs=(cfg, grid, calib)) as pool:
        all_metrics = []
        for i, m in enumerate(pool.imap_unordered(_run_seed, seeds, chunksize=8), 1):
            all_metrics.append(m)
            if i % 100 == 0:
                print(f"  {i}/{cfg.n_runs} done ({time.time()-t0:.0f}s)")
    print(f"  finished in {time.time()-t0:.0f}s")

    mdf = pd.DataFrame(all_metrics).sort_values("seed").reset_index(drop=True)
    mdf.to_csv(cfg.metrics_csv, index=False)

    summary = {
        "config": {k: v for k, v in asdict(cfg).items()},
        "n_runs": cfg.n_runs,
        "blow_up_rate": float(mdf.blew_up.mean()),
        "n_blew_up": int(mdf.blew_up.sum()),
        "final_equity_eur": {"mean": round(float(mdf.final_equity.mean()), 2),
                             "min": round(float(mdf.final_equity.min()), 2),
                             "max": round(float(mdf.final_equity.max()), 2),
                             **_pct(mdf.final_equity)},
        "final_balance_eur": {"mean": round(float(mdf.final_balance.mean()), 2),
                              "min": round(float(mdf.final_balance.min()), 2),
                              "max": round(float(mdf.final_balance.max()), 2),
                              **_pct(mdf.final_balance)},
        "return_pct": {"mean": round(float(mdf.total_return_pct.mean()), 3),
                       "min": round(float(mdf.total_return_pct.min()), 3),
                       "max": round(float(mdf.total_return_pct.max()), 3),
                       **_pct(mdf.total_return_pct)},
        "peak_open_positions": {"mean": round(float(mdf.peak_open_positions.mean()), 1),
                                "max": int(mdf.peak_open_positions.max()), **_pct(mdf.peak_open_positions)},
        "peak_margin_utilization": {"mean": round(float(mdf.peak_margin_utilization.mean()), 3),
                                    "max": round(float(mdf.peak_margin_utilization.max()), 3)},
        "open_positions_end": {"mean": round(float(mdf.open_positions_end.mean()), 1),
                               "max": int(mdf.open_positions_end.max())},
        "blocked_by_margin_mean": round(float(mdf.n_blocked_margin.mean()), 1),
    }
    summary["config"]["bucket_edges"] = [e if np.isfinite(e) else None for e in cfg.bucket_edges]
    with open(cfg.summary_json, "w") as fh:
        json.dump(summary, fh, indent=2, default=str)

    print("\n=== SUMMARY ({} runs) ===".format(cfg.n_runs))
    print(f"  blow-up rate: {summary['blow_up_rate']*100:.1f}%  ({summary['n_blew_up']}/{cfg.n_runs})")
    se, sb, sr = summary["final_equity_eur"], summary["final_balance_eur"], summary["return_pct"]
    print(f"  final EQUITY  EUR: mean={se['mean']:>10,.0f}  p5={se['p5']:>10,.0f}  "
          f"p50={se['p50']:>10,.0f}  p95={se['p95']:>10,.0f}  min={se['min']:>10,.0f}")
    print(f"  final BALANCE EUR: mean={sb['mean']:>10,.0f}  p5={sb['p5']:>10,.0f}  "
          f"p50={sb['p50']:>10,.0f}  p95={sb['p95']:>10,.0f}  min={sb['min']:>10,.0f}")
    print(f"  return %        : mean={sr['mean']:>7.2f}  p5={sr['p5']:>7.2f}  "
          f"p50={sr['p50']:>7.2f}  p95={sr['p95']:>7.2f}  min={sr['min']:>7.2f}")
    print(f"  peak open positions: mean={summary['peak_open_positions']['mean']:.0f}  "
          f"max={summary['peak_open_positions']['max']}")
    print(f"  peak margin utilization: mean={summary['peak_margin_utilization']['mean']:.2f}  "
          f"max={summary['peak_margin_utilization']['max']:.2f}")
    print(f"  mean entries blocked by margin: {summary['blocked_by_margin_mean']:.0f}")
    print(f"\nWrote {cfg.metrics_csv}, {cfg.summary_json}, {cfg.example_timeseries_csv}")


if __name__ == "__main__":
    main()
