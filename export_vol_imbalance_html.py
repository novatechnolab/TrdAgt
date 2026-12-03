#!/usr/bin/env python3
"""
Standalone (uncommitted) offline interactive HTML exporter for Vol Imbalance Board.
Reads directly from app/backend/tradesignal_cache.db and writes a self-contained HTML file
with white-background interactive 60-day Daily candlestick charts (hover crosshair, zoom, pan).

Usage:
  "/home/rajk/Downloads/TradeSignal005/Agent backup/TradeSignal -Backup April24-Agentic/.venv/bin/python" export_vol_imbalance_html.py
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime
import pandas as pd

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT_DIR, "app", "backend"))
from session_utils import NSE_HOLIDAYS


def _is_nse_working_day(date_str: str) -> bool:
    try:
        d = datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
        return d.weekday() < 5 and d not in NSE_HOLIDAYS
    except ValueError:
        return False
DB_PATH = os.path.join(ROOT_DIR, "app", "backend", "tradesignal_cache.db")
DEFAULT_OUT_DIR = os.path.join(os.path.expanduser("~"), "Documents", "TradeSignal005")

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Vol Imbalance Export — __DATE__</title>
<style>
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; font-family: Inter, system-ui, -apple-system, sans-serif; background: #ffffff; color: #0f172a; }
  body { display: flex; flex-direction: column; overflow: hidden; }
  .topbar { flex-shrink: 0; background: #ffffff; border-bottom: 1px solid #e2e8f0; padding: 8px 14px; display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; }
  .title { font-weight: 800; font-size: 14px; color: #0f172a; }
  .controls { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .btn { padding: 5px 10px; border: 1px solid #cbd5e1; border-radius: 6px; background: #f8fafc; color: #334155; font-size: 12px; font-weight: 600; cursor: pointer; min-height: 32px; }
  .btn.active { background: #0f172a; color: #ffffff; border-color: #0f172a; }
  .search { padding: 5px 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 12px; width: 150px; min-height: 32px; }
  .wrap { flex: 1; width: 100%; overflow: auto; padding: 0 14px 20px; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; background: #ffffff; }
  th { position: sticky; top: 0; z-index: 10; background: #f1f5f9; color: #334155; font-weight: 700; text-align: left; padding: 8px 8px; border-bottom: 2px solid #cbd5e1; cursor: pointer; white-space: nowrap; }
  td { padding: 6px 8px; border-bottom: 1px solid #e2e8f0; white-space: nowrap; }
  tr.stock-row { cursor: pointer; }
  tr.stock-row:hover { background: #f8fafc; }
  tr.stock-row.open { background: #eff6ff; }
  .sym { font-weight: 700; color: #0284c7; }
  .pos { color: #15803d; font-weight: 700; }
  .neg { color: #b91c1c; font-weight: 700; }
  .pred-select { width: 100%; min-width: 125px; padding: 5px 8px; border: 1px solid #cbd5e1; border-radius: 5px; font-size: 12px; font-weight: 600; color: #0f172a; background: #ffffff; cursor: pointer; }
  .pred-select:focus { outline: none; border-color: #0284c7; box-shadow: 0 0 0 2px rgba(2,132,199,0.15); }
  .pred-select.pred-bull { background: #dcfce7; border-color: #16a34a; color: #166534; }
  .pred-select.pred-pullback { background: #fef3c7; border-color: #d97706; color: #92400e; }
  .pred-select.pred-bear { background: #fee2e2; border-color: #dc2626; color: #991b1b; }
  .saved-pill { font-size: 11px; color: #15803d; font-weight: 600; opacity: 0; transition: opacity 0.2s; }
  .saved-pill.show { opacity: 1; }
  .chart-cell { padding: 10px 12px; background: #ffffff; border-bottom: 2px solid #38bdf8; }
  .chart-hdr { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between; margin-bottom: 6px; }
  .chart-meta { font-size: 11.5px; color: #334155; display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  .chart-tools { display: flex; gap: 6px; align-items: center; }
  .canvas-wrap { position: relative; width: 100%; height: 340px; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 6px; overflow: hidden; }
  canvas { width: 100%; height: 100%; display: block; cursor: crosshair; }
</style>
</head>
<body>
<div class="topbar">
  <div class="title">📊 Vol Imbalance — __DATE__ (<span id="cnt">0</span> stocks)</div>
  <div class="controls">
    <span class="saved-pill" id="savedPill">✓ Saved</span>
    <button class="btn filter-btn active" onclick="setFilter('all', this)">All</button>
    <button class="btn filter-btn" onclick="setFilter('bull', this)">Bullish</button>
    <button class="btn filter-btn" onclick="setFilter('bear', this)">Bearish</button>
    <input class="search" id="searchBox" type="text" placeholder="Search symbol..." oninput="render()">
    <button class="btn" id="expandAllBtn" onclick="toggleExpandAll()">📈 Expand All Charts</button>
    <button class="btn" onclick="exportCsv()">📥 Export CSV</button>
  </div>
</div>
<div class="wrap">
  <table>
    <thead>
      <tr>
        <th>#</th>
        <th onclick="sortBy('symbol')">Symbol ↕</th>
        <th onclick="sortBy('close')">Price ↕</th>
        <th onclick="sortBy('chg_pct')">% Change ↕</th>
        <th onclick="sortBy('candle')">Candle ↕</th>
        <th onclick="sortBy('gap_e9')">Gap% (E9) ↕</th>
        <th onclick="sortBy('gap_vw')">Gap% (VW) ↕</th>
        <th onclick="sortBy('verdict')">Verdict ↕</th>
        <th>Human Prediction</th>
      </tr>
    </thead>
    <tbody id="tbody"></tbody>
  </table>
</div>

<script>
const STOCKS = __PAYLOAD_JSON__;
const PRED_KEY = 'vi_human_pred___DATE__';
let humanPreds = {};
try { humanPreds = JSON.parse(localStorage.getItem(PRED_KEY) || '{}') || {}; } catch (e) { humanPreds = {}; }
let filterMode = 'all';
let sortKey = 'gap_e9';
let sortAsc = false;
let openSyms = new Set();
const viewState = {};
let saveTimer = null;
let chartObserver = null;
let bgRenderTimer = null;
const PRED_OPTIONS = ['Bull', 'Bear', 'Pullback'];

function predClass(val) {
  if (val === 'Bull') return 'pred-bull';
  if (val === 'Pullback') return 'pred-pullback';
  if (val === 'Bear') return 'pred-bear';
  return '';
}

function saveHumanPred(sym, val, selEl) {
  if (val) humanPreds[sym] = val;
  else delete humanPreds[sym];
  if (selEl) {
    selEl.className = 'pred-select ' + predClass(val);
  }
  try { localStorage.setItem(PRED_KEY, JSON.stringify(humanPreds)); } catch (e) {}
  const pill = document.getElementById('savedPill');
  if (pill) {
    pill.classList.add('show');
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => pill.classList.remove('show'), 1200);
  }
}

function exportCsv() {
  const esc = v => '"' + String(v ?? '').replace(/"/g, '""') + '"';
  const lines = [['Symbol', 'Price', '% Change', 'Candle', 'Gap% (E9)', 'Gap% (VW)', 'Verdict', 'Human Prediction'].map(esc).join(',')];
  STOCKS.forEach(s => {
    lines.push([s.symbol, s.close, s.chg_pct, s.candle, s.gap_e9, s.gap_vw, s.verdict, humanPreds[s.symbol] || ''].map(esc).join(','));
  });
  const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8;' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'vol_imbalance___DATE__.csv';
  a.click();
}

function getFilteredRows() {
  const q = (document.getElementById('searchBox').value || '').trim().toUpperCase();
  const rows = STOCKS.filter(s => {
    if (q && !s.symbol.includes(q)) return false;
    if (filterMode === 'bull') return s.verdict.includes('BULL') || s.verdict.includes('BUY');
    if (filterMode === 'bear') return s.verdict.includes('BEAR') || s.verdict.includes('SELL');
    return true;
  });
  rows.sort((a, b) => {
    const va = a[sortKey], vb = b[sortKey];
    if (typeof va === 'number') return sortAsc ? va - vb : vb - va;
    return sortAsc ? String(va).localeCompare(String(vb)) : String(vb).localeCompare(String(va));
  });
  return rows;
}

function setFilter(m, btn) {
  filterMode = m;
  document.querySelectorAll('.controls .filter-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  render();
}

function sortBy(k) {
  if (sortKey === k) sortAsc = !sortAsc;
  else { sortKey = k; sortAsc = (k === 'symbol' || k === 'verdict' || k === 'candle'); }
  render();
}

function toggleSym(sym) {
  if (openSyms.has(sym)) openSyms.delete(sym);
  else openSyms.add(sym);
  render();
}

function toggleExpandAll() {
  const rows = getFilteredRows();
  const allOpen = rows.length > 0 && rows.every(r => openSyms.has(r.symbol));
  if (allOpen) {
    rows.forEach(r => openSyms.delete(r.symbol));
  } else {
    rows.forEach(r => openSyms.add(r.symbol));
  }
  render();
}

function zoomChart(sym, dir) {
  const st = STOCKS.find(s => s.symbol === sym);
  if (!st || !st.candles.length) return;
  const total = st.candles.length;
  const vs = viewState[sym] || { visible: Math.min(60, total), offset: 0 };
  vs.visible = dir < 0 ? Math.max(10, Math.round(vs.visible * 0.75)) : Math.min(total, Math.round(vs.visible * 1.35));
  vs.offset = Math.max(0, Math.min(total - vs.visible, vs.offset));
  viewState[sym] = vs;
  drawChart(sym, null);
}

function resetChart(sym) {
  const st = STOCKS.find(s => s.symbol === sym);
  if (!st) return;
  viewState[sym] = { visible: Math.min(60, st.candles.length), offset: 0 };
  drawChart(sym, null);
}

function drawChart(sym, hover) {
  const st = STOCKS.find(s => s.symbol === sym);
  const canvas = document.getElementById('cv-' + sym);
  const metaEl = document.getElementById('meta-' + sym);
  if (!st || !canvas) return;
  const candles = st.candles || [];
  if (!candles.length) return;

  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  canvas.width = rect.width * dpr;
  canvas.height = rect.height * dpr;
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);

  const W = rect.width, H = rect.height;
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, W, H);

  const total = candles.length;
  const vs = viewState[sym] || { visible: Math.min(60, total), offset: 0 };
  vs.visible = Math.max(10, Math.min(total, vs.visible));
  vs.offset = Math.max(0, Math.min(total - vs.visible, vs.offset));
  viewState[sym] = vs;

  const start = total - vs.offset - vs.visible;
  const end = total - vs.offset;
  const slice = candles.slice(start, end);
  const n = slice.length;

  const pl = 14, pr = 68, pt = 14, pb = 26, volH = 52;
  const cw = W - pl - pr, ch = H - pt - pb - volH;

  let minP = Infinity, maxP = -Infinity, maxV = 1;
  slice.forEach(c => {
    if (c.l < minP) minP = c.l;
    if (c.h > maxP) maxP = c.h;
    if (c.e9 && c.e9 < minP) minP = c.e9;
    if (c.e9 && c.e9 > maxP) maxP = c.e9;
    if (c.e21 && c.e21 < minP) minP = c.e21;
    if (c.e21 && c.e21 > maxP) maxP = c.e21;
    if (c.vw && c.vw < minP) minP = c.vw;
    if (c.vw && c.vw > maxP) maxP = c.vw;
    if (c.v > maxV) maxV = c.v;
  });
  const pad = Math.max(0.5, (maxP - minP) * 0.05);
  minP -= pad; maxP += pad;
  const yOf = p => pt + ch * (1 - (p - minP) / Math.max(0.01, maxP - minP));
  const xOf = i => pl + (i + 0.5) * (cw / n);

  // Horizontal grid + right price labels
  ctx.font = '10px Inter, system-ui, sans-serif';
  ctx.strokeStyle = '#e2e8f0';
  ctx.fillStyle = '#475569';
  for (let g = 0; g <= 4; g++) {
    const p = minP + ((maxP - minP) * g) / 4;
    const y = yOf(p);
    ctx.beginPath(); ctx.moveTo(pl, y); ctx.lineTo(W - pr, y); ctx.stroke();
    ctx.fillText(p.toFixed(1), W - pr + 6, y + 3);
  }

  // Candles & Volume
  const bw = Math.max(2, Math.min(18, (cw / n) * 0.68));
  const vBase = pt + ch + volH;
  slice.forEach((c, i) => {
    const x = xOf(i);
    const clr = c.c >= c.o ? '#16a34a' : '#dc2626';
    ctx.strokeStyle = clr;
    ctx.lineWidth = 1.1;
    ctx.beginPath(); ctx.moveTo(x, yOf(c.h)); ctx.lineTo(x, yOf(c.l)); ctx.stroke();
    const yTop = yOf(Math.max(c.o, c.c)), yBot = yOf(Math.min(c.o, c.c));
    ctx.fillStyle = clr;
    ctx.fillRect(x - bw / 2, yTop, bw, Math.max(1.5, yBot - yTop));
    const vh = (c.v / maxV) * (volH - 6);
    ctx.globalAlpha = 0.35;
    ctx.fillRect(x - bw / 2, vBase - vh, bw, vh);
    ctx.globalAlpha = 1;
  });

  // EMA9, EMA21, VWAP lines
  const drawLine = (key, color, dash = []) => {
    ctx.save(); ctx.strokeStyle = color; ctx.lineWidth = 1.4; ctx.setLineDash(dash);
    ctx.beginPath();
    slice.forEach((c, i) => { if (i === 0) ctx.moveTo(xOf(i), yOf(c[key])); else ctx.lineTo(xOf(i), yOf(c[key])); });
    ctx.stroke(); ctx.restore();
  };
  drawLine('e9', '#2563eb');
  drawLine('e21', '#ea580c');
  drawLine('vw', '#16a34a', [4, 3]);

  // X-axis date labels
  ctx.fillStyle = '#475569';
  const step = Math.max(1, Math.floor(n / 6));
  for (let i = 0; i < n; i += step) {
    ctx.fillText(slice[i].d, Math.max(pl, xOf(i) - 24), H - 8);
  }

  // Hover crosshair + metadata
  let hi = n - 1;
  if (hover && hover.x >= pl && hover.x <= W - pr) {
    hi = Math.max(0, Math.min(n - 1, Math.floor(((hover.x - pl) / cw) * n)));
    const hx = xOf(hi);
    ctx.save(); ctx.strokeStyle = '#94a3b8'; ctx.setLineDash([3, 3]);
    ctx.beginPath(); ctx.moveTo(hx, pt); ctx.lineTo(hx, vBase); ctx.stroke();
    if (hover.y >= pt && hover.y <= vBase) {
      ctx.beginPath(); ctx.moveTo(pl, hover.y); ctx.lineTo(W - pr, hover.y); ctx.stroke();
    }
    ctx.restore();
  }
  const ic = slice[hi];
  if (metaEl && ic) {
    const fmtV = v => v >= 1e6 ? (v/1e6).toFixed(2)+'M' : v >= 1e3 ? (v/1e3).toFixed(1)+'K' : v;
    metaEl.innerHTML = `<b>${ic.d}</b> · O:${ic.o} H:${ic.h} L:${ic.l} C:<b>${ic.c}</b> · Vol:${fmtV(ic.v)} · <span style="color:#2563eb">EMA9:${ic.e9}</span> · <span style="color:#ea580c">EMA21:${ic.e21}</span> · <span style="color:#16a34a">VWAP:${ic.vw}</span>`;
  }
}

function bindCanvasEvents(sym) {
  const cv = document.getElementById('cv-' + sym);
  if (!cv || cv.dataset.bound) return;
  cv.dataset.bound = '1';
  let drag = false, startX = 0, startOff = 0;
  cv.addEventListener('mousedown', e => { drag = true; startX = e.clientX; startOff = (viewState[sym] || {offset:0}).offset; });
  window.addEventListener('mouseup', () => { drag = false; });
  cv.addEventListener('mousemove', e => {
    const r = cv.getBoundingClientRect();
    if (drag) {
      const dx = e.clientX - startX;
      const st = STOCKS.find(s => s.symbol === sym);
      const vs = viewState[sym] || { visible: 60, offset: 0 };
      const pxPerBar = r.width / Math.max(1, vs.visible);
      vs.offset = Math.max(0, Math.min(st.candles.length - vs.visible, startOff + Math.round(dx / pxPerBar)));
      viewState[sym] = vs;
      drawChart(sym, null);
    } else {
      drawChart(sym, { x: e.clientX - r.left, y: e.clientY - r.top });
    }
  });
  cv.addEventListener('mouseleave', () => drawChart(sym, null));
  cv.addEventListener('wheel', e => { e.preventDefault(); zoomChart(sym, e.deltaY > 0 ? 1 : -1); }, { passive: false });
}

function renderMiniCandleSvg(s) {
  const last = (s.candles && s.candles.length) ? s.candles[s.candles.length - 1] : null;
  if (!last || last.h <= last.l || last.o <= 0) return `<span>${s.candle || '—'}</span>`;
  const rng = last.h - last.l;
  const H = 26, pad = 2, span = H - pad * 2;
  const yOf = px => pad + ((last.h - px) / rng) * span;
  const topB = yOf(Math.max(last.o, last.c));
  const botB = yOf(Math.min(last.o, last.c));
  const bH = Math.max(2, botB - topB);
  const clr = last.c >= last.o ? '#16a34a' : '#dc2626';
  return `<span title="${s.candle} (O:${last.o} H:${last.h} L:${last.l} C:${last.c})" style="display:inline-flex;align-items:center;justify-content:center;"><svg width="16" height="26" viewBox="0 0 16 26"><line x1="8" y1="${yOf(last.h).toFixed(1)}" x2="8" y2="${yOf(last.l).toFixed(1)}" stroke="${clr}" stroke-width="1.5"/><rect x="3.5" y="${topB.toFixed(1)}" width="9" height="${bH.toFixed(1)}" rx="1" fill="${clr}"/></svg></span>`;
}

function render() {
  if (chartObserver) { chartObserver.disconnect(); chartObserver = null; }
  if (bgRenderTimer) { cancelAnimationFrame(bgRenderTimer); bgRenderTimer = null; }

  const rows = getFilteredRows();
  document.getElementById('cnt').textContent = rows.length;

  const expBtn = document.getElementById('expandAllBtn');
  if (expBtn) {
    const allOpen = rows.length > 0 && rows.every(r => openSyms.has(r.symbol));
    expBtn.textContent = allOpen ? '✕ Collapse All Charts' : '📈 Expand All Charts';
    expBtn.classList.toggle('active', allOpen);
  }

  const tbody = document.getElementById('tbody');
  let html = '';
  const visibleOpenSyms = [];
  rows.forEach((s, idx) => {
    const isOpen = openSyms.has(s.symbol);
    if (isOpen) visibleOpenSyms.push(s.symbol);
    const curPred = humanPreds[s.symbol] || '';
    const extraOpt = (curPred && !PRED_OPTIONS.includes(curPred))
      ? `<option value="${curPred.replace(/"/g, '&quot;')}" selected>${curPred.replace(/</g, '&lt;')}</option>`
      : '';
    const optsHtml = `<option value="">-- Select --</option>` +
      PRED_OPTIONS.map(o => `<option value="${o}" ${curPred === o ? 'selected' : ''}>${o}</option>`).join('') +
      extraOpt;

    html += `<tr class="stock-row ${isOpen ? 'open' : ''}" onclick="toggleSym('${s.symbol}')">
      <td>${idx + 1}</td>
      <td class="sym">${s.symbol}</td>
      <td>₹${s.close.toLocaleString('en-IN')}</td>
      <td class="${s.chg_pct >= 0 ? 'pos' : 'neg'}">${s.chg_pct >= 0 ? '+' : ''}${s.chg_pct}%</td>
      <td style="text-align:center;">${renderMiniCandleSvg(s)}</td>
      <td class="${s.gap_e9 >= 0 ? 'pos' : 'neg'}">${s.gap_e9 >= 0 ? '+' : ''}${s.gap_e9}%</td>
      <td class="${s.gap_vw >= 0 ? 'pos' : 'neg'}">${s.gap_vw >= 0 ? '+' : ''}${s.gap_vw}%</td>
      <td>${s.verdict}</td>
      <td onclick="event.stopPropagation()"><select class="pred-select ${predClass(curPred)}" onchange="saveHumanPred('${s.symbol}', this.value, this)">${optsHtml}</select></td>
    </tr>`;
    if (isOpen) {
      html += `<tr class="chart-row" data-sym="${s.symbol}"><td colspan="9" class="chart-cell">
        <div class="chart-hdr">
          <div class="chart-meta"><b>${s.symbol} · 1D</b> <span id="meta-${s.symbol}"></span></div>
          <div class="chart-tools">
            <button class="btn" onclick="event.stopPropagation();zoomChart('${s.symbol}',-1)">🔍+</button>
            <button class="btn" onclick="event.stopPropagation();zoomChart('${s.symbol}',1)">🔍−</button>
            <button class="btn" onclick="event.stopPropagation();resetChart('${s.symbol}')">↺</button>
            <button class="btn" onclick="event.stopPropagation();toggleSym('${s.symbol}')">✕</button>
          </div>
        </div>
        <div class="canvas-wrap"><canvas id="cv-${s.symbol}"></canvas></div>
      </td></tr>`;
    }
  });
  tbody.innerHTML = html;

  if (visibleOpenSyms.length) {
    const rendered = new Set();
    const paintSym = (sym) => {
      if (rendered.has(sym)) return;
      rendered.add(sym);
      drawChart(sym, null);
      bindCanvasEvents(sym);
    };

    if ('IntersectionObserver' in window) {
      const wrapEl = document.querySelector('.wrap');
      chartObserver = new IntersectionObserver((entries) => {
        entries.forEach(en => {
          if (en.isIntersecting) {
            const sym = en.target.dataset.sym;
            if (sym) paintSym(sym);
            chartObserver.unobserve(en.target);
          }
        });
      }, { root: wrapEl, rootMargin: '600px 0px' });
      document.querySelectorAll('tr.chart-row').forEach(tr => chartObserver.observe(tr));
    }

    // Also progressively fill remaining offscreen charts in small batches so scrolling is seamless
    let cursor = 0;
    const stepBatch = () => {
      const limit = Math.min(visibleOpenSyms.length, cursor + 8);
      for (; cursor < limit; cursor++) {
        paintSym(visibleOpenSyms[cursor]);
      }
      if (cursor < visibleOpenSyms.length) {
        bgRenderTimer = requestAnimationFrame(stepBatch);
      }
    };
    bgRenderTimer = requestAnimationFrame(stepBatch);
  }
}
render();
</script>
</body>
</html>
"""


def export_html(target_date: str = None, out_path: str = None):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    if not target_date:
        date_rows = conn.execute(
            "SELECT session_date FROM vol_imbalance_history WHERE interval = 'day' GROUP BY session_date HAVING COUNT(DISTINCT symbol) >= 20 ORDER BY session_date DESC"
        ).fetchall()
        target_date = next((r["session_date"] for r in date_rows if _is_nse_working_day(r["session_date"])), None)
    if not target_date:
        raise RuntimeError("No data in vol_imbalance_history.")

    rows = conn.execute(
        "SELECT * FROM vol_imbalance_history WHERE interval = 'day' AND session_date = ? ORDER BY ABS(gap_ema9_pct) DESC",
        (target_date,),
    ).fetchall()

    stocks = []
    for s in rows:
        sym = s["symbol"]
        tok = int(s["token"] or 0)
        q = ("SELECT date, open, high, low, close, volume FROM ohlcv WHERE instrument_token = ? AND interval = 'day' AND substr(date,1,10) <= ? ORDER BY date ASC", (tok, target_date)) if tok > 0 else None
        ohlcv = pd.read_sql_query(q[0], conn, params=q[1]) if q else pd.DataFrame()
        if ohlcv.empty:
            ohlcv = pd.read_sql_query(
                "SELECT o.date, o.open, o.high, o.low, o.close, o.volume FROM ohlcv o JOIN instruments i ON o.instrument_token = i.instrument_token WHERE i.tradingsymbol = ? AND o.interval = 'day' AND substr(o.date,1,10) <= ? ORDER BY o.date ASC",
                conn, params=(sym, target_date),
            )
        candles = []
        if not ohlcv.empty:
            df = ohlcv.tail(90).reset_index(drop=True)
            cl = df["close"].astype(float)
            e9 = cl.ewm(span=9, adjust=False).mean()
            e21 = cl.ewm(span=21, adjust=False).mean()
            typ = (df["high"].astype(float) + df["low"].astype(float) + cl) / 3.0
            vol = df["volume"].astype(float)
            vw = (typ * vol).rolling(20, min_periods=1).sum() / vol.rolling(20, min_periods=1).sum().replace(0, 1)
            df = df.tail(60)
            for idx in df.index:
                c_date = str(df.loc[idx, "date"])[:10]
                if not _is_nse_working_day(c_date):
                    continue
                candles.append({
                    "d": c_date,
                    "o": round(float(df.loc[idx, "open"]), 2),
                    "h": round(float(df.loc[idx, "high"]), 2),
                    "l": round(float(df.loc[idx, "low"]), 2),
                    "c": round(float(df.loc[idx, "close"]), 2),
                    "v": int(df.loc[idx, "volume"]),
                    "e9": round(float(e9.loc[idx]), 2),
                    "e21": round(float(e21.loc[idx]), 2),
                    "vw": round(float(vw.loc[idx]), 2),
                })

        stocks.append({
            "symbol": sym,
            "close": round(float(s["close"] or 0.0), 2),
            "chg_pct": round(float(s["chg_pct"] or 0.0), 2),
            "candle": s["candle_pattern"] or "—",
            "gap_e9": round(float(s["gap_ema9_pct"] or 0.0), 2),
            "gap_vw": round(float(s["gap_vwap_pct"] or 0.0), 2),
            "verdict": s["actionable_verdict"] or "—",
            "candles": candles,
        })

    conn.close()
    if not out_path:
        os.makedirs(DEFAULT_OUT_DIR, exist_ok=True)
        out_path = os.path.join(DEFAULT_OUT_DIR, f"vol_imbalance_export_{target_date}.html")

    html = HTML_TEMPLATE.replace("__DATE__", target_date).replace("__PAYLOAD_JSON__", json.dumps(stocks))
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    return out_path, len(stocks), target_date


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    p, cnt, d = export_html(args.date, args.out)
    print(f"Exported {cnt} stocks for {d} -> {p}")

