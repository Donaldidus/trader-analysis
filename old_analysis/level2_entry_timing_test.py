#!/usr/bin/env python
"""
Level 2 "Entry Timing Test"
============================

Question this answers: does the *timing* of entries add value, or would
entering at a random moment - same symbol, same direction, same position
size, same holding duration - have done just as well?

For every real trade we keep its symbol, direction, lot size and holding
duration (Dur_min) fixed, but resample its entry time uniformly within that
symbol's actual trading window (the earliest to latest open time seen for
that symbol in the trade log). The exit time is entry + Dur_min, preserving
holding duration exactly. This is repeated for N_SIMULATIONS independent
runs, and the resulting metric distributions are compared against the real
(actual) entry times.

Inputs
------
- model_trading_history.csv : the real trade log (Order-ID,Symbol,Dir,Open,
  Close,Dur_min,Lots,Pips,Netto_EUR,Balance_EUR), Open/Close as naive
  ISO8601 timestamps, interpreted as this machine's local time via
  datetime.timestamp() - confirmed against price_history.db (grid-searched
  the UTC offset that maximizes the price-move/Netto_EUR sign correlation;
  it lands exactly on "naive local time", i.e. the broker logs in this
  machine's local zone). If you run this somewhere with a different system
  timezone, that implicit conversion will silently change - pin TZ=<broker's
  zone> in the environment if porting this.
- price_history.db : SQLite database, table bars(symbol, ts_ms, open, high,
  low, close, volume), one row per M1 bar, ts_ms Unix epoch milliseconds
  (UTC), indexed on (symbol, ts_ms).

Why PnL has to be price-reconstructed here (unlike Level 1)
---------------------------------------------------------------
Level 1 (entry direction test) could sign-flip the real Netto_EUR, because
"the opposite direction at the same time" still has a recorded economic
analogue close enough to use. Here there is no recorded ground truth for
"the same trade at a different, never-actually-traded time" - it has to be
computed from the price path. We already established (see Level 1's
report) that this strategy's edge mostly lives below 1-minute bar
resolution (bid/ask spread capture, not direction), so this price-based
reconstruction will NOT recover the strategy's real spread-capture edge -
it specifically measures whether the *direction the bot already chose*
correlates with a favorable subsequent price move over the holding window,
i.e. whether entry timing has directional/momentum value. Direction itself
is held fixed (not randomized) in this test, so the "signed" per-symbol
conversion factor is appropriate here, unlike Level 1 where it broke down.
"""

import bisect
import csv
import math
import random
import sqlite3
import statistics
from array import array
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

TRADE_LOG = Path("model_trading_history.csv")
PRICE_DB = Path("price_history.db")
N_SIMULATIONS = 100
RNG_SEED = None  # set an int for reproducible runs
MAX_RESAMPLE_ATTEMPTS = 20  # retries per trade per run if a random time misses price data


def parse_dt(s):
    return datetime.fromisoformat(s)


class SymbolBars:
    """Sorted M1 OHLC bars for one symbol with O(log n) timestamp lookups."""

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


def load_trades(path):
    trades = []
    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            trades.append(
                Trade(
                    order_id=row["Order-ID"],
                    symbol=row["Symbol"],
                    dir_=row["Dir"],
                    open_dt=parse_dt(row["Open"]),
                    close_dt=parse_dt(row["Close"]),
                    dur_min=float(row["Dur_min"]),
                    lots=float(row["Lots"]),
                    netto=float(row["Netto_EUR"]),
                )
            )
    return trades


def signed_price_move(entry_price, exit_price, direction):
    diff = exit_price - entry_price
    return diff if direction == "Buy" else -diff


def calibrate_signed_factors(trades_by_symbol, bars_by_symbol):
    """Median signed EUR-per-price-unit-per-lot factor, per symbol.

    Direction is held fixed in this test (only entry time is randomized),
    so - unlike Level 1 - a signed factor is appropriate: it encodes
    whether, empirically, this symbol's real Dir/Netto_EUR relationship
    correlates positively or negatively with the bar-level price move.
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
            move = signed_price_move(entry_bar[1], exit_bar[4], t.dir)
            if move == 0:
                continue
            ratios.append(t.netto / (move * t.lots))
        if ratios:
            factors[symbol] = statistics.median(ratios)
    return factors


def reconstruction_accuracy(trades, bars, factor):
    """% of real (Dur_min < 60, multi-bar) trades where sign(reconstructed
    pnl using the calibrated factor) matches sign(real Netto_EUR).

    This is the per-symbol reliability check the report calls for: it tells
    us, on trades with a KNOWN real outcome, how often this price-based
    reconstruction method would have called the win/loss correctly. Close
    to 50% means the reconstruction carries essentially no information for
    that symbol (e.g. spread-capture-driven edge, invisible to M1 bars);
    well above it means the price path is genuinely informative.
    """
    correct = total = 0
    for t in trades:
        if t.dur_min >= 60 or t.netto == 0:
            continue
        entry_bar = bars.bar_at_or_before(t.open_dt)
        exit_bar = bars.bar_at_or_before(t.close_dt)
        if entry_bar is None or exit_bar is None or entry_bar[0] == exit_bar[0]:
            continue
        move = signed_price_move(entry_bar[1], exit_bar[4], t.dir)
        if move == 0:
            continue
        recon_pnl = move * t.lots * factor
        total += 1
        correct += (recon_pnl > 0) == (t.netto > 0)
    return correct, total


def reliability_label(correct, total):
    if total < 20:
        return "insufficient sample"
    rate = correct / total
    if rate >= 0.65:
        return f"reliable ({rate:.0%} direction match)"
    if rate >= 0.55:
        return f"low confidence ({rate:.0%} direction match)"
    return f"unreliable / noise-dominated ({rate:.0%} direction match)"


def symbol_trade_windows(trades_by_symbol):
    """Per symbol, the [earliest, latest] real open_dt observed."""
    windows = {}
    for symbol, trades in trades_by_symbol.items():
        opens = [t.open_dt for t in trades]
        windows[symbol] = (min(opens), max(opens))
    return windows


def price_pnl_and_excursions(bars, entry_dt, close_dt, direction, lots, signed_factor):
    entry_bar = bars.bar_at_or_before(entry_dt)
    exit_bar = bars.bar_at_or_before(close_dt)
    if entry_bar is None or exit_bar is None:
        return None

    entry_price = entry_bar[1]
    exit_price = exit_bar[4]
    move = signed_price_move(entry_price, exit_price, direction)
    pnl = move * lots * signed_factor

    window = bars.bars_in_range(entry_dt, close_dt) or [entry_bar]
    favorable = 0.0
    adverse = 0.0
    for _, _o, high, low, _c in window:
        if direction == "Buy":
            favorable = max(favorable, high - entry_price)
            adverse = max(adverse, entry_price - low)
        else:
            favorable = max(favorable, entry_price - low)
            adverse = max(adverse, high - entry_price)
    mfe = favorable * lots * abs(signed_factor)
    mae = adverse * lots * abs(signed_factor)
    return pnl, mae, mfe


def random_entry_dt(window, dur_min, rng):
    start, end = window
    span_seconds = (end - start).total_seconds() - dur_min * 60
    if span_seconds <= 0:
        return start
    offset = rng.uniform(0, span_seconds)
    return start + timedelta(seconds=offset)


def run_scenario(trades_by_symbol, bars_by_symbol, factors, windows, randomize, rng):
    """Returns {symbol: [(close_dt, pnl, mae, mfe), ...]} and {symbol: skipped_count}."""
    results_by_symbol = defaultdict(list)
    skipped_by_symbol = defaultdict(int)

    for symbol, trades in trades_by_symbol.items():
        bars = bars_by_symbol.get(symbol)
        factor = factors.get(symbol)
        if bars is None or factor is None:
            skipped_by_symbol[symbol] += len(trades)
            continue

        for t in trades:
            out = None
            if not randomize:
                out = price_pnl_and_excursions(bars, t.open_dt, t.close_dt, t.dir, t.lots, factor)
            else:
                window = windows[symbol]
                for _ in range(MAX_RESAMPLE_ATTEMPTS):
                    entry_dt = random_entry_dt(window, t.dur_min, rng)
                    close_dt = entry_dt + timedelta(minutes=t.dur_min)
                    out = price_pnl_and_excursions(bars, entry_dt, close_dt, t.dir, t.lots, factor)
                    if out is not None:
                        break

            if out is None:
                skipped_by_symbol[symbol] += 1
                continue
            pnl, mae, mfe = out
            results_by_symbol[symbol].append((t.close_dt, pnl, mae, mfe))

    for symbol in results_by_symbol:
        results_by_symbol[symbol].sort(key=lambda r: r[0])
    return results_by_symbol, skipped_by_symbol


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

    equity = starting_balance
    peak = starting_balance
    drawdowns = []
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
    if not samples:
        return float("nan")
    return sum(1 for s in samples if s <= value) / len(samples) * 100


def main():
    rng = random.Random(RNG_SEED)

    all_trades = load_trades(TRADE_LOG)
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

    factors = calibrate_signed_factors(trades_by_symbol, bars_by_symbol)
    windows = symbol_trade_windows(trades_by_symbol)

    with open(TRADE_LOG, newline="") as f:
        reader = csv.DictReader(f)
        first = next(reader)
        starting_balance = float(first["Balance_EUR"]) - float(first["Netto_EUR"])
    print(f"Starting balance: {starting_balance:.2f} EUR\n")

    print("Per-symbol reconstruction reliability (sign-match rate on real trades, Dur_min<60, multi-bar):")
    reliability = {}
    for symbol, trades in sorted(trades_by_symbol.items(), key=lambda kv: -len(kv[1])):
        bars = bars_by_symbol.get(symbol)
        factor = factors.get(symbol)
        if bars is None or factor is None:
            continue
        correct, total = reconstruction_accuracy(trades, bars, factor)
        label = reliability_label(correct, total)
        reliability[symbol] = label
        print(f"  {symbol:12s} n_trades={len(trades):5d}  factor={factor:>12.6g}  {correct}/{total} -> {label}")
    print()

    actual_by_symbol, actual_skipped = run_scenario(
        trades_by_symbol, bars_by_symbol, factors, windows, randomize=False, rng=rng
    )

    sim_metrics_by_symbol = defaultdict(lambda: defaultdict(list))
    for _ in range(N_SIMULATIONS):
        sim_by_symbol, _skipped = run_scenario(
            trades_by_symbol, bars_by_symbol, factors, windows, randomize=True, rng=rng
        )
        for symbol, results in sim_by_symbol.items():
            m = compute_metrics(results, starting_balance)
            if m is None:
                continue
            for k in METRIC_ORDER:
                # profit_factor/win_loss_ratio can be inf when a (small-sample)
                # run has zero losses - exclude non-finite values, statistics.stdev
                # can't handle them and a mean dominated by inf is meaningless anyway.
                if math.isfinite(m[k]):
                    sim_metrics_by_symbol[symbol][k].append(m[k])

    print(f"Ran {N_SIMULATIONS} randomized-entry-time simulations per symbol.\n")

    header = f"{'metric':<22}{'actual':>14}{'sim_mean':>14}{'sim_std':>14}{'sim_min':>14}{'sim_max':>14}{'actual_pct_rank':>16}"
    for symbol, trades in sorted(trades_by_symbol.items(), key=lambda kv: -len(kv[1])):
        actual_results = actual_by_symbol.get(symbol, [])
        actual_metrics = compute_metrics(actual_results, starting_balance)
        samples_by_key = sim_metrics_by_symbol.get(symbol, {})
        if actual_metrics is None or not samples_by_key:
            print(f"=== {symbol} ({len(trades)} trades) === no usable data, skipped\n")
            continue

        label = reliability.get(symbol, "unknown")
        print(f"=== {symbol} ({len(actual_results)} trades evaluated, "
              f"{actual_skipped.get(symbol, 0)} skipped) - reliability: {label} ===")
        print(header)
        print("-" * len(header))
        for k in METRIC_ORDER:
            samples = samples_by_key.get(k)
            if not samples:
                continue
            a = actual_metrics[k]
            mean = statistics.mean(samples)
            std = statistics.stdev(samples) if len(samples) > 1 else 0.0
            lo = min(samples)
            hi = max(samples)
            pct = percentile_rank(a, samples)
            print(f"{k:<22}{a:>14.4f}{mean:>14.4f}{std:>14.4f}{lo:>14.4f}{hi:>14.4f}{pct:>15.1f}%")
        print()


if __name__ == "__main__":
    main()
