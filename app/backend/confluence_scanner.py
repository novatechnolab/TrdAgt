"""
confluence_scanner.py — OI Confluence Scanner Core Logic (Isolated Module)

Pure logic module — no Flask, no server.py imports.
All data passed in as parameters for full testability in isolation.

Confluence Rules (Strict — Zero Tolerance on Disqualifying Buildups):

🟢 Bullish (all 3 gates must pass):
  Gate 1 — Futures:   LB or SC  (disqualify: SB, LU)
  Gate 2 — CE ≥ ATM:  LB or SC  (disqualify: ANY SB or LU on any checked strike)
  Gate 3 — PE ≤ ATM:  SB        (disqualify: ANY SC or LB on any checked strike)

🔴 Bearish (all 3 gates must pass):
  Gate 1 — Futures:   SB or LU  (disqualify: LB, SC)
  Gate 2 — CE ≥ ATM:  SB or LU  (disqualify: ANY SC or LB on any checked strike)
  Gate 3 — PE ≤ ATM:  SC or LB  (disqualify: ANY SB on any checked strike)

Grade Matrix (6 qualifying combos — everything else = Neutral, not shown):
  Fut LB + CE SC + PE SB → Grade A — Strong Bullish
  Fut LB + CE LB + PE SB → Grade B — Medium Bullish
  Fut SC + CE SC + PE SB → Grade B — Squeeze Bullish
  Fut SB + CE SB + PE SC → Grade A — Strong Bearish
  Fut SB + CE SB + PE LB → Grade B — Medium Bearish
  Fut LU + CE SB + PE SC → Grade B — Unwind Bearish
"""

import logging
import time

log = logging.getLogger("ConfluenceScanner")

# ── Buildup label constants ──────────────────────────────────────────────────
LB = "Long Buildup"
SC = "Short Covering"
SB = "Short Buildup"
LU = "Long Unwinding"

# Number of strikes to check above/below ATM (ATM + N OTM each side)
N_STRIKES_EACH_SIDE = 10

# ── Grade matrix (ordered — first match wins) ────────────────────────────────
_GRADE_MATRIX = [
    # (fut_buildup, ce_signal, pe_signal, grade, label, bias)
    (LB, SC, SB, "A", "Strong Bullish",  "Bullish"),
    (LB, LB, SB, "B", "Medium Bullish",  "Bullish"),
    (SC, SC, SB, "B", "Squeeze Bullish", "Bullish"),
    (SB, SB, SC, "A", "Strong Bearish",  "Bearish"),
    (SB, SB, LB, "B", "Medium Bearish",  "Bearish"),
    (LU, SB, SC, "B", "Unwind Bearish",  "Bearish"),
]

# ── Disqualifying buildups per gate ─────────────────────────────────────────
_BULL_CE_DISQ  = {SB, LU}   # Any of these on any CE strike ≥ ATM → not bullish
_BULL_PE_DISQ  = {SC, LB}   # Any of these on any PE strike ≤ ATM → not bullish
_BEAR_CE_DISQ  = {SC, LB}   # Any of these on any CE strike ≥ ATM → not bearish
_BEAR_PE_DISQ  = {SB}       # Any of these on any PE strike ≤ ATM → not bearish

_BULL_FUT_VALID = {LB, SC}
_BEAR_FUT_VALID = {SB, LU}


def _buildup_label(oi_chg: float, price_chg: float) -> str:
    """Classify a single strike's buildup from OI change and price change."""
    oi_up    = oi_chg   > 0
    price_up = price_chg > 0

    if abs(oi_chg) < 0.5:      # noise floor — too small to classify
        return "flat"
    if oi_up and price_up:     return LB
    if oi_up and not price_up: return SB
    if not oi_up and price_up: return SC
    return LU


def classify_ce_pe_buildup(chain_rows: list, spot_ltp: float, n: int = N_STRIKES_EACH_SIDE) -> dict:
    """
    Given a flat option chain (list of dicts with strike, ce_oi_chg, ce_ltp,
    ce_prev_ltp, pe_oi_chg, pe_ltp, pe_prev_ltp), classify the dominant CE
    buildup at/above ATM and PE buildup at/below ATM within the ATM +- N window.
    """
    if not chain_rows or spot_ltp <= 0:
        return {
            "ce_dominant": "N/A", "pe_dominant": "N/A",
            "ce_labels_raw": [], "pe_labels_raw": [],
            "ce_strikes_checked": 0, "pe_strikes_checked": 0,
        }

    # Sort strikes ascending
    sorted_rows = sorted(chain_rows, key=lambda r: r["strike"])
    strikes     = [r["strike"] for r in sorted_rows]
    atm_strike  = min(strikes, key=lambda s: abs(s - spot_ltp))
    atm_idx     = strikes.index(atm_strike)

    # CE side: ATM + next N-1 strikes ABOVE
    ce_rows = sorted_rows[atm_idx: atm_idx + n]
    # PE side: ATM + next N-1 strikes BELOW
    pe_start = max(0, atm_idx - (n - 1))
    pe_rows  = sorted_rows[pe_start: atm_idx + 1]

    def _label_row_ce(r):
        oi_chg    = r.get("ce_oi_chg", 0) or 0
        ltp       = r.get("ce_ltp", 0) or 0
        prev_ltp  = r.get("ce_prev_ltp", 0) or 0
        price_chg = ltp - prev_ltp
        return _buildup_label(oi_chg, price_chg)

    def _label_row_pe(r):
        oi_chg    = r.get("pe_oi_chg", 0) or 0
        ltp       = r.get("pe_ltp", 0) or 0
        prev_ltp  = r.get("pe_prev_ltp", 0) or 0
        price_chg = ltp - prev_ltp
        return _buildup_label(oi_chg, price_chg)

    ce_labels = [_label_row_ce(r) for r in ce_rows]
    pe_labels = [_label_row_pe(r) for r in pe_rows]

    def _dominant(labels):
        """Return most frequent non-flat label, or 'flat'."""
        counts = {}
        for lbl in labels:
            if lbl != "flat":
                counts[lbl] = counts.get(lbl, 0) + 1
        if not counts:
            return "flat"
        return max(counts, key=counts.get)

    return {
        "ce_dominant":        _dominant(ce_labels),
        "pe_dominant":        _dominant(pe_labels),
        "ce_labels_raw":      ce_labels,
        "pe_labels_raw":      pe_labels,
        "ce_strikes_checked": len(ce_rows),
        "pe_strikes_checked": len(pe_rows),
    }


def apply_confluence_rules(fut_buildup: str, ce_signal: str, pe_signal: str,
                           ce_labels_raw: list, pe_labels_raw: list) -> dict | None:
    """
    Apply strict gate logic then grade matrix.
    Gate: zero tolerance on disqualifying buildups.
    Returns grade dict or None.
    """
    fut = fut_buildup.strip() if fut_buildup else ""

    # ── Bullish branch ──────────────────────────────────────────────────────
    if fut in _BULL_FUT_VALID:
        if ce_signal not in ("Long Buildup", "Short Covering"):
            return None
        if any(lbl in _BULL_CE_DISQ for lbl in ce_labels_raw):
            return None
        if pe_signal not in ("Short Buildup",):
            return None
        if any(lbl in _BULL_PE_DISQ for lbl in pe_labels_raw):
            return None

    # ── Bearish branch ──────────────────────────────────────────────────────
    elif fut in _BEAR_FUT_VALID:
        if ce_signal not in ("Short Buildup", "Long Unwinding"):
            return None
        if any(lbl in _BEAR_CE_DISQ for lbl in ce_labels_raw):
            return None
        if pe_signal not in ("Short Covering", "Long Buildup"):
            return None
        if any(lbl in _BEAR_PE_DISQ for lbl in pe_labels_raw):
            return None

    else:
        return None  # Futures = flat or unknown → Neutral

    # ── Grade matrix ────────────────────────────────────────────────────────
    for (f, ce, pe, grade, label, bias) in _GRADE_MATRIX:
        if fut == f and ce_signal == ce and pe_signal == pe:
            return {"grade": grade, "label": label, "bias": bias}

    return None


def fetch_option_chain_atm(kite, symbol: str, spot_ltp: float, window: int = N_STRIKES_EACH_SIDE) -> list:
    """
    Lightweight, focused option chain fetcher strictly for ATM +- window strikes.
    - Uses local SQLite db_instruments (zero Kite instrument API calls).
    - Fetches quotes only for ATM +- window strikes (max 21 strikes, ~42 contracts).
    - NEVER touches oi_spurt_routes or _baseline_queue. Zero performance impact.
    """
    if not kite or spot_ltp <= 0:
        return []

    try:
        import datetime
        from collections import defaultdict
        from db_instruments import get_cached_instruments

        exchange = "BFO" if symbol.upper() in ("SENSEX", "BANKEX") else "NFO"
        instruments = get_cached_instruments(exchange)
        opts = [i for i in instruments if i.get("name") == symbol and i.get("instrument_type") in ("CE", "PE")]
        if not opts:
            return []

        today_d = datetime.date.today()
        valid_expiries = sorted(e for e in set(i.get("expiry") for i in opts if i.get("expiry")) if e >= today_d)
        if not valid_expiries:
            return []

        nearest = valid_expiries[0]
        chain_instr = [i for i in opts if i.get("expiry") == nearest]
        all_strikes = sorted(set(i["strike"] for i in chain_instr if isinstance(i.get("strike"), (int, float))))
        if not all_strikes:
            return []

        atm_strike = min(all_strikes, key=lambda s: abs(s - spot_ltp))
        atm_idx    = all_strikes.index(atm_strike)
        start_idx  = max(0, atm_idx - window)
        end_idx    = min(len(all_strikes), atm_idx + window + 1)
        selected_strikes = set(all_strikes[start_idx:end_idx])

        filtered_instr = [i for i in chain_instr if i["strike"] in selected_strikes]
        ts_list = [f"{exchange}:{i['tradingsymbol']}" for i in filtered_instr]
        if not ts_list:
            return []

        quotes = kite.quote(ts_list)
        if not quotes:
            return []

        # Batch lookup EOD OI baseline from SQLite for precise daily OI change
        baseline_map = {}
        try:
            import sqlite3, os
            db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tradesignal_cache.db")
            if os.path.exists(db_path):
                ts_symbols = [inst["tradingsymbol"] for inst in filtered_instr]
                placeholders = ",".join("?" * len(ts_symbols))
                conn = sqlite3.connect(db_path)
                cur = conn.cursor()
                cur.execute(
                    f"SELECT tradingsymbol, eod_oi FROM options_eod_baseline WHERE date = ? AND tradingsymbol IN ({placeholders})",
                    [today_d.isoformat()] + ts_symbols
                )
                baseline_map = dict(cur.fetchall())
                conn.close()
        except Exception:
            pass

        by_strike = defaultdict(dict)
        for inst in filtered_instr:
            ts   = f"{exchange}:{inst['tradingsymbol']}"
            q    = quotes.get(ts, {})
            oi   = int(q.get("oi", 0) or 0)
            ltp  = float(q.get("last_price", 0) or 0)
            prev = float(q.get("ohlc", {}).get("close") or q.get("close_price") or 0.0)
            prev_oi = baseline_map.get(inst["tradingsymbol"], 0)
            oi_chg = (oi - prev_oi) if prev_oi > 0 else int(q.get("oi_day_change", 0) or 0)
            by_strike[inst["strike"]][inst["instrument_type"]] = {
                "ltp": ltp,
                "prev_ltp": prev,
                "oi": oi,
                "oi_chg": oi_chg,
            }

        rows = []
        for strike in sorted(by_strike.keys()):
            ce = by_strike[strike].get("CE", {})
            pe = by_strike[strike].get("PE", {})
            rows.append({
                "strike":      strike,
                "ce_ltp":      ce.get("ltp", 0),
                "ce_prev_ltp": ce.get("prev_ltp", 0),
                "ce_oi_chg":   ce.get("oi_chg", 0),
                "pe_ltp":      pe.get("ltp", 0),
                "pe_prev_ltp": pe.get("prev_ltp", 0),
                "pe_oi_chg":   pe.get("oi_chg", 0),
            })
        return rows
    except Exception as e:
        log.debug(f"[{symbol}] fetch_option_chain_atm failed: {e}")
        return []


def scan_all_stocks(fut_cache_stocks: list, kite, spurt_history: dict = None,
                    spurt_lock = None, chain_signal_sem = None, get_option_chain_fn = None) -> list:
    """
    Iterate over stocks in the futures buildup cache.
    Applies Gate 1 pre-filter immediately, queries only ATM +- 10 strikes,
    applies strict confluence gates and grade matrix.
    """
    results = []

    for stock in fut_cache_stocks:
        symbol      = stock.get("symbol", "")
        fut_buildup = stock.get("buildup", "")
        spot_ltp    = float(stock.get("ltp", 0) or 0)

        if not symbol or not fut_buildup or spot_ltp <= 0:
            continue

        # ── Gate 1 Pre-Filter: skip immediately if Futures buildup is not directional ──
        if fut_buildup not in _BULL_FUT_VALID and fut_buildup not in _BEAR_FUT_VALID:
            continue

        # ── Fast path: use _spurt_history live ticks if available ──────────
        chain_rows = None
        if spurt_history and spurt_lock:
            try:
                with spurt_lock:
                    ticks = list(spurt_history.get(symbol, []))
                if len(ticks) >= 2:
                    t_cur = ticks[-1]
                    t_prv = ticks[-2]
                    strike_keys = [s for s in t_cur.get("strikes", {}) if isinstance(s, (int, float))]
                    if strike_keys:
                        chain_rows = []
                        for strike in strike_keys:
                            cur_s = t_cur["strikes"][strike]
                            prv_s = t_prv["strikes"].get(strike, {})
                            chain_rows.append({
                                "strike":      strike,
                                "ce_oi_chg":   cur_s.get("ce_oi", 0) - prv_s.get("ce_oi", 0),
                                "ce_ltp":      cur_s.get("ce_ltp", 0),
                                "ce_prev_ltp": prv_s.get("ce_ltp", 0),
                                "pe_oi_chg":   cur_s.get("pe_oi", 0) - prv_s.get("pe_oi", 0),
                                "pe_ltp":      cur_s.get("pe_ltp", 0),
                                "pe_prev_ltp": prv_s.get("pe_ltp", 0),
                            })
            except Exception as e:
                log.debug(f"[{symbol}] spurt_history read error: {e}")

        # ── Focused Path: fetch only ATM +- 10 strikes via dedicated fetcher ──
        if not chain_rows and kite:
            if chain_signal_sem:
                try:
                    acquired = chain_signal_sem.acquire(blocking=True, timeout=1.5)
                    if acquired:
                        try:
                            chain_rows = fetch_option_chain_atm(kite, symbol, spot_ltp, window=N_STRIKES_EACH_SIDE)
                        finally:
                            chain_signal_sem.release()
                except Exception as e:
                    log.debug(f"[{symbol}] option chain fetch error: {e}")
            else:
                chain_rows = fetch_option_chain_atm(kite, symbol, spot_ltp, window=N_STRIKES_EACH_SIDE)

        if not chain_rows:
            continue

        # ── Classify CE/PE buildup on ATM +- 10 strikes ──────────────────
        signals = classify_ce_pe_buildup(chain_rows, spot_ltp, n=N_STRIKES_EACH_SIDE)

        ce_signal    = signals["ce_dominant"]
        pe_signal    = signals["pe_dominant"]
        ce_labels    = signals["ce_labels_raw"]
        pe_labels    = signals["pe_labels_raw"]

        # ── Apply confluence rules ──────────────────────────────────────────
        result = apply_confluence_rules(fut_buildup, ce_signal, pe_signal, ce_labels, pe_labels)
        if result is None:
            continue  # Neutral — not shown

        results.append({
            "symbol":         symbol,
            "spot_chg_pct":   stock.get("spot_chg_pct", 0),
            "fut_ltp":        stock.get("fut_ltp", 0),
            "fut_buildup":    fut_buildup,
            "ce_above_atm":   ce_signal,
            "pe_below_atm":   pe_signal,
            "bias":           result["bias"],
            "grade":          result["grade"],
            "label":          result["label"],
        })

    # Sort: Grade A first, then by absolute % change descending
    results.sort(key=lambda x: (
        0 if x["grade"] == "A" else 1,
        -abs(x["spot_chg_pct"])
    ))
    return results
