/**
 * explainability.js — Feature contribution panel for anomalous nodes
 *
 * On node click, renders:
 *   1. Anomaly score bar + value
 *   2. Horizontal bar chart of feature importances (d3.js)
 *      Features: rss_bytes, fd_count, cpu_pct, memory_growth_rate,
 *                fd_growth_rate, futex_latency_us, connect_latency_us
 */

'use strict';

const FEATURE_LABELS = {
  rss_bytes:          'Memory (RSS)',
  fd_count:           'FD Count',
  cpu_pct:            'CPU %',
  memory_growth_rate: 'Mem Growth Rate',
  fd_growth_rate:     'FD Growth Rate',
  futex_latency_us:   'Futex Latency',
  connect_latency_us: 'Connect Latency',
  read_latency_us:    'Read Latency',
  write_latency_us:   'Write Latency',
  tcp_connections:    'TCP Connections',
};

const FEATURE_COLORS = {
  rss_bytes:          '#6366f1',
  fd_count:           '#06b6d4',
  cpu_pct:            '#f59e0b',
  memory_growth_rate: '#ef4444',
  fd_growth_rate:     '#a855f7',
  futex_latency_us:   '#ec4899',
  connect_latency_us: '#14b8a6',
  read_latency_us:    '#f97316',
  write_latency_us:   '#84cc16',
  tcp_connections:    '#8b5cf6',
};

window.ExplainPanel = (() => {

  let currentNode = null;

  function show(nodeData) {
    currentNode = nodeData;
    const placeholder = document.getElementById('explainPlaceholder');
    const chartContainer = document.getElementById('explainChartContainer');
    const nodeLabel = document.getElementById('explainNodeLabel');
    const scoreRow = document.getElementById('explainScoreRow');
    const svg = d3.select('#explainSvg');

    nodeLabel.textContent = (nodeData.name || nodeData.id || '').slice(0, 24);

    const score = nodeData.anomaly_score || 0;
    const importances = nodeData.feature_importances || {};

    // Always show the explain panel with useful information. If there are
    // no model importances and the score is low, fall back to derived metrics
    // so the user still sees meaningful content instead of an empty panel.
    placeholder.style.display = 'none';
    chartContainer.style.display = 'block';

    // Anomaly score bar
    const scoreColor = score > 0.6 ? '#ef4444' : score > 0.3 ? '#f59e0b' : '#22c55e';
    scoreRow.innerHTML = `
      <div class="explain-score-label-group">
        <div>
          <span class="explain-score-label">Anomaly Score</span>
          <span class="explain-score-value" style="color:${scoreColor}">${score.toFixed(3)}</span>
        </div>
        <div class="explain-score-badge ${score > 0.6 ? 'critical' : score > 0.3 ? 'elevated' : 'normal'}">
          ${score > 0.6 ? 'Critical' : score > 0.3 ? 'Elevated' : 'Normal'}
        </div>
      </div>
      <div class="explain-score-bar">
        <div class="explain-score-fill" style="width:${(score*100).toFixed(1)}%; background:${scoreColor}"></div>
      </div>
    `;

    // Small helper hint for new users when importances are not present
    const helperHintId = 'explain-helper-hint';
    let helper = document.getElementById(helperHintId);
    if (!helper) {
      helper = document.createElement('div');
      helper.id = helperHintId;
      helper.style.fontSize = '12px';
      helper.style.color = '#94a3b8';
      helper.style.marginTop = '6px';
      scoreRow.appendChild(helper);
    }
    if (Object.keys(importances).length === 0) {
      helper.textContent = 'No model feature importances available — showing derived metric contributions.';
    } else {
      helper.textContent = '';
    }

    // Show process details in the node detail panel
    const details = document.getElementById('explainDetails');
    details.innerHTML = buildNodeDetails(nodeData, score);

    // Build feature data
    const featureData = buildFeatureData(nodeData, importances);
    if (featureData.length === 0) {
      // If no derived or model importances are available, show raw metric list
      svg.selectAll('*').remove();
      const container = document.getElementById('explainSvg');
      container.innerHTML = '';
      const list = document.createElement('div');
      list.style.color = '#94a3b8';
      list.style.padding = '8px 12px';
      list.style.fontSize = '13px';
      list.innerHTML = `<div><b>Raw metrics</b></div>` +
        `<div>CPU: ${Math.min(nodeData.cpu_pct||0,100).toFixed(1)}%</div>` +
        `<div>RSS: ${fmtBytes(nodeData.rss_bytes||0)}</div>` +
        `<div>FDs: ${nodeData.fd_count||0}</div>` +
        `<div>Futex latency: ${nodeData.futex_latency_us||0} μs</div>`;
      container.appendChild(list);
    } else {
      renderBarChart(svg, featureData);
    }

    // Show explain details and bring panel into view
    details.style.display = 'grid';
    chartContainer.style.display = 'block';

    try {
      const panel = document.getElementById('explainPanel');
      if (panel) {
        panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        const old = panel.style.boxShadow;
        panel.style.boxShadow = '0 0 0 3px rgba(165, 85, 247, 0.16)';
        setTimeout(() => { panel.style.boxShadow = old || ''; }, 1100);
      }
    } catch (e) { /* ignore in older browsers */ }
  }

  function buildFeatureData(node, importances) {
    // If we have importance scores from the scorer, use them
    if (Object.keys(importances).length > 0) {
      return Object.entries(importances)
        .map(([key, val]) => ({
          key,
          label: FEATURE_LABELS[key] || key,
          value: val,
          color: FEATURE_COLORS[key] || '#6366f1',
        }))
        .filter(d => d.value > 0)
        .sort((a, b) => b.value - a.value)
        .slice(0, 8);
    }

    // Fallback: derive relative importance from raw metric values
    const metrics = [
      { key: 'memory_growth_rate', value: Math.abs(node.memory_growth_rate || 0) / 1e6 },
      { key: 'fd_growth_rate',     value: Math.abs(node.fd_growth_rate || 0) / 10 },
      { key: 'cpu_pct',            value: Math.min(node.cpu_pct || 0, 100) / 100 },
      { key: 'futex_latency_us',   value: (node.futex_latency_us || 0) / 1000 },
      { key: 'connect_latency_us', value: (node.connect_latency_us || 0) / 1000 },
      { key: 'fd_count',           value: (node.fd_count || 0) / 1000 },
      { key: 'rss_bytes',          value: (node.rss_bytes || 0) / 1e9 },
    ];
    const total = metrics.reduce((s, m) => s + m.value, 0) || 1;
    return metrics
      .map(m => ({
        key: m.key,
        label: FEATURE_LABELS[m.key],
        value: m.value / total,
        color: FEATURE_COLORS[m.key] || '#6366f1',
      }))
      .filter(d => d.value > 0.01)
      .sort((a, b) => b.value - a.value)
      .slice(0, 7);
  }

  function buildNodeDetails(node, score) {
    const statusLabel = node.is_root_cause ? 'Root Cause' : node.anomaly_score > 0.6 ? 'Anomalous' : node.anomaly_score > 0.3 ? 'Elevated' : 'Normal';
    return `
      <div class="explain-detail-row">
        <div><span class="detail-label">Process</span><span class="detail-value">${node.name || node.id || 'Unknown'}</span></div>
        <div><span class="detail-label">Status</span><span class="detail-value detail-badge ${statusLabel.toLowerCase().replace(' ', '-')}">${statusLabel}</span></div>
      </div>
      <div class="explain-detail-row">
        <div><span class="detail-label">Host</span><span class="detail-value">${node.node_id || 'Unknown'}</span></div>
        <div><span class="detail-label">PID</span><span class="detail-value">${node.pid || 'N/A'}</span></div>
      </div>
      <div class="explain-detail-row">
        <div><span class="detail-label">Anomaly Score</span><span class="detail-value">${score.toFixed(3)}</span></div>
        <div><span class="detail-label">CPU %</span><span class="detail-value">${Math.min(node.cpu_pct || 0, 100).toFixed(1)}%</span></div>
      </div>
      <div class="explain-detail-row">
        <div><span class="detail-label">RSS</span><span class="detail-value">${fmtBytes(node.rss_bytes || 0)}</span></div>
        <div><span class="detail-label">FD Count</span><span class="detail-value">${node.fd_count || 0}</span></div>
      </div>
      <div class="explain-detail-row">
        <div><span class="detail-label">Futex Latency</span><span class="detail-value">${node.futex_latency_us || 0} μs</span></div>
        <div><span class="detail-label">Conn Latency</span><span class="detail-value">${node.connect_latency_us || 0} μs</span></div>
      </div>
    `;
  }

  function renderBarChart(svg, data) {
    svg.selectAll('*').remove();

    const container = document.getElementById('explainSvg');
    const W = container.clientWidth || 320;
    const H = 180;
    const margin = { top: 6, right: 10, bottom: 4, left: 120 };
    const innerW = W - margin.left - margin.right;
    const innerH = H - margin.top - margin.bottom;

    const g = svg
      .attr('width', W).attr('height', H)
      .append('g').attr('transform', `translate(${margin.left},${margin.top})`);

    const x = d3.scaleLinear().domain([0, d3.max(data, d => d.value)]).range([0, innerW]);
    const y = d3.scaleBand().domain(data.map(d => d.label)).range([0, innerH]).padding(0.25);

    // Bars
    g.selectAll('.feat-bar')
      .data(data)
      .enter().append('rect')
        .attr('class', 'feat-bar')
        .attr('x', 0)
        .attr('y', d => y(d.label))
        .attr('height', y.bandwidth())
        .attr('width', 0)
        .attr('rx', 3)
        .attr('fill', d => d.color)
        .attr('opacity', 0.85)
      .transition().duration(500).delay((d, i) => i * 40)
        .attr('width', d => Math.max(2, x(d.value)));

    // Value labels
    g.selectAll('.feat-val')
      .data(data)
      .enter().append('text')
        .attr('class', 'feat-val')
        .attr('x', d => Math.max(2, x(d.value)) + 4)
        .attr('y', d => y(d.label) + y.bandwidth() / 2 + 4)
        .attr('font-size', '10px')
        .attr('fill', '#94a3b8')
        .attr('font-family', 'JetBrains Mono, monospace')
        .text(d => (d.value * 100).toFixed(0) + '%')
        .attr('opacity', 0)
      .transition().duration(400).delay((d, i) => i * 40 + 200)
        .attr('opacity', 1);

    // Y axis labels
    g.selectAll('.feat-label')
      .data(data)
      .enter().append('text')
        .attr('class', 'feat-label')
        .attr('x', -6)
        .attr('y', d => y(d.label) + y.bandwidth() / 2 + 4)
        .attr('text-anchor', 'end')
        .attr('font-size', '10px')
        .attr('fill', '#94a3b8')
        .text(d => d.label.slice(0, 18));
  }

  function clear() {
    currentNode = null;
    document.getElementById('explainPlaceholder').style.display = 'flex';
    document.getElementById('explainDetails').style.display = 'none';
    document.getElementById('explainDetails').innerHTML = '';
    document.getElementById('explainChartContainer').style.display = 'none';
    document.getElementById('explainNodeLabel').textContent = 'Click a node';
  }

  return { show, clear };
})();
