"""
F&O Quarterly Results Analyzer (generic — any quarter, not Q1-specific)
------------------------------------------------------------------------
Always pulls whatever the LATEST reported quarter is for each symbol
(Q1/Q2/Q3/Q4, any fiscal year) from screener.in — Revenue, Net Profit, OPM% —
classifies each as Good/Bad/Positive/Negative based on YoY and QoQ trends,
and serves a dashboard UI.

Run:
    pip install -r requirements.txt
    python app.py
Then open http://localhost:5050
"""

import re
import json
import sqlite3
import time
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup
from flask import Flask, jsonify, request, render_template

app = Flask(__name__)

DB_PATH = "results_cache.db"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# ---------------------------------------------------------------------------
# F&O symbol universe (NSE). Trim/extend this list as NSE revises its F&O
# ban/inclusion list periodically -- update from nseindia.com F&O security
# list when needed. This is a representative set covering major F&O names.
# ---------------------------------------------------------------------------
FNO_SYMBOLS = {
    "AARTIIND","ABB","ABCAPITAL","ABFRL","ACC","ADANIENSOL","ADANIENT","ADANIGREEN",
    "ADANIPORTS","ALKEM","AMBER","AMBUJACEM","ANGELONE","APLAPOLLO","APOLLOHOSP",
    "APOLLOTYRE","ASHOKLEY","ASIANPAINT","ASTRAL","ATUL","AUBANK","AUROPHARMA",
    "AXISBANK","BAJAJ-AUTO","BAJAJFINSV","BAJFINANCE","BALKRISIND","BANDHANBNK",
    "BANKBARODA","BANKINDIA","BATAINDIA","BEL","BERGEPAINT","BHARATFORG","BHARTIARTL",
    "BHEL","BIOCON","BOSCHLTD","BPCL","BRITANNIA","BSE","BSOFT","CAMS","CANBK",
    "CANFINHOME","CDSL","CESC","CGPOWER","CHAMBLFERT","CHOLAFIN","CIPLA","COALINDIA",
    "COFORGE","COLPAL","CONCOR","COROMANDEL","CROMPTON","CUB","CUMMINSIND","CYIENT",
    "DABUR","DALBHARAT","DEEPAKNTR","DELHIVERY","DIVISLAB","DIXON","DLF","DMART",
    "DRREDDY","EICHERMOT","ESCORTS","EXIDEIND","FEDERALBNK","GAIL","GLENMARK",
    "GMRAIRPORT","GNFC","GODREJCP","GODREJPROP","GRANULES","GRASIM","GUJGASLTD",
    "HAL","HAVELLS","HCLTECH","HDFCAMC","HDFCBANK","HDFCLIFE","HEROMOTOCO",
    "HFCL","HINDALCO","HINDCOPPER","HINDPETRO","HINDUNILVR","HUDCO","IBULHSGFIN",
    "ICICIBANK","ICICIGI","ICICIPRULI","IDEA","IDFCFIRSTB","IEX","IGL","INDHOTEL",
    "INDIACEM","INDIAMART","INDIGO","INDUSINDBK","INDUSTOWER","INFY","INOXWIND",
    "IOC","IPCALAB","IRB","IRCTC","IRFC","ITC","JINDALSTEL","JIOFIN","JKCEMENT",
    "JSWENERGY","JSWSTEEL","JUBLFOOD","KALYANKJIL","KEI","KOTAKBANK","KPITTECH",
    "LALPATHLAB","LAURUSLABS","LICHSGFIN","LICI","LODHA","LT","LTF","LTIM","LTTS",
    "LUPIN","M&M","M&MFIN","MANAPPURAM","MARICO","MARUTI","MAXHEALTH","MCX",
    "METROPOLIS","MFSL","MGL","MOTHERSON","MPHASIS","MRF","MUTHOOTFIN","NATIONALUM",
    "NAUKRI","NAVINFLUOR","NBCC","NCC","NESTLEIND","NHPC","NMDC","NTPC","NYKAA",
    "OBEROIRLTY","OFSS","OIL","ONGC","PAGEIND","PATANJALI","PAYTM","PEL","PERSISTENT",
    "PETRONET","PFC","PHOENIXLTD","PIDILITIND","PIIND","PNB","PNBHOUSING","POLICYBZR",
    "POLYCAB","POONAWALLA","POWERGRID","PRESTIGE","PVRINOX","RAMCOCEM","RBLBANK",
    "RECLTD","RELIANCE","SAIL","SBICARD","SBILIFE","SBIN","SHREECEM","SHRIRAMFIN",
    "SIEMENS","SJVN","SOLARINDS","SONACOMS","SRF","STAR","SUNPHARMA","SUNTV",
    "SUPREMEIND","SYNGENE","TATACHEM","TATACOMM","TATACONSUM","TATAELXSI",
    "TATAMOTORS","TATAPOWER","TATASTEEL","TATATECH","TCS","TECHM","TIINDIA",
    "TITAGARH","TITAN","TORNTPHARM","TORNTPOWER","TRENT","TVSMOTOR","UBL",
    "ULTRACEMCO","UNIONBANK","UNITDSPR","UPL","VBL","VEDL","VOLTAS","WIPRO",
    "YESBANK","ZEEL","ZYDUSLIFE","TI",
}


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS results_cache (
            symbol TEXT PRIMARY KEY,
            quarter_label TEXT,
            revenue REAL,
            revenue_yoy REAL,
            revenue_qoq REAL,
            net_profit REAL,
            profit_yoy REAL,
            profit_qoq REAL,
            opm REAL,
            opm_prev_yoy REAL,
            opm_prev_qoq REAL,
            verdict TEXT,
            reasons TEXT,
            fetched_at TEXT,
            raw_status TEXT
        )
    """)
    conn.commit()
    conn.close()


def clean_num(text):
    """Parse a screener.in table cell into a float. Handles commas, %, -- etc."""
    if text is None:
        return None
    t = text.strip().replace(",", "").replace("%", "")
    if t in ("", "-", "--"):
        return None
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()")
    try:
        val = float(t)
        return -val if neg else val
    except ValueError:
        return None


def pct_change(curr, prev):
    if curr is None or prev is None or prev == 0:
        return None
    return round(((curr - prev) / abs(prev)) * 100, 2)


def fetch_screener_quarterly(symbol):
    """
    Scrapes the 'Quarterly Results' table from screener.in for a given NSE symbol.
    Tries consolidated first, falls back to standalone.
    Returns dict with quarter labels + Sales/Net Profit/OPM% rows, or None on failure.
    """
    for variant in ("consolidated", ""):
        url = f"https://www.screener.in/company/{symbol}/{variant}/".rstrip("/") + "/"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=15)
        except requests.RequestException as e:
            continue
        if resp.status_code != 200:
            continue

        soup = BeautifulSoup(resp.text, "lxml")
        section = soup.find("section", {"id": "quarters"})
        if not section:
            continue
        table = section.find("table")
        if not table:
            continue

        headers_row = table.find("thead").find_all("th")
        # first <th> is row label, rest are quarter period labels e.g. "Jun 2026"
        quarter_labels = [th.get_text(strip=True) for th in headers_row[1:]]

        rows = {}
        for tr in table.find("tbody").find_all("tr"):
            cells = tr.find_all("td")
            if not cells:
                continue
            label = cells[0].get_text(strip=True).replace("+", "").strip()
            values = [clean_num(td.get_text(strip=True)) for td in cells[1:]]
            rows[label] = values

        # Normalize expected row names (screener label variants)
        sales_row = rows.get("Sales") or rows.get("Revenue") or rows.get("Sales ")
        profit_row = rows.get("Net Profit") or rows.get("Net Profit ")
        opm_row = rows.get("OPM %") or rows.get("OPM%")

        if not sales_row or not profit_row:
            continue

        return {
            "url": url,
            "quarter_labels": quarter_labels,
            "sales": sales_row,
            "net_profit": profit_row,
            "opm": opm_row,
        }

    return None


def analyze(symbol, data):
    """Rule-based Good/Bad/Positive/Negative classification."""
    labels = data["quarter_labels"]
    sales = data["sales"]
    profit = data["net_profit"]
    opm = data["opm"] or [None] * len(labels)

    n = len(labels)
    if n < 5:
        return {"verdict": "Insufficient Data", "reasons": ["Not enough quarters returned"]}

    latest_q = labels[-1]
    curr_sales, prev_q_sales, yoy_sales = sales[-1], sales[-2], sales[-5] if n >= 5 else None
    curr_profit, prev_q_profit, yoy_profit = profit[-1], profit[-2], profit[-5] if n >= 5 else None
    curr_opm, prev_q_opm, yoy_opm = opm[-1], opm[-2], opm[-5] if n >= 5 else None

    rev_yoy = pct_change(curr_sales, yoy_sales)
    rev_qoq = pct_change(curr_sales, prev_q_sales)
    profit_yoy = pct_change(curr_profit, yoy_profit)
    profit_qoq = pct_change(curr_profit, prev_q_profit)
    opm_yoy_delta = round(curr_opm - yoy_opm, 2) if (curr_opm is not None and yoy_opm is not None) else None
    opm_qoq_delta = round(curr_opm - prev_q_opm, 2) if (curr_opm is not None and prev_q_opm is not None) else None

    reasons = []
    score = 0

    if rev_yoy is not None:
        if rev_yoy >= 15:
            score += 2; reasons.append(f"Strong revenue growth YoY (+{rev_yoy}%)")
        elif rev_yoy >= 5:
            score += 1; reasons.append(f"Moderate revenue growth YoY (+{rev_yoy}%)")
        elif rev_yoy >= 0:
            reasons.append(f"Flat revenue YoY ({rev_yoy}%)")
        else:
            score -= 2; reasons.append(f"Revenue declined YoY ({rev_yoy}%)")

    if profit_yoy is not None:
        if profit_yoy >= 15:
            score += 2; reasons.append(f"Strong profit growth YoY (+{profit_yoy}%)")
        elif profit_yoy >= 5:
            score += 1; reasons.append(f"Moderate profit growth YoY (+{profit_yoy}%)")
        elif profit_yoy >= 0:
            reasons.append(f"Flat profit YoY ({profit_yoy}%)")
        else:
            score -= 2; reasons.append(f"Profit declined YoY ({profit_yoy}%)")

    if opm_yoy_delta is not None:
        if opm_yoy_delta >= 1:
            score += 1; reasons.append(f"Margin expanded YoY (+{opm_yoy_delta} pts)")
        elif opm_yoy_delta <= -1:
            score -= 1; reasons.append(f"Margin contracted YoY ({opm_yoy_delta} pts)")

    if score >= 3:
        verdict = "Strong Positive"
    elif score >= 1:
        verdict = "Positive"
    elif score == 0:
        verdict = "Neutral"
    elif score >= -2:
        verdict = "Negative"
    else:
        verdict = "Strong Negative"

    return {
        "quarter_label": latest_q,
        "revenue": curr_sales,
        "revenue_yoy": rev_yoy,
        "revenue_qoq": rev_qoq,
        "net_profit": curr_profit,
        "profit_yoy": profit_yoy,
        "profit_qoq": profit_qoq,
        "opm": curr_opm,
        "opm_yoy_delta": opm_yoy_delta,
        "opm_qoq_delta": opm_qoq_delta,
        "verdict": verdict,
        "reasons": reasons,
    }


def save_cache(symbol, result, status="ok"):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        INSERT INTO results_cache
        (symbol, quarter_label, revenue, revenue_yoy, revenue_qoq, net_profit,
         profit_yoy, profit_qoq, opm, opm_prev_yoy, opm_prev_qoq, verdict, reasons,
         fetched_at, raw_status)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(symbol) DO UPDATE SET
            quarter_label=excluded.quarter_label, revenue=excluded.revenue,
            revenue_yoy=excluded.revenue_yoy, revenue_qoq=excluded.revenue_qoq,
            net_profit=excluded.net_profit, profit_yoy=excluded.profit_yoy,
            profit_qoq=excluded.profit_qoq, opm=excluded.opm,
            opm_prev_yoy=excluded.opm_prev_yoy, opm_prev_qoq=excluded.opm_prev_qoq,
            verdict=excluded.verdict, reasons=excluded.reasons,
            fetched_at=excluded.fetched_at, raw_status=excluded.raw_status
    """, (
        symbol, result.get("quarter_label"), result.get("revenue"),
        result.get("revenue_yoy"), result.get("revenue_qoq"), result.get("net_profit"),
        result.get("profit_yoy"), result.get("profit_qoq"), result.get("opm"),
        result.get("opm_yoy_delta"), result.get("opm_qoq_delta"), result.get("verdict"),
        json.dumps(result.get("reasons", [])),
        datetime.now(timezone.utc).isoformat(), status
    ))
    conn.commit()
    conn.close()


def get_cached(symbol, max_age_hours=6):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT * FROM results_cache WHERE symbol=?", (symbol,)).fetchone()
    conn.close()
    if not row:
        return None
    cols = ["symbol","quarter_label","revenue","revenue_yoy","revenue_qoq","net_profit",
            "profit_yoy","profit_qoq","opm","opm_prev_yoy","opm_prev_qoq","verdict",
            "reasons","fetched_at","raw_status"]
    d = dict(zip(cols, row))
    fetched = datetime.fromisoformat(d["fetched_at"])
    age_hours = (datetime.now(timezone.utc) - fetched).total_seconds() / 3600
    d["reasons"] = json.loads(d["reasons"]) if d["reasons"] else []
    d["age_hours"] = round(age_hours, 1)
    d["stale"] = age_hours > max_age_hours
    return d


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/fno-symbols")
def api_fno_symbols():
    return jsonify(sorted(FNO_SYMBOLS))


@app.route("/api/analyze", methods=["POST"])
def api_analyze():
    body = request.get_json(force=True)
    symbols = [s.strip().upper() for s in body.get("symbols", []) if s.strip()]
    force_refresh = body.get("force_refresh", False)

    results = []
    for symbol in symbols:
        is_fno = symbol in FNO_SYMBOLS
        cached = None if force_refresh else get_cached(symbol)

        if cached and not cached["stale"]:
            cached["is_fno"] = is_fno
            cached["from_cache"] = True
            results.append(cached)
            continue

        raw = fetch_screener_quarterly(symbol)
        if raw is None:
            entry = {
                "symbol": symbol, "is_fno": is_fno, "from_cache": False,
                "verdict": "Fetch Failed", "reasons": ["Could not retrieve data from screener.in — check symbol or connectivity"],
                "quarter_label": None, "fetched_at": datetime.now(timezone.utc).isoformat(),
            }
            save_cache(symbol, entry, status="failed")
            results.append(entry)
            time.sleep(0.5)
            continue

        analyzed = analyze(symbol, raw)
        analyzed["symbol"] = symbol
        analyzed["is_fno"] = is_fno
        analyzed["from_cache"] = False
        save_cache(symbol, analyzed, status="ok")
        results.append(analyzed)
        time.sleep(0.5)  # be polite to screener.in

    return jsonify(results)


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=5050, debug=True)
