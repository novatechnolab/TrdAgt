"""
TractionBoardAgent for TradeSignal Agentic Framework.

Bridges fno_backend EOD metrics (price trend, volume surge, delivery trend)
into the shared MessageBus and maintains a ready-to-serve UI snapshot.

Responsibilities:
  1. Poll fno_backend db at configurable intervals and compute metrics for all symbols.
  2. Publish per-symbol traction signals to 'signals/traction/{symbol}'.
  3. Maintain a thread-safe snapshot dict with:
       - market_pulse : sorted alignment ribbon (for top symbol chips)
       - traction_board: full table rows with badge-ready traction labels
       - divergence_watchlist: price_up_del_down + price_down_del_up buckets
  4. Expose get_snapshot() for the Flask /api/traction-board endpoint.

Design rules (matching existing agents):
  - Zero new business math — all computation delegated to fno_backend.metrics.
  - Only emits a bus signal when a symbol's traction_quadrant CHANGES (no flooding).
  - Falls back gracefully when db has < 5 rows (not enough history).
"""

import logging
import os
import sys
import threading
import time
from datetime import date
from typing import Any, Dict, List, Optional

# Allow import from fno_backend itself when used standalone or from app/backend/agents
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

# Allow reuse of app/backend/agents/base_agent when available
_AGENTS_DIR = os.path.join(_THIS_DIR, "..", "app", "backend", "agents")
_AGENTS_DIR = os.path.abspath(_AGENTS_DIR)
if os.path.isdir(_AGENTS_DIR) and _AGENTS_DIR not in sys.path:
    sys.path.insert(0, _AGENTS_DIR)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Minimal BaseAgent fallback so the file is importable even without the
# app/backend/agents package (e.g. during fno_backend standalone tests).
# ---------------------------------------------------------------------------

try:
    from base_agent import BaseAgent  # type: ignore
    _BASE_IMPORTED = True
except ImportError:
    _BASE_IMPORTED = False

    class BaseAgent:  # type: ignore
        """Thin shim — used only when the full agents package is not on sys.path."""

        def __init__(self, name: str, bus=None, **kwargs):
            self.name = name
            self.bus = bus

        def send(self, topic: str, payload: Dict[str, Any]):
            pass  # no-op without real bus

        def get_info(self) -> Dict[str, Any]:
            return {"name": self.name}


# ---------------------------------------------------------------------------
# Conviction label + colour mappings (match UI badge text exactly)
# ---------------------------------------------------------------------------

_QUADRANT_LABEL: Dict[str, str] = {
    "confirm-up":   "Confirmed \u25b2",
    "confirm-down": "Confirmed \u25bc",
    "div-bear":     "Div \u00b7 Bear trap",
    "div-bull":     "Div \u00b7 Bull trap",
    "none":         "No traction",
}

_SCORE_COLOR: Dict[int, str] = {
    2:  "bullish-strong",
    1:  "bullish-mild",
    0:  "neutral",
    -1: "bearish-mild",
    -2: "bearish-strong",
}

_TREND_ICON: Dict[str, str] = {
    "Uptrend":    "\u25b2",
    "Downtrend":  "\u25bc",
    "Sideways":   "\u2013",
    "Surge":      "\u25b2",
    "Dry-up":     "\u25bc",
    "Normal":     "\u2013",
    "Expanding":  "\u25b2",
    "Contracting": "\u25bc",
    "Stable":     "\u2013",
}


def _trend_badge(label: str) -> Dict[str, str]:
    icon = _TREND_ICON.get(label, "\u2013")
    style = "green" if icon == "\u25b2" else ("red" if icon == "\u25bc" else "neutral")
    return {"icon": icon, "label": label, "style": style}


# ---------------------------------------------------------------------------
# TractionBoardAgent
# ---------------------------------------------------------------------------

class TractionBoardAgent(BaseAgent):
    """
    EOD-cadence agent that computes the 360 degree conviction view for the Traction Board UI.

    poll_interval_s: how often to re-query the db (default 120 s — bhavcopy updates daily).
    Thread-safe snapshot served directly to Flask without re-querying on every request.
    """

    def __init__(
        self,
        name: str = "TractionBoardAgent",
        bus=None,
        period_days: int = 30,
        poll_interval_s: float = 120.0,
    ):
        super().__init__(name=name, bus=bus)
        self.period_days = period_days
        self.poll_interval_s = poll_interval_s

        self._snapshot_lock = threading.RLock()
        self._snapshot: Dict[str, Any] = {}
        self._last_computed: Optional[float] = None

        # Track last emitted quadrant per symbol — emit signal only on transition
        self._last_quadrant: Dict[str, str] = {}
        self.signals_emitted: int = 0

    # ------------------------------------------------------------------
    # Lifecycle hooks (BaseAgent interface)
    # ------------------------------------------------------------------

    def on_start(self):
        logger.info(
            f"[{self.name}] Started. period={self.period_days}d, "
            f"poll_interval={self.poll_interval_s}s."
        )
        self._refresh()  # populate snapshot immediately so first API call doesn't miss

    def on_tick(self):
        """Called every ~200 ms by BaseAgent._run_loop. Refresh at poll_interval cadence."""
        if (
            self._last_computed is None
            or time.time() - self._last_computed >= self.poll_interval_s
        ):
            self._refresh()

    # ------------------------------------------------------------------
    # Core computation (delegates entirely to fno_backend modules)
    # ------------------------------------------------------------------

    def _refresh(self):
        """Re-query db, compute metrics, update snapshot, emit transition signals."""
        try:
            import config as fno_config
            import db as fno_db
            import metrics as fno_metrics
        except ImportError as exc:
            logger.warning(f"[{self.name}] fno_backend import failed: {exc}")
            return

        try:
            conn = fno_db.get_conn()
        except Exception as exc:
            logger.warning(f"[{self.name}] DB connection failed: {exc}")
            return

        raw_results: List[Dict[str, Any]] = []
        try:
            for symbol, sym_name in fno_config.SYMBOLS:
                rows = fno_db.get_series(conn, symbol, self.period_days)
                m = fno_metrics.compute_metrics(symbol, sym_name, rows, self.period_days)
                if m:
                    raw_results.append(m)
        finally:
            conn.close()

        if not raw_results:
            logger.debug(f"[{self.name}] No results — db may be empty or not yet seeded.")
            return

        snapshot = self._build_snapshot(raw_results)

        with self._snapshot_lock:
            self._snapshot = snapshot
            self._last_computed = time.time()

        self._emit_transition_signals(raw_results)

        logger.info(
            f"[{self.name}] Snapshot refreshed — "
            f"{len(raw_results)} symbols, period={self.period_days}d."
        )

    def _build_snapshot(self, results: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Transform raw compute_metrics dicts into a UI-ready snapshot."""

        # -- Market Pulse ribbon: sorted by |score| desc, then alphabetical --
        market_pulse = sorted(
            [
                {
                    "symbol": m["symbol"],
                    "score":  m["score"],
                    "color":  _SCORE_COLOR.get(m["score"], "neutral"),
                }
                for m in results
            ],
            key=lambda x: (-abs(x["score"]), x["symbol"]),
        )

        # -- Full board rows --
        board_rows = []
        for m in results:
            q = m.get("quadrant", "none")
            score = m.get("score", 0)
            board_rows.append({
                "symbol":        m["symbol"],
                "name":          m["name"],
                "price":         m["price"],
                "chgPct":        m["chg"],
                "priceTrend":    _trend_badge(m["priceTrend"]),
                "volRatio":      m["volRatio"],
                "volTrend":      _trend_badge(m["volTrend"]),
                "delPct":        m["delPct"],
                "delTrend":      _trend_badge(m["delTrend"]),
                "delChangePts":  m["delChangePts"],
                "delRank":       m["delRank"],
                "score":         score,
                "scoreColor":    _SCORE_COLOR.get(score, "neutral"),
                "quadrant":      q,
                "tractionLabel": _QUADRANT_LABEL.get(q, "No traction"),
                "sparkline":     m.get("sparkline", []),
            })

        # Sort: highest |score| first; ties → alphabetical
        board_rows.sort(key=lambda x: (-abs(x["score"]), x["symbol"]))

        # -- Divergence Watchlist --
        price_up_del_down: List[Dict[str, Any]] = []
        price_down_del_up: List[Dict[str, Any]] = []

        for m in results:
            chg   = m.get("chg", 0) or 0
            delta = m.get("delChangePts") or 0

            if chg > 0 and delta < 0:
                price_up_del_down.append({
                    "symbol":   m["symbol"],
                    "chgPct":   round(chg, 2),
                    "delDelta": round(delta, 1),
                    "label":    "Price Up \u00b7 Del Down",
                })
            elif chg < 0 and delta > 0:
                price_down_del_up.append({
                    "symbol":   m["symbol"],
                    "chgPct":   round(chg, 2),
                    "delDelta": round(delta, 1),
                    "label":    "Price Down \u00b7 Del Up",
                })

        # Most extreme divergence first
        price_up_del_down.sort(key=lambda x: x["delDelta"])      # most negative delta first
        price_down_del_up.sort(key=lambda x: -x["delDelta"])     # most positive delta first

        return {
            "generatedAt": date.today().isoformat(),
            "periodDays":  self.period_days,
            "count":       len(results),
            "marketPulse": market_pulse,
            "tractionBoard": board_rows,
            "divergenceWatchlist": {
                "priceUpDelDown": price_up_del_down,
                "priceDownDelUp": price_down_del_up,
            },
        }

    def _emit_transition_signals(self, results: List[Dict[str, Any]]):
        """Publish signals to MessageBus only when quadrant changes per symbol."""
        now = time.time()
        for m in results:
            symbol = m["symbol"]
            new_q  = m.get("quadrant", "none")
            prev_q = self._last_quadrant.get(symbol, "")

            if new_q == prev_q:
                continue

            self._last_quadrant[symbol] = new_q
            self.signals_emitted += 1

            direction = (
                "BULLISH"  if m["score"] > 0 else
                "BEARISH"  if m["score"] < 0 else
                "NEUTRAL"
            )
            payload = {
                "symbol":        symbol,
                "quadrant":      new_q,
                "tractionLabel": _QUADRANT_LABEL.get(new_q, "No traction"),
                "score":         m["score"],
                "direction":     direction,
                "price":         m["price"],
                "chgPct":        m["chg"],
                "delPct":        m.get("delPct"),
                "delChangePts":  m.get("delChangePts"),
                "setup_type":    f"TRACTION_{new_q.upper().replace('-', '_')}",
                "agent_name":    self.name,
                "timestamp":     now,
            }
            self.send(topic=f"signals/traction/{symbol}", payload=payload)
            logger.info(
                f"[{self.name}] Quadrant transition {symbol}: "
                f"'{prev_q}' -> '{new_q}' (score={m['score']})"
            )

    # ------------------------------------------------------------------
    # Public API consumed by Flask
    # ------------------------------------------------------------------

    def get_snapshot(self) -> Dict[str, Any]:
        """Return latest computed snapshot dict (thread-safe, non-blocking)."""
        with self._snapshot_lock:
            return dict(self._snapshot)

    def force_refresh(self) -> Dict[str, Any]:
        """Force an immediate recompute and return the updated snapshot."""
        self._refresh()
        return self.get_snapshot()

    def get_info(self) -> Dict[str, Any]:
        """Extend base diagnostics with traction-specific metrics."""
        base = super().get_info()
        base.update({
            "period_days":      self.period_days,
            "poll_interval_s":  self.poll_interval_s,
            "last_computed":    self._last_computed,
            "signals_emitted":  self.signals_emitted,
            "snapshot_symbols": self._snapshot.get("count", 0),
        })
        return base


# ---------------------------------------------------------------------------
# Standalone usage: run agent in a background thread without full Orchestrator
# ---------------------------------------------------------------------------

_standalone_agent: Optional[TractionBoardAgent] = None
_standalone_lock = threading.Lock()


def get_or_create_agent(period_days: int = 30, poll_interval_s: float = 120.0) -> TractionBoardAgent:
    """
    Return (or lazily create) a module-level singleton TractionBoardAgent.
    Used by fno_backend/app.py so the agent starts with Flask and keeps
    the snapshot warm across requests.
    """
    global _standalone_agent
    with _standalone_lock:
        if _standalone_agent is None:
            _standalone_agent = TractionBoardAgent(
                period_days=period_days,
                poll_interval_s=poll_interval_s,
            )
            _standalone_agent.start()
            logger.info("[traction_board_agent] Standalone agent started.")
        return _standalone_agent
