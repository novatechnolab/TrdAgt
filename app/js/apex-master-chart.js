/**
 * apex-master-chart.js
 * Reusable, instance-scoped Chart.js 4.4.1 Master Chart component (APEX visual engine).
 * Features gapless candle-index X-axis (multi-day intraday scrolling + 1D daily support),
 * dynamic visible-range Y scaling, SMC/OB/FVG/BOS/CHoCH, PDH/PHL/CPR(TC/PIV/BC), OI Walls,
 * thick Bollinger Bands, Dark Blue/Red EMAs, Solid Dark Green VWAP, Drawing Tools & Live Ticks.
 */
(function (root) {
  'use strict';

  const Ind = root.ApexIndicators;

  function ensurePluginsRegistered() {
    if (!root.Chart || ApexMasterChart._pluginsRegistered) return;
    root.Chart.register(zonePlugin, crosshairPlugin, drawingPlugin);
    ApexMasterChart._pluginsRegistered = true;
  }

  function _toMs(ts) {
    return typeof ts === 'number' ? ts : (typeof ts === 'string' ? Date.parse(ts) : 0);
  }

  function _calcStrikePcr(entry) {
    if (!entry) return null;
    const pe = Number(entry.peOi ?? entry.pe?.oi ?? 0);
    const ce = Number(entry.ceOi ?? entry.ce?.oi ?? 0);
    if (!Number.isFinite(pe) || !Number.isFinite(ce) || ce <= 0) return null;
    return pe / ce;
  }

  function _formatStrikeLabel(strike) {
    return Number.isInteger(strike) ? String(strike) : String(Number(strike.toFixed(2)));
  }

  function _formatOiCompact(n) {
    const v = Number(n || 0);
    if (!Number.isFinite(v) || v <= 0) return '0';
    if (v >= 1e7) return `${Number((v / 1e7).toFixed(2))}Cr`;
    if (v >= 1e5) return `${Number((v / 1e5).toFixed(1))}L`;
    if (v >= 1e3) return `${Number((v / 1e3).toFixed(1))}K`;
    return String(Math.round(v));
  }

  function _findNearestStrikeInfo(ivMap, targetPrice) {
    if (!ivMap || !Number.isFinite(targetPrice)) return null;
    let best = null;
    let bestDist = Infinity;
    for (const rawKey of Object.keys(ivMap)) {
      const strikeNum = Number(rawKey);
      if (!Number.isFinite(strikeNum) || strikeNum <= 0) continue;
      const entry = ivMap[rawKey];
      const pcr = _calcStrikePcr(entry);
      if (pcr == null) continue;
      const dist = Math.abs(strikeNum - targetPrice);
      if (dist < bestDist) {
        bestDist = dist;
        best = {
          strike: strikeNum,
          ceOi: Number(entry.ceOi ?? entry.ce?.oi ?? 0),
          peOi: Number(entry.peOi ?? entry.pe?.oi ?? 0),
          pcr,
        };
      }
    }
    return best;
  }

  function _computeNiceStep(minVal, maxVal, targetTicks = 8) {
    const rawRange = Math.max((maxVal || 0) - (minVal || 0), 0.01);
    const roughStep = rawRange / Math.max(targetTicks, 2);
    const pow10 = Math.pow(10, Math.floor(Math.log10(roughStep)));
    const norm = roughStep / pow10;
    const niceBase = [1, 2, 2.5, 5, 10].find(m => m >= norm) || 10;
    return Number((niceBase * pow10).toPrecision(6));
  }

  function _formatAxisPrice(val, step) {
    if (!Number.isFinite(val)) return '';
    if (step != null && step >= 1 && Math.abs(val - Math.round(val)) < 1e-6) {
      return Math.round(val).toLocaleString('en-IN');
    }
    return Number(val).toLocaleString('en-IN', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2
    });
  }

  function _findNearestIdxByTs(candles, ts) {
    if (!candles?.length) return 0;
    const target = _toMs(ts);
    let lo = 0, hi = candles.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (_toMs(candles[mid].timestamp) < target) lo = mid + 1;
      else hi = mid;
    }
    if (lo > 0) {
      const prevDiff = Math.abs(_toMs(candles[lo - 1].timestamp) - target);
      const curDiff = Math.abs(_toMs(candles[lo].timestamp) - target);
      if (prevDiff <= curDiff) return lo - 1;
    }
    return lo;
  }

  // ── Crosshair Plugin (instance-scoped via chart._master) ──
  const crosshairPlugin = {
    id: 'apexCrosshairPlugin',
    afterDraw(chart) {
      const master = chart._master;
      if (!master) return;
      const ch = master._crosshair;
      if (!ch || !ch.visible) return;
      const candles = master._overlay?.candles || [];
      const { ctx, scales: { x, y } } = chart;
      if (!x || !y || !candles.length) return;
      const xl = x.left, xr = x.right, yt = y.top, yb = y.bottom;
      const { px, py } = ch;
      if (px < xl || px > xr || py < yt || py > yb) return;

      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.lineWidth = 1;
      ctx.strokeStyle = 'rgba(0,0,0,0.30)';
      ctx.beginPath(); ctx.moveTo(px, yt); ctx.lineTo(px, yb); ctx.stroke();
      ctx.beginPath(); ctx.moveTo(xl, py); ctx.lineTo(xr, py); ctx.stroke();
      ctx.setLineDash([]);

      const price = y.getValueForPixel(py);
      const isCompactAxis = chart.width <= 540 || (typeof window !== 'undefined' && window.innerWidth <= 767);
      if (price != null && Number.isFinite(price)) {
        const yStep = chart.options?.scales?.y?.ticks?.stepSize || 1;
        const tag = _formatAxisPrice(price, yStep < 1 ? 0.5 : 0.5);
        ctx.font = isCompactAxis ? 'bold 8px JetBrains Mono' : 'bold 9px JetBrains Mono';
        const tw = Math.min(Math.max((y.right - xr) - 2, ctx.measureText(tag).width + (isCompactAxis ? 6 : 10)), Math.max(24, chart.width - xr - 2));
        const th = 16;
        ctx.fillStyle = '#2962ff';
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(xr + 2, py - th / 2, tw, th, 2);
        else ctx.rect(xr + 2, py - th / 2, tw, th);
        ctx.fill();
        ctx.fillStyle = '#ffffff';
        ctx.textAlign = 'left';
        ctx.textBaseline = 'middle';
        ctx.fillText(tag, xr + (isCompactAxis ? 4 : 6), py);
      }

      const rawIdx = x.getValueForPixel(px);
      if (rawIdx != null && Number.isFinite(rawIdx)) {
        const snapIdx = Math.max(0, Math.min(candles.length - 1, Math.round(rawIdx)));
        const snapTs = _toMs(candles[snapIdx]?.timestamp);
        if (snapTs) {
          const dt = new Date(snapTs);
          const dateStr = dt.toLocaleDateString('en-IN', {
            timeZone: 'Asia/Kolkata', weekday: 'short', day: '2-digit', month: 'short', year: '2-digit'
          }).replace(/\//g, ' ').replace(/,/g, '');
          const timeStr = dt.toLocaleTimeString('en-IN', {
            timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', hour12: false
          });
          const fullLabel = master.tf === 'day' ? dateStr : `${dateStr} ${timeStr}`;
          ctx.font = 'bold 9px JetBrains Mono';
          const tw2 = ctx.measureText(fullLabel).width + 14;
          const th2 = 17;
          const snapPx = x.getPixelForValue(snapIdx);
          const labelX = Math.max(xl + tw2 / 2, Math.min(xr - tw2 / 2, snapPx));
          ctx.fillStyle = '#131722';
          ctx.beginPath();
          if (ctx.roundRect) ctx.roundRect(labelX - tw2 / 2, yb + 2, tw2, th2, 2);
          else ctx.rect(labelX - tw2 / 2, yb + 2, tw2, th2);
          ctx.fill();
          ctx.fillStyle = '#ffffff';
          ctx.textAlign = 'center';
          ctx.textBaseline = 'middle';
          ctx.fillText(fullLabel, labelX, yb + 2 + th2 / 2);
        }
      }
      ctx.restore();
    }
  };

  // ── Manual Drawings Plugin ──
  const drawingPlugin = {
    id: 'apexDrawingPlugin',
    afterDraw(chart) {
      const master = chart._master;
      if (!master) return;
      const list = master.getDrawings();
      const candles = master._overlay?.candles || [];
      if (!list || !list.length || !candles.length) return;
      const { ctx, scales: { x: xScale, y: yScale } } = chart;
      if (!xScale || !yScale) return;

      ctx.save();
      list.forEach(draw => {
        ctx.strokeStyle = draw.color || '#fbbf24';
        ctx.lineWidth = draw.width || 1.8;
        const i1 = Number.isFinite(draw.idx1) ? draw.idx1 : _findNearestIdxByTs(candles, draw.t1);
        const i2 = Number.isFinite(draw.idx2) ? draw.idx2 : _findNearestIdxByTs(candles, draw.t2);
        const x1 = xScale.getPixelForValue(i1);
        const y1 = yScale.getPixelForValue(draw.p1);
        const x2 = xScale.getPixelForValue(i2);
        const y2 = yScale.getPixelForValue(draw.p2);
        if (draw.type === 'trendline') {
          ctx.beginPath();
          ctx.moveTo(x1, y1);
          ctx.lineTo(x2, y2);
          ctx.stroke();
        }
      });
      ctx.restore();
    }
  };

  // ── SMC / Walls / Levels / Margin Badges / Trade Plan Plugin ──
  const zonePlugin = {
    id: 'apexZonePlugin',
    afterDraw(chart) {
      const master = chart._master;
      if (!master) return;
      const d = master._overlay || {};
      const candles = d.candles || [];
      if (!candles.length) return;

      const isDaily = master.tf === 'day';
      const obs = d.obs || [];
      const fvgs = d.fvgs || [];
      const chochEvts = d.choch || [];
      const bosEvts = d.bos || [];
      const optSignals = d.optSignals || [];
      const ceWall = d.liveCeWall || null;
      const peWall = d.livePeWall || null;
      const flippedWalls = d.flippedWalls || [];
      const preBreakout = d.preBreakout || null;
      const prevClose = isDaily ? null : (d.prevClose ?? null);
      const pdh = isDaily ? null : (d.pdh ?? null);
      const pdl = isDaily ? null : (d.pdl ?? null);
      const tc = isDaily ? null : (d.tc ?? null);
      const piv = isDaily ? null : (d.piv ?? null);
      const bc = isDaily ? null : (d.bc ?? null);
      const st = master.indicatorSettings || {};
      const sym = master.symbol || '';
      const ivMap = master.ivMap || null;

      const { ctx, scales: { x, y } } = chart;
      if (!x || !y) return;
      const xl = x.left, xr = x.right, yt = y.top, yb = y.bottom;
      const idxToX = i => x.getPixelForValue(i);

      // Phase 1: Clipped to plot area
      ctx.save();
      ctx.beginPath(); ctx.rect(xl, yt, xr - xl, yb - yt); ctx.clip();

      const WALL_COLORS = {
        STRENGTHENING: { text: 'rgba(0,230,118,1)', border: 'rgba(0,230,118,0.4)', bg: 'rgba(0,20,10,0.3)' },
        HOLDING: { text: 'rgba(255,214,0,1)', border: 'rgba(255,214,0,0.4)', bg: 'rgba(20,15,0,0.3)' },
        SOFTENING: { text: 'rgba(255,160,30,1)', border: 'rgba(255,160,30,0.4)', bg: 'rgba(20,10,0,0.3)' },
        WEAKENING: { text: 'rgba(255,61,87,1)', border: 'rgba(255,61,87,0.4)', bg: 'rgba(20,0,5,0.3)' },
        DEFAULT_CE: { text: 'rgba(255,61,87,0.95)', border: 'rgba(255,61,87,0.4)', bg: 'rgba(20,0,5,0.3)' },
        DEFAULT_PE: { text: 'rgba(0,230,118,0.95)', border: 'rgba(0,230,118,0.4)', bg: 'rgba(0,20,10,0.3)' }
      };

      const renderWall = (wall, side, isBelow) => {
        if (!wall || isDaily) return;
        const strike = wall.isOI ? wall.strike : Ind.nearestStrike((wall.top + wall.bottom) / 2, sym, ivMap);
        const strikeY = y.getPixelForValue(wall.isOI ? strike : (wall.top + wall.bottom) / 2);
        const h = Math.max(4, Math.abs(y.getPixelForValue(wall.top) - y.getPixelForValue(wall.bottom)));
        const yTop = strikeY - h / 2;
        const isCE = side === 'CE';

        ctx.fillStyle = isCE ? 'rgba(255, 61, 87, 0.08)' : 'rgba(0, 230, 118, 0.08)';
        ctx.fillRect(xl, yTop, xr - xl, h);

        ctx.strokeStyle = isCE ? 'rgba(255, 61, 87, 0.4)' : 'rgba(0, 230, 118, 0.4)';
        ctx.setLineDash([4, 4]);
        ctx.beginPath(); ctx.moveTo(xl, yTop); ctx.lineTo(xr, yTop); ctx.stroke();
        ctx.beginPath(); ctx.moveTo(xl, yTop + h); ctx.lineTo(xr, yTop + h); ctx.stroke();
        ctx.setLineDash([]);

        if (!wall.isOI) return;

        const pcrVal = (st.pcr !== false && ivMap) ? _calcStrikePcr(ivMap[strike] || ivMap[String(strike)]) : null;
        const pcrSuffix = pcrVal != null ? ` · PCR ${Math.min(99.9, pcrVal).toFixed(2)}` : '';
        const labelText = `${side} WALL ${strike}${pcrSuffix}`;
        ctx.fillStyle = isCE ? 'rgba(255, 61, 87, 0.70)' : 'rgba(0, 180, 95, 0.75)';
        ctx.font = 'bold 10px JetBrains Mono';
        ctx.textAlign = 'left';
        const labelX = xl + 10;
        const labelY = isBelow ? yTop + h + 13 : yTop - 5;
        ctx.fillText(labelText, labelX, labelY);

        try {
          const prefix = isCE ? 'ce_wall' : 'pe_wall';
          let wallEvent = [...optSignals].reverse().find(e => e.type && e.type.startsWith(prefix) && e.wallIdx === wall.idx);
          if (!wallEvent) {
            wallEvent = {
              type: isCE ? 'ce_wall_strengthening' : 'pe_wall_strengthening',
              label: `${side} WALL HOLDING 🟡 | OI: ±—`,
              wallState: 'HOLDING',
              wallScore: null
            };
          }
          const wState = wallEvent.wallState || (wallEvent.type.includes('weak') ? 'WEAKENING' : 'HOLDING');
          const clr = WALL_COLORS[wState] || WALL_COLORS[isCE ? 'DEFAULT_CE' : 'DEFAULT_PE'];
          const tag = wallEvent.label || `${side} WALL ${wState}`;
          ctx.font = 'bold 10px JetBrains Mono';
          const labelW = ctx.measureText(labelText).width;
          const tw = ctx.measureText(tag).width + 6;
          let tx = Math.max(xl + 4, labelX + (labelW - tw) / 2);
          let ty = labelY - 18;
          if (ty - 12 < yt) ty = labelY + 18;

          ctx.fillStyle = clr.bg;
          ctx.beginPath();
          if (ctx.roundRect) ctx.roundRect(tx - 2, ty - 12, tw + 4, 18, 4); else ctx.rect(tx - 2, ty - 12, tw + 4, 18);
          ctx.fill();
          ctx.strokeStyle = clr.border;
          ctx.lineWidth = 1.5;
          ctx.beginPath();
          if (ctx.roundRect) ctx.roundRect(tx - 2.5, ty - 12.5, tw + 5, 19, 4); else ctx.rect(tx - 2.5, ty - 12.5, tw + 5, 19);
          ctx.stroke();
          ctx.fillStyle = clr.text;
          ctx.textAlign = 'left';
          ctx.fillText(tag, tx + 4, ty);

          if (wallEvent.wallScore != null) {
            const barW = Math.min(tw + 4, (Math.abs(wallEvent.wallScore) / 1.5) * (tw + 4));
            ctx.fillStyle = clr.border;
            ctx.fillRect(tx - 2, ty + 7, barW, 2);
          }
        } catch (err) {
          console.warn('Wall badge draw failed', err);
        }
      };

      if (st.oiWalls !== false) {
        renderWall(ceWall, 'CE', true);
        renderWall(peWall, 'PE', false);
      }

      if (!isDaily) {
        flippedWalls.forEach(fw => {
          if (!candles[fw.startIdx]) return;
          const yFw = y.getPixelForValue(fw.level);
          const startX = idxToX(fw.startIdx);
          if (startX < xr) {
            const drawX = Math.max(xl, startX);
            ctx.strokeStyle = 'rgba(255, 193, 7, 0.8)';
            ctx.setLineDash([4, 4]);
            ctx.lineWidth = 1.5;
            ctx.beginPath(); ctx.moveTo(drawX, yFw); ctx.lineTo(xr, yFw); ctx.stroke();
            ctx.setLineDash([]);
            ctx.lineWidth = 1;
            ctx.fillStyle = 'rgba(255, 193, 7, 0.85)';
            ctx.font = 'bold 10px JetBrains Mono';
            ctx.textAlign = 'right';
            ctx.fillText(
              (() => {
                const fPcr = (st.pcr !== false && ivMap) ? _calcStrikePcr(ivMap[fw.strike] || ivMap[String(fw.strike)]) : null;
                const sfx = fPcr != null ? ` · PCR ${Math.min(99.9, fPcr).toFixed(2)}` : '';
                return (fw.type === 'ce_flip' ? `FLIPPED SUPPORT ← CE ${fw.strike}` : `FLIPPED RESISTANCE ← PE ${fw.strike}`) + sfx;
              })(),
              xr - 10, yFw - 4
            );
          }
        });
      }

      const drawSessionLine = (val, color, width, dash = []) => {
        if (val == null) return;
        const py = y.getPixelForValue(val);
        if (py < yt || py > yb) return;
        ctx.strokeStyle = color;
        ctx.lineWidth = width;
        ctx.setLineDash(dash);
        ctx.beginPath(); ctx.moveTo(xl, py); ctx.lineTo(xr, py); ctx.stroke();
        ctx.setLineDash([]);
      };

      drawSessionLine(prevClose, 'rgba(255,196,0,0.6)', 1, [6, 4]);
      if (st.pdh !== false) drawSessionLine(pdh, 'rgba(8, 153, 129, 0.85)', 1.8);
      if (st.pdl !== false) drawSessionLine(pdl, 'rgba(242, 54, 69, 0.85)', 1.8);

      const lastCandle = candles[candles.length - 1];
      const lastClose = lastCandle ? parseFloat(lastCandle.close ?? lastCandle.c) : null;
      const lastOpen = lastCandle ? parseFloat(lastCandle.open ?? lastCandle.o) : null;

      if (st.cpr !== false) {
        drawSessionLine(tc, 'rgba(147, 51, 234, 0.85)', 2.0);
        drawSessionLine(piv, 'rgba(2, 132, 199, 0.80)', 1.5, [5, 3]);
        drawSessionLine(bc, 'rgba(147, 51, 234, 0.85)', 2.0);
      }

      if (lastClose != null && Number.isFinite(lastClose)) {
        const ltpY = y.getPixelForValue(lastClose);
        if (ltpY >= yt && ltpY <= yb) {
          ctx.strokeStyle = (lastOpen != null && lastClose < lastOpen)
            ? 'rgba(242, 54, 69, 0.55)'
            : 'rgba(8, 153, 129, 0.55)';
          ctx.lineWidth = 1.2;
          ctx.setLineDash([2, 3]);
          ctx.beginPath(); ctx.moveTo(xl, ltpY); ctx.lineTo(xr, ltpY); ctx.stroke();
          ctx.setLineDash([]);
        }
      }

      if (st.ob !== false) {
        obs.forEach(ob => {
          const isBull = ob.type === 'bull';
          const color = isBull ? '8,153,129' : '242,54,69';
          const x1 = idxToX(ob.idx); if (x1 > xr) return;
          const y1 = y.getPixelForValue(ob.top), y2 = y.getPixelForValue(ob.bottom);
          const yTop = Math.min(y1, y2), h = Math.abs(y2 - y1);
          ctx.fillStyle = `rgba(${color},${ob.tested ? 0.03 : 0.06})`;
          ctx.fillRect(x1, yTop, xr - x1, h);
          ctx.strokeStyle = `rgba(${color},0.75)`; ctx.lineWidth = 1.5; ctx.setLineDash([]);
          ctx.beginPath(); ctx.moveTo(x1, yTop); ctx.lineTo(x1, yTop + h); ctx.stroke();
          ctx.strokeStyle = `rgba(${color},0.12)`; ctx.lineWidth = 0.5; ctx.setLineDash([3, 4]);
          ctx.strokeRect(x1, yTop, xr - x1, h); ctx.setLineDash([]);
        });
      }

      if (st.fvg !== false) {
        fvgs.forEach(fvg => {
          const isBull = fvg.type === 'bull';
          const x1 = idxToX(fvg.idx); if (x1 > xr) return;
          const y1 = y.getPixelForValue(fvg.top), y2 = y.getPixelForValue(fvg.bottom);
          const yTop = Math.min(y1, y2), h = Math.abs(y2 - y1);
          const isIFVG = fvg.zoneType === 'IFVG';
          const isRetest = fvg.status === 'RETESTED';
          const alpha = isIFVG ? (isRetest ? 0.10 : 0.07) : fvg.status === 'PARTIAL' ? 0.04 : 0.05;
          ctx.fillStyle = isBull ? `rgba(8,153,129,${alpha})` : `rgba(242,54,69,${alpha})`;
          ctx.fillRect(x1, yTop, xr - x1, h);
          ctx.strokeStyle = isBull ? 'rgba(8,153,129,0.45)' : 'rgba(242,54,69,0.45)';
          ctx.lineWidth = isIFVG ? 1.2 : 0.75;
          ctx.setLineDash(isIFVG ? [] : [3, 4]);
          ctx.strokeRect(x1, yTop, xr - x1, h); ctx.setLineDash([]);
        });
      }

      if (st.preBrk !== false && preBreakout?.comp) {
        const comp = preBreakout.comp;
        const cx1 = Math.max(xl, idxToX(comp.a) - 4);
        const cx2 = Math.min(xr, idxToX(preBreakout.brk ? Math.min(comp.e + 1, candles.length - 1) : comp.e) + 4);
        if (cx2 > xl && cx1 < xr) {
          const cy1 = y.getPixelForValue(comp.hi);
          const cy2 = y.getPixelForValue(comp.lo);
          const cTop = Math.min(cy1, cy2), cH = Math.max(4, Math.abs(cy2 - cy1));
          ctx.fillStyle = 'rgba(99, 102, 241, 0.06)';
          ctx.fillRect(cx1, cTop, cx2 - cx1, cH);
          ctx.strokeStyle = preBreakout.brk ? 'rgba(8, 153, 129, 0.65)' : 'rgba(99, 102, 241, 0.60)';
          ctx.lineWidth = 1.2;
          ctx.setLineDash([4, 3]);
          ctx.strokeRect(cx1, cTop, cx2 - cx1, cH);
          ctx.setLineDash([]);
        }
      }

      const markerBars = new Set();
      if (st.preBrk !== false && preBreakout?.markers?.length) {
        ctx.font = 'bold 7.5px JetBrains Mono';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        preBreakout.markers.forEach(m => {
          markerBars.add(m.idx);
          const mx = idxToX(m.idx);
          const mc = candles[m.idx];
          if (!mc || mx < xl + 10 || mx > xr - 10) return;
          const above = m.code === 'ABF' ? !m.up : m.up;
          const basePy = y.getPixelForValue(parseFloat(above ? mc.high : mc.low));
          const my = Math.max(yt + 9, Math.min(yb - 9, above ? basePy - 11 : basePy + 11));
          const tw = ctx.measureText(m.code).width + 6;
          const fill = m.code === 'LV' ? '#b45309' : m.code === 'ABF' ? '#d97706' : (m.up ? '#089981' : '#f23645');
          ctx.fillStyle = fill;
          ctx.beginPath();
          if (ctx.roundRect) ctx.roundRect(mx - tw / 2, my - 6, tw, 12, 3);
          else ctx.rect(mx - tw / 2, my - 6, tw, 12);
          ctx.fill();
          ctx.fillStyle = '#ffffff';
          ctx.fillText(m.code, mx, my + 0.5);
        });
      }

      if (st.preBrk !== false && st.structure !== false && preBreakout?.swings?.length) {
        ctx.font = 'bold 7.5px JetBrains Mono';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillStyle = '#64748b';
        preBreakout.swings.forEach(sw => {
          if (markerBars.has(sw.idx)) return;
          const sx = idxToX(sw.idx);
          if (sx < xl + 10 || sx > xr - 10) return;
          const py = y.getPixelForValue(sw.price);
          const sy = Math.max(yt + 8, Math.min(yb - 8, sw.kind === 'H' ? py - 9 : py + 9));
          ctx.fillText(sw.tag, sx, sy);
        });
      }

      const yVol = chart.scales.yVolume;
      if (yVol && candles.length) {
        const xMin = Math.max(0, Math.floor(x.min ?? 0));
        const xMax = Math.min(candles.length - 1, Math.ceil(x.max ?? candles.length - 1));
        let sumV = 0, cntV = 0;
        for (let k = xMin; k <= xMax; k++) {
          const vv = parseFloat(candles[k]?.volume || 0) || 0;
          if (vv > 0) { sumV += vv; cntV++; }
        }
        const avgV = cntV > 0 ? sumV / cntV : 0;
        if (avgV > 0) {
          const ay = yVol.getPixelForValue(avgV);
          if (ay >= yt && ay <= yb) {
            ctx.strokeStyle = 'rgba(100,116,139,0.55)';
            ctx.lineWidth = 1;
            ctx.setLineDash([4, 3]);
            ctx.beginPath(); ctx.moveTo(xl, ay); ctx.lineTo(xr, ay); ctx.stroke();
            ctx.setLineDash([]);
            ctx.font = '600 8px JetBrains Mono';
            ctx.fillStyle = '#64748b';
            ctx.textAlign = 'right';
            ctx.textBaseline = 'bottom';
            ctx.fillText('AvgVol', xr - 4, ay - 2);
          }
        }
      }

      if (st.pcr !== false && !isDaily && ivMap) {
        const strikeItems = [];
        let maxSingleOi = 1;
        for (const rawKey of Object.keys(ivMap)) {
          const strikeNum = Number(rawKey);
          if (!Number.isFinite(strikeNum) || strikeNum <= 0) continue;
          const pcr = _calcStrikePcr(ivMap[rawKey]);
          if (pcr == null) continue;
          const ceOi = Number(ivMap[rawKey].ceOi || ivMap[rawKey].ce?.oi || 0);
          const peOi = Number(ivMap[rawKey].peOi || ivMap[rawKey].pe?.oi || 0);
          if (ceOi > maxSingleOi) maxSingleOi = ceOi;
          if (peOi > maxSingleOi) maxSingleOi = peOi;
          const py = y.getPixelForValue(strikeNum);
          if (py < yt + 8 || py > yb - 8) continue;
          strikeItems.push({ strike: strikeNum, pcr, ceOi, peOi, py });
        }
        if (strikeItems.length) {
          const ch = master._crosshair;
          const refPrice = (ch?.visible && ch.py >= yt && ch.py <= yb) ? y.getValueForPixel(ch.py) : lastClose;
          const hotStrike = Number.isFinite(refPrice)
            ? (_findNearestStrikeInfo(ivMap, refPrice)?.strike ?? null)
            : null;
          const maxBarLen = Math.min(68, Math.max(24, (xr - xl) * 0.13));
          const barH = 4;
          strikeItems.forEach(item => {
            const isHot = hotStrike != null && item.strike === hotStrike;
            const ceLen = Math.max(4, (item.ceOi / maxSingleOi) * maxBarLen);
            const peLen = Math.max(4, (item.peOi / maxSingleOi) * maxBarLen);

            ctx.strokeStyle = isHot ? 'rgba(37, 99, 235, 0.30)' : 'rgba(148, 163, 184, 0.14)';
            ctx.lineWidth = isHot ? 1 : 0.7;
            ctx.setLineDash([2, 5]);
            ctx.beginPath();
            ctx.moveTo(xl, item.py);
            ctx.lineTo(xr, item.py);
            ctx.stroke();
            ctx.setLineDash([]);

            // CE depth bar just above strike line (4px tall, translucent rose)
            ctx.fillStyle = isHot ? 'rgba(244, 63, 94, 0.58)' : 'rgba(244, 63, 94, 0.32)';
            ctx.fillRect(xr - ceLen, item.py - barH - 0.5, ceLen, barH);

            // PE depth bar just below strike line (4px tall, translucent emerald)
            ctx.fillStyle = isHot ? 'rgba(16, 185, 129, 0.62)' : 'rgba(16, 185, 129, 0.34)';
            ctx.fillRect(xr - peLen, item.py + 0.5, peLen, barH);
          });
        }
      }
      ctx.restore();

      const isCompactAxis = chart.width <= 540 || (typeof window !== 'undefined' && window.innerWidth <= 767);
      // Current LTP Pill on right price column (unclipped)
      if (lastClose != null && Number.isFinite(lastClose)) {
        const ltpY = y.getPixelForValue(lastClose);
        if (ltpY >= yt && ltpY <= yb) {
          ctx.save();
          const ltpText = _formatAxisPrice(lastClose, 0.5);
          ctx.font = isCompactAxis ? 'bold 8px JetBrains Mono' : 'bold 9px JetBrains Mono';
          const pillW = Math.min(Math.max((y.right - xr) - 2, ctx.measureText(ltpText).width + (isCompactAxis ? 6 : 10)), Math.max(24, chart.width - xr - 2));
          const pillH = 16;
          ctx.fillStyle = (lastOpen != null && lastClose < lastOpen) ? '#f23645' : '#089981';
          ctx.beginPath();
          if (ctx.roundRect) ctx.roundRect(xr + 2, ltpY - pillH / 2, pillW, pillH, 2);
          else ctx.rect(xr + 2, ltpY - pillH / 2, pillW, pillH);
          ctx.fill();
          ctx.fillStyle = '#ffffff';
          ctx.textAlign = 'left';
          ctx.textBaseline = 'middle';
          ctx.fillText(ltpText, xr + (isCompactAxis ? 4 : 6), ltpY);
          ctx.restore();
        }
      }

      // Phase 2: Right-Margin Level Badges beside the equal-step price column (name-only, collision-resolved)
      ctx.save();
      ctx.font = isCompactAxis ? 'bold 7.5px JetBrains Mono' : 'bold 8px JetBrains Mono';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      const LH = isCompactAxis ? 14 : 15;
      const axisX = y.right + (isCompactAxis ? 2 : 3);
      const labels = [];

      const pushBadge = (val, text, fillColor, strokeColor, pinIfOutside = false) => {
        if (val == null || !text) return;
        const rawY = y.getPixelForValue(val);
        if (rawY < yt || rawY > yb) {
          if (!pinIfOutside) return;
          const pinnedTop = rawY < yt;
          const clampedY = pinnedTop ? (yt + 8) : (yb - 8);
          labels.push({
            rawY: clampedY, y: clampedY, offscreen: true,
            text: `${pinnedTop ? '↑' : '↓'} ${text}`,
            fillColor, strokeColor, textColor: '#ffffff'
          });
          return;
        }
        labels.push({ rawY, y: rawY, offscreen: false, text, fillColor, strokeColor, textColor: '#ffffff' });
      };

      if (st.ob !== false) {
        let bullObAdded = 0, bearObAdded = 0;
        let lastBullY = -999, lastBearY = -999;
        obs.forEach(ob => {
          const isBull = ob.type === 'bull';
          const mid = (ob.top + ob.bottom) / 2;
          const py = y.getPixelForValue(mid);
          if (py < yt || py > yb) return;
          if (isBull) {
            if (bullObAdded >= 2 || Math.abs(py - lastBullY) < 18) return;
            bullObAdded++;
            lastBullY = py;
          } else {
            if (bearObAdded >= 2 || Math.abs(py - lastBearY) < 18) return;
            bearObAdded++;
            lastBearY = py;
          }
          pushBadge(
            mid,
            isBull ? '▲ OB' : '▼ OB',
            isBull ? '#089981' : '#f23645',
            isBull ? '#047857' : '#be123c'
          );
        });
      }
      if (st.preBrk !== false && preBreakout?.comp) {
        pushBadge((preBreakout.comp.hi + preBreakout.comp.lo) / 2, 'COMP', '#4f46e5', '#4338ca');
      }
      if (prevClose != null) pushBadge(prevClose, 'PC', '#d97706', '#b45309');
      if (st.pdh !== false && pdh != null) pushBadge(pdh, 'PDH', '#089981', '#047857', true);
      if (st.pdl !== false && pdl != null) pushBadge(pdl, 'PHL', '#f23645', '#be123c', true);
      if (st.cpr !== false) {
        if (tc != null) pushBadge(tc, 'TC', '#9333ea', '#7e22ce');
        if (piv != null) pushBadge(piv, 'PIV', '#0284c7', '#0369a1');
        if (bc != null) pushBadge(bc, 'BC', '#9333ea', '#7e22ce');
      }

      labels.sort((a, b) => a.y - b.y);
      for (let i = 1; i < labels.length; i++) {
        if (labels[i].y - labels[i - 1].y < LH) labels[i].y = labels[i - 1].y + LH;
      }
      for (let i = labels.length - 2; i >= 0; i--) {
        if (labels[i + 1].y - labels[i].y < LH) labels[i].y = labels[i + 1].y - LH;
      }
      // Keep badges within visible vertical bounds
      if (labels.length && labels[labels.length - 1].y > yb - 8) {
        const overflow = labels[labels.length - 1].y - (yb - 8);
        labels.forEach(lb => { lb.y -= overflow; });
      }
      if (labels.length && labels[0].y < yt + 8) {
        const underflow = (yt + 8) - labels[0].y;
        labels.forEach(lb => { lb.y += underflow; });
      }

      labels.forEach(lb => {
        if (lb.y < yt || lb.y > yb) return;
        const tw = ctx.measureText(lb.text).width + (isCompactAxis ? 4 : 6);
        const lx = Math.min(axisX, chart.width - tw - 2);
        const ly = lb.y;
        const bh = isCompactAxis ? 12 : 14;
        if (!lb.offscreen && Math.abs(ly - lb.rawY) > 2 && lx > y.right + 2) {
          ctx.strokeStyle = lb.fillColor;
          ctx.lineWidth = 0.8;
          ctx.setLineDash([2, 2]);
          ctx.beginPath();
          ctx.moveTo(y.right + 1, lb.rawY);
          ctx.lineTo(lx - 1, ly);
          ctx.stroke();
          ctx.setLineDash([]);
        }
        ctx.fillStyle = lb.fillColor;
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(lx, ly - bh / 2, tw, bh, 3); else ctx.rect(lx, ly - bh / 2, tw, bh);
        ctx.fill();
        ctx.strokeStyle = lb.strokeColor;
        ctx.lineWidth = 0.8;
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(lx + 0.5, ly - bh / 2 + 0.5, tw - 1, bh - 1, 3); else ctx.rect(lx + 0.5, ly - bh / 2 + 0.5, tw - 1, bh - 1);
        ctx.stroke();
        ctx.fillStyle = lb.textColor;
        ctx.fillText(lb.text, lx + (isCompactAxis ? 2.5 : 4), ly + 0.5);
      });

      if (st.structure !== false) {
        chochEvts.forEach(e => {
          const px = idxToX(e.idx);
          if (px < xl || px > xr) return;
          ctx.font = 'bold 8px JetBrains Mono';
          const tw = ctx.measureText('CHoCH').width + 6;
          ctx.fillStyle = 'rgba(255,145,0,0.18)';
          ctx.fillRect(px - tw / 2, yt + 2, tw, 13);
          ctx.strokeStyle = 'rgba(255,145,0,0.7)'; ctx.lineWidth = 1;
          ctx.strokeRect(px - tw / 2, yt + 2, tw, 13);
          ctx.fillStyle = 'rgba(255,145,0,0.95)';
          ctx.textAlign = 'center';
          ctx.fillText('CHoCH', px, yt + 12);
        });
        bosEvts.forEach(e => {
          const px = idxToX(e.idx);
          if (px < xl || px > xr) return;
          ctx.font = 'bold 8px JetBrains Mono';
          const tw = ctx.measureText('BOS').width + 6;
          ctx.fillStyle = 'rgba(192,132,252,0.18)';
          ctx.fillRect(px - tw / 2, yt + 17, tw, 13);
          ctx.strokeStyle = 'rgba(192,132,252,0.7)'; ctx.lineWidth = 1;
          ctx.strokeRect(px - tw / 2, yt + 17, tw, 13);
          ctx.fillStyle = 'rgba(192,132,252,0.95)';
          ctx.textAlign = 'center';
          ctx.fillText('BOS', px, yt + 27);
        });
      }

      // Selected Footprint candle highlight band (optional, used in Pre-Breakout tab)
      if (d.selectedTimestamp != null) {
        const selMs = _toMs(d.selectedTimestamp);
        if (selMs > 0) {
          const sIdx = _findNearestIdxByTs(candles, selMs);
          if (Math.abs(_toMs(candles[sIdx]?.timestamp) - selMs) < 900000) {
            const sx = idxToX(sIdx);
            const visSpan = Math.max(1, (x.max ?? candles.length) - (x.min ?? 0));
            const bandW = Math.max(4, Math.min(24, ((xr - xl) / visSpan) * 0.92));
            if (sx >= xl - bandW && sx <= xr + bandW) {
              ctx.fillStyle = 'rgba(15, 23, 42, 0.055)';
              ctx.fillRect(Math.max(xl, sx - bandW / 2), yt, bandW, yb - yt);
            }
          }
        }
      }

      if (!isDaily) {
        // Explicit Pre-Breakout Trade Plan overlay (Entry / SL / T1 / T2)
        if (st.plan !== false && d.tradePlan && Number.isFinite(d.tradePlan.entry)) {
          const tp = d.tradePlan;
          const isCE = tp.action === 'CE';
          const tCol = isCE ? '#047857' : '#dc2626';
          const sCol = isCE ? '#dc2626' : '#047857';
          const startX = Math.max(xl, idxToX(Math.max(0, candles.length - 18)));
          [
            { label: 'T2', value: tp.t2, color: tCol, dash: [6, 4] },
            { label: 'T1', value: tp.t1, color: tCol, dash: [6, 4] },
            { label: 'Entry', value: tp.entry, color: '#0f172a', dash: [4, 3] },
            { label: 'SL', value: tp.sl, color: sCol, dash: [4, 3] }
          ].forEach(lv => {
            if (lv.value == null || !Number.isFinite(lv.value)) return;
            const py = y.getPixelForValue(lv.value);
            if (py < yt || py > yb) return;
            ctx.strokeStyle = lv.color;
            ctx.lineWidth = lv.label === 'Entry' ? 1.6 : 1.3;
            ctx.setLineDash(lv.dash);
            ctx.beginPath(); ctx.moveTo(startX, py); ctx.lineTo(xr, py); ctx.stroke();
            ctx.setLineDash([]);
            const txt = `${lv.label} ${Ind.fmtPrice(lv.value)}`;
            ctx.font = 'bold 9px JetBrains Mono';
            const tw = ctx.measureText(txt).width + 10;
            ctx.fillStyle = 'rgba(255, 255, 255, 0.96)';
            ctx.fillRect(xr - tw - 4, py - 8, tw, 16);
            ctx.strokeStyle = lv.color;
            ctx.lineWidth = 1.1;
            ctx.strokeRect(xr - tw - 4, py - 8, tw, 16);
            ctx.fillStyle = lv.color;
            ctx.textAlign = 'left';
            ctx.textBaseline = 'middle';
            ctx.fillText(txt, xr - tw + 1, py + 0.5);
          });
        }

        const activeTrade = Ind.latestOpenOptionTrade(optSignals);
        if (activeTrade?.risk) {
          const tradeColor = activeTrade.type.includes('ce') ? '#2ecc40' : '#ff4136';
          [
            { key: 'entry', label: `${activeTrade.label} ENTRY`, value: activeTrade.risk.entry, color: tradeColor, dash: [] },
            { key: 'target1', label: 'T1 BOOK 50%', value: activeTrade.risk.target1, color: '#00d4ff', dash: [5, 3] },
            { key: 'target2', label: 'T2 FINAL', value: activeTrade.risk.target2, color: tradeColor, dash: [7, 3] },
            { key: 'stop', label: 'SL', value: activeTrade.risk.stop, color: '#ff3d57', dash: [2, 3] }
          ].forEach(lv => {
            if (!Number.isFinite(lv.value)) return;
            const py = y.getPixelForValue(lv.value);
            if (py < yt || py > yb) return;
            ctx.strokeStyle = lv.color;
            ctx.lineWidth = lv.key === 'entry' ? 2 : 1.4;
            ctx.setLineDash(lv.dash);
            ctx.beginPath(); ctx.moveTo(xl, py); ctx.lineTo(xr, py); ctx.stroke();
            ctx.setLineDash([]);
            const txt = `${lv.label} ${Ind.fmtPrice(lv.value)}`;
            ctx.font = 'bold 9px JetBrains Mono';
            const tw = ctx.measureText(txt).width + 8;
            ctx.fillStyle = '#ffffff';
            ctx.fillRect(xr - tw - 4, py - 8, tw, 16);
            ctx.strokeStyle = lv.color;
            ctx.strokeRect(xr - tw - 4.5, py - 8.5, tw + 1, 17);
            ctx.fillStyle = lv.color;
            ctx.textAlign = 'left';
            ctx.fillText(txt, xr - tw, py + 3);
          });
        }

        optSignals.forEach(e => {
          if (e.type && e.type.includes('wall')) return;
          const px = idxToX(e.idx);
          if (px < xl || px > xr) return;
          const py = y.getPixelForValue(e.price);
          if (py < yt || py > yb) return;
          const isEntry = e.type.includes('entry');
          const isSweep = e.type.includes('sweep');
          const isCE = e.type.includes('ce') || e.type === 'bull_sweep';
          const fontSize = isEntry ? 10 : 9;
          const bg = isSweep
            ? 'rgba(120,120,120,0.2)'
            : isCE
              ? (isEntry ? 'rgba(46,204,64,0.3)' : 'rgba(255,133,27,0.3)')
              : (isEntry ? 'rgba(255,65,54,0.3)' : 'rgba(255,133,27,0.3)');
          const border = isSweep ? '#8a92a2' : (isEntry ? (isCE ? '#2ecc40' : '#ff4136') : '#ff9100');

          const isUpperSpace = py >= yt + (yb - yt) / 2;
          const lines = e.risk && isEntry
            ? [`${e.label} @${Ind.fmtPrice(e.risk.entry)}`, `T1 ${Ind.fmtPrice(e.risk.target1)} T2 ${Ind.fmtPrice(e.risk.target2)} SL ${Ind.fmtPrice(e.risk.stop)}`]
            : [e.label];
          ctx.font = `bold ${fontSize}px JetBrains Mono`;
          const tw = Math.max(...lines.map(l => ctx.measureText(l).width)) + 8;
          const th = lines.length > 1 ? 28 : 16;
          let boxY = isUpperSpace ? py - 85 : py + 85;
          if (isUpperSpace && boxY - th / 2 < yt + 28) boxY = yt + 28 + th / 2;
          if (!isUpperSpace && boxY + th / 2 > yb - 8) boxY = yb - 8 - th / 2;

          ctx.beginPath(); ctx.arc(px, py, 3.5, 0, 2 * Math.PI);
          ctx.fillStyle = border; ctx.fill();
          ctx.beginPath();
          ctx.moveTo(px, isUpperSpace ? py - 3.5 : py + 3.5);
          ctx.lineTo(px, isUpperSpace ? boxY + th / 2 : boxY - th / 2);
          ctx.strokeStyle = border; ctx.lineWidth = 1.2; ctx.stroke();

          ctx.fillStyle = bg; ctx.strokeStyle = border; ctx.lineWidth = isEntry ? 1.5 : 1;
          ctx.beginPath();
          if (ctx.roundRect) ctx.roundRect(px - tw / 2, boxY - th / 2, tw, th, 4);
          else ctx.rect(px - tw / 2, boxY - th / 2, tw, th);
          ctx.fill(); ctx.stroke();

          ctx.fillStyle = '#131722';
          ctx.textAlign = 'center';
          ctx.textBaseline = 'middle';
          lines.forEach((line, li) => {
            ctx.fillText(line, px, lines.length > 1 ? (boxY - 6 + li * 12) : boxY);
          });
        });
      }

      ctx.restore();
    }
  };

  class ApexMasterChart {
    constructor(opts) {
      ensurePluginsRegistered();
      this.canvas = typeof opts.canvas === 'string' ? document.getElementById(opts.canvas) : opts.canvas;
      this.oscillatorCanvas = typeof opts.oscillatorCanvas === 'string'
        ? document.getElementById(opts.oscillatorCanvas)
        : (opts.oscillatorCanvas || null);
      this.macdCanvas = typeof opts.macdCanvas === 'string'
        ? document.getElementById(opts.macdCanvas)
        : (opts.macdCanvas || null);
      this.symbol = opts.symbol || 'NIFTY50';
      this.tf = opts.tf || 5;
      this.indicatorSettings = opts.indicatorSettings || {};
      this.drawingsBySymbol = opts.drawingsBySymbol || {};
      this.activeTool = 'cursor';
      this.ivMap = opts.ivMap || null;

      this.onLegendUpdate = opts.onLegendUpdate || null;
      this.onOscillatorUpdate = opts.onOscillatorUpdate || null;
      this.onDeltaPaneToggle = opts.onDeltaPaneToggle || null;
      this.onMacdUpdate = opts.onMacdUpdate || null;
      this.onMacdPaneToggle = opts.onMacdPaneToggle || null;
      this.onDrawingsChange = opts.onDrawingsChange || null;
      this.onAutoToolReset = opts.onAutoToolReset || null;
      this.onCandleClick = opts.onCandleClick || null;
      this.enableDeltaPane = !!opts.enableDeltaPane;
      this.canvasBg = opts.canvasBg || '#ffffff';
      this.gridColor = opts.gridColor || 'rgba(15, 23, 42, 0.055)';
      this.tickColor = opts.tickColor || '#475569';
      this._deltaPaneVisible = false;
      this._deltaData = [];
      this._macdPaneVisible = false;
      this._macdData = [];

      this.indexMin = -0.6;
      this.indexMax = 76.5;
      this._lastViewKey = '';
      this._crosshair = { visible: false, px: 0, py: 0 };
      this._overlay = {};
      this._seriesCache = {
        ema9: [], ema21: [], vwap: [], bb: null,
        prevEma9: null, prevEma21: null, vwapPrevSumPV: 0, vwapPrevSumV: 0, vwapDayKey: ''
      };
      this._voData = [];
      this._vwData = [];
      this._rcDrag = false;
      this._rcStartX = 0;
      this._rcStartMin = 0;
      this._rcStartMax = 0;
      this._touchPinchDist = 0;
      this._touchPinchMin = 0;
      this._touchPinchMax = 0;
      this._panRafPending = false;
      this._isDrawing = false;
      this._activeDrawing = null;
      this._rafPending = false;
      this._chRafPending = false;
      this._touchCrosshairDrag = false;
      this._longPressTimer = null;
      this._tStartX = 0;
      this._tStartY = 0;
      this._tStartTs = 0;
      this._tMoved = false;
      this._userZoomed = false;
      this._pinchZooming = false;
      this._listeners = [];

      this._initCharts();
      this._bindInteractions();
    }

    getDrawings() {
      return this.drawingsBySymbol[this.symbol] || [];
    }

    _defaultVisibleCount() {
      if (this.tf === 'day') return 60;
      if (this.tf === 15) return 50;
      if (this.tf === 1) return 90;
      return 75;
    }

    _formatXTick(val) {
      if (!Number.isInteger(val)) return null;
      const candles = this._overlay?.candles || [];
      const c = candles[val];
      if (!c) return null;
      const ms = _toMs(c.timestamp);
      if (!ms) return null;
      const dt = new Date(ms);
      if (this.tf === 'day') {
        return dt.toLocaleDateString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short' });
      }
      const timeStr = dt.toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', hour12: false });
      const prev = candles[val - 1];
      if (val === 0 || (prev && Ind.toIstDateKey(ms) !== Ind.toIstDateKey(prev.timestamp))) {
        const dayStr = dt.toLocaleDateString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short' });
        return `${dayStr} ${timeStr}`;
      }
      return timeStr;
    }

    _clampViewportX() {
      if (!this.chart?.scales?.x) return;
      const minBound = this.indexMin;
      const maxBound = this.indexMax;
      let curMin = this.chart.options.scales.x.min ?? minBound;
      let curMax = this.chart.options.scales.x.max ?? maxBound;
      let span = curMax - curMin;
      const totalSpan = maxBound - minBound;
      if (span < 10) span = Math.min(10, totalSpan);
      if (span > totalSpan) span = totalSpan;
      if (curMin < minBound) { curMin = minBound; curMax = curMin + span; }
      if (curMax > maxBound) { curMax = maxBound; curMin = Math.max(minBound, curMax - span); }
      this.chart.options.scales.x.min = curMin;
      this.chart.options.scales.x.max = curMax;
    }

    _clampAndFitViewport() {
      if (!this.chart?.scales?.x) return;
      this._clampViewportX();
      this._fitYToVisibleRange();
    }

    _fitYToVisibleRange() {
      if (!this.chart || !this._overlay?.candles?.length) return;
      const candles = this._overlay.candles;
      const total = candles.length;
      const xMin = this.chart.options.scales.x.min ?? 0;
      const xMax = this.chart.options.scales.x.max ?? (total - 1);
      const startIdx = Math.max(0, Math.floor(xMin));
      const endIdx = Math.min(total - 1, Math.ceil(xMax));

      let yMin = Infinity, yMax = -Infinity, visMaxVol = 0;
      for (let i = startIdx; i <= endIdx; i++) {
        const h = parseFloat(candles[i].high);
        const l = parseFloat(candles[i].low);
        const v = parseFloat(candles[i].volume || 0) || 0;
        if (!isNaN(h) && h > yMax) yMax = h;
        if (!isNaN(l) && l < yMin) yMin = l;
        if (v > visMaxVol) visMaxVol = v;
      }
      if (this.chart.options.scales.yVolume) {
        this.chart.options.scales.yVolume.max = visMaxVol > 0 ? visMaxVol * 4.5 : 100;
      }

      const st = this.indicatorSettings || {};
      const bb = this._seriesCache.bb;
      if (st.bb && bb) {
        for (let i = startIdx; i <= endIdx; i++) {
          const u = parseFloat(bb.upper?.[i]);
          const l = parseFloat(bb.lower?.[i]);
          if (!isNaN(u) && u > yMax) yMax = u;
          if (!isNaN(l) && l < yMin) yMin = l;
        }
      }

      // Include nearby session levels (PDH/PHL/PC/CPR) when viewing the latest intraday session
      // without letting distant outlier levels squash the candles.
      if (yMin !== Infinity && yMax !== -Infinity) {
        const viewingLatest = endIdx >= total - 3;
        if (this.tf !== 'day' && viewingLatest) {
          const d = this._overlay;
          const baseMin = yMin;
          const baseMax = yMax;
          const candleSpan = Math.max(baseMax - baseMin, 1);
          const maxExpand = candleSpan * 0.35;
          const includeIfNear = (v) => {
            if (v != null && Number.isFinite(v) && v >= baseMin - maxExpand && v <= baseMax + maxExpand) {
              if (v < yMin) yMin = v;
              if (v > yMax) yMax = v;
            }
          };
          includeIfNear(d.prevClose);
          if (st.pdh !== false) includeIfNear(d.pdh);
          if (st.pdl !== false) includeIfNear(d.pdl);
          if (st.cpr !== false) {
            includeIfNear(d.tc);
            includeIfNear(d.piv);
            includeIfNear(d.bc);
          }
        }
        const rawRange = Math.max(yMax - yMin, 0.05);
        let step = _computeNiceStep(yMin, yMax, 8);
        const pad = Math.max(rawRange * 0.04, step * 0.15);
        let snappedMin = Number((Math.floor((yMin - pad) / step) * step).toFixed(6));
        let snappedMax = Number((Math.ceil((yMax + pad) / step) * step).toFixed(6));
        if ((snappedMax - snappedMin) / step > 13) {
          step = _computeNiceStep(snappedMin, snappedMax, 7);
          snappedMin = Number((Math.floor((yMin - pad) / step) * step).toFixed(6));
          snappedMax = Number((Math.ceil((yMax + pad) / step) * step).toFixed(6));
        }
        this.chart.options.scales.y.min = snappedMin;
        this.chart.options.scales.y.max = snappedMax;
        this.chart.options.scales.y.ticks.stepSize = step;
      } else {
        delete this.chart.options.scales.y.min;
        delete this.chart.options.scales.y.max;
        delete this.chart.options.scales.y.ticks.stepSize;
      }
    }

    _syncOscillatorViewport() {
      if (!this.chart) return;
      if (this._macdPaneVisible) this._drawMacdPane();
      if (this._deltaPaneVisible) this._drawDeltaPane();
    }

    _drawMacdPane() {
      const cvs = this.macdCanvas;
      const main = this.chart;
      if (!cvs || !main || !this._macdPaneVisible) return;
      const xScale = main.scales?.x;
      const area = main.chartArea;
      if (!xScale || !area) return;

      const parent = cvs.parentElement;
      const w = cvs.clientWidth || parent?.clientWidth || main.width || 0;
      const h = cvs.clientHeight || parent?.clientHeight || 88;
      if (w <= 10 || h <= 10) return;

      const dpr = root.devicePixelRatio || 1;
      const targetW = Math.round(w * dpr);
      const targetH = Math.round(h * dpr);
      if (cvs.width !== targetW || cvs.height !== targetH) {
        cvs.width = targetW;
        cvs.height = targetH;
      }

      const ctx = cvs.getContext('2d');
      if (!ctx) return;
      ctx.save();
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      ctx.fillStyle = this.canvasBg;
      ctx.fillRect(0, 0, w, h);

      const xl = area.left ?? xScale.left;
      const xr = area.right ?? xScale.right;
      const padTop = 16;
      const padBot = 7;
      const plotH = Math.max(24, h - padTop - padBot);

      // Subtle vertical grid lines matching main chart X ticks
      ctx.strokeStyle = this.gridColor;
      ctx.lineWidth = 1;
      (xScale.ticks || []).forEach(tk => {
        const gx = xScale.getPixelForValue(tk.value);
        if (gx >= xl && gx <= xr) {
          ctx.beginPath(); ctx.moveTo(gx, 0); ctx.lineTo(gx, h); ctx.stroke();
        }
      });

      const data = this._macdData || [];
      const visStart = Math.max(0, Math.floor(xScale.min ?? 0));
      const visEnd = Math.min(data.length - 1, Math.ceil(xScale.max ?? data.length - 1));
      let minV = 0;
      let maxV = 0;
      let lastPt = null;
      for (let i = visStart; i <= visEnd; i++) {
        const pt = data[i];
        if (!pt) continue;
        if (pt.macd != null && Number.isFinite(pt.macd)) {
          if (pt.macd < minV) minV = pt.macd;
          if (pt.macd > maxV) maxV = pt.macd;
        }
        if (pt.sig != null && Number.isFinite(pt.sig)) {
          if (pt.sig < minV) minV = pt.sig;
          if (pt.sig > maxV) maxV = pt.sig;
        }
        if (pt.hist != null && Number.isFinite(pt.hist)) {
          if (pt.hist < minV) minV = pt.hist;
          if (pt.hist > maxV) maxV = pt.hist;
        }
        if (pt.macd != null || pt.sig != null || pt.hist != null) lastPt = pt;
      }

      if (maxV - minV < 0.02) {
        maxV = Math.max(0.01, maxV);
        minV = Math.min(-0.01, minV);
      }
      const padV = (maxV - minV) * 0.08;
      const effMax = maxV + padV;
      const effMin = minV - padV;
      const spanV = Math.max(1e-4, effMax - effMin);
      const valToY = (v) => padTop + ((effMax - v) / spanV) * plotH;
      const zeroY = valToY(0);

      // Zero baseline across plot width
      ctx.strokeStyle = 'rgba(100, 116, 139, 0.45)';
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(xl, zeroY); ctx.lineTo(xr, zeroY); ctx.stroke();

      ctx.save();
      ctx.beginPath(); ctx.rect(xl, 0, Math.max(1, xr - xl), h); ctx.clip();

      const visSpan = Math.max(1, (xScale.max ?? visEnd) - (xScale.min ?? visStart));
      const stepPx = Math.max(2, (xr - xl) / visSpan);
      const barW = Math.max(2.5, Math.min(20, stepPx * 0.66));

      // 4-tone momentum histogram bars
      for (let i = visStart; i <= visEnd; i++) {
        const pt = data[i];
        if (!pt || pt.hist == null || !Number.isFinite(pt.hist)) continue;
        const prevHist = i > 0 && data[i - 1]?.hist != null ? data[i - 1].hist : 0;
        const px = xScale.getPixelForValue(i);
        const yVal = valToY(pt.hist);
        const topY = Math.min(zeroY, yVal);
        const bh = Math.max(1.2, Math.abs(yVal - zeroY));
        if (pt.hist >= 0) {
          ctx.fillStyle = pt.hist >= prevHist ? 'rgba(8, 153, 129, 0.82)' : 'rgba(16, 185, 129, 0.40)';
        } else {
          ctx.fillStyle = pt.hist <= prevHist ? 'rgba(242, 54, 69, 0.82)' : 'rgba(244, 63, 94, 0.40)';
        }
        ctx.fillRect(px - barW / 2, topY, barW, bh);
      }

      // Signal(9) orange line
      ctx.strokeStyle = '#ea580c';
      ctx.lineWidth = 1.5;
      ctx.lineJoin = 'round';
      ctx.beginPath();
      let sigStarted = false;
      for (let i = visStart; i <= visEnd; i++) {
        const pt = data[i];
        if (!pt || pt.sig == null || !Number.isFinite(pt.sig)) continue;
        const px = xScale.getPixelForValue(i);
        const py = valToY(pt.sig);
        if (!sigStarted) { ctx.moveTo(px, py); sigStarted = true; }
        else ctx.lineTo(px, py);
      }
      if (sigStarted) ctx.stroke();

      // MACD(12,26) blue line
      ctx.strokeStyle = '#1d4ed8';
      ctx.lineWidth = 1.8;
      ctx.lineJoin = 'round';
      ctx.beginPath();
      let macdStarted = false;
      for (let i = visStart; i <= visEnd; i++) {
        const pt = data[i];
        if (!pt || pt.macd == null || !Number.isFinite(pt.macd)) continue;
        const px = xScale.getPixelForValue(i);
        const py = valToY(pt.macd);
        if (!macdStarted) { ctx.moveTo(px, py); macdStarted = true; }
        else ctx.lineTo(px, py);
      }
      if (macdStarted) ctx.stroke();

      // Synced vertical crosshair
      if (this._crosshair?.visible && this._crosshair.px >= xl && this._crosshair.px <= xr) {
        ctx.strokeStyle = 'rgba(15, 23, 42, 0.32)';
        ctx.lineWidth = 1;
        ctx.setLineDash([4, 4]);
        ctx.beginPath(); ctx.moveTo(this._crosshair.px, 0); ctx.lineTo(this._crosshair.px, h); ctx.stroke();
        ctx.setLineDash([]);
      }
      ctx.restore();

      // Right-margin axis captions & live values
      const rx = xr + 5;
      const fmtM = v => (v == null || !Number.isFinite(v)) ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(2)}`;
      ctx.font = '600 8.5px JetBrains Mono';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.fillStyle = '#64748b';
      ctx.fillText('MACD 12,26,9', rx, 9);
      if (lastPt) {
        ctx.font = 'bold 8.5px JetBrains Mono';
        ctx.fillStyle = '#1d4ed8';
        ctx.fillText(`M ${fmtM(lastPt.macd)}`, rx, padTop + 8);
        ctx.fillStyle = '#ea580c';
        ctx.fillText(`S ${fmtM(lastPt.sig)}`, rx, padTop + 21);
        if (lastPt.hist != null) {
          ctx.fillStyle = lastPt.hist >= 0 ? '#047857' : '#dc2626';
          ctx.fillText(`H ${fmtM(lastPt.hist)}`, rx, Math.min(h - 8, padTop + 34));
        }
      }

      if (this.macdChart) {
        this.macdChart.scales = { x: xScale };
        this.macdChart.chartArea = { left: xl, right: xr, top: 0, bottom: h };
      }
      ctx.restore();
    }

    _drawDeltaPane() {
      const cvs = this.oscillatorCanvas;
      const main = this.chart;
      if (!cvs || !main || !this._deltaPaneVisible) return;
      const xScale = main.scales?.x;
      const area = main.chartArea;
      if (!xScale || !area) return;

      const parent = cvs.parentElement;
      const w = cvs.clientWidth || parent?.clientWidth || main.width || 0;
      const h = cvs.clientHeight || parent?.clientHeight || 136;
      if (w <= 10 || h <= 10) return;

      const dpr = root.devicePixelRatio || 1;
      const targetW = Math.round(w * dpr);
      const targetH = Math.round(h * dpr);
      if (cvs.width !== targetW || cvs.height !== targetH) {
        cvs.width = targetW;
        cvs.height = targetH;
      }

      const ctx = cvs.getContext('2d');
      if (!ctx) return;
      ctx.save();
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      ctx.fillStyle = this.canvasBg;
      ctx.fillRect(0, 0, w, h);

      const xl = area.left ?? xScale.left;
      const xr = area.right ?? xScale.right;
      const padTop = 18;
      const padBot = 8;
      const plotH = Math.max(28, h - padTop - padBot);
      const zeroY = padTop + plotH / 2;
      const halfH = Math.max(12, plotH / 2 - 2);

      // Subtle vertical grid lines matching main chart X ticks
      ctx.strokeStyle = this.gridColor;
      ctx.lineWidth = 1;
      (xScale.ticks || []).forEach(tk => {
        const gx = xScale.getPixelForValue(tk.value);
        if (gx >= xl && gx <= xr) {
          ctx.beginPath(); ctx.moveTo(gx, 0); ctx.lineTo(gx, h); ctx.stroke();
        }
      });

      // Zero baseline across plot width for per-bar Delta histogram
      ctx.strokeStyle = 'rgba(100,116,139,0.45)';
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(xl, zeroY); ctx.lineTo(xr, zeroY); ctx.stroke();

      const data = this._deltaData || [];
      const visStart = Math.max(0, Math.floor(xScale.min ?? 0));
      const visEnd = Math.min(data.length - 1, Math.ceil(xScale.max ?? data.length - 1));
      let maxD = 10;
      const absDeltas = [];
      let minCum = Infinity;
      let maxCum = -Infinity;
      let lastCumVal = null;
      let visDeltaCount = 0;
      for (let i = visStart; i <= visEnd; i++) {
        const pt = data[i];
        if (!pt) continue;
        if (pt.d != null) {
          visDeltaCount++;
          const ad = Math.abs(pt.d);
          if (ad > maxD) maxD = ad;
          if (ad > 0) absDeltas.push(ad);
        }
        if (pt.cum != null && Number.isFinite(pt.cum)) {
          if (pt.cum < minCum) minCum = pt.cum;
          if (pt.cum > maxCum) maxCum = pt.cum;
          lastCumVal = pt.cum;
        }
      }

      if (visDeltaCount === 0) {
        if (this._crosshair?.visible && this._crosshair.px >= xl && this._crosshair.px <= xr) {
          ctx.strokeStyle = 'rgba(15, 23, 42, 0.32)';
          ctx.lineWidth = 1;
          ctx.setLineDash([4, 4]);
          ctx.beginPath(); ctx.moveTo(this._crosshair.px, 0); ctx.lineTo(this._crosshair.px, h); ctx.stroke();
          ctx.setLineDash([]);
        }
        const msg = this._hasDeltaData
          ? 'No recorded order flow in visible range'
          : 'Cum. Δ placeholder — no recorded order flow data for this session';
        ctx.font = '600 10px JetBrains Mono';
        const tw = ctx.measureText(msg).width;
        const bw = Math.min(Math.max(120, xr - xl - 16), tw + 18);
        const bh = 22;
        const bx = (xl + xr - bw) / 2;
        const by = zeroY - bh / 2;
        ctx.fillStyle = '#f8fafc';
        ctx.strokeStyle = '#e2e8f0';
        ctx.lineWidth = 1;
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(bx, by, bw, bh, 4);
        else ctx.rect(bx, by, bw, bh);
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = '#64748b';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(msg, (xl + xr) / 2, zeroY, bw - 10);

        const rx = xr + 5;
        ctx.font = '600 8.5px JetBrains Mono';
        ctx.textAlign = 'left';
        ctx.textBaseline = 'middle';
        ctx.fillStyle = '#64748b';
        ctx.fillText('Delta', rx, 9);
        ctx.fillStyle = '#94a3b8';
        ctx.fillText('—', rx, zeroY);
        if (this.oscillatorChart) {
          this.oscillatorChart.scales = { x: xScale };
          this.oscillatorChart.chartArea = { left: xl, right: xr, top: 0, bottom: h };
        }
        ctx.restore();
        return;
      }

      // Soft outlier clamp so a single opening/noon spike doesn't flatten normal Delta bars
      let scaleD = maxD;
      if (absDeltas.length >= 8) {
        absDeltas.sort((a, b) => a - b);
        const p92 = absDeltas[Math.min(absDeltas.length - 1, Math.floor(absDeltas.length * 0.92))];
        if (p92 > 0 && maxD > p92 * 2.4) {
          scaleD = Math.max(10, p92 * 1.45, maxD * 0.45);
        }
      }

      // Full-pane vertical range for Cumulative Delta curve (~85% of pane height)
      const cumTop = padTop + 4;
      const cumBot = h - padBot - 4;
      const cumAvailH = Math.max(20, cumBot - cumTop);
      let effMinCum = Number.isFinite(minCum) ? minCum : -10;
      let effMaxCum = Number.isFinite(maxCum) ? maxCum : 10;
      if (effMaxCum - effMinCum < 20) {
        const mid = (effMaxCum + effMinCum) / 2;
        effMinCum = mid - 10;
        effMaxCum = mid + 10;
      }
      const effSpanCum = Math.max(1, effMaxCum - effMinCum);
      const cumToY = (v) => cumBot - ((v - effMinCum) / effSpanCum) * cumAvailH;

      // Clipped Delta bars + Cum. delta shaded curve
      ctx.save();
      ctx.beginPath(); ctx.rect(xl, 0, Math.max(1, xr - xl), h); ctx.clip();

      // Derive bar width directly from visible X-axis span (avoids off-screen getPixelForValue clamping)
      const visSpan = Math.max(1, (xScale.max ?? visEnd) - (xScale.min ?? visStart));
      const stepPx = Math.max(2, (xr - xl) / visSpan);
      const barW = Math.max(2.5, Math.min(20, stepPx * 0.68));

      for (let i = visStart; i <= visEnd; i++) {
        const pt = data[i];
        if (!pt || pt.d == null) continue;
        const px = xScale.getPixelForValue(i);
        const rawRatio = Math.abs(pt.d) / scaleD;
        const clamped = rawRatio > 1;
        const bh = Math.min(halfH, rawRatio * halfH);
        const isPos = pt.d >= 0;
        const topY = isPos ? zeroY - bh : zeroY;
        ctx.fillStyle = isPos ? 'rgba(8, 153, 129, 0.78)' : 'rgba(242, 54, 69, 0.78)';
        ctx.fillRect(px - barW / 2, topY, barW, Math.max(1.5, bh));
        if (clamped) {
          ctx.fillStyle = isPos ? '#047857' : '#b91c1c';
          ctx.fillRect(px - barW / 2, isPos ? topY : (topY + bh - 2), barW, 2);
        }
      }

      const cumPoints = [];
      for (let i = visStart; i <= visEnd; i++) {
        const pt = data[i];
        if (!pt || pt.cum == null || !Number.isFinite(pt.cum)) continue;
        cumPoints.push({ x: xScale.getPixelForValue(i), y: cumToY(pt.cum) });
      }

      let lastCumY = zeroY;
      if (cumPoints.length >= 2) {
        const firstPt = cumPoints[0];
        const lastPt = cumPoints[cumPoints.length - 1];
        lastCumY = lastPt.y;

        // Subtle translucent gradient fill beneath Cum. delta curve for clear visual depth
        const grad = ctx.createLinearGradient(0, cumTop, 0, cumBot);
        grad.addColorStop(0, 'rgba(30, 58, 138, 0.11)');
        grad.addColorStop(1, 'rgba(30, 58, 138, 0.01)');
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.moveTo(firstPt.x, cumBot);
        cumPoints.forEach(p => ctx.lineTo(p.x, p.y));
        ctx.lineTo(lastPt.x, cumBot);
        ctx.closePath();
        ctx.fill();

        // Crisp 2.2px Cumulative Delta curve
        ctx.strokeStyle = '#0f172a';
        ctx.lineWidth = 2.2;
        ctx.lineJoin = 'round';
        ctx.lineCap = 'round';
        ctx.beginPath();
        cumPoints.forEach((p, idx) => {
          if (idx === 0) ctx.moveTo(p.x, p.y);
          else ctx.lineTo(p.x, p.y);
        });
        ctx.stroke();

        // Live endpoint dot on latest Cum. delta point
        ctx.fillStyle = '#1e3a8a';
        ctx.beginPath();
        ctx.arc(lastPt.x, lastPt.y, 2.8, 0, Math.PI * 2);
        ctx.fill();
      } else if (cumPoints.length === 1) {
        lastCumY = cumPoints[0].y;
        ctx.fillStyle = '#0f172a';
        ctx.beginPath();
        ctx.arc(cumPoints[0].x, cumPoints[0].y, 2.8, 0, Math.PI * 2);
        ctx.fill();
      }

      if (this._crosshair?.visible && this._crosshair.px >= xl && this._crosshair.px <= xr) {
        ctx.strokeStyle = 'rgba(15, 23, 42, 0.32)';
        ctx.lineWidth = 1;
        ctx.setLineDash([4, 4]);
        ctx.beginPath(); ctx.moveTo(this._crosshair.px, 0); ctx.lineTo(this._crosshair.px, h); ctx.stroke();
        ctx.setLineDash([]);
      }
      ctx.restore();

      // Right-margin axis captions + live Cum. delta pill badge
      const rx = xr + 5;
      const fmtK = v => {
        const av = Math.abs(v);
        if (av >= 1e6) return `${(av / 1e6).toFixed(2)}M`;
        if (av >= 1000) return `${(av / 1000).toFixed(1)}K`;
        return `${Math.round(av)}`;
      };
      ctx.font = '600 8.5px JetBrains Mono';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.fillStyle = '#64748b';
      ctx.fillText('Delta (est.)', rx, 9);
      ctx.fillStyle = '#047857';
      ctx.fillText(`+${fmtK(scaleD)}`, rx, padTop + 4);
      ctx.fillStyle = '#dc2626';
      ctx.fillText(`-${fmtK(scaleD)}`, rx, h - padBot - 3);

      if (cumPoints.length >= 1 && lastCumVal != null) {
        const sign = lastCumVal > 0 ? '+' : lastCumVal < 0 ? '-' : '';
        const badgeTxt = `Cum ${sign}${fmtK(lastCumVal)}`;
        ctx.font = 'bold 8.5px JetBrains Mono';
        const pillH = 15;
        const maxPillW = Math.max(44, w - rx - 2);
        const pillW = Math.min(maxPillW, ctx.measureText(badgeTxt).width + 8);
        const pillY = Math.max(padTop + 14, Math.min(h - padBot - 14, lastCumY));
        ctx.fillStyle = '#0f172a';
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(rx - 1, pillY - pillH / 2, pillW, pillH, 3);
        else ctx.rect(rx - 1, pillY - pillH / 2, pillW, pillH);
        ctx.fill();
        ctx.fillStyle = '#ffffff';
        ctx.fillText(badgeTxt, rx + 3, pillY + 0.5);
      }

      if (this.oscillatorChart) {
        this.oscillatorChart.scales = { x: xScale };
        this.oscillatorChart.chartArea = { left: xl, right: xr, top: 0, bottom: h };
      }
      ctx.restore();
    }

    _isNarrowMobile() {
      const w = this.canvas?.clientWidth || this.canvas?.parentElement?.clientWidth || (typeof window !== 'undefined' ? window.innerWidth : 1024);
      return (typeof window !== 'undefined' && window.innerWidth <= 767) || (w > 0 && w <= 540);
    }

    _applyResponsiveChartLayout() {
      if (!this.chart?.options) return false;
      const narrow = this._isNarrowMobile();
      const targetPadR = narrow ? 26 : 36;
      const targetPadL = narrow ? 2 : 4;
      const targetTickPad = narrow ? 2 : 4;
      const targetTickSize = narrow ? 8 : 9;
      let changed = false;
      const pad = this.chart.options.layout?.padding;
      if (pad && (pad.right !== targetPadR || pad.left !== targetPadL)) {
        pad.right = targetPadR;
        pad.left = targetPadL;
        changed = true;
      }
      const yTicks = this.chart.options.scales?.y?.ticks;
      if (yTicks && (yTicks.padding !== targetTickPad || yTicks.font?.size !== targetTickSize)) {
        yTicks.padding = targetTickPad;
        if (yTicks.font) yTicks.font.size = targetTickSize;
        changed = true;
      }
      return changed;
    }

    _initCharts() {
      const self = this;
      const ctx = this.canvas.getContext('2d');
      const initNarrow = this._isNarrowMobile();
      this.chart = new root.Chart(ctx, {
        type: 'candlestick',
        data: { datasets: [] },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          onResize: () => {
            if (self._applyResponsiveChartLayout()) {
              self.chart.update('none');
            }
            self._syncOscillatorViewport();
            if (typeof requestAnimationFrame === 'function') {
              requestAnimationFrame(() => {
                if (!self.chart) return;
                if (self._crosshair?.visible) self._emitLegendAtPixel(self._crosshair.px);
                else self.emitLatestLegend();
              });
            }
          },
          layout: { padding: { left: initNarrow ? 2 : 4, right: initNarrow ? 26 : 36, top: 6, bottom: 4 } },
          interaction: { mode: 'index', intersect: false },
          plugins: {
            legend: { display: false },
            tooltip: { enabled: false },
            zoom: {
              pan: {
                enabled: false, // Handled directly via _bindInteractions for crisp left/right drag
                mode: 'x'
              },
              zoom: {
                wheel: { enabled: true, speed: 0.08 },
                pinch: { enabled: false }, // Handled directly for 2-finger pinch + 1-finger pan
                mode: 'x',
                onZoom: ({ chart }) => {
                  self._userZoomed = true;
                  self.chart.options.scales.x.min = chart.scales.x.min;
                  self.chart.options.scales.x.max = chart.scales.x.max;
                  self._clampViewportX();
                  self._syncOscillatorViewport();
                },
                onZoomComplete: ({ chart }) => {
                  self._userZoomed = true;
                  self.chart.options.scales.x.min = chart.scales.x.min;
                  self.chart.options.scales.x.max = chart.scales.x.max;
                  self._clampViewportX();
                  self.chart.update('none');
                  self._syncOscillatorViewport();
                  if (self._crosshair?.visible) self._emitLegendAtPixel(self._crosshair.px);
                  else self.emitLatestLegend();
                }
              }
            }
          },
          scales: {
            x: {
              type: 'linear',
              bounds: 'ticks',
              grid: { color: self.gridColor, drawBorder: true, drawTicks: false, borderColor: 'rgba(15, 23, 42, 0.10)' },
              ticks: {
                autoSkip: true,
                maxTicksLimit: 12,
                color: self.tickColor,
                font: { family: 'JetBrains Mono', size: 9, weight: '500' },
                padding: 6,
                maxRotation: 0,
                minRotation: 0,
                callback: (val) => self._formatXTick(val)
              }
            },
            y: {
              position: 'right',
              grid: { color: self.gridColor, drawBorder: false, drawTicks: false },
              ticks: {
                color: self.tickColor,
                font: { family: 'JetBrains Mono', size: initNarrow ? 8 : 9, weight: '500' },
                padding: initNarrow ? 2 : 4,
                autoSkip: false,
                maxTicksLimit: 16,
                callback: (val) => _formatAxisPrice(val, self.chart?.options?.scales?.y?.ticks?.stepSize)
              }
            },
            y1: { position: 'left', min: 0, max: 100, display: false },
            yVolume: { position: 'left', display: false, grid: { display: false }, ticks: { display: false }, min: 0 }
          }
        }
      });
      this.chart._master = this;

      if (this.oscillatorCanvas) {
        this.oscillatorChart = {
          scales: { x: self.chart.scales?.x },
          chartArea: self.chart.chartArea,
          data: { datasets: [] },
          resize: () => self._drawDeltaPane(),
          update: () => self._drawDeltaPane(),
          destroy: () => {}
        };
      }

      if (this.macdCanvas) {
        this.macdChart = {
          scales: { x: self.chart.scales?.x },
          chartArea: self.chart.chartArea,
          data: { datasets: [] },
          resize: () => self._drawMacdPane(),
          update: () => self._drawMacdPane(),
          destroy: () => {}
        };
      }
    }

    _listen(target, ev, fn, opts) {
      target.addEventListener(ev, fn, opts);
      this._listeners.push({ target, ev, fn, opts });
    }

    _schedulePanRender() {
      if (this._panRafPending) return;
      this._panRafPending = true;
      requestAnimationFrame(() => {
        this._panRafPending = false;
        if (!this.chart) return;
        const lockY = this._pinchZooming || (this._userZoomed && this.chart.options.scales.y?.min != null);
        if (lockY) {
          this._clampViewportX();
          // Keep user's Y/strike positions locked unless panning moves candles completely outside Y bounds
          if (!this._pinchZooming) {
            const candles = this._overlay?.candles || [];
            const sIdx = Math.max(0, Math.floor(this.chart.options.scales.x.min ?? 0));
            const eIdx = Math.min(candles.length - 1, Math.ceil(this.chart.options.scales.x.max ?? (candles.length - 1)));
            let cMin = Infinity, cMax = -Infinity;
            for (let i = sIdx; i <= eIdx; i++) {
              const h = parseFloat(candles[i]?.high), l = parseFloat(candles[i]?.low);
              if (!isNaN(h) && h > cMax) cMax = h;
              if (!isNaN(l) && l < cMin) cMin = l;
            }
            const curYMin = this.chart.options.scales.y.min, curYMax = this.chart.options.scales.y.max;
            if (cMin > curYMax || cMax < curYMin) this._fitYToVisibleRange();
          }
        } else {
          this._clampAndFitViewport();
        }
        this.chart.update('none');
        this._syncOscillatorViewport();
        if (this._crosshair?.visible) this._emitLegendAtPixel(this._crosshair.px);
        else this.emitLatestLegend();
      });
    }

    _bindInteractions() {
      const cvs = this.canvas;
      if (!cvs) return;
      if (cvs.style) cvs.style.cursor = 'grab';

      this._listen(cvs, 'mousedown', (e) => {
        if (!this.chart) return;
        if (e.button === 0 && this.activeTool === 'trendline') {
          this._isDrawing = true;
          const rect = cvs.getBoundingClientRect();
          const x = e.clientX - rect.left;
          const y = e.clientY - rect.top;
          const candles = this._overlay?.candles || [];
          const idx = Math.max(0, Math.min(candles.length - 1, Math.round(this.chart.scales.x.getValueForPixel(x))));
          const ts = candles[idx]?.timestamp ?? Date.now();
          this._activeDrawing = {
            type: 'trendline',
            idx1: idx, idx2: idx,
            t1: ts, p1: this.chart.scales.y.getValueForPixel(y),
            t2: ts, p2: this.chart.scales.y.getValueForPixel(y),
            color: '#fbbf24',
            width: 1.8
          };
          if (!this.drawingsBySymbol[this.symbol]) this.drawingsBySymbol[this.symbol] = [];
          this.drawingsBySymbol[this.symbol].push(this._activeDrawing);
          return;
        }
        // Left-click (in cursor mode) OR right-click drag pans smoothly through history
        if ((e.button === 0 && this.activeTool === 'cursor') || e.button === 2) {
          this._rcDrag = true;
          this._rcStartX = e.clientX;
          this._rcStartY = e.clientY;
          this._rcDidMove = false;
          this._rcStartMin = this.chart.scales.x.min;
          this._rcStartMax = this.chart.scales.x.max;
          if (cvs.style) cvs.style.cursor = 'grabbing';
        }
      });

      this._listen(cvs, 'mousemove', (e) => {
        if (!this.chart) return;
        const rect = cvs.getBoundingClientRect();
        const px = e.clientX - rect.left;
        const py = e.clientY - rect.top;

        if (this._isDrawing && this._activeDrawing) {
          const candles = this._overlay?.candles || [];
          const idx = Math.max(0, Math.min(candles.length - 1, Math.round(this.chart.scales.x.getValueForPixel(px))));
          this._activeDrawing.idx2 = idx;
          this._activeDrawing.t2 = candles[idx]?.timestamp ?? this._activeDrawing.t2;
          this._activeDrawing.p2 = this.chart.scales.y.getValueForPixel(py);
          this.chart.update('none');
          return;
        }
        if (this._rcDrag) return; // Panning handled smoothly on document mousemove via RAF
        this._crosshair = { visible: true, px, py };
        this._emitLegendAtPixel(px);
        this.chart.render();
        if (this._macdPaneVisible) this._drawMacdPane();
        if (this._deltaPaneVisible) this._drawDeltaPane();
      });

      this._listen(cvs, 'mouseleave', () => {
        if (!this.chart) return;
        this._crosshair = { visible: false, px: 0, py: 0 };
        this.emitLatestLegend();
        if (!this._rcDrag) {
          this.chart.render();
          if (this._macdPaneVisible) this._drawMacdPane();
          if (this._deltaPaneVisible) this._drawDeltaPane();
        }
      });

      this._listen(cvs, 'contextmenu', e => e.preventDefault());
      this._listen(cvs, 'dblclick', () => this.resetZoom());

      const _applyTouchCrosshair = (clientX, clientY, yOffsetPx = -26) => {
        if (!this.chart?.scales?.x || !this.chart?.scales?.y) return;
        const rect = cvs.getBoundingClientRect();
        const xScale = this.chart.scales.x, yScale = this.chart.scales.y;
        const px = Math.max(xScale.left, Math.min(xScale.right, clientX - rect.left));
        const py = Math.max(yScale.top, Math.min(yScale.bottom, (clientY - rect.top) + yOffsetPx));
        this._crosshair = { visible: true, px, py };
        this._emitLegendAtPixel(px);
        if (!this._chRafPending) {
          this._chRafPending = true;
          requestAnimationFrame(() => {
            this._chRafPending = false;
            if (!this.chart) return;
            this.chart.render();
            if (this._macdPaneVisible) this._drawMacdPane();
            if (this._deltaPaneVisible) this._drawDeltaPane();
          });
        }
      };

      const _clearLongPress = () => {
        if (this._longPressTimer) { clearTimeout(this._longPressTimer); this._longPressTimer = null; }
      };

      // Touch gestures:
      //  - crosshair tool: 1-finger slides crosshair directly across chart + sub-panes
      //  - cursor tool: tap toggles crosshair + selects Footprint candle; 220ms hold slides crosshair; drag pans
      this._listen(cvs, 'touchstart', (e) => {
        if (!this.chart) return;
        _clearLongPress();
        if (e.touches.length === 1) {
          const t = e.touches[0];
          this._tStartX = t.clientX;
          this._tStartY = t.clientY;
          this._tStartTs = Date.now();
          this._tMoved = false;
          if (this.activeTool === 'crosshair') {
            this._touchCrosshairDrag = true;
            this._rcDrag = false;
            _applyTouchCrosshair(t.clientX, t.clientY, -26);
          } else {
            this._touchCrosshairDrag = false;
            this._rcDrag = true;
            this._rcStartX = t.clientX;
            this._rcStartMin = this.chart.scales.x.min;
            this._rcStartMax = this.chart.scales.x.max;
            this._longPressTimer = setTimeout(() => {
              this._longPressTimer = null;
              if (!this._tMoved && this.chart) {
                this._rcDrag = false;
                this._touchCrosshairDrag = true;
                _applyTouchCrosshair(this._tStartX, this._tStartY, -26);
              }
            }, 220);
          }
        } else if (e.touches.length >= 2) {
          this._rcDrag = false;
          this._touchCrosshairDrag = false;
          this._touchPinchDist = Math.hypot(
            e.touches[0].clientX - e.touches[1].clientX,
            e.touches[0].clientY - e.touches[1].clientY
          );
          this._touchPinchMin = this.chart.scales.x.min;
          this._touchPinchMax = this.chart.scales.x.max;
        }
      }, { passive: true });

      this._listen(cvs, 'touchmove', (e) => {
        if (!this.chart) return;
        if (e.cancelable) e.preventDefault();
        if (e.touches.length === 1) {
          const t = e.touches[0];
          if (Math.hypot(t.clientX - this._tStartX, t.clientY - this._tStartY) > 6) {
            this._tMoved = true;
            _clearLongPress();
          }
          if (this._touchCrosshairDrag || this.activeTool === 'crosshair') {
            _applyTouchCrosshair(t.clientX, t.clientY, -26);
          } else if (this._rcDrag) {
            const plotW = this.chart.scales.x.right - this.chart.scales.x.left;
            if (!plotW) return;
            const range = this._rcStartMax - this._rcStartMin;
            const dxBars = -((t.clientX - this._rcStartX) / plotW) * range;
            this.chart.options.scales.x.min = this._rcStartMin + dxBars;
            this.chart.options.scales.x.max = this._rcStartMax + dxBars;
            this._schedulePanRender();
          }
        } else if (e.touches.length >= 2 && this._touchPinchDist > 10) {
          _clearLongPress();
          const dist = Math.hypot(
            e.touches[0].clientX - e.touches[1].clientX,
            e.touches[0].clientY - e.touches[1].clientY
          );
          if (dist > 10) {
            const scale = this._touchPinchDist / dist;
            const mid = (this._touchPinchMin + this._touchPinchMax) / 2;
            const span = Math.max(10, (this._touchPinchMax - this._touchPinchMin) * scale);
            this._userZoomed = true;
            this._pinchZooming = true;
            this.chart.options.scales.x.min = mid - span / 2;
            this.chart.options.scales.x.max = mid + span / 2;
            this._schedulePanRender();
          }
        }
      }, { passive: false });

      this._listen(cvs, 'touchend', (e) => {
        _clearLongPress();
        if (!this._tMoved && !this._touchCrosshairDrag && this.chart) {
          const rect = cvs.getBoundingClientRect();
          const xScale = this.chart.scales?.x, yScale = this.chart.scales?.y;
          const px = Math.max(xScale?.left || 0, Math.min(xScale?.right || 0, this._tStartX - rect.left));
          const py = Math.max(yScale?.top || 0, Math.min(yScale?.bottom || 0, this._tStartY - rect.top));
          const sameSpot = this._crosshair.visible && Math.abs(this._crosshair.px - px) < 10;
          if (sameSpot) {
            this._crosshair = { visible: false, px: 0, py: 0 };
            this.emitLatestLegend();
          } else {
            this._crosshair = { visible: true, px, py };
            this._emitLegendAtPixel(px);
            const candles = this._overlay?.candles || [];
            if (xScale && candles.length && this.onCandleClick) {
              const idx = Math.max(0, Math.min(candles.length - 1, Math.round(xScale.getValueForPixel(px))));
              const candle = candles[idx];
              if (candle) this.onCandleClick({ idx, candle, timestamp: candle.timestamp });
            }
          }
          this.chart.render();
          if (this._macdPaneVisible) this._drawMacdPane();
          if (this._deltaPaneVisible) this._drawDeltaPane();
        }
        this._rcDrag = false;
        this._touchCrosshairDrag = false;
        this._touchPinchDist = 0;
        this._pinchZooming = false;
        if (e.touches && e.touches.length === 0) this._tMoved = false;
      });

      this._listen(cvs, 'touchcancel', () => {
        _clearLongPress();
        this._rcDrag = false;
        this._touchCrosshairDrag = false;
        this._touchPinchDist = 0;
      });

      // Allow horizontal crosshair scrubbing directly on MACD and Delta/Cum. Delta sub-panes
      [this.macdCanvas, this.oscillatorCanvas].forEach(subCvs => {
        if (!subCvs) return;
        const _subScrub = (clientX) => {
          const xScale = this.chart?.scales?.x, yScale = this.chart?.scales?.y;
          if (!xScale || !yScale) return;
          const rect = subCvs.getBoundingClientRect();
          const px = Math.max(xScale.left, Math.min(xScale.right, clientX - rect.left));
          const py = Math.round((yScale.top + yScale.bottom) / 2);
          this._crosshair = { visible: true, px, py };
          this._emitLegendAtPixel(px);
          if (!this._chRafPending) {
            this._chRafPending = true;
            requestAnimationFrame(() => {
              this._chRafPending = false;
              if (!this.chart) return;
              this.chart.render();
              if (this._macdPaneVisible) this._drawMacdPane();
              if (this._deltaPaneVisible) this._drawDeltaPane();
            });
          }
        };
        this._listen(subCvs, 'touchstart', (e) => {
          if (e.touches.length === 1) _subScrub(e.touches[0].clientX);
        }, { passive: true });
        this._listen(subCvs, 'touchmove', (e) => {
          if (e.touches.length === 1) {
            if (e.cancelable) e.preventDefault();
            _subScrub(e.touches[0].clientX);
          }
        }, { passive: false });
      });

      this._listen(document, 'mousemove', (e) => {
        if (!this._rcDrag || !this.chart) return;
        if (Math.abs(e.clientX - this._rcStartX) > 4 || Math.abs(e.clientY - (this._rcStartY || 0)) > 4) {
          this._rcDidMove = true;
        }
        const plotW = this.chart.scales.x.right - this.chart.scales.x.left;
        if (!plotW) return;
        const range = this._rcStartMax - this._rcStartMin;
        const dxBars = -((e.clientX - this._rcStartX) / plotW) * range;
        this.chart.options.scales.x.min = this._rcStartMin + dxBars;
        this.chart.options.scales.x.max = this._rcStartMax + dxBars;
        this._schedulePanRender();
      });

      this._listen(cvs, 'mouseup', (e) => {
        if (e.button === 0 && this.activeTool === 'cursor' && !this._rcDidMove && this.onCandleClick && this.chart) {
          const rect = cvs.getBoundingClientRect();
          const px = e.clientX - rect.left;
          const xScale = this.chart.scales?.x;
          const candles = this._overlay?.candles || [];
          if (xScale && candles.length && px >= xScale.left && px <= xScale.right) {
            const idx = Math.max(0, Math.min(candles.length - 1, Math.round(xScale.getValueForPixel(px))));
            const candle = candles[idx];
            if (candle) this.onCandleClick({ idx, candle, timestamp: candle.timestamp });
          }
        }
      });

      this._listen(document, 'mouseup', () => {
        if (this._rcDrag) {
          this._rcDrag = false;
          if (cvs.style) cvs.style.cursor = this.activeTool === 'cursor' ? 'grab' : 'crosshair';
        }
        if (this._isDrawing) {
          this._isDrawing = false;
          this._activeDrawing = null;
          if (this.onDrawingsChange) this.onDrawingsChange(this.drawingsBySymbol);
          this.setTool('cursor');
          if (this.onAutoToolReset) this.onAutoToolReset('cursor');
        }
      });
    }

    setTool(toolName) {
      this.activeTool = toolName;
      if (this.canvas) this.canvas.style.cursor = toolName === 'cursor' ? 'grab' : 'crosshair';
      if (this.chart?.options?.plugins?.zoom) {
        const isCursor = toolName === 'cursor';
        this.chart.options.plugins.zoom.pan.enabled = false;
        this.chart.options.plugins.zoom.zoom.wheel.enabled = isCursor;
        this.chart.update('none');
      }
    }

    clearDrawings() {
      this.drawingsBySymbol[this.symbol] = [];
      if (this.onDrawingsChange) this.onDrawingsChange(this.drawingsBySymbol);
      if (this.chart) this.chart.update('none');
    }

    /** Programmatic Zoom In (factor < 1) / Zoom Out (factor > 1) preserving Y-axis & strike column positions. */
    zoomBy(factor) {
      if (!this.chart || !this._overlay?.candles?.length) return;
      this._userZoomed = true;
      const curMin = this.chart.scales.x.min;
      const curMax = this.chart.scales.x.max;
      const span = Math.max(10, Math.round((curMax - curMin) * factor));
      const anchoredRight = curMax >= this.indexMax - 2.5;
      if (anchoredRight) {
        this.chart.options.scales.x.max = this.indexMax;
        this.chart.options.scales.x.min = this.indexMax - span;
      } else {
        const mid = (curMin + curMax) / 2;
        this.chart.options.scales.x.min = mid - span / 2;
        this.chart.options.scales.x.max = mid + span / 2;
      }
      this._clampViewportX();
      this.chart.update('none');
      this._syncOscillatorViewport();
      if (this._crosshair?.visible) this._emitLegendAtPixel(this._crosshair.px);
      else this.emitLatestLegend();
    }

    resetZoom() {
      if (!this.chart) return;
      this._userZoomed = false;
      this._pinchZooming = false;
      const candles = this._overlay?.candles || [];
      const total = candles.length;
      const vis = Math.min(total, this._defaultVisibleCount());
      this.indexMin = -0.6;
      this.indexMax = Math.max(1, total - 1) + 2.0;
      this.chart.options.scales.x.min = Math.max(this.indexMin, total - vis - 0.5);
      this.chart.options.scales.x.max = this.indexMax;
      this._clampAndFitViewport();
      this.chart.update('none');
      this._syncOscillatorViewport();
      if (this._crosshair?.visible) this._emitLegendAtPixel(this._crosshair.px);
      else this.emitLatestLegend();
    }

    render(payload) {
      if (!this.chart || !payload || !payload.candles?.length) return;
      const {
        symbol, tf, candles, ema9 = [], ema21 = [], ema50 = [], vwap = [], bb = null, macd = null,
        obs = [], fvgs = [], chochEvents = [], bosEvents = [], optionsSignals = [], adxDi = null,
        flippedWalls = [], liveCeWall = null, livePeWall = null, preBreakout = null,
        prevClose = null, pdh = null, pdl = null, tc = null, piv = null, bc = null,
        selectedTimestamp = null, tradePlan = null,
        indicatorSettings, ivMap
      } = payload;

      const viewKey = `${symbol || this.symbol}:${tf || this.tf}`;
      const viewChanged = viewKey !== this._lastViewKey;
      this._lastViewKey = viewKey;

      const prevCandles = this._overlay?.candles || [];
      const prevFirstTs = prevCandles.length ? _toMs(prevCandles[0].timestamp) : 0;
      const newFirstTs = candles.length ? _toMs(candles[0].timestamp) : 0;
      const historyPrepended = !viewChanged && prevFirstTs > 0 && newFirstTs > 0 && newFirstTs < prevFirstTs;
      const prevMaxIdx = prevCandles.length - 1;
      const curXMax = this.chart.options.scales.x.max;
      const wasAtLatest = curXMax == null || curXMax >= prevMaxIdx - 1.5;

      if (symbol) this.symbol = symbol;
      if (tf) this.tf = tf;
      if (indicatorSettings) this.indicatorSettings = indicatorSettings;
      if (ivMap !== undefined) this.ivMap = ivMap;

      const isDaily = this.tf === 'day';
      const total = candles.length;
      this.indexMin = -0.6;
      this.indexMax = Math.max(1, total - 1) + 2.0;

      const latestChoch = chochEvents.slice(-1);
      const latestBos = bosEvents.slice(-1);
      this._overlay = {
        candles, obs, fvgs, choch: latestChoch, bos: latestBos,
        optSignals: optionsSignals, flippedWalls, liveCeWall, livePeWall, preBreakout,
        prevClose, pdh, pdl, tc, piv, bc, selectedTimestamp, tradePlan
      };
      const vwMeta = Ind.calcVWAPWithPrefix(candles);
      const len = candles.length;
      const st = this.indicatorSettings || {};
      const needMacdSeries = !!st.macd;
      let ema12 = [], ema26 = [], macdLine = [], macdSig = [], macdHist = [];
      if (needMacdSeries) {
        const closes = candles.map(c => parseFloat(c.close ?? c.c ?? 0));
        ema12 = Ind.calcEMA(closes, 12);
        ema26 = Ind.calcEMA(closes, 26);
        const macdObj = (macd && Array.isArray(macd.macdLine)) ? macd : Ind.calcMACD(closes, 12, 26, 9);
        macdLine = [...(macdObj.macdLine || [])];
        macdSig = [...(macdObj.sigFull || [])];
        macdHist = [...(macdObj.hist || [])];
      }
      this._seriesCache = {
        ema9: [...ema9],
        ema21: [...ema21],
        vwap: [...vwap],
        bb,
        ema12,
        ema26,
        macdLine,
        macdSig,
        macdHist,
        prevEma9: len >= 2 ? ema9[len - 2] : (ema9[0] ?? null),
        prevEma21: len >= 2 ? ema21[len - 2] : (ema21[0] ?? null),
        prevEma12: len >= 2 ? ema12[len - 2] : (ema12[0] ?? null),
        prevEma26: len >= 2 ? ema26[len - 2] : (ema26[0] ?? null),
        prevMacdSig: len >= 2 ? macdSig[len - 2] : (macdSig[0] ?? null),
        vwapPrevSumPV: vwMeta.prevSumPV,
        vwapPrevSumV: vwMeta.prevSumV,
        vwapDayKey: vwMeta.lastDayKey
      };

      if (viewChanged || this.chart.options.scales.x.min == null || (historyPrepended && wasAtLatest)) {
        this._userZoomed = false;
        this._pinchZooming = false;
        const vis = Math.min(total, this._defaultVisibleCount());
        this.chart.options.scales.x.min = Math.max(this.indexMin, total - vis - 0.5);
        this.chart.options.scales.x.max = this.indexMax;
      } else if (historyPrepended) {
        const prependedBars = _findNearestIdxByTs(candles, prevFirstTs);
        if (prependedBars > 0) {
          this.chart.options.scales.x.min = (this.chart.options.scales.x.min ?? 0) + prependedBars;
          this.chart.options.scales.x.max = (this.chart.options.scales.x.max ?? total) + prependedBars;
        }
      }
      if (!viewChanged && this._userZoomed && this.chart.options.scales.y?.min != null) {
        this._clampViewportX();
      } else {
        this._clampAndFitViewport();
      }

      const datasets = [];
      datasets.push({
        label: 'Price',
        type: 'candlestick',
        data: candles.map((c, i) => ({
          x: i,
          o: parseFloat(c.open), h: parseFloat(c.high), l: parseFloat(c.low), c: parseFloat(c.close),
          v: c.volume || 0
        })),
        color: { up: '#089981', down: '#f23645', unchanged: '#5d6673' },
        borderColor: { up: '#089981', down: '#f23645', unchanged: '#5d6673' },
        order: 1
      });

      datasets.push({
        label: 'Volume',
        type: 'bar',
        normalized: true,
        data: candles.map((c, i) => ({ x: i, y: parseFloat(c.volume ?? 0) })),
        backgroundColor: candles.map(c => parseFloat(c.close) >= parseFloat(c.open) ? 'rgba(8,153,129,0.42)' : 'rgba(242,54,69,0.42)'),
        borderColor: candles.map(c => parseFloat(c.close) >= parseFloat(c.open) ? 'rgba(8,153,129,0.68)' : 'rgba(242,54,69,0.68)'),
        borderWidth: 1,
        barPercentage: 0.85,
        categoryPercentage: 0.9,
        yAxisID: 'yVolume',
        order: 10
      });

      this._vwData = candles.map((c, i) => ({ x: i, vol: c.volume || 0 }));

      const pushLine = (cond, label, arr, borderColor, width, extra = {}) => {
        if (!cond || !arr?.length) return;
        const pts = [];
        for (let i = 0; i < arr.length; i++) {
          if (arr[i] != null) pts.push({ x: i, y: parseFloat(arr[i]) });
        }
        if (pts.length) {
          datasets.push({
            label, type: 'line', data: pts, borderColor, borderWidth: width,
            pointRadius: 0, tension: 0.25, spanGaps: true, normalized: true, ...extra
          });
        }
      };

      // Line styling per spec: EMA9 dark blue, EMA21 dark red, VWAP solid dark green, BB light green outer + black middle thick
      pushLine(st.ema9, 'EMA9', ema9, '#1d4ed8', 1.6);
      pushLine(st.ema21, 'EMA21', ema21, '#b91c1c', 1.6);
      pushLine(st.ema50, 'EMA50', ema50, 'rgba(96,165,250,0.85)', 1.2);
      if (!isDaily) {
        pushLine(st.vwap, 'VWAP', vwap, '#15803d', 1.8, { borderDash: [], tension: 0.2 });
      }

      if (st.bb && bb) {
        pushLine(true, 'BB Upper', bb.upper, '#22c55e', 2.2);
        pushLine(true, 'BB Middle', bb.middle, '#000000', 2.2);
        pushLine(true, 'BB Lower', bb.lower, '#22c55e', 2.2);
      }
      if (st.adx7 && adxDi?.adx) pushLine(true, 'ADX', adxDi.adx, '#2962ff', 1.5, { yAxisID: 'y1' });
      if (st.di && adxDi?.plusDI && adxDi?.minusDI) {
        pushLine(true, '+DI', adxDi.plusDI, '#00e676', 1, { borderDash: [2, 2], yAxisID: 'y1' });
        pushLine(true, '-DI', adxDi.minusDI, '#ff3d57', 1, { borderDash: [2, 2], yAxisID: 'y1' });
      }
      if (st.structure !== false && latestChoch.length) {
        datasets.push({
          label: 'CHoCH', type: 'scatter',
          data: latestChoch.map(e => ({ x: e.idx, y: parseFloat(e.price) })),
          backgroundColor: '#ff9100', pointRadius: 7, pointStyle: 'triangle'
        });
      }
      if (st.structure !== false && latestBos.length) {
        datasets.push({
          label: 'BOS', type: 'scatter',
          data: latestBos.map(e => ({ x: e.idx, y: parseFloat(e.price) })),
          backgroundColor: '#c084fc', pointRadius: 6, pointStyle: 'rectRot'
        });
      }

      this.chart.data.datasets = datasets;
      this.chart.update('none');

      this._macdData = candles.map((_, i) => ({
        x: i,
        macd: macdLine[i] != null && Number.isFinite(Number(macdLine[i])) ? Number(macdLine[i]) : null,
        sig: macdSig[i] != null && Number.isFinite(Number(macdSig[i])) ? Number(macdSig[i]) : null,
        hist: macdHist[i] != null && Number.isFinite(Number(macdHist[i])) ? Number(macdHist[i]) : null
      }));
      const wantMacd = !!this.macdCanvas && !!st.macd && this._macdData.some(pt => pt.macd != null);
      if (wantMacd !== this._macdPaneVisible) {
        this._macdPaneVisible = wantMacd;
        if (this.onMacdPaneToggle) this.onMacdPaneToggle(wantMacd);
      }
      if (this.macdChart) {
        this.macdChart.data.datasets = wantMacd ? [{ label: 'MACD' }, { label: 'Signal' }, { label: 'Hist' }] : [];
        if (wantMacd) this._drawMacdPane();
      }

      this._deltaData = candles.map((c, i) => ({
        x: i,
        d: c.d != null && Number.isFinite(Number(c.d)) ? Number(c.d) : null,
        cum: c.cum != null && Number.isFinite(Number(c.cum)) ? Number(c.cum) : null
      }));
      const flowEnabled = st.flow !== undefined ? !!st.flow : (st.preBrk !== false);
      const showDeltaPane = this.enableDeltaPane && flowEnabled && this.tf !== 'day';
      const hasDeltaData = this._deltaData.some(pt => pt.d != null);
      this._hasDeltaData = hasDeltaData;

      if (showDeltaPane !== this._deltaPaneVisible) {
        this._deltaPaneVisible = showDeltaPane;
        if (this.onDeltaPaneToggle) this.onDeltaPaneToggle(showDeltaPane);
      }

      if (this.oscillatorChart) {
        this.oscillatorChart.data.datasets = showDeltaPane
          ? [{ label: 'Delta' }, { label: 'Cum. delta' }, { label: 'Zero Line' }]
          : [];
        if (showDeltaPane) this._drawDeltaPane();
      }

      if (this._crosshair.visible) this._emitLegendAtPixel(this._crosshair.px);
      else this.emitLatestLegend();
    }

    /** Clean RAF-throttled live tick update with automatic new-bar rollover and O(1) EMA/VWAP updates. */
    updateLiveTick(ltp, volume = null, ts = Date.now()) {
      if (!this.chart || ltp == null || !Number.isFinite(ltp)) return;
      const candles = this._overlay?.candles;
      const priceDs = this.chart.data.datasets.find(d => d.label === 'Price');
      const volDs = this.chart.data.datasets.find(d => d.label === 'Volume');
      if (!candles?.length || !priceDs?.data?.length) return;

      const sc = this._seriesCache;
      let lastIdx = candles.length - 1;
      let lastCandle = candles[lastIdx];
      const barBoundary = this.tf === 'day' ? lastCandle.timestamp : Ind.floorToInterval(ts, this.tf);
      const k9 = 2 / 10, k21 = 2 / 22;

      const syncLineLast = (label, xIdx, yVal, pushNew) => {
        if (yVal == null || !Number.isFinite(yVal)) return;
        const ds = this.chart.data.datasets.find(d => d.label === label);
        if (!ds?.data) return;
        if (pushNew || !ds.data.length) ds.data.push({ x: xIdx, y: yVal });
        else ds.data[ds.data.length - 1].y = yVal;
      };

      let rolled = false;
      if (this.tf !== 'day' && barBoundary > _toMs(lastCandle.timestamp)) {
        // Freeze completed bar's EMA & VWAP prefix sums before opening next bar
        const prevE9 = sc.ema9[lastIdx];
        const prevE21 = sc.ema21[lastIdx];
        if (prevE9 != null) sc.prevEma9 = prevE9;
        if (prevE21 != null) sc.prevEma21 = prevE21;
        if (sc.ema12?.[lastIdx] != null) sc.prevEma12 = sc.ema12[lastIdx];
        if (sc.ema26?.[lastIdx] != null) sc.prevEma26 = sc.ema26[lastIdx];
        if (sc.macdSig?.[lastIdx] != null) sc.prevMacdSig = sc.macdSig[lastIdx];
        const prevTp = (lastCandle.high + lastCandle.low + lastCandle.close) / 3;
        const prevVol = parseFloat(lastCandle.volume || 0) || 0;
        const newDayKey = Ind.toIstDateKey(barBoundary);
        if (newDayKey && newDayKey !== sc.vwapDayKey) {
          sc.vwapDayKey = newDayKey;
          sc.vwapPrevSumPV = 0;
          sc.vwapPrevSumV = 0;
        } else {
          sc.vwapPrevSumPV += prevTp * prevVol;
          sc.vwapPrevSumV += prevVol;
        }

        const newIdx = candles.length;
        const newCandle = { timestamp: barBoundary, open: ltp, high: ltp, low: ltp, close: ltp, volume: volume || 0 };
        candles.push(newCandle);
        priceDs.data.push({ x: newIdx, o: ltp, h: ltp, l: ltp, c: ltp, v: newCandle.volume });
        if (volDs?.data) volDs.data.push({ x: newIdx, y: newCandle.volume });
        this._vwData.push({ x: newIdx, vol: newCandle.volume });
        this._deltaData.push({ x: newIdx, d: null, cum: null });
        this._macdData.push({ x: newIdx, macd: null, sig: null, hist: null });

        const wasAtRightEdge = (this.chart.options.scales.x.max ?? this.indexMax) >= this.indexMax - 1.5;
        this.indexMax = newIdx + 2.0;
        if (wasAtRightEdge) {
          this.chart.options.scales.x.min = (this.chart.options.scales.x.min ?? 0) + 1;
          this.chart.options.scales.x.max = this.indexMax;
        }
        lastIdx = newIdx;
        lastCandle = newCandle;
        rolled = true;
      } else {
        lastCandle.high = Math.max(lastCandle.high ?? ltp, ltp);
        lastCandle.low = Math.min(lastCandle.low ?? ltp, ltp);
        lastCandle.close = ltp;
        if (volume != null) lastCandle.volume = volume;
        const lastBar = priceDs.data[priceDs.data.length - 1];
        lastBar.h = Math.max(lastBar.h, ltp);
        lastBar.l = Math.min(lastBar.l, ltp);
        lastBar.c = ltp;
        if (volume != null) lastBar.v = volume;
        if (volDs?.data?.length && volume != null) volDs.data[volDs.data.length - 1].y = volume;
      }

      if (sc.prevEma9 != null) {
        const e9 = ltp * k9 + sc.prevEma9 * (1 - k9);
        sc.ema9[lastIdx] = e9;
        syncLineLast('EMA9', lastIdx, e9, rolled);
      }
      if (sc.prevEma21 != null) {
        const e21 = ltp * k21 + sc.prevEma21 * (1 - k21);
        sc.ema21[lastIdx] = e21;
        syncLineLast('EMA21', lastIdx, e21, rolled);
      }
      if (sc.prevEma12 != null && sc.prevEma26 != null) {
        const k12 = 2 / 13, k26 = 2 / 27, kSig = 2 / 10;
        const e12 = ltp * k12 + sc.prevEma12 * (1 - k12);
        const e26 = ltp * k26 + sc.prevEma26 * (1 - k26);
        const ml = e12 - e26;
        const ms = sc.prevMacdSig != null ? (ml * kSig + sc.prevMacdSig * (1 - kSig)) : null;
        const mh = ms != null ? (ml - ms) : null;
        sc.ema12[lastIdx] = e12;
        sc.ema26[lastIdx] = e26;
        sc.macdLine[lastIdx] = ml;
        sc.macdSig[lastIdx] = ms;
        sc.macdHist[lastIdx] = mh;
        this._macdData[lastIdx] = { x: lastIdx, macd: ml, sig: ms, hist: mh };
      }
      if (this.tf !== 'day') {
        const curTp = (lastCandle.high + lastCandle.low + lastCandle.close) / 3;
        const curV = parseFloat(lastCandle.volume || 0) || 0;
        const sPV = sc.vwapPrevSumPV + curTp * curV;
        const sV = sc.vwapPrevSumV + curV;
        const vw = sV > 0 ? sPV / sV : curTp;
        sc.vwap[lastIdx] = vw;
        syncLineLast('VWAP', lastIdx, vw, rolled);
      }

      const yOpts = this.chart.options.scales.y;
      if (yOpts.max != null && ltp > yOpts.max) yOpts.max = ltp * 1.002;
      if (yOpts.min != null && ltp < yOpts.min) yOpts.min = ltp * 0.998;
      if (!this._crosshair.visible) this.emitLatestLegend();

      if (!this._rafPending) {
        this._rafPending = true;
        requestAnimationFrame(() => {
          this._rafPending = false;
          if (this.chart) {
            this.chart.update('none');
            if (this._macdPaneVisible) this._drawMacdPane();
            if (this._deltaPaneVisible) this._drawDeltaPane();
          }
        });
      }
    }

    /** O(1) intra-bar forming update for Pre-Breakout live snapshots (OHLCV + Delta + Cum. Delta). */
    updateFormingBar(bar) {
      if (!this.chart || !bar) return false;
      const candles = this._overlay?.candles;
      const priceDs = this.chart.data.datasets.find(d => d.label === 'Price');
      const volDs = this.chart.data.datasets.find(d => d.label === 'Volume');
      if (!candles?.length || !priceDs?.data?.length) return false;

      const lastIdx = candles.length - 1;
      const cur = candles[lastIdx];
      if (_toMs(bar.timestamp) !== _toMs(cur.timestamp)) return false;

      cur.open = parseFloat(bar.open);
      cur.high = parseFloat(bar.high);
      cur.low = parseFloat(bar.low);
      cur.close = parseFloat(bar.close);
      cur.volume = parseFloat(bar.volume || 0) || 0;
      if (bar.d !== undefined) cur.d = bar.d;
      if (bar.cum !== undefined) cur.cum = bar.cum;
      if (bar.buy !== undefined) cur.buy = bar.buy;
      if (bar.sell !== undefined) cur.sell = bar.sell;

      const pPt = priceDs.data[lastIdx];
      if (pPt) {
        pPt.o = cur.open; pPt.h = cur.high; pPt.l = cur.low; pPt.c = cur.close; pPt.v = cur.volume;
      }
      if (volDs?.data?.length) {
        volDs.data[lastIdx].y = cur.volume;
        const up = cur.close >= cur.open;
        if (Array.isArray(volDs.backgroundColor)) {
          volDs.backgroundColor[lastIdx] = up ? 'rgba(8,153,129,0.42)' : 'rgba(242,54,69,0.42)';
        }
        if (Array.isArray(volDs.borderColor)) {
          volDs.borderColor[lastIdx] = up ? 'rgba(8,153,129,0.68)' : 'rgba(242,54,69,0.68)';
        }
      }
      if (this._vwData?.[lastIdx]) this._vwData[lastIdx].vol = cur.volume;
      if (this._deltaData?.[lastIdx]) {
        const hasD = cur.d != null && Number.isFinite(Number(cur.d));
        this._deltaData[lastIdx].d = hasD ? Number(cur.d) : null;
        this._deltaData[lastIdx].cum = (cur.cum != null && Number.isFinite(Number(cur.cum))) ? Number(cur.cum) : null;
        if (hasD) this._hasDeltaData = true;
      }

      const sc = this._seriesCache;
      const k9 = 2 / 10, k21 = 2 / 22;
      const syncLast = (lbl, yv) => {
        if (yv == null || !Number.isFinite(yv)) return;
        const ds = this.chart.data.datasets.find(d => d.label === lbl);
        if (ds?.data?.length) ds.data[ds.data.length - 1].y = yv;
      };
      if (sc.prevEma9 != null) {
        const e9 = cur.close * k9 + sc.prevEma9 * (1 - k9);
        sc.ema9[lastIdx] = e9; syncLast('EMA9', e9);
      }
      if (sc.prevEma21 != null) {
        const e21 = cur.close * k21 + sc.prevEma21 * (1 - k21);
        sc.ema21[lastIdx] = e21; syncLast('EMA21', e21);
      }
      if (sc.prevEma12 != null && sc.prevEma26 != null && this._macdPaneVisible) {
        const k12 = 2 / 13, k26 = 2 / 27, kSig = 2 / 10;
        const e12 = cur.close * k12 + sc.prevEma12 * (1 - k12);
        const e26 = cur.close * k26 + sc.prevEma26 * (1 - k26);
        const ml = e12 - e26;
        const ms = sc.prevMacdSig != null ? (ml * kSig + sc.prevMacdSig * (1 - kSig)) : null;
        const mh = ms != null ? (ml - ms) : null;
        if (this._macdData[lastIdx]) {
          this._macdData[lastIdx].macd = ml; this._macdData[lastIdx].sig = ms; this._macdData[lastIdx].hist = mh;
        }
      }
      if (this.tf !== 'day' && sc.vwapPrevSumV >= 0) {
        const curTp = (cur.high + cur.low + cur.close) / 3;
        const sPV = sc.vwapPrevSumPV + curTp * cur.volume;
        const sV = sc.vwapPrevSumV + cur.volume;
        const vw = sV > 0 ? sPV / sV : curTp;
        sc.vwap[lastIdx] = vw; syncLast('VWAP', vw);
      }

      const yOpts = this.chart.options.scales.y;
      if (yOpts.max != null && cur.high > yOpts.max) yOpts.max = cur.high * 1.002;
      if (yOpts.min != null && cur.low < yOpts.min) yOpts.min = cur.low * 0.998;
      if (this._crosshair.visible) this._emitLegendAtPixel(this._crosshair.px);
      else this.emitLatestLegend();

      this.chart.update('none');
      if (this._macdPaneVisible) this._drawMacdPane();
      if (this._deltaPaneVisible) this._drawDeltaPane();
      return true;
    }

    _getPlotBounds() {
      const area = this.chart?.chartArea;
      const w = this.chart?.width;
      const minRightPad = this._isNarrowMobile() ? 22 : 34;
      return {
        plotLeft: area ? Math.round(area.left) : null,
        plotRightOffset: (area && w) ? Math.max(minRightPad, Math.round(w - area.right)) : null
      };
    }

    _emitLegendAtPixel(px) {
      const candles = this._overlay?.candles;
      const scale = this.chart?.scales?.x;
      if (!candles?.length || !scale) return;
      const rawIdx = scale.getValueForPixel(px);
      const nearIdx = Math.max(0, Math.min(candles.length - 1, Math.round(rawIdx)));
      const c = candles[nearIdx];
      if (!c) return;
      const endIdx = Math.min(candles.length - 1, Math.round(scale.max));
      const scrolledBars = Math.max(0, (candles.length - 1) - endIdx);

      if (this.onLegendUpdate) {
        const yScale = this.chart?.scales?.y;
        const st = this.indicatorSettings || {};
        const refPrice = (this._crosshair?.visible && yScale) ? yScale.getValueForPixel(this._crosshair.py) : c.close;
        const hoverStrikePcr = (st.pcr !== false && this.tf !== 'day' && this.ivMap && Number.isFinite(refPrice))
          ? _findNearestStrikeInfo(this.ivMap, refPrice)
          : null;
        const bounds = this._getPlotBounds();
        this.onLegendUpdate({
          o: c.open, h: c.high, l: c.low, c: c.close, v: c.volume || 0,
          d: c.d != null && Number.isFinite(Number(c.d)) ? Number(c.d) : null,
          cum: c.cum != null && Number.isFinite(Number(c.cum)) ? Number(c.cum) : null,
          ema9: this._seriesCache.ema9?.[nearIdx] ?? null,
          ema21: this._seriesCache.ema21?.[nearIdx] ?? null,
          vwap: this.tf === 'day' ? null : (this._seriesCache.vwap?.[nearIdx] ?? null),
          scrolledBars,
          idx: nearIdx,
          hoverStrikePcr,
          plotLeft: bounds.plotLeft,
          plotRightOffset: bounds.plotRightOffset
        });
      }
      if (this.onMacdUpdate) {
        const mp = this._macdData?.[nearIdx];
        this.onMacdUpdate({
          ts: nearIdx,
          hovering: this._crosshair.visible,
          macd: mp?.macd ?? null,
          sig: mp?.sig ?? null,
          hist: mp?.hist ?? null,
          hasMacd: this._macdPaneVisible
        });
      }
      if (this.onOscillatorUpdate) {
        const dp = this._deltaData?.[nearIdx];
        this.onOscillatorUpdate({
          ts: nearIdx,
          hovering: this._crosshair.visible,
          oscScale: this.oscillatorChart?.scales?.x || null,
          oscArea: this.oscillatorChart?.chartArea || null,
          voVal: this._voData[nearIdx]?.y ?? null,
          vol: this._vwData[nearIdx]?.vol ?? c.volume ?? 0,
          delta: dp?.d ?? null,
          cumDelta: dp?.cum ?? null,
          hasDelta: this._deltaPaneVisible && !!this._hasDeltaData
        });
      }
    }

    emitLatestLegend() {
      const candles = this._overlay?.candles;
      if (!candles?.length) return;
      const lastIdx = candles.length - 1;
      const c = candles[lastIdx];
      if (this.onLegendUpdate) {
        const st = this.indicatorSettings || {};
        const hoverStrikePcr = (st.pcr !== false && this.tf !== 'day' && this.ivMap && Number.isFinite(c.close))
          ? _findNearestStrikeInfo(this.ivMap, c.close)
          : null;
        const bounds = this._getPlotBounds();
        this.onLegendUpdate({
          o: c.open, h: c.high, l: c.low, c: c.close, v: c.volume || 0,
          d: c.d != null && Number.isFinite(Number(c.d)) ? Number(c.d) : null,
          cum: c.cum != null && Number.isFinite(Number(c.cum)) ? Number(c.cum) : null,
          ema9: this._seriesCache.ema9?.[lastIdx] ?? null,
          ema21: this._seriesCache.ema21?.[lastIdx] ?? null,
          vwap: this.tf === 'day' ? null : (this._seriesCache.vwap?.[lastIdx] ?? null),
          scrolledBars: 0,
          idx: lastIdx,
          hoverStrikePcr,
          plotLeft: bounds.plotLeft,
          plotRightOffset: bounds.plotRightOffset
        });
      }
      if (this.onMacdUpdate) {
        const mp = this._macdData?.[lastIdx];
        this.onMacdUpdate({
          ts: lastIdx,
          hovering: false,
          macd: mp?.macd ?? null,
          sig: mp?.sig ?? null,
          hist: mp?.hist ?? null,
          hasMacd: this._macdPaneVisible
        });
      }
      if (this.onOscillatorUpdate) {
        const dp = this._deltaData?.[lastIdx];
        this.onOscillatorUpdate({
          ts: lastIdx,
          hovering: false,
          oscScale: null,
          oscArea: null,
          voVal: lastIdx < this._voData.length ? this._voData[lastIdx]?.y : null,
          vol: lastIdx < this._vwData.length ? (this._vwData[lastIdx]?.vol ?? c.volume ?? 0) : (c.volume ?? 0),
          delta: dp?.d ?? null,
          cumDelta: dp?.cum ?? null,
          hasDelta: this._deltaPaneVisible && !!this._hasDeltaData
        });
      }
    }

    destroy() {
      this._listeners.forEach(({ target, ev, fn, opts }) => target.removeEventListener(ev, fn, opts));
      this._listeners = [];
      if (this.chart) { this.chart.destroy(); this.chart = null; }
      if (this.macdChart) { this.macdChart.destroy(); this.macdChart = null; }
      if (this.oscillatorChart) { this.oscillatorChart.destroy(); this.oscillatorChart = null; }
    }
  }

  ApexMasterChart._pluginsRegistered = false;
  root.ApexMasterChart = ApexMasterChart;
})(window);
