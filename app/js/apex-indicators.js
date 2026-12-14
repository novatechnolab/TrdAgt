/**
 * apex-indicators.js
 * Shared pure-JS indicator, SMC, OI-wall, and scoring engine for APEX Master Chart.
 * Compatible with both browser window (window.ApexIndicators) and Web Workers (self.ApexIndicators).
 */
(function (root) {
  'use strict';

  const IST_OFFSET_MS = 19800000; // +05:30 in ms
  const SCORE_MAX = 12;

  function toTsMs(raw) {
    if (typeof raw === 'number' && Number.isFinite(raw)) return raw;
    if (typeof raw === 'string') {
      const parsed = Date.parse(raw);
      return Number.isFinite(parsed) ? parsed : 0;
    }
    return 0;
  }

  /** Fast IST YYYY-MM-DD key without slow Intl/toLocaleString calls or UTC midnight shift. */
  function toIstDateKey(ts) {
    const ms = toTsMs(ts);
    if (!ms) return '';
    return new Date(ms + IST_OFFSET_MS).toISOString().slice(0, 10);
  }

  function getIstMinutesOfDay(ts) {
    const ms = toTsMs(ts);
    if (!ms) return 0;
    const d = new Date(ms + IST_OFFSET_MS);
    return d.getUTCHours() * 60 + d.getUTCMinutes();
  }

  function isAfterIntradayCutoff(ts, hour = 14, minute = 45) {
    return getIstMinutesOfDay(ts) >= hour * 60 + minute;
  }

  function floorToInterval(ms, tfMin) {
    const step = (Number(tfMin) || 5) * 60000;
    return Math.floor(toTsMs(ms) / step) * step;
  }

  function calcEMA(closes, period) {
    if (!closes || !closes.length) return [];
    const k = 2 / (period + 1);
    const ema = [closes[0]];
    for (let i = 1; i < closes.length; i++) {
      ema.push(closes[i] * k + ema[i - 1] * (1 - k));
    }
    return ema;
  }

  /**
   * Session-aware intraday VWAP: resets cumulative PV and Volume at each IST trading day.
   * Accepts candles with numeric/ISO `.timestamp` or `.date`, plus `.high/.h`, `.low/.l`, `.close/.c`, `.volume/.v`.
   */
  function calcVWAPWithPrefix(candles) {
    if (!candles || !candles.length) return { series: [], prevSumPV: 0, prevSumV: 0, lastDayKey: '' };
    let currentDay = null;
    let sumPV = 0;
    let sumV = 0;
    let prevSumPV = 0;
    let prevSumV = 0;
    const lastIdx = candles.length - 1;

    const series = candles.map((c, i) => {
      const dayKey = toIstDateKey(c.timestamp ?? c.date ?? 0);
      if (dayKey && dayKey !== currentDay) {
        currentDay = dayKey;
        sumPV = 0;
        sumV = 0;
      }
      const h = parseFloat(c.high ?? c.h ?? 0);
      const l = parseFloat(c.low ?? c.l ?? 0);
      const cl = parseFloat(c.close ?? c.c ?? 0);
      const tp = (h + l + cl) / 3;
      const v = parseFloat(c.volume ?? c.v ?? 0) || 0;
      if (i === lastIdx) {
        prevSumPV = sumPV;
        prevSumV = sumV;
      }
      sumPV += tp * v;
      sumV += v;
      return sumV > 0 ? sumPV / sumV : tp;
    });

    return { series, prevSumPV, prevSumV, lastDayKey: currentDay || '' };
  }

  function calcVWAP(candles) {
    return calcVWAPWithPrefix(candles).series;
  }

  function calcVolumeOscillator(candles, fastPeriod = 5, slowPeriod = 10) {
    const volumes = candles.map(c => c.volume ?? 0);
    if (volumes.length < slowPeriod) {
      return new Array(volumes.length).fill(0);
    }
    const initialFastSeed = volumes.slice(0, fastPeriod).reduce((s, v) => s + v, 0) / fastPeriod;
    const initialSlowSeed = volumes.slice(0, slowPeriod).reduce((s, v) => s + v, 0) / slowPeriod;
    const fastEma = [initialFastSeed];
    const slowEma = [initialSlowSeed];
    const kFast = 2 / (fastPeriod + 1);
    const kSlow = 2 / (slowPeriod + 1);

    for (let i = 1; i < volumes.length; i++) {
      fastEma.push(volumes[i] * kFast + fastEma[i - 1] * (1 - kFast));
      slowEma.push(volumes[i] * kSlow + slowEma[i - 1] * (1 - kSlow));
    }
    return volumes.map((_, i) => {
      const slow = slowEma[i];
      return slow === 0 ? 0 : ((fastEma[i] - slow) / slow) * 100;
    });
  }

  function calcBollingerBands(closes, period = 20, multiplier = 2) {
    const upper = new Array(closes.length).fill(null);
    const lower = new Array(closes.length).fill(null);
    const middle = new Array(closes.length).fill(null);
    for (let i = period - 1; i < closes.length; i++) {
      let sum = 0;
      for (let j = 0; j < period; j++) sum += closes[i - j];
      const mean = sum / period;
      let varSum = 0;
      for (let j = 0; j < period; j++) varSum += Math.pow(closes[i - j] - mean, 2);
      const stdDev = Math.sqrt(varSum / period);
      upper[i] = mean + multiplier * stdDev;
      lower[i] = mean - multiplier * stdDev;
      middle[i] = mean;
    }
    return { upper, lower, middle };
  }

  function calcRSI(closes, period = 14) {
    if (closes.length < period + 1) return Array(closes.length).fill(null);
    const g = [], l = [];
    for (let i = 1; i < closes.length; i++) {
      const v = closes[i] - closes[i - 1];
      g.push(v > 0 ? v : 0);
      l.push(v < 0 ? -v : 0);
    }
    let ag = g.slice(0, period).reduce((a, b) => a + b, 0) / period;
    let al = l.slice(0, period).reduce((a, b) => a + b, 0) / period;
    const r = [...Array(period + 1).fill(null), 100 - 100 / (1 + ag / (al || 0.0001))];
    for (let i = period; i < g.length; i++) {
      ag = (ag * (period - 1) + g[i]) / period;
      al = (al * (period - 1) + l[i]) / period;
      r.push(100 - 100 / (1 + ag / (al || 0.0001)));
    }
    return r;
  }

  function calcMACD(closes, fast = 12, slow = 26, signal = 9) {
    const ef = calcEMA(closes, fast);
    const es = calcEMA(closes, slow);
    const ml = closes.map((_, i) => (ef[i] != null && es[i] != null) ? ef[i] - es[i] : null);
    const valid = ml.filter(v => v != null);
    if (valid.length < signal) {
      return { macdLine: ml, sigFull: Array(ml.length).fill(null), hist: Array(ml.length).fill(null) };
    }
    const sl = calcEMA(valid, signal);
    const pad = ml.length - sl.length;
    const sf = [...Array(pad).fill(null), ...sl];
    const hist = ml.map((v, i) => (v != null && sf[i] != null) ? v - sf[i] : null);
    return { macdLine: ml, sigFull: sf, hist };
  }

  function calcADXDI(candles, period = 14) {
    const len = candles.length;
    const adx = Array(len).fill(null);
    const plusDI = Array(len).fill(null);
    const minusDI = Array(len).fill(null);
    if (len < period + 2) return { adx, plusDI, minusDI };

    const tr = [], plusDM = [], minusDM = [];
    for (let i = 1; i < len; i++) {
      const hDiff = candles[i].high - candles[i - 1].high;
      const lDiff = candles[i - 1].low - candles[i].low;
      plusDM.push((hDiff > lDiff && hDiff > 0) ? hDiff : 0);
      minusDM.push((lDiff > hDiff && lDiff > 0) ? lDiff : 0);
      tr.push(Math.max(
        candles[i].high - candles[i].low,
        Math.abs(candles[i].high - candles[i - 1].close),
        Math.abs(candles[i].low - candles[i - 1].close)
      ));
    }

    let trN = tr.slice(0, period).reduce((s, v) => s + v, 0);
    let plusN = plusDM.slice(0, period).reduce((s, v) => s + v, 0);
    let minusN = minusDM.slice(0, period).reduce((s, v) => s + v, 0);
    const dx = [];

    for (let i = period; i < tr.length; i++) {
      trN = trN - trN / period + tr[i];
      plusN = plusN - plusN / period + plusDM[i];
      minusN = minusN - minusN / period + minusDM[i];

      const pdi = trN > 0 ? (plusN / trN) * 100 : 0;
      const mdi = trN > 0 ? (minusN / trN) * 100 : 0;
      const den = pdi + mdi;
      const dxVal = den > 0 ? (Math.abs(pdi - mdi) / den) * 100 : 0;
      const candleIdx = i + 1;

      plusDI[candleIdx] = pdi;
      minusDI[candleIdx] = mdi;
      dx.push({ idx: candleIdx, value: dxVal });

      if (dx.length === period) {
        adx[candleIdx] = dx.reduce((s, d) => s + d.value, 0) / period;
      } else if (dx.length > period) {
        const prev = adx[candleIdx - 1] ?? (dx.slice(-period).reduce((s, d) => s + d.value, 0) / period);
        adx[candleIdx] = (prev * (period - 1) + dxVal) / period;
      }
    }
    return { adx, plusDI, minusDI };
  }

  function calcATR(candles, period = 14) {
    if (!candles || candles.length < 2) return 1;
    const start = Math.max(1, candles.length - period);
    let sum = 0, count = 0;
    for (let i = start; i < candles.length; i++) {
      sum += Math.max(
        candles[i].high - candles[i].low,
        Math.abs(candles[i].high - candles[i - 1].close),
        Math.abs(candles[i].low - candles[i - 1].close)
      );
      count++;
    }
    return count ? sum / count : 1;
  }

  /** Precomputes trailing SMA ATR for every index i in O(N). */
  function calcATRSeries(candles, period = 14) {
    const len = candles.length;
    const out = new Array(len).fill(1);
    if (len < 2) return out;
    const tr = new Array(len).fill(0);
    for (let i = 1; i < len; i++) {
      tr[i] = Math.max(
        candles[i].high - candles[i].low,
        Math.abs(candles[i].high - candles[i - 1].close),
        Math.abs(candles[i].low - candles[i - 1].close)
      );
    }
    let rolling = 0;
    for (let i = 1; i < len; i++) {
      rolling += tr[i];
      if (i > period) rolling -= tr[i - period];
      const count = Math.min(i, period);
      out[i] = rolling / count || 1;
    }
    return out;
  }

  function detectSwings(candles, lb = 3) {
    const H = [], L = [];
    for (let i = lb; i < candles.length - lb; i++) {
      let maxH = -Infinity, minL = Infinity;
      for (let k = i - lb; k <= i + lb; k++) {
        if (candles[k].high > maxH) maxH = candles[k].high;
        if (candles[k].low < minL) minL = candles[k].low;
      }
      if (candles[i].high === maxH) H.push(i);
      if (candles[i].low === minL) L.push(i);
    }
    return { H, L };
  }

  function detectBOS(candles) {
    if (candles.length < 10) return 'none';
    const { H, L } = detectSwings(candles);
    const last = candles[candles.length - 1].close;
    if (H.length && last > candles[H[H.length - 1]].high) return 'bullish';
    if (L.length && last < candles[L[L.length - 1]].low) return 'bearish';
    return 'none';
  }

  function detectCHoCH(candles) {
    if (candles.length < 15) return 'none';
    const { H, L } = detectSwings(candles);
    const last = candles[candles.length - 1].close;
    if (H.length >= 2 && candles[H[H.length - 1]].high < candles[H[H.length - 2]].high) {
      if (last > candles[H[H.length - 2]].high) return 'bullish';
    }
    if (L.length >= 2 && candles[L[L.length - 1]].low > candles[L[L.length - 2]].low) {
      if (last < candles[L[L.length - 2]].low) return 'bearish';
    }
    return 'none';
  }

  function detectBOSEvents(candles) {
    const events = [];
    const { H, L } = detectSwings(candles);
    for (let i = 1; i < H.length; i++) {
      const sh = candles[H[i - 1]].high;
      for (let j = H[i - 1] + 1; j < candles.length; j++) {
        if (candles[j].close > sh) { events.push({ idx: j, type: 'bullish', price: candles[j].high }); break; }
      }
    }
    for (let i = 1; i < L.length; i++) {
      const sl = candles[L[i - 1]].low;
      for (let j = L[i - 1] + 1; j < candles.length; j++) {
        if (candles[j].close < sl) { events.push({ idx: j, type: 'bearish', price: candles[j].low }); break; }
      }
    }
    return events.slice(-4);
  }

  function detectCHoCHEvents(candles) {
    const events = [];
    const { H, L } = detectSwings(candles);
    for (let i = 1; i < H.length; i++) {
      if (candles[H[i]].high < candles[H[i - 1]].high) {
        for (let j = H[i] + 1; j < candles.length; j++) {
          if (candles[j].close > candles[H[i - 1]].high) { events.push({ idx: j, type: 'bullish', price: candles[j].high }); break; }
        }
      }
    }
    for (let i = 1; i < L.length; i++) {
      if (candles[L[i]].low > candles[L[i - 1]].low) {
        for (let j = L[i] + 1; j < candles.length; j++) {
          if (candles[j].close < candles[L[i - 1]].low) { events.push({ idx: j, type: 'bearish', price: candles[j].low }); break; }
        }
      }
    }
    return events.slice(-4);
  }

  function detectOrderBlocks(candles, maxCount = 6) {
    const obs = [];
    for (let i = 2; i < candles.length - 1; i++) {
      const c = candles[i], n = candles[i + 1];
      if (c.close < c.open && n.close > c.high) obs.push({ type: 'bull', top: c.open, bottom: c.low, idx: i, tested: false });
      if (c.close > c.open && n.close < c.low) obs.push({ type: 'bear', top: c.high, bottom: c.close, idx: i, tested: false });
    }
    if (!candles.length) return [];
    const last = candles[candles.length - 1];
    obs.forEach(ob => {
      if (ob.type === 'bull' && last.low <= ob.top && last.low >= ob.bottom) ob.tested = true;
      if (ob.type === 'bear' && last.high >= ob.bottom && last.high <= ob.top) ob.tested = true;
    });
    return maxCount > 0 ? obs.slice(-maxCount) : obs;
  }

  function fvgPriority(z) {
    const st = z.status === 'RETESTED' ? 400 : z.zoneType === 'IFVG' ? 300 : z.status === 'OPEN' ? 200 : z.status === 'PARTIAL' ? 100 : 0;
    return st + (z.strength || 0) + z.idx * 0.01;
  }

  function zonesOverlapRatio(a, b) {
    const inter = Math.max(0, Math.min(a.top, b.top) - Math.max(a.bottom, b.bottom));
    const minH = Math.max(0.01, Math.min(a.top - a.bottom, b.top - b.bottom));
    return inter / minH;
  }

  function selectVisibleFVGZones(zones, atr) {
    const candidates = zones
      .filter(z => z.status !== 'FILLED')
      .filter(z => z.status === 'OPEN' || z.zoneType === 'IFVG')
      .sort((a, b) => fvgPriority(b) - fvgPriority(a));
    const selected = [];
    for (const z of candidates) {
      const conflicts = selected.some(s =>
        zonesOverlapRatio(z, s) > 0.5 ||
        Math.abs(((z.top + z.bottom) / 2) - ((s.top + s.bottom) / 2)) < atr * 0.25
      );
      if (!conflicts) selected.push(z);
    }
    const bySide = { bull: null, bear: null };
    selected.forEach(z => {
      if (!bySide[z.type] || fvgPriority(z) > fvgPriority(bySide[z.type])) bySide[z.type] = z;
    });
    return [bySide.bull, bySide.bear].filter(Boolean).sort((a, b) => a.idx - b.idx);
  }

  function detectFVGs(candles) {
    const zones = [];
    const atr = calcATR(candles, 14) || 1;
    const minGap = atr * 0.15;
    const minRange = atr * 0.65;
    for (let i = 2; i < candles.length; i++) {
      const p = candles[i - 2], c = candles[i], mid = candles[i - 1];
      const body = Math.abs(mid.close - mid.open);
      const range = Math.max(mid.high - mid.low, 0.01);
      const volSliceStart = Math.max(0, i - 11);
      let volSum = 0;
      const volCnt = Math.max(1, (i - 1) - volSliceStart);
      for (let k = volSliceStart; k < i - 1; k++) volSum += candles[k].volume || 0;
      const volAvg = volSum / volCnt;

      let zone = null;
      if (c.low > p.high && mid.close > mid.open) zone = { type: 'bull', originalType: 'bull', zoneType: 'FVG', top: c.low, bottom: p.high, idx: i };
      if (c.high < p.low && mid.close < mid.open) zone = { type: 'bear', originalType: 'bear', zoneType: 'FVG', top: p.low, bottom: c.high, idx: i };
      if (!zone) continue;

      const gap = Math.abs(zone.top - zone.bottom);
      const displacement = body / range;
      const volBoost = volAvg > 0 && mid.volume > volAvg * 1.15;
      zone.strength = Math.round(Math.min(100, (gap / atr) * 45 + displacement * 35 + (volBoost ? 20 : 0)));
      if (gap < minGap || displacement < 0.55 || range < minRange) continue;
      const next1 = candles[i + 1], next2 = candles[i + 2];
      if (zone.type === 'bull' && ((next1 && next1.low <= zone.bottom) || (next2 && next2.low <= zone.bottom))) continue;
      if (zone.type === 'bear' && ((next1 && next1.high >= zone.top) || (next2 && next2.high >= zone.top))) continue;

      zone.status = 'OPEN';
      zone.filledAt = null;
      zone.invertedAt = null;
      zone.retestedAt = null;
      zone.retestIdx = null;

      for (let j = i + 1; j < candles.length; j++) {
        const x = candles[j];
        const touched = x.low <= zone.top && x.high >= zone.bottom;
        if (touched && zone.status === 'OPEN') zone.status = 'PARTIAL';
        const xBody = Math.abs(x.close - x.open);
        const xRange = Math.max(x.high - x.low, 0.01);
        const strongBreak = xBody / xRange >= 0.45 || xRange >= atr * 0.7;

        if (zone.zoneType === 'FVG' && zone.type === 'bull') {
          if (x.low <= zone.bottom && zone.status !== 'INVERTED' && zone.status !== 'RETESTED') {
            zone.status = 'FILLED';
            zone.filledAt = j;
          }
          if (x.close < zone.bottom && strongBreak) {
            zone.type = 'bear';
            zone.zoneType = 'IFVG';
            zone.status = 'INVERTED';
            zone.invertedAt = j;
          }
        } else if (zone.zoneType === 'FVG' && zone.type === 'bear') {
          if (x.high >= zone.top && zone.status !== 'INVERTED' && zone.status !== 'RETESTED') {
            zone.status = 'FILLED';
            zone.filledAt = j;
          }
          if (x.close > zone.top && strongBreak) {
            zone.type = 'bull';
            zone.zoneType = 'IFVG';
            zone.status = 'INVERTED';
            zone.invertedAt = j;
          }
        } else if (zone.zoneType === 'IFVG') {
          const midline = (zone.top + zone.bottom) / 2;
          const bullReject = zone.type === 'bull' && touched && x.close > midline && x.close > x.open && x.low <= zone.top;
          const bearReject = zone.type === 'bear' && touched && x.close < midline && x.close < x.open && x.high >= zone.bottom;
          if ((bullReject || bearReject) && j > zone.invertedAt) {
            zone.status = 'RETESTED';
            zone.retestedAt = j;
            zone.retestIdx = j;
            break;
          }
        }
      }
      zones.push(zone);
    }
    return selectVisibleFVGZones(zones, atr);
  }

  function isVolSpike(candles, period = 20) {
    if (candles.length < period + 1) return false;
    const avg = candles.slice(-period - 1, -1).reduce((s, c) => s + c.volume, 0) / period;
    return candles[candles.length - 1].volume > avg * 1.5;
  }

  function htfBias(candles15) {
    if (!candles15 || candles15.length < 50) return 'neutral';
    const c = candles15.map(x => x.close);
    const e21 = calcEMA(c, 21), e50 = calcEMA(c, 50);
    const last = c[c.length - 1], l21 = e21[e21.length - 1], l50 = e50[e50.length - 1];
    if (l21 && l50) {
      if (last > l21 && l21 > l50) return 'bullish';
      if (last < l21 && l21 < l50) return 'bearish';
    }
    return 'neutral';
  }

  function scoreSignal(candles, ema21, ema50, vwap, rsi, macd, bos, choch, htf, volSpike, opts = {}) {
    if (candles.length < 2) return { score: 0, direction: 'WAIT', reason: [], bullScore: 0, bearScore: 0 };
    const close = candles[candles.length - 1].close;
    let bull = 0, bear = 0;
    const reason = [];
    const tf = opts.tf;
    const useVwap = !(opts.skipVwap || tf === 'day') && Array.isArray(vwap) && vwap.length > 0;
    const e21 = ema21[ema21.length - 1], e50 = ema50[ema50.length - 1];
    if (e21 && e50) {
      if (close > e21 && e21 > e50) { bull += 2; reason.push('Price > EMA21 > EMA50 ✓'); }
      else if (close < e21 && e21 < e50) { bear += 2; reason.push('Price < EMA21 < EMA50 ✓'); }
    }
    const vw = useVwap ? vwap[vwap.length - 1] : null;
    if (vw != null && Number.isFinite(vw)) {
      if (close > vw) { bull += 1; reason.push('Above VWAP ✓'); }
      else { bear += 1; reason.push('Below VWAP ✓'); }
    }
    const r = rsi[rsi.length - 1];
    if (r != null) {
      if (r > 55) { bull += 1; reason.push(`RSI ${r.toFixed(0)} bullish`); }
      else if (r < 45) { bear += 1; reason.push(`RSI ${r.toFixed(0)} bearish`); }
    }
    const mh = macd.hist[macd.hist.length - 1], mhp = macd.hist[macd.hist.length - 2];
    if (mh != null) {
      if (mh > 0 && mhp < 0) { bull += 2; reason.push('MACD bullish crossover ✓'); }
      else if (mh < 0 && mhp > 0) { bear += 2; reason.push('MACD bearish crossover ✓'); }
      else if (mh > 0) { bull += 1; reason.push('MACD positive'); }
      else { bear += 1; reason.push('MACD negative'); }
    }
    if (choch === 'bullish') { bull += 2; reason.push('CHoCH bullish ✓'); }
    else if (choch === 'bearish') { bear += 2; reason.push('CHoCH bearish ✓'); }
    if (bos === 'bullish') { bull += 1; reason.push('BOS bullish ✓'); }
    else if (bos === 'bearish') { bear += 1; reason.push('BOS bearish ✓'); }
    if (tf !== 'day' && tf !== 15) {
      if (htf === 'bullish') { bull += 2; reason.push('15m HTF bullish ✓'); }
      else if (htf === 'bearish') { bear += 2; reason.push('15m HTF bearish ✓'); }
    }
    if (volSpike) {
      if (bull > bear) { bull += 1; reason.push('Volume spike (bull conf)'); }
      else { bear += 1; reason.push('Volume spike (bear conf)'); }
    }
    const maxScore = useVwap ? SCORE_MAX : Math.max(1, SCORE_MAX - 1);
    let direction = 'WAIT', score = 0;
    if (bull >= 5 && bull > bear) { direction = 'BUY'; score = Math.min(10, Math.round((bull / maxScore) * 10)); }
    else if (bear >= 5 && bear > bull) { direction = 'SELL'; score = Math.min(10, Math.round((bear / maxScore) * 10)); }
    return { score, direction, reason, bullScore: bull, bearScore: bear };
  }

  function calcTPSL(candles, direction, obs) {
    const last = candles[candles.length - 1];
    const atr = Math.max(calcATR(candles, 14) || 0, (last.close || 1) * 0.002);
    const minRisk = atr * 0.5;
    let tp, sl;
    if (direction === 'BUY') {
      sl = last.close - atr * 1.5;
      tp = last.close + atr * 2.5;
      const bOB = (obs || []).filter(o => o.type === 'bull' && !o.tested && o.top < last.close).sort((a, b) => b.top - a.top)[0];
      if (bOB) sl = Math.max(sl, Math.min(bOB.bottom, last.close - minRisk));
    } else {
      sl = last.close + atr * 1.5;
      tp = last.close - atr * 2.5;
      const bOB = (obs || []).filter(o => o.type === 'bear' && !o.tested && o.bottom > last.close).sort((a, b) => a.bottom - b.bottom)[0];
      if (bOB) sl = Math.min(sl, Math.max(bOB.top, last.close + minRisk));
    }
    return { entry: last.close.toFixed(2), tp: tp.toFixed(2), sl: sl.toFixed(2) };
  }

  function optionSymbolForApi(symbol) {
    return ({ NIFTY50: 'NIFTY', BANKNIFTY: 'BANKNIFTY', FINNIFTY: 'FINNIFTY' }[symbol] || symbol).toUpperCase();
  }

  function strikeStepForSymbol(symbol, spotPrice = 0, ivMap = null) {
    if (symbol === 'BANKNIFTY') return 100;
    if (symbol === 'NIFTY50' || symbol === 'FINNIFTY') return 50;
    if (ivMap) {
      if (Number.isFinite(ivMap._strikeStep) && ivMap._strikeStep > 0) {
        return ivMap._strikeStep;
      }
      const keys = Object.keys(ivMap).map(Number).filter(Number.isFinite).sort((a, b) => a - b);
      if (keys.length >= 2) {
        let minDiff = Infinity;
        for (let k = 1; k < keys.length; k++) {
          const d = Math.round((keys[k] - keys[k - 1]) * 1000) / 1000;
          if (d > 0 && d < minDiff) minDiff = d;
        }
        if (Number.isFinite(minDiff) && minDiff > 0) return minDiff;
      }
    }
    if (spotPrice > 3000) return 100;
    if (spotPrice > 1500) return 50;
    if (spotPrice > 600) return 20;
    if (spotPrice > 250) return 10;
    if (spotPrice > 100) return 5;
    if (spotPrice > 40) return 2.5;
    if (spotPrice > 15) return 1;
    return 0.5;
  }

  function nearestStrike(price, symbol, ivMap = null) {
    const step = strikeStepForSymbol(symbol, price, ivMap);
    return Math.round(price / step) * step;
  }

  function fmtPrice(v) {
    return Number.isFinite(v) ? Number(v).toFixed(2) : '—';
  }

  function formatOICount(oiChange) {
    if (!oiChange) return '±—';
    const abs = Math.abs(oiChange);
    const sign = oiChange > 0 ? '+' : '';
    if (abs >= 100000) return `${sign}${(oiChange / 100000).toFixed(1)}L`;
    if (abs >= 1000) return `${sign}${(oiChange / 1000).toFixed(1)}k`;
    return `${sign}${oiChange}`;
  }

  class WallStrengthDetector {
    constructor(windowSize = 20) {
      this.window = windowSize;
      this.history = {};
    }
    _key(symbol, strike, optType) { return `${symbol}_${strike}_${optType}`; }
    _zscore(value, arr) {
      if (arr.length < 3) return 0;
      const mean = arr.reduce((s, v) => s + v, 0) / arr.length;
      const std = Math.sqrt(arr.reduce((s, v) => s + (v - mean) ** 2, 0) / arr.length);
      return std === 0 ? 0 : (value - mean) / std;
    }
    classify(symbol, strike, optType, spot, strikeGap, oi, oiPrev, volume, iv = null, ivPrev = null) {
      if (!oiPrev || oiPrev <= 0 || !oi || oi <= 0) return null;
      const oiChgPct = ((oi - oiPrev) / oiPrev) * 100;
      const volOiRatio = volume > 0 ? volume / oi : 0;
      const hasIv = iv > 0 && ivPrev > 0;
      const ivChgPct = hasIv ? ((iv - ivPrev) / ivPrev) * 100 : null;
      const key = this._key(symbol, strike, optType);
      if (!this.history[key]) this.history[key] = { oi_chg: [], vol_oi: [], iv_chg: [] };
      const h = this.history[key];
      h.oi_chg.push(oiChgPct); if (h.oi_chg.length > this.window) h.oi_chg.shift();
      h.vol_oi.push(volOiRatio); if (h.vol_oi.length > this.window) h.vol_oi.shift();
      if (ivChgPct !== null) {
        h.iv_chg.push(ivChgPct); if (h.iv_chg.length > this.window) h.iv_chg.shift();
      }
      const zOi = this._zscore(oiChgPct, h.oi_chg);
      const zVolOi = this._zscore(volOiRatio, h.vol_oi);
      const zIv = ivChgPct !== null && h.iv_chg.length >= 3 ? this._zscore(ivChgPct, h.iv_chg) : null;
      const tested = strikeGap > 0 && Math.abs(strike - spot) < strikeGap * 0.5;
      const wallScore = zIv !== null
        ? 0.45 * zOi - 0.30 * zIv - 0.15 * zVolOi - 0.10 * (tested ? 1 : 0)
        : 0.55 * zOi - 0.25 * zVolOi - 0.20 * (tested ? 1 : 0);
      let state, emoji;
      if (wallScore >= 0.6) { state = 'STRENGTHENING'; emoji = '✅'; }
      else if (wallScore >= 0.0) { state = 'HOLDING'; emoji = '🟡'; }
      else if (wallScore >= -0.6) { state = 'SOFTENING'; emoji = '⚠️'; }
      else { state = 'WEAKENING'; emoji = '🔴'; }
      return {
        symbol, strike, optType,
        oiChgPct: +oiChgPct.toFixed(2),
        oiChg: Math.round(oi - oiPrev),
        volOiRatio: +volOiRatio.toFixed(4),
        ivChgPct: ivChgPct !== null ? +ivChgPct.toFixed(2) : null,
        zOi: +zOi.toFixed(2),
        zVolOi: +zVolOi.toFixed(2),
        zIv: zIv !== null ? +zIv.toFixed(2) : null,
        wallTested: tested,
        wallScore: +wallScore.toFixed(3),
        ivActive: zIv !== null,
        state, emoji
      };
    }
    reset() { this.history = {}; }
  }

  function computeOptionRisk(candles, i, side, setup, atr, e21, vw, sweepIdx) {
    const c = candles[i];
    const entry = c.close;
    let stop, target1, target2;
    const swingCandle = sweepIdx >= 0 ? candles[sweepIdx] : null;
    const recent = candles.slice(Math.max(0, i - 8), i + 1);

    if (side === 'CE') {
      const recentLow = Math.min(...recent.map(x => x.low));
      stop = setup === 'REVERSAL_SWEEP' && swingCandle ? Math.min(swingCandle.low, c.low) - atr * 0.25 : recentLow - atr * 0.35;
      const reclaimTarget = Math.max(e21 || entry, vw || entry);
      target1 = setup === 'REVERSAL_SWEEP' && reclaimTarget > entry ? reclaimTarget : entry + atr * 1.0;
      target2 = entry + atr * (setup === 'REVERSAL_SWEEP' ? 1.8 : 2.4);
      if (target1 >= target2) target1 = entry + (target2 - entry) * 0.55;
    } else {
      const recentHigh = Math.max(...recent.map(x => x.high));
      stop = setup === 'REVERSAL_SWEEP' && swingCandle ? Math.max(swingCandle.high, c.high) + atr * 0.25 : recentHigh + atr * 0.35;
      const reclaimTarget = Math.min(e21 || entry, vw || entry);
      target1 = setup === 'REVERSAL_SWEEP' && reclaimTarget < entry ? reclaimTarget : entry - atr * 1.0;
      target2 = entry - atr * (setup === 'REVERSAL_SWEEP' ? 1.8 : 2.4);
      if (target1 <= target2) target1 = entry - (entry - target2) * 0.55;
    }

    const risk = Math.abs(entry - stop);
    const reward = Math.abs(target2 - entry);
    return {
      entry, stop, target: target2, target1, target2,
      rr: risk > 0 ? reward / risk : 0,
      stopAtr: atr > 0 ? risk / atr : 99
    };
  }

  function scoreOptionSetup(ctx) {
    const {
      side, setup, c, p, e21, vw, atr, adx, pdi, mdi, pdiPrev, mdiPrev,
      volSpike, volStrong, oiChangePct, hasOI, validSweep, momentum, bbReversal,
      priceUp, priceDown, risk
    } = ctx;
    const isCE = side === 'CE';
    const scoreNotes = [];
    let score = 0;

    if (validSweep) { score += 20; scoreNotes.push('liquidity sweep'); }
    if (bbReversal) { score += 14; scoreNotes.push('BB rejection'); }
    if (momentum) { score += setup === 'CONTINUATION' ? 18 : 10; scoreNotes.push('momentum break'); }
    if ((isCE && priceUp) || (!isCE && priceDown)) score += 6;

    if (volStrong) { score += 14; scoreNotes.push('strong volume'); }
    else if (volSpike) { score += 10; scoreNotes.push('volume spike'); }
    if (!hasOI) score += 3;
    else if (Math.abs(oiChangePct) > 0.5) score += 5;
    if (hasOI && oiChangePct > 0) { score += 5; scoreNotes.push('OI buildup'); }

    const diAligned = isCE ? pdi > mdi : mdi > pdi;
    const diRising = isCE ? pdi > (pdiPrev || 0) : mdi > (mdiPrev || 0);
    const diGap = Math.abs((pdi || 0) - (mdi || 0));
    const adxVal = adx || 0;
    if (adxVal > 25) score += 10;
    else if (adxVal > 20) score += 8;
    else if (adxVal > 15) score += 5;

    if (setup === 'CONTINUATION') {
      if (diAligned) { score += 8; scoreNotes.push(isCE ? '+DI lead' : '-DI lead'); }
      if (diRising) score += 4;
    } else {
      if (diAligned) score += 6;
      else if (diGap < 8) score += 4;
      if (diRising) score += 3;
      if (adxVal > 35 && !diAligned && diGap > 12) score -= 10;
    }

    const aboveEma = e21 && c.close > e21;
    const belowEma = e21 && c.close < e21;
    const aboveVwap = vw && c.close > vw;
    const belowVwap = vw && c.close < vw;
    const reclaimedEma = e21 && ((isCE && p.close < e21 && c.close > e21) || (!isCE && p.close > e21 && c.close < e21));
    const reclaimedVwap = vw && ((isCE && p.close < vw && c.close > vw) || (!isCE && p.close > vw && c.close < vw));
    const alignedEma = isCE ? aboveEma : belowEma;
    const alignedVwap = isCE ? aboveVwap : belowVwap;

    if (setup === 'CONTINUATION') {
      if (alignedEma) score += 7;
      if (alignedVwap) score += 8;
      if (!alignedEma && !alignedVwap) score -= 8;
    } else {
      if (reclaimedEma) { score += 7; scoreNotes.push('EMA reclaim'); }
      if (reclaimedVwap) { score += 8; scoreNotes.push('VWAP reclaim'); }
      if (alignedEma) score += 3;
      if (alignedVwap) score += 3;
      const farFromMean = atr > 0 && e21 && vw && Math.min(Math.abs(c.close - e21), Math.abs(c.close - vw)) > atr * 1.8;
      if (farFromMean && !reclaimedEma && !reclaimedVwap) score -= 5;
    }

    if (risk.rr >= 2.2) score += 10;
    else if (risk.rr >= 1.8) score += 8;
    else if (risk.rr >= 1.4) score += 4;
    else score -= 12;
    if (risk.stopAtr > 1.6) score -= 8;
    if (isAfterIntradayCutoff(c.timestamp)) score -= 8;

    return { score: Math.round(Math.max(0, Math.min(100, score))), scoreNotes };
  }

  /**
   * Computes active CE/PE walls at candle index i in O(OB_count) time using precomputed allOBs.
   * Marks walls backed by real option-chain OI with `isOI: true`, and OB fallbacks with `isOI: false`.
   */
  function detectActiveWallsAt(candles, i, symbol, ivMap, precomputedOBs, breachedOBs) {
    const spot = candles[i].close;
    const step = strikeStepForSymbol(symbol, spot, ivMap);
    let oiCeWall = null;
    let oiPeWall = null;

    if (ivMap && Object.keys(ivMap).length > 0) {
      let maxCeOi = 0, ceStrike = 0;
      let maxPeOi = 0, peStrike = 0;
      const maxRange = step * 15;
      for (const strStrike of Object.keys(ivMap)) {
        const strike = parseFloat(strStrike);
        if (!Number.isFinite(strike) || Math.abs(strike - spot) > maxRange) continue;
        const data = ivMap[strStrike];
        if (strike >= spot && (data.ceOi || 0) > maxCeOi) { maxCeOi = data.ceOi; ceStrike = strike; }
        if (strike <= spot && (data.peOi || 0) > maxPeOi) { maxPeOi = data.peOi; peStrike = strike; }
      }
      const band = step * 0.15;
      if (ceStrike > 0) {
        oiCeWall = {
          type: 'bear', top: ceStrike + band, bottom: ceStrike - band,
          idx: 'oi_' + ceStrike, isOI: true, strike: ceStrike, oi: maxCeOi
        };
      }
      if (peStrike > 0) {
        oiPeWall = {
          type: 'bull', top: peStrike + band, bottom: peStrike - band,
          idx: 'oi_' + peStrike, isOI: true, strike: peStrike, oi: maxPeOi
        };
      }
    }

    let closestBearOB = null;
    let closestBullOB = null;
    const obList = precomputedOBs || [];
    for (let k = obList.length - 1; k >= 0; k--) {
      const ob = obList[k];
      if (ob.idx >= i || breachedOBs.has(ob.idx)) continue;
      if (ob.type === 'bear' && ob.top >= spot) {
        if (!closestBearOB || ob.bottom < closestBearOB.bottom) closestBearOB = ob;
      } else if (ob.type === 'bull' && ob.bottom <= spot) {
        if (!closestBullOB || ob.top > closestBullOB.top) closestBullOB = ob;
      }
    }

    const ceWall = oiCeWall || (closestBearOB ? { ...closestBearOB, isOI: false } : null);
    const peWall = oiPeWall || (closestBullOB ? { ...closestBullOB, isOI: false } : null);
    return { ceWall, peWall };
  }

  function evaluateWallStatus(c, p, wall, side, strongVol, ctx) {
    if (!wall) return null;
    const { symbol = 'UNKNOWN', ivMap = null, wallDetector = null } = ctx || {};
    const body = Math.abs(c.close - c.open);
    const upperWick = c.high - Math.max(c.close, c.open);
    const lowerWick = Math.min(c.close, c.open) - c.low;
    const touchedCE = c.high >= wall.bottom;
    const touchedPE = c.low <= wall.top;
    const rejectedCE = touchedCE && c.close < wall.bottom && body > 0 && upperWick >= body * 1.3;
    const rejectedPE = touchedPE && c.close > wall.top && body > 0 && lowerWick >= body * 1.3;
    const breachedCE = c.close > wall.bottom;
    const breachedPE = c.close < wall.top;

    // Only use Z-score detector when wall is backed by real option-chain OI or candle OI
    const strikeGap = strikeStepForSymbol(symbol, c.close, ivMap);
    const strike = wall.isOI ? wall.strike : nearestStrike((wall.top + wall.bottom) / 2, symbol, ivMap);
    const ivEntry = ivMap?.[strike];
    const ivPrev = ivEntry?._prev ?? null;

    let oi = 0, oiPrev = 0;
    if (wall.isOI && ivEntry) {
      oi = side === 'CE' ? (ivEntry.ceOi ?? 0) : (ivEntry.peOi ?? 0);
      oiPrev = side === 'CE' ? (ivEntry.ceOiPrev ?? (oi - (ivEntry.ceDelta || 0))) : (ivEntry.peOiPrev ?? (oi - (ivEntry.peDelta || 0)));
    } else if (c.oi > 0 && p.oi > 0) {
      oi = c.oi;
      oiPrev = p.oi;
    }

    const iv = side === 'CE' ? (ivEntry?.ceIv ?? 0) : (ivEntry?.peIv ?? 0);
    const ivPrevVal = side === 'CE' ? (ivPrev?.ceIv ?? 0) : (ivPrev?.peIv ?? 0);
    const det = wallDetector ? wallDetector.classify(symbol, strike, side, c.close, strikeGap, oi, oiPrev, c.volume ?? 0, iv, ivPrevVal) : null;
    const isWeak = det ? (det.state === 'WEAKENING' || det.state === 'SOFTENING') : false;
    const ivTag = det?.ivActive ? ' [IV✓]' : '';
    const oiBadgeTxt = (wall.isOI && ivEntry)
      ? formatOICount(side === 'CE' ? ivEntry.ceDelta : ivEntry.peDelta)
      : (det ? formatOICount(det.oiChg) : '±—');

    if (side === 'CE') {
      if (det) {
        return {
          type: isWeak ? 'ce_wall_weakening' : 'ce_wall_strengthening',
          label: `${wall.isOI ? 'CE WALL' : 'BEAR OB'} ${det.emoji} ${det.state}${ivTag} | OI: ${oiBadgeTxt}`,
          wallScore: det.wallScore,
          wallState: det.state
        };
      }
      if (!wall.isOI) {
        if (breachedCE || (touchedCE && !rejectedCE)) return { type: 'ce_wall_weakening', label: 'BEAR OB WEAKENING', wallScore: null, wallState: 'WEAKENING' };
        if (rejectedCE && strongVol) return { type: 'ce_wall_strengthening', label: 'BEAR OB HOLDING', wallScore: null, wallState: 'HOLDING' };
        return null;
      }
      const fbLabel = (txt) => `${txt} | ΔOI: ${oiBadgeTxt}`;
      if (breachedCE || (touchedCE && !rejectedCE)) return { type: 'ce_wall_weakening', label: fbLabel('CE WALL WEAKENING 🔴'), wallScore: null, wallState: 'WEAKENING' };
      if (rejectedCE && strongVol) return { type: 'ce_wall_strengthening', label: fbLabel('CE WALL HOLDING 🟡'), wallScore: null, wallState: 'HOLDING' };
    }

    if (side === 'PE') {
      if (det) {
        return {
          type: isWeak ? 'pe_wall_weakening' : 'pe_wall_strengthening',
          label: `${wall.isOI ? 'PE WALL' : 'BULL OB'} ${det.emoji} ${det.state}${ivTag} | OI: ${oiBadgeTxt}`,
          wallScore: det.wallScore,
          wallState: det.state
        };
      }
      if (!wall.isOI) {
        if (breachedPE || (touchedPE && !rejectedPE)) return { type: 'pe_wall_weakening', label: 'BULL OB WEAKENING', wallScore: null, wallState: 'WEAKENING' };
        if (rejectedPE && strongVol) return { type: 'pe_wall_strengthening', label: 'BULL OB HOLDING', wallScore: null, wallState: 'HOLDING' };
        return null;
      }
      const fbLabel = (txt) => `${txt} | ΔOI: ${oiBadgeTxt}`;
      if (breachedPE || (touchedPE && !rejectedPE)) return { type: 'pe_wall_weakening', label: fbLabel('PE WALL WEAKENING 🔴'), wallScore: null, wallState: 'WEAKENING' };
      if (rejectedPE && strongVol) return { type: 'pe_wall_strengthening', label: fbLabel('PE WALL HOLDING 🟡'), wallScore: null, wallState: 'HOLDING' };
    }
    return null;
  }

  function detectOptionsSignals(candles, ema9, ema21, vwap, bb, adxDi, obs, fvgs, ctx = {}) {
    const { symbol = 'UNKNOWN', ivMap = null, wallDetector = null } = ctx;
    const events = [];
    let currentTrade = null;
    const breachedOBs = new Set();
    const flippedWalls = [];
    let ceBreak = { score: 0, idx: null };
    let peBreak = { score: 0, idx: null };

    if (!candles || candles.length < 21) {
      return { events, flippedWalls, breachedOBs, liveCeWall: null, livePeWall: null };
    }

    const { H: allH, L: allL } = detectSwings(candles, 3);
    const atrSeries = calcATRSeries(candles, 14);
    const allOBs = detectOrderBlocks(candles, 0);

    // Prefix volume sums for O(1) rolling 10-bar volume average
    const volPrefix = new Array(candles.length + 1).fill(0);
    for (let k = 0; k < candles.length; k++) volPrefix[k + 1] = volPrefix[k] + (candles[k].volume || 0);
    const avgVolWindow = (endExcl, len = 10) => {
      const start = Math.max(0, endExcl - len);
      const count = Math.max(1, endExcl - start);
      return (volPrefix[endExcl] - volPrefix[start]) / count;
    };

    const isHammer = candle => {
      const body = Math.abs(candle.close - candle.open);
      const lowerWick = Math.min(candle.close, candle.open) - candle.low;
      const upperWick = candle.high - Math.max(candle.close, candle.open);
      return body > 0 && lowerWick >= body * 2 && upperWick <= body * 0.5;
    };
    const isInvertedHammer = candle => {
      const body = Math.abs(candle.close - candle.open);
      const upperWick = candle.high - Math.max(candle.close, candle.open);
      const lowerWick = Math.min(candle.close, candle.open) - candle.low;
      return body > 0 && upperWick >= body * 2 && lowerWick <= body * 0.5;
    };

    let lastBullishSweep = -1;
    let lastBearishSweep = -1;
    let prevWallState = { ceWall: null, peWall: null };
    let prevCeStatus = null;
    let prevPeStatus = null;

    for (let i = 20; i < candles.length; i++) {
      const c = candles[i];
      const p = candles[i - 1];
      const e9 = ema9?.[i] ?? null;

      const prevBullishWallHammer = prevWallState.peWall && isHammer(p) && p.high <= prevWallState.peWall.bottom + (p.high - p.low) * 0.5;
      const prevBearishWallHammer = prevWallState.ceWall && isInvertedHammer(p) && p.low >= prevWallState.ceWall.top - (p.high - p.low) * 0.5;

      let lastHIdx = -1, lastLIdx = -1;
      for (let h = allH.length - 1; h >= 0; h--) {
        if (allH[h] <= i - 3 && allH[h] > i - 50) { lastHIdx = allH[h]; break; }
      }
      for (let l = allL.length - 1; l >= 0; l--) {
        if (allL[l] <= i - 3 && allL[l] > i - 50) { lastLIdx = allL[l]; break; }
      }

      let sweepMarked = false;
      const sweepCandleBody = Math.abs(c.close - c.open);
      const avgVolSweep = avgVolWindow(i, 10);
      const sweepHasVolume = c.volume >= avgVolSweep * 0.8;

      if (lastLIdx !== -1) {
        const swingLow = candles[lastLIdx].low;
        if (c.low < swingLow && c.close > swingLow && p.close >= swingLow) {
          const lowerWick = Math.min(c.open, c.close) - c.low;
          const wickBodyOk = sweepCandleBody === 0 || lowerWick >= sweepCandleBody * 1.5;
          if (wickBodyOk && sweepHasVolume) {
            for (let j = events.length - 1; j >= 0; j--) {
              if (events[j].type === 'bull_sweep' && events[j].levelIdx === lastLIdx) events.splice(j, 1);
            }
            lastBullishSweep = i;
            events.push({ idx: i, type: 'bull_sweep', price: c.low - (c.high - c.low) * 0.3, label: '🧹 SWEEP', levelIdx: lastLIdx });
            sweepMarked = true;
          }
        }
      }

      if (lastHIdx !== -1 && !sweepMarked) {
        const swingHigh = candles[lastHIdx].high;
        if (c.high > swingHigh && c.close < swingHigh && p.close <= swingHigh) {
          const upperWick = c.high - Math.max(c.open, c.close);
          const wickBodyOk = sweepCandleBody === 0 || upperWick >= sweepCandleBody * 1.5;
          if (wickBodyOk && sweepHasVolume) {
            for (let j = events.length - 1; j >= 0; j--) {
              if (events[j].type === 'bear_sweep' && events[j].levelIdx === lastHIdx) events.splice(j, 1);
            }
            lastBearishSweep = i;
            events.push({ idx: i, type: 'bear_sweep', price: c.high + (c.high - c.low) * 0.3, label: '🧹 SWEEP', levelIdx: lastHIdx });
          }
        }
      }

      for (let j = events.length - 1; j >= 0; j--) {
        const e = events[j];
        if (e.type === 'bull_sweep' && i > e.idx) {
          const sCandle = candles[e.idx];
          const bodyBottom = Math.min(sCandle.open, sCandle.close);
          const sWick = bodyBottom - sCandle.low;
          if (c.close < sCandle.low) {
            if (lastBullishSweep === e.idx) lastBullishSweep = -1;
            if (i <= e.idx + 2) events.splice(j, 1);
            continue;
          }
          if (i === e.idx + 1 && c.close < c.open && c.low <= bodyBottom - 0.6 * sWick) {
            if (lastBullishSweep === e.idx) lastBullishSweep = -1;
            events.splice(j, 1);
          }
        } else if (e.type === 'bear_sweep' && i > e.idx) {
          const sCandle = candles[e.idx];
          const bodyTop = Math.max(sCandle.open, sCandle.close);
          const sWick = sCandle.high - bodyTop;
          if (c.close > sCandle.high) {
            if (lastBearishSweep === e.idx) lastBearishSweep = -1;
            if (i <= e.idx + 2) events.splice(j, 1);
            continue;
          }
          if (i === e.idx + 1 && c.close > c.open && c.high >= bodyTop + 0.6 * sWick) {
            if (lastBearishSweep === e.idx) lastBearishSweep = -1;
            events.splice(j, 1);
          }
        }
      }

      const hasOI = c.oi != null && p.oi != null && p.oi > 0;
      const oiChangePct = hasOI ? ((c.oi - p.oi) / p.oi) * 100 : 0;
      const priceUp = c.close > p.close && c.close > c.open;
      const priceDown = c.close < p.close && c.close < c.open;
      const e21 = ema21[i];
      const vw = vwap?.[i];
      if (!e21) continue;

      const adx = adxDi?.adx?.[i] ?? null;
      const pdi = adxDi?.plusDI?.[i] ?? 0;
      const mdi = adxDi?.minusDI?.[i] ?? 0;
      const pdiPrev = adxDi?.plusDI?.[i - 1] ?? pdi;
      const mdiPrev = adxDi?.minusDI?.[i - 1] ?? mdi;
      const avgVol = avgVolWindow(i, 10);
      const volSpike = c.volume > avgVol * 1.2;
      const volStrong = c.volume > avgVol * 1.6;
      const strongWallVol = c.volume > avgVol * 1.2;

      const validBullishSweep = lastBullishSweep >= i - 8 && lastBullishSweep <= i;
      const validBearishSweep = lastBearishSweep >= i - 8 && lastBearishSweep <= i;
      const isMomentumDown = priceDown && volSpike && c.close < p.low;
      const isMomentumUp = priceUp && volSpike && c.close > p.high;
      const upperBB = bb?.upper?.[i - 1];
      const lowerBB = bb?.lower?.[i - 1];
      const bbReversalDown = upperBB && Math.max(c.high, p.high) >= upperBB && priceDown && volSpike;
      const bbReversalUp = lowerBB && Math.min(c.low, p.low) <= lowerBB && priceUp && volSpike;
      const oiSignificant = !hasOI || Math.abs(oiChangePct) > 0.5;
      const oiConfirmBull = !hasOI || oiChangePct > 0;
      const oiConfirmBear = !hasOI || oiChangePct < 0;

      const oiUnwinding = hasOI && oiChangePct < -0.2;
      const strongExitDown = priceDown && (oiUnwinding || isMomentumDown || bbReversalDown);
      const strongExitUp = priceUp && (oiUnwinding || isMomentumUp || bbReversalUp);
      const atr = atrSeries[i] || 1;
      const ceDIExit = mdi > pdi && mdi > (mdiPrev || 0) && (adx || 0) > 18;
      const peDIExit = pdi > mdi && pdi > (pdiPrev || 0) && (adx || 0) > 18;

      const curWalls = detectActiveWallsAt(candles, i, symbol, ivMap, allOBs, breachedOBs);
      const { ceWall, peWall } = curWalls;
      const wallCtx = { symbol, ivMap, wallDetector };
      const ceWallStatus = evaluateWallStatus(c, p, ceWall, 'CE', strongWallVol, wallCtx);
      const peWallStatus = evaluateWallStatus(c, p, peWall, 'PE', strongWallVol, wallCtx);

      if (ceWallStatus && (!prevCeStatus || prevCeStatus.type !== ceWallStatus.type)) {
        events.push({ idx: i, type: ceWallStatus.type, price: c.high + (c.high - c.low) * 0.5, label: ceWallStatus.label, reason: 'ce_wall_status', wallIdx: ceWall.idx });
      }
      if (peWallStatus && (!prevPeStatus || prevPeStatus.type !== peWallStatus.type)) {
        events.push({ idx: i, type: peWallStatus.type, price: c.low - (c.high - c.low) * 0.5, label: peWallStatus.label, reason: 'pe_wall_status', wallIdx: peWall.idx });
      }
      prevCeStatus = ceWallStatus;
      prevPeStatus = peWallStatus;
      prevWallState = curWalls;

      if (ceWall) {
        if (ceBreak.idx !== ceWall.idx) ceBreak = { score: 0, idx: ceWall.idx };
        if (c.close > ceWall.bottom && ceWallStatus?.wallScore != null && ceWallStatus.wallScore < -0.6) {
          ceBreak.score++;
          if (ceBreak.score === 1) {
            for (let j = events.length - 1; j >= 0; j--) {
              if (events[j].idx === i && events[j].reason === 'ce_wall_status') { events.splice(j, 1); break; }
            }
            events.push({ idx: i, type: 'ce_wall_breaking', price: ceWall.bottom, label: 'CE BREAKING ⚠️', reason: 'wall_break_warn', wallIdx: ceWall.idx });
          } else if (ceBreak.score >= 2) {
            for (let j = events.length - 1; j >= 0; j--) {
              if (events[j].idx === i && events[j].reason === 'ce_wall_status') { events.splice(j, 1); break; }
            }
            events.push({ idx: i, type: 'ce_wall_broken', price: ceWall.bottom, label: 'CE BREAK CONFIRMED ✗', reason: 'wall_broken', wallIdx: ceWall.idx });
            breachedOBs.add(ceWall.idx);
            const strike = nearestStrike((ceWall.top + ceWall.bottom) / 2, symbol, ivMap);
            flippedWalls.push({ type: 'ce_flip', level: ceWall.bottom, strike, startIdx: i });
            ceBreak = { score: 0, idx: null };
          }
        } else {
          ceBreak.score = 0;
        }
      } else {
        ceBreak = { score: 0, idx: null };
      }

      if (peWall) {
        if (peBreak.idx !== peWall.idx) peBreak = { score: 0, idx: peWall.idx };
        if (c.close < peWall.top && peWallStatus?.wallScore != null && peWallStatus.wallScore < -0.6) {
          peBreak.score++;
          if (peBreak.score === 1) {
            for (let j = events.length - 1; j >= 0; j--) {
              if (events[j].idx === i && events[j].reason === 'pe_wall_status') { events.splice(j, 1); break; }
            }
            events.push({ idx: i, type: 'pe_wall_breaking', price: peWall.top, label: 'PE BREAKING ⚠️', reason: 'wall_break_warn', wallIdx: peWall.idx });
          } else if (peBreak.score >= 2) {
            for (let j = events.length - 1; j >= 0; j--) {
              if (events[j].idx === i && events[j].reason === 'pe_wall_status') { events.splice(j, 1); break; }
            }
            events.push({ idx: i, type: 'pe_wall_broken', price: peWall.top, label: 'PE BREAK CONFIRMED ✗', reason: 'wall_broken', wallIdx: peWall.idx });
            breachedOBs.add(peWall.idx);
            const strike = nearestStrike((peWall.top + peWall.bottom) / 2, symbol, ivMap);
            flippedWalls.push({ type: 'pe_flip', level: peWall.top, strike, startIdx: i });
            peBreak = { score: 0, idx: null };
          }
        } else {
          peBreak.score = 0;
        }
      } else {
        peBreak = { score: 0, idx: null };
      }

      const ceWallHit = currentTrade?.side === 'CE' && ((ceWall && c.high >= ceWall.bottom) || flippedWalls.some(fw => fw.type === 'pe_flip' && c.high >= fw.level));
      const peWallHit = currentTrade?.side === 'PE' && ((peWall && c.low <= peWall.top) || flippedWalls.some(fw => fw.type === 'ce_flip' && c.low <= fw.level));

      if (currentTrade?.side === 'CE' && currentTrade.target && c.close >= currentTrade.target) {
        events.push({ idx: i, type: 'ce_exit', price: c.high + (c.high - c.low) * 1.0, label: 'CE TGT', reason: 'target' });
        currentTrade = null;
      } else if (currentTrade?.side === 'PE' && currentTrade.target && c.close <= currentTrade.target) {
        events.push({ idx: i, type: 'pe_exit', price: c.low - (c.high - c.low) * 1.0, label: 'PE TGT', reason: 'target' });
        currentTrade = null;
      } else if (ceWallHit) {
        events.push({ idx: i, type: 'ce_exit', price: c.high + (c.high - c.low) * 1.0, label: 'CE WALL', reason: 'ce_wall' });
        currentTrade = null;
      } else if (peWallHit) {
        events.push({ idx: i, type: 'pe_exit', price: c.low - (c.high - c.low) * 1.0, label: 'PE WALL', reason: 'pe_wall' });
        currentTrade = null;
      } else if (currentTrade?.side === 'CE' && (c.close <= currentTrade.stop || strongExitDown || ceDIExit || (currentTrade.setup === 'REVERSAL_SWEEP' && currentTrade.reclaimLevel && c.close < currentTrade.reclaimLevel - atr * 0.25) || (i - currentTrade.idx >= 5 && c.close < currentTrade.entry + atr * 0.25))) {
        events.push({ idx: i, type: 'ce_exit', price: c.high + (c.high - c.low) * 1.0, label: ceDIExit ? 'CE OUT DI' : 'CE OUT', reason: ceDIExit ? 'di_flip' : 'risk' });
        currentTrade = null;
      } else if (currentTrade?.side === 'PE' && (c.close >= currentTrade.stop || strongExitUp || peDIExit || (currentTrade.setup === 'REVERSAL_SWEEP' && currentTrade.reclaimLevel && c.close > currentTrade.reclaimLevel + atr * 0.25) || (i - currentTrade.idx >= 5 && c.close > currentTrade.entry - atr * 0.25))) {
        events.push({ idx: i, type: 'pe_exit', price: c.low - (c.high - c.low) * 1.0, label: peDIExit ? 'PE OUT DI' : 'PE OUT', reason: peDIExit ? 'di_flip' : 'risk' });
        currentTrade = null;
      }

      const entryRange = c.high - c.low;
      const entryBody = Math.abs(c.close - c.open);
      const hasDisplacement = entryRange === 0 || entryBody / entryRange >= 0.45;

      let hasBullBOS = false, hasBearBOS = false;
      if (validBullishSweep && lastBullishSweep !== -1) {
        for (let k = Math.max(21, lastBullishSweep); k <= i; k++) {
          if (candles[k] && candles[k - 1] && candles[k].close > candles[k - 1].high) { hasBullBOS = true; break; }
        }
      }
      if (validBearishSweep && lastBearishSweep !== -1) {
        for (let k = Math.max(21, lastBearishSweep); k <= i; k++) {
          if (candles[k] && candles[k - 1] && candles[k].close < candles[k - 1].low) { hasBearBOS = true; break; }
        }
      }

      const insideBearishZone = (obs && obs.some(ob => (ob.type === 'bear' || ob.type === 'bearish') && c.close >= ob.bottom && c.close <= ob.top)) ||
        (fvgs && fvgs.some(fvg => (fvg.type === 'bear' || fvg.type === 'bearish') && c.close >= fvg.bottom && c.close <= fvg.top));
      const insideBullishZone = (obs && obs.some(ob => (ob.type === 'bull' || ob.type === 'bullish') && c.close >= ob.bottom && c.close <= ob.top)) ||
        (fvgs && fvgs.some(fvg => (fvg.type === 'bull' || fvg.type === 'bullish') && c.close >= fvg.bottom && c.close <= fvg.top));
      const entryVolOk = (setupType) => setupType === 'REVERSAL_SWEEP' ? volStrong : volSpike;

      if (volSpike && oiSignificant && hasDisplacement) {
        const ema9Below = e9 != null && c.close < e9;
        const ema9Above = e9 != null && c.close > e9;
        const ceSetup = (validBullishSweep || bbReversalUp || (prevBullishWallHammer && ema9Above)) ? 'REVERSAL_SWEEP' : (isMomentumUp ? 'CONTINUATION' : null);
        const peSetup = (validBearishSweep || bbReversalDown || (prevBearishWallHammer && ema9Below)) ? 'REVERSAL_SWEEP' : (isMomentumDown ? 'CONTINUATION' : null);
        const ceStructureOk = ceSetup !== 'REVERSAL_SWEEP' || (hasBullBOS && !insideBearishZone);
        const peStructureOk = peSetup !== 'REVERSAL_SWEEP' || (hasBearBOS && !insideBullishZone);

        if (ceSetup && priceUp && oiConfirmBull && currentTrade?.side !== 'CE' && entryVolOk(ceSetup) && ceStructureOk) {
          const risk = computeOptionRisk(candles, i, 'CE', ceSetup, atr, e21, vw, lastBullishSweep);
          const scored = scoreOptionSetup({
            side: 'CE', setup: ceSetup, c, p, e21, vw, atr, adx, pdi, mdi, pdiPrev, mdiPrev,
            volSpike, volStrong, oiChangePct, hasOI, validSweep: validBullishSweep,
            momentum: isMomentumUp, bbReversal: bbReversalUp, priceUp, priceDown, risk
          });
          if (scored.score >= 65 && risk.rr >= 1.35 && risk.stopAtr <= 1.8) {
            const reclaimLevel = Math.max(e21 || risk.entry, vw || risk.entry);
            events.push({
              idx: i, type: `ce_entry_${ceSetup.toLowerCase()}`,
              price: c.low - (c.high - c.low) * 1.0,
              label: `CE ${ceSetup === 'REVERSAL_SWEEP' ? 'REV' : 'CONT'} ${scored.score}`,
              setup: ceSetup, score: scored.score, risk
            });
            currentTrade = {
              side: 'CE', setup: ceSetup, idx: i, entry: risk.entry, stop: risk.stop, target: risk.target,
              reclaimLevel: risk.entry > reclaimLevel ? reclaimLevel : null
            };
          }
        } else if (peSetup && priceDown && oiConfirmBear && currentTrade?.side !== 'PE' && entryVolOk(peSetup) && peStructureOk) {
          const risk = computeOptionRisk(candles, i, 'PE', peSetup, atr, e21, vw, lastBearishSweep);
          const scored = scoreOptionSetup({
            side: 'PE', setup: peSetup, c, p, e21, vw, atr, adx, pdi, mdi, pdiPrev, mdiPrev,
            volSpike, volStrong, oiChangePct, hasOI, validSweep: validBearishSweep,
            momentum: isMomentumDown, bbReversal: bbReversalDown, priceUp, priceDown, risk
          });
          if (scored.score >= 65 && risk.rr >= 1.35 && risk.stopAtr <= 1.8) {
            const reclaimLevel = Math.min(e21 || risk.entry, vw || risk.entry);
            events.push({
              idx: i, type: `pe_entry_${peSetup.toLowerCase()}`,
              price: c.high + (c.high - c.low) * 1.0,
              label: `PE ${peSetup === 'REVERSAL_SWEEP' ? 'REV' : 'CONT'} ${scored.score}`,
              setup: peSetup, score: scored.score, risk
            });
            currentTrade = {
              side: 'PE', setup: peSetup, idx: i, entry: risk.entry, stop: risk.stop, target: risk.target,
              reclaimLevel: risk.entry < reclaimLevel ? reclaimLevel : null
            };
          }
        }
      }
    }

    const finalWalls = detectActiveWallsAt(candles, candles.length - 1, symbol, ivMap, allOBs, breachedOBs);
    return {
      events,
      flippedWalls,
      breachedOBs,
      liveCeWall: finalWalls.ceWall,
      livePeWall: finalWalls.peWall
    };
  }

  function latestOpenOptionTrade(optSignals) {
    let active = null;
    (optSignals || []).forEach(e => {
      if (e.type.includes('entry')) active = e;
      else if (e.type.includes('exit')) active = null;
    });
    return active;
  }

  /**
   * OHLCV + optional live-orderflow Pre-Breakout detector (Tier 1 + Tier 2 enrichment).
   * Outputs clean L1/L2/L3 verdicts, 5-card summary values, compression box, readiness (0-100),
   * and cooldown-capped zero-clutter markers (AB, IA, ABF).
   */
  function detectPreBreakout(candles, vwapSeries = [], optSignals = [], flowOverlay = null) {
    const emptyRes = {
      comp: null, brk: null, readiness: 0, readinessState: 'Scanning',
      markers: [],
      swings: [],
      verdicts: {
        l1: { label: 'L1 P/V', score: 0, text: '0 Neutral', cls: 'neutral' },
        l2: { label: 'L2 Flow', score: 0, text: '0 Neutral', cls: 'neutral' },
        l3: { label: 'L3 Struct', score: 0, text: '0 Neutral', cls: 'neutral' }
      },
      cards: {
        pv: { rangeState: 'Normal', volumeState: 'Normal', pattern: 'Scanning' },
        flow: { deltaTrend: 'n/a', buySellRatio: 'n/a', imbalance: 'n/a' },
        structure: { trend: 'Range', structure: 'Mixed', keyLevel: '—' },
        liquidity: { ask: 'n/a', bid: 'n/a', sweepRisk: 'Low' },
        tradePlan: { instrument: '—', entry: 'No plan yet', sl: '—', targets: '—' }
      }
    };
    if (!candles || candles.length < 15) return emptyRes;

    const n = candles.length;
    const tick = 0.05;
    const lookback = 10;
    const startIdx = Math.max(0, n - 60);
    const fl = new Array(n);

    for (let i = startIdx; i < n; i++) {
      const bStart = Math.max(0, i - lookback);
      const bCount = i - bStart;
      if (bCount < 3) { fl[i] = null; continue; }
      let sumV = 0, sumR = 0;
      for (let k = bStart; k < i; k++) {
        sumV += parseFloat(candles[k].volume || 0) || 0;
        sumR += Math.max(tick, parseFloat(candles[k].high) - parseFloat(candles[k].low) + tick);
      }
      const avgV = sumV / bCount;
      const avgR = sumR / bCount;
      if (avgR <= 0) { fl[i] = null; continue; }
      const h = parseFloat(candles[i].high), l = parseFloat(candles[i].low), c = parseFloat(candles[i].close);
      const v = parseFloat(candles[i].volume || 0) || 0;
      const span = Math.max(0, h - l);
      const rng = span + tick;
      const cl = span > 0 ? (c - l) / span : 0.5;
      const vr = avgV > 0 ? v / avgV : 1.0;
      const rr = rng / avgR;
      fl[i] = {
        vr, rr, cl,
        vacuum: avgV > 0 && rr >= 1.45 && vr <= 0.65,
        absorb: avgV > 0 && vr >= 1.50 && rr <= 0.70,
        init: (avgV > 0 ? vr >= 1.45 : rr >= 1.55) && rr >= 1.25 && (cl >= 0.70 || cl <= 0.30),
        dir: cl >= 0.70 ? 1 : -1,
        quiet: avgV > 0 && vr <= 0.65 && rr <= 0.65
      };
    }

    // 1. Latest Compression Zone (single tightest active coil in last 6 bars)
    let comp = null;
    for (let e = n - 1; e >= Math.max(startIdx + 10, n - 7); e--) {
      if (comp) break;
      for (let len = 12; len >= 5; len--) {
        const a = e - len + 1;
        if (a < startIdx + 5) continue;
        let baseR = 0;
        for (let k = Math.max(0, a - 10); k < a; k++) {
          baseR += Math.max(tick, parseFloat(candles[k].high) - parseFloat(candles[k].low) + tick);
        }
        baseR /= Math.max(1, a - Math.max(0, a - 10));
        if (baseR <= 0) continue;

        let sumR = 0, maxR = 0, hiW = -Infinity, loW = Infinity;
        for (let k = a; k <= e; k++) {
          const h = parseFloat(candles[k].high), l = parseFloat(candles[k].low);
          const r = h - l + tick;
          sumR += r;
          if (r > maxR) maxR = r;
          if (h > hiW) hiW = h;
          if (l < loW) loW = l;
        }
        const wAvg = sumR / len;
        if (wAvg <= 0.72 * baseR && maxR <= 1.10 * baseR && (hiW - loW + tick) <= 2.40 * wAvg) {
          comp = { a, e, len, hi: hiW, lo: loW, ratio: wAvg / baseR };
          break;
        }
      }
    }

    let brk = null;
    if (comp) {
      for (let j = comp.e + 1; j < n; j++) {
        const cl = parseFloat(candles[j].close);
        if (cl > comp.hi) { brk = { i: j, side: 1, level: comp.hi }; break; }
        if (cl < comp.lo) { brk = { i: j, side: -1, level: comp.lo }; break; }
      }
    }

    // 2. Cooldown-deduped micro-markers (AB / IA / ABF / LV, min 5 bars apart per code, max 5 markers total)
    const markers = [];
    const lastSeenByCode = {};
    const mStart = Math.max(startIdx + 3, n - 26);
    for (let i = mStart; i < n; i++) {
      const f = fl[i];
      if (!f) continue;
      if (f.absorb && (lastSeenByCode.AB == null || i - lastSeenByCode.AB >= 5)) {
        const down = parseFloat(candles[i].close) <= parseFloat(candles[i - 3].close);
        markers.push({ idx: i, code: 'AB', label: 'Absorption', up: !down });
        lastSeenByCode.AB = i;
        for (let j = i + 1; j < n; j++) {
          const cj = parseFloat(candles[j].close);
          const beyond = cj > parseFloat(candles[i].high) ? 1 : (cj < parseFloat(candles[i].low) ? -1 : 0);
          if (!beyond) continue;
          if (beyond !== (down ? 1 : -1) && (lastSeenByCode.ABF == null || j - lastSeenByCode.ABF >= 5)) {
            markers.push({ idx: j, code: 'ABF', label: 'Abs Failure', up: beyond > 0 });
            lastSeenByCode.ABF = j;
          }
          break;
        }
      }
      if (f.init && (lastSeenByCode.IA == null || i - lastSeenByCode.IA >= 5)) {
        markers.push({ idx: i, code: 'IA', label: f.dir > 0 ? 'Initiative Buy' : 'Initiative Sell', up: f.dir > 0 });
        lastSeenByCode.IA = i;
      }
      if (f.vacuum && (lastSeenByCode.LV == null || i - lastSeenByCode.LV >= 5)) {
        const upVac = parseFloat(candles[i].close) >= parseFloat(candles[i].open);
        markers.push({ idx: i, code: 'LV', label: 'Liquidity Vacuum', up: upVac });
        lastSeenByCode.LV = i;
      }
    }
    const dedupedByBar = new Map();
    markers.forEach(m => dedupedByBar.set(m.idx, m));
    const cappedMarkers = Array.from(dedupedByBar.values()).slice(-5);

    // 3. Layer 1 — Price-Volume Verdict
    const lastF = fl[n - 1] || {};
    const prevF = fl[n - 2] || {};
    const rangeState = comp && !brk ? 'Compression' : ((lastF.rr || 1) >= 1.25 || (prevF.rr || 1) >= 1.35) ? 'Expansion' : 'Normal';
    const volumeState = (lastF.vr || 1) >= 1.35 ? 'Elevated' : (lastF.vr || 1) <= 0.65 ? 'Light' : 'Normal';
    let pattern = 'Balanced';
    for (let k = n - 1; k >= Math.max(startIdx, n - 6); k--) {
      if (fl[k]?.absorb) { pattern = 'Absorption'; break; }
      if (fl[k]?.init) { pattern = 'Initiative'; break; }
      if (fl[k]?.vacuum) { pattern = 'Vacuum'; break; }
    }
    let l1Score = 0;
    if (brk) l1Score = brk.side;
    else if (lastF.init) l1Score = lastF.dir;
    else if (cappedMarkers.length) {
      const mLast = cappedMarkers[cappedMarkers.length - 1];
      l1Score = mLast.up ? 1 : -1;
    }

    // 4. Layer 2 — Order Flow Verdict (live footprint if available, else n/a / Neutral)
    const hasFlow = !!(flowOverlay && flowOverlay.order_flow_available);
    let l2Score = 0;
    const flowCard = { deltaTrend: 'n/a', buySellRatio: 'n/a', imbalance: 'n/a' };
    const liqCard = { ask: 'n/a', bid: 'n/a', sweepRisk: 'Low' };
    if (hasFlow) {
      l2Score = Number(flowOverlay.score || 0);
      flowCard.deltaTrend = flowOverlay.delta_trend || (l2Score > 0 ? 'Positive' : l2Score < 0 ? 'Negative' : 'Flat');
      flowCard.buySellRatio = flowOverlay.buy_sell_ratio != null ? Number(flowOverlay.buy_sell_ratio).toFixed(2) : 'n/a';
      flowCard.imbalance = flowOverlay.imbalance || (l2Score > 0 ? 'Buy Side' : l2Score < 0 ? 'Sell Side' : 'Balanced');
      liqCard.ask = flowOverlay.ask_liquidity || 'Normal';
      liqCard.bid = flowOverlay.bid_liquidity || 'Normal';
    }

    // 5. Layer 3 — Market Structure Verdict
    const winSlice = candles.slice(startIdx);
    const { H: swH = [], L: swL = [] } = detectSwings(winSlice, 3);
    const highs = swH.map(idx => ({ idx, absIdx: startIdx + idx, price: parseFloat(winSlice[idx].high) }));
    const lows = swL.map(idx => ({ idx, absIdx: startIdx + idx, price: parseFloat(winSlice[idx].low) }));
    const swingTags = [];
    highs.forEach((hObj, k) => {
      if (k === 0) return;
      swingTags.push({
        idx: hObj.absIdx,
        price: hObj.price,
        kind: 'H',
        tag: hObj.price >= highs[k - 1].price ? 'HH' : 'LH'
      });
    });
    lows.forEach((lObj, k) => {
      if (k === 0) return;
      swingTags.push({
        idx: lObj.absIdx,
        price: lObj.price,
        kind: 'L',
        tag: lObj.price >= lows[k - 1].price ? 'HL' : 'LL'
      });
    });
    swingTags.sort((a, b) => a.idx - b.idx);
    const recentSwings = swingTags.slice(-6);
    const hhTrend = highs.length >= 2 && highs[highs.length - 1].price > highs[highs.length - 2].price;
    const hlTrend = lows.length >= 2 && lows[lows.length - 1].price > lows[lows.length - 2].price;
    const lhTrend = highs.length >= 2 && highs[highs.length - 1].price < highs[highs.length - 2].price;
    const llTrend = lows.length >= 2 && lows[lows.length - 1].price < lows[lows.length - 2].price;

    const trend = (hhTrend && hlTrend) ? 'Up' : (lhTrend && llTrend) ? 'Down' : 'Range';
    const structStr = hlTrend ? 'Higher Lows' : lhTrend ? 'Lower Highs' : 'Mixed';
    const lastCandle = candles[n - 1];
    const lastClose = parseFloat(lastCandle.close);
    const lastHigh = parseFloat(lastCandle.high);
    const lastLow = parseFloat(lastCandle.low);
    const keySwingH = highs.length ? highs[highs.length - 1].price : null;
    const keySwingL = lows.length ? lows[lows.length - 1].price : null;
    const keyLevelNum = (keySwingH != null && keySwingL != null)
      ? (Math.abs(lastClose - keySwingH) <= Math.abs(lastClose - keySwingL) ? keySwingH : keySwingL)
      : (keySwingH ?? keySwingL ?? lastClose);

    const sweptHigh = keySwingH != null && lastHigh > keySwingH && lastClose < keySwingH;
    const sweptLow = keySwingL != null && lastLow < keySwingL && lastClose > keySwingL;
    if (sweptHigh || sweptLow) liqCard.sweepRisk = 'Medium';

    let l3Score = 0;
    const vwLast = Array.isArray(vwapSeries) && vwapSeries.length ? vwapSeries[vwapSeries.length - 1] : null;
    if (trend === 'Up' && (!vwLast || lastClose >= vwLast)) l3Score = 1;
    else if (trend === 'Down' && (!vwLast || lastClose <= vwLast)) l3Score = -1;
    else if (sweptLow && !sweptHigh) l3Score = 1;
    else if (sweptHigh && !sweptLow) l3Score = -1;

    // 6. Readiness Score (0-100) + State
    let readiness = 0;
    let readinessState = 'Scanning';
    if (comp) {
      const pComp = Math.round(30 * Math.max(0, Math.min(1, (1.0 - comp.ratio) / 0.4)));
      const hasAbs = cappedMarkers.some(m => m.code === 'AB' && m.idx >= comp.a - 5);
      const pAbs = hasAbs ? 25 : 0;
      const half = Math.floor(comp.len / 2);
      let earlyL = Infinity, lateL = Infinity, earlyH = -Infinity, lateH = -Infinity;
      for (let k = comp.a; k < comp.a + half; k++) {
        earlyL = Math.min(earlyL, parseFloat(candles[k].low));
        earlyH = Math.max(earlyH, parseFloat(candles[k].high));
      }
      for (let k = comp.a + half; k <= comp.e; k++) {
        lateL = Math.min(lateL, parseFloat(candles[k].low));
        lateH = Math.max(lateH, parseFloat(candles[k].high));
      }
      const sideBias = brk ? brk.side : (l1Score || l3Score || 1);
      const rising = sideBias > 0 ? lateL >= earlyL : lateH <= earlyH;
      const vwOk = !vwLast || (sideBias > 0 ? lastClose >= vwLast : lastClose <= vwLast);
      const pStruct = (rising ? 15 : 0) + (vwOk ? 10 : 0);
      const pFlow = hasFlow ? Math.round(20 * Math.max(0, Math.min(1, Number(flowOverlay.pressure_score || 0.6)))) : 0;
      readiness = Math.min(100, pComp + pAbs + pStruct + pFlow);
      readinessState = brk ? 'Triggered' : (readiness >= 65 ? 'Alert' : 'Forming');
    } else if (lastF.absorb || lastF.init) {
      readiness = 45;
      readinessState = 'Building';
    }

    // 7. Trade Plan card (uses active option trade or aligned breakout setup)
    const activeTrade = latestOpenOptionTrade(optSignals);
    let tradePlan = { instrument: '—', entry: 'No plan yet', sl: '—', targets: '—' };
    if (activeTrade?.risk) {
      const isCE = activeTrade.type.includes('ce');
      tradePlan = {
        instrument: isCE ? 'CE' : 'PE',
        entry: fmtPrice(activeTrade.risk.entry),
        sl: fmtPrice(activeTrade.risk.stop),
        targets: `${fmtPrice(activeTrade.risk.target1)} / ${fmtPrice(activeTrade.risk.target2)}`
      };
    } else if (brk || (comp && readiness >= 65 && l1Score !== 0 && l1Score === l3Score)) {
      const dir = brk ? brk.side : l1Score;
      const atr = Math.max(calcATR(candles, 14) || 0, lastClose * 0.002);
      const entryLo = comp ? (dir > 0 ? comp.hi - atr * 0.25 : comp.lo) : lastClose;
      const entryHi = comp ? (dir > 0 ? comp.hi : comp.lo + atr * 0.25) : lastClose;
      const sl = dir > 0 ? Math.min(lastClose - atr, comp ? comp.lo : lastClose - atr) : Math.max(lastClose + atr, comp ? comp.hi : lastClose + atr);
      const risk = Math.max(atr * 0.5, Math.abs(lastClose - sl));
      const t1 = dir > 0 ? lastClose + risk * 1.5 : lastClose - risk * 1.5;
      const t2 = dir > 0 ? lastClose + risk * 2.5 : lastClose - risk * 2.5;
      tradePlan = {
        instrument: dir > 0 ? 'CE' : 'PE',
        entry: Math.abs(entryHi - entryLo) > tick ? `${entryLo.toFixed(1)}–${entryHi.toFixed(1)}` : fmtPrice(lastClose),
        sl: fmtPrice(sl),
        targets: `${fmtPrice(t1)} / ${fmtPrice(t2)}`
      };
    }

    const fmtVerdict = (label, sc) => ({
      label,
      score: sc,
      text: sc > 0 ? `+${sc} Bullish` : sc < 0 ? `${sc} Bearish` : '0 Neutral',
      cls: sc > 0 ? 'bull' : sc < 0 ? 'bear' : 'neutral'
    });

    return {
      comp, brk, readiness, readinessState, markers: cappedMarkers, swings: recentSwings,
      verdicts: {
        l1: fmtVerdict('L1 P/V', l1Score),
        l2: fmtVerdict('L2 Flow', l2Score),
        l3: fmtVerdict('L3 Struct', l3Score)
      },
      cards: {
        pv: { rangeState, volumeState, pattern },
        flow: flowCard,
        structure: { trend, structure: structStr, keyLevel: keyLevelNum != null ? Number(keyLevelNum).toFixed(1) : '—' },
        liquidity: liqCard,
        tradePlan
      }
    };
  }

  root.ApexIndicators = {
    IST_OFFSET_MS,
    SCORE_MAX,
    toTsMs,
    toIstDateKey,
    getIstMinutesOfDay,
    isAfterIntradayCutoff,
    floorToInterval,
    calcEMA,
    calcVWAPWithPrefix,
    calcVWAP,
    calcVolumeOscillator,
    calcBollingerBands,
    calcRSI,
    calcMACD,
    calcADXDI,
    calcATR,
    calcATRSeries,
    detectSwings,
    detectBOS,
    detectCHoCH,
    detectBOSEvents,
    detectCHoCHEvents,
    detectOrderBlocks,
    fvgPriority,
    zonesOverlapRatio,
    selectVisibleFVGZones,
    detectFVGs,
    isVolSpike,
    htfBias,
    scoreSignal,
    calcTPSL,
    optionSymbolForApi,
    strikeStepForSymbol,
    nearestStrike,
    fmtPrice,
    formatOICount,
    WallStrengthDetector,
    computeOptionRisk,
    scoreOptionSetup,
    detectActiveWallsAt,
    evaluateWallStatus,
    detectOptionsSignals,
    latestOpenOptionTrade,
    detectPreBreakout
  };
})(typeof self !== 'undefined' ? self : window);
