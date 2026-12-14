"""
Pure-Python analysis engines package for Order Flow & Pre-Breakout intelligence.
All engines are side-effect free and operate strictly on normalized candle dicts.
"""

from __future__ import annotations

import math
from typing import Any


def js_round(x: float) -> int:
    """Match JavaScript Math.round() for positive numbers cleanly."""
    if x >= 0:
        return int(math.floor(x + 0.5))
    return -int(math.floor(-x + 0.5))


def avg(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def fmt0(x: float) -> str:
    if abs(x - js_round(x)) < 1e-9:
        return f"{js_round(x):,}"
    return f"{x:,.1f}"


def fmt_pct(x: float) -> str:
    return f"{js_round(x * 100)}%"


def fmt_signed_pct(x: float) -> str:
    sign = "+" if x > 0 else ("\u2212" if x < 0 else "")
    return f"{sign}{js_round(abs(x) * 100)}%"


def fmt_signed(x: float) -> str:
    sign = "+" if x > 0 else ("\u2212" if x < 0 else "")
    return f"{sign}{abs(js_round(x)):,}"


def fmt_score_signed(s: int) -> str:
    sign = "+" if s > 0 else ("\u2212" if s < 0 else "")
    return f"{sign}{abs(int(s))}"


def analyze_candles(
    candles: list[dict[str, Any]],
    symbol: str,
    tick: float = 0.05,
    forming: bool = True,
    order_flow_available: bool = True,
    strike_step: float | None = None,
    opt_expiry: dict[str, Any] | None = None,
    analysis_window: int | None = 40,
) -> dict[str, Any]:
    """
    Run all three independent layers, pre-breakout readiness, callouts,
    execution intelligence, Market Intelligence panel, and five engine cards.
    Returns structured JSON matching /api/footprint `analysis` + overlays.
    """
    from orderflow_engines.breakout import detect_callouts, detect_setup
    from orderflow_engines.cards import build_cards, build_intel
    from orderflow_engines.config import MIN_CLOSED_CANDLES
    from orderflow_engines.execution import build_decision
    from orderflow_engines.orderflow import analyze_orderflow
    from orderflow_engines.pv import analyze_pv
    from orderflow_engines.structure import analyze_structure

    if not candles:
        return {
            "state": "collecting",
            "collecting": True,
            "have": 0,
            "need": MIN_CLOSED_CANDLES,
            "layers": [],
            "setup": None,
            "callouts": [],
            "levels": {"support": [], "resistance": [], "choch": None, "swings": [], "sweep": None, "fvg": []},
            "decision": {
                "action": "NONE",
                "state": "Watch",
                "confidence": "Medium",
                "chip": "Collecting",
                "title": f"Collecting data for {symbol}",
                "summary": f"0 of {MIN_CLOSED_CANDLES} closed candles so far. The engines start once there are {MIN_CLOSED_CANDLES} candles, so swings and baselines mean something.",
                "reasons": [
                    "The recorder is subscribed and every tick is being stored.",
                    "Candles and the footprint fill in as ticks arrive.",
                ],
                "scores": [],
            },
            "intel": build_intel(None, None, collecting=True),
            "cards": build_cards([], tick, None, None, collecting=True, order_flow_available=order_flow_available),
        }

    # Separate closed candles from forming candle
    if forming and len(candles) >= 2:
        all_closed = candles[:-1]
        live = candles[-1]
    elif forming and len(candles) == 1:
        all_closed = []
        live = candles[-1]
    else:
        all_closed = candles
        live = candles[-1]

    if analysis_window and len(all_closed) > analysis_window:
        cs = all_closed[-analysis_window:]
        base_offset = len(all_closed) - analysis_window
    else:
        cs = all_closed
        base_offset = 0

    n = len(cs)
    if n < MIN_CLOSED_CANDLES:
        return {
            "state": "collecting",
            "collecting": True,
            "have": n,
            "need": MIN_CLOSED_CANDLES,
            "layers": [],
            "setup": None,
            "callouts": [],
            "levels": {"support": [], "resistance": [], "choch": None, "swings": [], "sweep": None, "fvg": []},
            "decision": {
                "action": "NONE",
                "state": "Watch",
                "confidence": "Medium",
                "chip": "Collecting",
                "title": f"Collecting data for {symbol}",
                "summary": f"{n} of {MIN_CLOSED_CANDLES} closed candles so far. The engines start once there are {MIN_CLOSED_CANDLES} candles, so swings and baselines mean something.",
                "reasons": [
                    "The recorder is subscribed and every tick is being stored.",
                    "Candles and the footprint fill in as ticks arrive.",
                ],
                "scores": [],
            },
            "intel": build_intel(None, None, collecting=True),
            "cards": build_cards([], tick, None, None, collecting=True, order_flow_available=order_flow_available),
        }

    price = float(live["c"])
    pv_res = analyze_pv(cs, tick)
    of_res = analyze_orderflow(cs, live, order_flow_available=order_flow_available)

    # Compute session VWAP across the visible series up to live
    vwap_series_all: list[float] = []
    pv_acc = 0.0
    vv_acc = 0.0
    for k in candles:
        v = float(k.get("v", 0) or 0)
        tp = (float(k["h"]) + float(k["l"]) + float(k["c"])) / 3.0
        pv_acc += tp * v
        vv_acc += v
        vwap_series_all.append((pv_acc / vv_acc) if vv_acc > 0 else tp)

    vwap_closed = vwap_series_all[base_offset : base_offset + n]
    vwap_live = vwap_series_all[-1]

    ms_res = analyze_structure(cs, price, tick, vwap_closed, vwap_live)
    setup_res = detect_setup(
        cs,
        pv_res["fl"],
        ms_res["vwap_series"],
        of_res["cell_abs"],
        tick,
        order_flow_available=order_flow_available,
    )
    callouts = detect_callouts(cs, pv_res["fl"], setup_res["comp"], setup_res["brk"])

    overlays = {
        "comp": setup_res["comp"],
        "brk": setup_res["brk"],
        "setup": setup_res["setup"],
        "callouts": callouts,
        "swHL": ms_res["swHL"],
        "swLL": ms_res["swLL"],
        "sweep": ms_res["sweep"],
        "absInfo": pv_res["absInfo"],
        "cellAbs": of_res["cell_abs"],
        "vwapSeries": vwap_series_all,
        "vwap": vwap_live,
        "bullFvg": ms_res["bull_fvg"],
        "bearFvg": ms_res["bear_fvg"],
        "chochLvl": ms_res["choch_lvl"],
        "trend": ms_res["trend"],
        "res": ms_res["res"],
        "sup": ms_res["sup"],
        "lowI": of_res["low_i"],
    }

    decision_res = build_decision(
        cs=cs,
        live_price=price,
        symbol=symbol,
        tick=tick,
        sc1=pv_res["score"],
        sc2=of_res["score"],
        sc3=ms_res["score"],
        overlays=overlays,
        order_flow_available=order_flow_available,
        strike_step=strike_step,
        opt_expiry=opt_expiry,
    )

    layers = [
        {
            "key": "pv",
            "name": "Layer 1 · Price and volume",
            "question": "What is price doing relative to trading activity?",
            "score": decision_res["scores"][0],
            "label": decision_res["score_label"](decision_res["scores"][0]),
            "facts": pv_res["facts"],
        },
        {
            "key": "of",
            "name": "Layer 2 · Order flow",
            "question": "Who is aggressive, and where is liquidity being absorbed?",
            "score": decision_res["scores"][1],
            "label": decision_res["score_label"](decision_res["scores"][1]),
            "facts": of_res["facts"],
        },
        {
            "key": "ms",
            "name": "Layer 3 · Market structure",
            "question": "Where is the activity happening?",
            "score": decision_res["scores"][2],
            "label": decision_res["score_label"](decision_res["scores"][2]),
            "facts": ms_res["facts"],
        },
    ]

    intel = build_intel(setup_res["setup"], decision_res["decision"], collecting=False)
    cards = build_cards(
        cs=cs,
        tick=tick,
        overlays=overlays,
        decision=decision_res["decision"],
        collecting=False,
        order_flow_available=order_flow_available,
        live_price=price,
    )

    swings_out = [
        {"ts": cs[s["i"]].get("ts", s["i"]), "i": s["i"], "p": s["p"], "tag": s["tag"], "kind": "H"}
        for s in ms_res["swHL"]
    ] + [
        {"ts": cs[s["i"]].get("ts", s["i"]), "i": s["i"], "p": s["p"], "tag": s["tag"], "kind": "L"}
        for s in ms_res["swLL"]
    ]
    swings_out.sort(key=lambda x: x["i"])

    levels_out = {
        "support": ms_res["sup"],
        "resistance": ms_res["res"],
        "choch": ms_res["choch_lvl"],
        "swings": swings_out,
        "sweep": ms_res["sweep"],
        "fvg": [g for g in (ms_res["bull_fvg"], ms_res["bear_fvg"]) if g is not None],
    }

    return {
        "state": "ready",
        "collecting": False,
        "have": n,
        "need": MIN_CLOSED_CANDLES,
        "layers": layers,
        "setup": setup_res["setup"],
        "callouts": callouts,
        "levels": levels_out,
        "decision": decision_res["decision"],
        "intel": intel,
        "cards": cards,
        "vwap_series": vwap_series_all,
        "vwap": vwap_live,
    }
