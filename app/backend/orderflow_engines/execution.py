"""
Execution Intelligence engine: combines scores from the three independent layers
into a CE/PE trade plan (entry, SL, risk guard, T1/T2, trigger, cancel, option line).
"""

from __future__ import annotations

import re
from typing import Any

from orderflow_engines import avg, fmt0, fmt_score_signed, js_round
from orderflow_engines.config import (
    HIGH_CONF_TOTAL,
    MAX_OPPOSING_LAYER,
    MAX_RISK_RANGE_MULT,
    MIN_ALIGNED_LAYERS,
    MIN_TOTAL_SCORE,
)


def _strike_step_for(symbol: str, strike_step: float | None = None) -> float:
    if strike_step and strike_step > 0:
        return float(strike_step)
    sym_u = (symbol or "").upper()
    if re.search(r"BANKNIFTY|SENSEX|BANKEX", sym_u):
        return 100.0
    if "MIDCPNIFTY" in sym_u:
        return 25.0
    if re.search(r"FINNIFTY|NIFTY", sym_u):
        return 50.0
    return 0.0


def build_decision(
    cs: list[dict[str, Any]],
    live_price: float,
    symbol: str,
    tick: float,
    sc1: int,
    sc2: int,
    sc3: int,
    overlays: dict[str, Any],
    order_flow_available: bool = True,
    strike_step: float | None = None,
    opt_expiry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    scores = [int(sc1), int(sc2), int(sc3)]
    total = sum(scores)
    score_label = lambda s: "Bullish" if s >= 1 else ("Bearish" if s <= -1 else "Neutral")

    direction = 0
    if (
        total >= MIN_TOTAL_SCORE
        and sum(1 for s in scores if s >= 1) >= MIN_ALIGNED_LAYERS
        and min(scores) > -MAX_OPPOSING_LAYER
        and sc2 >= 0
    ):
        direction = 1
    elif (
        total <= -MIN_TOTAL_SCORE
        and sum(1 for s in scores if s <= -1) >= MIN_ALIGNED_LAYERS
        and max(scores) < MAX_OPPOSING_LAYER
        and sc2 <= 0
    ):
        direction = -1

    if not direction:
        reasons: list[str] = []
        if all(abs(s) < 1 for s in scores):
            reasons.append("No layer has a clear read. Price, flow and structure are all quiet.")
        else:
            reasons.append(
                f"Layers do not agree: price and volume {fmt_score_signed(sc1)}, "
                f"order flow {fmt_score_signed(sc2)}, structure {fmt_score_signed(sc3)}. "
                f"A trade needs two layers on the same side and none strongly against."
            )
        reasons.append("Nothing is enough on its own. The plan appears only when the layers line up.")
        return {
            "score_label": score_label,
            "scores": scores,
            "decision": {
                "action": "NONE",
                "state": "Watch",
                "confidence": "Medium",
                "chip": "No trade",
                "title": "No trade. Wait for the layers to line up.",
                "summary": f"The engine is watching {symbol} and will show an entry, stop and targets when a setup forms.",
                "reasons": reasons,
                "scores": scores,
            },
        }

    last = cs[-1]
    prev = cs[-2]
    entry = float(last["h"]) + tick if direction > 0 else float(last["l"]) - tick
    sl = (
        min(float(last["l"]), float(prev["l"])) - tick
        if direction > 0
        else max(float(last["h"]), float(prev["h"])) + tick
    )
    risk = abs(entry - sl)
    if risk <= 0:
        reasons = [
            "Entry and stop levels collapsed to zero distance.",
            "Wait for a clearer bar range before taking a setup.",
        ]
        return {
            "score_label": score_label,
            "scores": scores,
            "decision": {
                "action": "NONE",
                "state": "Watch",
                "confidence": "Medium",
                "chip": "No trade",
                "title": "No trade. Invalid risk distance.",
                "summary": f"The engine is watching {symbol} and will show an entry, stop and targets when a valid range forms.",
                "reasons": reasons,
                "scores": scores,
            },
        }

    res = overlays.get("res") or []
    sup = overlays.get("sup") or []
    vwap = float(overlays.get("vwap") or 0)
    bull_fvg = overlays.get("bullFvg")
    bear_fvg = overlays.get("bearFvg")

    cands: list[dict[str, Any]] = []
    if direction > 0:
        for p in res:
            cands.append({"p": p, "src": "Resistance"})
        if vwap > entry:
            cands.append({"p": vwap, "src": "VWAP"})
        if bear_fvg:
            cands.append({"p": float(bear_fvg["lo"]), "src": "Bearish gap"})
        cands.sort(key=lambda x: x["p"])
    else:
        for p in sup:
            cands.append({"p": p, "src": "Support"})
        if vwap < entry:
            cands.append({"p": vwap, "src": "VWAP"})
        if bull_fvg:
            cands.append({"p": float(bull_fvg["hi"]), "src": "Bullish gap"})
        cands.sort(key=lambda x: x["p"], reverse=True)

    def reach(r: float) -> float:
        return entry + direction * r * risk

    def pick(r: float) -> dict[str, Any]:
        for c in cands:
            if direction * (c["p"] - entry) >= r * risk:
                return c
        return {"p": reach(r), "src": f"{int(r)}R"}

    t1 = pick(1)
    t2 = pick(2)

    if (float(last["c"]) < sl if direction > 0 else float(last["c"]) > sl):
        state_txt = "Invalidated"
    elif (live_price > entry if direction > 0 else live_price < entry):
        state_txt = "Triggered"
    else:
        state_txt = "Watch"

    aligned = sum(1 for s in scores if s * direction >= 1)
    conf = "High" if (order_flow_available and abs(total) >= HIGH_CONF_TOTAL and aligned == 3) else "Medium"
    trend = overlays.get("trend", "range")
    counter = (direction > 0 and trend == "down") or (direction < 0 and trend == "up")

    near = next((c for c in cands if 0 < direction * (c["p"] - entry) < risk), None)
    near_txt = (
        f" {near['src']} at {fmt0(near['p'])} is only {fmt0(abs(near['p'] - entry))} points from the entry, so expect a pause there."
        if near
        else ""
    )

    parts: list[str] = []
    sweep = overlays.get("sweep")
    cell_abs = overlays.get("cellAbs")
    abs_info = overlays.get("absInfo")
    if sweep and sweep["side"] == ("bull" if direction > 0 else "bear"):
        parts.append(
            f"{'Sellers' if direction > 0 else 'Buyers'} swept the {fmt0(sweep['lvl'])} {'low' if direction > 0 else 'high'} and were rejected"
        )
    if cell_abs and cell_abs["side"] == ("bull" if direction > 0 else "bear"):
        parts.append(f"aggressive {'selling' if direction > 0 else 'buying'} was absorbed")
    if abs_info and abs_info["res"] == ("bull" if direction > 0 else "bear"):
        parts.append(f"the absorption candle resolved {'up' if direction > 0 else 'down'}")

    summary = (
        (f"{', '.join(parts)}. " if parts else "")
        + (
            f"Structure has not flipped yet, so this is counter-trend and confidence is {conf.lower()}."
            if counter
            else "Structure supports the move."
        )
        + near_txt
    )
    if not order_flow_available:
        summary += " No order flow confirmation."

    step = _strike_step_for(symbol, strike_step=strike_step)
    atm = js_round(entry / step) * step if step > 0 else 0
    if step > 0:
        atm_txt = f"{js_round(atm):,}" if abs(atm - js_round(atm)) < 1e-6 else f"{atm:,.2f}"
        if opt_expiry and opt_expiry.get("label"):
            option_txt = (
                f"ATM {atm_txt} {'CE' if direction > 0 else 'PE'} · Latest Option Expiry "
                f"{opt_expiry['label']} ({opt_expiry.get('dte', 0)} DTE). "
                f"Levels mapped from spot chart; premium levels are not computed."
            )
        else:
            option_txt = (
                f"ATM {atm_txt} {'CE' if direction > 0 else 'PE'}, nearest expiry you trade. "
                f"Premium levels are not computed, so use the plan levels on the index."
            )
    else:
        option_txt = "Equity setup. Trade the stock, or its option if liquid, using the plan levels above."

    action = "CE" if direction > 0 else "PE"
    t1_out = {"p": t1["p"], "src": t1["src"], "r": round(abs(t1["p"] - entry) / risk, 2)}
    t2_out = {"p": t2["p"], "src": t2["src"], "r": round(abs(t2["p"] - entry) / risk, 2)}

    return {
        "score_label": score_label,
        "scores": scores,
        "decision": {
            "action": action,
            "state": state_txt,
            "confidence": conf,
            "conf": conf,
            "chip": f"{action} \u00b7 {state_txt}",
            "title": (
                f"{'Bullish' if direction > 0 else 'Bearish'}"
                f"{' reversal' if counter else ' continuation'} setup. "
                f"{'Wait for the trigger.' if state_txt == 'Watch' else ('Plan invalidated.' if state_txt == 'Invalidated' else 'Trigger is in.')}"
            ),
            "summary": summary,
            "entry": entry,
            "sl": sl,
            "risk": risk,
            "t1": t1_out,
            "t2": t2_out,
            "rr1": abs(t1["p"] - entry) / risk,
            "rr2": abs(t2["p"] - entry) / risk,
            "trigger": (
                f"a candle trades {'above ' if direction > 0 else 'below '}{fmt0(last['h'] if direction > 0 else last['l'])} "
                f"(the last closed candle {'high' if direction > 0 else 'low'})."
            ),
            "cancel": (
                f"price closes {'below ' if direction > 0 else 'above '}{fmt0(sl)}, "
                f"or the order flow score turns {'negative.' if direction > 0 else 'positive.'}"
            ),
            "option": option_txt,
            "reasons": [],
            "scores": scores,
        },
    }
