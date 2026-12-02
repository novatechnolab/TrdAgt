"""
vi_ml_routes.py — Flask Blueprint for 3:15 PM Next-Day ML Verdict Booster
========================================================================
Endpoints:
  GET  /api/vi-ml/predictions  -> Latest 3:15 PM next-day picks, scorecard & metrics
  POST /api/vi-ml/run          -> Trigger offline SQLite retrain + scoring on demand
"""

from __future__ import annotations

from flask import Blueprint, jsonify, request

vi_ml_bp = Blueprint("vi_ml", __name__, url_prefix="/api/vi-ml")


@vi_ml_bp.route("/predictions", methods=["GET"])
def get_predictions():
    try:
        from vi_ml_engine import get_ml_dashboard_payload, run_ml_pipeline

        date_str = request.args.get("date", "").strip() or None
        payload = get_ml_dashboard_payload(date_str)
        if not payload.get("predictions") and not date_str:
            run_res = run_ml_pipeline()
            if run_res.get("ok"):
                payload = get_ml_dashboard_payload()
        return jsonify(payload)
    except Exception as exc:
        return jsonify({"error": str(exc), "predictions": [], "scorecard": [], "metrics": {}}), 500


@vi_ml_bp.route("/run", methods=["POST"])
def trigger_ml_run():
    try:
        from vi_ml_engine import get_ml_dashboard_payload, run_ml_pipeline

        body = request.get_json(silent=True) or {}
        target_date = body.get("date") or None
        res = run_ml_pipeline(target_date=target_date)
        if not res.get("ok"):
            return jsonify(res), 400
        payload = get_ml_dashboard_payload(res.get("session_date"))
        return jsonify({"run": res, **payload})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
