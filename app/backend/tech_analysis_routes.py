"""
tech_analysis_routes.py — Decoupled Technical + Fundamental (Repo Impact) Blueprint
===================================================================================
Endpoints:
  GET  /api/tech-analysis/board    -> Instant SQLite read of RSI, MACD, Spot%, Debt, Equity, D/E & Repo Impact
  POST /api/tech-analysis/refresh  -> Trigger polite background Screener.in refresh for missing/stale D/E
  GET  /api/tech-analysis/status   -> Background refresh progress
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from datetime import datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote
from urllib.request import Request, urlopen

from flask import Blueprint, current_app, jsonify, request

try:
    from session_utils import is_market_hours, is_premarket, today_ist
except ImportError:
    def is_market_hours() -> bool:
        return False
    def is_premarket() -> bool:
        return False
    def today_ist() -> str:
        return datetime.now().strftime("%Y-%m-%d")

log = logging.getLogger("TechAnalysisRoutes")

tech_analysis_bp = Blueprint("tech_analysis", __name__, url_prefix="/api/tech-analysis")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

NON_EQUITY_SYMS = {
    "NIFTY", "NIFTY50", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50",
    "NIFTYIT", "SENSEX", "BANKEX", "CRUDEOIL", "CRUDEOILM", "GOLD",
    "NATURALGAS", "SILVER",
}

CASA_BANKS = {
    "HDFCBANK", "ICICIBANK", "SBIN", "KOTAKBANK", "AXISBANK", "BANKBARODA",
    "PNB", "CANBK", "UNIONBANK", "INDUSINDBK", "FEDERALBNK", "IDFCFIRSTB",
    "AUBANK", "BANDHANBNK", "RBLBANK", "YESBANK", "INDIANB", "MAHABANK",
    "CUB", "KARURVYSYA", "UJJIVANSFB",
}

INSURERS = {"SBILIFE", "HDFCLIFE", "ICICILIFE", "ICICIGI", "LICI"}

_refresh_lock = threading.Lock()
_refresh_state: dict[str, Any] = {
    "running": False,
    "done": 0,
    "total": 0,
    "current": "",
    "last_updated": None,
    "last_error": None,
    "last_eod_sync_date": None,
    "refresh_policy": "Once daily after market hours (or manual)",
}


def _is_after_hours() -> bool:
    """True outside pre-open and live market hours (after 3:40 PM IST / weekends)."""
    return not is_market_hours() and not is_premarket()


def _get_db_path() -> str:
    return os.environ.get("DB_PATH") or os.path.join(SCRIPT_DIR, "tradesignal_cache.db")


def _ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS fno_fundamentals (
            symbol TEXT PRIMARY KEY,
            debt_cr REAL,
            equity_cr REAL,
            deposits_cr REAL DEFAULT 0.0,
            debt_to_equity REAL,
            op_profit_cr REAL,
            interest_cr REAL,
            interest_coverage REAL,
            source TEXT DEFAULT 'screener',
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS ta_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
    """)


def _classify_rsi_zone(rsi: float | None) -> str:
    if rsi is None:
        return "Neutral"
    if rsi <= 30.0:
        return "Oversold"
    if rsi >= 70.0:
        return "Overbought"
    return "Neutral"


def _classify_repo_impact(
    sym: str,
    equity_cr: float | None,
    deposits_cr: float | None,
    de: float | None,
    coverage: float | None,
) -> tuple[str, str]:
    """Return (Positive|Negative|Neutral, short reason) for RBI repo rate hike impact."""
    s = (sym or "").upper()
    if s in NON_EQUITY_SYMS:
        return "Neutral", "Index / Commodity"
    if s in INSURERS:
        return "Positive", "Higher reinvestment yields"
    if s in CASA_BANKS or (deposits_cr or 0.0) > 0:
        if equity_cr is not None and equity_cr <= 0:
            return "Negative", "Negative equity"
        return "Positive", "CASA loan repricing tailwind"
    if equity_cr is None and de is None:
        return "Neutral", "Fundamentals pending"
    if equity_cr is not None and equity_cr <= 0:
        return "Negative", "Negative equity with debt"
    if de is None:
        return "Neutral", "D/E unavailable"
    if de >= 2.0:
        return "Negative", f"Heavy leverage / NBFC (D/E {de:.2f}x)"
    if de >= 1.2:
        return "Negative", f"High debt burden (D/E {de:.2f}x)"
    if de >= 0.8 and coverage is not None and coverage < 3.0:
        return "Negative", f"Tight interest cover ({coverage:.1f}x)"
    if de <= 0.35:
        return "Positive", f"Cash-rich / low debt (D/E {de:.2f}x)"
    cov_str = f", {coverage:.1f}x cov" if coverage is not None else ""
    return "Neutral", f"Manageable debt (D/E {de:.2f}x{cov_str})"


class _ScreenerSectionParser(HTMLParser):
    """Lightweight stdlib HTML parser for Screener.in balance-sheet and P&L tables."""

    def __init__(self, target_ids: set[str]) -> None:
        super().__init__(convert_charrefs=True)
        self.target_ids = target_ids
        self.sections: dict[str, dict[str, float]] = {k: {} for k in target_ids}
        self._active_id: str | None = None
        self._section_depth = 0
        self._in_tr = False
        self._in_td = False
        self._row_cells: list[str] = []
        self._td_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "section":
            if self._active_id is not None:
                self._section_depth += 1
            else:
                attr_map = dict(attrs)
                sec_id = attr_map.get("id")
                if sec_id in self.target_ids:
                    self._active_id = sec_id
                    self._section_depth = 1
        elif self._active_id is not None:
            if tag == "tr":
                self._in_tr = True
                self._row_cells = []
            elif tag == "td" and self._in_tr:
                self._in_td = True
                self._td_parts = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "td" and self._in_td:
            self._row_cells.append("".join(self._td_parts).strip())
            self._in_td = False
        elif tag == "tr" and self._in_tr:
            if self._active_id is not None and self._row_cells:
                lbl = self._row_cells[0].rstrip(" +").strip()
                raw = (self._row_cells[-1] or "0").replace(",", "").strip()
                if lbl:
                    try:
                        self.sections[self._active_id][lbl] = float(raw or 0.0)
                    except ValueError:
                        pass
            self._in_tr = False
            self._row_cells = []
        elif tag == "section" and self._active_id is not None:
            self._section_depth -= 1
            if self._section_depth <= 0:
                self._active_id = None
                self._section_depth = 0
                self._in_tr = False
                self._in_td = False

    def handle_data(self, data: str) -> None:
        if self._in_td:
            s = data.strip()
            if s:
                self._td_parts.append(s)


def _parse_screener_tables(html: str) -> tuple[dict[str, float], dict[str, float]]:
    parser = _ScreenerSectionParser({"balance-sheet", "profit-loss"})
    parser.feed(html)
    parser.close()
    return parser.sections["balance-sheet"], parser.sections["profit-loss"]


_SCREENER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,*/*",
}


def _http_get_screener(url: str, session: Any = None) -> tuple[int, str]:
    if session is not None:
        r = session.get(url, timeout=8)
        if r.status_code == 429:
            time.sleep(2.0)
            r = session.get(url, timeout=8)
        return int(r.status_code), r.text
    try:
        import requests
        r = requests.get(url, headers=_SCREENER_HEADERS, timeout=8)
        if r.status_code == 429:
            time.sleep(2.0)
            r = requests.get(url, headers=_SCREENER_HEADERS, timeout=8)
        return int(r.status_code), r.text
    except ImportError:
        req = Request(url, headers=_SCREENER_HEADERS)
        with urlopen(req, timeout=8) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")


def fetch_screener_fundamentals(sym: str, session: Any = None) -> dict[str, Any] | None:
    """Fetch Balance Sheet Debt, Equity, Deposits and P&L Coverage from Screener.in."""
    q = quote(sym.upper(), safe="-")
    bs: dict[str, float] = {}
    pl: dict[str, float] = {}
    for suffix in ("consolidated/", ""):
        try:
            code, body = _http_get_screener(f"https://www.screener.in/company/{q}/{suffix}", session=session)
            if code != 200:
                continue
            bs_cand, pl_cand = _parse_screener_tables(body)
            if (bs_cand.get("Equity Capital", 0.0) != 0.0 or bs_cand.get("Reserves", 0.0) != 0.0):
                bs, pl = bs_cand, pl_cand
                break
        except Exception:
            continue

    if not bs:
        return None

    eq = round(bs.get("Equity Capital", 0.0) + bs.get("Reserves", 0.0), 2)
    debt = round(bs.get("Borrowings", bs.get("Borrowing", 0.0)), 2)
    deposits = round(bs.get("Deposits", 0.0), 2)
    de = round(debt / eq, 2) if eq > 0 else None

    op_profit = pl.get("Operating Profit", pl.get("Financing Profit"))
    interest = pl.get("Interest")
    cov = None
    if op_profit is not None and interest is not None and interest > 0:
        cov = round(op_profit / interest, 2)

    return {
        "symbol": sym.upper(),
        "debt_cr": debt,
        "equity_cr": eq,
        "deposits_cr": deposits,
        "debt_to_equity": de,
        "op_profit_cr": round(op_profit, 2) if op_profit is not None else None,
        "interest_cr": round(interest, 2) if interest is not None else None,
        "interest_coverage": cov,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _start_refresh_bg(symbols: list[str], force: bool = False) -> bool:
    with _refresh_lock:
        if _refresh_state["running"]:
            return False
        _refresh_state["running"] = True
        _refresh_state["done"] = 0
        _refresh_state["total"] = len(symbols)
        _refresh_state["current"] = ""
        _refresh_state["last_error"] = None

    def _worker():
        sess = None
        try:
            import requests
            sess = requests.Session()
            sess.headers.update(_SCREENER_HEADERS)
        except ImportError:
            sess = None
        try:
            with sqlite3.connect(_get_db_path(), timeout=15.0) as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                _ensure_tables(conn)
                existing = {
                    r[0]: r[1]
                    for r in conn.execute("SELECT symbol, equity_cr FROM fno_fundamentals").fetchall()
                }
                targets = [
                    s for s in symbols
                    if s not in NON_EQUITY_SYMS and (force or existing.get(s) is None)
                ]
                _refresh_state["total"] = len(targets)
                for idx, sym in enumerate(targets, 1):
                    _refresh_state["current"] = sym
                    item = fetch_screener_fundamentals(sym, session=sess)
                    if item:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO fno_fundamentals (
                                symbol, debt_cr, equity_cr, deposits_cr, debt_to_equity,
                                op_profit_cr, interest_cr, interest_coverage, source, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'screener', ?)
                            """,
                            (
                                item["symbol"], item["debt_cr"], item["equity_cr"], item["deposits_cr"],
                                item["debt_to_equity"], item["op_profit_cr"], item["interest_cr"],
                                item["interest_coverage"], item["updated_at"],
                            ),
                        )
                        if idx % 10 == 0 or idx == len(targets):
                            conn.commit()
                    _refresh_state["done"] = idx
                    time.sleep(0.35)
                conn.commit()
                sync_day = today_ist()
                conn.execute(
                    "INSERT OR REPLACE INTO ta_meta (key, value) VALUES ('last_eod_sync_date', ?)",
                    (sync_day,),
                )
                conn.commit()
                _refresh_state["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                _refresh_state["last_eod_sync_date"] = sync_day
        except Exception as exc:
            _refresh_state["last_error"] = str(exc)
            log.warning(f"[TechAnalysis] Fundamentals refresh error: {exc}")
        finally:
            with _refresh_lock:
                _refresh_state["running"] = False
                _refresh_state["current"] = ""

    threading.Thread(target=_worker, daemon=True, name="TechAnalysisScreenerWorker").start()
    return True


def _get_live_spot_overlay() -> dict[str, dict[str, Any]]:
    """Read live Spot LTP / Spot% from in-memory futures buildup cache without Kite calls."""
    try:
        import server as srv
        with srv._fut_buildup_lock:
            cached = srv._fut_buildup_cache.get("data") or {}
        return {
            str(s.get("symbol") or "").upper(): s
            for s in cached.get("stocks", [])
            if s.get("symbol")
        }
    except Exception:
        return {}


@tech_analysis_bp.route("/board", methods=["GET"])
def get_tech_analysis_board():
    try:
        today_str = today_ist()
        after_hours = _is_after_hours()
        last_eod_date = None
        with sqlite3.connect(_get_db_path(), timeout=10.0) as conn:
            conn.row_factory = sqlite3.Row
            _ensure_tables(conn)

            meta_row = conn.execute(
                "SELECT value FROM ta_meta WHERE key = 'last_eod_sync_date'"
            ).fetchone()
            if meta_row and meta_row["value"]:
                last_eod_date = str(meta_row["value"])

            sess_row = conn.execute(
                """
                SELECT session_date FROM vol_imbalance_history
                WHERE interval = 'day'
                GROUP BY session_date
                HAVING COUNT(*) >= 50
                ORDER BY session_date DESC
                LIMIT 1
                """
            ).fetchone()
            if not sess_row:
                sess_row = conn.execute(
                    "SELECT MAX(session_date) AS session_date FROM vol_imbalance_history WHERE interval = 'day'"
                ).fetchone()
            session_date = sess_row["session_date"] if sess_row and sess_row["session_date"] else None

            tech_rows = []
            if session_date:
                tech_rows = conn.execute(
                    """
                    SELECT symbol, close, chg_pct, rsi, rsi_status, macd, macd_hist, macd_status, adx
                    FROM vol_imbalance_history
                    WHERE interval = 'day' AND session_date = ?
                    ORDER BY symbol ASC
                    """,
                    (session_date,),
                ).fetchall()

            fund_rows = conn.execute("SELECT * FROM fno_fundamentals").fetchall()
            fund_map = {str(r["symbol"]).upper(): dict(r) for r in fund_rows}

            live_map = _get_live_spot_overlay()
            equity_syms = [str(r["symbol"]).upper() for r in tech_rows if str(r["symbol"]).upper() not in NON_EQUITY_SYMS]

            # One-time daily refresh ONLY after market hours (never during market hours or pre-open)
            is_testing = bool(current_app and current_app.config.get("TESTING"))
            needs_daily_sync = (
                after_hours
                and not is_testing
                and bool(equity_syms)
                and last_eod_date != today_str
            )
            if needs_daily_sync:
                conn.execute(
                    "INSERT OR REPLACE INTO ta_meta (key, value) VALUES ('last_eod_sync_date', ?)",
                    (today_str,),
                )
                conn.commit()
                last_eod_date = today_str
                _refresh_state["last_eod_sync_date"] = today_str
                _start_refresh_bg(equity_syms, force=True)

        stocks = []
        for r in tech_rows:
            sym = str(r["symbol"] or "").upper()
            if sym in NON_EQUITY_SYMS:
                continue
            live = live_map.get(sym, {})
            spot_ltp = live.get("ltp") if live.get("ltp") else r["close"]
            spot_pct = live.get("spot_chg_pct") if live.get("spot_chg_pct") is not None else r["chg_pct"]
            rsi_val = round(float(r["rsi"]), 1) if r["rsi"] is not None else None
            macd_val = round(float(r["macd"]), 2) if r["macd"] is not None else None
            macd_hist_val = round(float(r["macd_hist"]), 2) if r["macd_hist"] is not None else None

            f = fund_map.get(sym, {})
            debt_cr = f.get("debt_cr")
            equity_cr = f.get("equity_cr")
            deposits_cr = f.get("deposits_cr")
            de_val = f.get("debt_to_equity")
            cov_val = f.get("interest_coverage")

            impact, reason = _classify_repo_impact(sym, equity_cr, deposits_cr, de_val, cov_val)
            stocks.append({
                "symbol": sym,
                "spot_ltp": round(float(spot_ltp or 0.0), 2),
                "spot_pct": round(float(spot_pct or 0.0), 2),
                "rsi": rsi_val,
                "rsi_zone": _classify_rsi_zone(rsi_val),
                "macd": macd_val,
                "macd_hist": macd_hist_val,
                "macd_status": r["macd_status"] or "—",
                "debt_cr": debt_cr,
                "equity_cr": equity_cr,
                "debt_to_equity": de_val,
                "interest_coverage": cov_val,
                "repo_impact": impact,
                "repo_reason": reason,
                "fund_updated_at": f.get("updated_at"),
            })

        refresh_info = dict(_refresh_state)
        refresh_info["after_hours"] = after_hours
        if last_eod_date:
            refresh_info["last_eod_sync_date"] = last_eod_date

        return jsonify({
            "session_date": session_date,
            "count": len(stocks),
            "cached_fundamentals": len(fund_map),
            "stocks": stocks,
            "refresh": refresh_info,
        })
    except Exception as exc:
        log.error(f"[TechAnalysis] Board error: {exc}")
        return jsonify({"error": str(exc), "stocks": [], "refresh": dict(_refresh_state)}), 500


@tech_analysis_bp.route("/refresh", methods=["POST"])
def trigger_tech_analysis_refresh():
    try:
        body = request.get_json(silent=True) or {}
        force = bool(body.get("force", True))
        with sqlite3.connect(_get_db_path(), timeout=10.0) as conn:
            _ensure_tables(conn)
            rows = conn.execute(
                "SELECT DISTINCT symbol FROM vol_imbalance_history WHERE interval = 'day' ORDER BY symbol ASC"
            ).fetchall()
        syms = [str(r[0]).upper() for r in rows if str(r[0]).upper() not in NON_EQUITY_SYMS]
        started = _start_refresh_bg(syms, force=force)
        return jsonify({"ok": True, "started": started, "refresh": dict(_refresh_state)})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@tech_analysis_bp.route("/status", methods=["GET"])
def get_tech_analysis_status():
    return jsonify(dict(_refresh_state))


_ta_eod_scheduler_started = False
_ta_eod_scheduler_lock = threading.Lock()


def start_ta_eod_scheduler() -> None:
    """Start daemon thread that refreshes TechAnalysis D/E once per day after market hours."""
    global _ta_eod_scheduler_started
    with _ta_eod_scheduler_lock:
        if _ta_eod_scheduler_started:
            return
        _ta_eod_scheduler_started = True

    def _scheduler_loop():
        while True:
            try:
                if _is_after_hours():
                    today_str = today_ist()
                    with sqlite3.connect(_get_db_path(), timeout=10.0) as conn:
                        _ensure_tables(conn)
                        meta_row = conn.execute(
                            "SELECT value FROM ta_meta WHERE key = 'last_eod_sync_date'"
                        ).fetchone()
                        last_eod = str(meta_row[0]) if meta_row and meta_row[0] else None
                        if last_eod != today_str:
                            rows = conn.execute(
                                "SELECT DISTINCT symbol FROM vol_imbalance_history WHERE interval = 'day' ORDER BY symbol ASC"
                            ).fetchall()
                            syms = [str(r[0]).upper() for r in rows if str(r[0]).upper() not in NON_EQUITY_SYMS]
                            if syms:
                                conn.execute(
                                    "INSERT OR REPLACE INTO ta_meta (key, value) VALUES ('last_eod_sync_date', ?)",
                                    (today_str,),
                                )
                                conn.commit()
                                _refresh_state["last_eod_sync_date"] = today_str
                                _start_refresh_bg(syms, force=True)
            except Exception as exc:
                log.warning(f"[TechAnalysis EOD] Scheduler error: {exc}")
            time.sleep(60)

    threading.Thread(target=_scheduler_loop, daemon=True, name="TechAnalysisEODScheduler").start()
