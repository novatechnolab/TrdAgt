"""
Computes, per symbol and per lookback window (30/60/90d):
  - price trend (9/21 MA structure + period return)
  - volume trend (recent-5d avg vs period avg, as a ratio)
  - delivery trend (recent-5d avg vs period avg, in percentage points) + percentile rank
  - alignment score (-2..+2)
  - traction quadrant (confirm-up / confirm-down / div-bear / div-bull / none)

Mirrors the logic used in the standalone HTML prototype so the real board
behaves identically once wired to live data.
"""
import config


def _avg(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def compute_metrics(symbol, name, rows, period_days):
    """
    rows: chronological list of sqlite3.Row with date, close, traded_qty,
          delivery_qty, delivery_pct — already sliced to `period_days` length
          by the caller (db.get_series(conn, symbol, period_days)).
    """
    window = [r for r in rows if r["close"] is not None]
    if len(window) < 5:
        return None  # not enough history yet for this symbol/period

    first, last = window[0], window[-1]

    # ---- price trend ----
    price_ret = (last["close"] - first["close"]) / first["close"] * 100
    short_ma = _avg([r["close"] for r in window[-min(9, len(window)):]])
    long_ma = _avg([r["close"] for r in window[-min(21, len(window)):]])

    price_trend = "Sideways"
    if short_ma and long_ma:
        if short_ma > long_ma * 1.004 and price_ret > config.PRICE_TREND_MIN_RET:
            price_trend = "Uptrend"
        elif short_ma < long_ma * 0.996 and price_ret < -config.PRICE_TREND_MIN_RET:
            price_trend = "Downtrend"

    # ---- volume trend ----
    vols = [r["traded_qty"] for r in window if r["traded_qty"]]
    avg_vol = _avg(vols)
    recent_vol = _avg(vols[-5:]) if len(vols) >= 5 else avg_vol
    vol_ratio = (recent_vol / avg_vol) if avg_vol else 1.0

    vol_trend = "Normal"
    if vol_ratio > config.VOL_SURGE_RATIO:
        vol_trend = "Surge"
    elif vol_ratio < config.VOL_DRYUP_RATIO:
        vol_trend = "Dry-up"

    # ---- delivery trend ----
    delivs = [r["delivery_pct"] for r in window if r["delivery_pct"] is not None]
    if not delivs:
        del_trend, del_change_pts, del_rank, last_del = "Unknown", 0, None, None
    else:
        avg_del = _avg(delivs)
        recent_del = _avg(delivs[-5:]) if len(delivs) >= 5 else avg_del
        del_change_pts = recent_del - avg_del
        last_del = delivs[-1]

        del_trend = "Stable"
        if del_change_pts > config.DELIVERY_EXPAND_PTS:
            del_trend = "Expanding"
        elif del_change_pts < config.DELIVERY_CONTRACT_PTS:
            del_trend = "Contracting"

        sorted_d = sorted(delivs)
        del_rank = sorted_d.index(next(v for v in sorted_d if v >= last_del)) / len(sorted_d) * 100

    # ---- alignment score (-2..+2) ----
    score = 0
    if price_trend == "Uptrend":
        score += 1
    elif price_trend == "Downtrend":
        score -= 1

    if vol_trend == "Surge":
        if price_trend == "Uptrend":
            score += 1
        elif price_trend == "Downtrend":
            score -= 1

    if del_trend == "Expanding" and price_trend != "Downtrend":
        score += 1
    if del_trend == "Contracting" and price_trend == "Uptrend":
        score -= 1

    score = max(-2, min(2, round(score)))

    # ---- traction quadrant ----
    price_up = price_ret > config.QUADRANT_PRICE_MOVE_PCT
    price_down = price_ret < -config.QUADRANT_PRICE_MOVE_PCT
    del_up = del_change_pts > config.QUADRANT_DELIVERY_MOVE_PTS if delivs else False
    del_down = del_change_pts < -config.QUADRANT_DELIVERY_MOVE_PTS if delivs else False

    if price_up and del_up:
        quadrant = "confirm-up"
    elif price_down and del_down:
        quadrant = "confirm-down"
    elif price_up and del_down:
        quadrant = "div-bear"
    elif price_down and del_up:
        quadrant = "div-bull"
    else:
        quadrant = "none"

    return {
        "symbol": symbol,
        "name": name,
        "price": round(last["close"], 2),
        "chg": round(price_ret, 2),
        "priceTrend": price_trend,
        "volRatio": round(vol_ratio, 2),
        "volTrend": vol_trend,
        "delPct": round(last_del, 1) if last_del is not None else None,
        "delTrend": del_trend,
        "delChangePts": round(del_change_pts, 2) if delivs else None,
        "delRank": round(del_rank, 1) if del_rank is not None else None,
        "score": score,
        "quadrant": quadrant,
        "sparkline": [r["delivery_pct"] for r in window[-20:] if r["delivery_pct"] is not None],
    }
