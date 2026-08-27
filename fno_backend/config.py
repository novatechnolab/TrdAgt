import os

# ---- Database ----
DB_PATH = os.environ.get("TRACTION_DB_PATH", os.path.join(os.path.dirname(__file__), "traction.db"))

# ---- Kite Connect (only used for optional live LTP overlay, not for EOD board) ----
KITE_API_KEY = os.environ.get("KITE_API_KEY", "")
KITE_ACCESS_TOKEN = os.environ.get("KITE_ACCESS_TOKEN", "")

# ---- NSE bhavcopy ----
# sec_bhavdata_full carries CLOSE_PRICE, TTL_TRD_QNTY, DELIV_QTY, DELIV_PER in one file —
# this is the primary and only source needed for the historical board.
NSE_HOME_URL = "https://www.nseindia.com"
NSE_BHAVDATA_URL_TMPL = "https://archives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv"

# ---- Simple API auth for the manual-trigger ingest endpoint ----
INGEST_TOKEN = os.environ.get("TRACTION_INGEST_TOKEN", "change-me")

# ---- Symbol universe ----
# Extend this to your full F&O list. SERIES filter in the bhavcopy is always 'EQ'.
SYMBOLS = [
    ("RELIANCE", "Reliance Industries"), ("HDFCBANK", "HDFC Bank"), ("ICICIBANK", "ICICI Bank"),
    ("INFY", "Infosys"), ("TCS", "Tata Consultancy"), ("SBIN", "State Bank of India"),
    ("AXISBANK", "Axis Bank"), ("KOTAKBANK", "Kotak Mahindra Bank"), ("LT", "Larsen & Toubro"),
    ("ITC", "ITC Ltd"), ("BAJFINANCE", "Bajaj Finance"), ("MARUTI", "Maruti Suzuki"),
    ("TATASTEEL", "Tata Steel"), ("ADANIENT", "Adani Enterprises"), ("HINDUNILVR", "Hindustan Unilever"),
    ("SUNPHARMA", "Sun Pharma"), ("TATAMOTORS", "Tata Motors"), ("ULTRACEMCO", "UltraTech Cement"),
    ("ONGC", "Oil & Natural Gas Corp"), ("NTPC", "NTPC Ltd"), ("POWERGRID", "Power Grid Corp"),
    ("COALINDIA", "Coal India"), ("HCLTECH", "HCL Technologies"), ("WIPRO", "Wipro"),
    ("BHARTIARTL", "Bharti Airtel"), ("ASIANPAINT", "Asian Paints"), ("TITAN", "Titan Company"),
    ("JSWSTEEL", "JSW Steel"), ("INDUSINDBK", "IndusInd Bank"), ("BAJAJFINSV", "Bajaj Finserv"),
]

# ---- Trend thresholds (tune these against live data / your existing tiering approach) ----
VOL_SURGE_RATIO = 1.35
VOL_DRYUP_RATIO = 0.75
DELIVERY_EXPAND_PTS = 2.5
DELIVERY_CONTRACT_PTS = -2.5
PRICE_TREND_MIN_RET = 1.0   # percent, over the selected window
QUADRANT_PRICE_MOVE_PCT = 1.0
QUADRANT_DELIVERY_MOVE_PTS = 1.5
