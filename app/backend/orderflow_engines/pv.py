"""
Layer 1: Price and Volume engine.
Independent of order flow and market structure. Ported verbatim from reference JS.
"""

from __future__ import annotations

from typing import Any

from orderflow_engines import avg, fmt0, fmt_pct
from orderflow_engines.config import (
    AB_RR_MAX,
    AB_VR_MIN,
    BASELINE_LOOKBACK,
    IA_CLOSE_HIGH,
    IA_CLOSE_LOW,
    IA_RR_MIN,
    IA_VR_MIN,
    IN_RR_MAX,
    IN_VR_MAX,
    LV_RR_MIN,
    LV_VR_MAX,
    PULLBACK_VR_MAX,
)


def compute_pv_features(cs: list[dict[str, Any]], tick: float) -> list[dict[str, Any]]:
    fl: list[dict[str, Any]] = []
    for i, k in enumerate(cs):
        base = cs[max(0, i - BASELINE_LOOKBACK) : i]
        if len(base) < 3:
            fl.append({})
            continue
        avg_v = avg([float(x["v"]) for x in base])
        avg_r = avg([float(x["h"]) - float(x["l"]) + tick for x in base])
        if avg_v <= 0 or avg_r <= 0:
            fl.append({})
            continue
        rng = float(k["h"]) - float(k["l"]) + tick
        span = float(k["h"]) - float(k["l"])
        cl = (float(k["c"]) - float(k["l"])) / span if span > 0 else 0.5
        vr = float(k["v"]) / avg_v
        rr = rng / avg_r
        fl.append(
            {
                "vr": vr,
                "rr": rr,
                "cl": cl,
                "vacuum": rr >= LV_RR_MIN and vr <= LV_VR_MAX,
                "absorb": vr >= AB_VR_MIN and rr <= AB_RR_MAX,
                "init": vr >= IA_VR_MIN and rr >= IA_RR_MIN and (cl >= IA_CLOSE_HIGH or cl <= IA_CLOSE_LOW),
                "dir": 1 if cl >= IA_CLOSE_HIGH else -1,
                "quiet": vr <= IN_VR_MAX and rr <= IN_RR_MAX,
            }
        )
    return fl


def analyze_pv(cs: list[dict[str, Any]], tick: float) -> dict[str, Any]:
    n = len(cs)
    fl = compute_pv_features(cs, tick)
    facts: list[dict[str, Any]] = []
    score = 0

    # Absorption candidate + resolution (latest in cs[-9:-1])
    abs_info: dict[str, Any] | None = None
    for a in range(n - 2, max(n - 9, 2), -1):
        if not fl[a].get("absorb"):
            continue
        A = cs[a]
        down = float(A["c"]) <= float(cs[a - 3]["c"])
        res = "pending"
        for j in range(a + 1, n):
            if down:
                if float(cs[j]["c"]) > float(A["h"]):
                    res = "bull"
                    break
                if float(cs[j]["c"]) < float(A["l"]):
                    res = "bear"
                    break
            else:
                if float(cs[j]["c"]) < float(A["l"]):
                    res = "bear"
                    break
                if float(cs[j]["c"]) > float(A["h"]):
                    res = "bull"
                    break
        abs_info = {"a": a, "ts": A.get("ts"), "A": A, "down": down, "res": res}
        break

    if abs_info and abs_info["res"] != "pending":
        s = 2 if abs_info["res"] == "bull" else -2
        score += s
        q = fl[abs_info["a"]]
        A = abs_info["A"]
        failed_ab = (1 if s > 0 else -1) != (1 if abs_info["down"] else -1)
        facts.append(
            {
                "tone": "bull" if s > 0 else "bear",
                "title": ("Absorption at the low" if abs_info["down"] else "Absorption at the high")
                + (" failed" if failed_ab else ", confirmed"),
                "text": (
                    f"{A['label']} traded {q['vr']:.1f}\u00d7 normal volume in a range only {q['rr']:.1f}\u00d7 normal, "
                    f"then price closed {'above' if s > 0 else 'below'} {fmt0(A['h'] if s > 0 else A['l'])}"
                    + (
                        ". The level did not hold, so the move continued through it."
                        if failed_ab
                        else ". The pressure was absorbed."
                    )
                ),
                "i": abs_info["a"],
                "ts": A.get("ts"),
                "price": A["h"] if s > 0 else A["l"],
            }
        )
    elif abs_info:
        A = abs_info["A"]
        facts.append(
            {
                "tone": "warn",
                "title": "Absorption candidate, not resolved",
                "text": f"{A['label']} has heavy volume in a tight range. A close beyond {fmt0(A['l'])} to {fmt0(A['h'])} decides it.",
                "i": abs_info["a"],
                "ts": A.get("ts"),
                "price": A["c"],
            }
        )

    # Initiative activity in last 6 candles
    for i in range(n - 1, max(-1, n - 7), -1):
        if fl[i].get("init"):
            s = int(fl[i]["dir"])
            score += s
            facts.append(
                {
                    "tone": "bull" if s > 0 else "bear",
                    "title": "Initiative buying" if s > 0 else "Initiative selling",
                    "text": (
                        f"{cs[i]['label']} had {fl[i]['vr']:.1f}\u00d7 normal volume, {fl[i]['rr']:.1f}\u00d7 normal range "
                        f"and closed in the {'top ' if s > 0 else 'bottom '}{fmt_pct(1.0 - fl[i]['cl'] if s > 0 else fl[i]['cl'])} of its range."
                    ),
                    "i": i,
                    "ts": cs[i].get("ts"),
                    "price": cs[i]["c"],
                }
            )
            break

    # Liquidity vacuum in last 3 candles
    for i in range(n - 1, max(-1, n - 4), -1):
        if fl[i].get("vacuum"):
            facts.append(
                {
                    "tone": "warn",
                    "title": "Liquidity vacuum",
                    "text": (
                        f"{cs[i]['label']} moved {fl[i]['rr']:.1f}\u00d7 the normal range on only "
                        f"{fmt_pct(fl[i]['vr'])} of normal volume. Thin moves like this often retrace."
                    ),
                    "i": i,
                    "ts": cs[i].get("ts"),
                    "price": cs[i]["c"],
                }
            )
            break

    # Pullback on light volume
    if fl[n - 1].get("vr") is not None and fl[n - 2].get("vr") is not None:
        last_two_vr = avg([float(fl[n - 1]["vr"]), float(fl[n - 2]["vr"])])
        peak = max(float(k["h"]) for k in cs[-5:])
        if float(cs[n - 1]["c"]) < peak and last_two_vr < PULLBACK_VR_MAX:
            facts.append(
                {
                    "tone": "info",
                    "title": "Pullback on light volume",
                    "text": (
                        f"Price is {fmt0(peak - float(cs[n - 1]['c']))} points off the recent high on "
                        f"{fmt_pct(last_two_vr)} of normal volume. Healthy pullbacks fade on lower volume."
                    ),
                    "i": n - 1,
                    "ts": cs[n - 1].get("ts"),
                    "price": cs[n - 1]["c"],
                }
            )

    if fl[n - 1].get("quiet"):
        facts.append(
            {
                "tone": "warn",
                "title": "Inactivity",
                "text": "The last candle was quiet on both volume and range. Conviction is low.",
                "i": n - 1,
                "ts": cs[n - 1].get("ts"),
                "price": cs[n - 1]["c"],
            }
        )

    if not facts:
        facts.append(
            {
                "tone": "info",
                "title": "Normal activity",
                "text": "No absorption, initiative or vacuum in the last few candles.",
                "i": n - 1,
                "ts": cs[n - 1].get("ts"),
                "price": cs[n - 1]["c"],
            }
        )

    return {
        "score": max(-3, min(3, score)),
        "facts": facts,
        "fl": fl,
        "absInfo": abs_info,
    }
