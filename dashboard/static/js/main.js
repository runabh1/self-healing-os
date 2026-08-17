/**
 * main.js — WebSocket connection, mode toggle, data routing, toasts
 *
 * Connects to the Aggregator WebSocket (URL read from meta tag injected by Flask).
 * Receives live_update and initial_state messages.
 * Routes data to graph.js, timeline.js, and explainability.js.
 *
 * Also supports the Naive vs Causal mode toggle:
 *  - Naive mode: simulates restarting every anomalous node (no causal filter)
 *  - Causal mode: only root-cause node is targeted (real system behavior)
 */

'use strict';

// ── Config ─────────────────────────────────────────────────────
// Proxy REST requests through Flask dashboard (/api), avoiding CORS/cross-port issues
const API_BASE   = '/api';

// For WebSocket, dynamically derive target from meta tag or window hostname
const _aggMeta   = document.querySelector('meta[name="aggregator-url"]');
let _aggHttp     = _aggMeta && _aggMeta.content ? _aggMeta.content : `http://${window.location.hostname}:9000`;
if (_aggHttp.includes('localhost') || _aggHttp.includes('127.0.0.1')) {
  _aggHttp = _aggHttp.replace('localhost', window.location.hostname).replace('127.0.0.1', window.location.hostname);
}
const WS_URL     = _aggHttp.replace(/^http/, 'ws') + '/live';
const RECONNECT_MS = 3000;
const POLL_MS      = 2000;  // fallback polling if WS unavailable

// ── State ──────────────────────────────────────────────────────
let ws = null;
let wsAlive = false;
let currentMode = 'causal';   // 'naive' | 'causal'
let latestGraph = null;
let latestIncidents = null;
let pollTimer = null;
let connectAttempts = 0;

// ── Boot ───────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  connectWS();
  // Fallback: also poll REST every 5s for robustness
  setInterval(fallbackPoll, 5000);
});

// ── WebSocket ──────────────────────────────────────────────────
function connectWS() {
  updateConnStatus('connecting', 'Connecting…');
  connectAttempts++;

  try {
    ws = new WebSocket(WS_URL);
  } catch (e) {
    handleWSError();
    return;
  }

  ws.onopen = () => {
    wsAlive = true;
    connectAttempts = 0;
    updateConnStatus('live', 'Live');
    showToast('Connected to aggregator', 'success');
  };

  ws.onmessage = (event) => {
    try {
      const msg = JSON.parse(event.data);
      handleMessage(msg);
    } catch (e) {
      console.warn('WS parse error:', e);
    }
  };

  ws.onclose = () => {
    wsAlive = false;
    const delay = Math.min(RECONNECT_MS * connectAttempts, 15000);
    updateConnStatus('error', `Reconnecting in ${(delay/1000).toFixed(0)}s…`);
    setTimeout(connectWS, delay);
  };

  ws.onerror = () => {
    wsAlive = false;
    handleWSError();
  };
}

function handleWSError() {
  updateConnStatus('error', 'WS failed — polling');
  showToast('WebSocket unavailable — using REST polling', 'warn');
  if (!pollTimer) {
    pollTimer = setInterval(fallbackPoll, POLL_MS);
  }
}

// ── Message handler ────────────────────────────────────────────
function handleMessage(msg) {
  if (msg.type === 'ping') return;

  if (msg.type === 'initial_state') {
    latestGraph = msg.graph;
    latestIncidents = msg.incidents;
    renderAll();
    return;
  }

  if (msg.type === 'live_update') {
    latestGraph = msg.graph || latestGraph;

    // Fetch fresh incidents from REST (WS doesn't carry full incident list)
    fetchIncidents().then(data => {
      latestIncidents = data;
      renderAll();

      // Update active incident count in topbar
      const activeCount = msg.active_incidents || 0;
      document.getElementById('activeIncidents').textContent = activeCount;
      const pill = document.getElementById('incidentPill');
      if (activeCount > 0) {
        pill.classList.add('pulse-red');
      } else {
        pill.classList.remove('pulse-red');
      }
    });
    return;
  }
}

// ── REST fallback ──────────────────────────────────────────────
async function fallbackPoll() {
  if (wsAlive) return;  // don't double-poll if WS is working
  try {
    const [graph, incidents] = await Promise.all([
      fetch(`${API_BASE}/graph`).then(r => r.json()),
      fetchIncidents(),
    ]);
    latestGraph = graph;
    latestIncidents = incidents;
    renderAll();
  } catch (e) {
    updateConnStatus('error', 'Aggregator unreachable');
  }
}

async function fetchIncidents() {
  try {
    return await fetch(`${API_BASE}/incidents`).then(r => r.json());
  } catch {
    return latestIncidents || { incidents: [], stats: {} };
  }
}

const CHART_COLORS = ['#6366f1', '#06b6d4', '#f59e0b', '#ef4444', '#a855f7', '#22c55e'];
let timeRange = '1h';
let timeSeries = [];
let anomalyChart = null;

function getNodeKey(node) {
  return node.id || `${node.node_id || 'host'}:${node.pid || '0'}`;
}

function renderAll() {
  if (!latestGraph && !latestIncidents) return;

  const graphData = applyModeFilter(latestGraph, latestIncidents, currentMode);
  appendTimeSeries(graphData);
  renderClusterStatsStrip(graphData, latestIncidents);
  renderStatusSummary(graphData, latestIncidents);
  renderTrendChart(graphData);
  renderNodeCards(graphData, latestIncidents);
  window.Timeline?.update(latestIncidents);
  window.Timeline?.cacheIncidents(latestIncidents?.incidents || []);
  window.FaultInjector?.onGraphUpdate(graphData, latestIncidents);

  const stats = latestIncidents?.stats || {};
  document.getElementById('restartsAvoided').textContent = stats.total_unnecessary_restarts_avoided || 0;
}

function appendTimeSeries(graphData) {
  if (!graphData) return;
  const timestamp = Date.now();
  const snapshot = (graphData.nodes || []).map(node => ({
    key: getNodeKey(node),
    name: node.name || node.id || 'unknown',
    host: node.node_id || 'unknown',
    anomaly: node.anomaly_score || 0,
  }));

  timeSeries.push({ ts: timestamp, nodes: snapshot });
  const maxPoints = timeRange === '24h' ? 288 : 72;
  if (timeSeries.length > maxPoints) timeSeries.splice(0, timeSeries.length - maxPoints);
}

function renderClusterStatsStrip(graphData, incidentData) {
  const strip = document.getElementById('clusterStatsStrip');
  if (!strip) return;
  const nodes = graphData?.nodes || [];
  const avgAnomaly = nodes.length ? (nodes.reduce((acc, n) => acc + (n.anomaly_score || 0), 0) / nodes.length).toFixed(2) : '0.00';
  const avgCpu = nodes.length ? (nodes.reduce((acc, n) => acc + (n.cpu_pct || 0), 0) / nodes.length).toFixed(1) : '0.0';
  const ACTIVE_STATUSES = ['active', 'detected', 'remediating', 'validating'];
  const activeIncidents = incidentData?.incidents?.filter(i => ACTIVE_STATUSES.includes(i.status)).length || 0;
  const rootCauseCount = (graphData?.nodes || []).filter(n => n.is_root_cause || n.id === graphData?.root_cause_node).length;

  strip.innerHTML = `
    <div class="stat-card"><span>Avg Anomaly Score</span><strong>${avgAnomaly}</strong></div>
    <div class="stat-card"><span>Avg CPU</span><strong>${avgCpu}%</strong></div>
    <div class="stat-card"><span>Active Incidents</span><strong>${activeIncidents}</strong></div>
    <div class="stat-card"><span>Root Causes Detected</span><strong>${rootCauseCount}</strong></div>
  `;
}

const SUMMARY_ICONS = {
  server: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2" width="20" height="8" rx="2" ry="2"></rect><rect x="2" y="14" width="20" height="8" rx="2" ry="2"></rect><line x1="6" y1="6" x2="6.01" y2="6"></line><line x1="6" y1="18" x2="6.01" y2="18"></line></svg>`,
  check: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"></path><polyline points="22 4 12 14.01 9 11.01"></polyline></svg>`,
  zap: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon></svg>`,
  alert: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>`,
  flame: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 3.5z"></path></svg>`,
  target: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><circle cx="12" cy="12" r="6"></circle><circle cx="12" cy="12" r="2"></circle></svg>`,
  siren: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2v4M4.93 10.93l-2.83-2.83M19.07 10.93l2.83-2.83M12 14a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM6 18h12M4 22h16"></path></svg>`
};

function renderStatusSummary(graphData, incidentData) {
  const row = document.getElementById('statusSummaryRow');
  if (!row) return;

  const nodes = graphData?.nodes || [];
  const totalNodes = nodes.length;
  const elevated = nodes.filter(n => (n.anomaly_score || 0) >= 0.45).length;
  const anomalous = nodes.filter(n => (n.anomaly_score || 0) >= 0.7).length;
  const predictedRisk = nodes.filter(n => n.predicted_risk && (n.anomaly_score || 0) < 0.5).length;
  const ACTIVE_STATUSES_2 = ['detected', 'remediating', 'validating', 'dry_run'];
  const rootCause = nodes.filter(n => n.is_root_cause || n.id === graphData?.root_cause_node).length;
  const activeIncidents = incidentData?.incidents?.filter(i => ACTIVE_STATUSES_2.includes(i.status)).length || 0;

  row.innerHTML = `
    ${summaryCard('Total Nodes', totalNodes, SUMMARY_ICONS.server, 'blue')}
    ${summaryCard('Online', totalNodes, SUMMARY_ICONS.check, 'green')}
    ${summaryCard('Predicted Risk', predictedRisk, SUMMARY_ICONS.zap, 'amber')}
    ${summaryCard('Elevated', elevated, SUMMARY_ICONS.alert, 'orange')}
    ${summaryCard('Anomalous', anomalous, SUMMARY_ICONS.flame, 'red')}
    ${summaryCard('Root Cause', rootCause, SUMMARY_ICONS.target, 'purple')}
    ${summaryCard('Active Incidents', activeIncidents, SUMMARY_ICONS.siren, 'red')}
  `;
}

function summaryCard(label, value, iconSvg, tone) {
  return `
    <div class="status-summary-card status-summary-card--${tone}">
      <div class="summary-icon">${iconSvg}</div>
      <div class="summary-value">${value}</div>
      <div class="summary-label">${label}</div>
    </div>
  `;
}

function renderTrendChart(graphData) {
  const canvas = document.getElementById('anomalyChart');
  const legend = document.getElementById('chartLegend');
  if (!canvas || !legend) return;

  const series = buildTrendSeries(graphData);
  legend.innerHTML = series.map((item, index) => `
    <div class="chart-legend-item">
      <span class="chart-legend-color" style="background:${item.borderColor}"></span>
      ${item.label}
    </div>
  `).join('');

  const labels = timeSeries.map(point => new Date(point.ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }));
  const datasets = series.map((item, index) => ({
    label: item.label,
    data: item.data,
    borderColor: item.borderColor,
    backgroundColor: item.backgroundColor,
    tension: 0.25,
    pointRadius: 0,
    fill: false,
    borderWidth: 2,
  }));

  if (anomalyChart) {
    anomalyChart.data.labels = labels;
    anomalyChart.data.datasets = datasets;
    anomalyChart.update();
    return;
  }

  anomalyChart = new Chart(canvas, {
    type: 'line',
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: {
          type: 'category',
          grid: { color: 'rgba(148,163,184,0.12)' },
          ticks: { color: '#64748b' },
        },
        y: {
          beginAtZero: true,
          max: 1,
          ticks: { color: '#64748b', callback: v => `${v * 100}%` },
          grid: { color: 'rgba(148,163,184,0.12)' },
        },
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            label: ctx => `${ctx.dataset.label}: ${(ctx.parsed.y * 100).toFixed(1)}%`,
          },
        },
      },
    },
  });
}

function buildTrendSeries(graphData) {
  const latest = (graphData?.nodes || []).map(node => ({
    key: getNodeKey(node),
    label: `${node.name || node.id || 'unknown'} @ ${node.node_id || 'host'}`,
    score: node.anomaly_score || 0,
  }));

  const topNodes = latest
    .sort((a, b) => b.score - a.score)
    .slice(0, 5);

  return topNodes.map((node, idx) => {
    const color = CHART_COLORS[idx % CHART_COLORS.length];
    const data = timeSeries.map(snapshot => {
      const match = snapshot.nodes.find(n => n.key === node.key);
      return match ? match.anomaly : 0;
    });
    return {
      label: node.label,
      data,
      borderColor: color,
      backgroundColor: `${color}33`,
    };
  });
}

function renderNodeCards(graphData, incidentData) {
  const grid = document.getElementById('nodeCardGrid');
  if (!grid) return;

  const nodes = (graphData?.nodes || []).map(node => ({
    ...node,
    key: getNodeKey(node),
    label: node.name || node.id || 'unknown',
    anomaly: node.anomaly_score || 0,
    host: node.node_id || 'unknown',
    cpu: node.cpu_pct || 0,
    mem: node.rss_bytes || 0,
    fd: node.fd_count || 0,
    root: node.is_root_cause || node.id === graphData?.root_cause_node,
    predRisk: node.predicted_risk && !(node.is_root_cause) && (node.anomaly_score || 0) < 0.5,
  }));

  if (!nodes.length) {
    grid.innerHTML = '<div class="node-card-placeholder">No monitored nodes available yet.</div>';
    return;
  }

  const edgeMap = (graphData?.edges || []).reduce((acc, edge) => {
    const source = edge.source || edge.src;
    const target = edge.target || edge.dst;
    if (!acc[source]) acc[source] = [];
    acc[source].push(target);
    return acc;
  }, {});

  const nodeByKey = Object.fromEntries(nodes.map(node => [node.key, node]));

  const maxVisibleNodes = 12;
  const visibleNodes = nodes
    .slice()
    .sort((a, b) => {
      if (a.root !== b.root) return a.root ? -1 : 1;
      return b.anomaly - a.anomaly;
    })
    .slice(0, maxVisibleNodes);

  const hiddenCount = Math.max(0, nodes.length - visibleNodes.length);
  const summaryBanner = hiddenCount > 0
    ? `<div class="node-card-summary">Showing top ${visibleNodes.length} of ${nodes.length} monitored nodes</div>`
    : '';

  grid.innerHTML = `${summaryBanner}${visibleNodes.map(node => {
    const status = node.root ? 'ROOT CAUSE'
      : node.predRisk ? 'PREDICTED RISK'
      : node.anomaly >= 0.7 ? 'ANOMALOUS'
      : node.anomaly >= 0.45 ? 'ELEVATED' : 'ONLINE';
    const statusClass = node.root ? 'root'
      : node.predRisk ? 'predicted-risk'
      : node.anomaly >= 0.7 ? 'anomalous'
      : node.anomaly >= 0.45 ? 'elevated' : 'online';
    const affected = node.root ? (edgeMap[node.key] || []).map(target => nodeByKey[target]?.label || target) : [];
    const sparkValues = buildSparklineValues(node.key);
    return `
      <article class="node-card ${node.root ? 'node-card--root' : ''}">
        <div class="node-card__header">
          <div class="node-card__title">${node.label}</div>
          <div class="node-card__meta">
            <span>${node.host}</span>
            <span class="pill pill--${statusClass.toLowerCase()}">${status}</span>
          </div>
        </div>
        <div class="node-stats">
          ${statRow('CPU', `${node.cpu.toFixed(1)}%`, Math.min(node.cpu, 100))}
          ${statRow('Mem', window.fmtBytes(node.mem), Math.min(node.mem / (1024 * 1024 * 4), 1) * 100)}
          ${statRow('FDs', `${node.fd}`, Math.min(node.fd / 1024, 1) * 100)}
        </div>
        <div class="sparkline">${sparkValues.map(v => `<div class="sparkline-bar" style="height:${v}px"></div>`).join('')}</div>
        ${affected.length ? `<div class="node-card-footer"><strong>Affects:</strong> ${affected.slice(0, 3).join(', ')}${affected.length > 3 ? '…' : ''}</div>` : ''}
      </article>
    `;
  }).join('')}`;
}

function buildSparklineValues(key) {
  const recent = timeSeries.slice(-12);
  if (!recent.length) return Array.from({ length: 8 }, () => 6);
  const values = recent.map(snapshot => {
    const node = snapshot.nodes.find(n => n.key === key);
    return Math.round((node?.anomaly || 0) * 36) + 6;
  });
  return values;
}

function statRow(label, value, percent) {
  return `
    <div class="stat-item">
      <div>
        <div class="stat-label">${label}</div>
        <div class="stat-value">${value}</div>
      </div>
      <div class="stat-bar"><div class="stat-bar__fill" style="width:${Math.round(percent)}%"></div></div>
    </div>
  `;
}

function fmtBytes(bytes) {
  if (!bytes || bytes === 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  const index = Math.floor(Math.log(bytes) / Math.log(1024));
  const value = bytes / Math.pow(1024, index);
  return `${value.toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

function setTimeRange(range) {
  timeRange = range;
  document.querySelectorAll('.range-btn').forEach(btn => btn.classList.toggle('range-btn--active', btn.dataset.range === range));
  renderTrendChart(latestGraph);
}

// ── Mode Filter (Naive vs Causal) ──────────────────────────────
function applyModeFilter(graphData, incidentData, mode) {
  if (!graphData) return graphData;
  if (mode !== 'naive') return graphData;  // causal = no filter, use real data

  // Naive mode: visually show what WOULD happen if all anomalous nodes were targeted
  // Mark every anomalous node as a "root cause" candidate to illustrate the contrast
  const naiveGraph = JSON.parse(JSON.stringify(graphData));  // deep clone
  naiveGraph.nodes = naiveGraph.nodes.map(n => ({
    ...n,
    // In naive mode, we'd restart everything — highlight all anomalous equally
    _naiveTarget: n.anomaly_score >= 0.5,
  }));
  return naiveGraph;
}

// ── Mode Toggle ────────────────────────────────────────────────
function setMode(mode) {
  currentMode = mode;
  document.getElementById('btnNaive').classList.toggle('mode-btn--active', mode === 'naive');
  document.getElementById('btnCausal').classList.toggle('mode-btn--active', mode === 'causal');
  renderAll();

  if (mode === 'naive') {
    showToast('Naive mode: all anomalous nodes would be restarted', 'warn');
  } else {
    showToast('Causal mode: only the root cause is targeted', 'info');
  }
}

// ── Connection status ──────────────────────────────────────────
function updateConnStatus(state, label) {
  const dot   = document.getElementById('connDot');
  const labelEl = document.getElementById('connLabel');
  dot.className = `conn-dot conn-dot--${state}`;
  labelEl.textContent = label;
}

// ── Toasts ─────────────────────────────────────────────────────
window.showToast = function(message, type = 'info', durationMs = 3000) {
  const container = document.getElementById('toastContainer');
  const toast = document.createElement('div');
  toast.className = `toast toast--${type}`;
  toast.textContent = message;
  container.appendChild(toast);
  setTimeout(() => {
    toast.style.transition = 'opacity 0.3s ease';
    toast.style.opacity = '0';
    setTimeout(() => toast.remove(), 350);
  }, durationMs);
};

// ── Clear timeline button ──────────────────────────────────────
function clearTimeline() {
  window.Timeline?.clear();
  showToast('Timeline cleared (incidents still in aggregator memory)', 'info');
}

// ── Keyboard shortcuts ─────────────────────────────────────────
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') closeModal();
  if (e.key === 'n' && !e.ctrlKey) setMode('naive');
  if (e.key === 'c' && !e.ctrlKey) setMode('causal');
});
