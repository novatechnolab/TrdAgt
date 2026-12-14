"""
Configuration constants for the Order Flow & Pre-Breakout terminal.
All thresholds match reference-dashboard.dc.html and Orderflow-Terminal-Requirements-v2(1).md.
"""

from __future__ import annotations

import os
from datetime import time

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORDERFLOW_DB_PATH = os.environ.get(
    "ORDERFLOW_DB_PATH",
    os.path.join(BACKEND_DIR, "orderflow.db"),
)
TRADESIGNAL_DB_PATH = os.environ.get(
    "DB_PATH",
    os.path.join(BACKEND_DIR, "tradesignal_cache.db"),
)

# Tabs, streaming & recorder caps
MAX_TABS = 12
MAX_WS_INSTRUMENTS = 3000
UNWATCH_GRACE_SEC = 600          # 10 minutes grace after tab closed
RETENTION_TRADING_DAYS = 30
FORMING_STALE_SEC = 90           # Candle is forming only if tick within 90s inside bucket
STREAM_STALE_SEC = 15            # UI marks Stale if no SSE beat for 15s
STREAM_POLL_SEC = 0.5            # 500ms PRAGMA data_version poll
STREAM_BEAT_SEC = 5.0            # 5s heartbeat event
WRITER_FLUSH_SEC = 1.0           # 1s SQLite batch flush

# Timeframes & warmup
TIMEFRAMES = ("1m", "5m", "15m", "D")
DEFAULT_TIMEFRAME = "5m"
FETCH_MIN_CANDLES = 45
ANALYSIS_WINDOW = 40
MIN_CLOSED_CANDLES = 12
BASELINE_LOOKBACK = 10

# Exchange trading sessions (IST, Asia/Kolkata)
EXCHANGE_SESSIONS = {
    "NSE": (time(9, 15), time(15, 30)),
    "NFO": (time(9, 15), time(15, 30)),
    "BSE": (time(9, 15), time(15, 30)),
    "BFO": (time(9, 15), time(15, 30)),
    "MCX": (time(9, 0), time(23, 30)),
}
DEFAULT_SESSION = (time(9, 15), time(15, 30))

# Index tradingsymbol -> derivative underlying root
INDEX_ROOT_MAP = {
    "NIFTY 50": "NIFTY",
    "NIFTY BANK": "BANKNIFTY",
    "NIFTY FIN SERVICE": "FINNIFTY",
    "NIFTY MID SELECT": "MIDCPNIFTY",
    "NIFTY NEXT 50": "NIFTYNXT50",
    "SENSEX": "SENSEX",
    "BANKEX": "BANKEX",
    "INDIA VIX": "INDIAVIX",
}

STRIKE_STEPS = {
    "NIFTY": 50,
    "FINNIFTY": 50,
    "MIDCPNIFTY": 25,
    "BANKNIFTY": 100,
    "SENSEX": 100,
    "BANKEX": 100,
}

# Search caps (section 4.4)
SEARCH_CAPS_DEFAULT = {
    "IDX": 4,
    "FUT": 6,
    "OPT": 8,
    "EQ": 4,
    "COM": 8,
}
SEARCH_CAPS_FILTERED = {
    "IDX": 4,
    "FUT": 6,
    "OPT": 12,
    "EQ": 4,
    "COM": 12,
}

# Footprint ladder binning
FOOTPRINT_BIN_MULTIPLIERS = (1, 2, 3, 5, 10, 20, 25, 50)
FOOTPRINT_MAX_ROWS = 22

# Layer 1: Price-Volume thresholds
LV_RR_MIN = 1.5
LV_VR_MAX = 0.8
AB_VR_MIN = 1.5
AB_RR_MAX = 0.6
IA_VR_MIN = 1.3
IA_RR_MIN = 1.2
IA_CLOSE_HIGH = 0.7
IA_CLOSE_LOW = 0.3
IN_VR_MAX = 0.5
IN_RR_MAX = 0.5
PULLBACK_VR_MAX = 0.9

# Layer 2: Estimated Order Flow thresholds
EXHAUST_RATIO = 0.4
EXHAUST_PREV3_ABS = 0.1
CELL_ABS_MULT = 2.0
CELL_ABS_AVG_MULT = 0.6
CELL_ABS_CLOSE_FRAC = 0.4
DEPLETION_RATIO = 0.7
IMBALANCE_RATIO = 3.0
BUY_SHARE_GOOD = 1.15
BUY_SHARE_BAD = 0.87

# Layer 3: Market Structure thresholds
PIVOT_SIDE_BARS = 2
FVG_MIN_RANGE_MULT = 0.3
SR_CLUSTER_TOL_MULT = 0.5

# Pre-breakout / Compression Zone thresholds
COMP_MIN_LEN = 5
COMP_MAX_LEN = 14
COMP_END_LOOKBACK = 4
COMP_MIN_START = 11
COMP_AVG_RANGE_MAX = 0.75
COMP_SINGLE_RANGE_MAX = 1.3
COMP_BOX_HEIGHT_MAX = 2.5
READINESS_HIGH = 75
READINESS_BUILDING = 55
PRE_BREAKOUT_ALERT = 70
DEPLETION_MILD_RATIO = 0.85

# Execution thresholds
MIN_TOTAL_SCORE = 3
MIN_ALIGNED_LAYERS = 2
MAX_OPPOSING_LAYER = 2
HIGH_CONF_TOTAL = 5
MAX_RISK_RANGE_MULT = 2.5
