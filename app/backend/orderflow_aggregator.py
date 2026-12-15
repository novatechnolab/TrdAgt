"""
Tick classification (tick rule), 1m bar + footprint aggregation, background batch writer,
and session-aligned multi-timeframe resampling (1m, 5m, 15m, D).
"""

from __future__ import annotations

import logging
import math
import os
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from orderflow_db import set_status, upsert_batch
from orderflow_engines.config import (
    DEFAULT_SESSION,
    EXCHANGE_SESSIONS,
    FOOTPRINT_BIN_MULTIPLIERS,
    FOOTPRINT_MAX_ROWS,
    ORDERFLOW_DB_PATH,
    WRITER_FLUSH_SEC,
)

log = logging.getLogger("OrderFlowAggregator")
IST = timezone(timedelta(hours=5, minutes=30))


def to_utc_epoch(ts: Any) -> int:
    if isinstance(ts, (int, float)):
        return int(ts)
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            # Kite exchange_timestamp is naive IST or UTC; handle naive as IST
            ts = ts.replace(tzinfo=IST)
        return int(ts.timestamp())
    return int(time.time())


def in_exchange_session(epoch_sec: int, exchange: str = "NSE") -> bool:
    """True if epoch_sec falls inside the exchange's regular trading session (IST)."""
    start_t, end_t = EXCHANGE_SESSIONS.get(exchange.upper(), DEFAULT_SESSION)
    dt_ist = datetime.fromtimestamp(epoch_sec, tz=IST)
    if dt_ist.weekday() >= 5:  # Sat/Sun
        return False
    cur_t = dt_ist.time()
    return start_t <= cur_t < end_t


def session_open_epoch(epoch_sec: int, exchange: str = "NSE") -> int:
    """UTC epoch seconds of the exchange session open on the IST date of epoch_sec."""
    start_t, _ = EXCHANGE_SESSIONS.get(exchange.upper(), DEFAULT_SESSION)
    dt_ist = datetime.fromtimestamp(epoch_sec, tz=IST)
    open_dt = dt_ist.replace(
        hour=start_t.hour,
        minute=start_t.minute,
        second=0,
        microsecond=0,
    )
    return int(open_dt.timestamp())


def bucket_timestamp(epoch_sec: int, tf: str, exchange: str = "NSE") -> int:
    """
    Map 1m timestamp to the bucket timestamp for tf ('1m', '5m', '15m', 'D'),
    aligned to the exchange session open in IST (09:15 NSE / 09:00 MCX).
    """
    if tf == "1m":
        return (int(epoch_sec) // 60) * 60
    if tf in ("5m", "15m"):
        width = 300 if tf == "5m" else 900
        open_ep = session_open_epoch(int(epoch_sec), exchange)
        if epoch_sec < open_ep:
            return (int(epoch_sec) // width) * width
        offset = int(epoch_sec) - open_ep
        return open_ep + (offset // width) * width
    if tf == "D":
        return session_open_epoch(int(epoch_sec), exchange)
    raise ValueError(f"Unsupported timeframe: {tf}")


class TokenTickState:
    """Per-token baseline and tick-rule classifier."""

    __slots__ = ("prev_vol", "prev_price", "last_side", "last_tick_ts", "tick_size")

    def __init__(self, tick_size: float = 0.05):
        self.prev_vol: float | None = None
        self.prev_price: float | None = None
        self.last_side: str = "buy"
        self.last_tick_ts: int = 0
        self.tick_size: float = tick_size if tick_size > 0 else 0.05


class TickAggregator:
    """
    Converts MODE_FULL Kite ticks into delta 1m bar and footprint cell batches.
    Thread-safe accumulator drained every second by OrderFlowWriter.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[int, TokenTickState] = {}
        self._token_exchange: dict[int, str] = {}
        self._token_tick_size: dict[int, float] = {}
        self._bar_deltas: dict[tuple[int, int], list[Any]] = {}
        self._cell_deltas: dict[tuple[int, int, float], list[float]] = {}
        self.ignored_outside_session: int = 0
        self.last_tick_ts: int = 0

    def configure_token(self, token: int, exchange: str = "NSE", tick_size: float = 0.05) -> None:
        with self._lock:
            self._token_exchange[int(token)] = (exchange or "NSE").upper()
            tsize = float(tick_size) if tick_size and tick_size > 0 else 0.05
            self._token_tick_size[int(token)] = tsize
            if int(token) in self._states:
                self._states[int(token)].tick_size = tsize

    def classify_side(
        self,
        state: TokenTickState,
        price: float,
        best_bid: float | None,
        best_ask: float | None,
    ) -> str:
        """
        Tick rule (section 6.1):
        - price >= best_ask -> buy
        - price <= best_bid -> sell
        - else price > prev_price -> buy, < prev_price -> sell, == -> repeat last_side
        """
        if best_ask and best_ask > 0 and price >= best_ask:
            side = "buy"
        elif best_bid and best_bid > 0 and price <= best_bid:
            side = "sell"
        elif state.prev_price is not None:
            if price > state.prev_price:
                side = "buy"
            elif price < state.prev_price:
                side = "sell"
            else:
                side = state.last_side
        else:
            side = state.last_side
        state.last_side = side
        state.prev_price = price
        return side

    def process_tick(self, tick: dict[str, Any], enforce_session: bool = True) -> bool:
        token = int(tick.get("instrument_token") or tick.get("token") or 0)
        if token <= 0:
            return False
        ltp = tick.get("last_price")
        try:
            price = float(ltp)
        except (TypeError, ValueError):
            return False
        if price <= 0:
            return False
        raw_ts = tick.get("exchange_timestamp") or tick.get("last_trade_time") or tick.get("timestamp")
        epoch_sec = to_utc_epoch(raw_ts) if raw_ts is not None else int(time.time())

        with self._lock:
            exchange = self._token_exchange.get(token, "NSE")
            if enforce_session and not in_exchange_session(epoch_sec, exchange):
                self.ignored_outside_session += 1
                return False

            tsize = self._token_tick_size.get(token, 0.05)
            st = self._states.get(token)
            if st is None:
                st = TokenTickState(tick_size=tsize)
                self._states[token] = st

            st.last_tick_ts = max(st.last_tick_ts, epoch_sec)
            self.last_tick_ts = max(self.last_tick_ts, epoch_sec)

            # Extract cumulative volume
            cum_vol = tick.get("volume_traded")
            if cum_vol is None:
                cum_vol = tick.get("volume")
            has_vol = cum_vol is not None
            qty = 0.0
            if has_vol:
                v = float(cum_vol)
                if st.prev_vol is None:
                    # First tick sets baseline only -> never double counts after restart
                    st.prev_vol = v
                    qty = 0.0
                elif v < st.prev_vol:
                    # Volume drop => new day, reset baseline
                    st.prev_vol = v
                    qty = 0.0
                elif v > st.prev_vol:
                    qty = v - st.prev_vol
                    st.prev_vol = v

            # Extract top-5 depth
            depth = tick.get("depth") or {}
            buys = depth.get("buy") or []
            sells = depth.get("sell") or []
            first_buy = buys[0] if buys and isinstance(buys[0], dict) else None
            first_sell = sells[0] if sells and isinstance(sells[0], dict) else None
            best_bid = float(first_buy.get("price") or 0) if first_buy else None
            best_ask = float(first_sell.get("price") or 0) if first_sell else None
            bid_qty_sum = float(sum(float(lvl.get("quantity") or 0) for lvl in buys[:5] if isinstance(lvl, dict)))
            ask_qty_sum = float(sum(float(lvl.get("quantity") or 0) for lvl in sells[:5] if isinstance(lvl, dict)))
            has_depth = bool(first_buy or first_sell)

            side = self.classify_side(st, price, best_bid, best_ask)
            buy_qty = qty if (qty > 0 and side == "buy") else 0.0
            sell_qty = qty if (qty > 0 and side == "sell") else 0.0
            oi = float(tick.get("oi") or 0.0)

            bar_ts = (epoch_sec // 60) * 60
            key = (token, bar_ts)
            bar = self._bar_deltas.get(key)
            if bar is None:
                self._bar_deltas[key] = [
                    token,
                    bar_ts,
                    price,
                    price,
                    price,
                    price,
                    qty,
                    buy_qty,
                    sell_qty,
                    bid_qty_sum if has_depth else 0.0,
                    ask_qty_sum if has_depth else 0.0,
                    1 if has_depth else 0,
                    oi,
                ]
            else:
                bar[3] = max(bar[3], price)
                bar[4] = min(bar[4], price)
                bar[5] = price
                bar[6] += qty
                bar[7] += buy_qty
                bar[8] += sell_qty
                if has_depth:
                    bar[9] += bid_qty_sum
                    bar[10] += ask_qty_sum
                    bar[11] += 1
                if oi > 0:
                    bar[12] = oi

            if qty > 0:
                snapped = round(round(price / tsize) * tsize, 6)
                ckey = (token, bar_ts, snapped)
                cell = self._cell_deltas.get(ckey)
                if cell is None:
                    self._cell_deltas[ckey] = [buy_qty, sell_qty]
                else:
                    cell[0] += buy_qty
                    cell[1] += sell_qty
            return True

    def drain_deltas(self) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
        with self._lock:
            bars = [tuple(v) for v in self._bar_deltas.values()]
            cells = [(k[0], k[1], k[2], v[0], v[1]) for k, v in self._cell_deltas.items()]
            self._bar_deltas.clear()
            self._cell_deltas.clear()
            return bars, cells


class OrderFlowWriter:
    """
    Non-blocking tick queue + 1s batch SQLite writer thread.
    Keeps failed batches and retries cleanly instead of dropping data.
    """

    def __init__(self, db_path: str | None = None, enforce_session: bool = True) -> None:
        self.db_path = db_path or ORDERFLOW_DB_PATH
        self.enforce_session = enforce_session
        self.aggregator = TickAggregator()
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=50000)
        self._pending_bars: list[tuple[Any, ...]] = []
        self._pending_cells: list[tuple[Any, ...]] = []
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._connected: bool = False
        self._subscribed_count: int = 0
        self._login_needed: bool = False
        self._rev_lock = threading.Lock()
        self._flushed_rev: dict[int, int] = {}
        self.flush_sec: float = 2.5 if os.environ.get("TRADESIGNAL_MOBILE_APK") == "1" else float(WRITER_FLUSH_SEC)

    def get_flushed_rev(self, *tokens: int) -> int:
        with self._rev_lock:
            return sum(self._flushed_rev.get(int(t), 0) for t in tokens if t)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, name="OrderFlowWriter", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread:
            self._thread.join(timeout=3.0)

    def enqueue_ticks(self, ticks: list[dict[str, Any]]) -> None:
        """O(1) non-blocking enqueue called from GlobalTickerManager callback."""
        for t in ticks:
            try:
                self._queue.put_nowait(t)
            except queue.Full:
                break

    def set_connection_state(self, connected: bool, subscribed_count: int, login_needed: bool = False) -> None:
        self._connected = bool(connected)
        self._subscribed_count = int(subscribed_count)
        self._login_needed = bool(login_needed)

    def flush_once(self) -> None:
        # Drain incoming ticks first
        drained = 0
        while drained < 20000:
            try:
                t = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                self.aggregator.process_tick(t, enforce_session=self.enforce_session)
            except Exception as e:
                log.warning("[OrderFlowWriter] Bad tick skipped: %s", e)
            drained += 1

        new_bars, new_cells = self.aggregator.drain_deltas()
        if new_bars:
            self._pending_bars.extend(new_bars)
        if new_cells:
            self._pending_cells.extend(new_cells)

        if self._pending_bars or self._pending_cells:
            try:
                touched = {int(b[0]) for b in self._pending_bars} | {int(c[0]) for c in self._pending_cells}
                upsert_batch(self._pending_bars, self._pending_cells, db_path=self.db_path)
                if touched:
                    with self._rev_lock:
                        for tok in touched:
                            self._flushed_rev[tok] = self._flushed_rev.get(tok, 0) + 1
                self._pending_bars.clear()
                self._pending_cells.clear()
            except Exception as e:
                log.warning("[OrderFlowWriter] SQLite flush error (will retry): %s", e)

    def _publish_status(self) -> None:
        try:
            set_status("recorder_connected", "1" if self._connected else "0", db_path=self.db_path)
            set_status("last_tick_ts", str(self.aggregator.last_tick_ts), db_path=self.db_path)
            set_status("subscribed_count", str(self._subscribed_count), db_path=self.db_path)
            set_status("login_needed", "1" if self._login_needed else "0", db_path=self.db_path)
            set_status("ignored_outside_session", str(self.aggregator.ignored_outside_session), db_path=self.db_path)
        except Exception:
            pass

    def _run(self) -> None:
        last_status = 0.0
        while not self._stop_evt.is_set():
            t0 = time.monotonic()
            try:
                self.flush_once()
            except Exception as e:
                log.error("[OrderFlowWriter] flush_once error (continuing): %s", e)
            if t0 - last_status >= 2.0:
                self._publish_status()
                last_status = t0
            elapsed = time.monotonic() - t0
            wait = max(0.05, self.flush_sec - elapsed)
            self._stop_evt.wait(wait)
        # Final flush on shutdown
        try:
            self.flush_once()
        except Exception:
            pass
        self._publish_status()


def choose_footprint_bin(candles: list[dict[str, Any]], tick_size: float = 0.05) -> float:
    """
    Pick smallest multiple in (1, 2, 3, 5, 10, 20, 25, 50) * tick_size
    that yields at most 22 rows for the tallest displayed candle.
    """
    tsize = tick_size if tick_size and tick_size > 0 else 0.05
    max_rng = max((float(c["h"]) - float(c["l"]) for c in candles), default=tsize)
    for mult in FOOTPRINT_BIN_MULTIPLIERS:
        step = round(mult * tsize, 6)
        rows = int(math.floor(max_rng / step)) + 1
        if rows <= FOOTPRINT_MAX_ROWS:
            return step
    # Fallback to larger step if extremely wide range
    step = round(FOOTPRINT_BIN_MULTIPLIERS[-1] * tsize, 6)
    while int(math.floor(max_rng / step)) + 1 > FOOTPRINT_MAX_ROWS:
        step = round(step * 2.0, 6)
    return step


def resample_bars(
    bars_1m: list[dict[str, Any]],
    tf: str,
    exchange: str = "NSE",
    tick_size: float = 0.05,
) -> list[dict[str, Any]]:
    """
    Aggregate sorted 1m bars into '1m', '5m', '15m', or 'D' candles aligned to session open.
    Preserves total volume across timeframes and merges/bins footprint cells.
    """
    if not bars_1m:
        return []
    ordered = sorted(bars_1m, key=lambda b: int(b["ts"]))
    buckets: dict[int, dict[str, Any]] = {}
    cell_maps: dict[int, dict[float, list[float]]] = {}

    for b in ordered:
        bts = bucket_timestamp(int(b["ts"]), tf, exchange)
        cur = buckets.get(bts)
        if cur is None:
            cur = {
                "ts": bts,
                "o": float(b["o"]),
                "h": float(b["h"]),
                "l": float(b["l"]),
                "c": float(b["c"]),
                "v": float(b.get("vol", b.get("v", 0)) or 0),
                "buy": float(b.get("buy_vol", b.get("buy", 0)) or 0),
                "sell": float(b.get("sell_vol", b.get("sell", 0)) or 0),
                "bid_sum": float(b.get("bid_sum", 0) or 0),
                "ask_sum": float(b.get("ask_sum", 0) or 0),
                "depth_n": int(b.get("depth_n", 0) or 0),
                "oi": float(b.get("oi", 0) or 0),
            }
            buckets[bts] = cur
            cell_maps[bts] = {}
        else:
            cur["h"] = max(cur["h"], float(b["h"]))
            cur["l"] = min(cur["l"], float(b["l"]))
            cur["c"] = float(b["c"])
            cur["v"] += float(b.get("vol", b.get("v", 0)) or 0)
            cur["buy"] += float(b.get("buy_vol", b.get("buy", 0)) or 0)
            cur["sell"] += float(b.get("sell_vol", b.get("sell", 0)) or 0)
            cur["bid_sum"] += float(b.get("bid_sum", 0) or 0)
            cur["ask_sum"] += float(b.get("ask_sum", 0) or 0)
            cur["depth_n"] += int(b.get("depth_n", 0) or 0)
            if float(b.get("oi", 0) or 0) > 0:
                cur["oi"] = float(b["oi"])

        cm = cell_maps[bts]
        for c in b.get("cells") or []:
            p = float(c["price"])
            pair = cm.get(p)
            if pair is None:
                cm[p] = [float(c["buy"]), float(c["sell"])]
            else:
                pair[0] += float(c["buy"])
                pair[1] += float(c["sell"])

    raw_list = [buckets[k] for k in sorted(buckets.keys())]
    bin_step = choose_footprint_bin(raw_list, tick_size=tick_size)

    cum_delta = 0.0
    last_day = None
    out: list[dict[str, Any]] = []
    for idx, bar in enumerate(raw_list):
        ts = int(bar["ts"])
        dt_ist = datetime.fromtimestamp(ts, tz=IST)
        day_key = dt_ist.date()
        if last_day is not None and day_key != last_day and tf != "D":
            cum_delta = 0.0
        last_day = day_key

        d = float(bar["buy"]) - float(bar["sell"])
        cum_delta += d
        dn = int(bar["depth_n"])
        avg_ask = (float(bar["ask_sum"]) / dn) if dn > 0 else 0.0
        avg_bid = (float(bar["bid_sum"]) / dn) if dn > 0 else 0.0

        # Bin cells to bin_step cleanly
        binned: dict[float, list[float]] = {}
        for p, (cb, cs) in cell_maps[ts].items():
            bp = round(round(p / bin_step) * bin_step, 6)
            slot = binned.get(bp)
            if slot is None:
                binned[bp] = [cb, cs]
            else:
                slot[0] += cb
                slot[1] += cs

        cells_sorted = [
            {"price": p, "buy": int(round(v[0])), "sell": int(round(v[1]))}
            for p, v in sorted(binned.items(), key=lambda x: x[0])
        ]

        out.append(
            {
                "i": idx,
                "ts": ts,
                "label": dt_ist.strftime("%d %b") if tf == "D" else dt_ist.strftime("%H:%M"),
                "o": round(float(bar["o"]), 4),
                "h": round(float(bar["h"]), 4),
                "l": round(float(bar["l"]), 4),
                "c": round(float(bar["c"]), 4),
                "v": float(bar["v"]),
                "buy": float(bar["buy"]),
                "sell": float(bar["sell"]),
                "d": d,
                "cum": cum_delta,
                "ask": avg_ask,
                "bid": avg_bid,
                "oi": float(bar["oi"]),
                "cells": cells_sorted,
            }
        )
    return out
