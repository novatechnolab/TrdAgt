"""
Instrument index and fast (<50ms) server-side search over instruments in tradesignal_cache.db.
Strictly read-only on tradesignal_cache.db; optional in-memory rows can be injected for tests
or supplemented with MCX instruments when available.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from datetime import date, datetime
from typing import Any

from orderflow_engines.config import (
    INDEX_ROOT_MAP,
    SEARCH_CAPS_DEFAULT,
    SEARCH_CAPS_FILTERED,
    STRIKE_STEPS,
    TRADESIGNAL_DB_PATH,
)

log = logging.getLogger("OrderFlowInstruments")

MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
MONTH_ABBR = ["", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
TYPE_WORDS = {
    "ce": "CE",
    "pe": "PE",
    "fut": "FUT",
    "idx": "IDX",
    "index": "IDX",
    "eq": "EQ",
    "mcx": "MCX",
}
CATEGORY_RANK = {"IDX": 0, "FUT": 1, "OPT": 2, "EQ": 3, "COM": 4}
EXP_CODE_RE = re.compile(r"^(\d{2})(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)$")
NUM_RE = re.compile(r"^\d+(\.\d+)?$")


def _parse_date(exp_str: Any) -> date | None:
    if isinstance(exp_str, date):
        return exp_str
    if not exp_str:
        return None
    s = str(exp_str).strip()[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        return None


def _derive_category(exchange: str, segment: str, itype: str) -> str:
    ex = (exchange or "").upper()
    seg = (segment or "").upper()
    it = (itype or "").upper()
    if seg == "INDICES":
        return "IDX"
    if ex == "MCX":
        return "COM"
    if it == "FUT" or seg.endswith("-FUT"):
        return "FUT"
    if it in ("CE", "PE") or seg.endswith("-OPT"):
        return "OPT"
    return "EQ"


def _derive_underlying(tradingsymbol: str, name: str, category: str) -> str:
    sym_u = (tradingsymbol or "").upper().strip()
    if category == "IDX":
        return INDEX_ROOT_MAP.get(sym_u, sym_u)
    if category == "EQ":
        return sym_u
    nm = (name or "").upper().strip()
    return nm or sym_u


def enrich_rows(raw_rows: list[dict[str, Any]], spot_map: dict[str, float] | None = None) -> list[dict[str, Any]]:
    """Convert raw Kite/DB instrument rows into normalized searchable dicts."""
    spots = spot_map or {}
    # Find which underlyings have derivatives
    fno_underlyings: set[str] = set()
    for r in raw_rows:
        ex = (r.get("exchange") or "").upper()
        seg = (r.get("segment") or "").upper()
        if ex in ("NFO", "BFO") or seg.endswith("-FUT") or seg.endswith("-OPT"):
            u = (r.get("name") or r.get("tradingsymbol") or "").upper().strip()
            if u:
                fno_underlyings.add(u)

    enriched: list[dict[str, Any]] = []
    for r in raw_rows:
        token = int(r["instrument_token"])
        ex = (r.get("exchange") or "").upper()
        seg = (r.get("segment") or "").upper()
        sym = (r.get("tradingsymbol") or "").strip()
        name = (r.get("name") or "").strip()
        itype = (r.get("instrument_type") or "").upper()
        lot = int(r.get("lot_size") or 0)
        tick = float(r.get("tick_size") or 0.05)
        strike = float(r.get("strike") or 0.0)
        exp_date = _parse_date(r.get("expiry"))
        cat = _derive_category(ex, seg, itype)
        underlying = _derive_underlying(sym, name, cat)
        is_fno = underlying in fno_underlyings or cat in ("FUT", "OPT", "COM")
        spot = float(r.get("last_price") or spots.get(underlying) or spots.get(sym.upper()) or 0.0)

        exp_key = exp_date.year * 10000 + exp_date.month * 100 + exp_date.day if exp_date else 0
        exp_month = exp_date.month if exp_date else 0
        if exp_date:
            mon_title = MONTH_ABBR[exp_date.month].capitalize()
            exp_txt = f"{exp_date.day} {mon_title} {exp_date.year}"
            fc = f"{exp_date.year % 100:02d}{MONTH_ABBR[exp_date.month]}"
        else:
            exp_txt = ""
            fc = ""

        # Labels & badges (section 4.4 rule 7)
        if cat == "IDX":
            label = sym
            sublabel = f"{ex} · index, no volume, order flow from its future"
            badge = "IDX"
            disp = sym
        elif cat == "EQ":
            label = sym
            sublabel = f"{ex} · {name or sym}" + (" · F&O eligible" if is_fno else "")
            badge = "EQ"
            disp = sym
        elif itype == "FUT" or seg.endswith("-FUT"):
            disp = f"{underlying} {fc} FUT" if fc else sym
            label = disp
            sublabel = f"{ex} · lot {lot} · expires {exp_txt}" if exp_txt else f"{ex} · lot {lot}"
            badge = "MCX FUT" if ex == "MCX" else "FUT"
        else:
            # Option (CE/PE)
            strike_str = str(int(strike)) if abs(strike - round(strike)) < 1e-6 else str(strike)
            short_exp = f"{exp_date.day} {MONTH_ABBR[exp_date.month].capitalize()}" if exp_date else ""
            disp = f"{underlying} {strike_str} {itype}"
            label = f"{disp} · {short_exp}" if short_exp else disp
            sublabel = f"{ex} · lot {lot} · expires {exp_txt}" if exp_txt else f"{ex} · lot {lot}"
            badge = f"MCX {itype}" if ex == "MCX" else itype

        search_text = f"{sym} {disp} {label} {name} {underlying}".lower()
        enriched.append(
            {
                "token": token,
                "symbol": sym,
                "name": name,
                "exchange": ex,
                "segment": seg,
                "itype": itype,
                "category": cat,
                "expiry": exp_date.isoformat() if exp_date else "",
                "exp_key": exp_key,
                "exp_month": exp_month,
                "strike": strike,
                "lot": lot,
                "tick": tick if tick > 0 else 0.05,
                "underlying": underlying,
                "fno": is_fno,
                "spot": spot,
                "label": label,
                "sublabel": sublabel,
                "badge": badge,
                "search_text": search_text,
            }
        )
    return enriched


class InstrumentCatalog:
    """In-memory indexed catalog loaded read-only from tradesignal_cache.db (or injected list)."""

    def __init__(self, db_path: str | None = None, rows: list[dict[str, Any]] | None = None) -> None:
        self._db_path = db_path or TRADESIGNAL_DB_PATH
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] = []
        self._by_token: dict[int, dict[str, Any]] = {}
        self._by_symbol: dict[str, dict[str, Any]] = {}
        self._by_underlying: dict[str, list[dict[str, Any]]] = {}
        self._loaded_at: float = 0.0
        if rows is not None:
            self.load_from_rows(rows)

    def load_from_rows(self, raw_rows: list[dict[str, Any]], spot_map: dict[str, float] | None = None) -> int:
        enriched = enrich_rows(raw_rows, spot_map=spot_map)
        by_token: dict[int, dict[str, Any]] = {}
        by_symbol: dict[str, dict[str, Any]] = {}
        by_underlying: dict[str, list[dict[str, Any]]] = {}
        for item in enriched:
            tok = item["token"]
            by_token[tok] = item
            sym_u = item["symbol"].upper()
            # Prefer NSE over BSE for cash symbol fallback
            if sym_u not in by_symbol or item["exchange"] in ("NSE", "NFO", "MCX"):
                by_symbol[sym_u] = item
            by_underlying.setdefault(item["underlying"], []).append(item)

        with self._lock:
            self._items = enriched
            self._by_token = by_token
            self._by_symbol = by_symbol
            self._by_underlying = by_underlying
            self._loaded_at = time.time()
        return len(enriched)

    def ensure_loaded(self, force: bool = False) -> int:
        with self._lock:
            already = bool(self._items) and not force and (time.time() - self._loaded_at < 3600)
        if already:
            return len(self._items)

        try:
            uri = f"file:{self._db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT instrument_token, exchange, tradingsymbol, name, segment,
                           lot_size, instrument_type, expiry, strike
                    FROM instruments
                    WHERE segment IN ('INDICES', 'NFO-FUT', 'NFO-OPT', 'BFO-FUT', 'BFO-OPT', 'MCX-FUT', 'MCX-OPT')
                       OR (exchange IN ('NSE', 'BSE') AND instrument_type IN ('EQ', ''))
                    """
                ).fetchall()
            ]
            # Load latest cached prev close / last close if available for strike proximity sorting
            spot_map: dict[str, float] = {}
            try:
                for sr in conn.execute("SELECT symbol, prev_close FROM first_hour_baselines").fetchall():
                    if sr["symbol"] and sr["prev_close"]:
                        spot_map[str(sr["symbol"]).upper()] = float(sr["prev_close"])
            except Exception:
                pass
            conn.close()
            return self.load_from_rows(rows, spot_map=spot_map)
        except Exception as e:
            log.warning("[OrderFlowInstruments] Failed to load instruments from %s: %s", self._db_path, e)
            return len(self._items)

    def get_by_token(self, token: int) -> dict[str, Any] | None:
        self.ensure_loaded()
        with self._lock:
            return self._by_token.get(int(token))

    def get_by_symbol(self, symbol: str) -> dict[str, Any] | None:
        self.ensure_loaded()
        with self._lock:
            return self._by_symbol.get((symbol or "").upper().strip())

    def get_latest_option_expiry(self, underlying: str, today_date: date | None = None) -> dict[str, Any] | None:
        """Return nearest upcoming option expiry ({expiry, label, dte}) for an F&O underlying."""
        self.ensure_loaded()
        u = (underlying or "").upper().strip()
        today = today_date or date.today()
        today_key = today.year * 10000 + today.month * 100 + today.day
        with self._lock:
            cands = list(self._by_underlying.get(u, []))
        opts = [
            c for c in cands
            if c["category"] in ("OPT", "COM")
            and c["itype"] in ("CE", "PE")
            and c["exp_key"] >= today_key
            and c["expiry"]
        ]
        if not opts:
            return None
        opts.sort(key=lambda x: x["exp_key"])
        nearest = opts[0]
        exp_d = _parse_date(nearest["expiry"])
        dte = (exp_d - today).days if exp_d else 0
        mon_txt = MONTH_ABBR[exp_d.month].capitalize() if exp_d else ""
        return {
            "expiry": nearest["expiry"],
            "label": f"{exp_d.day} {mon_txt}" if exp_d else nearest["expiry"],
            "dte": max(0, dte),
        }

    def get_linked_future(self, index_token: int, today_date: date | None = None) -> dict[str, Any] | None:
        """For an IDX instrument, return the nearest non-expired FUT of its underlying."""
        meta = self.get_by_token(index_token)
        if not meta or meta["category"] != "IDX":
            return None
        today = today_date or date.today()
        today_key = today.year * 10000 + today.month * 100 + today.day
        with self._lock:
            cands = list(self._by_underlying.get(meta["underlying"], []))
        futs = [
            c for c in cands
            if c["category"] in ("FUT", "COM")
            and (c["itype"] == "FUT" or str(c["segment"]).endswith("-FUT"))
            and (c["exp_key"] == 0 or c["exp_key"] >= today_key)
        ]
        if not futs:
            return None
        futs.sort(key=lambda x: (x["exp_key"] or 99999999, x["symbol"]))
        return futs[0]

    def get_strike_step(self, underlying: str, fallback_symbol: str = "") -> float:
        u = (underlying or "").upper().strip()
        if u in STRIKE_STEPS:
            return float(STRIKE_STEPS[u])
        for k, v in STRIKE_STEPS.items():
            if k in fallback_symbol.upper():
                return float(v)
        self.ensure_loaded()
        with self._lock:
            cands = list(self._by_underlying.get(u, []))
        strikes = sorted({float(c["strike"]) for c in cands if c["category"] in ("OPT", "COM") and c["strike"] > 0})
        if len(strikes) >= 2:
            diffs = [round(strikes[i + 1] - strikes[i], 4) for i in range(len(strikes) - 1) if strikes[i + 1] > strikes[i]]
            if diffs:
                return min(diffs)
        return 0.0

    def search(
        self,
        query: str,
        limit: int = 20,
        today_date: date | None = None,
        spot_only: bool = True,
    ) -> dict[str, Any]:
        """
        Server-side search over instruments.
        When spot_only=True (default for Spot Chart mode), returns Indices & Equities only
        (no contract-level strikes/futures clutter) annotated with their latest option expiry.
        """
        self.ensure_loaded()
        toks = [t for t in (query or "").strip().lower().split() if t]
        if not toks:
            return {"groups": [], "none": False}

        type_filter: str | None = None
        month_filter: int = 0
        strike_filter: float | None = None
        text_toks: list[str] = []

        for t in toks:
            if t in TYPE_WORDS:
                type_filter = TYPE_WORDS[t]
            elif t in MONTHS:
                month_filter = MONTHS[t]
            elif EXP_CODE_RE.match(t):
                m_str = EXP_CODE_RE.match(t).group(2)
                month_filter = MONTHS[m_str]
            elif NUM_RE.match(t) and float(t) >= 100:
                strike_filter = float(t)
            else:
                text_toks.append(t)

        today = today_date or date.today()
        today_key = today.year * 10000 + today.month * 100 + today.day

        with self._lock:
            items = self._items

        hits: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        t0 = text_toks[0] if text_toks else ""
        seen_spot_syms: set[str] = set()

        # Pass 1 ordering score
        candidates: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        for r in items:
            if spot_only and r["category"] not in ("IDX", "EQ"):
                continue
            exp_key = r["exp_key"]
            if exp_key and exp_key < today_key:
                continue
            hay = r["search_text"]
            if text_toks and not all(tt in hay for tt in text_toks):
                continue
            if not spot_only:
                if type_filter in ("CE", "PE") and r["itype"] != type_filter:
                    continue
                if type_filter == "FUT" and not (r["itype"] == "FUT" or str(r["segment"]).endswith("-FUT")):
                    continue
                if type_filter == "MCX" and r["exchange"] != "MCX":
                    continue
            if type_filter == "IDX" and r["category"] != "IDX":
                continue
            if type_filter == "EQ" and r["category"] != "EQ":
                continue
            if not spot_only and month_filter and r["exp_month"] != month_filter:
                continue
            if not spot_only and strike_filter is not None and abs(r["strike"] - strike_filter) > 1e-6:
                continue

            sc = 10
            sym_l = r["symbol"].lower()
            lbl_l = r["label"].lower()
            u_l = r["underlying"].lower()
            name_l = r["name"].lower()
            if t0:
                if sym_l == t0 or lbl_l == t0:
                    sc = 100
                elif u_l == t0:
                    sc = 80
                elif sym_l.startswith(t0):
                    sc = 60
                elif name_l.startswith(t0):
                    sc = 40

            # In spot_only mode: NSE ahead of BSE, F&O-eligible ahead of cash-only
            ex_rank = 0 if r["exchange"] == "NSE" else 1
            fno_rank = 0 if r["fno"] else 1
            is_opt = 1 if r["itype"] in ("CE", "PE") else 0
            strike_dist = abs(r["strike"] - r["spot"]) if (r["strike"] > 0 and r["spot"] > 0) else -1.0
            sort_key = (
                -sc,
                CATEGORY_RANK.get(r["category"], 9),
                ex_rank,
                fno_rank,
                is_opt,
                exp_key if exp_key else 0,
                strike_dist,
                lbl_l,
            )
            candidates.append((sort_key, r))

        candidates.sort(key=lambda x: x[0])

        # Deduplicate dual-listed NSE/BSE equities in spot_only mode unless 'bse' explicitly queried
        bse_explicit = "bse" in text_toks
        for sort_key, r in candidates:
            if spot_only and r["category"] == "EQ" and not bse_explicit:
                k = r["symbol"].upper()
                if k in seen_spot_syms:
                    continue
                seen_spot_syms.add(k)
            hits.append((sort_key, r))

        filtered = (strike_filter is not None) or (type_filter is not None)
        caps = SEARCH_CAPS_FILTERED if filtered else SEARCH_CAPS_DEFAULT
        if spot_only:
            caps = {"IDX": 8, "EQ": 15, "FUT": 0, "OPT": 0, "COM": 0}

        group_defs = [
            ("Indices", "IDX"),
            ("Equities & F&O Stocks", "EQ") if spot_only else ("Futures", "FUT"),
        ]
        if not spot_only:
            group_defs = [
                ("Indices", "IDX"),
                ("Futures", "FUT"),
                ("Options", "OPT"),
                ("Equities", "EQ"),
                ("Commodities (MCX)", "COM"),
            ]

        groups: list[dict[str, Any]] = []
        for g_name, cat in group_defs:
            matched = [h[1] for h in hits if h[1]["category"] == cat]
            if not matched:
                continue
            cap = min(limit, caps[cat]) if limit > 0 else caps[cat]
            shown = matched[:cap]
            more = len(matched) - len(shown)
            hint = (
                f"{more} more matching symbols. Type more letters to narrow."
                if (more > 0 and spot_only)
                else (
                    f'{more} more. Add a strike or month to narrow, for example "nifty 24800 ce".'
                    if more > 0
                    else ""
                )
            )
            out_items = []
            for x in shown:
                opt_exp = self.get_latest_option_expiry(x["underlying"], today_date=today) if x["fno"] else None
                if spot_only:
                    if x["category"] == "IDX":
                        badge = "IDX"
                        sub = f"{x['exchange']} · Index Spot" + (f" · Opt Exp {opt_exp['label']} ({opt_exp['dte']} DTE)" if opt_exp else "")
                    else:
                        badge = "F&O" if x["fno"] else "EQ"
                        sub = f"{x['exchange']} · {x['name'] or x['symbol']}" + (f" · Opt Exp {opt_exp['label']} ({opt_exp['dte']} DTE)" if opt_exp else " · Cash Equity")
                else:
                    badge = x["badge"]
                    sub = x["sublabel"]
                out_items.append(
                    {
                        "token": x["token"],
                        "symbol": x["symbol"],
                        "label": x["label"],
                        "sublabel": sub,
                        "badge": badge,
                        "exchange": x["exchange"],
                        "category": x["category"],
                        "underlying": x["underlying"],
                        "tick": x["tick"],
                        "lot": x["lot"],
                        "fno": x["fno"],
                        "opt_expiry": opt_exp,
                    }
                )
            groups.append({"name": g_name, "hint": hint, "items": out_items})
        return {"groups": groups, "none": len(groups) == 0}


_catalog_singleton: InstrumentCatalog | None = None
_catalog_lock = threading.Lock()


def get_catalog() -> InstrumentCatalog:
    global _catalog_singleton
    with _catalog_lock:
        if _catalog_singleton is None:
            _catalog_singleton = InstrumentCatalog()
        return _catalog_singleton
