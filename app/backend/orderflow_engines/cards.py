"""
Card and Market Intelligence builder (section 8).
Derives structured rows {label, value, tone} so the UI only formats.
"""

from __future__ import annotations

from typing import Any

from orderflow_engines import avg, fmt0, js_round
from orderflow_engines.config import BUY_SHARE_BAD, BUY_SHARE_GOOD, IMBALANCE_RATIO, PRE_BREAKOUT_ALERT


def _row(label: str, value: str, tone: str = "plain") -> dict[str, str]:
    return {"label": label, "value": value, "tone": tone}


def _dash(labels: list[str]) -> list[dict[str, str]]:
    return [_row(l, "\u2014", "plain") for l in labels]


def build_intel(
    setup: dict[str, Any] | None,
    decision: dict[str, Any] | None,
    collecting: bool = False,
) -> dict[str, Any]:
    if collecting or not setup:
        pot_side = 0
        if not collecting and decision:
            pot_side = 1 if decision.get("action") == "CE" else (-1 if decision.get("action") == "PE" else 0)
        return {
            "has": False,
            "none": True,
            "note": (
                "Waiting for enough candles."
                if collecting
                else "No compression zone yet. Readiness appears when range and volume shrink for 5 or more candles."
            ),
            "title": "",
            "level": "",
            "score": "",
            "pct": 0,
            "side": 1,
            "state": "",
            "rows": [],
            "potText": "CE" if pot_side > 0 else ("PE" if pot_side < 0 else "\u2014"),
            "potArrow": "\u25b2" if pot_side > 0 else ("\u25bc" if pot_side < 0 else ""),
            "potTone": "good" if pot_side > 0 else ("bad" if pot_side < 0 else "plain"),
        }

    pot_side = setup["side"] if setup else (1 if decision and decision.get("action") == "CE" else (-1 if decision and decision.get("action") == "PE" else 0))
    brk = setup.get("brk")
    score = int(setup["score"])
    if brk:
        state_msg = "Breakout triggered. Score is as of the last candle of the zone."
    elif score >= PRE_BREAKOUT_ALERT:
        state_msg = "Pre-breakout alert. A close beyond the zone triggers the breakout."
    else:
        state_msg = "Setup forming. The alert fires at 70 or more."

    rows = [
        {
            "ok": bool(c["ok"]),
            "name": c["name"],
            "value": c["val"],
            "text": c.get("text", ""),
        }
        for c in setup.get("checks", [])
    ]

    return {
        "has": True,
        "none": False,
        "note": "",
        "title": "Bullish Readiness" if setup["side"] > 0 else "Bearish Readiness",
        "level": setup["level"],
        "score": str(score),
        "pct": score,
        "side": int(setup["side"]),
        "state": state_msg,
        "rows": rows,
        "potText": "CE" if pot_side > 0 else ("PE" if pot_side < 0 else "\u2014"),
        "potArrow": "\u25b2" if pot_side > 0 else ("\u25bc" if pot_side < 0 else ""),
        "potTone": "good" if pot_side > 0 else ("bad" if pot_side < 0 else "plain"),
    }


def build_cards(
    cs: list[dict[str, Any]],
    tick: float,
    overlays: dict[str, Any] | None,
    decision: dict[str, Any] | None,
    collecting: bool = False,
    order_flow_available: bool = True,
    live_price: float | None = None,
) -> dict[str, list[dict[str, str]]]:
    if collecting or not cs or not overlays:
        return {
            "pv": _dash(["Range State", "Volume State", "Pattern"]),
            "of": _dash(["Delta Trend", "Buy/Sell Ratio", "Imbalance"]),
            "ms": _dash(["Trend", "Structure", "Key Level"]),
            "lq": _dash(["Ask Liquidity", "Bid Liquidity", "Sweep Risk"]),
            "tp": _dash(["Instrument", "Entry Zone", "SL", "Target 1 / 2"]),
        }

    nn = len(cs)
    last_c = cs[-1]
    prior = cs[max(0, nn - 11) : nn - 1]
    avg_prior_r = avg([float(k["h"]) - float(k["l"]) + tick for k in prior])
    avg_prior_v = avg([float(k["v"]) for k in prior])
    rr = ((float(last_c["h"]) - float(last_c["l"]) + tick) / avg_prior_r) if avg_prior_r > 0 else 1.0
    vr = (float(last_c["v"]) / avg_prior_v) if avg_prior_v > 0 else 1.0

    comp = overlays.get("comp")
    brk = overlays.get("brk")
    setup = overlays.get("setup")
    callouts = overlays.get("callouts") or []

    # 1. Price-Volume card
    if comp and not brk:
        range_row = _row("Range State", "Compression", "info")
    elif brk or rr >= 1.3:
        range_row = _row("Range State", "Expansion", "info")
    elif rr <= 0.7:
        range_row = _row("Range State", "Tight", "info")
    else:
        range_row = _row("Range State", "Normal", "plain")

    if avg_prior_v <= 0:
        vol_row = _row("Volume State", "n/a", "plain")
    elif vr >= 1.3:
        vol_row = _row("Volume State", "Elevated", "info")
    elif vr <= 0.7:
        vol_row = _row("Volume State", "Low", "warn")
    else:
        vol_row = _row("Volume State", "Normal", "plain")

    if setup and not brk and setup["score"] >= PRE_BREAKOUT_ALERT:
        pat_row = _row("Pattern", "Pre-Breakout", "info")
    elif brk:
        pat_row = _row("Pattern", "Breakout up" if brk["side"] > 0 else "Breakout down", "good" if brk["side"] > 0 else "bad")
    else:
        recent_c = [c for c in callouts if c["i"] >= nn - 3]
        lc = recent_c[-1] if recent_c else None
        cmap = {"LV": "Vacuum", "AB": "Absorption", "IA": "Initiative", "IN": "Inactivity", "ABF": "Abs. failure"}
        pat_row = _row("Pattern", cmap.get(lc["code"], "None"), "info") if lc else _row("Pattern", "None", "plain")

    card_pv = [range_row, vol_row, pat_row]

    # 2. Order Flow card
    if not order_flow_available or nn < 6:
        card_of = [
            _row("Delta Trend", "n/a", "plain"),
            _row("Buy/Sell Ratio", "n/a", "plain"),
            _row("Imbalance", "n/a", "plain"),
        ]
    else:
        d_cum = float(cs[-1].get("cum", 0) or 0) - float(cs[-6].get("cum", 0) or 0)
        l3 = cs[-3:]
        b3 = sum(float(k.get("buy", 0) or 0) for k in l3)
        s3 = max(1.0, sum(float(k.get("sell", 0) or 0) for k in l3))
        bs = b3 / s3
        bi = 0
        si = 0
        for k in cs[-2:]:
            cells = k.get("cells") or []
            if not cells or float(k.get("v", 0) or 0) <= 0:
                continue
            ac = float(k["v"]) / len(cells)
            for c in cells:
                if float(c["buy"]) + float(c["sell"]) < 0.6 * ac:
                    continue
                if float(c["buy"]) >= IMBALANCE_RATIO * max(1.0, float(c["sell"])):
                    bi += 1
                elif float(c["sell"]) >= IMBALANCE_RATIO * max(1.0, float(c["buy"])):
                    si += 1
        card_of = [
            _row("Delta Trend", "Positive" if d_cum > 0 else ("Negative" if d_cum < 0 else "Flat"), "good" if d_cum > 0 else ("bad" if d_cum < 0 else "plain")),
            _row("Buy/Sell Ratio", f"{bs:.2f}", "good" if bs >= BUY_SHARE_GOOD else ("bad" if bs <= BUY_SHARE_BAD else "info")),
            _row("Imbalance", "Buy Side" if bi > si else ("Sell Side" if si > bi else "Balanced"), "good" if bi > si else ("bad" if si > bi else "info")),
        ]

    # 3. Market Structure card
    tr = overlays.get("trend", "range")
    last_ll = [x for x in (overlays.get("swLL") or []) if x.get("tag")]
    last_hl = [x for x in (overlays.get("swHL") or []) if x.get("tag")]
    if tr == "up":
        st_txt = "Higher Lows" if (last_ll and last_ll[-1]["tag"] == "HL") else "Higher Highs"
        st_tone = "good"
    elif tr == "down":
        st_txt = "Lower Highs" if (last_hl and last_hl[-1]["tag"] == "LH") else "Lower Lows"
        st_tone = "bad"
    else:
        st_txt = "Mixed"
        st_tone = "plain"

    side_n = setup["side"] if setup else (-1 if decision and decision.get("action") == "PE" else 1)
    sup = overlays.get("sup") or []
    res = overlays.get("res") or []
    if setup:
        key_lvl = setup["comp"]["lo"] if side_n > 0 else setup["comp"]["hi"]
    else:
        key_lvl = sup[0] if (side_n > 0 and sup) else (res[0] if (side_n < 0 and res) else None)

    card_ms = [
        _row("Trend", "Up" if tr == "up" else ("Down" if tr == "down" else "Range"), "good" if tr == "up" else ("bad" if tr == "down" else "plain")),
        _row("Structure", st_txt, st_tone),
        _row("Key Level", fmt0(round(key_lvl * 100) / 100.0) if key_lvl is not None else "\u2014", "plain"),
    ]

    # 4. Liquidity Analysis card
    last_px = live_price if live_price is not None else float(last_c["c"])
    av_r = avg([float(k["h"]) - float(k["l"]) + tick for k in cs[-10:]])
    lvls = [v for v in (sup[:1] + res[:1])]
    d_lv = (min(abs(last_px - v) for v in lvls) / av_r) if (lvls and av_r > 0) else 9.0
    sweep_row = _row("Sweep Risk", "High" if d_lv <= 0.5 else ("Medium" if d_lv <= 1.5 else "Low"), "bad" if d_lv <= 0.5 else ("warn" if d_lv <= 1.5 else "good"))

    ask_base = avg([float(k.get("ask", 0) or 0) for k in cs[max(0, nn - 7) : max(0, nn - 2)]])
    bid_base = avg([float(k.get("bid", 0) or 0) for k in cs[max(0, nn - 7) : max(0, nn - 2)]])
    if not order_flow_available or nn < 7 or ask_base <= 0 or bid_base <= 0:
        card_lq = [_row("Ask Liquidity", "n/a", "plain"), _row("Bid Liquidity", "n/a", "plain"), sweep_row]
    else:
        ask_now = avg([float(cs[-1].get("ask", 0) or 0), float(cs[-2].get("ask", 0) or 0)])
        bid_now = avg([float(cs[-1].get("bid", 0) or 0), float(cs[-2].get("bid", 0) or 0)])
        ar = ask_now / ask_base
        br = bid_now / bid_base
        card_lq = [
            _row("Ask Liquidity", "Depleting" if ar <= 0.7 else ("Building" if ar >= 1.2 else "Normal"), "warn" if ar <= 0.7 else ("info" if ar >= 1.2 else "plain")),
            _row("Bid Liquidity", "Thinning" if br <= 0.7 else "Healthy", "bad" if br <= 0.7 else "good"),
            sweep_row,
        ]

    # 5. Trade Plan card
    if decision and decision.get("entry") is not None:
        ce = decision["action"] == "CE"
        z1 = decision["entry"] - 0.5 * decision["risk"] if ce else decision["entry"]
        z2 = decision["entry"] if ce else decision["entry"] + 0.5 * decision["risk"]
        rd = lambda x: fmt0(js_round(x / tick) * tick)
        card_tp = [
            _row("Instrument", decision["action"], "good" if ce else "bad"),
            _row("Entry Zone", f"{rd(z1)} \u2013 {rd(z2)}", "plain"),
            _row("SL", fmt0(decision["sl"]), "plain"),
            _row("Target 1 / 2", f"{fmt0(decision['t1']['p'])} / {fmt0(decision['t2']['p'])}", "plain"),
        ]
    else:
        card_tp = [
            _row("Instrument", "\u2014", "plain"),
            _row("Entry Zone", "No plan yet", "plain"),
            _row("SL", "\u2014", "plain"),
            _row("Target 1 / 2", "\u2014", "plain"),
        ]

    return {
        "pv": card_pv,
        "of": card_of,
        "ms": card_ms,
        "lq": card_lq,
        "tp": card_tp,
    }
