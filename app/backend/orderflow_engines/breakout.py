"""
Pre-breakout detection (compression zones, readiness score 0..100, breakout detection)
and chart callout emitter (LV, AB, IA, IN, ABF).
"""

from __future__ import annotations

from typing import Any

from orderflow_engines import avg, fmt0, fmt_pct, js_round
from orderflow_engines.config import (
    COMP_AVG_RANGE_MAX,
    COMP_BOX_HEIGHT_MAX,
    COMP_END_LOOKBACK,
    COMP_MAX_LEN,
    COMP_MIN_LEN,
    COMP_MIN_START,
    COMP_SINGLE_RANGE_MAX,
    DEPLETION_MILD_RATIO,
    DEPLETION_RATIO,
    PRE_BREAKOUT_ALERT,
    READINESS_BUILDING,
    READINESS_HIGH,
)


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def detect_setup(
    cs: list[dict[str, Any]],
    fl: list[dict[str, Any]],
    vwap_series: list[float],
    cell_abs: dict[str, Any] | None,
    tick: float,
    order_flow_available: bool = True,
) -> dict[str, Any]:
    n = len(cs)

    def base10(idx: int) -> float:
        sl = cs[max(0, idx - 10) : idx]
        return avg([float(k["h"]) - float(k["l"]) + tick for k in sl])

    comp: dict[str, Any] | None = None
    for e in range(n - 1, max(-1, n - 1 - COMP_END_LOOKBACK), -1):
        if comp is not None:
            break
        for length in range(COMP_MAX_LEN, COMP_MIN_LEN - 1, -1):
            a = e - length + 1
            if a < COMP_MIN_START:
                continue
            base = base10(a)
            if base <= 0:
                continue
            w = cs[a : e + 1]
            rngs = [float(k["h"]) - float(k["l"]) + tick for k in w]
            w_avg = avg(rngs)
            hi_w = max(float(k["h"]) for k in w)
            lo_w = min(float(k["l"]) for k in w)
            if (
                w_avg <= COMP_AVG_RANGE_MAX * base
                and max(rngs) <= COMP_SINGLE_RANGE_MAX * base
                and (hi_w - lo_w + tick) <= COMP_BOX_HEIGHT_MAX * w_avg
            ):
                comp = {
                    "a": a,
                    "e": e,
                    "a_ts": cs[a].get("ts"),
                    "e_ts": cs[e].get("ts"),
                    "len": length,
                    "hi": hi_w,
                    "lo": lo_w,
                    "ratio": w_avg / base,
                }
                break

    brk: dict[str, Any] | None = None
    if comp:
        for j in range(comp["e"] + 1, n):
            if float(cs[j]["c"]) > comp["hi"]:
                brk = {"i": j, "ts": cs[j].get("ts"), "side": 1}
                break
            if float(cs[j]["c"]) < comp["lo"]:
                brk = {"i": j, "ts": cs[j].get("ts"), "side": -1}
                break

    setup: dict[str, Any] | None = None
    if comp:
        w = cs[comp["a"] : comp["e"] + 1]
        tot_v = sum(float(k.get("v", 0) or 0) for k in w)
        if order_flow_available and tot_v > 0:
            buy_w = sum(float(k.get("buy", 0) or 0) for k in w) / tot_v
        else:
            buy_w = 0.5
        side = brk["side"] if brk else (1 if buy_w >= 0.5 else -1)
        pressure = buy_w if side > 0 else (1.0 - buy_w)

        p_comp = js_round(25 * _clamp01((1.0 - comp["ratio"]) / 0.4))

        p_abs = 0
        abs_txt = "No absorption candidate near the zone."
        for a2 in range(comp["e"], max(2, comp["a"] - 11), -1):
            if a2 >= len(fl) or not fl[a2].get("absorb"):
                continue
            implied = 1 if float(cs[a2]["c"]) <= float(cs[a2 - 3]["c"]) else -1
            if implied != side:
                continue
            done = False
            for j in range(a2 + 1, comp["e"] + 1):
                if float(cs[j]["c"]) > float(cs[a2]["h"]) if side > 0 else float(cs[j]["c"]) < float(cs[a2]["l"]):
                    done = True
                    break
            p_abs = 20 if done else 10
            abs_txt = (
                f"{cs[a2]['label']} absorbed {'selling' if side > 0 else 'buying'} "
                f"on {fl[a2]['vr']:.1f}\u00d7 volume"
                + (", then price closed beyond it." if done else ", not resolved yet.")
            )
            break
        if cell_abs and (cell_abs["side"] == "bull") == (side > 0) and p_abs < 20:
            p_abs = 20
            abs_txt = (
                f"At {fmt0(cell_abs['cell']['price'])} ({cell_abs['k']['label']}) "
                f"the footprint shows {'selling' if side > 0 else 'buying'} absorbed."
            )

        p_press = js_round(20 * _clamp01((pressure - 0.45) / 0.15)) if order_flow_available else 0

        key = "ask" if side > 0 else "bid"
        pre_slice = cs[max(0, comp["a"] - 5) : comp["a"]]
        pre_avg = avg([float(k.get(key, 0) or 0) for k in pre_slice]) if pre_slice else 0.0
        zone_avg = avg([float(k.get(key, 0) or 0) for k in w[-3:]])
        if order_flow_available and pre_avg > 0:
            dep = zone_avg / pre_avg
            p_dep = 15 if dep <= DEPLETION_RATIO else (8 if dep <= DEPLETION_MILD_RATIO else 0)
        else:
            dep = 1.0
            p_dep = 0

        half = len(w) // 2
        early = w[:half]
        late = w[half:]
        if early and late:
            rising = (
                min(float(k["l"]) for k in late) >= min(float(k["l"]) for k in early)
                if side > 0
                else max(float(k["h"]) for k in late) <= max(float(k["h"]) for k in early)
            )
        else:
            rising = False
        e_idx = comp["e"]
        v_ok = False
        if e_idx < len(vwap_series):
            v_ok = float(cs[e_idx]["c"]) > vwap_series[e_idx] if side > 0 else float(cs[e_idx]["c"]) < vwap_series[e_idx]
        p_str = (10 if v_ok else 0) + (10 if rising else 0)

        score = p_comp + p_abs + p_press + p_dep + p_str
        level = "High" if score >= READINESS_HIGH else ("Building" if score >= READINESS_BUILDING else "Low")
        state = "triggered" if brk else ("alert" if score >= PRE_BREAKOUT_ALERT else "forming")
        side_word = "offers" if side > 0 else "bids"
        brk_level = comp["hi"] if (brk and brk["side"] > 0) or (not brk and side > 0) else comp["lo"]

        setup = {
            "side": side,
            "score": score,
            "level": level,
            "state": state,
            "comp": comp,
            "brk": brk,
            "checks": [
                {
                    "name": "Compression",
                    "val": "Detected" if p_comp >= 12 else "Weak",
                    "ok": p_comp >= 12,
                    "text": f"{comp['len']} candles with a range {fmt_pct(comp['ratio'])} of normal, between {fmt0(comp['lo'])} and {fmt0(comp['hi'])}.",
                },
                {
                    "name": "Absorption",
                    "val": "Confirmed" if p_abs >= 20 else ("Candidate" if p_abs >= 10 else "None"),
                    "ok": p_abs >= 10,
                    "text": abs_txt,
                },
                {
                    "name": "Buy Pressure" if side > 0 else "Sell Pressure",
                    "val": "Increasing" if p_press >= 14 else ("Steady" if p_press >= 10 else "Weak"),
                    "ok": p_press >= 10,
                    "text": (
                        f"{fmt_pct(pressure)} of volume inside the zone traded on the {'ask' if side > 0 else 'bid'} (estimated)."
                        if order_flow_available
                        else "Order flow unavailable for backfilled candles."
                    ),
                },
                {
                    "name": "Liquidity Depletion",
                    "val": "Yes" if p_dep > 0 else "No",
                    "ok": p_dep > 0,
                    "text": (
                        f"Resting {side_word} in the top 5 levels fell {fmt_pct(1.0 - dep)} versus before the zone."
                        if p_dep > 0
                        else f"No clear thinning of resting {side_word} yet."
                    ),
                },
                {
                    "name": "Breakout",
                    "val": "Triggered" if brk else "Pending",
                    "ok": bool(brk),
                    "text": (
                        f"{cs[brk['i']]['label']} closed {'above' if brk['side'] > 0 else 'below'} {fmt0(brk_level)} on {fl[brk['i']]['vr']:.1f}\u00d7 volume."
                        if brk
                        else f"Waiting for a close {'above' if side > 0 else 'below'} {fmt0(brk_level)}."
                    ),
                },
            ],
        }

    return {"comp": comp, "brk": brk, "setup": setup}


def detect_callouts(
    cs: list[dict[str, Any]],
    fl: list[dict[str, Any]],
    comp: dict[str, Any] | None,
    brk: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    n = len(cs)
    callouts: list[dict[str, Any]] = []
    start = max(3, n - 32)
    for i in range(start, n):
        f = fl[i]
        if not f or "rr" not in f:
            continue
        up = float(cs[i]["c"]) >= float(cs[i]["o"])
        ts = cs[i].get("ts")
        if f.get("vacuum"):
            callouts.append({"i": i, "ts": ts, "code": "LV", "label": "Liquidity Vacuum", "up": up})
        if f.get("absorb"):
            down = float(cs[i]["c"]) <= float(cs[i - 3]["c"])
            callouts.append({"i": i, "ts": ts, "code": "AB", "label": "Absorption Candidate", "up": not down})
            for j in range(i + 1, n):
                beyond = 1 if float(cs[j]["c"]) > float(cs[i]["h"]) else (-1 if float(cs[j]["c"]) < float(cs[i]["l"]) else 0)
                if not beyond:
                    continue
                if beyond != (1 if down else -1):
                    callouts.append(
                        {"i": j, "ts": cs[j].get("ts"), "code": "ABF", "label": "Absorption Failure", "up": beyond > 0}
                    )
                break
        if f.get("init") and not (brk and i >= brk["i"]):
            callouts.append({"i": i, "ts": ts, "code": "IA", "label": "Initiative Activity", "up": int(f["dir"]) > 0})
        if f.get("quiet") and not (comp and i >= comp["a"]):
            callouts.append({"i": i, "ts": ts, "code": "IN", "label": "Inactivity", "up": True})
    return callouts
