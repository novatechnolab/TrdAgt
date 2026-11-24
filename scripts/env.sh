#!/usr/bin/env bash
# ==============================================================================
# TradeSignal Environment Switcher & Inspector (DEV / ST / SIT)
# ==============================================================================

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

case "$1" in
    dev)
        cp "$WORKSPACE_ROOT/.env.dev" "$WORKSPACE_ROOT/.env"
        echo "Active environment switched to: DEV (Port 5000, live Kite connectivity)"
        ;;
    st)
        cp "$WORKSPACE_ROOT/.env.st" "$WORKSPACE_ROOT/.env"
        echo "Active environment switched to: ST (Offline component test mode)"
        ;;
    sit)
        cp "$WORKSPACE_ROOT/.env.sit" "$WORKSPACE_ROOT/.env"
        echo "Active environment switched to: SIT (Port 5001, tradesignal_sit.db)"
        ;;
    current|"")
        if [ -f "$WORKSPACE_ROOT/.env" ]; then
            ENV_VAL=$(grep '^TRADESIGNAL_ENV=' "$WORKSPACE_ROOT/.env" | cut -d'=' -f2 || echo "DEV (Default)")
            PORT_VAL=$(grep '^PORT=' "$WORKSPACE_ROOT/.env" | cut -d'=' -f2 || echo "5000")
            DB_VAL=$(grep '^DB_PATH=' "$WORKSPACE_ROOT/.env" | cut -d'=' -f2 || echo "tradesignal_cache.db")
            echo "Current Active Environment: $ENV_VAL | Port: $PORT_VAL | DB: $DB_VAL"
        else
            echo "No .env file found. Defaulting to DEV."
        fi
        ;;
    *)
        echo "Usage: ./scripts/env.sh [dev | st | sit | current]"
        exit 1
        ;;
esac
