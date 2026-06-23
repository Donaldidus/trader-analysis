#!/usr/bin/env python
"""
Level 1 "Pure Entry Edge Test"
===============================

Question this answers: did the *direction* the strategy chose on entry add any
edge, or would a coin-flip direction (same entry/exit time, same lot size)
have done just as well?

For every real trade we keep its open/close timestamps and lot size fixed,
but resample its direction (Buy/Sell, 50/50) and replay it against the real
M1 OHLC price series for that symbol. This is repeated for N_SIMULATIONS
independent runs, and the resulting metric distributions are compared
against the real (actual) trade log.

Inputs
------
- model_trading_history.csv : the real trade log (Order-ID,Symbol,Dir,Open,
  Close,Dur_min,Lots,Pips,Netto_EUR,Balance_EUR), Open/Close as naive
  ISO8601 timestamps. Assumed to be in the same timezone as the price data
  below (cTrader Open API timestamps are UTC) - if your broker logs in a
  different timezone, shift the trade log's Open/Close before running this.
- price_history.db : SQLite database with a single table
      bars(symbol TEXT, ts_ms INTEGER, open REAL, high REAL, low REAL,
           close REAL, volume INTEGER, PRIMARY KEY (symbol, ts_ms))
  one row per M1 bar, ts_ms is Unix epoch milliseconds (UTC), indexed on
  (symbol, ts_ms).

Why a calibrated conversion factor instead of contract specs
--------------------------------------------------------------
The trade log's Pips column is unpopulated (always 0.000) and we don't have
each symbol's pip value / contract size. Instead, for every symbol we derive
a EUR-per-price-unit-per-lot factor directly from the real trades: for each
real trade we know its signed price move (from the price CSV, signed by the
*real* Dir) and its real Netto_EUR, so

    factor = Netto_EUR / (signed_price_move * Lots)

The median factor across a symbol's real trades is used to convert simulated
(randomized-direction) price moves into EUR. This intentionally absorbs
commission/spread/contract-size into one constant per symbol - it will not
be exact for any single trade (spread/commission noise), but is unbiased
across hundreds of trades, which is what the Monte Carlo needs.

On trades >= MAX_DUR_MINUTES (overnight/weekend rollovers)
------------------------------------------------------------
Diagnostics on the real data showed that trades held across a swap/rollover
(especially weekends) have overnight financing fees baked into Netto_EUR
that can dwarf the pure price move and aren't present in OHLC data at all -
e.g. one SpotCrude Buy held Friday evening to Monday had the price rise yet
recorded a large loss purely from weekend swap. This mattered when PnL was
being reconstructed from price (it corrupted the per-symbol calibration),
but since PnL now comes from the real Netto_EUR directly (sign-flipped, see
above) rather than from price, the swap cost is just part of that real
number like any other cost - so by default MAX_DUR_MINUTES is unset and all
trades are included, swap/rollover effects included as-is. Set it to a
number (e.g. 60) to exclude long-held trades again if you want to isolate
intraday-only behavior.
"""

import bisect
import csv
import math
import random
import sqlite3
import statistics
from array import array
from collections import defaultdict
from datetime import datetime
from pathlib import Path

TRADE_LOG = Path("model_trading_history.csv")
PRICE_DB = Path("price_history.db")
N_SIMULATIONS = 100
RNG_SEED = None  # set an int for reproducible runs


def parse_dt(s):
    return datetime.fromisoformat(s)


class SymbolBars:
    """Sorted M1 OHLC bars for one symbol with O(log n) timestamp lookups.

    Stored as parallel array.array columns (not a list of tuples) since a
    full year of M1 bars across 11 symbols is ~3.5M rows - arrays keep that
    in raw doubles/ints instead of boxed Python objects.
    """

    def __init__(self, ts, o, h, l, c):
        self.ts = ts  # array('q') of epoch minutes, sorted ascending
        self.o = o
        self.h = h
        self.l = l
        self.c = c

    @classmethod
    def load(cls, conn, symbol):
        cur = conn.execute(
            "SELECT ts_ms, open, high, low, close FROM bars WHERE symbol = ? ORDER BY ts_ms",
            (symbol,),
        )
        ts, o, h, l, c = array("q"), array("d"), array("d"), array("d"), array("d")
        for ts_ms, open_, high, low, close in cur:
            ts.append(ts_ms // 60000)
            o.append(open_)
            h.append(high)
            l.append(low)
            c.append(close)
        if not ts:
            return None
        return cls(ts, o, h, l, c)

    def bar_at_or_before(self, dt, max_gap_minutes=5):
        """Nearest bar at/before dt, used as the execution price proxy."""
        epoch_minute = int(dt.timestamp() // 60)
        idx = bisect.bisect_right(self.ts, epoch_minute) - 1
        if idx < 0:
            return None
        if epoch_minute - self.ts[idx] > max_gap_minutes:
            return None
        return (self.ts[idx], self.o[idx], self.h[idx], self.l[idx], self.c[idx])

    def bars_in_range(self, dt_from, dt_to):
        m_from = int(dt_from.timestamp() // 60)
        m_to = int(dt_to.timestamp() // 60)
        lo = bisect.bisect_left(self.ts, m_from)
        hi = bisect.bisect_right(self.ts, m_to)
        return [
            (self.ts[i], self.o[i], self.h[i], self.l[i], self.c[i])
            for i in range(lo, hi)
        ]


class Trade:
    __slots__ = ("order_id", "symbol", "dir", "open_dt", "close_dt", "dur_min", "lots", "netto")

    def __init__(self, order_id, symbol, dir_, open_dt, close_dt, dur_min, lots, netto):
        self.order_id = order_id
        self.symbol = symbol
        self.dir = dir_
        self.open_dt = open_dt
        self.close_dt = close_dt
        self.dur_min = dur_min
        self.lots = lots
        self.netto = netto


# Trades lasting longer than this are excluded entirely. Set to a number
# (e.g. 60) to drop overnight/weekend swap-affected trades; math.inf
# includes everything and ignores rollover costs as requested.
MAX_DUR_MINUTES = math.inf


def load_trades(path):
    trades = []
    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            dur_min = float(row["Dur_min"])
            if dur_min >= MAX_DUR_MINUTES:
                continue
            trades.append(
                Trade(
                    order_id=row["Order-ID"],
                    symbol=row["Symbol"],
                    dir_=row["Dir"],
                    open_dt=parse_dt(row["Open"]),
                    close_dt=parse_dt(row["Close"]),
                    dur_min=dur_min,
                    lots=float(row["Lots"]),
                    netto=float(row["Netto_EUR"]),
                )
            )
    return trades


def calibrate_scale_factors(trades_by_symbol, bars_by_symbol):
    """Median |EUR-per-price-unit-per-lot| magnitude, per symbol, from real trades.

    Used only to convert MAE/MFE price distances into EUR. PnL itself is NOT
    reconstructed from price (see module docstring: price-based PnL
    reconstruction was checked against the real ledger and found off by
    >10x and sign-inconsistent - this strategy's edge operates below
    1-minute bar resolution, likely bid/ask spread capture). We only need
    the *magnitude* of price-to-EUR conversion here, so we take the median
    of the absolute ratio rather than the signed ratio - this sidesteps the
    sign instability entirely.
    """
    factors = {}
    for symbol, trades in trades_by_symbol.items():
        bars = bars_by_symbol.get(symbol)
        if bars is None:
            continue
        ratios = []
        for t in trades:
            entry_bar = bars.bar_at_or_before(t.open_dt)
            exit_bar = bars.bar_at_or_before(t.close_dt)
            if entry_bar is None or exit_bar is None or t.lots == 0:
                continue
            move = exit_bar[4] - entry_bar[1]
            if move == 0 or t.netto == 0:
                continue
            ratios.append(abs(t.netto / (move * t.lots)))
        if ratios:
            factors[symbol] = statistics.median(ratios)
    return factors


def simulate_trade(t, bars, factor, direction):
    """PnL: sign-flip of the real Netto_EUR (ground truth - includes real
    spread/commission/microstructure effects we cannot reconstruct from M1
    bars). If the randomized direction matches the real one, the real
    outcome stands; if flipped, we approximate the reversed-direction
    outcome as -Netto_EUR. MAE/MFE remain genuinely price-based, scaled by
    the calibrated |factor| magnitude.
    """
    entry_bar = bars.bar_at_or_before(t.open_dt)
    exit_bar = bars.bar_at_or_before(t.close_dt)
    if entry_bar is None or exit_bar is None:
        return None

    entry_price = entry_bar[1]  # open of entry-minute bar
    pnl = t.netto if direction == t.dir else -t.netto

    window = bars.bars_in_range(t.open_dt, t.close_dt) or [entry_bar]
    favorable = 0.0
    adverse = 0.0
    for _, _o, high, low, _c in window:
        if direction == "Buy":
            favorable = max(favorable, high - entry_price)
            adverse = max(adverse, entry_price - low)
        else:
            favorable = max(favorable, entry_price - low)
            adverse = max(adverse, high - entry_price)
    mfe = favorable * t.lots * factor
    mae = adverse * t.lots * factor
    return pnl, mae, mfe


def run_scenario(trades, bars_by_symbol, factors, starting_balance, randomize):
    results = []  # (close_dt, pnl, mae, mfe)
    skipped = 0
    for t in trades:
        bars = bars_by_symbol.get(t.symbol)
        factor = factors.get(t.symbol)
        if bars is None or factor is None:
            skipped += 1
            continue
        direction = random.choice(("Buy", "Sell")) if randomize else t.dir
        out = simulate_trade(t, bars, factor, direction)
        if out is None:
            skipped += 1
            continue
        pnl, mae, mfe = out
        results.append((t.close_dt, pnl, mae, mfe))

    results.sort(key=lambda r: r[0])
    return results, skipped


def compute_metrics(results, starting_balance):
    n = len(results)
    if n == 0:
        return None

    pnls = [r[1] for r in results]
    maes = [r[2] for r in results]
    mfes = [r[3] for r in results]

    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]

    net_pnl = sum(pnls)
    gross_profit = sum(wins)
    gross_loss = sum(losses)  # negative
    win_rate = len(wins) / n
    average_win = statistics.mean(wins) if wins else 0.0
    average_loss = statistics.mean(losses) if losses else 0.0
    win_loss_ratio = (average_win / abs(average_loss)) if average_loss != 0 else math.inf
    profit_factor = (gross_profit / abs(gross_loss)) if gross_loss != 0 else math.inf
    expectancy_per_trade = net_pnl / n
    return_pct = net_pnl / starting_balance * 100

    # Equity curve / drawdown
    equity = starting_balance
    peak = starting_balance
    drawdowns = []  # absolute EUR, 0 when at a new high
    drawdowns_pct = []
    for _, pnl, _, _ in results:
        equity += pnl
        peak = max(peak, equity)
        dd = peak - equity
        drawdowns.append(dd)
        drawdowns_pct.append((dd / peak * 100) if peak > 0 else 0.0)

    max_drawdown = max(drawdowns)
    max_drawdown_pct = max(drawdowns_pct)
    average_drawdown = statistics.mean(drawdowns)
    ulcer_index = math.sqrt(statistics.mean(d * d for d in drawdowns_pct))

    mean_mae = statistics.mean(maes)
    median_mae = statistics.median(maes)
    mean_mfe = statistics.mean(mfes)
    median_mfe = statistics.median(mfes)
    mae_mfe_ratio = (mean_mae / mean_mfe) if mean_mfe != 0 else math.inf

    return {
        "net_pnl": net_pnl,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "return_pct": return_pct,
        "profit_factor": profit_factor,
        "expectancy_per_trade": expectancy_per_trade,
        "average_win": average_win,
        "average_loss": average_loss,
        "win_loss_ratio": win_loss_ratio,
        "win_rate": win_rate,
        "max_drawdown": max_drawdown,
        "max_drawdown_pct": max_drawdown_pct,
        "average_drawdown": average_drawdown,
        "ulcer_index": ulcer_index,
        "mean_mae": mean_mae,
        "median_mae": median_mae,
        "mean_mfe": mean_mfe,
        "median_mfe": median_mfe,
        "mae_mfe_ratio": mae_mfe_ratio,
        "n_trades": n,
    }


METRIC_ORDER = [
    "net_pnl", "gross_profit", "gross_loss", "return_pct", "profit_factor",
    "expectancy_per_trade", "average_win", "average_loss", "win_loss_ratio",
    "win_rate",
    "max_drawdown", "max_drawdown_pct", "average_drawdown", "ulcer_index",
    "mean_mae", "median_mae", "mean_mfe", "median_mfe", "mae_mfe_ratio",
]


def percentile_rank(value, samples):
    """% of samples <= value."""
    if not samples:
        return float("nan")
    return sum(1 for s in samples if s <= value) / len(samples) * 100


def main():
    if RNG_SEED is not None:
        random.seed(RNG_SEED)

    with open(TRADE_LOG, newline="") as f:
        total_rows = sum(1 for _ in csv.DictReader(f))

    all_trades = load_trades(TRADE_LOG)
    print(
        f"Loaded {len(all_trades)}/{total_rows} trades "
        f"({total_rows - len(all_trades)} excluded, Dur_min >= {MAX_DUR_MINUTES}).\n"
    )

    trades_by_symbol = defaultdict(list)
    for t in all_trades:
        trades_by_symbol[t.symbol].append(t)

    conn = sqlite3.connect(f"file:{PRICE_DB}?mode=ro", uri=True)
    bars_by_symbol = {}
    missing_symbols = []
    for symbol in trades_by_symbol:
        bars = SymbolBars.load(conn, symbol)
        if bars is not None:
            bars_by_symbol[symbol] = bars
        else:
            missing_symbols.append(symbol)
    conn.close()

    if missing_symbols:
        print("Missing price data, these symbols' trades will be skipped:")
        for s in missing_symbols:
            print(f"  {s}: no rows in {PRICE_DB} ({len(trades_by_symbol[s])} trades)")
        print()

    factors = calibrate_scale_factors(trades_by_symbol, bars_by_symbol)
    print("Calibrated |EUR-per-price-unit-per-lot| magnitudes (MAE/MFE conversion only):")
    for symbol, factor in factors.items():
        print(f"  {symbol}: {factor:.6g}")
    print()

    starting_balance = None
    with open(TRADE_LOG, newline="") as f:
        reader = csv.DictReader(f)
        first = next(reader)
        starting_balance = float(first["Balance_EUR"]) - float(first["Netto_EUR"])
    print(f"Starting balance: {starting_balance:.2f} EUR\n")

    actual_results, actual_skipped = run_scenario(
        all_trades, bars_by_symbol, factors, starting_balance, randomize=False
    )
    actual_metrics = compute_metrics(actual_results, starting_balance)
    print(f"Actual (real direction) trades evaluated: {len(actual_results)} (skipped {actual_skipped})\n")

    sim_metrics_by_key = defaultdict(list)
    skipped_counts = []
    for i in range(N_SIMULATIONS):
        sim_results, skipped = run_scenario(
            all_trades, bars_by_symbol, factors, starting_balance, randomize=True
        )
        skipped_counts.append(skipped)
        m = compute_metrics(sim_results, starting_balance)
        if m is None:
            continue
        for k in METRIC_ORDER:
            sim_metrics_by_key[k].append(m[k])

    print(f"Ran {N_SIMULATIONS} randomized-direction simulations "
          f"(avg {statistics.mean(skipped_counts):.0f} trades skipped/run for missing price data).\n")

    header = f"{'metric':<22}{'actual':>14}{'sim_mean':>14}{'sim_std':>14}{'sim_min':>14}{'sim_max':>14}{'actual_pct_rank':>16}"
    print(header)
    print("-" * len(header))
    for k in METRIC_ORDER:
        samples = sim_metrics_by_key[k]
        if not samples or actual_metrics is None:
            continue
        a = actual_metrics[k]
        mean = statistics.mean(samples)
        std = statistics.stdev(samples) if len(samples) > 1 else 0.0
        lo = min(samples)
        hi = max(samples)
        pct = percentile_rank(a, samples)
        print(f"{k:<22}{a:>14.4f}{mean:>14.4f}{std:>14.4f}{lo:>14.4f}{hi:>14.4f}{pct:>15.1f}%")


if __name__ == "__main__":
    main()
