#!/usr/bin/env python
"""Analyze when the trader sells profitable SpotCrude positions, relative to lot size.

Approach: for each profitable SpotCrude trade, normalize realized profit
(Netto_EUR) by the position's notional value (Lots * contract_size * price)
to get a % return on investment. Contract size comes from the cTrader symbol
spec (lotSize=10000 centi-units -> 100 barrels per 1.00 lot). Price is looked
up from price_history_detailed.db at the trade's open time (only need the
correct price level/day, not a precise tick-to-tick diff, so second-level
timestamp resolution in the CSV is not an issue here).

CAVEAT (see PROJECT.md gotchas #1/#3): this script uses notional = lots*100*stored_price
with NO eur_per_usd factor, and DB prices are 100x real. So the *absolute* percentages
printed here are ~100/fx too small vs. the true fractional price move; the calibrated
numbers used by the simulator live in montecarlo_sim.calibrate() (true median exit
~0.16%). The *relative* pattern across lot buckets (smaller lots exit at larger %) is
correct and is the takeaway here.
"""

import csv
import sqlite3
from datetime import datetime, timezone

import numpy as np

DB = "price_history_detailed.db"
CSV = "model_trading_history.csv"
SYMBOL = "SpotCrude"
CONTRACT_SIZE = 100  # barrels per 1.00 lot (cTrader lotSize=10000 centi-units)


def to_ms(ts_str):
    dt = datetime.fromisoformat(ts_str).replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def nearest_price(cur, quote_type, ts_ms):
    cur.execute(
        "SELECT timestamp_ms, price FROM tick_data "
        "WHERE symbol=? AND quote_type=? AND timestamp_ms<=? "
        "ORDER BY timestamp_ms DESC LIMIT 1",
        (SYMBOL, quote_type, ts_ms),
    )
    row = cur.fetchone()
    if row is None:
        cur.execute(
            "SELECT timestamp_ms, price FROM tick_data "
            "WHERE symbol=? AND quote_type=? AND timestamp_ms>=? "
            "ORDER BY timestamp_ms ASC LIMIT 1",
            (SYMBOL, quote_type, ts_ms),
        )
        row = cur.fetchone()
    return row[1] if row else None


def mid_price(cur, ts_ms):
    bid = nearest_price(cur, "BID", ts_ms)
    ask = nearest_price(cur, "ASK", ts_ms)
    if bid is None or ask is None:
        return None
    return (bid + ask) / 2


def main():
    conn = sqlite3.connect(DB)
    cur = conn.cursor()

    rows = [r for r in csv.DictReader(open(CSV)) if r["Symbol"] == SYMBOL]
    profitable = [r for r in rows if float(r["Netto_EUR"]) > 0]
    print(f"Total {SYMBOL} trades: {len(rows)}, profitable: {len(profitable)}")

    results = []
    for r in profitable:
        open_ms = to_ms(r["Open"])
        price = mid_price(cur, open_ms)
        if price is None or price == 0:
            continue
        lots = float(r["Lots"])
        netto = float(r["Netto_EUR"])
        notional = lots * CONTRACT_SIZE * price
        pct_return = netto / notional * 100
        results.append({"lots": lots, "pct_return": pct_return, "netto": netto})

    print(f"Matched with tick data: {len(results)}")

    pct = np.array([x["pct_return"] for x in results])
    lots = np.array([x["lots"] for x in results])

    percentiles = [5, 10, 25, 50, 75, 90, 95, 99]

    print("\n=== Overall % return-on-investment at sale (profitable trades) ===")
    for p in percentiles:
        print(f"  p{p:>2}: {np.percentile(pct, p):.4f}%")
    print(f"  mean: {pct.mean():.4f}%  median: {np.median(pct):.4f}%")

    lot_edges = np.percentile(lots, [0, 20, 40, 60, 80, 100])
    lot_edges = sorted(set(lot_edges))

    print("\n=== % return-on-investment at sale, by lot-size bucket (quintiles) ===")
    header = f"{'Lot range':<18}{'n':>6}  " + "  ".join(f"p{p:>4}" for p in percentiles)
    print(header)
    for i in range(len(lot_edges) - 1):
        lo, hi = lot_edges[i], lot_edges[i + 1]
        mask = (lots >= lo) & (lots <= hi) if i == len(lot_edges) - 2 else (lots >= lo) & (lots < hi)
        bucket = pct[mask]
        if len(bucket) == 0:
            continue
        vals = [np.percentile(bucket, p) for p in percentiles]
        label = f"[{lo:.2f}-{hi:.2f})"
        print(f"{label:<18}{len(bucket):>6}  " + "  ".join(f"{v:>5.4f}" for v in vals))

    corr = np.corrcoef(lots, pct)[0, 1]
    print(f"\nCorrelation(lots, pct_return_at_sale) = {corr:.4f}")
    log_lots = np.log(lots)
    log_corr = round(np.corrcoef(log_lots, pct)[0, 1], 4)
    print(f"Correlation(log(lots), pct_return_at_sale) = {log_corr}")


if __name__ == "__main__":
    main()
