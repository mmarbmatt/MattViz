'use strict';

function el(id) { return document.getElementById(id); }
function num(v) { var n = Number(v); return Number.isFinite(n) ? n : null; }
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function(c) {
    return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
  });
}
function cls(v) { var n = num(v); return n == null ? '' : (n >= 0 ? 'pos' : 'neg'); }
function fmtBps(v) { var n = num(v); return n == null ? '--' : n.toFixed(Math.abs(n) >= 10 ? 1 : 2); }
function fmtPx(v) {
  var n = num(v); if (n == null) return '--';
  if (Math.abs(n) >= 1000) return n.toFixed(2);
  if (Math.abs(n) >= 1) return n.toFixed(4);
  if (Math.abs(n) >= 0.001) return n.toFixed(6);
  return n.toFixed(8);
}
function fmtMoney(v) {
  var n = num(v); if (n == null) return '--';
  var abs = Math.abs(n);
  if (abs >= 1e9) return '$' + (n / 1e9).toFixed(2) + 'B';
  if (abs >= 1e6) return '$' + (n / 1e6).toFixed(2) + 'M';
  if (abs >= 1e3) return '$' + (n / 1e3).toFixed(1) + 'K';
  return '$' + n.toFixed(2);
}
function ageText(tsMs) {
  if (!tsMs) return '--';
  var age = Math.max(0, Date.now() - Number(tsMs));
  if (age < 60000) return Math.round(age / 1000) + 's';
  if (age < 3600000) return Math.round(age / 60000) + 'm';
  return Math.round(age / 3600000) + 'h';
}

var rows = [];
var assumptions = {};
var lastTs = 0;
var sortKey = 'score';
var sortDir = -1;

async function fetchJson(url, timeoutMs) {
  var controller = new AbortController();
  var tid = setTimeout(function() { controller.abort(); }, timeoutMs || 45000);
  try {
    var resp = await fetch(url, { cache: 'no-store', signal: controller.signal });
    var data = await resp.json();
    if (!resp.ok) throw new Error((data && data.error) || ('HTTP ' + resp.status));
    return data;
  } finally {
    clearTimeout(tid);
  }
}

function filteredRows() {
  var q = String(el('filter-search').value || '').trim().toUpperCase();
  var minVol = num(el('filter-volume').value);
  var minEdge = num(el('filter-edge').value);
  var profitableOnly = !!el('filter-profitable').checked;
  var out = rows.filter(function(r) {
    if (q && String(r.product_id || '').indexOf(q) < 0 && String(r.base || '').indexOf(q) < 0) return false;
    if (minVol != null && Number(r.quote_volume_24h || 0) < minVol) return false;
    if (minEdge != null && Number(r.excess_bps || -999999) < minEdge) return false;
    if (profitableOnly && !r.profitable) return false;
    return true;
  });
  out.sort(function(a, b) {
    var av = a[sortKey], bv = b[sortKey];
    if (typeof av === 'string' || typeof bv === 'string') return sortDir * String(av || '').localeCompare(String(bv || ''));
    var an = num(av), bn = num(bv);
    if (an == null && bn == null) return 0;
    if (an == null) return 1;
    if (bn == null) return -1;
    return sortDir * (an - bn);
  });
  return out;
}

function render() {
  var body = el('screener-body');
  var empty = el('empty');
  var visible = filteredRows();
  body.innerHTML = '';
  empty.style.display = visible.length ? 'none' : 'flex';
  visible.forEach(function(r) {
    var tr = document.createElement('tr');
    var status = r.profitable ? '<span class="pill good">yes</span>' : '<span class="pill bad">no</span>';
    tr.innerHTML = [
      '<td class="left"><a class="pair-link" href="/trading?symbol=' + encodeURIComponent(r.product_id) + '">' + esc(r.product_id) + '</a><span class="sub">' + status + '</span></td>',
      '<td>' + fmtBps(r.score) + '</td>',
      '<td class="' + cls(r.excess_bps) + '">' + fmtBps(r.excess_bps) + '<span class="sub">req ' + fmtBps(r.required_spread_bps) + '</span></td>',
      '<td>' + fmtBps(r.spread_bps) + '</td>',
      '<td>' + fmtMoney(r.quote_volume_24h) + '</td>',
      '<td>' + fmtMoney(r.edge_pool_usdt) + '</td>',
      '<td>' + fmtPx(r.price) + '</td>',
      '<td>' + fmtPx(r.bid) + '<span class="sub">sz ' + fmtPx(r.bid_size) + '</span></td>',
      '<td>' + fmtPx(r.ask) + '<span class="sub">sz ' + fmtPx(r.ask_size) + '</span></td>',
      '<td>' + fmtBps(r.tick_bps) + '</td>',
      '<td>' + fmtMoney(r.min_notional) + '</td>',
      '<td>' + (num(r.max_leverage) == null ? '--' : num(r.max_leverage).toFixed(0) + 'x') + '</td>'
    ].join('');
    body.appendChild(tr);
  });
  var profitable = rows.filter(function(r) { return r.profitable; }).length;
  var best = rows.length ? rows.reduce(function(acc, r) {
    return Number(r.excess_bps || -999999) > Number(acc.excess_bps || -999999) ? r : acc;
  }, rows[0]) : null;
  el('metric-count').textContent = String(rows.length);
  el('metric-profitable').textContent = String(profitable);
  el('metric-edge').textContent = best ? (best.product_id + ' ' + fmtBps(best.excess_bps)) : '--';
  el('metric-required').textContent = fmtBps(assumptions.required_base_bps) + ' bps';
  el('metric-age').textContent = ageText(lastTs);
}

async function load(refresh) {
  if (load._loading) return;
  load._loading = true;
  el('status').textContent = refresh ? 'refreshing' : 'loading';
  try {
    var data = await fetchJson('/api/screener' + (refresh ? '?refresh=1' : ''), 60000);
    rows = data.rows || [];
    assumptions = data.assumptions || {};
    lastTs = Number(data.ts_ms) || Date.now();
    render();
    el('status').textContent = 'live';
    el('status').className = '';
  } catch (e) {
    el('status').textContent = 'offline';
    el('status').className = 'warn';
  } finally {
    load._loading = false;
  }
}

function startClock() {
  function tick() {
    el('clock').textContent = new Date().toUTCString().replace(/.*(\d{2}:\d{2}:\d{2}).*/, '$1') + ' UTC';
    render();
  }
  tick();
  setInterval(tick, 1000);
}

document.addEventListener('DOMContentLoaded', function() {
  startClock();
  ['filter-search', 'filter-volume', 'filter-edge', 'filter-profitable'].forEach(function(id) {
    el(id).addEventListener('input', render);
  });
  document.querySelectorAll('thead th[data-sort]').forEach(function(th) {
    th.addEventListener('click', function() {
      var key = th.getAttribute('data-sort');
      if (sortKey === key) sortDir *= -1;
      else { sortKey = key; sortDir = key === 'product_id' ? 1 : -1; }
      render();
    });
  });
  el('refresh-btn').addEventListener('click', function() { load(true); });
  load(false);
  setInterval(function() { load(false); }, 20000);
});
