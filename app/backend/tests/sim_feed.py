"""
Simulated Kite MODE_FULL tick feed pushing scripted scenarios through the real
TickAggregator and OrderFlowWriter into an isolated SQLite database (no Kite login needed).
Scenarios:
  - 'bounce': falling market, heavy absorption, and bullish reversal
  - 'breakout': compression then breakout day yielding LV, AB, IA, IN, ABF, compression box, alert & breakout
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from orderflow_aggregator import IST, OrderFlowWriter  # noqa: E402
from orderflow_db import ensure_schema  # noqa: E402


def _candle_to_ticks(
    token: int,
    bar_ts: int,
    o: float,
    h: float,
    l: float,
    c: float,
    vol: int,
    buy_frac: float,
    ask_qty: int,
    bid_qty: int,
    cum_vol_start: int,
    tick: float = 1.0,
) -> tuple[list[dict], int]:
    """Emit synthetic MODE_FULL ticks inside a 5m bucket whose OHLC/vol/delta match target shape."""
    ticks: list[dict] = []
    # Split into 5 x 1m steps to visit o -> l -> h -> c (or o -> h -> l -> c)
    if c >= o:
        path = [o, l, (o + h) / 2.0, h, c]
    else:
        path = [o, h, (o + l) / 2.0, l, c]

    cum = cum_vol_start
    buy_tot = int(round(vol * buy_frac))
    sell_tot = max(0, vol - buy_tot)

    # Initial tick if needed at open
    sub_offsets = [5, 65, 125, 185, 245]
    # Emit two ticks per 1m sub-bucket: one buy-side, one sell-side at best_ask/best_bid
    per_b = max(1, buy_tot // 5)
    per_s = max(1, sell_tot // 5)
    rem_b = buy_tot - per_b * 5
    rem_s = sell_tot - per_s * 5

    for idx, p in enumerate(path):
        p_snap = round(round(p / tick) * tick, 4)
        # First tick inside 1m step: sell at bid
        sq = per_s + (rem_s if idx == 4 else 0)
        cum += max(1, sq)
        ticks.append(
            {
                "instrument_token": token,
                "last_price": p_snap,
                "volume_traded": cum,
                "exchange_timestamp": bar_ts + sub_offsets[idx],
                "oi": 1500000,
                "depth": {
                    "buy": [{"price": p_snap, "quantity": bid_qty // 5} for _ in range(5)],
                    "sell": [{"price": p_snap + tick, "quantity": ask_qty // 5} for _ in range(5)],
                },
            }
        )
        # Second tick: buy at ask (on last step land at exact c!)
        bq = per_b + (rem_b if idx == 4 else 0)
        cum += max(1, bq)
        final_p = round(round(c / tick) * tick, 4) if idx == 4 else p_snap
        ticks.append(
            {
                "instrument_token": token,
                "last_price": final_p,
                "volume_traded": cum,
                "exchange_timestamp": bar_ts + sub_offsets[idx] + 20,
                "oi": 1500500,
                "depth": {
                    "buy": [{"price": final_p - tick, "quantity": bid_qty // 5} for _ in range(5)],
                    "sell": [{"price": final_p, "quantity": ask_qty // 5} for _ in range(5)],
                },
            }
        )
    return ticks, cum


def build_scripted_day(scenario: str = "breakout") -> list[tuple[float, float, float, float, int, float, int, int]]:
    """Return list of 5m candles (o, h, l, c, vol, buy_frac, ask_qty, bid_qty)."""
    unit = 12000
    rows = []
    if scenario == "bounce":
        # Falling baseline then absorption & reversal
        for i in range(18):
            base = 24900 - i * 4
            rows.append((base + 3, base + 5, base - 3, base - 2, int(unit * 1.1), 0.42, 9000, 8600))
        extra = [
            (24828, 24831, 24822, 24824, int(unit * 1.2), 0.39, 8800, 8600),
            (24824, 24826, 24812, 24824, int(unit * 2.6), 0.65, 8000, 9200),
            (24824, 24834, 24823, 24832, int(unit * 2.1), 0.68, 6000, 9200),
            (24832, 24844, 24830, 24842, int(unit * 2.0), 0.72, 5200, 9500),
            (24842, 24852, 24840, 24850, int(unit * 1.5), 0.66, 4800, 9500),
        ]
        rows.extend(extra)
        return rows

    # Default 'breakout': matches reference 'brk' sequence producing LV, AB, IA, IN, ABF + comp + alert + breakout
    seed = 7
    def rnd():
        nonlocal seed
        seed = (seed * 16807) % 2147483647
        return seed / 2147483647.0

    anchors = [(0, 24690), (10, 24703), (23, 24702)]
    prev = 24690.0
    for i in range(24):
        t = anchors[-1][1]
        for k in range(len(anchors) - 1):
            a, b = anchors[k], anchors[k + 1]
            if a[0] <= i <= b[0]:
                t = a[1] + (b[1] - a[1]) * (i - a[0]) / (b[0] - a[0])
                break
        c = round(t + (rnd() - 0.5) * 5)
        o = prev
        h = max(o, c) + round(rnd() * 3)
        l = min(o, c) - round(rnd() * 3)
        vm = (2.4 - i * 0.25 if i < 6 else 0.85) * (0.9 + rnd() * 0.25)
        bf = 0.5 + (0.05 if c >= o else -0.05) + (rnd() - 0.5) * 0.08
        rows.append((o, h, l, c, int(unit * vm), bf, 9000, 8600))
        prev = c

    E = [
        (24702, 24703, 24686, 24688, 0.6, 0.40),
        (24688, 24689, 24687, 24689, 2.4, 0.50),
        (24689, 24706, 24688, 24705, 2.0, 0.70),
        (24705, 24706, 24705, 24706, 0.3, 0.52),
        (24706, 24707, 24705, 24706, 2.3, 0.52),
        (24706, 24716, 24705, 24714, 1.4, 0.62),
        (24714, 24718, 24711, 24713, 0.7, 0.52),
        (24713, 24717, 24711, 24715, 0.6, 0.55),
        (24715, 24718, 24712, 24714, 0.6, 0.50),
        (24714, 24717, 24712, 24716, 0.55, 0.56),
        (24716, 24719, 24713, 24715, 0.5, 0.55),
        (24715, 24718, 24713, 24717, 0.5, 0.58),
        (24717, 24719, 24714, 24716, 0.45, 0.57),
        (24716, 24719, 24715, 24718, 0.5, 0.60),
        (24718, 24734, 24717, 24732, 2.4, 0.72),
        (24732, 24738, 24729, 24736, 1.5, 0.63),
        (24736, 24740, 24734, 24738, 0.5, 0.60),
    ]
    for idx_e, (o, h, l, c, vm, bf) in enumerate(E):
        i = 24 + idx_e
        ask = 9000
        if 33 <= i <= 38:
            ask = int(9000 * [0.9, 0.8, 0.7, 0.62, 0.58, 0.5][i - 33])
        rows.append((o, h, l, c, int(unit * vm), bf, ask, 8600))
    return rows


def push_scenario(
    db_path: str,
    token: int = 999001,
    scenario: str = "breakout",
    session_date: str = "2026-12-11",
) -> int:
    ensure_schema(db_path)
    writer = OrderFlowWriter(db_path=db_path, enforce_session=True)
    writer.aggregator.configure_token(token, exchange="NFO", tick_size=1.0)

    # Seed baseline tick before session ticks (volume drop / startup baseline test)
    y, m, d = (int(p) for p in session_date.split("-"))
    open_dt = datetime(y, m, d, 9, 15, 0, tzinfo=IST)
    open_ts = int(open_dt.timestamp())

    cum = 1000
    writer.enqueue_ticks(
        [
            {
                "instrument_token": token,
                "last_price": 24690.0,
                "volume_traded": cum,
                "exchange_timestamp": open_ts + 1,
                "depth": {"buy": [{"price": 24689.0, "quantity": 1000}], "sell": [{"price": 24690.0, "quantity": 1000}]},
            }
        ]
    )

    candles = build_scripted_day(scenario)
    for idx, (o, h, l, c, vol, bf, ask, bid) in enumerate(candles):
        bts = open_ts + idx * 300
        ticks, cum = _candle_to_ticks(token, bts, o, h, l, c, vol, bf, ask, bid, cum, tick=1.0)
        writer.enqueue_ticks(ticks)

    writer.flush_once()
    return len(candles)


if __name__ == "__main__":
    out_db = os.path.join(BACKEND_DIR, "tests", "_sim_test.db")
    if os.path.exists(out_db):
        os.remove(out_db)
    n = push_scenario(out_db, scenario="breakout")
    print(f"Pushed {n} scripted 5m candles into {out_db}")
