"""
Layer 3: Market Structure engine (swings HH/HL/LH/LL, sweeps, VWAP, FVG, S/R, CHOCH).
"""

from __future__ import annotations

from typing import Any

from orderflow_engines import avg, fmt0
from orderflow_engines.config import (
    FVG_MIN_RANGE_MULT,
    PIVOT_SIDE_BARS,
    SR_CLUSTER_TOL_MULT,
)


def _pivots(cs: list[dict[str, Any]], key: str, is_high: bool) -> list[dict[str, Any]]:
    r: list[dict[str, Any]] = []
    n = len(cs)
    side = PIVOT_SIDE_BARS
    for i in range(side, n - side):
        cur = float(cs[i][key])
        ok = True
        for j in range(i - side, i + side + 1):
            if j == i:
                continue
            other = float(cs[j][key])
            if is_high:
                if not (cur > other):
                    ok = False
                    break
            else:
                if not (cur < other):
                    ok = False
                    break
        if ok:
            r.append({"i": i, "ts": cs[i].get("ts"), "p": cur})
    return r


def _label_swings(arr: list[dict[str, Any]], hi_lab: str, lo_lab: str) -> list[dict[str, Any]]:
    out = []
    for k, s in enumerate(arr):
        tag = "" if k == 0 else (hi_lab if s["p"] > arr[k - 1]["p"] else lo_lab)
        out.append({**s, "tag": tag})
    return out


def analyze_structure(
    cs: list[dict[str, Any]],
    price: float,
    tick: float,
    vwap_series: list[float],
    vwap_live: float,
) -> dict[str, Any]:
    n = len(cs)
    avg_range = avg([float(k["h"]) - float(k["l"]) for k in cs[-10:]])

    sw_h = _pivots(cs, "h", is_high=True)
    sw_l = _pivots(cs, "l", is_high=False)
    sw_hl = _label_swings(sw_h, "HH", "LH")
    sw_ll = _label_swings(sw_l, "HL", "LL")

    if len(sw_h) >= 2 and len(sw_l) >= 2:
        hu = sw_h[-1]["p"] > sw_h[-2]["p"]
        lu = sw_l[-1]["p"] > sw_l[-2]["p"]
        trend = "up" if (hu and lu) else ("down" if (not hu and not lu) else "range")
    else:
        trend = "range"

    facts: list[dict[str, Any]] = []
    score = 0

    last_h = sw_h[-1] if sw_h else None
    last_l = sw_l[-1] if sw_l else None

    if trend == "down":
        score -= 1
        facts.append(
            {
                "tone": "bear",
                "title": "Downtrend: lower highs and lower lows",
                "text": (
                    f"Last swing highs {fmt0(sw_h[-2]['p'])} then {fmt0(last_h['p'])}, "
                    f"swing lows {fmt0(sw_l[-2]['p'])} then {fmt0(last_l['p'])}. Structure has not flipped yet."
                ),
                "i": last_h["i"],
                "ts": last_h.get("ts"),
                "price": last_h["p"],
            }
        )
    elif trend == "up":
        score += 1
        facts.append(
            {
                "tone": "bull",
                "title": "Uptrend: higher highs and higher lows",
                "text": (
                    f"Last swing highs {fmt0(sw_h[-2]['p'])} then {fmt0(last_h['p'])}, "
                    f"swing lows {fmt0(sw_l[-2]['p'])} then {fmt0(last_l['p'])}."
                ),
                "i": last_l["i"],
                "ts": last_l.get("ts"),
                "price": last_l["p"],
            }
        )
    else:
        facts.append(
            {
                "tone": "info",
                "title": "Range: no clear trend",
                "text": "Swings are not making consistent highs or lows.",
                "i": n - 1,
                "ts": cs[n - 1].get("ts"),
                "price": price,
            }
        )

    # Liquidity sweep in last 8 candles
    sweep: dict[str, Any] | None = None
    for i in range(n - 1, max(-1, n - 9), -1):
        low_sw_cands = [s for s in sw_l if s["i"] < i - 1]
        hi_sw_cands = [s for s in sw_h if s["i"] < i - 1]
        low_sw = low_sw_cands[-1] if low_sw_cands else None
        hi_sw = hi_sw_cands[-1] if hi_sw_cands else None
        if low_sw and float(cs[i]["l"]) < low_sw["p"] and float(cs[i]["c"]) > low_sw["p"]:
            sweep = {"i": i, "ts": cs[i].get("ts"), "side": "bull", "lvl": low_sw["p"]}
            break
        if hi_sw and float(cs[i]["h"]) > hi_sw["p"] and float(cs[i]["c"]) < hi_sw["p"]:
            sweep = {"i": i, "ts": cs[i].get("ts"), "side": "bear", "lvl": hi_sw["p"]}
            break

    if sweep:
        s = 2 if sweep["side"] == "bull" else -2
        score += s
        k_sw = cs[sweep["i"]]
        facts.append(
            {
                "tone": sweep["side"],
                "title": f"Liquidity sweep {'below' if s > 0 else 'above'} {fmt0(sweep['lvl'])}",
                "text": (
                    f"{k_sw['label']} traded to {fmt0(k_sw['l'] if s > 0 else k_sw['h'])}, beyond the swing "
                    f"{'low' if s > 0 else 'high'}, and closed back at {fmt0(k_sw['c'])}. "
                    f"Stops beyond the level were taken and price rejected."
                ),
                "i": sweep["i"],
                "ts": sweep.get("ts"),
                "price": sweep["lvl"],
            }
        )

    # VWAP check
    vwap = vwap_live
    has_vol = any(float(k.get("v", 0) or 0) > 0 for k in cs)
    if has_vol and len(vwap_series) >= n >= 2:
        reclaim = float(cs[n - 2]["c"]) < vwap_series[n - 2] and float(cs[n - 1]["c"]) > vwap_series[n - 1]
        lose = float(cs[n - 2]["c"]) > vwap_series[n - 2] and float(cs[n - 1]["c"]) < vwap_series[n - 1]
        if reclaim:
            score += 2
            facts.append(
                {
                    "tone": "bull",
                    "title": "VWAP reclaimed",
                    "text": f"The last candle closed back above VWAP {fmt0(vwap)}.",
                    "i": n - 1,
                    "ts": cs[n - 1].get("ts"),
                    "price": vwap,
                }
            )
        elif lose:
            score -= 2
            facts.append(
                {
                    "tone": "bear",
                    "title": "VWAP lost",
                    "text": f"The last candle closed back below VWAP {fmt0(vwap)}.",
                    "i": n - 1,
                    "ts": cs[n - 1].get("ts"),
                    "price": vwap,
                }
            )
        elif price > vwap:
            score += 1
            facts.append(
                {
                    "tone": "bull",
                    "title": "Above VWAP",
                    "text": f"Price {fmt0(price)} is {fmt0(price - vwap)} points above VWAP {fmt0(vwap)}.",
                    "i": n - 1,
                    "ts": cs[n - 1].get("ts"),
                    "price": vwap,
                }
            )
        else:
            score -= 1
            facts.append(
                {
                    "tone": "bear",
                    "title": "Below VWAP",
                    "text": f"Price {fmt0(price)} is {fmt0(vwap - price)} points under VWAP {fmt0(vwap)}.",
                    "i": n - 1,
                    "ts": cs[n - 1].get("ts"),
                    "price": vwap,
                }
            )

    # Fair value gaps
    raw_fvgs = []
    for i in range(1, n - 1):
        if float(cs[i - 1]["h"]) < float(cs[i + 1]["l"]):
            raw_fvgs.append({"side": "bull", "lo": float(cs[i - 1]["h"]), "hi": float(cs[i + 1]["l"]), "i": i, "ts": cs[i].get("ts")})
        elif float(cs[i - 1]["l"]) > float(cs[i + 1]["h"]):
            raw_fvgs.append({"side": "bear", "lo": float(cs[i + 1]["h"]), "hi": float(cs[i - 1]["l"]), "i": i, "ts": cs[i].get("ts")})

    live_fvg: list[dict[str, Any]] = []
    min_fvg = FVG_MIN_RANGE_MULT * avg_range
    for g in raw_fvgs:
        later = cs[g["i"] + 2 :]
        if g["side"] == "bull":
            m = min([float(k["l"]) for k in later] + [g["hi"]])
            if m <= g["lo"]:
                continue
            cand = {**g, "hi": min(g["hi"], m)}
        else:
            m = max([float(k["h"]) for k in later] + [g["lo"]])
            if m >= g["hi"]:
                continue
            cand = {**g, "lo": max(g["lo"], m)}
        if cand["hi"] - cand["lo"] >= min_fvg:
            live_fvg.append(cand)

    bull_cands = [g for g in live_fvg if g["side"] == "bull" and g["hi"] <= price + tick]
    bear_cands = [g for g in live_fvg if g["side"] == "bear" and g["lo"] >= price - tick]
    bull_fvg = bull_cands[-1] if bull_cands else None
    bear_fvg = bear_cands[0] if bear_cands else None

    if bull_fvg:
        facts.append(
            {
                "tone": "info",
                "title": "Unfilled bullish fair value gap",
                "text": (
                    f"{fmt0(bull_fvg['lo'])} to {fmt0(bull_fvg['hi'])} from the {cs[bull_fvg['i']]['label']} candle. "
                    f"Price is {'testing it now.' if price <= bull_fvg['hi'] + tick else 'holding above it, so it can act as support.'}"
                ),
                "i": bull_fvg["i"],
                "ts": bull_fvg.get("ts"),
                "price": bull_fvg["hi"],
            }
        )

    # Support & Resistance clustering
    tol = SR_CLUSTER_TOL_MULT * avg_range
    levels = sorted([s["p"] for s in sw_h] + [s["p"] for s in sw_l])
    clusters: list[dict[str, Any]] = []
    for p in levels:
        if clusters and (p - clusters[-1]["p"]) <= tol:
            c = clusters[-1]
            c["p"] = (c["p"] * c["n"] + p) / (c["n"] + 1)
            c["n"] += 1
        else:
            clusters.append({"p": p, "n": 1})

    res = [c["p"] for c in clusters if c["p"] > price + tick]
    sup = [c["p"] for c in clusters if c["p"] < price - tick][::-1]

    choch_lvl = last_h["p"] if trend == "down" and last_h else (last_l["p"] if trend == "up" and last_l else (last_h["p"] if last_h else None))
    if trend == "down" and last_h:
        facts.append(
            {
                "tone": "warn",
                "title": "Change of character level",
                "text": f"A close above {fmt0(last_h['p'])} would break the last lower high and flip structure bullish.",
                "i": last_h["i"],
                "ts": last_h.get("ts"),
                "price": last_h["p"],
            }
        )
    if trend == "up" and last_l:
        facts.append(
            {
                "tone": "warn",
                "title": "Change of character level",
                "text": f"A close below {fmt0(last_l['p'])} would break the last higher low and flip structure bearish.",
                "i": last_l["i"],
                "ts": last_l.get("ts"),
                "price": last_l["p"],
            }
        )
    if sup or res:
        facts.append(
            {
                "tone": "info",
                "title": "Nearest levels",
                "text": (
                    f"{'Support ' + fmt0(sup[0]) if sup else 'No support in view'} \u00b7 "
                    f"{'resistance ' + fmt0(res[0]) if res else 'no resistance in view'}."
                ),
                "i": n - 1,
                "ts": cs[n - 1].get("ts"),
                "price": sup[0] if sup else res[0],
            }
        )

    return {
        "score": max(-3, min(3, score)),
        "facts": facts,
        "swHL": sw_hl,
        "swLL": sw_ll,
        "trend": trend,
        "sweep": sweep,
        "vwap_series": vwap_series,
        "vwap": vwap,
        "bull_fvg": bull_fvg,
        "bear_fvg": bear_fvg,
        "choch_lvl": last_h["p"] if last_h else None,
        "choch_level_active": choch_lvl,
        "res": res,
        "sup": sup,
    }
