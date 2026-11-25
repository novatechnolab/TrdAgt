# TradeSignal Enterprise DevOps Pipeline Guide
## Multi-Tier Local Architecture (DEV, ST, SIT) & Maker-Checker Git Promotion

This operational manual documents the enterprise-grade local CI/CD pipeline built for TradeSignal in `/home/rajk/Documents/TradeSignal005/TestEnv`. It replicates enterprise investment-bank deployment standards with automated quality gates and dual-authorization Maker-Checker controls.

---

## 1. Architectural Overview & Environment Matrix

The system provides three completely isolated environments alongside the remote Git repository:

```
                      ┌─────────────────────────────────────────────────────────────┐
                      │    PRODUCTION REPOSITORY (Git Remote: trdagt)               │
                      │    https://github.com/novatechnolab/TrdAgt.git              │
                      └──────────────────────────────┬──────────────────────────────┘
                                                     │
                             git pull (Sync)         │   ▲  git push (SIT + Checker Gate)
                                                     │   │
                                                     ▼   │
     ┌───────────────────────────────────────────────────┴─────────────────────────────────┐
     │ 1. DEV (Development Workstation)                                                    │
     │    • Port 5000 | Live Kite Session | tradesignal_cache.db                           │
     │    • Rapid manual prototyping & IDE coding                                          │
     └───────────────────────────────────────────────┬─────────────────────────────────────┘
                                                     │
                                                     ▼
     ┌─────────────────────────────────────────────────────────────────────────────────────┐
     │ 2. ST (System Testing — Component Quality Gate)                                     │
     │    • Port: None (In-memory execution) | Execution: < 5 seconds                      │
     │    • Tests standalone formulas, calculations, agents & syntax                       │
     │    • 100% Offline with zero broker dependency                                       │
     └───────────────────────────────────────────────┬─────────────────────────────────────┘
                                                     │
                                                     ▼ (ST Passed)
     ┌─────────────────────────────────────────────────────────────────────────────────────┐
     │ 3. SIT (System Integration Testing — Release Gatekeeper)                            │
     │    • Port 5001 | tradesignal_sit.db | Isolated test daemon                         │
     │    • Automated E2E REST API contract validation & response schemas                  │
     │    • SQLite table integrity & column migration checks                               │
     │    • Headless 360 Command Center UI document rendering sanity                       │
     │    • Automatic process teardown (zero port 5001 zombie processes)                   │
     └───────────────────────────────────────────────┬─────────────────────────────────────┘
                                                     │
                                ┌────────────────────┴────────────────────┐
                                ▼ (100% Passed)                           ▼ (Failed)
     ┌───────────────────────────────────────────────────┐     ┌───────────────────────────┐
     │ 4. MAKER-CHECKER RELEASE AUTHORIZATION            │     │ ❌ PROMOTION BLOCKED      │
     │    • Verified by ST & SIT Audit hashes            │     │ Fix in DEV and re-test    │
     │    • Checker sign-off required to push to trdagt  │     │ No unverified code pushed │
     └───────────────────────────────────────────────────┘     └───────────────────────────┘
```

### Environment Comparison Matrix

| Attribute | 🛠️ DEV (Development) | 🧪 ST (System Testing) | 🔄 SIT (System Integration) |
| :--- | :--- | :--- | :--- |
| **Purpose** | Live coding & manual inspection | Component & agent logic verification | Full multi-component E2E integration |
| **Port** | `5000` | None (In-memory execution) | `5001` (Isolated test daemon) |
| **Database** | `tradesignal_cache.db`<br>`tradesignal_alerts.db` | Dedicated `tradesignal_st.db` | Dedicated `tradesignal_sit.db` |
| **Data Source** | Live Kite WebSocket & NSE | Genuine captured historical fixtures | Replay fixtures & running test daemon |
| **Execution Time** | Continuous | `< 5 seconds` | `< 20 seconds` |
| **Env File** | `.env.dev` (or `.env`) | `.env.st` | `.env.sit` |
| **Isolation** | Standard workstation | Strict module isolation | Process, port & DB sandbox |

---

## 2. Directory Layout

```
/home/rajk/Documents/TradeSignal005/TestEnv/
├── .env.dev                    # DEV configuration profile
├── .env.st                     # ST configuration profile
├── .env.sit                    # SIT configuration profile
├── GUIDE.md                    # This complete architecture manual
│
├── scripts/
│   ├── devops.sh               # Master pipeline CLI (pull, st, sit, promote, status)
│   └── env.sh                  # Active environment inspection & switcher
│
├── tests/
│   ├── fixtures/               # Real captured market snapshots (Zero Mock discipline)
│   │   ├── aplapollo_option_chain.json
│   │   └── aplapollo_milestones.json
│   │
│   ├── st/                     # ST: Standalone Component Tests
│   │   ├── test_syntax_governance.py     # Python & JS syntax compilation checks
│   │   ├── test_oi_spurt_logic.py        # Milestone & options math algorithms
│   │   └── test_options_landscape.py     # Real option chain calculation audit
│   │
│   └── sit/                    # SIT: System Integration Tests
│       ├── test_api_contracts.py         # REST API schema validation on port 5001
│       ├── test_db_persistence.py        # SQLite schema & column verification
│       └── test_ui_headless.py           # Headless 360 CC rendering sanity
│
├── .devops/
│   ├── st_audit.json           # Cached ST execution result
│   ├── sit_audit.json          # Cached SIT execution result
│   └── audit_log.json          # Permanent Maker-Checker promotion ledger
│
└── app/backend/
    ├── tradesignal_cache.db    # Live DEV database (Untouched by tests)
    ├── tradesignal_st.db       # ST isolated database
    └── tradesignal_sit.db      # SIT isolated database
```

---

## 3. Step-by-Step Developer Workflow

### Step 1: Syncing from Production (`trdagt/main`)
Always start your work by syncing your local repository with the latest production commits:
```bash
./scripts/devops.sh pull
```
*Behind the scenes:* Fetches from remote `trdagt` (`https://github.com/novatechnolab/TrdAgt.git`) and applies a fast-forward merge cleanly.

---

### Step 2: Coding in DEV (Zero Disruption)
- Open files and code normally in your IDE.
- Start the server anytime as usual:
  ```bash
  .venv/bin/python app/backend/server.py
  ```
- Access the dashboard at `http://localhost:5000/360-command-center.html`.
- **Your active IDE server and port 5000 are never disturbed.**

---

### Step 3: Running System Testing (ST)
When you make standalone changes to a Python component, formula, or script, run ST:
```bash
./scripts/devops.sh st
```
*What it does:*
1. Validates Python syntax across all backend files.
2. Validates JavaScript syntax in `360-command-center.html` using Node VM.
3. Runs standalone math, milestone calculation, and option matrix tests.
4. Completes in **< 1 second** (typically ~0.38s) and records an audit pass token.

---

### Step 4: Running System Integration Testing (SIT)
When your feature is complete and you want to qualify it for release:
```bash
./scripts/devops.sh sit
```
*What it does:*
1. Ensures ST has passed.
2. Automatically checks and frees port `5001`.
3. Spins up the SIT backend server on **Port 5001** connected to **`tradesignal_sit.db`**.
4. Waits for health probe verification (`/api/fno-symbols`).
5. Executes the full integration test suite:
   - REST API contracts for `/api/oi/oi-timeline` (Kite & NSE modes).
   - SQLite table schema verification (`ce_oi_pct`, `pe_oi_pct`, `spot_ltp`).
   - Headless UI accessibility of `360-command-center.html`.
6. Gracefully terminates the SIT server daemon and cleans up port 5001.
7. Records `sit_audit.json`.

---

### Step 5: Checking Pipeline Qualification Status
To inspect whether your current commit is qualified for promotion:
```bash
./scripts/devops.sh status
```
*Sample Output:*
```
Current Commit: 4b63ac6
Pipeline Gate Qualification Status:
  [ST Gate]  : ✔ PASSED (Audited at 2026-11-24T23:55:00Z)
  [SIT Gate] : ✔ PASSED (Audited at 2026-11-24T23:55:20Z)
```

---

### Step 6: Promoting to Production (Maker-Checker Gate)
Once ST and SIT pass, promote the code directly to the production repository:
```bash
./scripts/devops.sh promote
```
*The 4 Enforced Security Gates:*
1. **Gate 1:** Verifies that ST has passed on this exact commit.
2. **Gate 2:** Verifies that SIT has passed on Port 5001.
3. **Gate 3:** Ensures Git working tree is clean (no uncommitted dirty files).
4. **Gate 4:** Ensures `CHANGELOG.md` has an entry for today.
5. **Checker Sign-Off:** Prompts the Checker (Reviewer) to explicitly type `Approve`.

Upon approval, it pushes directly to `https://github.com/novatechnolab/TrdAgt.git` (`trdagt/main`) and appends an immutable signature to `.devops/audit_log.json`.

---

## 4. Working Directly from the Ubuntu Terminal (No IDE Required)

You can perform 100% of your development, testing, and promotion directly from a standard Ubuntu command prompt (`bash`).

### Daily Terminal Workflow Cheatsheet

```bash
# 1. Open Terminal and navigate to the Test Environment
cd /home/rajk/Documents/TradeSignal005/TestEnv

# 2. Check current active environment and database
./scripts/env.sh current
# Output: Current Active Environment: DEV | Port: 5000 | DB: tradesignal_cache.db

# 3. Pull latest commits from production repo (trdagt/main)
./scripts/devops.sh pull

# 4. Make code edits using your favorite terminal editor (e.g., nano, vim, or gedit)
nano app/backend/oi_spurt_routes.py

# 5. Run Standalone Component Tests immediately (< 1 second)
./scripts/devops.sh st

# 6. Run System Integration Tests on Port 5001 (< 1 second)
./scripts/devops.sh sit

# 7. Check if your current commit is qualified to promote
./scripts/devops.sh status

# 8. Promote & Push directly to the production repo (Maker-Checker Gate)
./scripts/devops.sh promote
# Prompts Checker to type 'Approve' -> automatically pushes to trdagt/main
```

### Environment Switching Utility (`./scripts/env.sh`)

If you want to manually configure `.env` to a specific profile for manual terminal runs:
```bash
./scripts/env.sh dev     # Configures .env for DEV (Port 5000, live Kite)
./scripts/env.sh st      # Configures .env for ST (Offline test mode)
./scripts/env.sh sit     # Configures .env for SIT (Port 5001, tradesignal_sit.db)
./scripts/env.sh current # Inspects current active profile
```

---

## 5. Troubleshooting & Safety FAQ

### Q: What happens if a test crashes while SIT is running?
**A:** `scripts/devops.sh` uses Linux POSIX `trap` handlers on `EXIT`, `INT`, and `TERM`. Even if you press `Ctrl+C` or a test throws an unhandled exception, the SIT daemon is automatically terminated and port `5001` is freed.

### Q: What if port 5001 is already in use?
**A:** The script automatically runs `fuser -k 5001/tcp` before starting the SIT server to clear any lingering processes.

### Q: Does running SIT impact my live DEV server on Port 5000?
**A:** No. Port 5000 (DEV) and Port 5001 (SIT) run independently on isolated sockets with separate database files (`tradesignal_cache.db` vs `tradesignal_sit.db`).

### Q: Does this pipeline comply with the Zero Synthetic Data rule?
**A:** Yes. All test fixtures in `tests/fixtures/` are genuine historical snapshots captured directly from live NSE/Kite sessions. No synthetic sine waves or dummy placeholders are generated.

---

## 6. Shared Platform Services: High-Throughput Message Queue & Event Streaming (Kafka + Redis)

**Status:** ACTIVE & OPERATIONAL at `/home/rajk/shared-services/` (Host-wide generic service for all projects).

### Architecture & Service Endpoints
- **Broker Engine:** Redpanda (C++ Native, zero-JVM, zero-ZooKeeper, 100% Apache Kafka wire-protocol compatible, <384MB RAM).
- **Web Console:** Redpanda Console (Real-time visual monitoring of topics, partitions, consumer groups, and messages).
- **In-Memory MQ / Cache:** Redis (Port 6379) for low-latency queuing, Celery jobs, and Pub/Sub.

| Service | Port | Endpoint | Protocol / UI |
| :--- | :--- | :--- | :--- |
| **Kafka Broker** | `9092` | `localhost:9092` | Kafka Wire Protocol (PLAINTEXT) |
| **Kafka Web Console** | `9090` | `http://localhost:9090` | Browser Web UI |
| **Kafka Schema Registry**| `8081` | `localhost:8081` | Confluent Schema Registry API |
| **Kafka REST Proxy** | `8082` | `localhost:8082` | HTTP REST API |
| **Redis MQ / PubSub** | `6379` | `localhost:6379` | RESP Protocol |

### Management Commands (Anywhere on Ubuntu)
```bash
# Check status of Kafka, Console, and Redis
/home/rajk/shared-services/manage.sh status

# Start services
/home/rajk/shared-services/manage.sh start

# Stop services
/home/rajk/shared-services/manage.sh stop

# Create a topic (e.g. market.ticks with 3 partitions)
/home/rajk/shared-services/manage.sh create-topic market.ticks 3

# List topics
/home/rajk/shared-services/manage.sh list-topics

# Run end-to-end publish/subscribe verification
/home/rajk/shared-services/manage.sh test
```

### Core Event Topics Architecture for TradeSignal / NextGen
- `market.ticks.raw`: Partitioned stream of incoming Kite WebSocket ticks by instrument token.
- `options.chain.snapshots`: Real-time updates of strike-level CE and PE OI changes.
- `signals.alerts`: Confluence alerts emitted by multi-agent scanners for Socket.io broadcasting.
- `oi.spurts.events`: Real-time 15m/60m/EOD OI spurts emitted across F&O universe.



