import sqlite3
import os
import config

SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "schema.sql")


def get_conn():
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    conn = get_conn()
    with open(SCHEMA_PATH, "r") as f:
        conn.executescript(f.read())
    # seed symbol universe (idempotent)
    conn.executemany(
        "INSERT OR IGNORE INTO symbols (symbol, name) VALUES (?, ?)",
        config.SYMBOLS,
    )
    conn.commit()
    conn.close()


def upsert_daily_row(conn, symbol, date, close, traded_qty, delivery_qty, delivery_pct):
    conn.execute(
        """
        INSERT INTO daily_data (symbol, date, close, traded_qty, delivery_qty, delivery_pct)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, date) DO UPDATE SET
            close=excluded.close,
            traded_qty=excluded.traded_qty,
            delivery_qty=excluded.delivery_qty,
            delivery_pct=excluded.delivery_pct
        """,
        (symbol, date, close, traded_qty, delivery_qty, delivery_pct),
    )


def log_ingest(conn, source, status, detail=""):
    conn.execute(
        "INSERT INTO ingest_log (run_date, source, status, detail) VALUES (date('now'), ?, ?, ?)",
        (source, status, detail),
    )
    conn.commit()


def get_series(conn, symbol, days):
    rows = conn.execute(
        """
        SELECT date, close, traded_qty, delivery_qty, delivery_pct
        FROM daily_data
        WHERE symbol = ?
        ORDER BY date DESC
        LIMIT ?
        """,
        (symbol, days),
    ).fetchall()
    return list(reversed(rows))  # chronological order
