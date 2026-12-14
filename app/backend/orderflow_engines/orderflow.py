"""
Layer 2: Estimated Order Flow engine (tick rule + top-5 depth).
Returns score 0 and an explicit notice when order_flow_available is False.
"""

from __future__ import annotations

from typing import Any

from orderflow_engines import avg, fmt0, fmt_pct, fmt_signed, fmt_signed_pct
from orderflow_engines.config import (
    CELL_ABS_AVG_MULT,
    CELL_ABS_CLOSE_FRAC,
    CELL_ABS_MULT,
    DEPLETION_RATIO,
    EXHAUST_PREV3_ABS,
    EXHAUST_RATIO,
)


def _ratio(k: dict[str, Any]) -> float:
    v = float(k.get("v", 0) or 0)
    return (float(k.get("d", 0) or 0) / v) if v > 0 else 0.0


def analyze_orderflow(
    cs: list[dict[str, Any]],
    live: dict[str, Any],
    order_flow_available: bool = True,
) -> dict[str, Any]:
    if not order_flow_available:
        return {
            "score": 0,
            "facts": [
                {
                    "tone": "info",
                    "title": "Order flow unavailable",
                    "text": "Order flow is not available for backfilled candles.",
                    "i": len(cs) - 1,
                    "ts": cs[-1].get("ts") if cs else None,
                    "price": cs[-1]["c"] if cs else 0,
                }
            ],
            "cell_abs": None,
            "low_i": -1,
            "hi_i": -1,
        }

    n = len(cs)
    facts: list[dict[str, Any]] = []
    score = 0

    low_i = max(0, n - 10)
    for i in range(max(0, n - 10), n):
        if float(cs[i]["l"]) < float(cs[low_i]["l"]):
            low_i = i

    hi_i = max(0, n - 10)
    for i in range(max(0, n - 10), n):
        if float(cs[i]["h"]) > float(cs[hi_i]["h"]):
            hi_i = i

    def prev3(idx: int) -> float:
        return avg([_ratio(cs[idx - 1]), _ratio(cs[idx - 2]), _ratio(cs[idx - 3])])

    exhaust_low_i = -1
    if low_i >= 3 and low_i < n - 1 and float(cs[low_i].get("v", 0) or 0) > 0:
        p3 = prev3(low_i)
        r_low = _ratio(cs[low_i])
        if r_low > EXHAUST_RATIO * p3 and p3 < -EXHAUST_PREV3_ABS:
            score += 2
            exhaust_low_i = low_i
            facts.append(
                {
                    "tone": "bull",
                    "title": "Lower low on weaker selling",
                    "text": (
                        f"{cs[low_i]['label']} made a new low at {fmt0(cs[low_i]['l'])} but delta was "
                        f"{fmt_signed_pct(r_low)} of volume against {fmt_signed_pct(p3)} on the three candles before. "
                        f"Sellers are running out of force."
                    ),
                    "i": low_i,
                    "ts": cs[low_i].get("ts"),
                    "price": cs[low_i]["l"],
                }
            )
    if exhaust_low_i < 0 and hi_i >= 3 and hi_i < n - 1 and float(cs[hi_i].get("v", 0) or 0) > 0:
        p3 = prev3(hi_i)
        r_hi = _ratio(cs[hi_i])
        if r_hi < EXHAUST_RATIO * p3 and p3 > EXHAUST_PREV3_ABS:
            score -= 2
            facts.append(
                {
                    "tone": "bear",
                    "title": "Higher high on weaker buying",
                    "text": (
                        f"{cs[hi_i]['label']} made a new high at {fmt0(cs[hi_i]['h'])} but delta was only "
                        f"{fmt_signed_pct(r_hi)} of volume against {fmt_signed_pct(p3)} before. "
                        f"Buyers are running out of force."
                    ),
                    "i": hi_i,
                    "ts": cs[hi_i].get("ts"),
                    "price": cs[hi_i]["h"],
                }
            )

    # Cell absorption at extreme price cell (last 7 closed before last)
    cell_abs: dict[str, Any] | None = None
    for i in range(n - 2, max(-1, n - 9), -1):
        k = cs[i]
        cells = k.get("cells") or []
        if not cells or float(k.get("v", 0) or 0) <= 0:
            continue
        low_cell = cells[0]
        hi_cell = cells[-1]
        avg_cell = float(k["v"]) / len(cells)
        rng = float(k["h"]) - float(k["l"])
        if (
            float(low_cell["buy"]) >= CELL_ABS_MULT * float(low_cell["sell"])
            and (float(low_cell["buy"]) + float(low_cell["sell"])) >= CELL_ABS_AVG_MULT * avg_cell
            and float(k["c"]) > float(k["l"]) + CELL_ABS_CLOSE_FRAC * rng
        ):
            cell_abs = {"i": i, "ts": k.get("ts"), "k": k, "side": "bull", "cell": low_cell}
            break
        if (
            float(hi_cell["sell"]) >= CELL_ABS_MULT * float(hi_cell["buy"])
            and (float(hi_cell["buy"]) + float(hi_cell["sell"])) >= CELL_ABS_AVG_MULT * avg_cell
            and float(k["c"]) < float(k["h"]) - CELL_ABS_CLOSE_FRAC * rng
        ):
            cell_abs = {"i": i, "ts": k.get("ts"), "k": k, "side": "bear", "cell": hi_cell}
            break

    if cell_abs:
        s = 2 if cell_abs["side"] == "bull" else -2
        score += s
        c_row = cell_abs["cell"]
        k_bar = cell_abs["k"]
        took = int(round(c_row["buy"] if s > 0 else c_row["sell"]))
        other = int(round(c_row["sell"] if s > 0 else c_row["buy"]))
        facts.append(
            {
                "tone": cell_abs["side"],
                "title": "Buyers absorbed the selling at the low" if s > 0 else "Sellers absorbed the buying at the high",
                "text": (
                    f"At {fmt0(c_row['price'])} ({k_bar['label']}), "
                    f"{'buyers took ' if s > 0 else 'sellers took '}{took:,} units against {other:,} "
                    f"from the other side, and price closed away from it."
                ),
                "i": cell_abs["i"],
                "ts": k_bar.get("ts"),
                "price": c_row["price"],
            }
        )

    # Cumulative delta vs price over 7 candles (cs[n-1] - cs[n-8])
    if n >= 8:
        cum_chg = float(cs[n - 1]["cum"]) - float(cs[n - 8]["cum"])
        px_chg = float(cs[n - 1]["c"]) - float(cs[n - 8]["c"])
        if cum_chg * px_chg > 0:
            s = 1 if cum_chg > 0 else -1
            score += s
            facts.append(
                {
                    "tone": "bull" if s > 0 else "bear",
                    "title": "Cumulative delta rising with price" if s > 0 else "Cumulative delta falling with price",
                    "text": f"Over the last 7 candles cumulative delta moved {fmt_signed(cum_chg)} while price moved {fmt_signed(px_chg)} points. Aggressive flow agrees with price.",
                    "i": n - 1,
                    "ts": cs[n - 1].get("ts"),
                    "price": cs[n - 1]["c"],
                }
            )
        elif cum_chg * px_chg < 0:
            s = 1 if cum_chg > 0 else -1
            score += s * 2
            facts.append(
                {
                    "tone": "bull" if s > 0 else "bear",
                    "title": "Delta divergence",
                    "text": f"Cumulative delta moved {fmt_signed(cum_chg)} while price moved {fmt_signed(px_chg)} points. Aggressive traders disagree with price.",
                    "i": n - 1,
                    "ts": cs[n - 1].get("ts"),
                    "price": cs[n - 1]["c"],
                }
            )

    # Liquidity depletion (top-5 depth only)
    if n >= 7:
        ask_now = avg([float(cs[n - 1].get("ask", 0) or 0), float(cs[n - 2].get("ask", 0) or 0)])
        ask_base = avg([float(k.get("ask", 0) or 0) for k in cs[n - 7 : n - 2]])
        bid_now = avg([float(cs[n - 1].get("bid", 0) or 0), float(cs[n - 2].get("bid", 0) or 0)])
        bid_base = avg([float(k.get("bid", 0) or 0) for k in cs[n - 7 : n - 2]])
        if ask_base > 0 and ask_now <= DEPLETION_RATIO * ask_base and float(cs[n - 1]["c"]) >= float(cs[n - 3]["c"]):
            score += 1
            facts.append(
                {
                    "tone": "bull",
                    "title": "Offers thinning above price",
                    "text": f"Resting sell quantity in the top 5 levels is down {fmt_pct(1.0 - ask_now / ask_base)} over two candles while price held. Less liquidity stands in the way of a move up.",
                    "i": n - 1,
                    "ts": cs[n - 1].get("ts"),
                    "price": cs[n - 1]["c"],
                }
            )
        elif bid_base > 0 and bid_now <= DEPLETION_RATIO * bid_base and float(cs[n - 1]["c"]) <= float(cs[n - 3]["c"]):
            score -= 1
            facts.append(
                {
                    "tone": "bear",
                    "title": "Bids thinning below price",
                    "text": f"Resting buy quantity in the top 5 levels is down {fmt_pct(1.0 - bid_now / bid_base)} over two candles while price sagged.",
                    "i": n - 1,
                    "ts": cs[n - 1].get("ts"),
                    "price": cs[n - 1]["c"],
                }
            )

    # Buy share of last 3 candles (context only)
    last3 = cs[-3:]
    tot_v3 = sum(float(k.get("v", 0) or 0) for k in last3)
    if tot_v3 > 0:
        share = sum(float(k.get("buy", 0) or 0) for k in last3) / tot_v3
        facts.append(
            {
                "tone": "info",
                "title": "Aggressive buyers versus sellers",
                "text": f"{fmt_pct(share)} of the last three candles traded at the ask, {fmt_pct(1.0 - share)} at the bid (estimated from the tick rule).",
                "i": n - 1,
                "ts": cs[n - 1].get("ts"),
                "price": cs[n - 1]["c"],
            }
        )

    # Forming candle note (not scored)
    if live and float(live.get("v", 0) or 0) > 0 and live is not cs[-1]:
        lr = float(live.get("d", 0) or 0) / float(live["v"])
        facts.append(
            {
                "tone": "info",
                "title": f"Forming candle ({live['label']})",
                "text": f"Delta so far {fmt_signed(live.get('d', 0))} ({fmt_pct(lr)} of volume). Early reading only, not scored.",
                "i": n,
                "ts": live.get("ts"),
                "price": live["c"],
            }
        )

    return {
        "score": max(-3, min(3, score)),
        "facts": facts,
        "cell_abs": cell_abs,
        "low_i": low_i,
        "hi_i": hi_i,
    }
