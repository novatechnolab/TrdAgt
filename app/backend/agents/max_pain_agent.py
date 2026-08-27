"""
Max Pain & Directional Alignment Agent for TradeSignal Agentic Framework.
Periodically scans near-month option chains from OI Spurt Scanner feed, evaluates
ATM strike vs Max Pain deviation, classifies Layer 1 Futures Buildup, calculates
multi-factor conviction scores, generates institutional thesis reads, and emits
signals to 'signals/maxpain_deviation'.
"""

import logging
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
import statistics

from .base_agent import BaseAgent

logger = logging.getLogger(__name__)

BUILDUP_ABBR = {
    "Long Buildup": "LB",
    "Short Covering": "SC",
    "Long Unwinding": "LU",
    "Short Buildup": "SB",
    "Flat": "Flat",
    "–": "–",
}


class MaxPainAgent(BaseAgent):
    """
    Autonomous domain agent for Max Pain Deviation & Directional Alignment.
    Runs on a 30-minute interval cycle during market hours or on-demand via bus.
    """

    def __init__(
        self,
        name: str = "MaxPainAgent",
        bus=None,
        cache_ttl_seconds: int = 1800,  # 30 minutes
    ):
        super().__init__(name=name, bus=bus)
        self.cache_ttl = cache_ttl_seconds
        self._lock = threading.RLock()
        self._cached_matrix: List[Dict[str, Any]] = []
        self._cached_counts: Dict[str, int] = {
            "strong_up": 0,
            "strong_down": 0,
            "high_achieve": 0,
            "total": 0,
        }
        self._cached_median_pcr: float = 0.60
        self._last_fetch_ts: float = 0.0
        self._last_fetch_iso: str = ""
        self._is_scanning = False

    def on_start(self):
        """Initialize agent subscriptions on start."""
        logger.info(f"[{self.name}] Started with {self.cache_ttl}s (30m) cache TTL.")
        if self.bus:
            # Subscribe to on-demand calculation requests
            self.bus.subscribe("requests/maxpain_deviation", self)

    def handle_message(self, message: Any):
        """Handle incoming bus message envelopes."""
        if isinstance(message, dict) and message.get("topic") == "requests/maxpain_deviation":
            force = message.get("payload", {}).get("force", False)
            self.run_scan(force=force)

    def on_tick(self):
        """
        Periodic tick callback.
        Checks if 30-minute cache has expired during market hours and triggers scan.
        """
        now = time.time()
        if now - self._last_fetch_ts >= self.cache_ttl:
            try:
                from session_utils import is_market_hours
                # Auto-refresh if market open or if first run has not completed
                if is_market_hours() or self._last_fetch_ts == 0:
                    self.run_scan(force=False)
            except Exception as e:
                logger.warning(f"[{self.name}] Error checking market hours on tick: {e}")

    def evaluate_directional_alignment(self, item: Dict[str, Any], median_pcr: float) -> Dict[str, Any]:
        """
        Evaluates quantitative directional scoring rules:
          1. Direction (UP, DOWN, PIN)
          2. Achievability Filter (HIGH <=1%, MEDIUM <=2.5%, LOW >2.5%)
          3. Buildup Alignment (ALIGNED +2, CONTRA -2, NEUTRAL 0)
          4. Dynamic PCR Confirmation (CONFIRMS +1, CONTRA -1)
          5. OI Spurt Kicker (+1 for >=20% in aligned direction)
          6. Conviction (STRONG >=4, MODERATE 2-3, WEAK 0-1, CONTRA <0)
          7. Institutional Thesis Text
        """
        spread_pct = float(item.get("spread_pct", 0.0))
        buildup = str(item.get("fut_buildup", "Flat"))
        pcr = float(item.get("pcr")) if item.get("pcr") is not None else 0.0
        oi_spurt = float(item.get("oi_spurt_pct", 0.0))

        # 1. Direction
        if spread_pct > 0:
            direction = "UP"
        elif spread_pct < 0:
            direction = "DOWN"
        else:
            direction = "PIN"

        # 2. Achievability Filter
        abs_spread = abs(spread_pct)
        if abs_spread <= 1.0:
            achievability = "HIGH"
            achieve_pts = 2
        elif abs_spread <= 2.5:
            achievability = "MEDIUM"
            achieve_pts = 1
        else:
            achievability = "LOW"
            achieve_pts = 0

        # 3. Buildup Alignment
        if direction == "UP":
            if buildup in ("LB", "SC"):
                buildup_align = "ALIGNED"
                buildup_pts = 2
            elif buildup in ("SB", "LU"):
                buildup_align = "CONTRA"
                buildup_pts = -2
            else:
                buildup_align = "NEUTRAL"
                buildup_pts = 0
        elif direction == "DOWN":
            if buildup in ("SB", "LU"):
                buildup_align = "ALIGNED"
                buildup_pts = 2
            elif buildup in ("LB", "SC"):
                buildup_align = "CONTRA"
                buildup_pts = -2
            else:
                buildup_align = "NEUTRAL"
                buildup_pts = 0
        else:
            buildup_align = "NEUTRAL"
            buildup_pts = 0

        # 4. PCR Confirmation
        if direction == "UP":
            if pcr >= median_pcr:
                pcr_status = "CONFIRMS"
                pcr_pts = 1
            else:
                pcr_status = "CONTRA"
                pcr_pts = -1
        elif direction == "DOWN":
            if pcr <= median_pcr:
                pcr_status = "CONFIRMS"
                pcr_pts = 1
            else:
                pcr_status = "CONTRA"
                pcr_pts = -1
        else:
            pcr_status = "NEUTRAL"
            pcr_pts = 0

        # 5. OI Spurt kicker
        kicker_pts = 1 if (oi_spurt >= 20.0 and buildup_align == "ALIGNED") else 0

        # 6. Score & Conviction Bucketing
        if achievability == "LOW":
            score = achieve_pts
            conviction = "WEAK"
            read = f"Gap too wide ({spread_pct:+.2f}%), unlikely to close by expiry"
        else:
            score = achieve_pts + buildup_pts + pcr_pts + kicker_pts
            if score >= 4:
                conviction = "STRONG"
            elif score in (2, 3):
                conviction = "MODERATE"
            elif score in (0, 1):
                conviction = "WEAK"
            else:
                conviction = "CONTRA"

            # 7. Generate Plain-English contextual read
            reasons = []
            if buildup_align == "ALIGNED":
                if kicker_pts > 0:
                    reasons.append(f"Aligned + huge OI spurt ({oi_spurt:.1f}%)")
                else:
                    reasons.append("Aligned")
            elif buildup_align == "CONTRA":
                reasons.append(f"Buildup contra ({buildup})")

            if achievability == "HIGH":
                reasons.append("achievable gap")
            elif achievability == "MEDIUM":
                if pcr_status == "CONFIRMS" and pcr > 1.0:
                    reasons.append("strong PCR confirmation despite wider gap")
                elif pcr_status == "CONFIRMS":
                    reasons.append("moderate conviction")
                else:
                    reasons.append("PCR mixed")

            if pcr_status == "CONFIRMS" and "strong PCR" not in " ".join(reasons) and "moderate" not in " ".join(reasons):
                if direction == "DOWN" and pcr < 0.55:
                    reasons.append("low PCR reinforces")
                elif direction == "UP" and pcr > 0.65:
                    reasons.append("healthy PCR")

            read = ", ".join(reasons).capitalize() if reasons else "Neutral positioning"

        result = dict(item)
        result.update({
            "direction": direction,
            "achievability": achievability,
            "buildup_align": buildup_align,
            "pcr_status": pcr_status,
            "score": score,
            "conviction": conviction,
            "read": read,
        })
        return result

    def run_scan(self, force: bool = False) -> List[Dict[str, Any]]:
        """
        Execute full scan across OI Spurt universe, compute Max Pain deviation,
        and update in-memory cache.
        """
        now = time.time()
        with self._lock:
            if not force and self._cached_matrix and (now - self._last_fetch_ts < self.cache_ttl):
                return self._cached_matrix
            if self._is_scanning:
                return self._cached_matrix
            self._is_scanning = True

        try:
            logger.info(f"[{self.name}] Starting Max Pain deviation scan...")
            from oi_spurt_routes import (
                _get_kite,
                fetch_oi_spurt,
                get_ltp_and_pivots,
                get_option_chain,
                compute_max_pain_cached,
                compute_pcr,
            )
            from server import _classify_fut_buildup

            kite = _get_kite()
            if not kite:
                logger.error(f"[{self.name}] Kite connection not available.")
                return self._cached_matrix

            spurts, source, err = fetch_oi_spurt(min_pct=0.0)
            if err:
                logger.error(f"[{self.name}] fetch_oi_spurt error: {err}")
                return self._cached_matrix

            raw_items: List[Dict[str, Any]] = []
            for item in spurts:
                sym = item.get("symbol", "")
                if not sym:
                    continue
                try:
                    ltp, price_change_pct, pivots, pivot_source, prev_close, open_gap_pct, perr = get_ltp_and_pivots(kite, sym)
                    if not ltp or ltp <= 0:
                        continue

                    chain, expiry, futures_oi, futures_oi_prev, futures_ltp, futures_prev_close, cerr = get_option_chain(kite, sym)
                    if not chain:
                        continue

                    chain_sorted = sorted(chain, key=lambda r: r["strike"])
                    atm_idx = min(range(len(chain_sorted)), key=lambda i: abs(chain_sorted[i]["strike"] - ltp))
                    atm_strike = chain_sorted[atm_idx]["strike"]

                    max_pain = compute_max_pain_cached(sym, expiry, chain) if chain else None
                    if max_pain is None:
                        continue

                    pcr = compute_pcr(chain)

                    # Layer 1 Futures Buildup
                    f_oi = futures_oi or 0
                    f_oi_prev = futures_oi_prev or f_oi
                    f_oi_chg_pct = ((f_oi - f_oi_prev) / f_oi_prev * 100) if f_oi_prev > 0 else item.get("oi_change_pct", 0.0)
                    f_price_chg = (
                        ((futures_ltp - futures_prev_close) / futures_prev_close * 100)
                        if (futures_ltp and futures_prev_close and futures_prev_close > 0)
                        else price_change_pct
                    )

                    raw_buildup = _classify_fut_buildup(f_oi_chg_pct, f_price_chg, symbol=sym)
                    buildup_code = BUILDUP_ABBR.get(raw_buildup, raw_buildup)

                    diff = max_pain - atm_strike
                    diff_pct = round((diff / atm_strike) * 100, 2)
                    pain_bias = "Max Pain > ATM" if diff > 0 else ("ATM > Max Pain" if diff < 0 else "ATM == Max Pain")

                    raw_items.append({
                        "symbol": sym,
                        "spot_ltp": round(ltp, 2),
                        "atm_strike": atm_strike,
                        "max_pain": max_pain,
                        "spread_pts": round(diff, 2),
                        "spread_pct": diff_pct,
                        "pain_bias": pain_bias,
                        "fut_buildup": buildup_code,
                        "oi_spurt_pct": round(item.get("oi_change_pct", 0), 2),
                        "pcr": round(pcr, 3) if pcr is not None else None,
                        "expiry": expiry,
                    })
                except Exception:
                    continue

            # Dynamic median PCR
            valid_pcrs = [r["pcr"] for r in raw_items if r["pcr"] is not None and r["pcr"] > 0]
            median_pcr = round(statistics.median(valid_pcrs), 2) if valid_pcrs else 0.60

            # Evaluate each item
            evaluated = [self.evaluate_directional_alignment(r, median_pcr) for r in raw_items]
            evaluated.sort(key=lambda x: (x["score"], abs(x["spread_pct"])), reverse=True)

            counts = {
                "strong_up": len([r for r in evaluated if r["direction"] == "UP" and r["conviction"] in ("STRONG", "MODERATE") and r["buildup_align"] == "ALIGNED"]),
                "strong_down": len([r for r in evaluated if r["direction"] == "DOWN" and r["conviction"] in ("STRONG", "MODERATE") and r["buildup_align"] == "ALIGNED"]),
                "high_achieve": len([r for r in evaluated if r["achievability"] == "HIGH"]),
                "total": len(evaluated),
            }

            now_iso = datetime.now().strftime("%I:%M %p")
            with self._lock:
                self._cached_matrix = evaluated
                self._cached_counts = counts
                self._cached_median_pcr = median_pcr
                self._last_fetch_ts = time.time()
                self._last_fetch_iso = now_iso

            # Publish event to MessageBus
            if self.bus:
                self.send(
                    topic="signals/maxpain_deviation",
                    payload={
                        "count": len(evaluated),
                        "counts": counts,
                        "median_pcr": median_pcr,
                        "fetched_at": now_iso,
                        "agent": self.name,
                    }
                )

            logger.info(f"[{self.name}] Scan complete: {len(evaluated)} instruments evaluated (Median PCR: {median_pcr}).")
            return evaluated

        except Exception as e:
            logger.exception(f"[{self.name}] Error running Max Pain scan: {e}")
            return self._cached_matrix
        finally:
            with self._lock:
                self._is_scanning = False

    def get_latest_deviation_matrix(self, force: bool = False) -> Dict[str, Any]:
        """Thread-safe API accessor for web routes."""
        now = time.time()
        with self._lock:
            needs_scan = force or (not self._cached_matrix) or (now - self._last_fetch_ts >= self.cache_ttl)

        if needs_scan:
            self.run_scan(force=force)

        with self._lock:
            age = int(time.time() - self._last_fetch_ts) if self._last_fetch_ts > 0 else 0
            return {
                "ok": True,
                "data": list(self._cached_matrix),
                "counts": dict(self._cached_counts),
                "median_pcr": self._cached_median_pcr,
                "count": len(self._cached_matrix),
                "cache_age_seconds": age,
                "next_refresh_seconds": max(0, self.cache_ttl - age),
                "fetched_at": self._last_fetch_iso,
            }
