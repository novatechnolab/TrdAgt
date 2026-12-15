"""
Isolated SQLite WAL persistence layer for Order Flow & Pre-Breakout terminal.
Never touches tradesignal_cache.db; writes only to orderflow.db.
"""

from __future__ import annotations

import csv
import io
import sqlite3
import threading
import time
from typing import Any, Iterable

from orderflow_engines.config import ORDERFLOW_DB_PATH, RETENTION_TRADING_DAYS

_INIT_LOCK = threading.Lock()
_INITIALIZED_PATHS: set[str] = set()


def get_conn(db_path: str | None = None, readonly: bool = False) -> sqlite3.Connection:
    path = db_path or ORDERFLOW_DB_PATH
    if not readonly:
        ensure_schema(path)
    if readonly:
        uri = f"file:{path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10.0, check_same_thread=False)
    else:
        conn = sqlite3.connect(path, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    if not readonly:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def ensure_schema(db_path: str | None = None) -> None:
    path = db_path or ORDERFLOW_DB_PATH
    with _INIT_LOCK:
        if path in _INITIALIZED_PATHS:
            return
        conn = sqlite3.connect(path, timeout=10.0, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bars (
                    token INTEGER NOT NULL,
                    ts INTEGER NOT NULL,
                    o REAL NOT NULL,
                    h REAL NOT NULL,
                    l REAL NOT NULL,
                    c REAL NOT NULL,
                    vol REAL NOT NULL DEFAULT 0,
                    buy_vol REAL NOT NULL DEFAULT 0,
                    sell_vol REAL NOT NULL DEFAULT 0,
                    bid_sum REAL NOT NULL DEFAULT 0,
                    ask_sum REAL NOT NULL DEFAULT 0,
                    depth_n INTEGER NOT NULL DEFAULT 0,
                    oi REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (token, ts)
                );

                CREATE TABLE IF NOT EXISTS cells (
                    token INTEGER NOT NULL,
                    ts INTEGER NOT NULL,
                    price REAL NOT NULL,
                    buy REAL NOT NULL DEFAULT 0,
                    sell REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (token, ts, price)
                );

                CREATE TABLE IF NOT EXISTS watch (
                    token INTEGER PRIMARY KEY,
                    symbol TEXT NOT NULL DEFAULT '',
                    linked_from INTEGER DEFAULT NULL,
                    added_at INTEGER NOT NULL,
                    last_seen INTEGER NOT NULL,
                    unwatched_at INTEGER DEFAULT NULL
                );

                CREATE TABLE IF NOT EXISTS of_status (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS backfill_bars (
                    token INTEGER NOT NULL,
                    tf TEXT NOT NULL,
                    ts INTEGER NOT NULL,
                    o REAL NOT NULL,
                    h REAL NOT NULL,
                    l REAL NOT NULL,
                    c REAL NOT NULL,
                    vol REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (token, tf, ts)
                );

                CREATE INDEX IF NOT EXISTS idx_bars_token_ts ON bars(token, ts);
                CREATE INDEX IF NOT EXISTS idx_cells_token_ts ON cells(token, ts);
                CREATE INDEX IF NOT EXISTS idx_backfill_token_tf_ts ON backfill_bars(token, tf, ts);
                """
            )
            conn.commit()
            _INITIALIZED_PATHS.add(path)
        finally:
            conn.close()


def get_data_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA data_version").fetchone()
    return int(row[0]) if row else 0


def set_status(key: str, value: Any, db_path: str | None = None) -> None:
    now = int(time.time())
    conn = get_conn(db_path)
    try:
        conn.execute(
            """
            INSERT INTO of_status(key, value, updated_at) VALUES(?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, str(value), now),
        )
        conn.commit()
    finally:
        conn.close()


def get_status_map(db_path: str | None = None) -> dict[str, dict[str, Any]]:
    conn = get_conn(db_path)
    try:
        rows = conn.execute("SELECT key, value, updated_at FROM of_status").fetchall()
        return {
            r["key"]: {"value": r["value"], "updated_at": int(r["updated_at"])}
            for r in rows
        }
    finally:
        conn.close()


def upsert_batch(
    bar_deltas: Iterable[tuple[int, int, float, float, float, float, float, float, float, float, float, int, float]],
    cell_deltas: Iterable[tuple[int, int, float, float, float]],
    db_path: str | None = None,
) -> None:
    """
    Atomically upsert delta-accumulated 1m bars and footprint cells in a single transaction.
    Additive for vol/buy_vol/sell_vol/bid_sum/ask_sum/depth_n and cell buy/sell;
    OHLC takes first open, max high, min low, last close; OI takes latest.
    """
    bars_list = list(bar_deltas)
    cells_list = list(cell_deltas)
    if not bars_list and not cells_list:
        return
    conn = get_conn(db_path)
    try:
        with conn:
            if bars_list:
                conn.executemany(
                    """
                    INSERT INTO bars(token, ts, o, h, l, c, vol, buy_vol, sell_vol, bid_sum, ask_sum, depth_n, oi)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(token, ts) DO UPDATE SET
                        h = MAX(bars.h, excluded.h),
                        l = MIN(bars.l, excluded.l),
                        c = excluded.c,
                        vol = bars.vol + excluded.vol,
                        buy_vol = bars.buy_vol + excluded.buy_vol,
                        sell_vol = bars.sell_vol + excluded.sell_vol,
                        bid_sum = bars.bid_sum + excluded.bid_sum,
                        ask_sum = bars.ask_sum + excluded.ask_sum,
                        depth_n = bars.depth_n + excluded.depth_n,
                        oi = CASE WHEN excluded.oi > 0 THEN excluded.oi ELSE bars.oi END
                    """,
                    bars_list,
                )
            if cells_list:
                conn.executemany(
                    """
                    INSERT INTO cells(token, ts, price, buy, sell)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(token, ts, price) DO UPDATE SET
                        buy = cells.buy + excluded.buy,
                        sell = cells.sell + excluded.sell
                    """,
                    cells_list,
                )
    finally:
        conn.close()


def add_watch(
    token: int,
    symbol: str = "",
    linked_from: int | None = None,
    db_path: str | None = None,
) -> None:
    now = int(time.time())
    conn = get_conn(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO watch(token, symbol, linked_from, added_at, last_seen, unwatched_at)
                VALUES (?, ?, ?, ?, ?, NULL)
                ON CONFLICT(token) DO UPDATE SET
                    symbol = CASE WHEN excluded.symbol != '' THEN excluded.symbol ELSE watch.symbol END,
                    linked_from = COALESCE(excluded.linked_from, watch.linked_from),
                    last_seen = excluded.last_seen,
                    unwatched_at = NULL
                """,
                (int(token), symbol, linked_from, now, now),
            )
    finally:
        conn.close()


def mark_unwatch(token: int, db_path: str | None = None) -> None:
    now = int(time.time())
    conn = get_conn(db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE watch SET unwatched_at = ? WHERE token = ?",
                (now, int(token)),
            )
            conn.execute(
                "UPDATE watch SET unwatched_at = ? WHERE linked_from = ?",
                (now, int(token)),
            )
    finally:
        conn.close()


def get_active_watch_tokens(grace_sec: int = 600, db_path: str | None = None) -> list[int]:
    now = int(time.time())
    cutoff = now - max(0, int(grace_sec))
    conn = get_conn(db_path)
    try:
        rows = conn.execute(
            """
            SELECT token FROM watch
            WHERE unwatched_at IS NULL OR unwatched_at >= ?
            ORDER BY added_at ASC
            """,
            (cutoff,),
        ).fetchall()
        return [int(r["token"]) for r in rows]
    finally:
        conn.close()


def save_backfill_bars(
    token: int,
    tf: str,
    rows: Iterable[tuple[int, float, float, float, float, float]],
    db_path: str | None = None,
) -> int:
    items = [(int(token), str(tf), int(ts), float(o), float(h), float(l), float(c), float(v)) for ts, o, h, l, c, v in rows]
    if not items:
        return 0
    conn = get_conn(db_path)
    try:
        with conn:
            conn.executemany(
                """
                INSERT INTO backfill_bars(token, tf, ts, o, h, l, c, vol)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(token, tf, ts) DO UPDATE SET
                    o = excluded.o, h = excluded.h, l = excluded.l, c = excluded.c, vol = excluded.vol
                """,
                items,
            )
        return len(items)
    finally:
        conn.close()


def load_1m_bars(
    token: int,
    since_ts: int | None = None,
    until_ts: int | None = None,
    db_path: str | None = None,
    cells_since_ts: int | None = None,
) -> list[dict[str, Any]]:
    conn = get_conn(db_path)
    try:
        q = "SELECT token, ts, o, h, l, c, vol, buy_vol, sell_vol, bid_sum, ask_sum, depth_n, oi FROM bars WHERE token = ?"
        params: list[Any] = [int(token)]
        if since_ts is not None:
            q += " AND ts >= ?"
            params.append(int(since_ts))
        if until_ts is not None:
            q += " AND ts <= ?"
            params.append(int(until_ts))
        q += " ORDER BY ts ASC"
        bars = [dict(r) for r in conn.execute(q, params).fetchall()]
        if not bars:
            return []

        min_ts = bars[0]["ts"] if cells_since_ts is None else max(int(bars[0]["ts"]), int(cells_since_ts))
        max_ts = bars[-1]["ts"]
        c_rows = conn.execute(
            "SELECT ts, price, buy, sell FROM cells WHERE token = ? AND ts >= ? AND ts <= ? ORDER BY ts ASC, price ASC",
            (int(token), min_ts, max_ts),
        ).fetchall()
        cells_by_ts: dict[int, list[dict[str, Any]]] = {}
        for r in c_rows:
            cells_by_ts.setdefault(int(r["ts"]), []).append(
                {"price": float(r["price"]), "buy": float(r["buy"]), "sell": float(r["sell"])}
            )
        for b in bars:
            b["cells"] = cells_by_ts.get(int(b["ts"]), [])
        return bars
    finally:
        conn.close()


def get_token_tail_sig(conn: sqlite3.Connection, token: int) -> tuple[int, float]:
    """O(log N) primary-key lookup of latest 1m bar signature for per-token change detection."""
    if not token or token <= 0:
        return (0, 0.0)
    row = conn.execute(
        "SELECT ts, vol + buy_vol + sell_vol AS v FROM bars WHERE token = ? ORDER BY ts DESC LIMIT 1",
        (int(token),),
    ).fetchone()
    if not row:
        return (0, 0.0)
    return (int(row["ts"] or 0), round(float(row["v"] or 0.0), 4))


def load_backfill_bars(
    token: int,
    tf: str,
    since_ts: int | None = None,
    until_ts: int | None = None,
    db_path: str | None = None,
) -> list[dict[str, Any]]:
    conn = get_conn(db_path)
    try:
        q = "SELECT ts, o, h, l, c, vol FROM backfill_bars WHERE token = ? AND tf = ?"
        params: list[Any] = [int(token), str(tf)]
        if since_ts is not None:
            q += " AND ts >= ?"
            params.append(int(since_ts))
        if until_ts is not None:
            q += " AND ts <= ?"
            params.append(int(until_ts))
        q += " ORDER BY ts ASC"
        return [
            {
                "token": int(token),
                "ts": int(r["ts"]),
                "o": float(r["o"]),
                "h": float(r["h"]),
                "l": float(r["l"]),
                "c": float(r["c"]),
                "vol": float(r["vol"]),
                "buy_vol": 0.0,
                "sell_vol": 0.0,
                "bid_sum": 0.0,
                "ask_sum": 0.0,
                "depth_n": 0,
                "oi": 0.0,
                "cells": [],
            }
            for r in conn.execute(q, params).fetchall()
        ]
    finally:
        conn.close()


def list_recorded_dates(token: int, db_path: str | None = None) -> list[str]:
    """Return distinct YYYY-MM-DD IST dates that have recorded bars for token."""
    conn = get_conn(db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT date(ts + 19800, 'unixepoch') AS d FROM bars WHERE token = ? ORDER BY d DESC",
            (int(token),),
        ).fetchall()
        return [r["d"] for r in rows if r["d"]]
    finally:
        conn.close()


def purge_old_days(keep_days: int = RETENTION_TRADING_DAYS, db_path: str | None = None) -> int:
    cutoff = int(time.time()) - max(1, int(keep_days)) * 86400
    conn = get_conn(db_path)
    try:
        with conn:
            c1 = conn.execute("DELETE FROM cells WHERE ts < ?", (cutoff,)).rowcount
            c2 = conn.execute("DELETE FROM bars WHERE ts < ?", (cutoff,)).rowcount
            c3 = conn.execute("DELETE FROM backfill_bars WHERE ts < ?", (cutoff,)).rowcount
        return int(c1 + c2 + c3)
    finally:
        conn.close()


def export_csv(token: int, since_ts: int, until_ts: int, db_path: str | None = None) -> str:
    bars = load_1m_bars(token, since_ts=since_ts, until_ts=until_ts, db_path=db_path)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["token", "ts", "o", "h", "l", "c", "vol", "buy_vol", "sell_vol", "avg_bid", "avg_ask", "oi", "cell_price", "cell_buy", "cell_sell"])
    for b in bars:
        dn = max(1, int(b["depth_n"] or 0))
        avg_bid = round(float(b["bid_sum"]) / dn, 2) if b["depth_n"] else 0
        avg_ask = round(float(b["ask_sum"]) / dn, 2) if b["depth_n"] else 0
        cells = b.get("cells") or []
        if not cells:
            writer.writerow([b["token"], b["ts"], b["o"], b["h"], b["l"], b["c"], b["vol"], b["buy_vol"], b["sell_vol"], avg_bid, avg_ask, b["oi"], "", "", ""])
        else:
            for c in cells:
                writer.writerow([b["token"], b["ts"], b["o"], b["h"], b["l"], b["c"], b["vol"], b["buy_vol"], b["sell_vol"], avg_bid, avg_ask, b["oi"], c["price"], c["buy"], c["sell"]])
    return buf.getvalue()
