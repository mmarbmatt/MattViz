'use strict';

function el(id) { return document.getElementById(id); }
function num(v) { var n = Number(v); return Number.isFinite(n) ? n : null; }
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function(c) {
    return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
  });
}
function cls(v) { var n = num(v); return n == null ? '' : (n >= 0 ? 'pos' : 'neg'); }
function fmtM(v) {
  var n = num(v); if (n == null) return '--';
  return (n >= 0 ? '+' : '') + n.toFixed(2);
}
function fmtPct(v) {
  var n = num(v); if (n == null) return '--';
  return (n * 100).toFixed(1) + '%';
}
function fmtNum(v, d) {
  var n = num(v); if (n == null) return '--';
  return n.toFixed(d != null ? d : 2);
}
function fmtPx(v) {
  var n = num(v); if (n == null) return '--';
  if (Math.abs(n) >= 1000) return n.toFixed(2);
  if (Math.abs(n) >= 1) return n.toFixed(4);
  return n.toFixed(6);
}
function fmtQty(v) {
  var n = num(v); if (n == null) return '--';
  return Math.abs(n) >= 1 ? n.toFixed(4) : n.toFixed(6).replace(/0+$/, '').replace(/\.$/, '');
}
function timeText(ms) {
  var n = num(ms); if (!n) return '--';
  return new Date(n).toISOString().replace('T', ' ').slice(0, 19);
}

// ---- Clock ----
function tickClock() {
  el('clock').textContent = new Date().toISOString().slice(11, 19) + ' UTC';
}
setInterval(tickClock, 1000);
tickClock();

// ---- Mode toggle ----
var _mode = 'simple';
function setMode(m) {
  _mode = m;
  el('view-simple').style.display = m === 'simple' ? '' : 'none';
  el('view-pro').style.display = m === 'pro' ? '' : 'none';
  el('btn-simple').className = 'mode-btn' + (m === 'simple' ? ' active' : '');
  el('btn-pro').className = 'mode-btn' + (m === 'pro' ? ' active' : '');
  if (m === 'pro' && _data) {
    // redraw canvas after becoming visible so offsetWidth is correct
    setTimeout(function() { drawPro(_data.pro); }, 10);
  }
}

// ---- Fetch ----
async function fetchJson(url) {
  var resp = await fetch(url, { cache: 'no-store' });
  var data = await resp.json();
  if (!resp.ok) throw new Error((data && data.error) || ('HTTP ' + resp.status));
  return data;
}

function buildUrl() {
  var days = el('f-days').value;
  var sym = (el('f-symbol').value || '').trim();
  var url = '/api/journal?days=' + encodeURIComponent(days);
  if (sym) url += '&symbol=' + encodeURIComponent(sym);
  return url;
}

var _data = null;

async function reload() {
  el('status').textContent = 'loading\u2026';
  try {
    _data = await fetchJson(buildUrl());
    el('status').textContent = 'ok \u2014 ' + _data.trade_count + ' trades';
    el('j-updated').textContent = 'Updated ' + new Date().toISOString().slice(11, 19) + ' UTC';
    render();
  } catch (e) {
    el('status').textContent = 'error: ' + e.message;
  }
}

function render() {
  if (!_data) return;
  renderSimple(_data.simple || {});
  renderTrades(_data.recent_trades || []);
  if (_mode === 'pro') drawPro(_data.pro || {});
}

// ---- Simple ----
function renderSimple(s) {
  var wr = num(s.win_rate);
  el('s-winrate').textContent = wr != null ? (wr * 100).toFixed(1) + '%' : '--';
  el('s-winrate').className = 'v ' + (wr != null ? (wr >= 0.5 ? 'pos' : 'neg') : '');

  var pf = num(s.profit_factor);
  el('s-pf').textContent = pf != null ? (pf >= 999 ? '\u221e' : pf.toFixed(2)) : '--';
  el('s-pf').className = 'v ' + (pf != null ? (pf >= 1 ? 'pos' : 'neg') : '');

  el('s-pnl').textContent = fmtM(s.total_pnl);
  el('s-pnl').className = 'v ' + cls(s.total_pnl);

  el('s-trades').textContent = s.total_trades != null ? String(s.total_trades) : '--';
  el('s-trades').className = 'v';

  el('s-avgwin').textContent = fmtM(s.avg_win);
  el('s-avgloss').textContent = fmtM(s.avg_loss);

  el('s-best').textContent = fmtM(s.best_trade);
  el('s-best').className = 'v ' + cls(s.best_trade);

  el('s-worst').textContent = fmtM(s.worst_trade);
  el('s-worst').className = 'v ' + cls(s.worst_trade);

  el('s-avg').textContent = fmtM(s.avg_trade_pnl);
  el('s-avg').className = 'v ' + cls(s.avg_trade_pnl);

  var streak = num(s.current_streak);
  el('s-streak').textContent = streak != null
    ? (streak > 0 ? '+' + streak + ' W' : streak < 0 ? Math.abs(streak) + ' L' : '\u2014')
    : '--';
  el('s-streak').className = 'v ' + (streak > 0 ? 'pos' : streak < 0 ? 'neg' : 'muted');

  el('s-gprofit').textContent = fmtM(s.gross_profit);
  el('s-fees').textContent = s.total_fees != null ? fmtM(-Math.abs(s.total_fees)) : '--';
}

// ---- Trades table ----
function renderTrades(trades) {
  var body = el('trades-body');
  var empty = el('trades-empty');
  if (!body) return;
  if (!trades || !trades.length) {
    body.innerHTML = '';
    if (empty) empty.style.display = 'flex';
    return;
  }
  if (empty) empty.style.display = 'none';
  var html = '';
  for (var i = 0; i < Math.min(trades.length, 60); i++) {
    var t = trades[i];
    var posLabel = t.side === 'SELL' ? 'LONG' : t.side === 'BUY' ? 'SHORT' : (t.side || '?');
    var posClass = posLabel === 'LONG' ? 'LONG' : 'SHORT';
    html += '<tr>' +
      '<td class="left" style="color:#71717a">' + esc(timeText(t.ts_ms)) + '</td>' +
      '<td class="left">' + esc(t.symbol || '--') + '</td>' +
      '<td class="left"><span class="side ' + posClass + '">' + posLabel + '</span></td>' +
      '<td>' + fmtPx(t.price) + '</td>' +
      '<td>' + fmtQty(t.size) + '</td>' +
      '<td class="' + cls(t.net_pnl) + '">' + fmtM(t.net_pnl) + '</td>' +
      '</tr>';
  }
  body.innerHTML = html;
}

// ---- Pro metrics ----
function drawPro(p) {
  if (!p) return;

  // Risk-adjusted metrics
  setProMetric('p-sharpe', p.sharpe_ratio, 2, function(n) { return n >= 1 ? 'pos' : n >= 0 ? '' : 'neg'; });
  setProMetric('p-sortino', p.sortino_ratio, 2, function(n) { return n >= 1 ? 'pos' : n >= 0 ? '' : 'neg'; });
  setProMetric('p-calmar', p.calmar_ratio, 2, function(n) { return n >= 1 ? 'pos' : 'neg'; });

  var mdd = num(p.max_drawdown_abs);
  el('p-mdd').textContent = mdd != null ? fmtM(mdd) : '--';
  var mddPct = num(p.max_drawdown_pct);
  el('p-mdd-pct').textContent = mddPct != null ? mddPct.toFixed(1) + '% of peak' : '--';

  var kelly = num(p.kelly_criterion);
  el('p-kelly').textContent = kelly != null ? kelly.toFixed(1) + '%' : '--';
  el('p-kelly').className = 'v ' + (kelly != null ? (kelly > 0 ? 'pos' : 'neg') : '');

  el('p-exp').textContent = fmtM(p.expectancy);
  el('p-exp').className = 'v ' + cls(p.expectancy);

  setProMetric('p-rec', p.recovery_factor, 2, function(n) { return n >= 1 ? 'pos' : 'neg'; });

  var varVal = num(p.var_95);
  el('p-var').textContent = varVal != null ? fmtM(varVal) : '--';
  el('p-var').className = 'v ' + cls(varVal);

  var r = num(p.avg_r_multiple);
  el('p-r').textContent = r != null ? r.toFixed(2) + 'R' : '--';
  el('p-r').className = 'v ' + (r != null ? (r >= 1 ? 'pos' : r >= 0 ? '' : 'neg') : '');

  el('p-wstreak').textContent = p.consecutive_wins_max != null ? String(p.consecutive_wins_max) : '--';
  el('p-lstreak').textContent = p.consecutive_losses_max != null ? String(p.consecutive_losses_max) : '--';

  // Charts
  if (p.equity_curve && p.equity_curve.length > 1) drawEquity(p.equity_curve);
  renderSymbolTable(p.by_symbol || []);
  renderSideBreakdown(p.by_side || {});
  if (p.by_hour) drawBar('hour-chart', p.by_hour, function(d) { return d.h; }, function(d) { return d.pnl; });
  if (p.by_weekday) drawBar('weekday-chart', p.by_weekday, function(d) { return d.day; }, function(d) { return d.pnl; });
}

function setProMetric(id, val, dec, colorFn) {
  var n = num(val);
  el(id).textContent = n != null ? n.toFixed(dec) : '--';
  el(id).className = 'v ' + (n != null ? colorFn(n) : '');
}

// ---- Symbol table ----
function renderSymbolTable(rows) {
  var body = el('sym-body');
  var empty = el('sym-empty');
  if (!body) return;
  if (!rows.length) {
    body.innerHTML = '';
    if (empty) empty.style.display = 'flex';
    return;
  }
  if (empty) empty.style.display = 'none';
  var html = '';
  for (var i = 0; i < rows.length; i++) {
    var s = rows[i];
    var wr = num(s.win_rate);
    html += '<tr>' +
      '<td class="left">' + esc(s.symbol) + '</td>' +
      '<td>' + esc(s.n) + '</td>' +
      '<td class="' + (wr != null && wr >= 0.5 ? 'pos' : 'neg') + '">' + (wr != null ? (wr * 100).toFixed(0) + '%' : '--') + '</td>' +
      '<td class="' + cls(s.pnl) + '">' + fmtM(s.pnl) + '</td>' +
      '</tr>';
  }
  body.innerHTML = html;
}

// ---- Side breakdown ----
function renderSideBreakdown(bySide) {
  var container = el('side-breakdown');
  if (!container) return;
  var html = '';
  ['LONG', 'SHORT'].forEach(function(side) {
    var d = bySide[side] || { n: 0, pnl: 0, win_rate: 0, avg_pnl: 0 };
    var color = side === 'LONG' ? '#34d399' : '#f87171';
    var wr = num(d.win_rate);
    html += '<div class="j-side-card">' +
      '<div class="j-side-label" style="color:' + color + '">' + side + '</div>' +
      '<div class="j-side-row"><span>Trades</span><b>' + (d.n || 0) + '</b></div>' +
      '<div class="j-side-row"><span>Win Rate</span><b class="' + (wr != null && wr >= 0.5 ? 'pos' : 'neg') + '">' + (wr != null ? (wr * 100).toFixed(1) + '%' : '--') + '</b></div>' +
      '<div class="j-side-row"><span>Total PnL</span><b class="' + cls(d.pnl) + '">' + fmtM(d.pnl) + '</b></div>' +
      '<div class="j-side-row"><span>Avg PnL</span><b class="' + cls(d.avg_pnl) + '">' + fmtM(d.avg_pnl) + '</b></div>' +
      '</div>';
  });
  container.innerHTML = html;
}

// ---- Equity curve ----
function drawEquity(points) {
  var canvas = el('equity-chart');
  if (!canvas) return;
  var W = canvas.parentElement ? canvas.parentElement.clientWidth : 800;
  var H = 160;
  canvas.width = W;
  canvas.height = H;
  var ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, W, H);

  var values = points.map(function(p) { return p.v; });
  var minV = Math.min.apply(null, values);
  var maxV = Math.max.apply(null, values);
  var range = maxV - minV || 1;
  var pad = { t: 16, r: 16, b: 24, l: 58 };
  var cw = W - pad.l - pad.r;
  var ch = H - pad.t - pad.b;
  var n = points.length;

  function xp(i) { return pad.l + (i / Math.max(n - 1, 1)) * cw; }
  function yp(v) { return pad.t + (1 - (v - minV) / range) * ch; }

  // Grid lines + labels
  ctx.font = '10px Inter, system-ui, sans-serif';
  ctx.textAlign = 'right';
  for (var g = 0; g <= 4; g++) {
    var gy = pad.t + (g / 4) * ch;
    ctx.strokeStyle = '#18181b';
    ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(pad.l, gy); ctx.lineTo(W - pad.r, gy); ctx.stroke();
    var gv = maxV - (g / 4) * range;
    ctx.fillStyle = '#52525b';
    ctx.fillText((gv >= 0 ? '+' : '') + gv.toFixed(0), pad.l - 4, gy + 3);
  }

  // Zero line
  if (minV < 0 && maxV > 0) {
    ctx.strokeStyle = '#3f3f46';
    ctx.lineWidth = 1;
    var zy = yp(0);
    ctx.beginPath(); ctx.moveTo(pad.l, zy); ctx.lineTo(W - pad.r, zy); ctx.stroke();
  }

  // Filled area
  ctx.beginPath();
  ctx.moveTo(xp(0), yp(values[0]));
  for (var i = 1; i < n; i++) ctx.lineTo(xp(i), yp(values[i]));
  ctx.lineTo(xp(n - 1), pad.t + ch);
  ctx.lineTo(xp(0), pad.t + ch);
  ctx.closePath();
  var grad = ctx.createLinearGradient(0, pad.t, 0, pad.t + ch);
  grad.addColorStop(0, 'rgba(52,211,153,0.20)');
  grad.addColorStop(1, 'rgba(52,211,153,0.00)');
  ctx.fillStyle = grad;
  ctx.fill();

  // Line
  ctx.beginPath();
  ctx.moveTo(xp(0), yp(values[0]));
  for (var i = 1; i < n; i++) ctx.lineTo(xp(i), yp(values[i]));
  ctx.strokeStyle = '#34d399';
  ctx.lineWidth = 1.5;
  ctx.lineJoin = 'round';
  ctx.stroke();

  // Start/end dots
  ctx.fillStyle = '#34d399';
  ctx.beginPath(); ctx.arc(xp(n - 1), yp(values[n - 1]), 3, 0, Math.PI * 2); ctx.fill();

  // Date labels
  ctx.fillStyle = '#3f3f46';
  ctx.textAlign = 'left';
  var first = new Date(points[0].ts_ms).toISOString().slice(0, 10);
  var last = new Date(points[n - 1].ts_ms).toISOString().slice(0, 10);
  ctx.fillText(first, pad.l, H - 4);
  ctx.textAlign = 'right';
  ctx.fillText(last, W - pad.r, H - 4);
}

// ---- Bar chart (hour/weekday) ----
function drawBar(canvasId, data, labelFn, valueFn) {
  var canvas = el(canvasId);
  if (!canvas) return;
  var W = canvas.parentElement ? canvas.parentElement.clientWidth : 600;
  var H = 110;
  canvas.width = W;
  canvas.height = H;
  var ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, W, H);

  var values = data.map(valueFn);
  var maxAbs = Math.max.apply(null, values.map(Math.abs).concat([0.01]));
  var pad = { t: 8, r: 10, b: 22, l: 10 };
  var cw = W - pad.l - pad.r;
  var ch = H - pad.t - pad.b;
  var n = data.length;
  var slot = cw / n;
  var barW = Math.max(2, slot * 0.65);
  var midY = pad.t + ch / 2;

  // Zero line
  ctx.strokeStyle = '#3f3f46';
  ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(pad.l, midY); ctx.lineTo(W - pad.r, midY); ctx.stroke();

  ctx.font = '9px Inter, system-ui, sans-serif';
  ctx.textAlign = 'center';

  for (var i = 0; i < n; i++) {
    var v = valueFn(data[i]);
    var x = pad.l + i * slot + slot / 2 - barW / 2;
    var barH = Math.max(1, Math.abs(v) / maxAbs * (ch / 2 - 4));
    var y = v >= 0 ? midY - barH : midY;
    ctx.fillStyle = v >= 0 ? 'rgba(52,211,153,0.80)' : 'rgba(248,113,113,0.80)';
    ctx.fillRect(x, y, barW, barH);

    ctx.fillStyle = '#52525b';
    ctx.fillText(String(labelFn(data[i])), x + barW / 2, H - 5);
  }
}

// ---- Init ----
setInterval(reload, 30000);
reload();
