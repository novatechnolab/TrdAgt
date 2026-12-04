#!/bin/bash
# ╔══════════════════════════════════════════════════════╗
# ║   TradeSignal — Universal Launcher                  ║
# ║   Works on: Ubuntu Desktop · Termux (Android)       ║
# ╚══════════════════════════════════════════════════════╝

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$DIR"

if [ -d /data/data/com.termux ]; then
    # Prevent Android from throttling Termux when the browser is in foreground
    termux-wake-lock 2>/dev/null || true
    # Resolve Termux venv symbol loading bug (cannot locate symbol: pyexc_warning)
    PY_VER=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || python -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || echo "3.13")
    export LD_PRELOAD="/data/data/com.termux/files/usr/lib/libpython${PY_VER}.so"
fi

PORT="${PORT:-5000}"

# ── Activate venv ────────────────────────────────────────────────────────────
if [ -d "$DIR/.venv" ]; then
    source "$DIR/.venv/bin/activate"
else
    echo "⚠️  No .venv found. Run setup_termux.sh first (Termux) or install deps manually."
fi

# ── Start backend server ─────────────────────────────────────────────────────
echo "🚀 Starting TradeSignal backend on port $PORT..."
# Redirect all server output to server.log — Python writes to a file (never
# blocks), tail -f reads the file and displays it in terminal. This prevents
# the Termux PTY buffer from filling and blocking Flask request threads.
PYTHONUNBUFFERED=1 python "$DIR/app/backend/server.py" >> "$DIR/server.log" 2>&1 &
SERVER_PID=$!

# Cleanup: stop server and log tail cleanly on exit / Ctrl+C
TAIL_PID=""
_cleanup_done=0
cleanup() {
    [ "$_cleanup_done" = "1" ] && return
    _cleanup_done=1
    trap - EXIT INT TERM
    echo ""
    echo "🛑 Shutting down TradeSignal server..."
    [ -n "$TAIL_PID" ] && kill "$TAIL_PID" 2>/dev/null || true
    if [ -n "$SERVER_PID" ] && kill -0 "$SERVER_PID" 2>/dev/null; then
        kill -TERM "$SERVER_PID" 2>/dev/null || true
        for _i in 1 2 3 4 5 6; do
            kill -0 "$SERVER_PID" 2>/dev/null || break
            sleep 0.5
        done
        kill -0 "$SERVER_PID" 2>/dev/null && kill -KILL "$SERVER_PID" 2>/dev/null || true
    fi
    [ -n "$SERVER_PID" ] && wait "$SERVER_PID" 2>/dev/null || true
    command -v termux-notification-remove &> /dev/null && termux-notification-remove "tradesignal" 2>/dev/null || true
}
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM
trap 'cleanup' EXIT

# Wait for Flask to boot
sleep 3

# Verify server started successfully
if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo "❌ Server failed to start. Check the output above for errors."
    exit 1
fi

echo "✅ Server running (PID $SERVER_PID)"
echo ""

# ── Open the UI ──────────────────────────────────────────────────────────────
APP_URL="http://localhost:${PORT}/"

if command -v termux-open-url &> /dev/null; then
    # ── Termux (Android) ──
    echo "📱 Opening in Android browser..."
    termux-open-url "$APP_URL" &

    # On Termux, keep the server alive. Show instructions.
    echo ""
    echo "╔══════════════════════════════════════════════════════╗"
    echo "║  TradeSignal is running!                            ║"
    echo "║                                                      ║"
    echo "║  URL:  http://localhost:${PORT}/                        ║"
    echo "║                                                      ║"
    echo "║  💡 If the browser didn't open automatically,       ║"
    echo "║     open your browser and go to the URL above.      ║"
    echo "║                                                      ║"
    echo "║  Press Ctrl+C to stop the server.                   ║"
    echo "╚══════════════════════════════════════════════════════╝"

    # Send a Termux notification (if available)
    if command -v termux-notification &> /dev/null; then
        termux-notification \
            --title "TradeSignal Running" \
            --content "Tap to open · http://localhost:${PORT}/" \
            --id "tradesignal" \
            --ongoing 2>/dev/null &
    fi

    # Show live server logs in terminal — Python writes to file (no PTY blocking),
    # tail reads the file and displays it. Ctrl+C stops both tail and server.
    echo "📋 Live server logs (Ctrl+C to stop):"
    tail -f "$DIR/server.log" &
    TAIL_PID=$!
    wait "$SERVER_PID"
    _rc=$?
    cleanup
    exit $_rc

elif command -v google-chrome &> /dev/null; then
    # ── Ubuntu Desktop — Chrome App Mode ──
    echo "🖥️  Opening in Chrome app mode..."
    google-chrome --app="$APP_URL" &

elif command -v chromium-browser &> /dev/null; then
    # ── Ubuntu Desktop — Chromium App Mode ──
    echo "🖥️  Opening in Chromium app mode..."
    chromium-browser --app="$APP_URL" &

elif command -v chromium &> /dev/null; then
    echo "🖥️  Opening in Chromium..."
    chromium --app="$APP_URL" &

else
    # ── Fallback: xdg-open ──
    echo "🌐 Opening in default browser..."
    xdg-open "$APP_URL" 2>/dev/null || true
fi

# ── Show live logs and keep server alive (desktop) ─────────────────────────
echo "======================================================="
echo "  TradeSignal Server is running in the background."
echo "  URL: $APP_URL"
echo "  Live logs below (Ctrl+C to stop):"
echo "======================================================="
tail -f "$DIR/server.log" &
TAIL_PID=$!
wait $SERVER_PID
