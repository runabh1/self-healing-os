/**
 * graph.js - d3.js v7 force-directed causal graph (clean rewrite)
 * Shows only relevant nodes: anomalous + 1-hop neighbors, max 20.
 */
'use strict';

const FOCUS_THRESHOLD = 0.45;
const MAX_NODES = 20;
let showAllNodes = false;

const GraphState = {
  svg: null, simulation: null,
  nodes: [], links: [], nodeMap: {},
  showLabels: true, zoom: null,
  currentRootCause: null, incidentActive: false,
  initialized: false,
  lastGraphData: null, lastIncidentData: null,
  layout: 'grid', // 'grid' or 'scatter'
  scatterX: 'anomaly_score', scatterY: 'cpu_pct', hostFilter: 'ALL'
};

const AvailableMetrics = [ 'anomaly_score', 'cpu_pct', 'rss_bytes', 'fd_count' ];

function nodeColor(d) {
  // FIX 6: is_root_cause is now set directly on the graph node by the aggregator
  // (graph_builder.mark_root_cause). Use it as primary signal; fall back to
  // GraphState.currentRootCause (set from active incident) for live incidents.
  if (d.is_root_cause || d.id === GraphState.currentRootCause) return '#a855f7';
  // Predictive early-warning: rising toward threshold but not yet there
  if (d.predicted_risk) return '#f97316';
  const s = d.anomaly_score || 0;
  if (s >= 0.7) return '#ef4444';
  if (s >= 0.45) return '#f59e0b';
  if (s >= 0.2) return '#34d399';
  return '#22c55e';
}

function nodeR(d) {
  const s = d.anomaly_score || 0;
  const bonus = d.id === GraphState.currentRootCause ? 12 : 0;
  return 14 + s * 18 + bonus;
}

function initGraph() {
  if (GraphState.initialized) return;
  const container = document.getElementById('graphContainer');
  const svg = d3.select('#graphSvg');
  const W = container.clientWidth || 800, H = container.clientHeight || 500;

  // defs: markers (arrow), glow filter, and subtle grid background pattern
  const defs = svg.append('defs');
  defs.append('pattern')
    .attr('id', 'grid-pattern')
    .attr('width', 32).attr('height', 32).attr('patternUnits', 'userSpaceOnUse')
    .append('path')
      .attr('d', 'M32 0 L0 0 0 32')
      .attr('stroke', 'rgba(15,23,42,0.08)')
      .attr('stroke-width', 1);

  defs.append('marker').attr('id','arrow-causal')
    .attr('viewBox','0 -5 10 10').attr('refX',28).attr('refY',0)
    .attr('markerWidth',6).attr('markerHeight',6).attr('orient','auto')
    .append('path').attr('d','M0,-5L10,0L0,5').attr('fill','#a855f7').attr('opacity',0.95);

  const filt = defs.append('filter').attr('id','glow-root');
  filt.append('feGaussianBlur').attr('stdDeviation','4').attr('result','blur');
  const fm = filt.append('feMerge');
  fm.append('feMergeNode').attr('in','blur');
  fm.append('feMergeNode').attr('in','SourceGraphic');

  // background rect using the subtle grid
  svg.append('rect').attr('class','graph-bg').attr('x',0).attr('y',0).attr('width','100%').attr('height','100%').attr('fill','#f8fafc');
  svg.append('rect').attr('class','graph-bg').attr('x',0).attr('y',0).attr('width','100%').attr('height','100%').attr('fill','url(#grid-pattern)');

  const g = svg.append('g').attr('id','graphRoot');
  g.append('g').attr('id','hostsLayer');
  g.append('g').attr('id','linksLayer');
  g.append('g').attr('id','nodesLayer');
  g.append('g').attr('id','labelsLayer');

  GraphState.zoom = d3.zoom().scaleExtent([0.15,4])
    .on('zoom', e => d3.select('#graphRoot').attr('transform', e.transform));
  svg.call(GraphState.zoom);

  // We use gentler repulsion and shorter link distances to encourage clustering
  GraphState.simulation = d3.forceSimulation()
    .force('link', d3.forceLink().id(d => d.id)
      .distance(d => d.edge_type === 'causal_inferred' ? 90 : 140).strength(0.7))
    .force('charge', d3.forceManyBody().strength(-250))
    .force('center', d3.forceCenter(W/2, H/2))
    .force('collision', d3.forceCollide(d => nodeR(d) + 8))
    .alphaDecay(0.03)
    .on('tick', ticked);

  GraphState.svg = svg;
  GraphState.initialized = true;

  // Create fixed overlay controls (legend + zoom) in bottom-right of the container
  const overlay = document.createElement('div');
  overlay.className = 'graph-overlay-controls';
  overlay.innerHTML = `\
    <div class="graph-legend">\
      <div><span class="legend-dot" style="background:var(--c-normal)"></span> Normal</div>\
      <div><span class="legend-dot" style="background:#f97316"></span> Predicted Risk</div>\
      <div><span class="legend-dot" style="background:var(--c-elevated)"></span> Elevated</div>\
      <div><span class="legend-dot" style="background:var(--c-critical)"></span> Anomalous</div>\
      <div><span class="legend-dot legend-dot--root"></span> Root Cause</div>\
    </div>\
    <div class="graph-controls">\
      <button class="icon-btn" id="zoomIn">＋</button>\
      <button class="icon-btn" id="zoomOut">－</button>\
      <button class="icon-btn" id="resetZoom">⟲</button>\
    </div>`;
  container.appendChild(overlay);
  document.getElementById('zoomIn').onclick = () => GraphState.svg.transition().call(GraphState.zoom.scaleBy, 1.2);
  document.getElementById('zoomOut').onclick = () => GraphState.svg.transition().call(GraphState.zoom.scaleBy, 0.8);
  document.getElementById('resetZoom').onclick = resetGraphZoom;
}

function filterNodes(allNodes, allLinks) {
  if (showAllNodes) return { nodes: allNodes, links: allLinks };
  const sorted = [...allNodes].sort((a,b) => (b.anomaly_score||0)-(a.anomaly_score||0));
  const anomIds = new Set(sorted.filter(n=>(n.anomaly_score||0)>=FOCUS_THRESHOLD).map(n=>n.id));
  // Start with top-15 by score as baseline
  const base = new Set(sorted.slice(0, 15).map(n => n.id));
  // Add anomalous + their 1-hop neighbors
  const nbr = new Set();
  allLinks.forEach(e => {
    if (anomIds.has(e.source)) nbr.add(e.target);
    if (anomIds.has(e.target)) nbr.add(e.source);
  });
  const seedIds = new Set([...base, ...anomIds, ...nbr]);
  const nodes = allNodes.filter(n => seedIds.has(n.id)).slice(0, MAX_NODES);
  const ns = new Set(nodes.map(n => n.id));
  const links = allLinks.filter(e => ns.has(e.source) && ns.has(e.target));
  return { nodes, links };
}

function updateGraph(graphData, incidentData) {
  if (!graphData) return;
  GraphState.lastGraphData = graphData;
  GraphState.lastIncidentData = incidentData;
  initGraph();

  const svgNode = GraphState.svg.node();
  const W = svgNode.clientWidth || 800, H = svgNode.clientHeight || 500;

  const allNodes = (graphData.nodes||[]).map(n=>({ id: n.id||`${n.node_id}::${n.pid}`, ...n }));
  const allLinks = (graphData.edges||[]).map(e=>({ source: e.source||e.src, target: e.target||e.dst, ...e }));

  let rootCauseKey=null, incidentActive=false;
  const active=(incidentData?.incidents||[]).filter(i=>['remediating','validating','detected'].includes(i.status));
  if (active.length>0) { rootCauseKey=active[0].root_cause_key; incidentActive=true; }
  // FIX 6: also check graph node data for is_root_cause flag (set by graph_builder.mark_root_cause)
  if (!rootCauseKey) {
    const rcNode = allNodes.find(n => n.is_root_cause);
    if (rcNode) { rootCauseKey = rcNode.id; incidentActive = true; }
  }
  // Also use aggregator-provided root_cause_node from graph metadata
  if (!rootCauseKey && graphData.root_cause_node) {
    rootCauseKey = graphData.root_cause_node;
    incidentActive = true;
  }
  GraphState.currentRootCause=rootCauseKey;
  GraphState.incidentActive=incidentActive;

  const { nodes: vis, links: visL } = filterNodes(allNodes, allLinks);
  const btn = document.getElementById('btnToggleFocus');
  if (btn) btn.textContent = showAllNodes ? 'Focus' : `All (${allNodes.length})`;

  const oldPos={};
  GraphState.nodes.forEach(n=>{ oldPos[n.id]={x:n.x,y:n.y}; });
  const hostKey = n => n.node_id || 'unknown';
  const hosts = Array.from(new Set(vis.map(hostKey)));
  const grouped = hosts.reduce((acc, host) => {
    acc[host] = vis
      .filter(n => hostKey(n) === host)
      .sort((a,b) => (b.anomaly_score||0) - (a.anomaly_score||0) || (a.name||'').localeCompare(b.name||''));
    return acc;
  }, {});

  GraphState.nodes = hosts.flatMap(host => grouped[host]).map(n=>({ ...n, ...(oldPos[n.id]||{}) }));
  GraphState.nodeMap = Object.fromEntries(GraphState.nodes.map(n=>[n.id,n]));
  GraphState.links = visL.map(link => ({
    ...link,
    source: GraphState.nodeMap[link.source],
    target: GraphState.nodeMap[link.target],
  })).filter(link => link.source && link.target);

  const hostSelect = document.getElementById('hostSelect');
  if (hostSelect) {
    const selected = hostSelect.value || 'ALL';
    hostSelect.innerHTML = '';
    hostSelect.appendChild(new Option('All', 'ALL'));
    hosts.forEach(h => hostSelect.appendChild(new Option(h, h)));
    if (hosts.includes(selected) || selected === 'ALL') {
      hostSelect.value = selected;
    } else {
      hostSelect.value = 'ALL';
      GraphState.hostFilter = 'ALL';
    }
  }

  const cols = Math.min(4, Math.max(1, Math.ceil(Math.sqrt(hosts.length || 1))));
  const rows = Math.ceil((hosts.length || 1) / cols);
  const gap = 22;
  const margin = 24;
  const hostW = Math.max(220, (svgNode.clientWidth - margin * 2 - (cols - 1) * gap) / cols);
  const hostH = Math.max(180, (svgNode.clientHeight - margin * 2 - (rows - 1) * gap) / rows);
  const hostCenters = {};
  hosts.forEach((h, i) => {
    const col = i % cols;
    const row = Math.floor(i / cols);
    const x0 = margin + col * (hostW + gap);
    const y0 = margin + row * (hostH + gap);
    hostCenters[h] = { host: h, x0, y0, w: hostW, h: hostH };
  });

  const hostLayer = d3.select('#hostsLayer');
  const hostSel = hostLayer.selectAll('g.host-group').data(hosts, d=>d);
  hostSel.exit().remove();
  const hostEnter = hostSel.enter().append('g').attr('class','host-group').attr('opacity',0);
  hostEnter.append('rect').attr('class','host-rect').attr('rx',12).attr('ry',12);
  hostEnter.append('text').attr('class','host-label').attr('text-anchor','middle').attr('font-size','12px').attr('fill','#94a3b8');
  hostEnter.merge(hostSel).transition().duration(300).attr('opacity',1)
    .each(function(d){
      const c = hostCenters[d];
      d3.select(this).select('rect')
        .attr('x', c.x0).attr('y', c.y0)
        .attr('width', c.w).attr('height', c.h)
        .attr('fill', 'rgba(255,255,255,0.03)')
        .attr('stroke', 'rgba(148,163,184,0.12)')
        .attr('stroke-width', 1);
      d3.select(this).select('text')
        .attr('x', c.x0 + c.w/2).attr('y', c.y0 + 18)
        .text(d);
    });

  renderLinks(); renderNodes(); renderLabels();
  GraphState.simulation.nodes(GraphState.nodes).force('link').links(GraphState.links);
  GraphState.simulation.alpha(0).stop();

  if (GraphState.layout === 'scatter') {
    applyScatterLayout(hostCenters);
  } else {
    applyGridLayout(hostCenters);
  }

  const ov = document.getElementById('graphOverlay');
  if (ov && GraphState.nodes.length > 0) { ov.style.opacity='0'; setTimeout(()=>ov.style.display='none',400); }
}

function applyGridLayout(hostCenters) {
  GraphState.simulation.alpha(0).stop();
  d3.select('#graphRoot').selectAll('.xy-axis').remove();

  const hostFilter = GraphState.hostFilter || 'ALL';
  Object.values(hostCenters).forEach(host => {
    const nodes = GraphState.nodes.filter(n => (n.node_id || 'unknown') === host.host);
    const count = nodes.length;
    const innerCols = Math.max(1, Math.min(6, Math.ceil(Math.sqrt(count))));
    const innerRows = Math.ceil(count / innerCols);
    const cellW = Math.max(60, (host.w - 24) / innerCols);
    const cellH = Math.max(40, (host.h - 34) / innerRows);

    nodes.forEach((node, index) => {
      const col = index % innerCols;
      const row = Math.floor(index / innerCols);
      const x = host.x0 + 12 + cellW / 2 + col * cellW;
      const y = host.y0 + 28 + cellH / 2 + row * cellH;
      node.fx = x;
      node.fy = y;
      node.x = x;
      node.y = y;
    });
  });

  d3.selectAll('g.host-group').attr('opacity', d => hostFilter === 'ALL' || d === hostFilter ? 1 : 0.18);
  d3.selectAll('g.node-g').attr('opacity', d => hostFilter === 'ALL' || (d.node_id || 'unknown') === hostFilter ? 1 : 0.25);
  ticked();
}

function applyScatterLayout(hostCenters){
  // Stop physics
  try { GraphState.simulation.alpha(0).stop(); } catch(e){}
  const svgNode = GraphState.svg.node();
  const W = Math.max(svgNode.clientWidth, 600);
  const H = Math.max(svgNode.clientHeight, 400);
  const margin = 50;
  const xKey = GraphState.scatterX, yKey = GraphState.scatterY;

  // Build dataset for host filter
  const filtered = GraphState.nodes.filter(n => GraphState.hostFilter==='ALL' || (n.node_id||'')===GraphState.hostFilter);
  if (filtered.length===0) return;

  const getVal = (d,k) => { const v = d[k]; return v==null?0:v; };
  const xVals = filtered.map(d=>getVal(d,xKey));
  const yVals = filtered.map(d=>getVal(d,yKey));
  const xMin = Math.min(...xVals), xMax = Math.max(...xVals);
  const yMin = Math.min(...yVals), yMax = Math.max(...yVals);
  const xScale = d3.scaleLinear().domain([xMin, xMax||xMin+1]).range([margin, W - margin]);
  const yScale = d3.scaleLinear().domain([yMin, yMax||yMin+1]).range([H - margin, margin]);

  // Draw simple axes (remove previous)
  d3.select('#graphRoot').selectAll('.xy-axis').remove();
  const axesG = d3.select('#graphRoot').append('g').attr('class','xy-axis');
  // X axis
  axesG.append('line').attr('x1',margin).attr('y1',H-margin).attr('x2',W-margin).attr('y2',H-margin).attr('stroke','rgba(255,255,255,0.06)');
  axesG.append('text').attr('x',W/2).attr('y',H-margin+30).attr('fill','#94a3b8').attr('text-anchor','middle').text(xKey.replace('_',' '));
  // Y axis
  axesG.append('line').attr('x1',margin).attr('y1',margin).attr('x2',margin).attr('y2',H-margin).attr('stroke','rgba(255,255,255,0.06)');
  axesG.append('text').attr('x',margin-30).attr('y',H/2).attr('fill','#94a3b8').attr('transform',`rotate(-90,${margin-30},${H/2})`).attr('text-anchor','middle').text(yKey.replace('_',' '));

  // Position nodes
  d3.select('#nodesLayer').selectAll('g.node-g').each(function(d){
    if (GraphState.hostFilter!=='ALL' && (d.node_id||'')!==GraphState.hostFilter) {
      // dim and move to side
      d.fx = margin/2; d.fy = margin/2; d.x = d.fx; d.y = d.fy; d3.select(this).attr('opacity',0.18);
    } else {
      const x = xScale(getVal(d,xKey)); const y = yScale(getVal(d,yKey));
      d.fx = x; d.fy = y; d.x = d.fx; d.y = d.fy; d3.select(this).attr('opacity',1);
    }
  });

  // Update links positions immediately
  ticked();
}

function setLayout(mode){
  if (GraphState.layout === mode) return;
  GraphState.layout = mode;
  if (GraphState.lastGraphData) updateGraph(GraphState.lastGraphData, GraphState.lastIncidentData);
}
function setScatterMetrics(){
  const x = document.getElementById('xMetric').value;
  const y = document.getElementById('yMetric').value;
  GraphState.scatterX = x;
  GraphState.scatterY = y;
  if (GraphState.lastGraphData && GraphState.layout==='scatter') {
    updateGraph(GraphState.lastGraphData, GraphState.lastIncidentData);
  }
}
function setHostFilter(v){
  if (GraphState.hostFilter === v) return;
  GraphState.hostFilter = v;
  if (GraphState.lastGraphData) updateGraph(GraphState.lastGraphData, GraphState.lastIncidentData);
}

function renderLinks() {
  const layer = d3.select('#linksLayer');
  const sel = layer.selectAll('line.link-line')
    .data(GraphState.links, d=>`${d.source?.id||d.source}-${d.target?.id||d.target}`);
  sel.exit().transition().duration(300).attr('opacity',0).remove();
  const enter = sel.enter().append('line').attr('class','link-line').attr('opacity',0);
  enter.merge(sel).transition().duration(400).attr('opacity',1)
    .attr('class', d => `link-line ${d.edge_type==='causal_inferred' ? 'causal-edge' : 'struct-edge'}`)
    .attr('stroke', d => d.edge_type==='causal_inferred'?'#a855f7':d.edge_type==='cross_node'?'#06b6d4':'rgba(148,163,184,0.18)')
    .attr('stroke-width', d => Math.max(1,(d.causal_weight||d.weight||0.2)*2))
    .attr('stroke-dasharray', d => d.edge_type==='causal_inferred' ? '6 6' : '3 6')
    .attr('marker-end', d => d.edge_type==='causal_inferred'?'url(#arrow-causal)':null)
    .attr('opacity', d => d.edge_type==='causal_inferred' ? 0.95 : 0.6);
}

function renderNodes() {
  const layer = d3.select('#nodesLayer');
  const sel = layer.selectAll('g.node-g').data(GraphState.nodes, d=>d.id);
  sel.exit().transition().duration(300).attr('opacity',0).remove();
  const enter = sel.enter().append('g').attr('class','node-g').attr('opacity',0)
    .call(d3.drag()
      .on('start',(e,d)=>{ if(!e.active) GraphState.simulation.alphaTarget(0.3).restart(); d.fx=d.x; d.fy=d.y; })
      .on('drag', (e,d)=>{ d.fx=e.x; d.fy=e.y; })
      .on('end',  (e,d)=>{ if(!e.active) GraphState.simulation.alphaTarget(0); d.fx=null; d.fy=null; }))
    .on('click',(e,d)=>{ e.stopPropagation(); window.ExplainPanel?.show(d); })
    .on('mouseover',showTip).on('mousemove',moveTip).on('mouseout',hideTip);

  // node structure: glow circle, main circle, name (bold), pid (muted)
  enter.append('circle').attr('class','node-glow')
    .attr('fill','none').attr('stroke','#a855f7').attr('stroke-width',2).attr('opacity',0);
  enter.append('circle').attr('class','node-circle');
  enter.append('text').attr('class','node-name')
    .attr('text-anchor','middle').attr('dy','-1.1em')
    .attr('font-size','11px').attr('font-weight','700').attr('fill','#e2e8f0').attr('pointer-events','none');
  enter.append('text').attr('class','node-pid')
    .attr('text-anchor','middle').attr('dy','1.4em')
    .attr('font-size','10px').attr('fill','#94a3b8').attr('pointer-events','none');

  const all = enter.merge(sel);
  all.transition().duration(400).attr('opacity',1);
  all.select('.node-circle').transition().duration(300)
    .attr('r', d=>nodeR(d)).attr('fill', d=>nodeColor(d))
    .attr('stroke', d=>d.id===GraphState.currentRootCause?'#c084fc':(d.anomaly_score||0)>=0.6?'rgba(239,68,68,0.7)':'rgba(255,255,255,0.12)')
    .attr('stroke-width', d=>d.id===GraphState.currentRootCause?3:1.5)
    .attr('filter', d=>d.id===GraphState.currentRootCause?'url(#glow-root)':null);
  all.select('.node-glow').transition().duration(400)
    .attr('r', d=>nodeR(d)+10).attr('opacity', d=>d.id===GraphState.currentRootCause?0.5:0);
  all.select('.node-name').text(d=>{ const n=d.name||''; return n.length>18?n.slice(0,16)+'...':n; });
  all.select('.node-pid').text(d=>d.pid?`PID ${d.pid}`:'');
}

function renderLabels() {
  const layer = d3.select('#labelsLayer');
  const sel = layer.selectAll('text.node-label').data(GraphState.nodes, d=>d.id);
  sel.exit().remove();
  const enter = sel.enter().append('text').attr('class','node-label')
    .attr('text-anchor','middle').attr('font-size','11px')
    .attr('font-family','Inter,sans-serif').attr('pointer-events','none').attr('opacity',0);
  enter.merge(sel).transition().duration(300).attr('opacity',1)
    .attr('fill', d=>(d.anomaly_score||0)>=FOCUS_THRESHOLD?'#fca5a5':'#94a3b8')
    .attr('display', GraphState.showLabels?null:'none')
    .text(d=>{ const n=d.name||d.id||''; return n.length>18?n.slice(0,16)+'...':n; });
}

function ticked() {
  d3.select('#linksLayer').selectAll('line.link-line')
    .attr('x1',d=>d.source.x).attr('y1',d=>d.source.y)
    .attr('x2',d=>d.target.x).attr('y2',d=>d.target.y);
  d3.select('#nodesLayer').selectAll('g.node-g')
    .attr('transform',d=>`translate(${d.x??0},${d.y??0})`);
  d3.select('#labelsLayer').selectAll('text.node-label')
    .attr('x',d=>d.x??0).attr('y',d=>(d.y??0)+nodeR(d)+15);
}

function showTip(event,d) {
  const tt=document.getElementById('nodeTooltip');
  const s=(d.anomaly_score||0).toFixed(3);
  const sc=(d.anomaly_score||0)>0.6?'#f87171':(d.anomaly_score||0)>0.3?'#fbbf24':'#4ade80';
  const cpu = Math.min(d.cpu_pct||0, 100);
  tt.innerHTML=`<div class="node-tooltip__name">${d.name||d.id}</div>
    <div class="node-tooltip__pid">PID: ${d.pid||'?'} · <b>${d.node_id||''}</b></div>
    <div class="node-tooltip__score" style="color:${sc}">Anomaly: ${s}${d.id===GraphState.currentRootCause?' 🔴 ROOT CAUSE':''}</div>
    <div class="node-tooltip__row">CPU: ${cpu.toFixed(1)}% &nbsp;|&nbsp; RSS: ${fmtBytes(d.rss_bytes)}</div>
    <div class="node-tooltip__row">FDs: ${d.fd_count||0}</div>`;
  tt.style.display='block'; moveTip(event);
}
function moveTip(event) {
  const tt=document.getElementById('nodeTooltip');
  const r=document.getElementById('graphPanel').getBoundingClientRect();
  let x=event.clientX-r.left+14, y=event.clientY-r.top+14;
  if(x+260>r.width) x-=270; if(y+140>r.height) y-=150;
  tt.style.left=x+'px'; tt.style.top=y+'px';
}
function hideTip() { document.getElementById('nodeTooltip').style.display='none'; }

function resetGraphZoom() {
  GraphState.svg.transition().duration(500).call(GraphState.zoom.transform, d3.zoomIdentity);
}
function toggleLabels() {
  GraphState.showLabels=!GraphState.showLabels;
  d3.select('#labelsLayer').selectAll('.node-label').attr('display',GraphState.showLabels?null:'none');
}
function toggleFocusMode() {
  showAllNodes=!showAllNodes;
  if (GraphState.lastGraphData) updateGraph(GraphState.lastGraphData, GraphState.lastIncidentData);
}
function fmtBytes(b) {
  if(!b) return '0 B';
  if(b<1024) return b+' B';
  if(b<1048576) return (b/1024).toFixed(0)+' KB';
  return (b/1048576).toFixed(1)+' MB';
}

if (typeof window !== 'undefined') {
  window.__graphJsExecuted = true;
  window.GraphState = GraphState;
  window.updateGraph = updateGraph;
  window.setLayout = setLayout;
  window.setScatterMetrics = setScatterMetrics;
  window.setHostFilter = setHostFilter;
  window.resetGraphZoom = resetGraphZoom;
  window.toggleLabels = toggleLabels;
  window.toggleFocusMode = toggleFocusMode;
  window.showTip = showTip;
  window.moveTip = moveTip;
  window.hideTip = hideTip;
  window.fmtBytes = fmtBytes;
}
