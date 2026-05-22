'use strict';

function el(id) { return document.getElementById(id); }
function num(v) { var n = Number(v); return Number.isFinite(n) ? n : null; }
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function(c) {
    return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
  });
}
function norm(s) {
  var raw = String(s || '').trim().toUpperCase().replaceAll('/', '-').replaceAll('_', '-');
  if (!raw) return '';
  if (raw.indexOf('-') > 0) return raw;
  var quotes = ['USDT', 'USDC', 'USD'];
  for (var i = 0; i < quotes.length; i++) {
    var q = quotes[i];
    if (raw.length > q.length && raw.slice(-q.length) === q) return raw.slice(0, -q.length) + '-' + q;
  }
  return raw + '-USDT';
}
function fmtPx(v) {
  var n = num(v); if (n == null) return '--';
  if (Math.abs(n) >= 1000) return n.toFixed(2);
  if (Math.abs(n) >= 1) return n.toFixed(4);
  if (Math.abs(n) >= 0.001) return n.toFixed(6);
  return n.toFixed(8);
}
function fmtQty(v) {
  var n = num(v); if (n == null) return '--';
  if (Math.abs(n) >= 100) return n.toFixed(2);
  if (Math.abs(n) >= 1) return n.toFixed(4);
  return n.toFixed(8).replace(/0+$/, '').replace(/\.$/, '');
}
function fmtBps(v) { var n = num(v); return n == null ? '--' : n.toFixed(Math.abs(n) >= 10 ? 1 : 2) + ' bps'; }

async function fetchJson(url, timeoutMs) {
  var controller = new AbortController();
  var tid = setTimeout(function() { controller.abort(); }, timeoutMs || 20000);
  try {
    var resp = await fetch(url, { cache: 'no-store', signal: controller.signal });
    var data = await resp.json();
    if (!resp.ok) throw new Error((data && data.error) || ('HTTP ' + resp.status));
    return data;
  } finally {
    clearTimeout(tid);
  }
}

var chart = null;
var candles = null;
var pnlChart = null;
var pnlSeries = null;
var fillOverlay = null;
var fillOverlayCtx = null;
var lastFills = [];
var orderLines = [];
var positionLines = [];
var currentSymbol = '';
var intervalSec = 5;
var windowSec = 1800;
var liveCandle = null;
var chartViewKey = '';
var candleDataKey = '';
var lastCandleTime = null;

function tradingOverlayUrl(includePrivateFills) {
  var symbol = norm(el('symbol-input').value || currentSymbol || 'ETH-USDT');
  var params = new URLSearchParams({
    symbol: symbol,
    fills_window: String(windowSec),
    fills_limit: '5000'
  });
  if (includePrivateFills) params.set('fills_private', '1');
  return '/api/trading?' + params.toString();
}

function uniqueByTime(points) {
  var byTime = {};
  points.forEach(function(p) { byTime[p.time] = p; });
  return Object.keys(byTime).map(function(k) { return byTime[k]; }).sort(function(a, b) { return a.time - b.time; });
}

function ensureChart() {
  if (chart) return;
  var host = el('main-chart');
  chart = LightweightCharts.createChart(host, {
    layout: { background: { type: 'solid', color: '#09090b' }, textColor: '#71717a', fontSize: 11 },
    grid: { vertLines: { color: 'rgba(39,39,42,0.55)' }, horzLines: { color: 'rgba(39,39,42,0.55)' } },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    rightPriceScale: { borderColor: '#27272a', minimumWidth: 86, scaleMargins: { top: 0.05, bottom: 0.08 } },
    timeScale: { borderColor: '#27272a', timeVisible: true, secondsVisible: true, rightOffset: 8 },
  });
  candles = chart.addCandlestickSeries({
    upColor: '#34d399',
    downColor: '#f87171',
    wickUpColor: '#34d399',
    wickDownColor: '#f87171',
    borderVisible: false,
    priceLineVisible: true,
  });
  fillOverlay = document.createElement('canvas');
  fillOverlay.className = 'fill-overlay';
  host.appendChild(fillOverlay);

  var pnlHost = el('pnl-chart-pane');
  pnlChart = LightweightCharts.createChart(pnlHost, {
    layout: { background: { type: 'solid', color: '#09090b' }, textColor: '#52525b', fontSize: 10 },
    grid: { vertLines: { color: 'rgba(39,39,42,0.35)' }, horzLines: { color: 'rgba(39,39,42,0.35)' } },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    rightPriceScale: { borderColor: '#27272a', minimumWidth: 72, scaleMargins: { top: 0.12, bottom: 0.12 } },
    timeScale: { borderColor: '#27272a', timeVisible: true, secondsVisible: true, rightOffset: 8 },
  });
  pnlSeries = pnlChart.addLineSeries({
    color: '#a78bfa',
    lineWidth: 2,
    priceLineVisible: true,
    crosshairMarkerVisible: false,
  });
  chart.timeScale().subscribeVisibleTimeRangeChange(function(range) {
    if (range && pnlChart) pnlChart.timeScale().setVisibleRange(range);
    drawFillDots();
  });
  window.addEventListener('resize', resizeChart);
  resizeChart();
}

function resizeChart() {
  if (!chart) return;
  var host = el('main-chart');
  chart.applyOptions({ width: host.clientWidth, height: host.clientHeight });
  if (pnlChart) {
    var pnlHost = el('pnl-chart-pane');
    pnlChart.applyOptions({ width: pnlHost.clientWidth, height: pnlHost.clientHeight });
  }
  resizeFillOverlay();
  drawFillDots();
}

function setMainPriceAutoScale(enabled) {
  try { chart.priceScale('right').applyOptions({ autoScale: enabled }); } catch (_) {}
  try { candles.priceScale().applyOptions({ autoScale: enabled }); } catch (_) {}
}

function clearOrderLines() {
  orderLines.forEach(function(line) {
    try { candles.removePriceLine(line); } catch (_) {}
  });
  orderLines = [];
}

function clearPositionLines() {
  positionLines.forEach(function(line) {
    try { candles.removePriceLine(line); } catch (_) {}
  });
  positionLines = [];
}

function renderOrderLines(orders) {
  clearOrderLines();
  (orders || []).forEach(function(o) {
    var price = num(o.price);
    if (price == null) return;
    var side = String(o.side || '').toUpperCase();
    orderLines.push(candles.createPriceLine({
      price: price,
      color: side === 'BUY' ? '#22c55e' : '#ef4444',
      lineWidth: 1,
      lineStyle: LightweightCharts.LineStyle.Dashed,
      axisLabelVisible: true,
      title: side + ' ' + fmtQty(o.size),
    }));
  });
}

function renderPositionLines(positions) {
  clearPositionLines();
  (positions || []).forEach(function(p) {
    var entry = num(p.entry_price);
    var qty = num(p.qty);
    if (entry == null || entry <= 0 || qty == null || qty <= 0) return;
    var side = String(p.side || '').toUpperCase();
    var isLong = side === 'LONG' || side === 'BUY';
    var pnl = num(p.unrealized_pnl);
    var good = pnl == null ? true : pnl >= 0;
    var label = (isLong ? 'LONG ' : 'SHORT ') + fmtQty(qty) + '  ' + fmtTvMoney(pnl);
    positionLines.push(candles.createPriceLine({
      price: entry,
      color: isLong ? '#22c55e' : '#ef4444',
      lineWidth: 2,
      lineStyle: LightweightCharts.LineStyle.Solid,
      axisLabelVisible: true,
      title: label,
      axisLabelColor: good ? '#16a34a' : '#dc2626',
      axisLabelTextColor: '#f8fafc',
    }));
  });
}

function renderFillDots(fills) {
  lastFills = (fills || []).filter(function(f) {
    return num(f.ts_ms) && num(f.price) != null;
  }).slice(0, 5000);
  candles.setMarkers([]);
  drawFillDots();
}

function resizeFillOverlay() {
  if (!fillOverlay) return;
  var host = el('main-chart');
  var dpr = window.devicePixelRatio || 1;
  fillOverlay.width = Math.max(1, Math.floor(host.clientWidth * dpr));
  fillOverlay.height = Math.max(1, Math.floor(host.clientHeight * dpr));
  fillOverlay.style.width = host.clientWidth + 'px';
  fillOverlay.style.height = host.clientHeight + 'px';
  fillOverlayCtx = fillOverlay.getContext('2d');
  fillOverlayCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
}

function drawFillDots() {
  if (!fillOverlay || !fillOverlayCtx || !candles || !chart) return;
  var host = el('main-chart');
  fillOverlayCtx.clearRect(0, 0, host.clientWidth, host.clientHeight);
  lastFills.forEach(function(f) {
    var t = Math.floor(Number(f.ts_ms) / 1000);
    var price = num(f.price);
    var x = chart.timeScale().timeToCoordinate(t);
    var y = candles.priceToCoordinate(price);
    if (x == null || y == null) return;
    if (x < -9 || x > host.clientWidth + 9 || y < -9 || y > host.clientHeight + 9) return;
    var side = String(f.side || '').toUpperCase();
    var fill = side === 'BUY' ? '#00ff88' : '#ff2f45';
    fillOverlayCtx.beginPath();
    fillOverlayCtx.arc(x, y, 5, 0, Math.PI * 2);
    fillOverlayCtx.fillStyle = fill;
    fillOverlayCtx.fill();
    fillOverlayCtx.lineWidth = 3;
    fillOverlayCtx.strokeStyle = '#030307';
    fillOverlayCtx.stroke();
    fillOverlayCtx.beginPath();
    fillOverlayCtx.arc(x, y, 5, 0, Math.PI * 2);
    fillOverlayCtx.lineWidth = 1;
    fillOverlayCtx.strokeStyle = 'rgba(244,244,245,0.95)';
    fillOverlayCtx.stroke();
  });
}

function fmtMoney(v) {
  var n = num(v); if (n == null) return '--';
  return (n >= 0 ? '+' : '') + n.toFixed(2);
}

function fmtTvMoney(v) {
  var n = num(v); if (n == null) return 'PnL --';
  return (n >= 0 ? '+$' : '-$') + Math.abs(n).toFixed(2);
}

function signedClass(v) {
  var n = num(v);
  if (n == null) return '';
  return n >= 0 ? 'pos' : 'neg';
}

function renderPnl(data) {
  var pnl = data.pnl || {};
  var series = (data.pnl_series || []).map(function(p) {
    var t = num(p.ts_ms);
    var net = num(p.net);
    if (!t || net == null) return null;
    return { time: Math.floor(t / 1000), value: net };
  }).filter(Boolean);
  series = uniqueByTime(series);
  if (pnlSeries) pnlSeries.setData(series);
  var net = el('pnl-net');
  if (net) {
    net.textContent = fmtMoney(pnl.net);
    net.className = signedClass(pnl.net);
  }
  var detail = el('pnl-detail');
  if (detail) {
    detail.textContent = 'u ' + fmtMoney(pnl.unrealized) + '  r ' + fmtMoney(pnl.realized) + '  fees ' + fmtMoney(pnl.fees).replace('+', '');
  }
}

function bucketTime(tsMs) {
  return Math.floor((Number(tsMs) || Date.now()) / 1000 / intervalSec) * intervalSec;
}

function applyCandleData(rows, resetSeries) {
  var data = (rows || []).filter(function(c) {
    return c && num(c.time) != null && num(c.open) != null && num(c.high) != null && num(c.low) != null && num(c.close) != null;
  }).sort(function(a, b) { return Number(a.time) - Number(b.time); });
  if (resetSeries || lastCandleTime == null) {
    candles.setData(data);
    liveCandle = data.length ? Object.assign({}, data[data.length - 1]) : null;
    lastCandleTime = liveCandle ? liveCandle.time : null;
    return;
  }
  data.forEach(function(c) {
    if (Number(c.time) >= Number(lastCandleTime)) {
      candles.update(c);
      liveCandle = Object.assign({}, c);
      lastCandleTime = c.time;
    }
  });
}

function updateLiveCandle(mid, tsMs) {
  var price = num(mid);
  if (price == null || price <= 0 || !candles) return;
  var t = bucketTime(tsMs);
  if (liveCandle && t < liveCandle.time) return;
  if (!liveCandle || liveCandle.time !== t) {
    var open = liveCandle && num(liveCandle.close) != null ? Number(liveCandle.close) : price;
    if (liveCandle && t > liveCandle.time + intervalSec) {
      var fillTime = liveCandle.time + intervalSec;
      while (fillTime < t) {
        candles.update({ time: fillTime, open: open, high: open, low: open, close: open });
        lastCandleTime = fillTime;
        fillTime += intervalSec;
      }
    }
    liveCandle = { time: t, open: open, high: Math.max(open, price), low: Math.min(open, price), close: price };
  } else {
    liveCandle.high = Math.max(liveCandle.high, price);
    liveCandle.low = Math.min(liveCandle.low, price);
    liveCandle.close = price;
  }
  candles.update(liveCandle);
  lastCandleTime = liveCandle.time;
  drawFillDots();
}

function renderSide(data) {
  var orders = data.orders || [];
  var fills = data.fills || [];
  var positions = data.positions || [];
  var market = data.market || {};
  el('side-mid').textContent = fmtPx(market.mid);
  el('side-spread').textContent = fmtBps(market.spread_bps);
  el('side-orders').textContent = String(orders.length);
  el('side-fills').textContent = String(fills.length);
  var pb = el('chart-positions');
  if (pb) {
    pb.innerHTML = '';
    positions.filter(function(p) { return (num(p.qty) || 0) > 0; }).forEach(function(p) {
      var side = String(p.side || '').toUpperCase();
      var row = document.createElement('div');
      row.className = 'position-card ' + esc(side);
      row.innerHTML =
        '<div><span class="position-side">' + esc(side || '--') + '</span><b>' + fmtQty(p.qty) + '</b></div>' +
        '<div><span>entry</span><b>' + fmtPx(p.entry_price) + '</b></div>' +
        '<div><span>mark</span><b>' + fmtPx(p.mark_price) + '</b></div>' +
        '<div><span>uPnL</span><b class="' + signedClass(p.unrealized_pnl) + '">' + fmtMoney(p.unrealized_pnl) + '</b></div>';
      pb.appendChild(row);
    });
    if (!pb.children.length) {
      var empty = document.createElement('div');
      empty.className = 'position-empty';
      empty.textContent = 'No open hedge legs.';
      pb.appendChild(empty);
    }
  }
  var ob = el('chart-orders');
  ob.innerHTML = '';
  orders.slice(0, 80).forEach(function(o) {
    var side = String(o.side || '').toUpperCase();
    var tr = document.createElement('tr');
    tr.innerHTML = '<td class="left side ' + esc(side) + '">' + esc(side) + '</td><td>' + fmtPx(o.price) + '</td><td>' + fmtQty(o.size) + '</td>';
    ob.appendChild(tr);
  });
  var fb = el('chart-fills');
  fb.innerHTML = '';
  fills.slice(0, 80).forEach(function(f) {
    var side = String(f.side || '').toUpperCase();
    var tr = document.createElement('tr');
    tr.innerHTML = '<td class="left side ' + esc(side) + '">' + esc(side) + '</td><td>' + fmtPx(f.price) + '</td><td>' + fmtQty(f.size) + '</td>';
    fb.appendChild(tr);
  });
}

async function loadStatusSymbol() {
  try {
    var data = await fetchJson('/api/status', 8000);
    currentSymbol = norm(data.product_id || 'ETH-USDT');
    el('symbol-input').value = currentSymbol;
  } catch (_) {
    currentSymbol = 'ETH-USDT';
    el('symbol-input').value = currentSymbol;
  }
}

async function loadCandles() {
  ensureChart();
  var symbol = norm(el('symbol-input').value || currentSymbol || 'ETH-USDT');
  currentSymbol = symbol;
  var key = symbol + '|' + intervalSec;
  var resetSeries = !candleDataKey || candleDataKey !== key || (loadCandles._resetView === true);
  var shouldFit = !chartViewKey || chartViewKey !== key || (loadCandles._resetView === true);
  var params = new URLSearchParams({ symbol: symbol, interval: String(intervalSec), window: String(windowSec) });
  var data = await fetchJson('/api/chart_candles?' + params.toString(), 30000);
  if (resetSeries) {
    chart.applyOptions({ timeScale: { secondsVisible: intervalSec < 60 } });
    if (pnlChart) pnlChart.applyOptions({ timeScale: { secondsVisible: intervalSec < 60 } });
  }
  if (shouldFit) {
    setMainPriceAutoScale(true);
  }
  applyCandleData(data.candles || [], resetSeries);
  if (shouldFit) {
    chart.timeScale().fitContent();
    setMainPriceAutoScale(false);
  }
  chartViewKey = key;
  candleDataKey = key;
  loadCandles._resetView = false;
  drawFillDots();
}

async function loadLiveTick() {
  if (loadLiveTick._loading) return;
  loadLiveTick._loading = true;
  try {
    var symbol = norm(el('symbol-input').value || currentSymbol || 'ETH-USDT');
    var data = await fetchJson('/api/chart_tick?symbol=' + encodeURIComponent(symbol), 1200);
    var market = data.market || {};
    updateLiveCandle(market.mid, market.ts_ms || data.ts_ms);
    if (market.mid != null) el('side-mid').textContent = fmtPx(market.mid);
    if (market.spread_bps != null) el('side-spread').textContent = fmtBps(market.spread_bps);
  } catch (_) {
  } finally {
    loadLiveTick._loading = false;
  }
}

async function loadTradingOverlay() {
  if (loadTradingOverlay._loading) return;
  loadTradingOverlay._loading = true;
  try {
    var data = await fetchJson(tradingOverlayUrl(false), 3000);
    renderOrderLines(data.orders || []);
    renderPositionLines(data.positions || []);
    renderFillDots(data.fills || []);
    renderPnl(data);
    renderSide(data);
    var errors = data.errors || {};
    var count = Object.keys(errors).length;
    el('status').textContent = count ? ('live with ' + count + ' fallback') : 'live';
    el('status').className = count ? 'warn' : '';
  } finally {
    loadTradingOverlay._loading = false;
  }
}

async function backfillTradingFills() {
  if (backfillTradingFills._loading) return;
  backfillTradingFills._loading = true;
  try {
    var data = await fetchJson(tradingOverlayUrl(true), 30000);
    renderFillDots(data.fills || []);
    renderPnl(data);
    renderSide(data);
  } catch (_) {
  } finally {
    backfillTradingFills._loading = false;
  }
}

async function refreshAll() {
  if (refreshAll._loading) return;
  refreshAll._loading = true;
  el('status').textContent = 'loading';
  try {
    await loadCandles();
    await loadTradingOverlay();
    backfillTradingFills();
  } catch (e) {
    el('status').textContent = 'offline';
    el('status').className = 'warn';
  } finally {
    refreshAll._loading = false;
  }
}

function resetChartViewOnNextLoad() {
  loadCandles._resetView = true;
  lastCandleTime = null;
}

function startClock() {
  function tick() {
    el('clock').textContent = new Date().toUTCString().replace(/.*(\d{2}:\d{2}:\d{2}).*/, '$1') + ' UTC';
  }
  tick();
  setInterval(tick, 1000);
}

document.addEventListener('DOMContentLoaded', async function() {
  startClock();
  ensureChart();
  await loadStatusSymbol();
  document.querySelectorAll('.tf').forEach(function(btn) {
    btn.addEventListener('click', function() {
      document.querySelectorAll('.tf').forEach(function(b) { b.classList.remove('active'); });
      btn.classList.add('active');
      intervalSec = Number(btn.getAttribute('data-interval')) || 5;
      windowSec = Number(btn.getAttribute('data-window')) || 1800;
      resetChartViewOnNextLoad();
      refreshAll();
    });
  });
  el('reload-chart').addEventListener('click', refreshAll);
  el('symbol-input').addEventListener('keydown', function(e) {
    if (e.key === 'Enter') {
      resetChartViewOnNextLoad();
      refreshAll();
    }
  });
  refreshAll();
  setInterval(loadLiveTick, 1000);
  setInterval(loadCandles, 30000);
  setInterval(loadTradingOverlay, 5000);
  setInterval(backfillTradingFills, 30000);
});
