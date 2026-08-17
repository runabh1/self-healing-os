/**
 * timeline.js — Incident timeline rendering
 *
 * Renders a scrollable list of incidents with:
 *  - Incident ID, timestamp, status icon
 *  - Root cause process name + confidence badge
 *  - Action taken + naive-mode comparison (unnecessary restarts avoided)
 *  - Validation outcome (✅ confirmed / ❌ miss / ⏳ pending / 🔵 dry-run)
 *  - Click → incident detail modal
 */

'use strict';

window.Timeline = (() => {

  let lastIncidentIds = new Set();

  function update(incidentData) {
    const incidents = incidentData?.incidents || [];
    const stats = incidentData?.stats || {};

    const list = document.getElementById('timelineList');
    const empty = document.getElementById('timelineEmpty');
    const countEl = document.getElementById('incidentCount');

    if (incidents.length === 0) {
      empty.style.display = 'flex';
      list.style.display = 'none';
      countEl.textContent = '0 incidents';
      return;
    }

    empty.style.display = 'none';
    list.style.display = 'flex';
    countEl.textContent = `${incidents.length} incident${incidents.length !== 1 ? 's' : ''}`;

    // Update comparison stats
    updateComparison(stats, incidents);

    // Render (newest first — already ordered from server)
    const html = incidents.slice(0, 50).map(inc => renderIncidentItem(inc)).join('');
    list.innerHTML = html;

    // Highlight newly arrived incidents
    const newIds = new Set(incidents.map(i => i.incident_id || i.id));
    const fresh = incidents.filter(i => !lastIncidentIds.has(i.incident_id || i.id));
    lastIncidentIds = newIds;

    if (fresh.length > 0) {
      const freshId = fresh[0].incident_id || fresh[0].id;
      const freshEl = list.querySelector(`[data-id="${freshId}"]`);
      if (freshEl) freshEl.style.animation = 'slideIn 0.4s ease forwards';
    }
  }

  function renderIncidentItem(_inc) {
    // Normalize simple_aggregator schema → full schema
    const inc = {
      incident_id:   _inc.incident_id || _inc.id || '?',
      root_cause_name: _inc.root_cause_name || _inc.name || _inc.root_cause_key || '',
      root_cause_key:  _inc.root_cause_key || (_inc.node_id && _inc.pid ? `${_inc.node_id}:${_inc.pid}` : null),
      root_cause_node_id: _inc.root_cause_node_id || _inc.node_id || '',
      root_cause_pid: _inc.root_cause_pid || _inc.pid || 0,
      detected_at:   _inc.detected_at || _inc.started_at || null,
      resolved_at:   _inc.resolved_at || null,
      status:        _inc.status === 'active' ? 'detected' : (_inc.status || 'detected'),
      confidence:    _inc.confidence || _inc.root_cause_confidence || 0,
      action_taken:  _inc.action_taken || _inc.action || 'none',
      validation_outcome: _inc.validation_outcome || 'pending',
      predicted_victims:  _inc.predicted_victims || [],
      recovered_victims:  _inc.recovered_victims || [],
      unrecovered_victims: _inc.unrecovered_victims || [],
      unnecessary_restarts_avoided: _inc.unnecessary_restarts_avoided || 0,
      pc_agreed:     _inc.pc_agreed || false,
      granger_agreed: _inc.granger_agreed || false,
      anomalous_nodes: _inc.anomalous_nodes || [],
    };

    const ts = inc.detected_at ? new Date(inc.detected_at * 1000).toLocaleTimeString() : '';
    const statusBadge = formatStatusBadge(inc.status);
    const outcomeBadge = validationBadge(inc.validation_outcome);
    const statusClass = incidentStatusClass(inc.status);
    const conf = (inc.confidence || 0).toFixed(2);
    const confClass = inc.confidence >= 0.7 ? 'high' : inc.confidence >= 0.4 ? 'med' : 'low';
    const actionLabel = formatAction(inc.action_taken);
    const victims = inc.predicted_victims?.length || 0;
    const avoided = inc.unnecessary_restarts_avoided || 0;
    const rootDisplay = inc.root_cause_name
      ? `${inc.root_cause_name} (${inc.root_cause_node_id || 'node'})`
      : 'Correlated Anomaly (No Single Root)';

    return `
      <div class="timeline-item ${statusClass}" 
           data-id="${inc.incident_id}" 
           onclick="window.Timeline.openModal('${inc.incident_id}')"
           title="Click for details">
        <div class="timeline-row">
          <span class="timeline-id">#${inc.incident_id}</span>
          <span class="timeline-time">${ts}</span>
        </div>
        <div class="timeline-row" style="margin-top:4px">
          <span class="timeline-root" title="${inc.root_cause_key || ''}">
            ${statusBadge} <strong style="margin-left:4px">${rootDisplay}</strong>
          </span>
          ${inc.confidence > 0
            ? `<span class="timeline-confidence timeline-confidence--${confClass}">${conf}</span>`
            : ''}
          <span class="timeline-outcome">${outcomeBadge}</span>
        </div>
        <div class="timeline-meta">
          ${actionLabel ? `<span class="timeline-tag timeline-tag--action">${actionLabel}</span>` : ''}
          ${victims > 0 ? `<span class="timeline-tag timeline-tag--victims">victims: ${victims}</span>` : ''}
          ${avoided > 0 ? `<span class="timeline-tag" style="background:rgba(34,197,94,0.12);color:#4ade80">Saved ${avoided}</span>` : ''}
          ${inc.pc_agreed && inc.granger_agreed ? '<span class="timeline-tag" style="background:rgba(99,102,241,0.12);color:#818cf8">PC+GC Verified</span>' : ''}
        </div>
      </div>
    `;
  }

  function formatStatusBadge(status) {
    const badges = {
      'detected':    '<span class="status-badge status-badge--detected"><svg width="8" height="8" viewBox="0 0 24 24" fill="#3b82f6"><circle cx="12" cy="12" r="10"/></svg> Detected</span>',
      'remediating': '<span class="status-badge status-badge--remediating"><svg width="8" height="8" viewBox="0 0 24 24" fill="#f59e0b"><circle cx="12" cy="12" r="10"/></svg> Remediating</span>',
      'validating':  '<span class="status-badge status-badge--validating"><svg width="8" height="8" viewBox="0 0 24 24" fill="#a855f7"><circle cx="12" cy="12" r="10"/></svg> Validating</span>',
      'resolved':    '<span class="status-badge status-badge--resolved"><svg width="8" height="8" viewBox="0 0 24 24" fill="#22c55e"><circle cx="12" cy="12" r="10"/></svg> Resolved</span>',
      'causal_miss': '<span class="status-badge status-badge--miss"><svg width="8" height="8" viewBox="0 0 24 24" fill="#ef4444"><circle cx="12" cy="12" r="10"/></svg> Causal Miss</span>',
      'no_action':   '<span class="status-badge status-badge--noaction"><svg width="8" height="8" viewBox="0 0 24 24" fill="#94a3b8"><circle cx="12" cy="12" r="10"/></svg> No Action</span>',
      'dry_run':     '<span class="status-badge status-badge--dryrun"><svg width="8" height="8" viewBox="0 0 24 24" fill="#06b6d4"><circle cx="12" cy="12" r="10"/></svg> Dry Run</span>',
    };
    return badges[status] || `<span class="status-badge">${status}</span>`;
  }

  function validationBadge(outcome) {
    if (outcome === 'success') return '<span class="val-badge val-badge--success"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg> Confirmed</span>';
    if (outcome === 'miss') return '<span class="val-badge val-badge--miss"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg> Miss</span>';
    if (outcome === 'timeout') return '<span class="val-badge val-badge--timeout"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg> Timeout</span>';
    if (outcome === 'pending') return '<span class="val-badge val-badge--pending"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg> Pending</span>';
    return '';
  }

  function incidentStatusClass(status) {
    if (status === 'detected' || status === 'remediating') return 'timeline-item--active';
    if (status === 'resolved') return 'timeline-item--resolved';
    if (status === 'causal_miss') return 'timeline-item--miss';
    return '';
  }

  function formatAction(action) {
    const m = {
      'restart': 'Restart Process',
      'throttle': 'Throttle CPU',
      'rollback': 'Rollback Deploy',
      'none': '',
      'insufficient_history': 'Baseline Collection',
      'no_causal_engine': 'No Causal Engine',
      'recommendation_only': 'Recommendation Only',
      'dry_run': 'Dry Run',
    };
    return m[action] || action || '';
  }

  function updateComparison(stats, incidents) {
    const naiveTotal = incidents.reduce((s, i) => s + (i.naive_would_restart?.length || 0), 0);
    const causalTotal = incidents.filter(i => !['none','recommendation_only','insufficient_history'].includes(i.action_taken)).length;
    const savedTotal = incidents.reduce((s, i) => s + (i.unnecessary_restarts_avoided || 0), 0);
    const successCount = incidents.filter(i => i.validation_outcome === 'success').length;
    const totalValidated = incidents.filter(i => ['success','miss'].includes(i.validation_outcome)).length;
    const accuracy = totalValidated > 0 ? ((successCount / totalValidated) * 100).toFixed(0) + '%' : '—';

    document.getElementById('naiveRestarts').textContent = naiveTotal || 0;
    document.getElementById('causalRestarts').textContent = causalTotal;
    document.getElementById('savedRestarts').textContent = savedTotal;
    document.getElementById('diagAccuracy').textContent = accuracy;
    document.getElementById('restartsAvoided').textContent = stats.total_unnecessary_restarts_avoided || savedTotal || 0;
  }

  // ── Modal ────────────────────────────────────────────────────
  let incidentCache = {};

  function cacheIncidents(incidents) {
    incidents.forEach(i => { 
      const key = i.incident_id || i.id;
      incidentCache[key] = i;
    });
  }

  function openModal(incidentId) {
    const inc = incidentCache[incidentId];
    if (!inc) { window.showToast('Incident details not found', 'warn'); return; }

    const ts = inc.detected_at ? new Date(inc.detected_at * 1000).toLocaleString() : 'Unknown';
    const resolvedAt = inc.resolved_at ? new Date(inc.resolved_at * 1000).toLocaleString() : '—';
    const duration = (inc.detected_at && inc.resolved_at) 
      ? `${(inc.resolved_at - inc.detected_at).toFixed(1)}s`
      : inc.duration_sec ? `${inc.duration_sec.toFixed(1)}s` : 'Active / Completed';

    const rootName = inc.root_cause_name || (inc.root_cause_key ? inc.root_cause_key.split(':')[0] : '—');

    document.getElementById('modalTitle').textContent = `Incident #${inc.incident_id}`;
    document.getElementById('modalBody').innerHTML = `
      <div class="modal-section">
        <div class="modal-section__title">Overview</div>
        <div class="modal-grid">
          <span class="modal-key">Status</span>
          <span class="modal-val">${formatStatusBadge(inc.status)}</span>
          <span class="modal-key">Detected</span>
          <span class="modal-val">${ts}</span>
          <span class="modal-key">Resolved</span>
          <span class="modal-val">${resolvedAt}</span>
          <span class="modal-key">Duration</span>
          <span class="modal-val">${duration}</span>
          <span class="modal-key">Anomalous nodes</span>
          <span class="modal-val">${inc.anomalous_nodes?.length || 0}</span>
        </div>
      </div>

      <div class="modal-section">
        <div class="modal-section__title">Causal Analysis</div>
        <div class="modal-grid">
          <span class="modal-key">Root Cause</span>
          <span class="modal-val">${rootName} ${inc.root_cause_node_id ? `(${inc.root_cause_node_id})` : ''}</span>
          <span class="modal-key">PID</span>
          <span class="modal-val">${inc.root_cause_pid || '—'}</span>
          <span class="modal-key">Confidence</span>
          <span class="modal-val">${((inc.confidence||0)*100).toFixed(1)}%</span>
          <span class="modal-key">PC Algorithm</span>
          <span class="modal-val">${inc.pc_agreed ? 'Verified Edge' : 'No Direct Edge'}</span>
          <span class="modal-key">Granger</span>
          <span class="modal-val">${inc.granger_agreed ? 'Temporal Causality' : 'No Lag Relation'}</span>
          <span class="modal-key">Causal out-degree</span>
          <span class="modal-val">${inc.causal_out_degree || 0}</span>
        </div>
      </div>

      <div class="modal-section">
        <div class="modal-section__title">Remediation</div>
        <div class="modal-grid">
          <span class="modal-key">Action</span>
          <span class="modal-val">${formatAction(inc.action_taken) || 'None'}</span>
          <span class="modal-key">Target</span>
          <span class="modal-val">${inc.action_target || '—'}</span>
          <span class="modal-key">Success</span>
          <span class="modal-val">${inc.action_success === true ? 'Success' : inc.action_success === false ? 'Failed' : '—'}</span>
          ${inc.action_output ? `<span class="modal-key">Output</span><span class="modal-val" style="font-size:11px">${inc.action_output.slice(0,200)}</span>` : ''}
        </div>
      </div>

      <div class="modal-section">
        <div class="modal-section__title">Naive vs Causal Comparison</div>
        <div class="modal-grid">
          <span class="modal-key">Naive would restart</span>
          <span class="modal-val">${inc.naive_would_restart?.length || 0} nodes</span>
          <span class="modal-key">Causal restarted</span>
          <span class="modal-val">${['none','recommendation_only','insufficient_history'].includes(inc.action_taken) ? 0 : 1} node</span>
          <span class="modal-key">Saved</span>
          <span class="modal-val" style="color:#4ade80">${inc.unnecessary_restarts_avoided || 0} unnecessary restarts</span>
        </div>
      </div>

      <div class="modal-section">
        <div class="modal-section__title">Counterfactual Validation</div>
        <div class="modal-grid">
          <span class="modal-key">Outcome</span>
          <span class="modal-val">${validationBadge(inc.validation_outcome)}</span>
          <span class="modal-key">Recovered victims</span>
          <span class="modal-val">${inc.recovered_victims?.length || 0}/${inc.predicted_victims?.length || 0}</span>
          <span class="modal-key">Unrecovered</span>
          <span class="modal-val">${(inc.unrecovered_victims || []).join(', ') || 'none'}</span>
        </div>
      </div>

      ${inc.anomalous_nodes?.length > 0 ? `
      <div class="modal-section">
        <div class="modal-section__title">All Anomalous Nodes at Detection</div>
        ${inc.anomalous_nodes.map(n => `
          <div style="display:flex;gap:8px;align-items:center;padding:4px 0;border-bottom:1px solid rgba(255,255,255,0.04)">
            <span style="font-family:JetBrains Mono,monospace;font-size:11px;color:#94a3b8">${n.name} (${n.node_id})</span>
            <span style="font-family:JetBrains Mono,monospace;font-size:11px;color:${n.anomaly_score>0.6?'#f87171':'#fbbf24'}">${(n.anomaly_score||0).toFixed(3)}</span>
            ${n.node_key === inc.root_cause_key ? '<span style="color:#c084fc;font-size:10px;font-weight:600;margin-left:auto">ROOT CAUSE</span>' : ''}
          </div>
        `).join('')}
      </div>` : ''}
    `;

    document.getElementById('modalBackdrop').style.display = 'block';
    document.getElementById('incidentModal').style.display = 'flex';
  }

  function clear() {
    const list = document.getElementById('timelineList');
    const empty = document.getElementById('timelineEmpty');
    list.innerHTML = '';
    list.style.display = 'none';
    empty.style.display = 'flex';
    incidentCache = {};
    lastIncidentIds = new Set();
  }

  return { update, openModal, cacheIncidents, clear };
})();

function closeModal() {
  document.getElementById('modalBackdrop').style.display = 'none';
  document.getElementById('incidentModal').style.display = 'none';
}
