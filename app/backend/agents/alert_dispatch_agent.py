"""
Alert Dispatch Agent for TradeSignal Agentic Framework.
Centralized router for all outward alerts (Telegram, Socket.IO web dashboards).
Enforces cross-scanner deduplication, symbol cooldowns, and high-conviction priority escalation.
"""

import logging
import queue
import threading
import time
from typing import Any, Dict, Optional
from .base_agent import BaseAgent

logger = logging.getLogger(__name__)


class AlertDispatchAgent(BaseAgent):
    """
    Autonomous agent handling alert deduplication, cooldowns, Telegram routing, and dashboard broadcasts.
    """

    def __init__(
        self,
        name: str = "AlertDispatchAgent",
        bus=None,
        telegram_token: Optional[str] = None,
        telegram_chat_id: Optional[str] = None,
        discord_webhook_url: Optional[str] = None,
        cooldown_seconds: float = 900.0,  # 15-minute symbol cooldown
        enforce_market_hours: bool = True
    ):
        super().__init__(name=name, bus=bus)
        self.telegram_token = telegram_token
        self.telegram_chat_id = telegram_chat_id
        self.discord_webhook_url = (discord_webhook_url or "").replace('discordapp.com', 'discord.com') or None
        self.cooldown_seconds = cooldown_seconds
        self.enforce_market_hours = enforce_market_hours
        self._explicit_credentials = (telegram_token is not None or telegram_chat_id is not None or discord_webhook_url is not None)
        self.symbol_last_alert: Dict[str, float] = {}  # symbol -> timestamp of last dispatch
        self.dispatched_alerts: Dict[str, Any] = {}
        self.alerts_dispatched_count = 0
        self.alerts_suppressed_count = 0
        self.socketio = None

    def attach_socketio(self, socketio):
        """Attach Socket.IO server instance for real-time web dashboard emission."""
        if socketio is None:
            logger.warning(f"[{self.name}] attach_socketio called with None — skipping.")
            return
        self.socketio = socketio
        logger.info(f"[{self.name}] Socket.IO attached for real-time alert broadcasting.")

    def on_start(self):
        """Subscribe to all validated prediction and system alert topics."""
        if self.bus:
            self.bus.subscribe("alerts/#", self)
            logger.info(f"[{self.name}] Subscribed to 'alerts/#'.")

    def _run_loop(self):
        """
        Fix4: Override BaseAgent._run_loop with a tighter 50ms inbox poll.
        Default BaseAgent uses 200ms; for alert dispatch each hop adds latency.
        50ms poll reduces end-to-end alert delivery from ~400ms to ~100ms.
        """
        try:
            self.on_start()
        except Exception as e:
            logger.exception(f"Error in [{self.name}] on_start: {e}")
            from .base_agent import AgentStatus
            self.status = AgentStatus.FAILED
            self.last_error = str(e)
            return

        from .base_agent import AgentStatus
        while not self._stop_event.is_set():
            self.last_heartbeat = time.time()
            try:
                try:
                    msg = self.inbox.get(timeout=0.05)  # 50ms — 4× faster than default
                    self.handle_message(msg)
                    self.inbox.task_done()
                except queue.Empty:
                    pass
                self.on_tick()
            except Exception as e:
                self.error_count += 1
                self.last_error = str(e)
                logger.exception(f"Exception in agent [{self.name}] execution loop: {e}")
                if self.error_count > 10:
                    self.status = AgentStatus.FAILED
                    logger.error(f"Agent [{self.name}] failed due to excessive errors.")
                    break

        try:
            self.on_stop()
        except Exception as e:
            logger.exception(f"Error in [{self.name}] on_stop: {e}")

        if self.status != AgentStatus.FAILED:
            self.status = AgentStatus.STOPPED

    def handle_message(self, message: Any):
        """Process incoming alert or signal message."""
        if not hasattr(message, "topic"):
            return

        topic = message.topic
        payload = getattr(message, "payload", {})
        symbol = payload.get("symbol")

        if not symbol:
            return

        # Market hours guard — suppress outward alerts (Telegram, Discord, Socket.IO) when market is closed
        if self.enforce_market_hours:
            try:
                from session_utils import is_market_hours
                if not is_market_hours():
                    self.alerts_suppressed_count += 1
                    logger.debug(f"[{self.name}] Market closed — suppressed outward alert for {symbol}")
                    return
            except Exception:
                pass

        # Prioritize prediction confluence setups over raw scanner pings
        is_prediction = topic.startswith("alerts/prediction")
        is_premgain = topic.startswith("alerts/premgain")
        conviction = payload.get("conviction_score", payload.get("conviction", 60))

        # Deduplication check: Symbol-level cooldown (5m / 300s) suppresses multi-strike bursts for same stock
        now = time.time()
        cooldown_key = symbol
        last_time = self.symbol_last_alert.get(cooldown_key, 0.0)
        elapsed = now - last_time

        # Cooldown duration: 120s (2m) per symbol for PremGain moves, default for predictions
        cooldown_dur = 120.0 if is_premgain else self.cooldown_seconds

        # Priority Escalation: High conviction prediction (>= 85%) bypasses cooldown
        bypass_cooldown = is_prediction and conviction >= 85

        if elapsed < cooldown_dur and not bypass_cooldown:
            self.alerts_suppressed_count += 1
            logger.debug(f"[{self.name}] Suppressed duplicate alert for {cooldown_key} (Cooldown active: {int(elapsed)}s < {int(cooldown_dur)}s)")
            return

        # OI% Guard (PremGain → Telegram & Discord): suppress if abs(Stock OI% change) <= 5%.
        # If oi_chg_pct is None (cache cold / data unavailable), alert is PASSED THROUGH — do not block.
        if is_premgain:
            oi_chg_pct = payload.get("oi_chg_pct")
            if oi_chg_pct is not None and abs(float(oi_chg_pct)) <= 5.0:
                self.alerts_suppressed_count += 1
                logger.info(
                    f"[{self.name}] ⏸️ OI% Guard suppressed {symbol} "
                    f"(oi_chg_pct={oi_chg_pct:.1f}%, threshold=±5%)"
                )
                return

        # Record alert dispatch
        self.symbol_last_alert[cooldown_key] = now
        self.alerts_dispatched_count += 1

        formatted_msg = self._format_telegram_message(topic, payload)
        self.dispatched_alerts[f"{cooldown_key}_{int(now)}"] = {
            "topic": topic,
            "payload": payload,
            "formatted_message": formatted_msg,
            "timestamp": now,
        }

        # Dynamically reload credentials if uninitialized or refreshed
        self._ensure_credentials()

        # Dispatch via Telegram if credentials available (non-blocking)
        if self.telegram_token and self.telegram_chat_id:
            threading.Thread(target=self._send_telegram, args=(formatted_msg,), daemon=True).start()

        # Dispatch via Discord webhook if configured (non-blocking)
        if self.discord_webhook_url:
            threading.Thread(target=self._send_discord, args=(formatted_msg,), daemon=True).start()

        # Broadcast over Socket.IO if attached
        if self.socketio:
            try:
                self.socketio.emit("tradesignal_alert", payload, namespace="/")
            except Exception as e:
                logger.error(f"[{self.name}] Error broadcasting over Socket.IO: {e}")

        logger.info(f"[{self.name}] 🚀 DISPATCHED ALERT for {symbol} | OI: {payload.get('oi_chg_pct')}% (Conviction: {conviction}%, Topic: {topic})")

    def _format_telegram_message(self, topic: str, payload: Dict[str, Any]) -> str:
        """Format rich markdown text for Telegram notifications."""
        if topic.startswith("alerts/premgain"):
            return self._format_premgain_message_static(payload)

        symbol = payload.get("symbol", "N/A")
        direction = payload.get("direction", "NEUTRAL")
        icon = "🚀 BULLISH" if direction == "BULLISH" else ("🔻 BEARISH" if direction == "BEARISH" else "⚠️ ALERT")
        conviction = payload.get("conviction_score", payload.get("conviction", 0))
        ltp = float(payload.get("ltp") or 0.0)
        rationale = payload.get("rationale", payload.get("setup_type", "Signal Triggered"))
        agreeing = payload.get("agreeing_agents", [])
        strike = payload.get("strike")
        expiry = payload.get("expiry")
        target_1 = payload.get("target_1")
        target_2 = payload.get("target_2")
        stop_loss = payload.get("stop_loss")
        market_context = payload.get("market_context")

        lines = [
            f"⚡ *TRADESIGNAL AGENTIC ALERT* | {icon}",
            f"*Symbol:* `{symbol}` | *LTP:* `₹{ltp:.2f}`",
            f"*Conviction Score:* `{conviction}%`",
        ]
        if strike:
            strike_line = f"*Strike:* `{strike}`"
            if expiry:
                strike_line += f" | *Expiry:* `{expiry}`"
            lines.append(strike_line)

        if target_1 or target_2 or stop_loss:
            targets_str = []
            if target_1:
                targets_str.append(f"T1: `{target_1}`")
            if target_2:
                targets_str.append(f"T2: `{target_2}`")
            if stop_loss:
                targets_str.append(f"SL: `{stop_loss}`")
            lines.append(f"*Levels:* {' | '.join(targets_str)}")

        if agreeing:
            lines.append(f"*Confluence Agents:* `{', '.join(agreeing)}`")
        if market_context:
            lines.append(f"*Market Regime:* `{market_context}`")

        lines.append(f"*Rationale:* {rationale}")
        lines.append(f"*Time:* `{time.strftime('%H:%M:%S IST')}`")

        return "\n".join(lines)

    @staticmethod
    def _format_premgain_message_static(payload: Dict[str, Any]) -> str:
        """Format rich markdown text for PremGain spike notifications."""
        symbol = payload.get("symbol", "N/A")
        strike = payload.get("strike", "-")
        opt_type = payload.get("opt_type", "CE")
        is_ce = opt_type == "CE"
        icon = "🚀 BULLISH (CE SPIKE)" if is_ce else "🔻 BEARISH (PE SPIKE)"

        prem_ltp = float(payload.get("ltp") or 0.0)
        old_prem = float(payload.get("old_ltp") or 0.0)
        spike_pct = float(payload.get("premium_spike_pct") or 0.0)
        total_gain = float(payload.get("board_gain_pct") or 0.0)
        spot_ltp = float(payload.get("spot") or 0.0)
        spot_spike = float(payload.get("spot_spike_pct") or 0.0)

        piv = payload.get("cpr_pivot")
        bc = payload.get("cpr_bc")
        tc = payload.get("cpr_tc")
        pdh = payload.get("pdh")
        pdl = payload.get("pdl")

        fut_buildup = payload.get("futures_buildup") or "—"
        oi_chg = payload.get("oi_chg_pct")
        oi_str = f"{'+' if oi_chg > 0 else ''}{oi_chg:.1f}%" if oi_chg is not None else "—"

        if is_ce:
            cpr_desc = f"Spot ₹{spot_ltp:.1f} ≥ Pivot ₹{piv:.1f}" if piv else "Spot ≥ Pivot"
            if tc and spot_ltp >= tc:
                cpr_desc += f" (Above TC ₹{tc:.1f})"
            if pdh and spot_ltp >= float(pdh):
                day_lvl_desc = f"Spot ₹{spot_ltp:.1f} ≥ PDH ₹{float(pdh):.1f} (PDH: Y)"
            elif pdh:
                day_lvl_desc = f"Spot ₹{spot_ltp:.1f} < PDH ₹{float(pdh):.1f} (PDH: N)"
            else:
                day_lvl_desc = "PDH: —"
        else:
            cpr_desc = f"Spot ₹{spot_ltp:.1f} < BC ₹{bc:.1f}" if bc else "Spot < BC"
            if pdl and spot_ltp <= float(pdl):
                day_lvl_desc = f"Spot ₹{spot_ltp:.1f} ≤ PDL ₹{float(pdl):.1f} (PDL: Y)"
            elif pdl:
                day_lvl_desc = f"Spot ₹{spot_ltp:.1f} > PDL ₹{float(pdl):.1f} (PDL: N)"
            else:
                day_lvl_desc = "PDL: —"

        lines = [
            f"⚡ *TRADESIGNAL PREMGAIN ALERT* | {icon}",
            f"━━━━━━━━━━━━━━━━━━━━",
            f"*Contract:* `{symbol} {strike} {opt_type}`",
            f"*Premium:* `₹{prem_ltp:.2f}` (+{spike_pct:.1f}% Spike | ₹{old_prem:.1f} → ₹{prem_ltp:.1f})",
            f"*Total Gain:* `{'+' if total_gain >= 0 else ''}{total_gain:.1f}%`",
            f"*Spot Price:* `₹{spot_ltp:.2f}` ({'+' if spot_spike >= 0 else ''}{spot_spike:.2f}% in 3m)",
            f"*Future Buildup:* `{fut_buildup}` | *Stock OI:* `{oi_str}`",
            f"*Day Level:* `{day_lvl_desc}`",
            f"*CPR Confluence:* ✅ `{cpr_desc}`",
            f"━━━━━━━━━━━━━━━━━━━━",
            f"*Time:* `{payload.get('time', time.strftime('%H:%M:%S'))} IST`",
        ]
        return "\n".join(lines)

    def _ensure_credentials(self):
        """Dynamically reloads credentials from .env if uninitialized or rotated."""
        if self._explicit_credentials:
            return
        if not self.telegram_token or not self.telegram_chat_id or not self.discord_webhook_url:
            try:
                import os
                from dotenv import load_dotenv
                backend_dir = os.path.dirname(os.path.abspath(__file__))
                candidates = [
                    os.path.normpath(os.path.join(backend_dir, '../../../.env')),
                    os.path.normpath(os.path.join(backend_dir, '../../.env')),
                    os.path.normpath(os.path.join(os.getcwd(), '.env')),
                ]
                for p in candidates:
                    if os.path.isfile(p):
                        load_dotenv(p, override=True)
                if not self.telegram_token:
                    self.telegram_token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip() or None
                if not self.telegram_chat_id:
                    self.telegram_chat_id = os.environ.get('TELEGRAM_CHAT_ID', '').strip() or None
                if not self.discord_webhook_url:
                    self.discord_webhook_url = (os.environ.get('DISCORD_WEBHOOK_URL', '').strip() or '').replace('discordapp.com', 'discord.com') or None
            except Exception as e:
                logger.debug(f"[{self.name}] _ensure_credentials error: {e}")

    def _send_telegram(self, text: str):
        """Internal helper to dispatch text to Telegram Bot API."""
        try:
            import requests
            url = f"https://api.telegram.org/bot{self.telegram_token}/sendMessage"
            data = {"chat_id": self.telegram_chat_id, "text": text, "parse_mode": "Markdown"}
            requests.post(url, data=data, timeout=3.0)
        except Exception as e:
            logger.error(f"[{self.name}] Telegram send failed: {e}")

    def _send_discord(self, text: str):
        """Internal helper to dispatch text to Discord webhook."""
        try:
            import json
            import urllib.request
            payload = json.dumps({
                'content': text[:2000],
                'username': 'TradeSignal Agentic Alerts'
            }).encode('utf-8')
            req = urllib.request.Request(
                self.discord_webhook_url,
                data=payload,
                headers={'Content-Type': 'application/json', 'User-Agent': 'TradeSignalAlerts/1.0'},
                method='POST'
            )
            import ssl
            try:
                import certifi
                ctx = ssl.create_default_context(cafile=certifi.where())
            except ImportError:
                ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
                if not (200 <= resp.status < 300):
                    logger.error(f"[{self.name}] Discord webhook returned {resp.status}")
        except Exception as e:
            logger.error(f"[{self.name}] Discord send failed: {e}")
