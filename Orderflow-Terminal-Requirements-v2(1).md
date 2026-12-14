# Order Flow Terminal: Build Requirements (v2, matches the final UI)

Give this file to your IDE assistant as the project brief. It describes the **backend and the UI** to build. Build in the phases in section 14 and run the acceptance checks in section 13.

**Reference files that come with this brief**
- `reference-dashboard.dc.html`: the working design mockup. Its `<script>` section contains a complete JavaScript reference implementation of the engines (`analyze()`), the card logic and the chart geometry (`renderVals()`), run on sample data. **Port its logic exactly** (same thresholds, same wording). Ignore its `<x-dc>` markup tags; they are specific to the design tool. The HTML and CSS inside it show the exact layout and styles.
- Screenshots of the target look (the NIFTY 50 concept image and the PATANJALI chart). If they are not attached, follow the design tokens in section 10.2.

The statement "the backend returns the same results as the UI" means: for the same candles, the Python engines must produce the same signals, scores, callouts, cards and plan as the reference JavaScript. Write a parity test for it (section 13).

---

## 1. What we are building

A **live intraday trading-analysis terminal** for the Indian market, fed by the **Zerodha Kite Connect websocket**.

- A **recorder** stores every live tick in a database.
- A **Flask backend** turns stored ticks into candles, footprints and signals.
- A **browser UI** shows a candle chart with the signals drawn on it, a Market Intelligence card, five engine cards and a plain-English explanation.
- One **search bar** finds any F&O, index, equity or MCX instrument. Selecting a result **opens it in a new tab**. One tab per instrument.

Live session only. The tool **never places orders**. It shows a rule-based plan (CE or PE, entry, stop loss, targets) for the trader to act on by hand.

## 2. Hard constraints

1. No order-placement code. Market data only.
2. No secrets in code. `KITE_API_KEY`, `KITE_API_SECRET` come from environment variables. The daily access token is cached in a file (mode 600) with a date check. Never log tokens.
3. Kite gives **no aggressor side**. Buy and sell volume is an **estimate by the tick rule**. Everywhere the UI shows delta, buy/sell ratio or imbalance it must say "estimated" (a tooltip or the label "Delta (est.)").
4. **Indices have no volume or depth.** Order flow for an index tab comes from its front-month future (section 6.5).
5. Kite has **no historical order flow**. Order-flow signals exist only for sessions we recorded. Price and volume signals can use backfilled candles.
6. Python 3.11+, Flask, SQLite in WAL mode (one writer process, many readers). Front end: plain HTML, CSS and JavaScript with no build step (SVG chart), unless told otherwise.
7. Store time as UTC epoch seconds. Display in IST (Asia/Kolkata, no daylight saving).
8. Never trust display text for logic. The backend returns structured values and the UI only formats them.

## 3. Architecture

```
Kite websocket -> recorder.py -> SQLite (WAL) -> Flask app (engines) -> browser
 (MODE_FULL)      tick rule       bars, cells,     /api/* + SSE         tabs, chart, cards
                  1 s batches     instruments,
                                  watch, status
```

- **recorder.py**: its own process. Connects `KiteTicker`, subscribes the tokens in the `watch` table, classifies ticks, writes once a second, reconnects with backoff, writes a heartbeat to `status`.
- **instruments.py**: downloads and indexes the instrument master each morning (section 4). Also provides the search function.
- **engines/**: pure Python, no I/O. Input: candles. Output: analysis object (section 7 to 9).
- **app.py**: Flask. Reads the database only. Runs the engines. Serves the API and the static UI.
- **static/**: the UI.
- **login helper**: `python login.py` prints the Kite login URL, accepts the `request_token`, exchanges it and caches the access token. Kite access tokens expire every day (early morning), so the recorder must report "login needed" in `/api/health` instead of failing silently.

Browsers allow about 6 HTTP/1.1 connections per host. **Only the active tab holds an SSE stream.** Inactive tabs poll `/api/summary` every 5 s for their badge. Run Flask threaded (or gunicorn with threads): each SSE stream occupies one worker thread.

## 4. Instrument master and search

### 4.1 Source and storage

- Download the Kite instruments dump for all exchanges (`kite.instruments()` or the CSV at `https://api.kite.trade/instruments`). Refresh **once every morning before market open** and on start if the stored copy is older than today. Keep the old copy if a download fails.
- Dump fields used: `instrument_token, exchange_token, tradingsymbol, name, last_price, expiry, strike, tick_size, lot_size, instrument_type (EQ, FUT, CE, PE), segment (NFO-FUT, NFO-OPT, BFO-FUT, BFO-OPT, MCX-FUT, MCX-OPT, INDICES, NSE, BSE), exchange (NSE, BSE, NFO, BFO, MCX)`.
- Table `instruments(token PK, symbol, name, exchange, segment, itype, category, expiry, strike, lot, tick, underlying, fno, last_price, label, sublabel, badge, search_text)`.
- Derived:
  - `category`: `IDX` (segment INDICES), `EQ`, `FUT` and `OPT` (exchange NFO or BFO), `COM` (any MCX future or option).
  - `underlying`: for derivatives use the dump's `name` (NIFTY, RELIANCE, CRUDEOIL). For indices map the tradingsymbol to its derivative root: NIFTY 50 to NIFTY, NIFTY BANK to BANKNIFTY, NIFTY FIN SERVICE to FINNIFTY, NIFTY MID SELECT to MIDCPNIFTY, SENSEX, BANKEX. Otherwise the tradingsymbol.
  - `fno`: true for an equity or index that has at least one derivative in the dump.
  - `label`, `sublabel`, `badge` as in 4.4.
  - `search_text`: lowercase of symbol, label, name, underlying.
- Indexes on `symbol`, `(underlying, expiry, strike)`, `category`.
- Never construct option or future symbols by hand. Always use the dump's `tradingsymbol` and `instrument_token`.
- The NFO dump has well over 100,000 rows. **It is never sent to the browser.** All searching is server-side.

### 4.2 Coverage (all must be searchable)

| Group | Examples |
|---|---|
| Indices | NIFTY 50, NIFTY BANK, FINNIFTY, MIDCPNIFTY, SENSEX, BANKEX, INDIA VIX |
| Index futures and options | every listed expiry (weekly and monthly) |
| Stock futures and options | all F&O stocks |
| Equities | NSE and BSE, F&O-eligible ones marked |
| MCX | CRUDEOIL, CRUDEOILM, NATURALGAS, GOLD, GOLDM, SILVER, SILVERM, COPPER, ZINC futures, and options where listed |

Out of scope for v1: currency (CDS). Keep the schema able to add it.

### 4.3 Endpoint

`GET /api/search?q=<text>&limit=20` returns groups in this order, omitting empty ones: **Indices, Futures, Options, Equities, Commodities (MCX)**.

```json
{ "groups": [ { "name": "Options", "hint": "34 more. Add a strike or month to narrow, for example \"nifty 24800 ce\".",
    "items": [ { "token": 123, "symbol": "NIFTY2612224800CE", "label": "NIFTY 24800 CE · 15 Dec",
                 "sublabel": "NFO · lot 75 · expires 15 Dec 2026", "badge": "CE", "exchange": "NFO",
                 "category": "OPT", "underlying": "NIFTY" } ] } ] }
```

Server time under 50 ms on the full dump.

### 4.4 Matching, ranking, labels (as implemented in the reference)

1. Lowercase, trim, split on spaces. Empty query returns nothing.
2. Classify each token:
   - type word: `ce`, `pe` (option type), `fut`, `idx` or `index`, `eq`, `mcx`
   - month word (`dec`, `december`) or `26dec`: filters expiry month
   - a number of 100 or more: exact strike filter
   - anything else: a text token
3. A result must contain **every text token** in its search text (AND). Apply the type, month and strike filters. **Exclude expired contracts** (expiry before today).
4. Score by the first text token `t0`: exact symbol or label match 100; underlying equals `t0` 80; symbol starts with `t0` 60; underlying name starts with `t0` 40; otherwise 10.
5. Sort by: score (high first), category (index, future, option, equity, commodity), nearest expiry, strike closest to the underlying's last price (futures and non-strike rows first), then label.
6. Group and cap rows. With only an underlying typed (no strike or type filter): Indices 4, Futures 6, Options 8, Equities 4, Commodities 8. With a strike or type filter: Options and Commodities 12. When a group is cut, add a `hint` with the number of hidden rows and how to narrow.
7. Labels:
   - index: the tradingsymbol (`NIFTY 50`); sublabel "NSE · index, no volume, order flow from its future"
   - future: `{underlying} {yy}{MON} FUT` (`NIFTY 26DEC FUT`); sublabel `{exchange} · lot {lot} · expires {d Mon yyyy}`
   - option: `{underlying} {strike} {CE|PE} · {d Mon}`; same sublabel
   - equity: symbol; sublabel `{exchange} · {name}` plus " · F&O eligible"
   - badge: `IDX`, `FUT`, `CE`, `PE`, `EQ`, `MCX FUT`, `MCX CE`, `MCX PE`
8. Futures with an exact underlying typed (`crude`) must sort ahead of that underlying's options.

### 4.5 Search bar behaviour

- Always visible in the top bar. Placeholder: "Search any stock, index, F&O or MCX contract. Try: nifty 24800 ce".
- Results appear as you type, debounced 150 ms; cancel stale requests so old answers never overwrite new ones.
- Dropdown (max height about 520 px, scrolls): group headers in small uppercase, rows with label, sublabel and a badge chip on the right (CE blue-green, PE red, FUT teal, MCX amber, others grey), then the group's hint text when cut.
- Keyboard: Down and Up move the highlight, Enter opens the highlighted row, Escape clears and closes, `/` focuses the bar.
- Rows are at least 44 px tall. Input has a visible label for screen readers and `role="combobox"`; list uses `role="listbox"` and options `role="option"`.
- **Click or Enter opens the instrument in a new tab and activates it.** If it is already open, switch to its tab.
- Empty state: "No match. Try a symbol, a name, or something like "nifty 24800 ce"."
- Tab limit message in the dropdown: "Tab limit reached (12). Close a tab to open another."
- Recent searches (last 8 opened) when the bar is focused and empty.

## 5. Tabs

- Tab strip under the top bar. Each tab: symbol, a **state badge**, a close button (×). Active tab has a light border and slightly lighter fill.
- Badge text and colour: `CE watch` or `CE triggered` (green), `PE watch` or `PE triggered` (red), `No trade` (grey), `Collecting` (grey), `Stale` (amber). Computed by the backend `/api/summary`.
- Max 12 tabs (config). Persist open tabs and the active one in `localStorage`; restore on reload.
- Opening a tab calls `POST /api/watch {token}`; closing the last tab for a token calls `DELETE /api/watch/<token>`.
- The recorder polls `watch` every 2 s, subscribes new tokens in `MODE_FULL`, and unsubscribes a token 10 minutes after it leaves `watch` (grace for accidental closes). Stored data is kept.
- Kite limits: **3000 instruments per websocket, 3 websockets per API key.** Track the count, refuse beyond the cap, and show a clear message.
- A newly opened tab has no history before its subscription. Show "Collecting, N of 12 candles". Optional backfill of OHLCV from Kite historical data (needs the historical-data subscription), flagged `backfilled`, with no order flow (section 6.6).

## 6. Data collection and storage

### 6.1 Ticks

- `KiteTicker`, `MODE_FULL`. Fields: `last_price`, `volume_traded` (cumulative), `depth` (5 levels each side), `exchange_timestamp`, `oi` where present. Index ticks carry no volume or depth.
- Traded quantity for a tick = `volume_traded` minus the previous `volume_traded` of that token. Ignore non-positive deltas; a drop means a new day, so reset the baseline.
- **Tick rule** for that quantity:
  - price at or above best ask: buy
  - price at or below best bid: sell
  - otherwise price above the previous trade: buy, below: sell, equal: repeat the last side
- **Ignore ticks outside the exchange session** for candles (NSE pre-open 09:00 to 09:08 must not create a candle). Keep them in a separate debug counter.
- Aggregate to **1-minute bars** per token, plus **price cells** per bar `(price, buy_qty, sell_qty)`. Per bar also store volume, buy and sell volume, and depth totals: the **sum of top-5 bid quantity and top-5 ask quantity over the bar's ticks and the tick count** (so a candle can average them).

### 6.2 Tables (SQLite WAL, `synchronous=NORMAL`)

- `bars(token, ts, o, h, l, c, vol, buy_vol, sell_vol, bid_sum, ask_sum, depth_n, oi)`, PK `(token, ts)`
- `cells(token, ts, price, buy, sell)`, PK `(token, ts, price)`
- `instruments`, `watch(token, added_at, last_seen, linked_from)`, `status(key, value, updated_at)`
- Retention 30 trading days (config) with a purge command.

### 6.3 Writer

Buffer in memory, flush every second in one transaction, upsert (add volumes, max of highs, min of lows, last close). On a SQLite error keep the batch and retry; never drop it. A restart never double counts: after restart the first tick only sets the volume baseline. Reconnect with exponential backoff. Publish `recorder_connected`, `last_tick_ts`, `subscribed_count` in `status`.

### 6.4 Timeframes

- UI buttons: **1m, 5m, 15m, D**. Default 5m. They live in the chart header.
- 5m and 15m buckets align to the exchange session open (NSE 09:15, MCX 09:00), not to the clock hour.
- **D** is one candle per trading day built from stored bars. Days before recording started may be backfilled from Kite historical daily candles (no order flow).
- Footprint price rows: choose one bin size for the request from `(1, 2, 3, 5, 10, 20, 25, 50) × tick size`, the smallest that gives at most 22 rows for the tallest displayed candle.
- Fetch at least **45 candles** (the 40-candle analysis window plus the forming candle) whatever the user displays, so indicators and engines are warmed up. The response says which candles to show.

### 6.5 Instrument-specific rules

- **Index tab** (NIFTY 50 and so on): chart candles and price levels come from the index ticks; volume, delta, depth and all order-flow analysis come from the **front-month future** of that underlying. Show a banner "Order flow from NIFTY26DECFUT". Opening an index also subscribes that future (`watch.linked_from` = the index token).
  Simplification allowed in v1: show the future's candles for the index tab with the banner "Showing NIFTY26DECFUT (index has no volume)". State which one you chose.
- **Option tab**: show "Options order flow is thin and noisy. Signals are lower confidence." Plan levels are on the option's own price (default) with the underlying shown as context. Premium targets are still not computed beyond the rules in 7.6.
- **MCX**: per-segment session config (bullion and energy 09:00 to 23:30, or 23:55 during US daylight saving; agri contracts close earlier). VWAP resets at that exchange's session open.
- **Market closed**: banner "Market closed, showing last session", Live chip becomes "Market closed".

### 6.6 Candles without order flow (backfilled or daily history)

Candles with no cells or no buy/sell volume have `order_flow_available = false`. Then:
- Layer 2 returns score 0 and one fact "Order flow is not available for backfilled candles".
- Layer 1 and Layer 3 run normally. Volume-based rules need real volume (not available for indices).
- Execution may still produce a plan but sets confidence to Medium at most and adds the reason "no order flow confirmation". The Order Flow card shows "n/a".

### 6.7 Previous-day levels and indicators (needed by the chart header)

- **Previous session** high, low, close of the instrument (from stored bars, else Kite historical daily): `PDH`, `PDL`, `PDC`.
- **CPR**: `PIV = (PDH + PDL + PDC) / 3`, `BC = (PDH + PDL) / 2`, `TC = 2 × PIV − BC`.
- **EMA 9 and EMA 21** of closes, seeded with the first close of the fetched series, computed on the whole fetched series (45 or more candles).
- **VWAP** of the session from its open (volume-weighted typical price `(H+L+C)/3`). If the instrument has no volume, use the future's volume or omit and say so.
- **Average volume** line: mean volume of the closed candles shown.

## 7. Analysis engines

Four modules. The three analysis engines are **independent** and do not know about each other. Only execution combines them. Port the reference JavaScript; thresholds live in `config.py` as named constants.

Each analysis engine returns `{ score (-3..+3), facts[] }`, each fact `{ tone: bull|bear|warn|info, title, text, i (candle index), price }`. `text` is plain English.

Window: the last **40 closed candles**. The **forming** candle is never scored; it only adds early-warning notes. Need at least **12 closed candles**; before that the state is "Collecting, N of 12".

### 7.1 Layer 1: Price and volume

For each closed candle compare with the previous 10. `VR` = volume ratio, `RR` = (range plus one tick) ratio, `close position` = (close minus low) divided by range.

- **Liquidity Vacuum (LV):** RR ≥ 1.5 and VR ≤ 0.8.
- **Absorption Candidate (AB):** VR ≥ 1.5 and RR ≤ 0.6. Implied side: if price fell into it (close ≤ close three candles earlier) buyers absorbed (bullish), otherwise sellers absorbed (bearish).
- **Initiative Activity (IA):** VR ≥ 1.3, RR ≥ 1.2, close in the outer 30% of the range. Direction by the close.
- **Inactivity (IN):** VR ≤ 0.5 and RR ≤ 0.5.
- **Resolution:** the first later candle to close beyond the AB candle's high or low decides it. If it goes the implied way, absorption is confirmed. If it goes the other way it is an **Absorption Failure (ABF)**: the move continued through the level. Score: ±2 either way in the direction price actually went (a failure is a continuation signal).
- Initiative in the last 6 candles: ±1. A vacuum in the last 3 candles and a quiet last candle are warnings (not scored). Pullback on light volume (price off the 5-candle high on under 90% of normal volume) is an info note.
- Clamp to ±3.

### 7.2 Layer 2: Order flow (estimated)

- Cumulative delta versus price over 7 candles: agree ±1, **divergence** ±2 (sign follows the delta).
- **Exhaustion:** at the window's lowest low, delta/volume above 40% of the previous 3 candles' average (when that average is below −10%) is "lower low on weaker selling", +2. Mirror at the highest high, −2.
- **Absorption at the extreme price cell:** the lowest cell of a recent candle (last 7) has buy ≥ 2× sell, volume ≥ 0.6× average cell, and the candle closes at least 40% of its range above the low: +2. Mirror at the high: −2.
- **Liquidity depletion:** average top-5 ask quantity of the last 2 candles ≤ 70% of the 5 candles before while price held: +1. Mirror on bids: −1. Top-5 depth only; label it that way.
- Buy share of the last 3 candles is context only (info fact).
- Clamp to ±3.

### 7.3 Layer 3: Market structure

- Pivots need 2 candles each side. Trend: higher highs and higher lows is up (+1), lower highs and lower lows is down (−1), else range. Label swings HH, HL, LH, LL.
- **Liquidity sweep** (last 8 candles): trades beyond the previous swing and closes back inside: bullish sweep of a low +2, bearish sweep of a high −2.
- **VWAP:** price above +1, below −1; reclaim +2, loss −2.
- **Fair value gaps:** three-candle gap, unfilled, height ≥ 0.3× average range. Used for display and targets.
- **Support and resistance:** cluster swing highs and lows within 0.5× average range. Nearest support below and resistance above price.
- **Change of character level:** in a downtrend the last lower high; in an uptrend the last higher low.
- Clamp to ±3.

### 7.4 Pre-breakout detection

- **Compression zone:** a window of 5 to 14 closed candles (starting at least 11 candles into the data) ending at one of the last 4 closed candles, where: window average range ≤ 75% of the average range of the 10 candles before it, no single candle's range exceeds 1.3× that baseline, and the box height ≤ 2.5× the window's average range. Prefer the most recent end, then the longest window. The box spans the window's highest high and lowest low.
- **Breakout:** the first closed candle after the zone that closes above the box high (up) or below the box low (down).
- **Readiness score 0 to 100**, computed as of the last candle of the zone, for the side of the breakout (or, if none yet, the side with more volume inside the zone):
  - compression quality: `25 × clamp((1 − ratio) / 0.4)` where ratio is window range over baseline
  - absorption on that side: 20 if an AB candidate on that side was confirmed, 10 if unresolved, 0 if none (an extreme-cell absorption on that side counts as 20)
  - pressure: `20 × clamp((share − 0.45) / 0.15)` where share is that side's traded share of volume inside the zone
  - liquidity depletion: 15 if resting quantity on the attacked side (asks for up, bids for down) in the last 3 zone candles is ≤ 70% of the 5 candles before the zone, 8 if ≤ 85%, else 0
  - structure: 10 if the last zone close is on the right side of VWAP plus 10 if lows are rising (highs falling for down) between the first and second half of the zone
- Level: **High** ≥ 75, **Building** 55 to 74, **Low** below 55. **Pre-Breakout Alert** fires at 70 or more.

### 7.5 Chart callouts (data only; drawing is in section 9)

The backend returns `callouts[]` for the last 32 closed candles: `{ i, ts, code, label, up }` where `code` is LV, AB, IA, IN or ABF.
- ABF appears on the candle that first closed through an AB candle against its implied side.
- IN is not reported inside the compression zone. IA is not reported on or after the breakout candle.
- The compression zone, alert candle and breakout candle are returned inside `setup`.

### 7.6 Execution intelligence

- Needs 12 closed candles.
- Total = sum of the three layer scores. Signal only if **all**: total ≥ +3 (CE) or ≤ −3 (PE); at least 2 layers on the same side; no layer at −2 or worse against the trade (+2 or better for a PE); order flow not against the trade.
- **Entry:** last closed high plus 1 tick (CE) or low minus 1 tick (PE), as a stop entry.
- **Stop loss:** below the lower low (above the higher high) of the last 2 closed candles, ±1 tick. Drop the plan if risk exceeds 2.5× the average range.
- **Targets:** T1 is the first level at least 1R away, T2 at least 2R. Candidates: resistance or support levels, VWAP, the opposite fair value gap edge. If none, plain 1R and 2R. Return the source and R multiple.
- **State:** `Watch` (price not beyond entry), `Triggered`, `Invalidated`.
- **Confidence:** High if all three layers align and |total| ≥ 5, else Medium. Flag counter-trend (CE in a downtrend, PE in an uptrend).
- **Option line:** ATM strike (step from config: NIFTY and FINNIFTY 50, MIDCPNIFTY 25, BANKNIFTY, SENSEX and BANKEX 100; other underlyings use the nearest strike gap in the instrument dump). CE for long, PE for short. **Premium levels are not computed.**
- No signal returns "No trade" plus reasons, for example "Layers do not agree: price and volume +1, order flow −2, structure +1."
- Trigger text: "a candle trades above 24,738 (the last closed candle high)". Cancel text: "price closes below {SL}, or the order flow score turns negative."

## 8. What the cards show (derived by the backend, drawn by the UI)

The backend returns `intel` and `cards` so the UI only formats. Tones: `good` (green), `bad` (red), `info` (blue), `warn` (orange), `plain` (no pill). Tone means direction or state, never a recommendation.

### 8.1 Market Intelligence card (right of the chart)

- Title: "Bullish Readiness" or "Bearish Readiness" (side of the setup), a level pill (High green, Building amber, Low grey), the score as `88 / 100`, a progress bar.
- A one-line state: "Breakout triggered. Score is as of the last candle of the zone." or "Pre-breakout alert. A close beyond the zone triggers the breakout." or "Setup forming. The alert fires at 70 or more."
- Checklist, five rows, each with a tick circle (filled green if satisfied, hollow grey if not), a name and a right-aligned value:

| Row | Satisfied when | Value |
|---|---|---|
| Compression | compression score ≥ 12 of 25 | Detected / Weak |
| Absorption | absorption score ≥ 10 | Confirmed (20) / Candidate (10) / None |
| Buy Pressure (Sell Pressure for a short setup) | pressure score ≥ 10 of 20 | Increasing (≥ 14) / Steady / Weak |
| Liquidity Depletion | depletion score > 0 | Yes / No |
| Breakout | a candle closed beyond the zone | Triggered / Pending |

- "Potential Setup" footer: `▲ CE` (green) or `▼ PE` (red) from the setup side; `—` if none.
- No compression zone: show "No compression zone yet. Readiness appears when range and volume shrink for 5 or more candles." and still show the checklist rows empty.
- Collecting: "Waiting for enough candles."

### 8.2 Five engine cards (row under the chart)

Each card has an icon, a title and 3 or 4 rows `label … value`. Definitions use closed candles; `rr` and `vr` are the last closed candle's range and volume ratio against the previous 10.

| Card | Row | Rule |
|---|---|---|
| **Price-Volume Engine** | Range State | zone present and no breakout: Compression (info); breakout happened: Expansion (info); else rr ≥ 1.3 Expansion, rr ≤ 0.7 Tight, otherwise Normal (plain) |
| | Volume State | vr ≥ 1.3 Elevated (info); vr ≤ 0.7 Low (warn); else Normal |
| | Pattern | alert active and no breakout: Pre-Breakout (info); breakout: Breakout up (good) or Breakout down (bad); else the latest callout in the last 3 candles: Vacuum, Absorption, Initiative, Inactivity, Abs. failure (info); else None |
| **Order Flow Engine** | Delta Trend | cumulative delta change over the last 5 closed candles: Positive (good), Negative (bad), Flat |
| | Buy/Sell Ratio | buy volume ÷ sell volume over the last 3 closed candles, 2 decimals; ≥ 1.15 good, ≤ 0.87 bad, else info |
| | Imbalance | count cells in the last 2 closed candles with a 3× or greater imbalance and volume ≥ 0.6× the average cell: more buy cells Buy Side (good), more sell cells Sell Side (bad), else Balanced (info) |
| **Market Structure** | Trend | Up (good), Down (bad), Range |
| | Structure | uptrend: "Higher Lows" if the last labelled swing low is HL else "Higher Highs" (good); downtrend: "Lower Highs" if the last labelled swing high is LH else "Lower Lows" (bad); else Mixed |
| | Key Level | with a setup: compression low for a long, compression high for a short; without: nearest support (bullish bias) or resistance (bearish bias); "—" if none |
| **Liquidity Analysis** (top-5 depth only) | Ask Liquidity | average ask quantity of the last 2 closed candles ÷ the 5 before: ≤ 0.7 Depleting (warn), ≥ 1.2 Building (info), else Normal |
| | Bid Liquidity | same ratio on bids: ≤ 0.7 Thinning (bad), else Healthy (good) |
| | Sweep Risk | distance from price to the nearest support or resistance ÷ average range of the last 10 candles: ≤ 0.5 High (bad), ≤ 1.5 Medium (warn), else Low (good) |
| **Trade Plan** | Instrument | CE (good) or PE (bad); "—" without a plan |
| | Entry Zone | long: from `entry − 0.5 × risk` to `entry`; short: from `entry` to `entry + 0.5 × risk`; rounded to tick; "No plan yet" without a plan |
| | SL | stop loss |
| | Target 1 / 2 | `T1 / T2` |

While collecting, every value is "—".

### 8.3 "Why the engines say this" section (under the cards)

A responsive grid (cards at least 300 px wide):
- **Trade decision card**: chip (`CE · Watch`), one-line title ("Bullish reversal setup. Wait for the trigger."), summary sentence, Entry / Stop loss / Target 1 / Target 2 tiles with notes (R multiples and level sources), Trigger, Cancel if, Option lines; or, with no trade, the reasons list. Below: three **layer agreement meters** (7 segments from −3 to +3, filled toward the score) and the disclaimer "Rule-based plan on the underlying price, not a prediction. Premium levels are not computed. Size small and respect the stop."
- **Three layer cards** (Price and volume, Order flow, Market structure): the question each answers, a score chip like "+3 Bullish", and the facts with icons (▲ bull, ▼ bear, ! warn, • info), title and plain-English text.

### 8.4 Footprint ladder (bottom)

Prev and next buttons choose a candle (default: the last closed). Header line: `O H L C · volume · delta`. Table (a plain `<table>`): Price, Sell, Buy, Read. Rows from high to low price. Background tint by volume and by the dominant side. "Read" says "Buy imbalance 3.4×" or "Sell imbalance 3.1×" when the 3× rule holds.

## 9. Chart specification (match the reference screenshots)

### 9.1 Header (dark navy bar)

- Symbol in large light-blue text.
- **LTP chip:** `LTP · ₹24,738 (+0.03%)`, change versus previous close (PDC).
- **Level chips:** `PDH`, `PDL`, `TC`, `PIV`, `BC`, each with price (green, red, purple, violet, blue outlines on a tinted background).
- Row 2: timeframe buttons **1m, 5m, 15m, D** (active one filled light blue) wired to the API, and overlay checkboxes: **Structure, Order flow, VWAP, EMA 9/21, Gaps, Trade plan**.

### 9.2 Body (white)

- Text row 1: `SYMBOL · 5m  O … H … L … C … +2 (+0.01%)  Vol 6.0K` (O grey label, H value green, L value red, C green or red by direction).
- Text row 2: `EMA9 …` (blue), `EMA21 …` (red), `VWAP …` (green).
- **SVG chart**, price axis on the **right** in ₹, dashed light grid, time axis in IST at the bottom, price pane then volume pane then delta pane.
- Candles: solid green (up) and red (down), the forming candle dashed and lighter. Colours are CSS variables.
- Lines: EMA 9 blue, EMA 21 red, VWAP green, PDH dashed green and PDL dashed red with labels on the right, CPR band (purple, light) between TC and BC with a dashed PIV line. Draw a level only when it falls inside the visible price range; the chips always show it.
- Structure: HH, HL, LH, LL labels, support and resistance dotted lines, CHOCH level dashed amber, sweep marker with the swept level, FVG rectangles.
- Trade plan (when on): Entry, SL, T1, T2 dashed lines from the last closed candle to the right with white pills on the right edge (coloured outline, dark text). If a level is beyond the visible range, pin it to the top and append "↑".
- Last price tag: dark pill on the axis.
- Volume bars (pale up and down colours) with a dashed **Avg volume** line. Delta bars (est.) with a **cumulative delta** line. Selected-candle highlight band.

### 9.3 Callouts (the signature feature)

Boxed labels with a short arrow to the candle, white fill, coloured border, a coloured code chip on the left:

| Code | Text | Colour |
|---|---|---|
| LV | Liquidity Vacuum | amber |
| AB | Absorption Candidate | teal |
| IA | Initiative Activity | blue |
| IN | Inactivity | grey |
| ABF | Absorption Failure | red |
| (none) | Compression Zone / (Setup Forming) or (breakout up/down) | amber, plus the dashed amber box around the zone |
| (none) | Pre-Breakout Alert / NN/100 Readiness (only if score ≥ 70, on the last zone candle) | teal |
| (none) | Breakout Triggered | green (up) or red (down), on the breakout candle |

Placement: show only the latest 8 LV/AB/IA/IN/ABF callouts plus the three setup callouts. Reserve about 28% of the price pane above the candles and 14% below for callout rows (4 rows above, 2 below). Place the setup callouts first, then the others. For each box pick the row and horizontal offset (searching outward from the candle in 12 px steps) with the lowest cost `offset + row × 22` that does not overlap another box in the same row (6 px margin) and stays inside the plot. Bearish candles' LV, AB, IA and ABF prefer rows below; others prefer rows above. Draw the arrow from the box edge nearest the candle to its high (top rows) or low (bottom rows) with a small arrowhead. A legend line under the chart explains the codes.

## 10. UI shell

### 10.1 Layout (desktop first, responsive)

1. **Top bar:** app title, search bar (section 4.5), Live chip.
2. **Tab strip.**
3. **Main row:** chart card (flexible, at least 640 px) next to the **Market Intelligence card** (280 to 360 px). On narrower screens the card drops below the chart.
4. **Engine card strip:** five cards in an auto-fit grid (minimum 230 px).
5. **"Why the engines say this"** section (8.3).
6. **Footprint ladder** (8.4).

The chart may scroll horizontally inside its box on phones. The page never scrolls sideways.

### 10.2 Design tokens (from the mockup)

- Fonts: Inter (UI), JetBrains Mono (numbers).
- Page background `#0A1220`; card `#0F1B2E`; card border `#1E3A5F` or `#1E3350`; chart header `#0B1A3A`; chart body `#FFFFFF`.
- Text on dark `#E6EAF0`, muted `#A7B0BE` or `#94A3B8`, light blue accent `#38BDF8`.
- Up `#16A34A`, down `#DC2626` on the white chart; on dark UI use `#4ADE80` and `#F87171`. EMA9 `#2563EB`, EMA21 `#DC2626`, VWAP `#16A34A`, CPR `#8B5CF6`, amber `#B45309`, teal `#0F766E`.
- Pill backgrounds: good `rgba(34,197,94,.22)` text `#4ADE80`; bad `rgba(220,38,38,.32)` text `#FCA5A5`; info `rgba(37,99,235,.5)` text `#DBEAFE`; warn `rgba(217,119,6,.38)` text `#FDBA74`.
- Radius 10 to 12 px for cards, 8 px for pills. Rows at least 44 px for anything clickable.
- Numbers use en-US grouping (24,738). Prices with ₹ in chips, pills and the axis.
- Never rely on colour alone: every state also has text.

### 10.3 States to build

Loading; Collecting (N of 12); no signal; signal; breakout triggered; market closed; recorder disconnected (amber "Stale" chip and banner, plus a "login needed" message when the Kite token expired); search no results; tab limit; index tab with linked future banner; option low-liquidity warning; order flow unavailable (6.6).

## 11. API

All JSON, times UTC epoch seconds (the UI formats to IST).

| Method and path | Purpose |
|---|---|
| `GET /api/health` | recorder connected, last tick age, subscribed count, login needed, db size |
| `GET /api/search?q=&limit=` | section 4.3 |
| `GET /api/instrument/<token>` | metadata, linked future for indices, lot, tick, session hours |
| `POST /api/watch` `{token}`, `DELETE /api/watch/<token>` | open and close a tab |
| `GET /api/footprint?token=&tf=1m\|5m\|15m\|D&n=60` | the full payload below |
| `GET /api/summary?tokens=a,b` | per token: badge text and tone, last price, change |
| `GET /api/stream?token=&tf=` | SSE: `analysis` (full payload when data changed), `beat` every 5 s, `status` |
| `GET /api/export?token=&date=` | CSV of bars and cells for offline testing |

`/api/footprint` payload:

```json
{ "token": 123, "symbol": "NIFTY26DECFUT", "tf": "5m", "source": {"symbol":"NIFTY26DECFUT","note":null},
  "market": "open|closed", "stale": false, "forming": true, "order_flow_available": true,
  "candles": [ {"ts":0,"label":"09:15","o":0,"h":0,"l":0,"c":0,"v":0,"buy":0,"sell":0,"d":0,"cum":0,"ask":0,"bid":0,
                "cells":[{"price":0,"buy":0,"sell":0}]} ],
  "show_from": 0,
  "prev_day": {"pdh":0,"pdl":0,"pdc":0,"piv":0,"tc":0,"bc":0},
  "indicators": {"ema9":[], "ema21":[], "vwap":[], "avg_volume":0},
  "analysis": { "state":"ready|collecting", "have":0, "need":12,
    "layers":[{"key":"pv|of|ms","name":"","question":"","score":0,"label":"Bullish|Bearish|Neutral","facts":[]}],
    "setup": {"side":1,"score":88,"level":"High","state":"forming|alert|triggered","comp":{"a_ts":0,"e_ts":0,"hi":0,"lo":0,"ratio":0},
              "brk":{"ts":0,"side":1},"checks":[]},
    "callouts":[{"ts":0,"code":"LV","label":"","up":false}],
    "levels":{"support":[],"resistance":[],"choch":0,"swings":[],"sweep":null,"fvg":[]},
    "decision":{"action":"CE|PE|NONE","state":"Watch|Triggered|Invalidated","confidence":"High|Medium","chip":"","title":"","summary":"",
                "entry":0,"sl":0,"risk":0,"t1":{"p":0,"src":"","r":0},"t2":{"p":0,"src":"","r":0},"trigger":"","cancel":"","option":"","reasons":[]},
    "intel": {}, "cards": {"pv":[],"of":[],"ms":[],"lq":[],"tp":[]} } }
```

Candle references in the analysis use `ts` (not array index) so they survive a different number of displayed candles. `intel` and `cards` follow section 8: each row is `{label, value, tone}`.

SSE change detection: poll `PRAGMA data_version` about every 500 ms; recompute only if it changed. The UI reconnects automatically and shows Stale if no `beat` for 15 s. A candle is **forming** only if ticks arrived in the last 90 s and the last tick lies inside its bucket; otherwise all candles are closed.

## 12. Non-functional

- Tick to screen under 2 s normally. Recorder handles about 500 subscribed instruments on a normal laptop.
- Engines under 100 ms per instrument. Cache analysis per (token, tf, data_version).
- Structured logs, no secrets.
- All thresholds in `config.py` as named constants. Session times per exchange in config.
- Accessible: labelled inputs, focus rings, keyboard operable search and tabs, text for every colour state, sufficient contrast.

## 13. Testing and acceptance

Provide **`sim_feed.py`**: pushes fake ticks through the real tick processor and writer, with two scripted days: (a) a falling market, absorption and bounce; (b) a **compression then breakout** day that yields LV, AB, IA, IN and ABF callouts, a compression box, a pre-breakout alert and a breakout. No Kite login needed.

Unit tests:
- tick classification (above ask, below bid, between, repeat price) and day reset
- bucketing for NSE and MCX sessions; volume conserved across 1m, 5m, 15m, D
- one test per signal in each engine, with a negative case
- compression and readiness on the breakout day
- search: a table of queries and expected first rows (`nifty`, `nifty 24800 ce`, `banknifty dec fut`, `crude`, `gold fut`, `reliance 1300 pe`, `zzz`)
- **parity test:** export the reference JavaScript's sample candles (the `build()` output for the three scenarios) to JSON, run the Python engines on them, and assert equal layer scores, decision (action, entry, SL, T1, T2), callout list, setup score and card values

Acceptance:
1. Type `nifty`: Indices first (NIFTY 50 on top), then futures, then at most 8 options with a "type a strike" hint. Under 50 ms server time.
2. `nifty 24800 ce`: only NIFTY (and look-alike index) 24800 CE contracts, nearest expiry first.
3. `crude`: MCX CRUDEOIL futures under Commodities, ahead of options.
4. Click a result: new tab opens and activates; selecting it again switches to it.
5. Reload: tabs restored; active tab streams; the others show badges.
6. Open an index: the banner names the linked future; volume and delta come from it.
7. Run the breakout day in `sim_feed.py`: the chart shows the callouts, the compression box, the alert and the breakout; the Market Intelligence card and all five engine cards fill in with the rules in section 8.
8. Kill the recorder: Stale within 15 s; recovers on restart. Expired token shows "login needed".
9. Switch 1m, 5m, 15m, D: volume totals stay consistent and the chart rebuilds.
10. A backfilled-only instrument shows "Order flow unavailable" and a capped-confidence plan.
11. No file in the repo contains a key, secret or token.

## 14. Build phases

1. **Foundation:** config, schema, tick processor, writer, `sim_feed.py`, tests for ticks and bucketing.
2. **Instruments and search:** download, indexing, `/api/search`, ranking tests.
3. **Recorder:** login helper, dynamic subscription from `watch`, reconnect, health.
4. **Engines:** port `analyze()` from the reference JavaScript, plus section 8 cards; parity test first.
5. **API and SSE:** footprint (with indicators and previous-day levels), summary, stream, watch.
6. **UI:** shell and tabs, search, chart with callouts, Market Intelligence card, engine cards, "Why" section, ladder, timeframe buttons.
7. **Hardening:** stale and closed states, retention purge, README with daily run steps.

## 15. Out of scope for v1, and later

Out of scope: order placement, phone or email alerts, backtesting UI, currency segment, multiple users, cloud deployment.

Later (not now): backtest of price and volume rules on Kite historical data; a scanner for stocks up 3% or more in the first 30 to 45 minutes with a "buying pressure fading" score; alerts; a journal of triggered setups with outcomes.

## 16. Validation notes: assumptions to verify before relying on them

These were checked against what Kite documents, but confirm them against the current docs and your plan:
- Websocket limits (3000 instruments per connection, 3 connections per API key) and the `MODE_FULL` fields.
- Whether your Kite plan includes **historical data** (needed for backfill and previous-day levels before you have recorded a full day). Without it, PDH/PDL/PIV/TC/BC appear from the second recorded session.
- Index tradingsymbols in the dump (`NIFTY 50`, `NIFTY BANK`, `NIFTY FIN SERVICE`, `NIFTY MID SELECT`, `SENSEX`, `BANKEX`, `INDIA VIX`) and that derivative `name` equals the underlying root. If not, adjust the mapping in section 4.1.
- Lot sizes and expiry rules change; always read them from the dump.
- MCX session end differs by contract and by US daylight saving; keep it configurable.
- The tick rule is an approximation. Treat every order-flow number as an estimate, and do not size positions on it alone.
