    // ==================== V4.0 Intel Hub Controller ====================
    let _neighborController = null;
    function abortNeighborInspect() {
      if (_neighborController) {
        _neighborController.abort();
        _neighborController = null;
      }
    }
    function pauseGraphSimulation() {
      abortNeighborInspect();
      if (typeof _graphSim !== 'undefined' && _graphSim.rafId) {
        cancelAnimationFrame(_graphSim.rafId);
        _graphSim.rafId = null;
      }
    }

    function switchIntelSub(sub, forceLoad = false) {
      const valid = ['graph', 'dossiers', 'radar', 'analytics', 'rules'];
      const target = valid.includes(sub) ? sub : 'graph';
      state.intelSub = target;
      cancelReads(target);
      subSections.forEach(el => el.classList.toggle('hidden', el.id !== 'intel-sub-' + target));
      if (target !== 'graph') pauseGraphSimulation();
      else if (state.graphData) {
        _graphSim.rect = null;
        scheduleGraphDraw();
      }
      updateWorkspaceHeader();
      if (!state.collections.length) loadCollections();
      if (forceLoad) intents.clear();
      const loaders = {graph:loadKnowledgeGraph, dossiers:loadDossiers, radar:loadRadar,
                       analytics:loadAnalytics, rules:loadRules};
      loaders[target]();
    }

    // ---- 1. Interactive Force-Directed Canvas Knowledge Graph ----
    const _graphSim = {
      nodes: [],
      edges: [],
      adj: new Map(),
      nodeById: new Map(),
      hitGrid: null,
      hitCell: 64,
      physics: null,
      rect: null,
      camX: 0,
      camY: 0,
      scale: 1,
      rafId: null,
      ticks: 0,
      maxTicks: 90,
      viewW: 0,
      viewH: 0,
      draggingNode: null,
      panning: false,
      panStartX: 0,
      panStartY: 0,
      camStartX: 0,
      camStartY: 0,
      hoverId: null,
      bound: false,
    };

    const _GRAPH_SRC_COLORS = {
      bilibili: '#e52592', heybox: '#5f6368', douyin: '#1a73e8', xiaohongshu: '#ea4335',
      zhihu: '#4285f4', youtube: '#d93025', x: '#80868b', voice: '#12b5cb',
      github: '#24c1e0', document: '#fbbc04', image: '#34a853', text: '#a142f4', web: '#4285f4',
    };

    function resetGraphCamera() {
      _graphSim.camX = 0;
      _graphSim.camY = 0;
      _graphSim.scale = 1;
      scheduleGraphDraw();
    }

    function redrawGraphIfActive() {
      if (state.tab === 'intel' && state.intelSub === 'graph' && _graphSim.nodes.length) {
        scheduleGraphDraw();
      }
    }

    function focusGraphNodeById(nodeId) {
      const n = _graphSim.nodeById.get(nodeId);
      if (!n) return;
      state.graphSelectedId = n.id;
      _graphSim.camX = -n.x * _graphSim.scale;
      _graphSim.camY = -n.y * _graphSim.scale;
      scheduleGraphDraw();
      inspectGraphNode(n);
    }

    function graphPath() {
      const isMobile = matchMedia('(max-width:820px)').matches;
      const params = new URLSearchParams({ max_items: isMobile ? '45' : '80' });
      const src = document.getElementById('graphSourceFilter')?.value || '';
      const col = document.getElementById('graphCollectionFilter')?.value || '';
      const sharedOnlyEl = document.getElementById('graphSharedOnly');
      const sharedOnly = Boolean(sharedOnlyEl?.checked);
      if (src) params.set('source_type', src);
      if (col) params.set('collection_id', col);
      const minDeg = (sharedOnly || (isMobile && !src && !col)) ? '2' : '1';
      params.set('min_entity_degree', minDeg);

      return '/api/v1/intelligence/graph?' + params.toString();
    }

    async function loadKnowledgeGraph() {
      const hud = document.getElementById('graphTelemetryHud');
      const hubsEl = document.getElementById('graphHubsStrip');
      try {
        const path = graphPath();
        const data = await tabRead(path, 'graph');
        if (path !== graphPath() || unchanged('KnowledgeGraph', data)) return;
        state.graphData = data;
        const sm = data.summary || {};
        if (hud) {
          hud.innerHTML = `
            <span class="graph-stat-chip">节点 ${Number(sm.total_nodes || 0)} (${Number(sm.item_nodes || 0)} 情报 · ${Number(sm.entity_nodes || 0)} 实体)</span>
            <span class="graph-stat-chip">连线 ${Number(sm.total_edges || 0)}</span>
            <span class="graph-stat-chip">密度 ${Number(sm.density || 0).toFixed(3)}</span>
          `;
        }
        if (hubsEl) {
          const hubs = sm.top_hubs || [];
          hubsEl.innerHTML = hubs.length
            ? '<span class="sub" style="flex-shrink:0;">🔥 核心枢纽实体：</span>' + hubs.map(h =>
                `<button class="pill" data-action="focus-graph-entity" data-key="${esc(h.key)}">◆ ${esc(h.name)} (${Number(h.count || 0)})</button>`
              ).join('')
            : '<span class="sub">当前筛选范围内暂无实体枢纽，试试取消「仅看跨条共享实体」或收藏更多内容</span>';
        }
        setupForceGraphSimulation(data);
      } catch (e) {
        if (e.name === 'AbortError' || !state.token || signatures.has('KnowledgeGraph')) return;

        if (hud) hud.innerHTML = `<span class="graph-stat-chip">加载失败：${esc(e.message)}</span>`;
      }
    }

    function setupForceGraphSimulation(data) {
      pauseGraphSimulation();
      const isMobile = window.innerWidth <= 820;
      const nodesRaw = data.nodes || [];
      const edgesRaw = data.edges || [];
      const nCount = nodesRaw.length;
      const radiusBase = Math.max(105, Math.min(240, nCount * 3.1));
      const nodes = nodesRaw.map((n, idx) => {
        const angle = idx * 2.39996323; // Golden angle distributes consecutive hubs around the circle.
        const ring = n.kind === 'entity' ? radiusBase * 0.52 : radiusBase * (0.78 + (idx % 3) * 0.14);
        return {
          ...n,
          _idx: idx,
          x: Math.cos(angle) * ring + (Math.sin(idx * 17) * 18),
          y: Math.sin(angle) * ring + (Math.cos(idx * 13) * 18),
          vx: 0,
          vy: 0,
          r: n.kind === 'entity' ? Math.min(18, 7 + Math.sqrt(n.degree || 1) * 3.2) : (n.quality_level === 'high' ? 8.5 : 6.5),
        };
      });
      const nodeMap = new Map(nodes.map(n => [n.id, n]));
      const adj = new Map();
      const edges = [];
      edgesRaw.forEach(e => {
        const s = nodeMap.get(e.source);
        const t = nodeMap.get(e.target);
        if (!s || !t) return;
        edges.push({ ...e, s, t });
        if (!adj.has(s.id)) adj.set(s.id, new Set());
        if (!adj.has(t.id)) adj.set(t.id, new Set());
        adj.get(s.id).add(t.id);
        adj.get(t.id).add(s.id);
      });
      _graphSim.nodes = nodes;
      _graphSim.nodeById = nodeMap;
      _graphSim.hitGrid = null;
      _graphSim.draggingNode = null;
      _graphSim.panning = false;
      _graphSim.hoverId = null;
      _graphSim.edges = edges;
      _graphSim.adj = adj;
      _graphSim.camX = 0;
      _graphSim.camY = 0;
      _graphSim.scale = isMobile ? 0.88 : 1;
      _graphSim.ticks = 0;
      _graphSim.maxTicks = isMobile ? 32 : 48;
      _graphSim.viewW = 0;
      _graphSim.viewH = 0;
      state.graphSelectedId = null;

      _graphSim.physics = nodes.length ? tickForceLayout() : null;
      _graphSim.rect = null;
      bindForceGraphEvents();
      scheduleGraphDraw();
    }

    function scheduleGraphDraw() {
      const sim = _graphSim;
      if (sim.rafId || state.tab !== 'intel' || state.intelSub !== 'graph') return;
      sim.rafId = requestAnimationFrame(() => {
        sim.rafId = null;
        if (state.tab !== 'intel' || state.intelSub !== 'graph') return;
        // Paint the initial rings before doing any physics. Yield even inside
        // one dense grid cell, retaining the loop cursors across frames.
        if (sim.rect && sim.physics && !sim.draggingNode) {
          const deadline = performance.now() + 3.5;
          let stepped = false;
          while (performance.now() < deadline) {
            stepped = true;
            if (!sim.physics.next().done) continue;
            sim.physics = ++sim.ticks < sim.maxTicks ? tickForceLayout() : null;
            break;
          }
          if (stepped) sim.hitGrid = null;
        }
        drawForceGraph(Boolean(sim.physics));
        if (sim.rect && sim.physics && !sim.draggingNode) scheduleGraphDraw();
      });
    }

    function* tickForceLayout() {
      const nodes = _graphSim.nodes;
      const edges = _graphSim.edges;
      const n = nodes.length;
      if (!n) return;
      const maxT = _graphSim.maxTicks || 90;
      const alpha = _graphSim.draggingNode ? 0.35 : Math.max(0.04, 1 - _graphSim.ticks / maxT);

      const grid = new Map(), cell = 96;
      let work = 0;
      for (const a of nodes) {
        const x = Math.floor(a.x / cell), y = Math.floor(a.y / cell);
        for (let dx = -1; dx <= 1; dx++) {
          for (let dy = -1; dy <= 1; dy++) {
            const nearby = grid.get((x + dx) * 65536 + y + dy);
            if (!nearby) continue;
            for (const b of nearby) {
              if (++work % 32 === 0) yield;
              const ax = a.x - b.x, ay = a.y - b.y;
              const dist2 = ax * ax + ay * ay + 28;
              if (dist2 > cell * cell) continue;
              const distance = Math.sqrt(dist2);
              const overlap = Math.max(0, a.r + b.r + 6 - distance);
              const repulsion = a.kind === 'entity' || b.kind === 'entity' ? 1400 : 860;
              const force = (repulsion * alpha / dist2 + overlap * 0.28) / distance;
              a.vx += ax * force; a.vy += ay * force;
              b.vx -= ax * force; b.vy -= ay * force;
            }
          }
        }
        const key = x * 65536 + y;
        if (!grid.has(key)) grid.set(key, []);
        grid.get(key).push(a);
        yield;
      }
      // Spring edges
      for (let i = 0; i < edges.length; i++) {
        if (i % 32 === 0) yield;
        const e = edges[i];
        const dx = e.t.x - e.s.x;
        const dy = e.t.y - e.s.y;
        const dist = Math.sqrt(dx * dx + dy * dy) || 1;
        const targetLen = e.kind === 'co_occurs' ? 92 : 68;
        const force = (dist - targetLen) * 0.02 * alpha;
        const fx = (dx / dist) * force;
        const fy = (dy / dist) * force;
        e.s.vx += fx; e.s.vy += fy;
        e.t.vx -= fx; e.t.vy -= fy;
      }
      // Center gravity + velocity damping
      for (let i = 0; i < n; i++) {
        if (i % 32 === 0) yield;
        const nd = nodes[i];
        if (nd === _graphSim.draggingNode) { nd.vx = 0; nd.vy = 0; continue; }
        nd.vx = (nd.vx - nd.x * 0.005 * alpha) * 0.72;
        nd.vy = (nd.vy - nd.y * 0.005 * alpha) * 0.72;
        nd.x += Math.max(-18, Math.min(18, nd.vx));
        nd.y += Math.max(-18, Math.min(18, nd.vy));
      }
    }

    function drawForceGraph(isMoving = false) {
      const canvas = document.getElementById('intelGraphCanvas');
      if (!canvas) return;
      if (!_graphSim.rect) {
        const rect = canvas.getBoundingClientRect();
        if (rect.width < 10 || rect.height < 10) return;
        _graphSim.rect = rect;
        _graphSim.viewW = rect.width;
        _graphSim.viewH = rect.height;
      }
      const w = _graphSim.viewW;
      const h = _graphSim.viewH;
      const isMobile = window.innerWidth <= 820;
      const dpr = Math.min(isMobile ? 1.5 : 2, window.devicePixelRatio || 1);
      const cw = Math.round(w * dpr);
      const ch = Math.round(h * dpr);
      if (canvas.width !== cw || canvas.height !== ch) {
        canvas.width = cw;
        canvas.height = ch;
      }
      const ctx = canvas.getContext('2d');
      ctx.save();
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, w, h);

      const isDark = document.documentElement.dataset.theme === 'dark';
      const cx = w / 2 + _graphSim.camX;
      const cy = h / 2 + _graphSim.camY;
      const sc = _graphSim.scale;

      if (!_graphSim.nodes.length) {
        ctx.fillStyle = isDark ? '#8e918f' : '#5f6368';
        ctx.font = '14px sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText('暂无图谱节点，收藏并解析情报后将自动编织知识星图', w / 2, h / 2);
        ctx.restore();
        return;
      }

      const focusId = state.graphSelectedId || _graphSim.hoverId;
      const focusNbrs = focusId ? (_graphSim.adj.get(focusId) || new Set()) : null;

      ctx.translate(cx, cy);
      ctx.scale(sc, sc);

      // Batched Edge Rendering (3 draw calls total instead of 800+ individual strokes -> 20x faster on mobile!)
      const edges = _graphSim.edges;
      ctx.lineWidth = 0.9 / sc;
      ctx.strokeStyle = isDark
        ? (focusId ? 'rgba(227,227,227,0.05)' : 'rgba(168,199,250,0.18)')
        : (focusId ? 'rgba(31,31,31,0.04)' : 'rgba(31,31,31,0.12)');
      ctx.beginPath();
      for (let i = 0; i < edges.length; i++) {
        const e = edges[i];
        if (e.kind === 'co_occurs') continue;
        if (focusId && (e.s.id === focusId || e.t.id === focusId)) continue;
        ctx.moveTo(e.s.x, e.s.y);
        ctx.lineTo(e.t.x, e.t.y);
      }
      ctx.stroke();

      ctx.lineWidth = 1.25 / sc;
      ctx.strokeStyle = isDark
        ? (focusId ? 'rgba(155,114,203,0.07)' : 'rgba(155,114,203,0.28)')
        : (focusId ? 'rgba(103,80,164,0.06)' : 'rgba(103,80,164,0.24)');
      ctx.beginPath();
      for (let i = 0; i < edges.length; i++) {
        const e = edges[i];
        if (e.kind !== 'co_occurs') continue;
        if (focusId && (e.s.id === focusId || e.t.id === focusId)) continue;
        ctx.moveTo(e.s.x, e.s.y);
        ctx.lineTo(e.t.x, e.t.y);
      }
      ctx.stroke();

      if (focusId) {
        ctx.lineWidth = 1.8 / sc;
        ctx.strokeStyle = 'rgba(66, 133, 244, 0.88)';
        ctx.beginPath();
        for (let i = 0; i < edges.length; i++) {
          const e = edges[i];
          if (e.s.id === focusId || e.t.id === focusId) {
            ctx.moveTo(e.s.x, e.s.y);
            ctx.lineTo(e.t.x, e.t.y);
          }
        }
        ctx.stroke();
      }

      // Draw nodes
      const labels = [];
      const fontSize = Math.max(10, Math.min(13, 11.5 / Math.sqrt(sc)));
      ctx.textAlign = 'center';
      for (let i = 0; i < _graphSim.nodes.length; i++) {
        const nd = _graphSim.nodes[i];
        const isSel = nd.id === focusId;
        const isNbr = focusNbrs && focusNbrs.has(nd.id);
        const dim = focusId && !isSel && !isNbr;
        ctx.globalAlpha = dim ? 0.2 : 1;

        if (nd.kind === 'entity') {
          const r = nd.r;
          ctx.beginPath();
          ctx.moveTo(nd.x, nd.y - r);
          ctx.lineTo(nd.x + r, nd.y);
          ctx.lineTo(nd.x, nd.y + r);
          ctx.lineTo(nd.x - r, nd.y);
          ctx.closePath();
          ctx.fillStyle = isSel ? '#4285f4' : (isDark ? '#8ab4f8' : '#1a73e8');
          ctx.fill();
          ctx.strokeStyle = isSel ? '#ffffff' : (isDark ? '#d3e3fd' : '#041e49');
          ctx.lineWidth = (isSel ? 2.2 : 1.1) / sc;
          ctx.stroke();
        } else {
          ctx.beginPath();
          ctx.arc(nd.x, nd.y, nd.r, 0, Math.PI * 2);
          ctx.fillStyle = _GRAPH_SRC_COLORS[nd.source_type] || '#4285f4';
          ctx.fill();
          if (nd.quality_level === 'high' || isSel) {
            ctx.beginPath();
            ctx.arc(nd.x, nd.y, nd.r + 3, 0, Math.PI * 2);
            ctx.strokeStyle = isSel ? '#ffffff' : 'rgba(109, 213, 140, 0.78)';
            ctx.lineWidth = 1.4 / sc;
            ctx.stroke();
          }
        }

        if (isSel) labels.unshift(nd);
        else if (!isMoving && (nd.kind === 'entity' || isNbr || sc > 1.25)) labels.push(nd);
      }

      // Reserve screen cells for the selected label first, without measuring text per node.
      const occupied = new Set();
      for (const nd of labels) {
        const label = nd.label.length > 16 ? nd.label.slice(0, 15) + '…' : nd.label;
        const x = Math.floor(nd.x * sc / 12);
        const y = Math.floor((nd.y + nd.r) * sc / 16);
        const half = Math.ceil(label.length * fontSize * sc / 24);
        let free = true;
        for (let i = x - half; i <= x + half; i++) {
          if (occupied.has(y * 65536 + i)) { free = false; break; }
        }
        if (!free) continue;
        for (let row = y - 1; row <= y + 1; row++) {
          for (let i = x - half; i <= x + half; i++) occupied.add(row * 65536 + i);
        }
        const isSel = nd.id === focusId;
        ctx.globalAlpha = focusId && !isSel && !focusNbrs.has(nd.id) ? 0.3 : 1;
        ctx.font = `${nd.kind === 'entity' ? '500 ' : ''}${fontSize}px sans-serif`;
        ctx.fillStyle = isDark ? (isSel ? '#ffffff' : '#e3e3e3') : (isSel ? '#041e49' : '#1f1f1f');
        ctx.fillText(label, nd.x, nd.y + nd.r + 12 / sc);
      }
      ctx.globalAlpha = 1;
      ctx.restore();
    }

    function _graphScreenToWorld(canvas, clientX, clientY) {
      let rect = _graphSim.rect;
      if (!rect) {
        rect = canvas.getBoundingClientRect();
        if (rect.width < 10 || rect.height < 10) return {x: Infinity, y: Infinity};
        _graphSim.rect = rect;
        _graphSim.viewW = rect.width;
        _graphSim.viewH = rect.height;
      }
      const sx = clientX - rect.left;
      const sy = clientY - rect.top;
      return {
        x: (sx - (rect.width / 2 + _graphSim.camX)) / _graphSim.scale,
        y: (sy - (rect.height / 2 + _graphSim.camY)) / _graphSim.scale,
      };
    }

    function _rebuildGraphHitGrid() {
      const cell = _graphSim.hitCell || 64;
      const grid = new Map();
      const nodes = _graphSim.nodes;
      for (let i = 0; i < nodes.length; i++) {
        const nd = nodes[i];
        const key = Math.floor(nd.x / cell) * 65536 + Math.floor(nd.y / cell);
        let bucket = grid.get(key);
        if (!bucket) { bucket = []; grid.set(key, bucket); }
        bucket.push(nd);
      }
      _graphSim.hitGrid = grid;
    }

    function _findGraphNodeAt(wx, wy) {
      if (!Number.isFinite(wx) || !Number.isFinite(wy) || !_graphSim.nodes.length) return null;
      if (!_graphSim.hitGrid) _rebuildGraphHitGrid();
      const cell = _graphSim.hitCell || 64;
      const cx = Math.floor(wx / cell), cy = Math.floor(wy / cell);
      const pad = 7 / _graphSim.scale;
      let best = null, bestIdx = -1;
      for (let dx = -1; dx <= 1; dx++) {
        for (let dy = -1; dy <= 1; dy++) {
          const bucket = _graphSim.hitGrid.get((cx + dx) * 65536 + (cy + dy));
          if (!bucket) continue;
          for (let i = bucket.length - 1; i >= 0; i--) {
            const nd = bucket[i];
            if (nd._idx <= bestIdx) break;
            const hitR = nd.r + pad;
            if ((nd.x - wx) ** 2 + (nd.y - wy) ** 2 <= hitR * hitR) {
              best = nd;
              bestIdx = nd._idx;
              break;
            }
          }
        }
      }
      return best;
    }

    function bindForceGraphEvents() {
      if (_graphSim.bound) return;
      const canvas = document.getElementById('intelGraphCanvas');
      if (!canvas) return;
      _graphSim.bound = true;
      const isGraphActive = () => state.tab === 'intel' && state.intelSub === 'graph';
      const invalidateBounds = () => {
        _graphSim.rect = null;
        if (isGraphActive()) scheduleGraphDraw();
      };
      const handleGraphWindowScroll = () => {
        if (!isGraphActive()) return;
        _graphSim.rect = null;
      };
      if (window.ResizeObserver) new ResizeObserver(invalidateBounds).observe(canvas);
      window.addEventListener('scroll', handleGraphWindowScroll, {passive:true});
      window.addEventListener('resize', invalidateBounds, {passive:true});
      document.getElementById('tab-intel').addEventListener('animationend', invalidateBounds);
      canvas.addEventListener('pointercancel', () => {
        _graphSim.draggingNode = null;
        _graphSim.panning = false;
        scheduleGraphDraw();
      });

      let downX = 0, downY = 0;
      canvas.addEventListener('pointerdown', (e) => {
        canvas.setPointerCapture?.(e.pointerId);
        downX = e.clientX; downY = e.clientY;
        const w = _graphScreenToWorld(canvas, e.clientX, e.clientY);
        const hit = _findGraphNodeAt(w.x, w.y);
        if (hit) {
          _graphSim.draggingNode = hit;
          scheduleGraphDraw();
        } else {
          _graphSim.panning = true;
          _graphSim.panStartX = e.clientX;
          _graphSim.panStartY = e.clientY;
          _graphSim.camStartX = _graphSim.camX;
          _graphSim.camStartY = _graphSim.camY;
        }
      });

      let hoverRaf = 0, hoverX = 0, hoverY = 0;
      canvas.addEventListener('pointermove', (e) => {
        if (_graphSim.draggingNode) {
          const w = _graphScreenToWorld(canvas, e.clientX, e.clientY);
          _graphSim.draggingNode.x = w.x;
          _graphSim.draggingNode.y = w.y;
          _graphSim.hitGrid = null;
          scheduleGraphDraw();
          return;
        }
        if (_graphSim.panning) {
          _graphSim.camX = _graphSim.camStartX + (e.clientX - _graphSim.panStartX);
          _graphSim.camY = _graphSim.camStartY + (e.clientY - _graphSim.panStartY);
          scheduleGraphDraw();
          return;
        }
        hoverX = e.clientX; hoverY = e.clientY;
        if (!hoverRaf) {
          hoverRaf = requestAnimationFrame(() => {
            hoverRaf = 0;
            if (!isGraphActive() || _graphSim.draggingNode || _graphSim.panning) return;
            const w = _graphScreenToWorld(canvas, hoverX, hoverY);
            const hit = _findGraphNodeAt(w.x, w.y);
            const nextHover = hit ? hit.id : null;
            if (nextHover !== _graphSim.hoverId) {
              _graphSim.hoverId = nextHover;
              canvas.style.cursor = hit ? 'pointer' : 'grab';
              scheduleGraphDraw();
            }
          });
        }
      });

      canvas.addEventListener('pointerup', (e) => {
        const moved = Math.hypot(e.clientX - downX, e.clientY - downY);
        const dragged = _graphSim.draggingNode;
        _graphSim.draggingNode = null;
        _graphSim.panning = false;
        if (dragged) _graphSim.hitGrid = null;
        scheduleGraphDraw();
        if (moved < 6) {
          const w = _graphScreenToWorld(canvas, e.clientX, e.clientY);
          const hit = dragged || _findGraphNodeAt(w.x, w.y);
          state.graphSelectedId = hit ? hit.id : null;
          scheduleGraphDraw();
          if (hit) inspectGraphNode(hit);
        }
      });

      canvas.addEventListener('wheel', (e) => {
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.12 : 0.89;
        _graphSim.scale = Math.max(0.35, Math.min(3.0, _graphSim.scale * factor));
        scheduleGraphDraw();
      }, { passive: false });
    }

    async function inspectGraphNode(nd) {
      abortNeighborInspect();
      const pane = document.getElementById('graphInspectorPane');
      if (!pane || !nd) return;
      if (nd.kind === 'item' && nd.item_id) {
        const nbrIds = Array.from(_graphSim.adj.get(nd.id) || []);
        const entChips = nbrIds
          .map(id => _graphSim.nodeById.get(id))
          .filter(x => x && x.kind === 'entity')
          .map(x => `<button class="tag" data-action="focus-graph-entity" data-key="${esc(x.id.slice(4))}">◆ ${esc(x.label)}</button>`)
          .join(' ');
        const sm = SOURCE_MAP[nd.source_type] || SOURCE_MAP.web;
        pane.innerHTML = `
          <div class="card-title" style="margin-bottom:8px;"><span>📌 情报节点</span><span class="badge ${sm.cls}">${sm.label}</span></div>
          <div style="font-weight:700;font-size:14.5px;margin-bottom:8px;">${esc(nd.label)}</div>
          <div class="row" style="gap:6px;margin-bottom:10px;">
            ${qualityBadgeHtml(nd.quality_level, nd.signal_score)}
            ${signalMeterHtml(nd.signal_score, nd.quality_level)}
            <span class="sub">${esc(nd.category || '未分类')}</span>
          </div>
          ${entChips ? `<div class="sub" style="margin-bottom:5px;">关联实体（${nbrIds.length}）：</div><div class="row" style="gap:5px;margin-bottom:12px;">${entChips}</div>` : ''}
          <div class="row" style="gap:6px;">
            <button class="btn btn-primary btn-sm" style="flex:1;" data-action="open-detail" data-id="${esc(nd.item_id)}">查看完整情报</button>
            <button class="btn btn-ai btn-sm" data-action="dossier-from-topic" data-topic="${esc(nd.label)}">📑 写研报</button>
          </div>
        `;
        return;
      }

      // Entity node: fetch rich 1-hop neighborhood from backend (abort previous on rapid clicks)
      const controller = new AbortController();
      _neighborController = controller;
      pane.innerHTML = `<div class="card-title"><span>◆ ${esc(nd.label)}</span></div><div class="sub">⏳ 正在透视关联情报...</div>`;
      try {
        const res = await tabRead(
          '/api/v1/intelligence/graph/neighbors?q=' + encodeURIComponent(nd.label) + '&limit=10',
          'graph',
          false,
          controller.signal
        );
        if (controller.signal.aborted || state.graphSelectedId !== nd.id) return;
        const itemsHtml = (res.items || []).map(it => {
          const sm = SOURCE_MAP[it.source_type] || SOURCE_MAP.web;
          return `
            <div class="related-item" data-action="open-detail" data-id="${esc(it.id)}">
              <div style="min-width:0;flex:1;">
                <div style="font-size:13px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(it.title)}</div>
                <div class="row" style="gap:5px;margin-top:3px;"><span class="badge ${sm.cls}" style="font-size:10.5px;">${sm.label}</span>${signalMeterHtml(it.signal_score, it.quality_level)}</div>
              </div>
              <span class="sub">›</span>
            </div>
          `;
        }).join('');
        const relEnts = (res.related_entities || []).slice(0, 8).map(e =>
          `<button class="tag" data-action="focus-graph-entity" data-key="${esc(e.key)}">◆ ${esc(e.name)} (${Number(e.count || 0)})</button>`
        ).join(' ');
        pane.innerHTML = `
          <div class="card-title" style="margin-bottom:8px;">
            <span>◆ ${esc(nd.label)}</span>
            <span class="badge b-text mono">${Number((res.items || []).length)} 条关联</span>
          </div>
          <div style="margin-bottom:10px;">
            <button class="btn btn-ai btn-sm" style="width:100%;" data-action="dossier-from-topic" data-topic="${esc(nd.label)}">⚡ 基于「${esc(nd.label)}」生成综合研报</button>
          </div>
          ${itemsHtml || '<div class="sub">暂无关联条目</div>'}
          ${relEnts ? `<div style="margin-top:10px;padding-top:9px;border-top:1px dashed var(--border);"><div class="sub" style="margin-bottom:5px;">共现关联概念：</div><div class="row" style="gap:5px;">${relEnts}</div></div>` : ''}
        `;
      } catch (e) {
        if (e.name === 'AbortError' || controller.signal.aborted || state.graphSelectedId !== nd.id) return;
        pane.innerHTML = `<div class="sub">透视失败：${esc(e.message)}</div>`;
      } finally {
        if (_neighborController === controller) _neighborController = null;
      }
    }

    // ---- 2. Cross-Source Decision Dossiers & Contradiction Radar ----
    function renderDossierListCards() {
      const listEl = document.getElementById('dossierList');
      if (!listEl) return;
      if (!state.dossiers.length) {
        listEl.innerHTML = '<div class="card empty">暂无决策研报，在上方输入任意研究主题一键合成跨源研报！</div>';
        return;
      }
      listEl.innerHTML = state.dossiers.map(d => `
        <div class="feed-card ${state.activeDossierId === d.id ? 'active-card' : ''}" style="padding:12px 14px;" data-action="open-dossier" data-id="${esc(d.id)}">
          <div class="row" style="justify-content:space-between;margin-bottom:5px;">
            <span class="badge b-github mono">置信 ${Number(d.confidence_score || 75)}%</span>
            ${d.conflict_count > 0 ? `<span class="badge b-q-caution">⚔️ ${Number(d.conflict_count)} 冲突</span>` : `<span class="badge b-q-high">✓ 共识</span>`}
          </div>
          <div style="font-weight:700;font-size:14px;margin-bottom:4px;">${esc(d.title)}</div>
          <div class="sub mono" style="font-size:11.5px;">${Number(d.item_count || 0)} 源 · ${esc(formatLocalTime(d.created_at))}</div>
        </div>
      `).join('');
    }

    function prefetchDossierNeighbors(dossierId) {
      const list = state.dossiers || [];
      const idx = list.findIndex(x => x.id === dossierId);
      if (idx < 0) return;
      [idx - 1, idx + 1].forEach(nIdx => {
        const it = list[nIdx];
        if (!it || !it.id || state.dossierCache.has(it.id)) return;
        tabRead('/api/v1/intelligence/dossiers/' + encodeURIComponent(it.id), 'dossiers')
          .then(d => { if (d && d.id) _lruSet(state.dossierCache, d.id, d, 30); })
          .catch(() => {});
      });
    }

    function stepDossier(delta) {
      const list = state.dossiers || [];
      const idx = list.findIndex(x => x.id === state.activeDossierId);
      if (idx < 0) return false;
      const nextIdx = idx + delta;
      if (nextIdx < 0) { showToast('已是最新一份研报'); return false; }
      if (nextIdx >= list.length) { showToast('已是最后一份研报'); return false; }
      subtleHaptic();
      openDossier(list[nextIdx].id, { dir: delta > 0 ? 1 : -1 });
      return true;
    }

    async function loadDossiers() {
      const listEl = document.getElementById('dossierList');
      if (!listEl) return;
      try {
        const list = await tabRead('/api/v1/intelligence/dossiers', 'dossiers');
        if (unchanged('Dossiers', list)) {
          if (!state.activeDossierId && list[0]) openDossier(list[0].id);
          return;
        }
        state.dossiers = list || [];
        renderDossierListCards();
        if (!state.activeDossierId && state.dossiers[0]) {
          openDossier(state.dossiers[0].id);
        }
      } catch (e) {
        if (e.name === 'AbortError' || !state.token || signatures.has('Dossiers')) return;

        listEl.innerHTML = `<div class="card empty">加载研报列表失败：${esc(e.message)}</div>`;
      }
    }

    async function runCrossItemDossier(itemIds, topic = '', mode = 'decision') {
      const ids = [...new Set((itemIds || []).filter(Boolean))];
      if (ids.length < 2) {
        showToast('请至少选择 2 条情报以合成跨条研报');
        return null;
      }
      if (ids.length > 12) {
        showToast('跨条研报单次最多支持 12 条情报，请精简选择');
        return null;
      }
      const validModes = ['decision', 'comparison', 'howto_guide', 'timeline'];
      const effMode = validModes.includes(mode) ? mode : 'decision';
      const firstObj = state.feedIndex?.get(ids[0])
        || (state.loadedItems || []).find(it => it.id === ids[0])
        || (state.currentDetailObj?.id === ids[0] ? state.currentDetailObj : null);
      const baseTopic = (topic || '').trim()
        || (firstObj && firstObj.parsed_title ? `${firstObj.parsed_title.slice(0, 22)} 等 ${ids.length} 条综合研报` : `跨源精选 ${ids.length} 条综合决策研报`);
      const finalTopic = await openInputDialog({
        title: `⚡ 用已选 ${ids.length} 条情报合成跨条研报`,
        placeholder: '输入研报主题...',
        defaultValue: baseTopic,
        confirmText: '⚡ 开始合成',
      });
      if (!finalTopic || !finalTopic.trim()) return null;
      showToast('⚡ AI 正在交叉比对多条情报，生成决策研报...');
      const epoch = sessionEpoch;
      try {
        const detail = await apiJson('/api/v1/intelligence/dossiers/generate', 'POST', {
          topic: finalTopic.trim(),
          item_ids: ids,
          dossier_mode: effMode,
          include_quarantined: true,
          max_items: Math.min(20, Math.max(2, ids.length)),
        });
        if (epoch !== sessionEpoch || !state.token) return null;
        if (state.currentDetailId && typeof closeDetail === 'function') closeDetail();
        if (state.batchMode && typeof toggleBatchMode === 'function') toggleBatchMode(false);
        _lruSet(state.dossierCache, detail.id, detail, 12);
        state.activeDossierId = detail.id;
        showToast(`✅ 决策研报已合成（交叉比对 ${detail.item_count} 条，检出 ${detail.conflict_count} 项冲突）`);
        switchTab('intel', { scrollTop: true });
        switchIntelSub('dossiers', false);
        await loadDossiers();
        renderDossierDetail(detail, 0);
        return detail;
      } catch (e) {
        if (epoch === sessionEpoch) showToast('❌ ' + e.message);
        return null;
      }
    }

    async function generateDossierNow() {
      const topicInp = document.getElementById('dossierTopicInput');
      const colId = document.getElementById('dossierColSelect')?.value || null;
      const includeQ = Boolean(document.getElementById('dossierIncludeQ')?.checked);
      const topic = (topicInp?.value || '').trim() || (colId ? '专题综合研报' : '');
      if (!topic) return showToast('请输入研报主题，或先选择一个专题合集');
      const btn = document.getElementById('btnGenDossier');
      if (btn) { btn.disabled = true; btn.textContent = '⚡ 跨源交叉研判中...'; }
      try {
        const detail = await apiJson('/api/v1/intelligence/dossiers/generate', 'POST', {
          topic, collection_id: colId || null, include_quarantined: includeQ, max_items: 12,
        });
        showToast(`✅ 决策研报已生成（交叉比对 ${detail.item_count} 条情报，检出 ${detail.conflict_count} 项冲突）`);
        _lruSet(state.dossierCache, detail.id, detail, 30);
        state.activeDossierId = detail.id;
        await loadDossiers();
        renderDossierDetail(detail, 0);
      } catch (e) {
        showToast('❌ ' + e.message);
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = '⚡ 生成决策研报'; }
      }
    }

    async function openDossier(dossierId, { dir = 0 } = {}) {
      selectReportCard('dossierList', state.activeDossierId, dossierId);
      state.activeDossierId = dossierId;
      const cached = state.dossierCache.get(dossierId);
      if (cached && cached.data) {
        renderDossierDetail(cached.data, dir);
        prefetchDossierNeighbors(dossierId);
        return;
      }
      const pane = document.getElementById('dossierDetailPane');
      if (pane) pane.innerHTML = '<div class="card empty">⏳ 正在加载决策研报...</div>';
      try {
        const d = await tabRead('/api/v1/intelligence/dossiers/' + encodeURIComponent(dossierId), 'dossiers');
        if (dossierId !== state.activeDossierId) return;
        _lruSet(state.dossierCache, dossierId, d, 30);
        renderDossierDetail(d, dir);
        prefetchDossierNeighbors(dossierId);
      } catch (e) {
        if (e.name === 'AbortError' || !state.token) {
          if (state.activeDossierId === dossierId) state.activeDossierId = null;
          return;
        }

        if (pane) pane.innerHTML = `<div class="card empty">加载失败：${esc(e.message)}</div>`;
      }
    }

    function renderDossierDetail(d, dir = 0) {
      const pane = document.getElementById('dossierDetailPane');
      if (!pane || !d) return;
      state.activeDossierId = d.id;
      const dosList = state.dossiers || [];
      const dosIdx = dosList.findIndex(x => x.id === d.id);
      const dosPagerHtml = dosIdx >= 0 && dosList.length > 1
        ? `<div class="reader-pager" aria-label="上下份研报切换">
            <button class="reader-pager-btn" data-action="dossier-prev" ${dosIdx <= 0 ? 'disabled' : ''} title="上一份 (←)">‹</button>
            <span class="reader-pager-idx">${dosIdx + 1} / ${dosList.length}</span>
            <button class="reader-pager-btn" data-action="dossier-next" ${dosIdx >= dosList.length - 1 ? 'disabled' : ''} title="下一份 (→)">›</button>
          </div>`
        : '';
      const c = d.content || {};
      const cited = d.cited_items || [];
      const citeChip = (idx) => {
        const it = cited[idx - 1];
        if (!it || !it.id) return `<span class="badge b-text mono">[${idx}]</span>`;
        return `<button class="cite-chip mono" data-action="open-detail" data-id="${esc(it.id)}" title="${esc(it.title)}">[${idx}]</button>`;
      };

      const consensusHtml = (c.consensus_points || []).map(cp => `
        <div class="block-box" style="margin-bottom:8px;padding:11px 13px;background:var(--surface);">
          <div class="row" style="justify-content:space-between;align-items:flex-start;">
            <b style="font-size:13.5px;flex:1;">✓ ${esc(cp.claim)}</b>
            <div class="row" style="gap:4px;">${(cp.citation_indices || []).map(citeChip).join('')}</div>
          </div>
          ${cp.evidence ? `<div class="sub" style="margin-top:4px;color:var(--text-soft);">${esc(cp.evidence)}</div>` : ''}
        </div>
      `).join('');

      const conflictHtml = (c.contradictions || []).map(cf => `
        <div class="conflict-box sev-${esc(cf.severity || 'medium')}">
          <div class="row" style="justify-content:space-between;">
            <b style="font-size:14px;">⚔️ ${esc(cf.topic)}</b>
            <span class="badge ${cf.severity === 'high' ? 'b-q-caution' : 'b-q-low'} mono">${esc((cf.severity || 'medium').toUpperCase())}</span>
          </div>
          <div class="conflict-sides">
            <div class="conflict-side">
              <div class="row" style="justify-content:space-between;margin-bottom:4px;"><span class="sub"><b>立场 A</b></span><span class="row" style="gap:3px;">${(cf.citations_a || []).map(citeChip).join('')}</span></div>
              <div>${esc(cf.position_a)}</div>
            </div>
            <div class="conflict-side">
              <div class="row" style="justify-content:space-between;margin-bottom:4px;"><span class="sub"><b>立场 B</b></span><span class="row" style="gap:3px;">${(cf.citations_b || []).map(citeChip).join('')}</span></div>
              <div>${esc(cf.position_b)}</div>
            </div>
          </div>
          ${cf.verdict ? `<div class="conflict-verdict"><b>⚖️ 循证裁决：</b>${esc(cf.verdict)}</div>` : ''}
        </div>
      `).join('');

      let matrixHtml = '';
      const mx = c.comparison_matrix || {};
      if (Array.isArray(mx.columns) && mx.columns.length && Array.isArray(mx.rows) && mx.rows.length) {
        matrixHtml = `
          <div class="block-box">
            <div class="block-head"><span>📐 方案与维度对比矩阵</span></div>
            <div class="snr-table-wrap"><table class="snr-table">
              <thead><tr>${mx.columns.map(col => `<th>${esc(col)}</th>`).join('')}</tr></thead>
              <tbody>${mx.rows.map(row => `<tr>${row.map(cell => `<td style="white-space:normal;min-width:110px;">${esc(cell)}</td>`).join('')}</tr>`).join('')}</tbody>
            </table></div>
          </div>
        `;
      }

      const playbookHtml = (c.action_playbook || []).map(st => `
        <div class="related-item" style="cursor:default;">
          <div style="flex:1;min-width:0;">
            <div class="row" style="gap:6px;margin-bottom:3px;">
              <span class="badge ${st.priority === 'high' ? 'b-q-caution' : 'b-web'} mono">${esc((st.priority || 'normal').toUpperCase())}</span>
              <b style="font-size:13.5px;">${esc(st.step)}</b>
            </div>
            ${st.expected_impact ? `<div class="sub">预期收益：${esc(st.expected_impact)}</div>` : ''}
          </div>
          <button class="btn btn-xs" data-action="dossier-step-todo" data-step="${esc(st.step)}" data-prio="${esc(st.priority || 'normal')}">+ 转待办</button>
        </div>
      `).join('');

      const citedListHtml = cited.map((it, idx) => {
        const sm = SOURCE_MAP[it.source_type] || SOURCE_MAP.web;
        return `<button class="cite-chip" data-action="open-detail" data-id="${esc(it.id)}"><span class="mono">[${idx + 1}]</span> ${sm.label} ${esc(it.title)}</button>`;
      }).join(' ');

      pane.innerHTML = `
        <div class="card">
          <div class="row" style="justify-content:space-between;margin-bottom:10px;">
            <div>
              <div class="mono" style="font-size:11px;color:var(--primary);">研报可信度 ${Number(c.confidence_score || 75)}% · 平均质量 ${d.avg_signal_score ? Number(d.avg_signal_score).toFixed(2) : 'N/A'}/5</div>
              <h3 style="margin:3px 0 0;font-size:18px;">${esc(c.title || d.title)}</h3>
            </div>
            <div class="row" style="gap:6px;">
              ${dosPagerHtml}
              <button class="btn btn-xs btn-primary" data-action="export-dossier" data-id="${esc(d.id)}" data-fmt="html">📄 导出 HTML 简报</button>
              <button class="btn btn-xs" data-action="export-dossier" data-id="${esc(d.id)}" data-fmt="md">📝 导出 MD</button>
              <button class="btn btn-xs btn-danger" data-action="delete-dossier" data-id="${esc(d.id)}">删除</button>
            </div>
          </div>
          <div class="block-tldr"><b>🎯 核心决策总览：</b>${esc(c.executive_summary || '')}</div>
          ${consensusHtml ? `<div class="block-box"><div class="block-head"><span>🤝 跨源核心共识</span></div>${consensusHtml}</div>` : ''}
          ${conflictHtml ? `<div class="block-box"><div class="block-head"><span>⚔️ 观点冲突与打假雷达（${(c.contradictions || []).length} 项）</span></div>${conflictHtml}</div>` : '<div class="block-box"><div class="sub">✅ 跨源核查未发现严重观点冲突。</div></div>'}
          ${matrixHtml}
          ${playbookHtml ? `<div class="block-box"><div class="block-head"><span>🚀 可执行落地清单</span></div>${playbookHtml}</div>` : ''}
          ${(c.blind_spots || []).length ? `<div class="block-box"><div class="block-head"><span>🔭 信息盲区与待核实项</span></div>${c.blind_spots.map(b => `<div class="sub" style="margin-bottom:4px;">• ${esc(b)}</div>`).join('')}</div>` : ''}
          ${citedListHtml ? `<div class="block-box"><div class="block-head"><span>🔗 引用情报溯源（${cited.length} 篇）</span></div><div class="row" style="gap:6px;">${citedListHtml}</div></div>` : ''}
        </div>
      `;
      if (dir !== 0) playGeminiSlideIn(pane, dir);
    }

    async function apiAction(url, opts, okMsg, afterDone) {
      try {
        const res = typeof opts === 'string'
          ? await apiJson(url, opts)
          : (opts && 'json' in opts ? await apiJson(url, opts.method || 'POST', opts.json) : await apiFetch(url, opts));
        const msg = typeof okMsg === 'function' ? okMsg(res) : okMsg;
        if (msg) showToast(msg);
        if (typeof afterDone === 'function') await afterDone(res);
        return res;
      } catch (e) {
        showToast('❌ ' + e.message);
        return null;
      }
    }

    async function deleteDossier(id) {
      if (!confirm('确认删除这份决策研报？')) return;
      await apiAction('/api/v1/intelligence/dossiers/' + encodeURIComponent(id), 'DELETE', '🗑️ 已删除研报', () => {
        state.dossierCache.delete(id);
        if (state.activeDossierId === id) {
          state.activeDossierId = null;
          document.getElementById('dossierDetailPane').innerHTML = '<div class="card empty">已删除，请选择其他研报或新建</div>';
        }
        loadDossiers();
      });
    }

    function exportDossierFile(id, fmt) {
      downloadProtectedFile(`/api/v1/intelligence/dossiers/${encodeURIComponent(id)}/export?format=${encodeURIComponent(fmt)}`, `echobox_dossier.${fmt}`);
    }

    async function addDossierStepToTodo(step, priority) {
      await apiAction('/api/v1/todos', {
        method: 'POST',
        json: { title: step, priority: ['low', 'normal', 'high'].includes(priority) ? priority : 'normal' },
      }, '✅ 已加入待办清单');
    }

    // ---- 3. Signal Radar (Multi-Platform Keyword Probe + RSS / Atom / GitHub Releases) ----
    const _DEFAULT_RADAR_PLATFORMS = [
      { id: 'heybox', label: '小黑盒', icon: '🎮', description: '游戏社区热帖与攻略', needs_cookie: true, cookie_configured: false },
      { id: 'perfectworld', label: '完美世界竞技', icon: '🎯', description: 'CS2 赛事、更新与竞技动态', needs_cookie: false, cookie_configured: false },
      { id: 'bilibili', label: 'B站', icon: '📺', description: '综合搜索最新视频与动态', needs_cookie: false, cookie_configured: false },
      { id: 'xiaohongshu', label: '小红书', icon: '📕', description: '图文笔记与经验分享', needs_cookie: true, cookie_configured: false },
      { id: 'douyin', label: '抖音', icon: '🎵', description: '短视频与实时热榜', needs_cookie: true, cookie_configured: false },
    ];

    function _radarPlatformMeta(pid) {
      const list = (Array.isArray(state.radarPlatforms) && state.radarPlatforms.length) ? state.radarPlatforms : _DEFAULT_RADAR_PLATFORMS;
      return list.find(p => p.id === pid) || _DEFAULT_RADAR_PLATFORMS.find(p => p.id === pid) || { id: pid, label: pid, icon: '📡', needs_cookie: false, cookie_configured: false };
    }

    function renderRadarPlatformPicker() {
      const picker = document.getElementById('radarPlatformPicker');
      if (!picker) return;
      const plats = (Array.isArray(state.radarPlatforms) && state.radarPlatforms.length) ? state.radarPlatforms : _DEFAULT_RADAR_PLATFORMS;
      if (!Array.isArray(state.radarSelectedPlatforms) || !state.radarSelectedPlatforms.length) {
        state.radarSelectedPlatforms = plats.map(p => p.id);
      }
      const selected = new Set(state.radarSelectedPlatforms);
      picker.innerHTML = plats.map(p => {
        const on = selected.has(p.id);
        const needCk = Boolean(p.needs_cookie && !p.cookie_configured);
        const hint = needCk
          ? `<span class="radar-ck-dot" title="建议在「设置 → 平台登录凭证」配置 ${esc(p.label)} Cookie">需Cookie</span>`
          : (p.cookie_configured ? `<span class="radar-ck-ok" title="已配置 Cookie">✓</span>` : '');
        return `<button type="button" class="radar-plat-chip${on ? ' active' : ''}" data-action="radar-toggle-plat" data-plat="${esc(p.id)}" aria-pressed="${on}" title="${esc(p.description || p.label)}"><span>${esc(p.icon || '')} ${esc(p.label)}</span>${hint}</button>`;
      }).join('');
    }

    function toggleRadarPlatform(platId) {
      if (!platId) return;
      const cur = new Set(state.radarSelectedPlatforms || _DEFAULT_RADAR_PLATFORMS.map(p => p.id));
      if (cur.has(platId)) {
        if (cur.size <= 1) return showToast('请至少保留 1 个探测平台');
        cur.delete(platId);
      } else {
        cur.add(platId);
      }
      state.radarSelectedPlatforms = [...cur];
      renderRadarPlatformPicker();
    }

    function syncRadarFreqPills(minutes) {
      const val = Number(minutes);
      document.querySelectorAll('#intel-sub-radar .radar-freq-pill').forEach(btn => {
        const active = Number(btn.dataset.min) === val;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-pressed', String(active));
      });
    }

    function setRadarFrequencyPreset(minutes) {
      const val = Math.max(5, Math.min(1440, Math.round(Number(minutes) || 60)));
      const inp = document.getElementById('rqIntervalInput');
      if (inp) inp.value = String(val);
      syncRadarFreqPills(val);
    }

    function applyRadarQueryPreset(idx) {
      const p = (state.radarQueryPresets || [])[idx];
      if (!p) return;
      const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
      setVal('rqNameInput', p.name || '');
      setVal('rqKeywordsInput', p.keywords || '');
      setVal('rqExcludeInput', p.keyword_exclude || '');
      if (p.poll_interval_min) setRadarFrequencyPreset(p.poll_interval_min);
      if (Array.isArray(p.platforms) && p.platforms.length) {
        state.radarSelectedPlatforms = [...p.platforms];
        renderRadarPlatformPicker();
      }
      showToast(`🔥 已填入预设「${p.name}」，可按需调整后点「+ 添加关键词探测」`);
    }

    function renderRadarQueryList(listEl) {
      if (!listEl) return;
      const list = Array.isArray(state.radarQueries) ? state.radarQueries : [];
      if (!list.length) {
        listEl.innerHTML = '<div class="card empty">🔥 尚未配置关键词探测任务。在上方输入关键词、勾选小黑盒 / 完美世界竞技 / B站 / 小红书 / 抖音并设定频率，即可自动追踪全网最新消息！</div>';
        return;
      }
      listEl.innerHTML = list.map(q => {
        const stCls = !q.is_enabled ? 'radar-st-paused' : (q.last_status === 'error' ? 'b-failed' : (q.last_status === 'partial' ? 'b-degraded' : 'radar-st-active'));
        const stTxt = !q.is_enabled ? '已暂停' : (q.last_status === 'error' ? '异常' : (q.last_status === 'partial' ? '部分异常' : '探测中'));
        const kwChips = String(q.keywords || '').split(/[,，|;；\r\n]+/).map(s => s.trim()).filter(Boolean)
          .map(kw => `<span class="radar-kw-chip"># ${esc(kw)}</span>`).join('');
        const pStatusMap = (q.platform_status && typeof q.platform_status === 'object') ? q.platform_status : {};
        const platStrip = (Array.isArray(q.platforms) ? q.platforms : []).map(pid => {
          const meta = _radarPlatformMeta(pid);
          const st = pStatusMap[pid];
          if (st) {
            if (st.ok) {
              const ing = Number(st.ingested || 0);
              const cls = ing > 0 ? 'radar-pstat has-new' : 'radar-pstat ok';
              const tip = `抓取 ${Number(st.fetched || 0)} · 命中 ${Number(st.matched || 0)} · 新增 ${ing} · 去重 ${Number(st.skipped_duplicates || 0)}`;
              return `<span class="${cls}" title="${esc(tip)}">${esc(meta.icon)} ${esc(meta.label)} · ${ing > 0 ? '+' + ing : '0'}</span>`;
            }
            const errMsg = String(st.error || '探测异常');
            const shortHint = /cookie|登录|风控|验证/i.test(errMsg) ? '需Cookie' : '异常';
            return `<span class="radar-pstat err" title="${esc(errMsg)}">${esc(meta.icon)} ${esc(meta.label)} · ${shortHint}</span>`;
          }
          if (meta.needs_cookie && !meta.cookie_configured) {
            return `<span class="radar-pstat warn" title="建议在「设置 → 平台登录凭证」配置 ${esc(meta.label)} Cookie">${esc(meta.icon)} ${esc(meta.label)} · 需Cookie</span>`;
          }
          return `<span class="radar-pstat idle" title="尚未探测">${esc(meta.icon)} ${esc(meta.label)} · 待探测</span>`;
        }).join('');
        return `
          <div class="radar-query-card">
            <div class="row" style="justify-content:space-between;margin-bottom:6px;gap:8px;">
              <div class="row" style="gap:6px;min-width:0;">
                <span class="badge ${stCls}">${stTxt}</span>
                <b style="font-size:14.5px;overflow-wrap:anywhere;">${esc(q.name || q.keywords)}</b>
                <span class="badge radar-warm-badge mono">每 ${Number(q.poll_interval_min || 60)} 分钟</span>
              </div>
              <div class="row" style="gap:5px;flex-shrink:0;">
                <button type="button" class="btn btn-xs btn-primary" data-action="radar-probe-one" data-id="${esc(q.id)}">⚡ 立即探测</button>
                <button type="button" class="btn btn-xs" data-action="radar-edit-freq" data-id="${esc(q.id)}" data-interval="${Number(q.poll_interval_min || 60)}">⏱ 调频率</button>
                <button type="button" class="btn btn-xs" data-action="radar-query-toggle" data-id="${esc(q.id)}" data-next="${q.is_enabled ? '0' : '1'}">${q.is_enabled ? '暂停' : '启用'}</button>
                <button type="button" class="btn btn-xs btn-danger" data-action="radar-query-delete" data-id="${esc(q.id)}">删除</button>
              </div>
            </div>
            <div class="row" style="gap:5px;margin-bottom:6px;">${kwChips}</div>
            <div class="radar-pstat-strip">${platStrip}</div>
            <div class="row sub" style="margin-top:7px;gap:10px;font-size:12px;">
              <span class="mono">累计捕获: <b>${Number(q.total_ingested || 0)}</b> 条</span>
              <span>上次探测: ${q.last_checked_at ? esc(formatLocalTime(q.last_checked_at)) : '尚未探测'}</span>
              ${q.keyword_exclude ? `<span>🚫 排除: <b>${esc(q.keyword_exclude)}</b></span>` : ''}
            </div>
            ${q.last_error ? `<div class="sub" style="color:var(--red);margin-top:4px;overflow-wrap:anywhere;">⚠️ ${esc(q.last_error)}</div>` : ''}
          </div>
        `;
      }).join('');
    }

    function renderRadarFeedList(listEl) {
      if (!listEl) return;
      const feeds = Array.isArray(state.radarFeeds) ? state.radarFeeds : [];
      if (!feeds.length) {
        listEl.innerHTML = '<div class="card empty">📡 尚未配置 RSS / Atom 订阅源，可点上方预设或粘贴任意订阅链接自动巡检。</div>';
        return;
      }
      listEl.innerHTML = feeds.map(f => {
        const stCls = f.last_status === 'error' ? 'b-failed' : (f.is_enabled ? 'radar-st-active' : 'radar-st-paused');
        const stTxt = f.last_status === 'error' ? '异常' : (f.is_enabled ? '巡检中' : '已暂停');
        return `
          <div class="radar-card">
            <div class="row" style="justify-content:space-between;margin-bottom:6px;">
              <div class="row" style="gap:7px;">
                <span class="badge ${stCls}">${stTxt}</span>
                <b style="font-size:14.5px;">${esc(f.name)}</b>
                <span class="badge radar-warm-badge mono">${esc(f.feed_type)}</span>
              </div>
              <div class="row" style="gap:6px;">
                <button class="btn btn-xs btn-primary" data-action="radar-poll-one" data-id="${esc(f.id)}">⚡ 立即巡检</button>
                <button class="btn btn-xs" data-action="radar-toggle" data-id="${esc(f.id)}" data-next="${f.is_enabled ? '0' : '1'}">${f.is_enabled ? '暂停' : '启用'}</button>
                <button class="btn btn-xs btn-danger" data-action="radar-delete" data-id="${esc(f.id)}">删除</button>
              </div>
            </div>
            <div class="sub mono" style="font-size:11.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(f.feed_url)}</div>
            <div class="row sub" style="margin-top:6px;gap:10px;font-size:12px;">
              <span class="mono">已捕获: <b>${Number(f.total_ingested || 0)}</b> 条</span>
              <span class="mono">频率: 每 ${Number(f.poll_interval_min || 60)} 分钟</span>
              <span>上次巡检: ${f.last_checked_at ? esc(formatLocalTime(f.last_checked_at)) : '未巡检'}</span>
              ${f.keyword_include ? `<span>🎯 包含: <b>${esc(f.keyword_include)}</b></span>` : ''}
              ${f.keyword_exclude ? `<span>🚫 排除: <b>${esc(f.keyword_exclude)}</b></span>` : ''}
            </div>
            ${f.last_error ? `<div class="sub" style="color:var(--red);margin-top:4px;">⚠️ ${esc(f.last_error)}</div>` : ''}
          </div>
        `;
      }).join('');
    }

    async function loadRadar() {
      const qListEl = document.getElementById('radarQueryList');
      const listEl = document.getElementById('radarFeedList');
      const presetEl = document.getElementById('radarPresetsStrip');
      const qPresetEl = document.getElementById('radarQueryPresetsStrip');
      if (!document.getElementById('radarPlatformPicker')?.childElementCount) renderRadarPlatformPicker();
      let rendering = false;
      try {
        const [queries, platforms, qPresets, feeds, presets] = await Promise.all([
          tabRead('/api/v1/radar/queries', 'radar'),
          tabRead('/api/v1/radar/platforms', 'radar'),
          state.radarQueryPresets.length ? Promise.resolve(state.radarQueryPresets) : tabRead('/api/v1/radar/query-presets', 'radar'),
          tabRead('/api/v1/radar/feeds', 'radar'),
          state.radarPresets.length ? Promise.resolve(state.radarPresets) : tabRead('/api/v1/radar/presets', 'radar'),
        ]);
        const nextSig = [queries, platforms, qPresets, feeds, presets];
        if (signatures.has('Radar') && sameResponse(signatures.get('Radar'), nextSig)) return;
        rendering = true;
        state.radarQueries = Array.isArray(queries) ? queries : [];
        state.radarPlatforms = (Array.isArray(platforms) && platforms.length) ? platforms : _DEFAULT_RADAR_PLATFORMS;
        state.radarQueryPresets = Array.isArray(qPresets) ? qPresets : [];
        state.radarFeeds = Array.isArray(feeds) ? feeds : [];
        state.radarPresets = Array.isArray(presets) ? presets : [];
        renderRadarPlatformPicker();
        if (qPresetEl) {
          qPresetEl.innerHTML = state.radarQueryPresets.map((p, idx) =>
            `<button type="button" class="pill" data-action="radar-apply-qpreset" data-idx="${idx}" title="${esc(p.description || p.keywords || '')}">🔥 ${esc(p.name)}</button>`
          ).join('');
        }
        renderRadarQueryList(qListEl);
        if (presetEl) {
          presetEl.innerHTML = state.radarPresets.map((p, idx) =>
            `<button type="button" class="pill" data-action="radar-apply-preset" data-idx="${idx}" title="${esc(p.description || '')}">+ ${esc(p.name)}</button>`
          ).join('');
        }
        renderRadarFeedList(listEl);
        signatures.set('Radar', nextSig);
      } catch (e) {
        if (rendering) signatures.delete('Radar');
        if (e.name === 'AbortError' || !state.token || signatures.has('Radar')) return;
        if (qListEl) qListEl.innerHTML = `<div class="card empty">加载关键词探测失败：${esc(e.message)}</div>`;
        if (listEl) listEl.innerHTML = `<div class="card empty">加载情报雷达失败：${esc(e.message)}</div>`;
      }
    }

    async function createRadarQuery() {
      const keywords = (document.getElementById('rqKeywordsInput')?.value || '').trim();
      const name = (document.getElementById('rqNameInput')?.value || '').trim();
      const keyword_exclude = (document.getElementById('rqExcludeInput')?.value || '').trim();
      const platforms = (state.radarSelectedPlatforms || []).filter(Boolean);
      const collection_id = document.getElementById('rqColSelect')?.value || null;
      const poll_interval_min = Math.max(5, Math.min(1440, Math.round(Number(document.getElementById('rqIntervalInput')?.value || 60))));
      const max_items_per_platform = Math.max(1, Math.min(15, Math.round(Number(document.getElementById('rqMaxPerPlatInput')?.value || 5))));
      if (!keywords) return showToast('请填写要探测的关键词');
      if (!platforms.length) return showToast('请至少选择 1 个探测平台');
      await apiAction('/api/v1/radar/queries', {
        method: 'POST',
        json: { name, keywords, keyword_exclude, platforms, collection_id, poll_interval_min, max_items_per_platform },
      }, '🔥 已添加关键词探测任务', () => {
        ['rqKeywordsInput', 'rqNameInput', 'rqExcludeInput'].forEach(id => {
          const el = document.getElementById(id);
          if (el) el.value = '';
        });
        loadRadar();
      });
    }

    function radarStatus(result) {
      if (result.status === 'partial') return 'partial';
      return result.status === 'error' || result.ok === false ? 'error' :
        (result.ok || result.status === 'ok' ? 'ok' : 'error');
    }

    function radarCounts(list) {
      const counts = { ok: 0, partial: 0, error: 0 };
      for (const result of list) counts[radarStatus(result)]++;
      return `成功 ${counts.ok}，部分成功 ${counts.partial}，失败 ${counts.error}`;
    }

    async function probeRadarQuery(id, btnEl = null) {
      if (btnEl) { btnEl.disabled = true; btnEl.textContent = '探测中...'; }
      showToast('🔥 正在跨平台探测最新消息...');
      try {
        await apiAction(
          `/api/v1/radar/queries/${encodeURIComponent(id)}/probe`,
          'POST',
          res => radarStatus(res) === 'partial'
            ? '⚠️ 部分平台探测失败：' + (res.error || '请查看各平台状态提示')
            : radarStatus(res) === 'ok'
            ? `✅ 探测完成：共抓取 ${Number(res.total_fetched || 0)} 条，新入库 ${Number(res.total_ingested || 0)} 条（去重 ${Number(res.skipped_duplicates || 0)}）`
            : '❌ 探测失败：' + (res.error || '请查看各平台状态提示'),
          res => {
            if (Number(res?.total_ingested || 0) > 0 && typeof queueLiveRefresh === 'function') queueLiveRefresh();
            loadRadar();
          }
        );
      } finally {
        if (btnEl && btnEl.isConnected) { btnEl.disabled = false; btnEl.textContent = '⚡ 立即探测'; }
      }
    }

    async function probeAllRadarQueries() {
      const btn = document.getElementById('btnRadarProbeAll');
      if (btn) { btn.disabled = true; btn.textContent = '🔥 探测中...'; }
      try {
        await apiAction(
          '/api/v1/radar/queries/probe-all?force_all=true',
          'POST',
          results => {
            const list = Array.isArray(results) ? results : [];
            const totalNew = list.reduce((acc, r) => acc + Number(r.total_ingested || 0), 0);
            return `探测结果：${radarCounts(list)}，新捕获入库 ${totalNew} 条热讯`;
          },
          results => {
            if ((results || []).some(r => Number(r.total_ingested || 0) > 0) && typeof queueLiveRefresh === 'function') queueLiveRefresh();
            loadRadar();
          }
        );
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = '⚡ 立即探测全部'; }
      }
    }

    async function editRadarQueryInterval(id, curInterval = 60) {
      const val = await openInputDialog({
        title: '⏱ 调整探测频率（分钟）',
        placeholder: '输入 5–1440 的整数（如 15 / 30 / 60 / 180 / 360 / 1440）',
        defaultValue: String(curInterval || 60),
        confirmText: '保存频率',
      });
      if (!val) return;
      const mins = Math.round(Number(val));
      if (!Number.isFinite(mins) || mins < 5 || mins > 1440) {
        return showToast('请输入 5 到 1440 之间的有效分钟数');
      }
      await apiAction(`/api/v1/radar/queries/${encodeURIComponent(id)}`, {
        method: 'PATCH',
        json: { poll_interval_min: mins },
      }, `⏱ 探测频率已更新为每 ${mins} 分钟`, () => loadRadar());
    }

    async function toggleRadarQuery(id, enabled) {
      await apiAction(`/api/v1/radar/queries/${encodeURIComponent(id)}`, {
        method: 'PATCH',
        json: { is_enabled: enabled },
      }, enabled ? '✅ 已恢复定时探测' : '⏸️ 已暂停该探测任务', () => loadRadar());
    }

    async function deleteRadarQuery(id) {
      if (!confirm('确认删除该关键词探测任务？')) return;
      await apiAction(`/api/v1/radar/queries/${encodeURIComponent(id)}`, 'DELETE', '🗑️ 已删除探测任务', () => loadRadar());
    }

    function applyRadarPreset(idx) {
      const p = state.radarPresets[idx];
      if (!p) return;
      document.getElementById('radarNameInput').value = p.name || '';
      document.getElementById('radarUrlInput').value = p.feed_url || '';
      document.getElementById('radarTypeSelect').value = p.feed_type || 'rss';
      document.getElementById('radarIncInput').value = p.suggested_keywords || '';
      showToast(`✨ 已填入预设「${p.name}」，可调整关键词后点「+ 添加雷达订阅」`);
    }

    async function createRadarFeed() {
      const name = (document.getElementById('radarNameInput')?.value || '').trim();
      const feed_url = (document.getElementById('radarUrlInput')?.value || '').trim();
      const feed_type = document.getElementById('radarTypeSelect')?.value || 'rss';
      const keyword_include = (document.getElementById('radarIncInput')?.value || '').trim();
      const keyword_exclude = (document.getElementById('radarExcInput')?.value || '').trim();
      const collection_id = document.getElementById('radarColSelect')?.value || null;
      const poll_interval_min = Math.max(15, Number(document.getElementById('radarIntervalInput')?.value || 60));
      if (!name || !feed_url) return showToast('请填写订阅源名称与 URL');
      await apiAction('/api/v1/radar/feeds', {
        method: 'POST',
        json: { name, feed_url, feed_type, keyword_include, keyword_exclude, collection_id, poll_interval_min },
      }, '✅ 已添加情报雷达订阅源', () => {
        ['radarNameInput', 'radarUrlInput', 'radarIncInput', 'radarExcInput'].forEach(id => {
          const el = document.getElementById(id);
          if (el) el.value = '';
        });
        loadRadar();
      });
    }

    async function pollRadarFeed(id) {
      showToast('📡 正在巡检订阅源...');
      await apiAction(
        `/api/v1/radar/feeds/${encodeURIComponent(id)}/poll?force=true`,
        'POST',
        res => radarStatus(res) === 'partial'
          ? '⚠️ 巡检部分成功：' + (res.error || '请查看订阅源状态')
          : radarStatus(res) === 'ok'
          ? `✅ 巡检完成：抓取 ${res.fetched_entries} 条，命中入库 ${res.ingested_count} 条（去重 ${res.skipped_duplicates}）`
          : '❌ 巡检异常：' + (res.error || '未知错误'),
        () => loadRadar()
      );
    }

    async function pollAllRadarFeeds() {
      const btn = document.getElementById('btnRadarPollAll');
      if (btn) { btn.disabled = true; btn.textContent = '📡 巡检中...'; }
      try {
        await apiAction(
          '/api/v1/radar/poll-all?force_all=true',
          'POST',
          results => {
            const totalNew = (results || []).reduce((acc, r) => acc + Number(r.ingested_count || 0), 0);
            return `巡检结果：${radarCounts(results || [])}，新捕获入库 ${totalNew} 条情报`;
          },
          () => loadRadar()
        );
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = '⚡ 立即巡检全部'; }
      }
    }

    async function toggleRadarFeed(id, enabled) {
      await apiAction(`/api/v1/radar/feeds/${encodeURIComponent(id)}`, {
        method: 'PATCH',
        json: { is_enabled: enabled },
      }, enabled ? '✅ 已恢复巡检' : '⏸️ 已暂停该订阅源', () => loadRadar());
    }

    async function deleteRadarFeed(id) {
      if (!confirm('确认删除该情报雷达订阅源？')) return;
      await apiAction(`/api/v1/radar/feeds/${encodeURIComponent(id)}`, 'DELETE', '🗑️ 已删除订阅源', () => loadRadar());
    }

    // ---- 4. Executive Telemetry Analytics (SNR Leaderboard + 30d Heatmap) ----
    async function loadAnalytics() {
      const el = document.getElementById('analyticsContainer');
      if (!el) return;
      try {
        const a = await tabRead('/api/v1/intelligence/analytics', 'analytics');
        if (unchanged('Analytics', a)) return;
        const maxDay = Math.max(1, ...(a.activity_30d || []).map(d => Number(d.count || 0)));
        const heatBars = (a.activity_30d || []).map(d => {
          const pct = d.count ? Math.max(14, Math.round((d.count / maxDay) * 100)) : 6;
          const lvl = d.count === 0 ? '' : (d.count >= maxDay * 0.66 ? 'l3' : (d.count >= maxDay * 0.33 ? 'l2' : 'l1'));
          return `<div class="hm-col" title="${esc(d.date)} · 捕获 ${Number(d.count)} 条（高干货 ${Number(d.high_count)} 条）"><div class="hm-bar ${lvl}" style="height:${pct}%"></div></div>`;
        }).join('');

        const platRows = (a.platform_leaderboard || []).map(p => {
          const sm = SOURCE_MAP[p.source_type] || { label: p.source_type, cls: 'b-web' };
          const barPct = Math.round((Number(p.avg_signal_score || 0) / 5) * 100);
          return `
            <tr>
              <td><button class="badge ${sm.cls}" style="border:none;cursor:pointer;" data-action="analytics-filter-source" data-source="${esc(p.source_type)}">${sm.label}</button></td>
              <td class="mono"><b>${Number(p.total_items)}</b></td>
              <td class="mono">
                <div style="display:flex;align-items:center;gap:7px;">
                  <span>${p.avg_signal_score ? Number(p.avg_signal_score).toFixed(2) : '-'}</span>
                  <div class="bar-bg" style="width:74px;margin:0;"><div class="bar-fill" style="width:${barPct}%"></div></div>
                </div>
              </td>
              <td class="mono" style="color:var(--green);">${Number(p.high_ratio || 0).toFixed(1)}% (${Number(p.high_count)})</td>
              <td class="mono" style="color:${p.quarantine_ratio >= 25 ? 'var(--red)' : 'var(--muted)'};">${Number(p.quarantine_ratio || 0).toFixed(1)}% (${Number(p.low_count + p.caution_count)})</td>
            </tr>
          `;
        }).join('');

        const topEntChips = (a.top_entities || []).map(t =>
          `<button class="tag" data-action="dossier-from-topic" data-topic="${esc(t.name)}">◆ ${esc(t.name)} <span class="mono">(${Number(t.count)})</span></button>`
        ).join(' ');

        el.innerHTML = `
          <div class="kpi-grid">
            <div class="kpi-card">
              <div class="kpi-label">当前收藏</div>
              <div class="kpi-val">${Number(a.total_active_items)}</div>
              <div class="sub">总库 ${Number(a.total_all_items)} 条 · 已鉴真 ${Number(a.audited_items)}</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">通过审核的占比</div>
              <div class="kpi-val" style="color:var(--green);">${Number(a.signal_to_noise_ratio ?? 100).toFixed(1)}%</div>
              <div class="sub">高干货 ${Number(a.high_signal_count)} · 隔离 ${Number(a.quarantine_count)}</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">平均质量评分</div>
              <div class="kpi-val" style="color:var(--primary);">${Number(a.avg_signal_score || 0).toFixed(2)}<span style="font-size:13px;color:var(--muted);">/5</span></div>
              <div class="sub">已评分内容</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">星图实体数</div>
              <div class="kpi-val">${Number(a.entity_count)}</div>
              <div class="sub">实体 · ${Number(a.dossier_count)} 研报 · ${Number(a.radar_feed_count)} 雷达 · ${Number(a.active_rule_count)} 规则</div>
            </div>
          </div>

          <div class="card">
            <div class="card-title"><span>📈 近 30 天收藏趋势</span></div>
            <div class="heatmap-wrap">${heatBars}</div>
          </div>

          <div class="card">
            <div class="card-title"><span>🏆 各平台内容质量</span><span class="sub">点击平台徽章跳转筛选</span></div>
            <div class="snr-table-wrap">
              <table class="snr-table">
                <thead><tr><th>信息源</th><th>条目数</th><th>平均信号分</th><th>高干货率</th><th>软广/风险拦截率</th></tr></thead>
                <tbody>${platRows || '<tr><td colspan="5" class="sub">暂无数据</td></tr>'}</tbody>
              </table>
            </div>
          </div>

          <div class="card">
            <div class="card-title"><span>🧬 高频知识实体（点击一键合成该实体研报）</span></div>
            <div class="row" style="gap:6px;">${topEntChips || '<span class="sub">暂无实体数据</span>'}</div>
          </div>
        `;
      } catch (e) {
        if (e.name === 'AbortError' || !state.token || signatures.has('Analytics')) return;

        el.innerHTML = `<div class="card empty">加载收藏统计失败：${esc(e.message)}</div>`;
      }
    }

    // ---- 5. Smart Auto-Routing Rules Engine ----
    async function loadRules() {
      const listEl = document.getElementById('rulesList');
      if (!listEl) return;
      try {
        const rules = await tabRead('/api/v1/intelligence/rules', 'rules');
        if (unchanged('Rules', [rules, state.collections])) return;
        state.autoRules = rules || [];
        if (!state.autoRules.length) {
          listEl.innerHTML = '<div class="card empty">⚡ 暂无自动规则。试试创建一条「低质软广自动归档」或「GitHub 高干货自动标星并推送微信」规则！</div>';
          return;
        }
        listEl.innerHTML = state.autoRules.map(r => {
          const conds = [];
          if ((r.conditions?.source_types || []).length) conds.push('平台=' + r.conditions.source_types.join('/'));
          if ((r.conditions?.quality_levels || []).length) conds.push('评级=' + r.conditions.quality_levels.join('/'));
          if (r.conditions?.min_signal_score) conds.push('信号≥' + r.conditions.min_signal_score);
          if ((r.conditions?.keywords || []).length) conds.push('关键词:' + r.conditions.keywords.join(','));
          const acts = [];
          if (r.actions?.add_collection_id) {
            const cn = (state.collections || []).find(c => c.id === r.actions.add_collection_id)?.name || r.actions.add_collection_id;
            acts.push('入专题[' + cn + ']');
          }
          if ((r.actions?.add_tags || []).length) acts.push('加标签#' + r.actions.add_tags.join(' #'));
          if (r.actions?.set_starred) acts.push('⭐ 标星');
          if (r.actions?.set_archived) acts.push('📦 归档');
          if (r.actions?.push_wecom) acts.push('📨 推微信');
          return `
            <div class="rule-card">
              <div class="row" style="justify-content:space-between;margin-bottom:6px;">
                <div class="row" style="gap:7px;">
                  <span class="badge ${r.is_enabled ? 'b-q-high' : 'b-heybox'}">${r.is_enabled ? '启用中' : '已停用'}</span>
                  <b>${esc(r.name)}</b>
                  <span class="sub mono">命中 ${Number(r.hit_count || 0)} 次</span>
                </div>
                <div class="row" style="gap:6px;">
                  <button class="btn btn-xs" data-action="rule-toggle" data-id="${esc(r.id)}" data-next="${r.is_enabled ? '0' : '1'}">${r.is_enabled ? '停用' : '启用'}</button>
                  <button class="btn btn-xs btn-danger" data-action="rule-delete" data-id="${esc(r.id)}">删除</button>
                </div>
              </div>
              <div class="sub" style="font-size:12.5px;"><b>如果</b> ${esc(conds.join(' 且 ') || '全部条目')} &nbsp;→&nbsp; <b>则</b> ${esc(acts.join(' + ') || '仅统计')}</div>
            </div>
          `;
        }).join('');
      } catch (e) {
        if (e.name === 'AbortError' || !state.token || signatures.has('Rules')) return;

        listEl.innerHTML = `<div class="card empty">加载规则失败：${esc(e.message)}</div>`;
      }
    }

    async function createAutoRule() {
      const name = (document.getElementById('ruleNameInput')?.value || '').trim();
      if (!name) return showToast('请填写规则名称');
      const kws = (document.getElementById('ruleKwInput')?.value || '').split(/[,，|;；\n]+/).map(s => s.trim()).filter(Boolean);
      const src = document.getElementById('ruleSourceSelect')?.value || '';
      const qual = document.getElementById('ruleQualitySelect')?.value || '';
      const colId = document.getElementById('ruleColSelect')?.value || null;
      const tags = (document.getElementById('ruleTagsInput')?.value || '').split(/[,，\s]+/).map(s => s.trim().replace(/^#+/, '')).filter(Boolean);
      const setStar = Boolean(document.getElementById('ruleActStar')?.checked);
      const setArch = Boolean(document.getElementById('ruleActArchive')?.checked);
      const pushWecom = Boolean(document.getElementById('ruleActWecom')?.checked);
      if (!colId && !tags.length && !setStar && !setArch && !pushWecom) {
        return showToast('请至少勾选或填写一项执行动作');
      }
      await apiAction('/api/v1/intelligence/rules', {
        method: 'POST',
        json: {
          name,
          conditions: {
            source_types: src ? [src] : [],
            quality_levels: qual ? [qual] : [],
            keywords: kws,
          },
          actions: {
            add_collection_id: colId || null,
            add_tags: tags,
            set_starred: setStar ? true : null,
            set_archived: setArch ? true : null,
            push_wecom: pushWecom,
          },
        },
      }, '✅ 自动整理规则已创建并立即生效', () => {
        ['ruleNameInput', 'ruleKwInput', 'ruleTagsInput'].forEach(id => { document.getElementById(id).value = ''; });
        ['ruleActStar', 'ruleActArchive', 'ruleActWecom'].forEach(id => { document.getElementById(id).checked = false; });
        loadRules();
      });
    }

    async function toggleAutoRule(id, enabled) {
      await apiAction('/api/v1/intelligence/rules/' + encodeURIComponent(id), {
        method: 'PATCH',
        json: { is_enabled: enabled },
      }, null, () => loadRules());
    }

    async function deleteAutoRule(id) {
      if (!confirm('确认删除该自动整理规则？')) return;
      await apiAction('/api/v1/intelligence/rules/' + encodeURIComponent(id), 'DELETE', '🗑️ 已删除规则', () => loadRules());
    }
