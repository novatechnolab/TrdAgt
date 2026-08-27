from flask import Flask, jsonify, request, abort
from datetime import date

import config
import db
import metrics
from ingest import nse_delivery_ingest
import traction_board_agent as _tba

app = Flask(__name__)

# Lazy singleton — started on first request so Flask startup is not blocked
_agent = None


def _get_agent(period_days: int = 30) -> "_tba.TractionBoardAgent":
    """Return (or lazily create) the module-level TractionBoardAgent singleton."""
    global _agent
    if _agent is None or _agent.period_days != period_days:
        _agent = _tba.get_or_create_agent(period_days=period_days, poll_interval_s=120.0)
    return _agent


@app.before_request
def _ensure_db():
    db.init_db()


@app.route("/api/health")
def health():
    return jsonify({"status": "ok", "date": date.today().isoformat()})


@app.route("/api/board")
def board():
    period = request.args.get("period", default=60, type=int)
    if period not in (30, 60, 90):
        return jsonify({"error": "period must be 30, 60, or 90"}), 400

    conn = db.get_conn()
    results = []
    for symbol, name in config.SYMBOLS:
        rows = db.get_series(conn, symbol, period)
        m = metrics.compute_metrics(symbol, name, rows, period)
        if m:
            results.append(m)
    conn.close()

    return jsonify({
        "period": period,
        "asOf": date.today().isoformat(),
        "count": len(results),
        "symbols": results,
    })


@app.route("/api/symbols")
def symbols():
    conn = db.get_conn()
    rows = conn.execute("SELECT symbol, name, active FROM symbols ORDER BY symbol").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route("/api/ingest/run", methods=["POST"])
def trigger_ingest():
    """Manual trigger — protect with a token since this hits NSE directly.
    In production, prefer a cron job calling nse_delivery_ingest.py rather
    than an open HTTP endpoint."""
    token = request.headers.get("X-Ingest-Token", "")
    if token != config.INGEST_TOKEN:
        abort(401)

    try:
        n = nse_delivery_ingest.run_for_date(date.today())
        return jsonify({"status": "ok", "rows_loaded": n})
    except Exception as e:
        return jsonify({"status": "error", "detail": str(e)}), 500


@app.route("/api/ingest/log")
def ingest_log():
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT * FROM ingest_log ORDER BY id DESC LIMIT 20"
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route("/api/traction-board")
def traction_board():
    """
    Primary endpoint for the 360 degree conviction UI.

    Query params:
      period  : 30 | 60 | 90  (default 30)
      refresh : 1              (optional — force immediate recompute)

    Returns a snapshot produced by TractionBoardAgent containing:
      marketPulse, tractionBoard rows, divergenceWatchlist.
    """
    period = request.args.get("period", default=30, type=int)
    if period not in (30, 60, 90):
        return jsonify({"error": "period must be 30, 60, or 90"}), 400

    agent = _get_agent(period_days=period)

    if request.args.get("refresh") == "1":
        snapshot = agent.force_refresh()
    else:
        snapshot = agent.get_snapshot()

    if not snapshot:
        return jsonify({"error": "snapshot not yet ready — db may be empty"}), 503

    return jsonify(snapshot)


@app.route("/api/agents/health")
def agents_health():
    """Diagnostic endpoint: returns TractionBoardAgent status + last computed timestamp."""
    agent = _get_agent()
    return jsonify(agent.get_info())


if __name__ == "__main__":
    db.init_db()
    app.run(host="0.0.0.0", port=5050, debug=True)
