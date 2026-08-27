-- Traction Board schema
-- One row per symbol per trading day. NSE's sec_bhavdata_full bhavcopy is the
-- single source for close price, traded volume, and delivery qty/pct — so
-- price/volume/delivery all land in the same table with no join needed.

CREATE TABLE IF NOT EXISTS symbols (
    symbol            TEXT PRIMARY KEY,
    name              TEXT,
    instrument_token  INTEGER,        -- Kite instrument token, used only for live LTP overlay
    active            INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS daily_data (
    symbol          TEXT NOT NULL,
    date            TEXT NOT NULL,     -- ISO format YYYY-MM-DD
    close           REAL,
    traded_qty      INTEGER,           -- total traded volume (shares)
    delivery_qty    INTEGER,
    delivery_pct    REAL,              -- delivery_qty / traded_qty * 100 (NSE gives this directly)
    PRIMARY KEY (symbol, date),
    FOREIGN KEY (symbol) REFERENCES symbols(symbol)
);

CREATE INDEX IF NOT EXISTS idx_daily_symbol_date ON daily_data(symbol, date);

CREATE TABLE IF NOT EXISTS ingest_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date    TEXT,
    source      TEXT,                 -- 'nse_bhavcopy' | 'kite_ltp'
    status      TEXT,                 -- 'ok' | 'error'
    detail      TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);
