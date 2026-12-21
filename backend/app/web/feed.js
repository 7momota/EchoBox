    // ==================== Collections (专题合集) ====================
    async function loadCollections() {
      try {
        const collections = await tabRead('/api/v1/collections', state.tab === 'intel' ? state.intelSub : state.tab);
        if (unchanged('collections', collections)) return;
        state.collections = collections;
        if (state.collectionId && !state.collections.some(c => c.id === state.collectionId)) {
          state.collectionId = null;
        }
        renderCollectionsNav();
        const colOptsHtml = '<option value="">全部收藏 / 不指定专题</option>' +
          state.collections.map(c => `<option value="${esc(c.id)}">🏷️ ${esc(c.name)} (${Number(c.item_count || 0)})</option>`).join('');
        ['kbCollectionSelect', 'graphCollectionFilter', 'dossierColSelect', 'radarColSelect', 'ruleColSelect'].forEach(selId => {
          const selEl = document.getElementById(selId);
          if (!selEl) return;
          const prev = selEl.value;
          selEl.innerHTML = selId === 'kbCollectionSelect'
            ? '<option value="">全部收藏</option>' + state.collections.map(c => `<option value="${esc(c.id)}">🏷️ ${esc(c.name)} (${Number(c.item_count || 0)})</option>`).join('')
            : colOptsHtml;
          if (prev && state.collections.some(c => c.id === prev)) selEl.value = prev;
          else selEl.value = '';
        });
      } catch {}
    }

    function renderCollectionsNav() {
      if (unchanged('nav', [state.collections, state.collectionId, state.viewFilter, state.facets?.quarantine_count])) return;
      const desktopEl = document.getElementById('desktopCollectionList');
      const mobileEl = document.getElementById('mobileColStrip');
      const cols = state.collections || [];

      if (desktopEl) {
        if (!cols.length) {
          desktopEl.innerHTML = '<div class="sub" style="padding:6px 8px;">暂无专题，点「+ 新建」整理你的攻略合集</div>';
        } else {
          desktopEl.innerHTML = cols.map(c => `
            <button class="side-nav-item ${state.collectionId === c.id ? 'active' : ''}" data-action="select-collection" data-id="${esc(c.id)}">
              <span class="row" style="gap:7px;min-width:0;flex-wrap:nowrap;">
                <span class="col-dot" style="background:${safeHexColor(c.color)}"></span>
                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(c.name)}</span>
              </span>
              <span class="side-count">${Number(c.item_count || 0)}</span>
            </button>
          `).join('');
        }
      }

      const qCnt = Number(state.facets?.quarantine_count || 0);
      const qBadge = document.getElementById('sideQuarantineCount');
      if (qBadge) {
        qBadge.textContent = String(qCnt);
        qBadge.classList.toggle('warn', qCnt > 0);
      }

      if (mobileEl) {
        const viewPills = [
          `<button class="pill ${!state.collectionId && state.viewFilter === 'active' ? 'active' : ''}" data-action="set-view-filter" data-filter="active">收件箱</button>`,
          `<button class="pill ${!state.collectionId && state.viewFilter === 'unread' ? 'active' : ''}" data-action="set-view-filter" data-filter="unread">未读</button>`,
          `<button class="pill ${!state.collectionId && state.viewFilter === 'starred' ? 'active' : ''}" data-action="set-view-filter" data-filter="starred">标星</button>`,
          `<button class="pill ${!state.collectionId && state.viewFilter === 'quarantine' ? 'active' : ''}" data-action="set-view-filter" data-filter="quarantine">风险库${qCnt ? ` (${qCnt})` : ''}</button>`,
          `<button class="pill ${!state.collectionId && state.viewFilter === 'archived' ? 'active' : ''}" data-action="set-view-filter" data-filter="archived">归档</button>`,
        ];
        const colPills = cols.map(c =>
          `<button class="pill ${state.collectionId === c.id ? 'active' : ''}" data-action="select-collection" data-id="${esc(c.id)}">🏷️ ${esc(c.name)} (${Number(c.item_count || 0)})</button>`
        );
        mobileEl.innerHTML = [...viewPills, ...colPills, `<button class="pill" data-action="create-collection">+ 专题</button>`].join('');
      }

      const banner = document.getElementById('activeCollectionBanner');
      if (banner) {
        const activeCol = cols.find(c => c.id === state.collectionId);
        if (activeCol) {
          banner.classList.remove('hidden');
          banner.innerHTML = `
            <div class="semantic-banner" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
              <div>
                <b>🏷️ 专题：${esc(activeCol.name)}</b>
                <span class="sub" style="margin-left:6px;">共 ${Number(activeCol.item_count || 0)} 条</span>
              </div>
              <div class="row">
                <button class="btn btn-xs" data-action="export-collection" data-id="${esc(activeCol.id)}">📤 导出专题 ZIP</button>
                <button class="btn btn-xs btn-danger" data-action="delete-collection" data-id="${esc(activeCol.id)}">删除专题</button>
                <button class="btn btn-xs" data-action="set-view-filter" data-filter="active">返回全部</button>
              </div>
            </div>
          `;
        } else {
          banner.classList.add('hidden');
          banner.innerHTML = '';
        }
      }
    }

    function renderQuarantineBanner() {
      const el = document.getElementById('quarantineBanner');
      if (!el) return;
      if (state.viewFilter !== 'quarantine' || state.collectionId) {
        el.classList.add('hidden');
        el.innerHTML = '';
        return;
      }
      const qCnt = Number(state.facets?.quarantine_count || 0);
      const cCnt = Number(state.facets?.caution_count || 0);
      const lCnt = Number(state.facets?.low_count || 0);
      const uCnt = Number(state.facets?.unaudited_count || 0);
      const sub = state.quarantineSubFilter || 'quarantine';
      el.classList.remove('hidden');
      el.innerHTML = `
        <div class="quarantine-bar">
          <div class="row" style="justify-content:space-between;margin-bottom:8px;">
            <div>
              <b style="font-size:14px;">🛡️ 风险与低质隔离库</b>
              <span class="sub" style="margin-left:6px;">已自动隔离，不入待办 / 回顾 / 日报 / 知识库默认检索</span>
            </div>
            <div class="row" style="gap:6px;">
              ${uCnt > 0 ? `<button class="btn btn-xs" data-action="audit-backfill">🛡️ 补全旧条目鉴真 (${uCnt})</button>` : `<button class="btn btn-xs" data-action="audit-backfill">🛡️ 检查旧条目</button>`}
              ${lCnt > 0 ? `<button class="btn btn-xs" data-action="archive-quarantine" data-level="low">📦 归档全部低质 (${lCnt})</button>` : ''}
            </div>
          </div>
          <div class="facets-strip-row">
            <button class="pill ${sub === 'quarantine' ? 'active' : ''}" data-action="set-q-sub" data-sub="quarantine">全部 (${qCnt})</button>
            <button class="pill ${sub === 'caution' ? 'active' : ''}" data-action="set-q-sub" data-sub="caution">🔴 存疑·高风险 (${cCnt})</button>
            <button class="pill ${sub === 'low' ? 'active' : ''}" data-action="set-q-sub" data-sub="low">🟡 软广·低质 (${lCnt})</button>
          </div>
        </div>
      `;
    }

    function setViewFilter(vf) {
      closeMobileSidebar();
      if (state.tab !== 'feed') applyTabUi('feed');
      state.viewFilter = vf;
      state.collectionId = null;
      document.getElementById('sideActive')?.classList.toggle('active', vf === 'active');
      document.getElementById('sideUnread')?.classList.toggle('active', vf === 'unread');
      document.getElementById('sideStarred')?.classList.toggle('active', vf === 'starred');
      document.getElementById('sideQuarantine')?.classList.toggle('active', vf === 'quarantine');
      document.getElementById('sideArchived')?.classList.toggle('active', vf === 'archived');
      const tBtn = document.getElementById('btnTrustedOnly');
      if (tBtn) {
        tBtn.classList.toggle('hidden', vf === 'quarantine');
        tBtn.classList.toggle('active', state.trustedOnly);
      }
      updateWorkspaceHeader();
      renderCollectionsNav();
      renderQuarantineBanner();
      renderReviewCard();
      loadFeed(false);
    }

    function selectCollection(cid) {
      closeMobileSidebar();
      if (state.tab !== 'feed') applyTabUi('feed');
      state.collectionId = cid;
      document.getElementById('sideActive')?.classList.remove('active');
      document.getElementById('sideUnread')?.classList.remove('active');
      document.getElementById('sideStarred')?.classList.remove('active');
      document.getElementById('sideQuarantine')?.classList.remove('active');
      document.getElementById('sideArchived')?.classList.remove('active');
      document.getElementById('btnTrustedOnly')?.classList.remove('hidden');
      updateWorkspaceHeader();
      renderCollectionsNav();
      renderQuarantineBanner();
      renderReviewCard();
      loadFeed(false);
    }

    function toggleTrustedOnly() {
      state.trustedOnly = !state.trustedOnly;
      document.getElementById('btnTrustedOnly')?.classList.toggle('active', state.trustedOnly);
      loadFeed(false);
    }

    async function promptCreateCollection() {
      const name = await openInputDialog({
        title: '🏷️ 新建专题合集',
        placeholder: '输入专题名称（例如：Antigravity 实战攻略）',
        confirmText: '创建专题',
      });
      if (!name || !name.trim()) return;
      try {
        await apiFetch('/api/v1/collections', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: name.trim() }),
        });
        showToast('✅ 专题已创建');
        await loadCollections();
      } catch (e) {
        showToast('❌ ' + e.message);
      }
    }

    async function deleteCollection(cid) {
      if (!confirm('确认删除这个专题合集？（不会删除里面的情报）')) return;
      try {
        await apiFetch('/api/v1/collections/' + encodeURIComponent(cid), { method: 'DELETE' });
        state.collectionId = null;
        showToast('🗑️ 专题已删除');
        await loadCollections();
        setViewFilter('active');
      } catch (e) {
        showToast('❌ ' + e.message);
      }
    }

    function exportCollectionZip(cid) {
      showToast('📦 正在打包专题 Markdown & 附件...');
      downloadProtectedFile(`/api/v1/collections/${encodeURIComponent(cid)}/export`, 'echobox_collection.zip');
    }

    function exportAllZip() {
      showToast('📦 正在打包全库 Markdown & 附件...');
      downloadProtectedFile('/api/v1/collections/export/all', 'echobox_all.zip');
    }

    // ==================== Anti-Dust Review & Tag/Category Facets ====================
    async function loadReview(refresh = false) {
      const wrap = document.getElementById('reviewCardWrap');
      if (!wrap || !state.token) return;
      Study.loadPlan();
      const token = state.token;
      try {
        const data = await tabRead('/api/v1/items/review?limit=3&refresh=' + (refresh ? 'true' : 'false'), 'feed');
        if (token !== state.token) return;
        if (unchanged('review', data)) return;
        state.reviewData = data;
        renderReviewCard();
      } catch {
        wrap.classList.add('hidden');
      }
    }

    function renderReviewCard() {
      const wrap = document.getElementById('reviewCardWrap');
      const d = state.reviewData;
      if (!wrap || !d || !defaultFeed() || state.batchMode) {
        if (wrap) wrap.classList.add('hidden');
        return;
      }
      const due = d.due_reminders || [];
      const picks = d.daily_picks || [];
      if (!due.length && !picks.length) {
        wrap.classList.add('hidden');
        return;
      }
      wrap.classList.remove('hidden');
      const dueHtml = due.map(it => `
        <div class="review-row due" data-action="open-detail" data-id="${esc(it.id)}">
          <div style="min-width:0;flex:1;">
            <div style="font-size:13.5px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">⏰ ${esc(it.parsed_title || '未命名情报')}</div>
            <div class="sub" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">已到提醒时间 · ${esc(it.summary_tldr || '')}</div>
          </div>
          <div class="row" style="gap:4px;flex-shrink:0;">
            <button class="btn btn-xs btn-primary" data-action="mark-reviewed" data-id="${esc(it.id)}" data-snooze="">✓ 已看</button>
            <button class="btn btn-xs" data-action="mark-reviewed" data-id="${esc(it.id)}" data-snooze="24">明天看</button>
          </div>
        </div>
      `).join('');
      const picksHtml = picks.map(it => {
        const sm = SOURCE_MAP[it.source_type] || SOURCE_MAP.web;
        return `
          <div class="review-row" data-action="open-detail" data-id="${esc(it.id)}">
            <div style="min-width:0;flex:1;">
              <div style="font-size:13.5px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(it.parsed_title || '未命名情报')}</div>
              <div class="sub" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(it.summary_tldr || '')}</div>
            </div>
            <span class="badge ${sm.cls}">${sm.label}</span>
          </div>
        `;
      }).join('');

      const expanded = due.length || wrap.querySelector('details')?.open;
      wrap.innerHTML = `
        <div class="review-rail">
          <details ${expanded ? 'open' : ''}>
            <summary><span class="rail-label">${ebIcon('clock')}${due.length ? `${due.length} 条到期提醒` : '今日回顾'} ${ebIcon('chevron')}</span></summary>
            <div class="rail-feed">
              ${dueHtml}
              <div class="review-picks">${picksHtml}</div>
              <button class="btn btn-xs" data-action="refresh-review">${ebIcon('refresh')} 换一批</button>
            </div>
          </details>
          <button class="rail-flash" data-action="open-flash-review">${ebIcon('cards')} 闪卡速览</button>
        </div>`;
    }

    async function markItemReviewed(itemId, snoozeHours = null, { spacedNext = false, silent = false } = {}) {
      try {
        const body = spacedNext
          ? { clear_reminder: true, spaced_next: true }
          : (snoozeHours ? { clear_reminder: false, snooze_hours: Number(snoozeHours) } : { clear_reminder: true });
        const res = await apiFetch(`/api/v1/items/${encodeURIComponent(itemId)}/reviewed`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        if (!silent) {
          if (spacedNext) {
            const cnt = Number(res?.review_count || 1);
            const days = cnt <= 1 ? 3 : (cnt === 2 ? 7 : (cnt === 3 ? 14 : 30));
            showToast(`🧠 已强化记忆（第 ${cnt} 次），将在 ${days} 天后自动唤醒`);
          } else {
            showToast(snoozeHours ? `⏰ 已延后 ${snoozeHours} 小时再提醒` : '✅ 已标记回顾完成');
          }
        }
        invalidateDetailCache(itemId);
        loadReview(false);
        if (state.currentDetailId === itemId) openDetail(itemId, { silent: true, force: true });
        return res;
      } catch (e) { showToast('❌ ' + e.message); return null; }
    }

    async function loadFacets() {
      try {
        const facets = await tabRead('/api/v1/items/facets', state.tab);
        if (unchanged('facets', facets)) return;
        state.facets = facets;
        renderFacets();
        renderCollectionsNav();
        renderQuarantineBanner();
        const bfBtn = document.getElementById('btnBackfillAuditSettings');
        if (bfBtn) {
          const uCnt = Number(state.facets?.unaudited_count || 0);
          bfBtn.textContent = uCnt > 0 ? `🛡️ 补全历史鉴真 (${uCnt})` : '🛡️ 补全历史鉴真';
        }
      } catch {}
    }

    function renderFacets() {
      if (unchanged('facetPills', [state.facets, state.tagFilter, state.categoryFilter])) return;
      const strip = document.getElementById('facetsStrip');
      const banner = document.getElementById('activeFilterBanner');
      if (strip) {
        const cats = (state.facets?.categories || []).slice(0, 6);
        const tags = (state.facets?.tags || []).slice(0, 8);
        const pills = [
          ...cats.map(c => `<button class="pill ${state.categoryFilter === c.name ? 'active' : ''}" data-action="filter-category" data-val="${esc(c.name)}">${esc(c.name)} · ${c.count}</button>`),
          ...tags.map(t => `<button class="pill ${state.tagFilter === t.name ? 'active' : ''}" data-action="filter-tag" data-val="${esc(t.name)}">#${esc(t.name)}</button>`),
        ];
        strip.innerHTML = pills.join('');
        strip.classList.toggle('hidden', !pills.length);
      }
      if (banner) {
        if (state.tagFilter || state.categoryFilter) {
          banner.classList.remove('hidden');
          const lbl = state.tagFilter ? `标签 #${state.tagFilter}` : `分类「${state.categoryFilter}」`;
          banner.innerHTML = `
            <div class="semantic-banner" style="display:flex;align-items:center;justify-content:space-between;padding:8px 13px;">
              <span>🔖 当前按 <b>${esc(lbl)}</b> 筛选</span>
              <button class="btn btn-xs" data-action="clear-facet-filter">清除筛选 ✕</button>
            </div>
          `;
        } else {
          banner.classList.add('hidden');
          banner.innerHTML = '';
        }
      }
    }

    function setTagFilter(tag) {
      state.tagFilter = state.tagFilter === tag ? null : tag;
      state.categoryFilter = null;
      renderFacets();
      renderReviewCard();
      loadFeed(false);
    }

    function setCategoryFilter(cat) {
      state.categoryFilter = state.categoryFilter === cat ? null : cat;
      state.tagFilter = null;
      renderFacets();
      renderReviewCard();
      loadFeed(false);
    }

    function clearFacetFilter() {
      state.tagFilter = null;
      state.categoryFilter = null;
      renderFacets();
      renderReviewCard();
      loadFeed(false);
    }

    // ==================== Feed & Search ====================
    function signalMeterHtml(score, level) {
      if (score == null || !Number.isFinite(Number(score))) return '';
      const s = Math.max(1, Math.min(5, Math.round(Number(score))));
      const lvlCls = level ? `lvl-${esc(level)}` : '';
      return `<span class="sig-meter s${s} ${lvlCls}" title="AI 鉴真信号强度 ${s}/5">${s}/5</span>`;
    }

    function qualityBadgeHtml(level, score) {
      if (level === 'high') return `<span class="badge b-q-high" title="AI 鉴真信号分 ${Number(score || 4)}/5">精选</span>`;
      if (level === 'low') return `<span class="badge b-q-low" title="AI 鉴真：低质水帖或疑似软广">低质/软广</span>`;
      if (level === 'caution') return `<span class="badge b-q-caution" title="AI 鉴真：存疑或存在风险，建议核实">🔴 存疑高风险</span>`;
      return '';
    }

    function renderFeedCard(it, semanticHit = null) {
      const sm = SOURCE_MAP[it.source_type] || SOURCE_MAP.web;
      const isQ = it.quality_level === 'low' || it.quality_level === 'caution';
      const inQView = state.viewFilter === 'quarantine' && !state.collectionId;
      const isExpanded = state.expandedCollapsedIds && state.expandedCollapsedIds.has(it.id);
      const isSel = Boolean(state.batchMode && state.selectedBatchIds.has(it.id));
      const batchChk = state.batchMode ? '<span class="batch-check" aria-hidden="true">✓</span>' : '';

      // Compact single-row collapsed strip on main feed for flagged low/caution items
      if (isQ && !inQView && !semanticHit && !isExpanded) {
        const isCaution = it.quality_level === 'caution';
        const qLabel = isCaution ? '🔴 存疑' : '🟡 低质';
        const flagChip = (it.red_flags && it.red_flags.length)
          ? `<span class="b-flag ${isCaution ? '' : 'amber'}">${esc(it.red_flags[0])}</span>` : '';
        const reasonTxt = it.verdict_reason ? esc(it.verdict_reason) : (isCaution ? '内容存疑或存在风险' : '低质水帖或疑似软广');
        return `
          <div class="feed-collapsed ${isCaution ? 'q-caution' : 'q-low'} ${isSel ? 'batch-selected' : ''}" data-action="open-detail" data-id="${esc(it.id)}">
            <div class="feed-collapsed-main">
              ${batchChk}
              <span class="badge ${isCaution ? 'b-q-caution' : 'b-q-low'}">${qLabel}</span>
              <span class="feed-collapsed-title">${esc(it.parsed_title || '未命名情报')}</span>
              ${flagChip}
              <span class="feed-collapsed-reason">· ${reasonTxt}</span>
            </div>
            <div class="feed-collapsed-actions">
              <button class="btn btn-xs" data-action="toggle-collapse-card" data-id="${esc(it.id)}" title="在当前列表展开预览">展开</button>
              <button class="btn btn-xs" data-action="set-quality-level" data-id="${esc(it.id)}" data-level="normal" title="人工标记为可信并恢复正常卡片">放行</button>
            </div>
          </div>
        `;
      }

      const liveSt = (it.status === 'pending' || it.status === 'processing') ? state.liveStages?.[it.id] : null;
      const stBadge = liveSt
        ? `<span class="stage-pill" data-live-stage="${esc(it.id)}">⚡ ${esc(liveSt.detail || liveSt.stage)}</span>`
        : (it.status !== 'completed'
            ? `<span class="badge b-${esc(it.status)}" data-live-stage="${esc(it.id)}">${esc(STATUS_MAP[it.status] || it.status)}</span>`
            : '');
      const qBadge = qualityBadgeHtml(it.quality_level, it.signal_score);
      const sigBadge = (it.status === 'completed' || it.status === 'degraded') ? signalMeterHtml(it.signal_score, it.quality_level) : '';
      let tags = '';
      if (!inQView && it.tags?.length) {
        for (const tag of it.tags.slice(0, 3)) {
          const label = esc(tag);
          tags += `<button class="tag" data-action="filter-tag" data-val="${label}">#${label}</button>`;
        }
        tags = `<div class="row feed-tags">${tags}</div>`;
      }
      const thumb = it.thumb_path ? `<img class="feed-thumb" ${mediaReady ? 'src' : 'data-media'}="${mediaUrl(it.thumb_path)}" alt="缩略图" loading="lazy" decoding="async" />` : '';
      const remBadge = it.remind_at ? `<span class="sub" title="稍后提醒：${esc(formatLocalTime(it.remind_at))}">⏰</span>` : '';
      const collapseBackBtn = (isQ && !inQView && isExpanded)
        ? `<button class="btn btn-xs" data-action="toggle-collapse-card" data-id="${esc(it.id)}">收起</button>` : '';
      const reasonHtml = semanticHit && semanticHit.reason
        ? `<div class="semantic-reason">✨ <b>语义匹配（${Number(semanticHit.score || 0)}%）：</b>${esc(semanticHit.reason)}</div>`
        : '';

      let qFootHtml = '';
      if (inQView) {
        const flagClass = it.quality_level === 'caution' ? '' : 'amber';
        const flagsHtml = (it.red_flags || []).slice(0, 4).map(f => `<span class="b-flag ${flagClass}">${esc(f)}</span>`).join('');
        qFootHtml = `
          ${it.verdict_reason ? `<div class="sub" style="margin-top:8px;color:var(--text-soft);">🛡️ ${esc(it.verdict_reason)}</div>` : ''}
          <div class="q-card-foot">
            <div class="row" style="gap:5px;">${flagsHtml || '<span class="sub">无细项标签</span>'}</div>
            <div class="row" style="gap:5px;">
              <button class="btn btn-xs btn-primary" data-action="set-quality-level" data-id="${esc(it.id)}" data-level="normal">✅ 放行</button>
              <button class="btn btn-xs" data-action="audit-item" data-id="${esc(it.id)}">🔄 重鉴真</button>
              <button class="btn btn-xs" data-action="patch-item-archive" data-id="${esc(it.id)}" data-next="1">归档</button>
              <button class="btn btn-xs btn-danger" data-action="delete-item" data-id="${esc(it.id)}">删除</button>
            </div>
          </div>
        `;
      }

      // Avoid whitespace nodes and wrapping a text-only story in an extra flex layout.
      const reading = `<div class="feed-title">${esc(it.parsed_title || '正在解析...')}</div>` +
        `<p class="feed-tldr">${esc(it.summary_tldr || it.error_message || '等待 AI 生成省流摘要...')}</p>` +
        reasonHtml + tags;
      const main = thumb
        ? `<div class="feed-main"><div class="feed-body">${reading}</div>${thumb}</div>` : reading;
      const category = it.category && it.category !== '未分类'
        ? `<span class="sub feed-category">${esc(it.category)}</span>` : '';
      return `<div class="feed-card${isSel ? ' batch-selected' : ''}" role="article" tabindex="0" data-action="open-detail" data-id="${esc(it.id)}">` +
        `<div class="row feed-heading"><div class="row feed-badges">${batchChk}<span class="badge ${sm.cls}">${sm.label}</span>` +
        qBadge + sigBadge + category + stBadge +
        (it.is_read ? '<span class="read-indicator">已读</span>' : '') +
        (it.is_starred ? '<span title="已标星">⭐</span>' : '') + remBadge +
        `</div><div class="row feed-when">${collapseBackBtn}<span class="sub">${esc(formatLocalTime(it.created_at))}</span></div></div>` +
        main + qFootHtml + '</div>';
    }

    // Cards are immutable between renders. A live event or an edit replaces the
    // affected item, while paging keeps the original object references.
    const cardVersions = new WeakMap();

    function cardFlags(item) {
      if (!state.batchMode && !state.expandedCollapsedIds.size && !state.liveStages[item.id]
          && state.viewFilter !== 'quarantine') return '';
      return [
        state.batchMode, state.selectedBatchIds.has(item.id),
        state.expandedCollapsedIds.has(item.id), state.liveStages[item.id]?.detail || state.liveStages[item.id]?.stage,
        state.viewFilter === 'quarantine' && !state.collectionId,
      ].join('|');
    }

    function renderFeedItemsList() {
      const box = document.getElementById('feedList');
      const notice = document.getElementById('feedNotice');
      notice.replaceChildren();
      const items = state.loadedItems;
      const semantic = state.semanticResult;
      if (!items.length) {
        if (box.firstChild) box.replaceChildren();
        return;
      }
      if (semantic) {
        box.innerHTML = semantic.banner + items.map(it => renderFeedCard(it, semantic.hits.get(it.id))).join('');
        return;
      }
      patchOrderedFeed(box, items);
    }

    // Feed metadata is flat apart from small scalar arrays. Reuse the focused DOM
    // when only the visible text changed. Unknown nested fields trigger a full patch.
    function sameFeedItem(before, after, ignoreText = false) {
      if (before === after) return true;
      for (const key in before) {
        if (ignoreText && (key === 'parsed_title' || key === 'summary_tldr' || key === 'error_message')) continue;
        const a = before[key], b = after[key];
        if (a === b) continue;
        if (Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((x, i) => x === b[i])) continue;
        return false;
      }
      for (const key in after) if (!Object.prototype.hasOwnProperty.call(before, key)) return false;
      return true;
    }

    function patchCardText(node, before, after) {
      if (before === after) return true;
      if (!sameFeedItem(before, after, true)) return false;
      if (before.parsed_title === after.parsed_title && before.summary_tldr === after.summary_tldr &&
          before.error_message === after.error_message) return true;
      if (!node.classList.contains('feed-card')) return false;
      const title = node.querySelector('.feed-title'), summary = node.querySelector('.feed-tldr');
      if (!title || !summary) return false;
      if (before.parsed_title !== after.parsed_title) title.textContent = after.parsed_title || '正在解析...';
      if (before.summary_tldr !== after.summary_tldr || before.error_message !== after.error_message) {
        summary.textContent = after.summary_tldr || after.error_message || '等待 AI 生成省流摘要...';
      }
      return true;
    }

    function patchOrderedFeed(box, items) {
      const existing = new Map();
      const retained = new Set(items.map(item => item.id));
      const focused = document.activeElement;
      let restoreFocus = focused && box.contains(focused) ? focused : null;
      let footer = null;
      for (const node of Array.from(box.children)) {
        const version = cardVersions.get(node);
        if (version && retained.has(version.item.id)) existing.set(version.item.id, node);
        else if (node.dataset.feedFooter === footerKey(items.length)) footer = node;
        else node.remove();
      }

      let anchor = box.firstElementChild;
      let i = 0;
      for (; anchor && anchor !== footer && i < items.length; i++) {
        const item = items[i];
        const node = existing.get(item.id);
        const prev = node && cardVersions.get(node);
        const flags = cardFlags(item);
        if (prev && prev.flags === flags && patchCardText(node, prev.item, item)) {
          prev.item = item;
          if (node !== anchor) box.insertBefore(node, anchor);
          anchor = node.nextElementSibling;
          continue;
        }
        anchor.insertAdjacentHTML('beforebegin', renderFeedCard(item).trim());
        const fresh = anchor.previousElementSibling;
        cardVersions.set(fresh, { item, flags });
        if (restoreFocus && node?.contains(restoreFocus)) {
          const action = restoreFocus.dataset.action;
          restoreFocus = action && fresh.querySelector('[data-action="' + CSS.escape(action) + '"]') || fresh;
        }
        if (node === anchor) anchor = anchor.nextElementSibling;
        node?.remove();
      }
      if (footer && i === items.length) {
        const more = footer.firstElementChild;
        if (more?.disabled) {
          more.disabled = false;
          more.textContent = moreLabel(i);
        }
      } else {
        footer?.remove();
        appendFeedTail(box, items, i);
      }
      if (restoreFocus?.isConnected && document.activeElement !== restoreFocus) {
        restoreFocus.focus({preventScroll:true});
      }
    }

    function moreLabel(count) {
      return `加载更多（已显示 ${count} / ${state.total} 条）`;
    }

    function footerKey(count) {
      return `${count}-${state.total}-${state.pageSize}`;
    }

    function appendFeedTail(box, items, i) {
      const count = items.length;
      if (i === count && count >= state.total && state.total <= state.pageSize) return;
      let tail = items.slice(i).map(item => renderFeedCard(item).trim()).join('');
      if (count < state.total) {
        tail += `<div class="load-more-wrap" data-feed-footer="${footerKey(count)}">
          <button class="btn" id="btnLoadMoreFeed" data-action="load-more-feed">${moreLabel(count)}</button>
        </div>`;
      } else if (state.total > state.pageSize) {
        tail += `<div class="sub" data-feed-footer="${footerKey(count)}" style="text-align:center;padding:8px 0 14px;">已全部显示共 ${state.total} 条情报</div>`;
      }
      const last = box.lastElementChild;
      if (last) box.insertAdjacentHTML('beforeend', tail);
      else box.innerHTML = tail;
      let node = last ? last.nextElementSibling : box.firstElementChild;
      for (; i < count; i++) {
        const item = items[i];
        cardVersions.set(node, { item, flags: cardFlags(item) });
        node = node.nextElementSibling;
      }
    }

    function feedFilters(q) {
      const params = new URLSearchParams();
      if (state.collectionId) {
        params.set('collection_id', state.collectionId);
      } else {
        params.set('is_archived', String(state.viewFilter === 'archived'));
        if (state.viewFilter === 'unread') params.set('is_read', 'false');
        if (state.viewFilter === 'starred') params.set('is_starred', 'true');
        if (state.viewFilter === 'quarantine') params.set('quality_scope', state.quarantineSubFilter);
      }
      if (state.trustedOnly && (state.collectionId || state.viewFilter !== 'quarantine')) {
        params.set('quality_scope', 'trusted');
      }
      if (state.sourceFilter !== 'all') params.set('source_type', state.sourceFilter);
      if (state.tagFilter) params.set('tag', state.tagFilter);
      if (state.categoryFilter) params.set('category', state.categoryFilter);
      if (q) params.set('q', q);
      return params;
    }

    function defaultFeed() {
      return !state.collectionId && !state.tagFilter && !state.categoryFilter && !state.trustedOnly
        && state.viewFilter === 'active' && state.sourceFilter === 'all'
        && !document.getElementById('searchInput').value.trim() && !state.semanticResult;
    }

    function rememberFeed() {
      if (defaultFeed()) {
        saveOfflineCache('feed', { items: state.loadedItems.slice(0, state.pageSize), total: state.total });
      }
    }

    function scheduleFeedPoll() {
      clearTimeout(state.pollTimer);
      if (state.tab === 'feed' && !state.semanticResult && !state.sseConnected &&
          state.loadedItems.some(it => it.status === 'pending' || it.status === 'processing')) {
        state.pollTimer = setTimeout(() => loadFeed(false, { isPoll: true }), 4500);
      }
    }

    async function loadFeed(append = false, { isPoll = false, syncTail = false } = {}) {
      clearTimeout(state.pollTimer);
      clearTimeout(state.searchDebounceTimer);
      const seq = ++state.feedSeq;
      const q = document.getElementById('searchInput').value.trim();

      state.feedRequest?.abort();
      const request = new AbortController();
      state.feedRequest = request;
      state.semanticResult = null;
      if (!isPoll) feedReady = false;
      syncGuide();
      Study.syncHome();
      // Marking an unread card can shorten a page. Refill it before advancing.
      const targetPage = append ? state.page + 1 : 1;
      const targetPages = isPoll && !append ? Math.max(1, Math.ceil(state.loadedItems.length / state.pageSize)) : 1;
      const params = feedFilters(q);
      params.set('page_size', String(state.pageSize));

      const loadMoreBtn = document.getElementById('btnLoadMoreFeed');
      if (append && loadMoreBtn) {
        loadMoreBtn.disabled = true;
        loadMoreBtn.textContent = '加载中...';
      }

      const box = document.getElementById('feedList');
      const notice = document.getElementById('feedNotice');
      notice.replaceChildren();
      try {
        const pagePath = page => {
          const pageParams = new URLSearchParams(params);
          pageParams.set('page', String(page));
          return '/api/v1/items?' + pageParams;
        };
        const readPage = page => tabRead(pagePath(page), 'feed', false, request.signal);
        const cached = etags.get(pagePath(targetPage))?.data.value;
        const first = await readPage(targetPage);
        if (seq !== state.feedSeq) return;
        // tabRead returns the cached representation on 304. Only a membership
        // change can shift page boundaries. Explicit writes can affect any page.
        const head = first.items || [];
        if (isPoll && targetPages > 1 && !syncTail && first.total === state.total &&
            head.length === state.pageSize && head.every((item, i) => item.id === state.loadedItems[i].id)) {
          setOfflineMode(false);
          if (first !== cached && !head.every((item, i) => sameFeedItem(state.loadedItems[i], item))) {
            state.loadedItems = head.concat(state.loadedItems.slice(head.length));
            renderFeedItemsList();
            rememberFeed();
          }
          // When SSE is offline, late jobs below page one still need their final status.
          if (!state.sseConnected) {
            for (const item of state.loadedItems.slice(state.pageSize)) {
              if (item.status === 'pending' || item.status === 'processing') queueLiveRefresh(item.id);
            }
          }
          scheduleFeedPoll();
          return;
        }
        const pages = [first];
        const limit = Math.min(targetPages, Math.ceil(first.total / state.pageSize));
        for (let i = 1; i < limit; i += 3) {
          const count = Math.min(3, limit - i);
          pages.push(...await Promise.all(Array.from({length:count}, (_, offset) => readPage(i + offset + 1))));
          if (seq !== state.feedSeq) return;
        }
        setOfflineMode(false);
        const items = pages.flatMap(data => data.items || []);
        state.total = Number(pages[0].total || 0);
        if (append && state.total > 0) {
          const seen = new Set(state.loadedItems.map(x => x.id));
          for (const it of items) {
            if (!seen.has(it.id)) {
              state.loadedItems.push(it);
              seen.add(it.id);
            }
          }
          state.page = targetPage;
        } else {
          state.loadedItems = Array.from(new Map(items.map(it => [it.id, it])).values());
          state.page = Math.max(1, Math.ceil(items.length / state.pageSize));
          rememberFeed();
        }

        feedReady = true;
        if (state.total > 0) guideDismissed = true;
        if (syncGuide()) {
          box.replaceChildren();
          tabRead('/api/v1/settings', 'feed').then(cfg => {
            if (cfg.llm?.text?.is_configured) document.getElementById('guideModel').textContent = '✓ AI 模型已就绪';
          }).catch(() => {});
          return;
        }
        if (!state.loadedItems.length) {
          box.replaceChildren();
          if (q) {
            notice.innerHTML = `<div class="card empty">
              <div style="margin-bottom:10px;">本地关键词未找到与「<b>${esc(q)}</b>」匹配的情报</div>
              <button class="btn btn-ai btn-sm" data-search-expand>✨ 用 AI 语义泛化搜找找看</button>
            </div>`;
          } else if (state.viewFilter === 'unread' && !state.collectionId) {
            notice.innerHTML = '<div class="card empty">没有符合条件的未读内容。<button class="btn btn-sm" data-action="set-view-filter" data-filter="active">返回全部</button></div>';
          } else if (state.viewFilter === 'quarantine' && !state.collectionId) {
            const uCnt = Number(state.facets?.unaudited_count || 0);
            notice.innerHTML = `<div class="card empty">
              <div style="margin-bottom:8px;">🛡️ 当前风险与低质库为空，收藏信息质量都很干净！</div>
              ${uCnt > 0 ? `<button class="btn btn-sm" data-action="audit-backfill">🛡️ 扫描补全 ${uCnt} 条历史旧收藏</button>` : ''}
            </div>`;
          } else {
            notice.innerHTML = `<div class="card empty">这里还是空的，试试投递一条链接、语音速记、截图或 PDF 文档吧！</div>`;
          }
          return;
        }

        renderFeedItemsList();
        scheduleFeedPoll();
      } catch (e) {
        if (seq !== state.feedSeq || e.name === 'AbortError') return;
        if (!append && defaultFeed() && /Failed to fetch|NetworkError/i.test(String(e.message || ''))) {
          setOfflineMode(true);
          const cached = readOfflineCache('feed');
          if (cached && Array.isArray(cached.items) && cached.items.length) {
            state.loadedItems = cached.items;
            state.total = cached.items.length;
            renderFeedItemsList();
            return;
          }
        }
        if (isPoll && state.loadedItems.length) {
          showToast('更新失败，保留上次加载的内容');
        } else if (append) {
          showToast('❌ 加载更多失败：' + e.message);
          renderFeedItemsList();
        } else {
          box.replaceChildren();
          notice.innerHTML = `<div class="card empty">加载失败：${esc(e.message)}</div>`;
        }
      } finally {
        if (request === state.feedRequest) state.feedRequest = null;
      }
    }

    async function runSemanticSearch() {
      clearTimeout(state.pollTimer);
      const q = document.getElementById('searchInput').value.trim();
      if (!q) return showToast('请先输入搜索词或大白话描述');
      Study.syncHome();

      clearTimeout(state.searchDebounceTimer);
      const seq = ++state.feedSeq;
      state.feedRequest?.abort();
      const request = new AbortController();
      state.feedRequest = request;
      state.loadedItems = [];
      state.total = 0;
      state.semanticResult = { hits: new Map(), banner: '' };
      const btn = document.getElementById('btnSemanticSearch');
      const box = document.getElementById('feedList');
      const notice = document.getElementById('feedNotice');
      notice.replaceChildren();
      box.replaceChildren();
      btn.disabled = true;
      btn.textContent = '检索中…';
      notice.innerHTML = '<div class="card empty">🧠 AI 正在结合同义词与语义全库检索，请稍候...</div>';

      try {
        const params = feedFilters(q);
        params.set('limit', '20');
        const res = await apiFetch('/api/v1/items/semantic-search?' + params.toString(), { signal: request.signal });
        if (seq !== state.feedSeq) return;
        const hits = res.hits || [];
        const termTags = (res.expanded_terms || []).map(t => `<span class="tag">${esc(t)}</span>`).join(' ');
        const banner = `
          <div class="semantic-banner">
            <div class="row" style="justify-content:space-between;">
              <div>
                <b>${res.used_ai ? '✨ AI 语义泛化搜索结果' : '🔍 本地泛化回退结果'}</b>
                <span class="sub" style="margin-left:6px;">共命中 ${hits.length} 条</span>
              </div>
              <button class="btn btn-xs" data-search-reset>返回列表</button>
            </div>
            ${res.fallback_note ? `<div class="sub" style="color:var(--amber);margin-top:6px;">⚠️ ${esc(res.fallback_note)}</div>` : ''}
            ${termTags ? `<div class="row" style="margin-top:8px;gap:5px;"><span class="sub">联想词：</span>${termTags}</div>` : ''}
          </div>
        `;
        state.loadedItems = hits.map(hit => hit.item);
        state.total = hits.length;
        state.page = 1;
        state.semanticResult = { hits: new Map(hits.map(hit => [hit.item.id, hit])), banner };
        if (!hits.length) {
          notice.innerHTML = banner + `<div class="card empty">未找到与「${esc(q)}」语义相关的情报</div>`;
          return;
        }
        renderFeedItemsList();
      } catch (e) {
        if (seq !== state.feedSeq) return;
        notice.innerHTML = `<div class="card empty">AI 语义搜失败：${esc(e.message)}</div>`;
      } finally {
        if (request === state.feedRequest) state.feedRequest = null;
        btn.disabled = false;
        btn.innerHTML = ebIcon('spark') + '语义搜';
      }
    }

    function clearSearchAndReload() {
      document.getElementById('searchInput').value = '';
      loadFeed(false);
    }
