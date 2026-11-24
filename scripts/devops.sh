#!/usr/bin/env bash
# ==============================================================================
# TradeSignal Enterprise DevOps Pipeline Runner (Local ST / SIT & Maker-Checker)
# Target Production Remote: trdagt (https://github.com/novatechnolab/TrdAgt.git)
# ==============================================================================

set -eo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV_PY="$WORKSPACE_ROOT/.venv/bin/python"
DEVOPS_DIR="$WORKSPACE_ROOT/.devops"
SIT_PORT=5001
SIT_LOG="/tmp/tradesignal_sit_server.log"

mkdir -p "$DEVOPS_DIR"

# Text Styling
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m' # No Color

print_banner() {
    echo -e "${CYAN}${BOLD}"
    echo "================================================================="
    echo "   🚀 TradeSignal Enterprise Local DevOps Pipeline (ST & SIT)   "
    echo "================================================================="
    echo -e "${NC}"
}

usage() {
    print_banner
    echo -e "${BOLD}Usage:${NC} ./scripts/devops.sh [command]"
    echo ""
    echo -e "${BOLD}Commands:${NC}"
    echo -e "  ${GREEN}pull${NC}       Sync and pull latest code from production repo (trdagt/main)"
    echo -e "  ${GREEN}st${NC}         Execute System Testing (ST): syntax, agents & component tests (< 5s)"
    echo -e "  ${GREEN}sit${NC}        Execute System Integration Testing (SIT): daemon on port 5001, API & UI tests"
    echo -e "  ${GREEN}all${NC}        Execute full pipeline sequentially (ST ➔ SIT)"
    echo -e "  ${GREEN}status${NC}     Display current pipeline qualification state and test audit"
    echo -e "  ${GREEN}promote${NC}    ${YELLOW}Maker-Checker Gate${NC}: Promotes verified commit directly to trdagt/main"
    echo ""
    exit 1
}

# ── Clean Port 5001 ──────────────────────────────────────────────────────────
cleanup_sit_port() {
    fuser -k "${SIT_PORT}/tcp" 2>/dev/null || true
    sleep 0.5
}

# ── 1. PULL FROM PRODUCTION ──────────────────────────────────────────────────
cmd_pull() {
    print_banner
    echo -e "${BLUE}▶ [PULL] Fetching latest production commits from trdagt remote...${NC}"
    cd "$WORKSPACE_ROOT"
    git fetch trdagt main
    git merge --ff-only trdagt/main || {
        echo -e "${YELLOW}Notice: Fast-forward not possible, merging cleanly...${NC}"
        git merge trdagt/main
    }
    echo -e "${GREEN}✔ Repository successfully synchronized with production (trdagt/main).${NC}"
}

# ── 2. SYSTEM TESTING (ST) ───────────────────────────────────────────────────
cmd_st() {
    print_banner
    echo -e "${BLUE}▶ [STAGE 1: ST] Running Standalone System Testing (Component Level)...${NC}"
    cd "$WORKSPACE_ROOT"
    
    START_TIME=$(date +%s)
    
    # Run Pytest on ST suite
    export PYTHONPATH="$WORKSPACE_ROOT/app/backend:$WORKSPACE_ROOT"
    "$VENV_PY" -m pytest "$WORKSPACE_ROOT/tests/st" -v --tb=short
    
    END_TIME=$(date +%s)
    DURATION=$((END_TIME - START_TIME))
    
    COMMIT_HASH=$(git rev-parse --short HEAD)
    TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
    
    # Write ST audit log
    cat <<EOF > "$DEVOPS_DIR/st_audit.json"
{
  "stage": "ST",
  "status": "PASSED",
  "commit": "$COMMIT_HASH",
  "timestamp": "$TIMESTAMP",
  "duration_seconds": $DURATION
}
EOF
    echo -e "\n${GREEN}✔ [ST PASSED] All standalone component tests succeeded in ${DURATION}s.${NC}"
}

# ── 3. SYSTEM INTEGRATION TESTING (SIT) ──────────────────────────────────────
cmd_sit() {
    print_banner
    echo -e "${BLUE}▶ [STAGE 2: SIT] Initializing System Integration Testing (E2E Level)...${NC}"
    cd "$WORKSPACE_ROOT"
    
    # 1. Ensure ST has passed first
    if [ ! -f "$DEVOPS_DIR/st_audit.json" ]; then
        echo -e "${YELLOW}ST has not been run yet. Running ST first...${NC}"
        cmd_st
    fi
    
    # 2. Cleanup port 5001 before starting
    cleanup_sit_port
    
    echo -e "${CYAN}• Spinning up isolated SIT backend daemon on port ${SIT_PORT}...${NC}"
    
    # Set SIT Environment
    export TRADESIGNAL_ENV=SIT
    export PORT=$SIT_PORT
    export DB_PATH="app/backend/tradesignal_sit.db"
    export ALERTS_DB_PATH="app/backend/tradesignal_alerts_sit.db"
    export TESTING=True
    export PYTHONPATH="$WORKSPACE_ROOT/app/backend:$WORKSPACE_ROOT"
    
    # Start server daemon
    "$VENV_PY" "$WORKSPACE_ROOT/app/backend/server.py" > "$SIT_LOG" 2>&1 &
    SIT_PID=$!
    
    # Trap to guarantee server is killed on script exit or interrupt
    trap 'echo -e "\n${CYAN}• Tearing down SIT test daemon (PID: $SIT_PID)...${NC}"; kill $SIT_PID 2>/dev/null || true; cleanup_sit_port' EXIT INT TERM
    
    echo -e "${CYAN}• Waiting for SIT backend health probe on http://localhost:${SIT_PORT}...${NC}"
    READY=0
    for i in {1..30}; do
        if curl -s "http://localhost:${SIT_PORT}/api/fno-symbols" >/dev/null 2>&1; then
            READY=1
            break
        fi
        sleep 0.5
    done
    
    if [ $READY -ne 1 ]; then
        echo -e "${RED}✖ SIT Server failed to initialize within 15 seconds. Logs:${NC}"
        tail -n 25 "$SIT_LOG"
        exit 1
    fi
    echo -e "${GREEN}✔ SIT Server online and responsive on port ${SIT_PORT}.${NC}"
    
    START_TIME=$(date +%s)
    
    # Run Pytest on SIT suite
    export SIT_BASE_URL="http://localhost:${SIT_PORT}"
    "$VENV_PY" -m pytest "$WORKSPACE_ROOT/tests/sit" -v --tb=short
    
    END_TIME=$(date +%s)
    DURATION=$((END_TIME - START_TIME))
    
    COMMIT_HASH=$(git rev-parse --short HEAD)
    TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
    
    # Write SIT audit log
    cat <<EOF > "$DEVOPS_DIR/sit_audit.json"
{
  "stage": "SIT",
  "status": "PASSED",
  "commit": "$COMMIT_HASH",
  "timestamp": "$TIMESTAMP",
  "duration_seconds": $DURATION
}
EOF
    echo -e "\n${GREEN}✔ [SIT PASSED] End-to-end integration verified successfully in ${DURATION}s.${NC}"
}

# ── 4. PIPELINE STATUS ───────────────────────────────────────────────────────
cmd_status() {
    print_banner
    COMMIT_HASH=$(git rev-parse --short HEAD)
    echo -e "${BOLD}Current Commit:${NC} $COMMIT_HASH"
    echo ""
    echo -e "${BOLD}Pipeline Gate Qualification Status:${NC}"
    
    if [ -f "$DEVOPS_DIR/st_audit.json" ]; then
        ST_TIME=$(grep '"timestamp"' "$DEVOPS_DIR/st_audit.json" | cut -d'"' -f4)
        echo -e "  [ST Gate]  : ${GREEN}✔ PASSED${NC} (Audited at $ST_TIME)"
    else
        echo -e "  [ST Gate]  : ${RED}✖ NOT RUN OR FAILED${NC}"
    fi
    
    if [ -f "$DEVOPS_DIR/sit_audit.json" ]; then
        SIT_TIME=$(grep '"timestamp"' "$DEVOPS_DIR/sit_audit.json" | cut -d'"' -f4)
        echo -e "  [SIT Gate] : ${GREEN}✔ PASSED${NC} (Audited at $SIT_TIME)"
    else
        echo -e "  [SIT Gate] : ${RED}✖ NOT RUN OR FAILED${NC}"
    fi
    echo ""
}

# ── 5. MAKER-CHECKER PROMOTION GATE ──────────────────────────────────────────
cmd_promote() {
    print_banner
    echo -e "${YELLOW}${BOLD}🛑 MAKER-CHECKER RELEASE GATEKEEPING AUDIT${NC}"
    echo "================================================================="
    
    # Gate 1: Check ST passing audit
    if [ ! -f "$DEVOPS_DIR/st_audit.json" ]; then
        echo -e "${RED}✖ Promotion BLOCKED: ST (System Testing) has not passed for this release.${NC}"
        echo -e "  Run: ./scripts/devops.sh st"
        exit 1
    fi
    
    # Gate 2: Check SIT passing audit
    if [ ! -f "$DEVOPS_DIR/sit_audit.json" ]; then
        echo -e "${RED}✖ Promotion BLOCKED: SIT (System Integration Testing) has not passed for this release.${NC}"
        echo -e "  Run: ./scripts/devops.sh sit"
        exit 1
    fi
    
    # Gate 3: Check git working tree clean
    if [ -n "$(git status --porcelain)" ]; then
        echo -e "${RED}✖ Promotion BLOCKED: Uncommitted changes detected in working tree.${NC}"
        echo -e "  Commit or stash your changes before promoting."
        exit 1
    fi
    
    # Gate 4: Check CHANGELOG update
    TODAY_STR=$(date +"%Y-%m-%d")
    if ! grep -q "$TODAY_STR" "$WORKSPACE_ROOT/CHANGELOG.md"; then
        echo -e "${RED}✖ Promotion BLOCKED: CHANGELOG.md missing dated entry for today ($TODAY_STR).${NC}"
        echo -e "  Update CHANGELOG.md with your session details before promoting."
        exit 1
    fi
    
    echo -e "${GREEN}✔ Gate 1: ST Component Suite Passed.${NC}"
    echo -e "${GREEN}✔ Gate 2: SIT Integration Suite Passed on Port 5001.${NC}"
    echo -e "${GREEN}✔ Gate 3: Working tree is clean.${NC}"
    echo -e "${GREEN}✔ Gate 4: CHANGELOG.md is updated.${NC}"
    echo ""
    echo -e "${CYAN}Ready for Checker sign-off.${NC}"
    echo -n "Checker approval (type 'Approve' to authorize push to trdagt/main): "
    read -r CHECKER_INPUT
    
    if [ "$CHECKER_INPUT" != "Approve" ] && [ "$CHECKER_INPUT" != "approve" ]; then
        echo -e "${RED}✖ Promotion cancelled by Checker.${NC}"
        exit 1
    fi
    
    echo -e "\n${BLUE}▶ Checker authorized! Pushing verified release to trdagt remote (main)...${NC}"
    git push trdagt main
    
    # Record in permanent audit log
    TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
    COMMIT_HASH=$(git rev-parse HEAD)
    echo "{\"timestamp\": \"$TIMESTAMP\", \"commit\": \"$COMMIT_HASH\", \"checker\": \"Authorized\", \"remote\": \"trdagt/main\"}" >> "$DEVOPS_DIR/audit_log.json"
    
    echo -e "${GREEN}${BOLD}✔ PROMOTION COMPLETE! Code is now live on https://github.com/novatechnolab/TrdAgt.git${NC}"
}

# ── Execution Routing ────────────────────────────────────────────────────────
case "$1" in
    pull)
        cmd_pull
        ;;
    st)
        cmd_st
        ;;
    sit)
        cmd_sit
        ;;
    all)
        cmd_st
        cmd_sit
        cmd_status
        ;;
    status)
        cmd_status
        ;;
    promote)
        cmd_promote
        ;;
    *)
        usage
        ;;
esac
