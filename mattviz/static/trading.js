'use strict';

function el(id) { return document.getElementById(id); }
function num(v) { var n = Number(v); return Number.isFinite(n) ? n : null; }
function cls(v) { var n = num(v); return n == null ? '' : (n >= 0 ? 'pos' : 'neg'); }
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function(c) {
    return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
  });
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
function fmtMoney(v) {
  var n = num(v); if (n == null) return '--';
  return (n >= 0 ? '+' : '') + n.toFixed(2);
}
function fmtBps(v) { var n = num(v); return n == null ? '--' : n.toFixed(Math.abs(n) >= 10 ? 1 : 2) + ' bps'; }
function timeText(ms) {
  var n = num(ms); if (!n) return '--';
  return new Date(n).toISOString().slice(11, 19);
}

async function fetchJson(url, timeoutMs) {
  var controller = new AbortController();
  var tid = setTimeout(function() { controller.abort(); }, timeoutMs || 15000);
  try {
    var resp = await fetch(url, { cache: 'no-store', signal: controller.signal });
    var data = await resp.json();
    if (!resp.ok) throw new Error((data && data.error) || ('HTTP ' + resp.status));
    return data;
  } finally {
    clearTimeout(tid);
  }
}

function setMetric(id, text, klass) {
  var node = el(id);
  if (!node) return;
  node.textContent = text;
  node.className = 'v' + (klass ? ' ' + klass : '');
}

function renderTable(bodyId, emptyId, rows, htmlFn) {
  var body = el(bodyId);
  var empty = el(emptyId);
  if (!body) return;
  body.innerHTML = '';
  rows.forEach(function(row) {
    var tr = document.createElement('tr');
    tr.innerHTML = htmlFn(row);
    body.appendChild(tr);
  });
  if (empty) empty.style.display = rows.length ? 'none' : 'flex';
}

function renderPositions(rows) {
  renderTable('positions-body', 'positions-empty', rows, function(p) {
    var lev = num(p.leverage);
    return [
      '<td class="left"><span class="side ' + esc(p.side) + '">' + esc(p.side || '--') + '</span><span class="sub">' + esc(p.source || '') + '</span></td>',
      '<td>' + fmtQty(p.qty) + '</td>',
      '<td>' + fmtPx(p.entry_price) + '</td>',
      '<td>' + fmtPx(p.mark_price) + '</td>',
      '<td class="' + cls(p.unrealized_pnl) + '">' + fmtMoney(p.unrealized_pnl) + '</td>',
      '<td>' + (lev == null ? '--' : lev.toFixed(0) + 'x') + '</td>'
    ].join('');
  });
  el('positions-count').textContent = String(rows.length);
}

function renderOrders(rows) {
  renderTable('orders-body', 'orders-empty', rows, function(o) {
    return [
      '<td class="left"><span class="side ' + esc(o.side) + '">' + esc(o.side || '--') + '</span></td>',
      '<td>' + fmtPx(o.price) + '</td>',
      '<td>' + fmtQty(o.size) + '</td>',
      '<td>' + esc(o.type || o.status || '--') + '</td>',
      '<td class="left">' + esc((o.order_id || o.client_id || '').slice(-12)) + '</td>',
      '<td>' + esc(o.source || '') + '</td>'
    ].join('');
  });
  el('orders-count').textContent = String(rows.length);
}

function renderFills(rows) {
  renderTable('fills-body', 'fills-empty', rows.slice(0, 80), function(f) {
    return [
      '<td class="left">' + timeText(f.ts_ms) + '<span class="sub">' + esc(f.source || '') + '</span></td>',
      '<td class="left"><span class="side ' + esc(f.side) + '">' + esc(f.side || '--') + '</span></td>',
      '<td>' + fmtPx(f.price) + '</td>',
      '<td>' + fmtQty(f.size) + '</td>',
      '<td>' + fmtMoney(f.fee).replace('+', '') + '</td>',
      '<td class="' + cls(f.pnl) + '">' + fmtMoney(f.pnl) + '</td>'
    ].join('');
  });
  el('fills-count').textContent = String(rows.length);
}

function drawPnl(series) {
  var canvas = el('pnl-chart');
  if (!canvas) return;
  var rect = canvas.getBoundingClientRect();
  var dpr = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.floor(rect.width * dpr));
  canvas.height = Math.max(1, Math.floor(rect.height * dpr));
  var ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, rect.width, rect.height);
  var pts = (series || []).map(function(p) { return { t: num(p.ts_ms), y: num(p.net) }; }).filter(function(p) { return p.t && p.y != null; });
  ctx.fillStyle = '#09090b';
  ctx.fillRect(0, 0, rect.width, rect.height);
  if (pts.length < 2) {
    ctx.fillStyle = '#52525b';
    ctx.fillText('Waiting for PnL points', 14, 24);
    return;
  }
  var ys = pts.map(function(p) { return p.y; });
  var minY = Math.min.apply(null, ys);
  var maxY = Math.max.apply(null, ys);
  if (minY === maxY) { minY -= 1; maxY += 1; }
  var pad = 16;
  function x(i) { return pad + i * (rect.width - pad * 2) / Math.max(1, pts.length - 1); }
  function y(v) { return pad + (maxY - v) * (rect.height - pad * 2) / (maxY - minY); }
  var zeroY = y(0);
  ctx.strokeStyle = '#27272a';
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(pad, zeroY);
  ctx.lineTo(rect.width - pad, zeroY);
  ctx.stroke();
  ctx.strokeStyle = pts[pts.length - 1].y >= pts[0].y ? '#34d399' : '#f87171';
  ctx.lineWidth = 2;
  ctx.beginPath();
  pts.forEach(function(p, i) {
    if (i === 0) ctx.moveTo(x(i), y(p.y));
    else ctx.lineTo(x(i), y(p.y));
  });
  ctx.stroke();
  ctx.fillStyle = '#a1a1aa';
  ctx.fillText(fmtMoney(maxY), 10, 14);
  ctx.fillText(fmtMoney(minY), 10, rect.height - 8);
}

async function loadTrading() {
  if (loadTrading._loading) return;
  loadTrading._loading = true;
  try {
    var data = await fetchJson('/api/trading?fills_window=14400&fills_limit=5000', 30000);
    var market = data.market || {};
    var pnl = data.pnl || {};
    var positions = data.positions || [];
    var netQty = positions.reduce(function(acc, p) { return acc + (num(p.signed_qty) || 0); }, 0);
    setMetric('m-symbol', data.symbol || '--');
    setMetric('m-mid', fmtPx(market.mid) + ' / ' + fmtBps(market.spread_bps));
    setMetric('m-orders', String((data.orders || []).length));
    setMetric('m-position', fmtQty(netQty), netQty >= 0 ? 'pos' : 'neg');
    setMetric('m-pnl', fmtMoney(pnl.net), cls(pnl.net));
    setMetric('m-bias', fmtBps((data.bias || {}).total));
    el('pnl-breakdown').textContent = 'u ' + fmtMoney(pnl.unrealized) + '  r ' + fmtMoney(pnl.realized) + '  fees ' + fmtMoney(pnl.fees).replace('+', '');
    renderPositions(positions);
    renderOrders(data.orders || []);
    renderFills(data.fills || []);
    drawPnl(data.pnl_series || []);
    var errors = data.errors || {};
    var count = Object.keys(errors).length;
    el('status').textContent = count ? ('live with ' + count + ' fallback') : 'live';
    el('status').className = count ? 'warn' : '';
  } catch (e) {
    el('status').textContent = 'offline';
    el('status').className = 'warn';
  } finally {
    loadTrading._loading = false;
  }
}

function startClock() {
  function tick() {
    el('clock').textContent = new Date().toUTCString().replace(/.*(\d{2}:\d{2}:\d{2}).*/, '$1') + ' UTC';
  }
  tick();
  setInterval(tick, 1000);
}

document.addEventListener('DOMContentLoaded', function() {
  startClock();
  loadTrading();
  setInterval(loadTrading, 5000);
  window.addEventListener('resize', function() { drawPnl([]); loadTrading(); });
});
