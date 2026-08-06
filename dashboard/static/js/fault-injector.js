/**
 * fault-injector.js — UI controller for the Fault Injector panel.
 *
 * Exposes window.FaultInjector with:
 *   setNode(id)    — pick target node
 *   setFault(type) — pick fault archetype
 *   setDuration(s) — update duration from slider
 *   inject()       — fire POST /api/inject
 *   stop()         — fire POST /api/inject with fault="none"
 *   clearFeed()    — wipe event log
 *   pollStatus()   — called internally every 2s to refresh node rings
 *
 * Integrates with the main dashboard:
 *   - Watches latestGraph / latestIncidents for DETECT events
 *   - Adds feed entries when anomalous nodes appear or incidents resolve
 */
'use strict';

window.FaultInjector = (() => {

  // ── State ────────────────────────────────────────────────────────
  let selectedNode  = 'node1';
  let selectedFault = 'memory_leak';
  let duration      = 60;
  let activeNodes   = {};   // { nodeId: faultType|null }
  let injecting     = false;
  let feedEntries   = [];
  let statusTimer   = null;
  let prevAnomalous = new Set();   // track anomaly appear / resolve
  let prevIncidents = new Set();   // track incident appear / resolve

  const FAULT_LABELS = {
    memory_leak:   '🧠 Memory Leak',
    fd_exhaustion: '📂 FD Exhaust',
    cpu_spike:     '🔥 CPU Spike',
  };

  // ── Init (called by DOMContentLoaded in main.js or self) ─────────
  function init() {
    setFault('memory_leak');   // pre-select first fault
    pollStatus();              // start status polling loop
    setInterval(pollStatus, 2500);
  }

  // ── Node picker ──────────────────────────────────────────────────
  function setNode(nodeId) {
    selectedNode = nodeId;
    document.querySelectorAll('#injNodePicker .inj-seg').forEach(btn => {
      btn.classList.toggle('inj-seg--active', btn.dataset.val === nodeId);
    });
  }

  // ── Fault type picker ────────────────────────────────────────────
  function setFault(faultType) {
    selectedFault = faultType;
    document.querySelectorAll('#injFaultPicker .inj-fault-btn').forEach(btn => {
      btn.classList.toggle('inj-fault-btn--active', btn.dataset.val === faultType);
    });
  }

  // ── Duration slider ──────────────────────────────────────────────
  function setDuration(val) {
    duration = parseInt(val, 10);
    const el = document.getElementById('injDurLabel');
    if (el) el.textContent = `${duration}s`;
  }

  // ── Inject ───────────────────────────────────────────────────────
  async function inject() {
    if (!selectedFault) {
      showToast('Select a fault type first', 'warn');
      return;
    }
    const btn = document.getElementById('injBtnInject');
    const stop = document.getElementById('injBtnStop');
    btn.disabled = true;
    btn.innerHTML = '<span class="inj-spinner"></span> Injecting…';

    try {
      const resp = await fetch('/api/inject', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ node_id: selectedNode, fault: selectedFault, duration_sec: duration }),
      });
      const data = await resp.json();

      if (data.error) throw new Error(data.error);

      injecting = true;
      stop.disabled = false;
      setBadge('active', `${FAULT_LABELS[selectedFault]} on ${selectedNode}`);
      addFeedEntry('inject', selectedNode, selectedFault,
        `Injecting ${FAULT_LABELS[selectedFault]} on ${selectedNode} for ${duration}s`);
      showToast(`Fault injected: ${selectedFault} on ${selectedNode}`, 'success');

    } catch (e) {
      addFeedEntry('error', selectedNode, selectedFault, `Inject failed: ${e.message}`);
      showToast(`Inject failed: ${e.message}`, 'error');
    } finally {
      btn.disabled = false;
      btn.innerHTML = '<span>⚡ Inject Fault</span>';
    }
  }

  // ── Stop ─────────────────────────────────────────────────────────
  async function stop() {
    const stopBtn = document.getElementById('injBtnStop');
    stopBtn.disabled = true;

    try {
      const resp = await fetch('/api/inject', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ node_id: selectedNode, fault: 'none', duration_sec: 0 }),
      });
      const data = await resp.json();
      if (data.error) throw new Error(data.error);

      injecting = false;
      setBadge('ready', 'Ready');
      addFeedEntry('stop', selectedNode, null, `Fault stopped on ${selectedNode}`);
      showToast(`Fault stopped on ${selectedNode}`, 'info');

    } catch (e) {
      stopBtn.disabled = false;
      showToast(`Stop failed: ${e.message}`, 'error');
    }
  }

  // ── Poll node status ─────────────────────────────────────────────
  async function pollStatus() {
    try {
      const resp = await fetch('/api/inject/status');
      const data = await resp.json();
      Object.entries(data).forEach(([nodeId, info]) => {
        activeNodes[nodeId] = info.active_fault || null;
        updateNodeRing(nodeId, info.online, info.active_fault);
      });
    } catch (_) { /* silent */ }
  }

  function updateNodeRing(nodeId, online, fault) {
    const ring  = document.getElementById(`injRing-${nodeId}`);
    const label = document.getElementById(`injFault-${nodeId}`);
    const node  = document.getElementById(`injNode-${nodeId}`);
    if (!ring) return;

    ring.className = 'inj-node__ring';
    if (!online) {
      ring.classList.add('inj-node__ring--offline');
      if (label) label.textContent = 'offline';
    } else if (fault) {
      ring.classList.add('inj-node__ring--active');
      node?.classList.add('inj-node--active');
      if (label) label.textContent = FAULT_LABELS[fault] || fault;
    } else {
      ring.classList.add('inj-node__ring--ok');
      node?.classList.remove('inj-node--active');
      if (label) label.textContent = '—';
    }
  }

  // ── Watch graph for detect / resolve events ───────────────────────
  function onGraphUpdate(graph, incidents) {
    if (!graph) return;

    // ── Detect: new anomalous nodes ──────────────────────────────
    const currentAnomalous = new Set(
      (graph.nodes || [])
        .filter(n => n.is_anomalous || (n.anomaly_score || 0) >= 0.5)
        .map(n => n.id)
    );
    currentAnomalous.forEach(id => {
      if (!prevAnomalous.has(id)) {
        const node = (graph.nodes || []).find(n => n.id === id);
        const score = (node?.anomaly_score || 0).toFixed(2);
        addFeedEntry('detect', node?.node_id || '?', null,
          `🔍 Detected: ${node?.name || id} score=${score} on ${node?.node_id || '?'}`);
      }
    });
    prevAnomalous.forEach(id => {
      if (!currentAnomalous.has(id)) {
        const [nodeId, pid] = id.split(':');
        addFeedEntry('resolve', nodeId, null, `✅ Resolved: ${id} back to normal`);
      }
    });
    prevAnomalous = currentAnomalous;

    // ── Detect: new incidents ────────────────────────────────────
    const incList = incidents?.incidents || [];
    const currentIncIds = new Set(incList.map(i => i.incident_id || i.id));
    currentIncIds.forEach(id => {
      if (!prevIncidents.has(id)) {
        const inc = incList.find(i => (i.incident_id || i.id) === id);
        const name = inc?.name || inc?.root_cause_name || '?';
        const score = (inc?.anomaly_score || 0).toFixed(2);
        addFeedEntry('incident', inc?.node_id || '?', null,
          `🚨 Incident ${id}: ${name} @ ${inc?.node_id || '?'} score=${score}`);
      }
    });
    // Resolved incidents
    prevIncidents.forEach(id => {
      const inc = incList.find(i => (i.incident_id || i.id) === id);
      if (inc && (inc.status === 'resolved' || inc.status === 'no_action')) {
        if (!prevIncidents._resolved) prevIncidents._resolved = new Set();
        if (!prevIncidents._resolved.has(id)) {
          prevIncidents._resolved.add(id);
          addFeedEntry('resolve', inc?.node_id || '?', null,
            `✅ Incident ${id} resolved`);
        }
      }
    });
    prevIncidents = currentIncIds;
  }

  // ── Feed ────────────────────────────────────────────────────────
  function addFeedEntry(type, nodeId, fault, message) {
    const ts = new Date().toLocaleTimeString();
    feedEntries.unshift({ type, nodeId, fault, message, ts });
    if (feedEntries.length > 30) feedEntries.pop();
    renderFeed();
  }

  function renderFeed() {
    const feed = document.getElementById('injFeed');
    if (!feed) return;
    if (feedEntries.length === 0) {
      feed.innerHTML = '<div class="inj-feed-empty">No events yet — inject a fault to begin.</div>';
      return;
    }
    feed.innerHTML = feedEntries.map(e => {
      const cls = {
        inject:   'inj-feed-entry--inject',
        stop:     'inj-feed-entry--stop',
        detect:   'inj-feed-entry--detect',
        incident: 'inj-feed-entry--incident',
        resolve:  'inj-feed-entry--resolve',
        error:    'inj-feed-entry--error',
        info:     'inj-feed-entry--info',
      }[e.type] || '';
      return `<div class="inj-feed-entry ${cls}">
        <span class="inj-feed-ts">${e.ts}</span>
        <span class="inj-feed-msg">${e.message}</span>
      </div>`;
    }).join('');
  }

  function clearFeed() {
    feedEntries = [];
    renderFeed();
  }

  // ── Badge ────────────────────────────────────────────────────────
  function setBadge(state, text) {
    const badge = document.getElementById('injectorBadge');
    if (!badge) return;
    badge.className = `badge badge--injector badge--${state}`;
    badge.textContent = text;
  }

  // ── Toast (delegate to window.showToast if available) ────────────
  function showToast(msg, type) {
    if (typeof window.showToast === 'function') {
      window.showToast(msg, type);
    } else {
      console.log(`[FaultInjector] ${type}: ${msg}`);
    }
  }

  // ── Auto-init on DOMContentLoaded ────────────────────────────────
  document.addEventListener('DOMContentLoaded', init);

  return { setNode, setFault, setDuration, inject, stop, clearFeed, pollStatus, onGraphUpdate };

})();
