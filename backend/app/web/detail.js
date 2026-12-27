    // ==================== Item Detail Modal + Edit + Snapshot + Lightbox + Chat ====================
    function buildQualityAuditHtml(d) {
      const qa = d.quality_audit;
      const lvl = d.quality_level || (qa && qa.quality_level) || null;
      if (!qa && !lvl) {
        if (d.status === 'pending' || d.status === 'processing') return '';
        return `
          <div class="audit-panel" style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:9px 13px;">
            <span class="sub">🛡️ 该历史收藏尚未执行第 2 阶段 AI 鉴真与批判审视</span>
            <button class="btn btn-xs" data-action="audit-item" data-id="${esc(d.id)}">立即鉴真</button>
          </div>
        `;
      }

      const score = Number(d.signal_score || qa?.signal_score || 3);
      const verdict = (qa && qa.verdict_reason) || d.verdict_reason || '';
      const flags = (qa && Array.isArray(qa.red_flags) ? qa.red_flags : (d.red_flags || []));
      const factCheck = (qa && qa.fact_check) || '';
      const counterpoints = (qa && Array.isArray(qa.critical_counterpoints) ? qa.critical_counterpoints : []);
      const safetyWarn = (qa && qa.safety_warning) || '';
      const overrideBadge = d.quality_override ? `<span class="badge b-web">已人工覆写</span>` : '';
      const isCaution = lvl === 'caution';
      const isLow = lvl === 'low';
      const flagCls = isCaution ? '' : 'amber';
      const flagsHtml = flags.length
        ? `<div class="row" style="gap:5px;margin:7px 0;">${flags.map(f => `<span class="b-flag ${flagCls}">${esc(f)}</span>`).join('')}</div>` : '';
      const safetyHtml = safetyWarn
        ? `<div class="audit-safety">🚨 安全警示：${esc(safetyWarn)}</div>` : '';
      const factHtml = factCheck
        ? `<div style="margin-top:7px;"><b>🔬 真伪与依据核查：</b>${esc(factCheck)}</div>` : '';
      const cpHtml = counterpoints.length
        ? `<div style="margin-top:7px;"><b>⚖️ 批判性视角与反驳：</b>${counterpoints.map(c => `<div style="margin-top:4px;padding-left:8px;border-left:2px solid var(--border);">${esc(c)}</div>`).join('')}</div>` : '';

      if (isCaution || isLow) {
        const titleTxt = isCaution ? '🔴 AI 鉴真警示：存疑 / 高风险' : '🟡 AI 鉴真提示：低质水帖 / 疑似软广';
        return `
          <div class="audit-panel ${isCaution ? 'caution' : 'low'}">
            <div class="row" style="justify-content:space-between;margin-bottom:5px;">
              <div class="row" style="gap:6px;">
                <b style="color:${isCaution ? 'var(--red)' : 'var(--amber)'};">${titleTxt}</b>
                <span class="sub">信号分 ${score}/5</span>
                ${overrideBadge}
              </div>
              <button class="btn btn-xs" data-action="audit-item" data-id="${esc(d.id)}">🔄 重鉴真</button>
            </div>
            ${verdict ? `<div style="font-weight:600;margin-bottom:4px;">${esc(verdict)}</div>` : ''}
            ${flagsHtml}
            ${safetyHtml}
            ${factHtml}
            ${cpHtml}
            <div class="row" style="margin-top:10px;padding-top:8px;border-top:1px dashed var(--border);justify-content:flex-end;gap:6px;">
              <button class="btn btn-xs btn-primary" data-action="set-quality-level" data-id="${esc(d.id)}" data-level="normal">✅ 标为可信放行</button>
              <button class="btn btn-xs" data-action="set-quality-level" data-id="${esc(d.id)}" data-level="high">💎 设为高干货</button>
            </div>
          </div>
        `;
      }

      const headTitle = lvl === 'high' ? `💎 高干货 · 信号分 ${score}/5` : `🧠 AI 批判性审视 · 信号分 ${score}/5`;
      return `
        <details class="audit-panel trusted">
          <summary>
            <div class="row" style="gap:6px;min-width:0;flex:1;">
              <b style="color:${lvl === 'high' ? 'var(--green)' : 'var(--text)'};">${headTitle}</b>
              ${overrideBadge}
              ${verdict ? `<span class="sub" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;">· ${esc(verdict)}</span>` : ''}
            </div>
            <span class="sub" style="font-size:11.5px;flex-shrink:0;">展开反方视角 ▾</span>
          </summary>
          <div style="margin-top:8px;padding-top:8px;border-top:1px dashed var(--border);">
            ${flagsHtml}
            ${safetyHtml}
            ${factHtml}
            ${cpHtml || (!factHtml ? '<div class="sub">本次审稿未发现明显逻辑硬伤或风险。</div>' : '')}
            <div class="row" style="margin-top:9px;justify-content:flex-end;gap:6px;">
              <button class="btn btn-xs" data-action="audit-item" data-id="${esc(d.id)}">🔄 重鉴真</button>
              <button class="btn btn-xs" data-action="set-quality-level" data-id="${esc(d.id)}" data-level="low">🟡 移入低质库</button>
              <button class="btn btn-xs" data-action="set-quality-level" data-id="${esc(d.id)}" data-level="caution">🔴 标为存疑</button>
            </div>
          </div>
        </details>
      `;
    }

    let narrationId = 0;
    let speaking = false;

    function updateReadingBar() {
      const d = state.currentDetailObj;
      const bar = document.getElementById('readingBar');
      const visible = d && d.id === state.currentDetailId && !state.detailEditOpen;
      bar.classList.toggle('hidden', !visible);
      if (!visible) return;
      const speech = document.getElementById('btnSpeak');
      const canSpeak = typeof window.EchoBoxNative?.readSummary === 'function'
        || ('speechSynthesis' in window && 'SpeechSynthesisUtterance' in window);
      speech.classList.toggle('hidden', !canSpeak || !(displayedSummary || d.summary_tldr || d.summary_blocks));
      speech.textContent = speaking ? '停止朗读' : '朗读摘要';
      speech.setAttribute('aria-pressed', String(speaking));
      const mark = document.getElementById('btnReadState');
      mark.textContent = d.is_read ? '标为未读' : '标为已读';
      mark.disabled = state.readSaving;
      const next = document.getElementById('btnReadNext');
      const idx = getDetailNavIndex(d.id);
      const hasNext = idx >= 0 && idx + 1 < state.total;
      next.classList.toggle('hidden', !hasNext);
      next.textContent = d.is_read ? '下一篇' : '读完，下一篇';
      next.disabled = state.readSaving;
    }

    function stopNarration() {
      if (!speaking) return;
      speaking = false;
      narrationId++;
      try {
        if (window.EchoBoxNative?.stopReading) window.EchoBoxNative.stopReading();
        else window.speechSynthesis?.cancel();
      } catch { /* Native teardown can finish before the WebView. */ }
      updateReadingBar();
    }

    window.onSummaryReadEnd = (id, success) => {
      if (id !== narrationId || !speaking) return;
      speaking = false;
      updateReadingBar();
      if (!success) showToast('朗读失败，请检查系统语音引擎和语言包');
    };

    function toggleNarration() {
      if (speaking) return stopNarration();
      const d = state.currentDetailObj;
      if (!d || d.id !== state.currentDetailId) return;
      const sb = displayedSummary || d.summary_blocks || {};
      const parts = [d.parsed_title, sb.tldr || (displayedLens === 'default' ? d.summary_tldr : '')];
      for (const block of sb.blocks || []) {
        if (block.type === 'key_points') parts.push(...block.items);
        if (block.type === 'timeline') parts.push(...block.items.map(item => item.summary));
        if (block.type === 'comments_insight') parts.push(...block.items);
        if (block.type === 'entities') parts.push(...block.items.map(e => e.label + '，' + e.value));
        if (block.type === 'note_highlight') parts.push(block.content);
        if (block.type === 'markdown_fallback') parts.push(block.markdown);
      }
      const text = parts.filter(Boolean).join('\n').replace(/[*@#_]/g, ' ').trim();
      if (!text) return showToast('当前条目还没有可朗读的摘要');
      const id = ++narrationId;
      speaking = true;
      updateReadingBar();
      try {
        if (window.EchoBoxNative?.readSummary) {
          window.EchoBoxNative.readSummary(text, id);
        } else {
          const utterance = new SpeechSynthesisUtterance(text);
          utterance.lang = /[一-鿿]/.test(text) ? 'zh-CN' : 'en-US';
          utterance.onend = () => window.onSummaryReadEnd(id, true);
          utterance.onerror = () => window.onSummaryReadEnd(id, false);
          window.speechSynthesis.speak(utterance);
        }
      } catch {
        window.onSummaryReadEnd(id, false);
      }
    }

    function saveReadingPosition() {
      const d = state.currentDetailObj;
      if (!d || d.id !== state.currentDetailId || state.detailEditOpen || state.detailSnapshotOpen) return;
      const body = document.getElementById('modalBody');
      if (body.scrollHeight <= body.clientHeight) return;
      try {
        const positions = JSON.parse(localStorage.getItem('echobox_positions') || '{}');
        delete positions[d.id];
        if (!d.is_read && body.scrollTop > 64) positions[d.id] = Math.round(body.scrollTop);
        const recent = Object.entries(positions).slice(-80);
        localStorage.setItem('echobox_positions', JSON.stringify(Object.fromEntries(recent)));
      } catch {}
    }

    function restoreReadingPosition(d) {
      if (d.is_read) return;
      try {
        const positions = JSON.parse(localStorage.getItem('echobox_positions') || '{}');
        if (positions[d.id]) document.getElementById('modalBody').scrollTop = positions[d.id];
      } catch {}
    }



    async function changeReadState(advance) {
      const d = state.currentDetailObj;
      if (!d || d.id !== state.currentDetailId || state.readSaving) return;
      if (advance && d.is_read) return stepDetail(1);
      const read = !d.is_read;
      const epoch = sessionEpoch;
      state.readSaving = true;
      updateReadingBar();
      try {
        await apiJson('/api/v1/items/batch', 'POST', { item_ids: [d.id], action: read ? 'read' : 'unread' });
        if (epoch !== sessionEpoch) return;
        d.is_read = read;
        if (state.currentDetailObj?.id === d.id) state.currentDetailObj.is_read = read;
        invalidateDetailCache(d.id);
        saveOfflineCache('detail_' + d.id, d);
        const idx = getDetailNavIndex(d.id);
        const nextId = state.loadedItems[idx + 1]?.id;
        const unreadOnly = !state.collectionId && state.viewFilter === 'unread';
        if (idx >= 0) {
          if (read && unreadOnly) {
            state.selectedBatchIds.delete(d.id);
            mutableFeedItems().splice(idx, 1);
            state.page = Math.floor(state.loadedItems.length / state.pageSize);
            state.total = Math.max(0, state.total - 1);
            if (state.semanticResult) {
              state.semanticResult.hits.delete(d.id);
              state.semanticResult.banner = state.semanticResult.banner.replace(/共命中 \d+ 条/, `共命中 ${state.total} 条`);
            }
          } else {
            patchFeedCardsIndexed([{ ...state.loadedItems[idx], is_read: read }]);
          }
          if (read && unreadOnly) {
            renderFeedItemsList();
            rememberFeed();
          }
          if (!state.loadedItems.length && !state.semanticResult) await loadFeed(false);
        } else if (!read && unreadOnly && !state.semanticResult) {
          await loadFeed(false, { isPoll: true, syncTail: true });
        }
        if (state.currentDetailId !== d.id) return;
        if (advance) {
          if (nextId) return openDetail(nextId, { dir: 1 });
          if (!unreadOnly) return stepDetail(1);
          if (idx >= 0 && state.loadedItems.length < state.total) await loadFeed(true);
          if (state.currentDetailId !== d.id) return;
          const next = state.loadedItems[idx];
          if (next) return openDetail(next.id, { dir: 1 });
          closeDetail();
        } else {
          showToast(read ? '已标为已读' : '已移回未读清单');
          updateDetailPager();
        }
      } catch (e) {
        if (epoch === sessionEpoch) showToast('阅读状态保存失败：' + e.message);
      } finally {
        if (epoch === sessionEpoch) {
          state.readSaving = false;
          updateReadingBar();
        }
      }
    }

    state.aiLens ||= 'default';
    state.aiResults ||= new Map();
    if (!(state.aiPending instanceof Map)) state.aiPending = new Map();
    state.auditTimers ||= new Set();
    state.promptStudio ??= null;
    if (!(state.detailPrefetching instanceof Map)) state.detailPrefetching = new Map();
    const detailChatTexts = new Map(), kbChatTexts = new Map(), auditByItem = new Map();
    let replySeq = 0, chatScrollFrame = 0;
    let displayedSummary = null, displayedLens = 'default', currentAiAction = null, displayedChecklist = null;
    let detailGeneration = 0;

    function resetDetailSession() {
      auditByItem.clear();
      detailChatTexts.clear();
      kbChatTexts.clear();
      replySeq = 0;
    }

    function resetDetailView() {
      detailGeneration++;
      cancelAnimationFrame(chatScrollFrame);
      detailChatTexts.clear();
      state.aiLens = displayedLens = 'default';
      displayedSummary = currentAiAction = displayedChecklist = null;
      state.detailSnapshotData = null;
      state._detailLightboxList = [];
      state.detailEditOpen = state.detailSnapshotOpen = false;
      state.detailEditTags = [];
      document.querySelector('#modalBody audio')?.pause();
    }

    function renderDetailView(d) {
      const previous = state.currentDetailObj;
      const first = previous?.id !== d.id || !document.getElementById('detailSummarySlot');
      const changed = (...keys) => first || keys.some(k => !sameResponse(previous[k], d[k]));
      state.currentDetailObj = {...d};
      if (first) {
        document.getElementById('modalBody').innerHTML = `
          <div id="detailHeadingSlot"></div>
          <div id="detailEditSlot"></div>
          <div id="detailSnapshotSlot"></div>
          <div id="detailCollectionsSlot"></div>
          <div id="detailProgressSlot" class="sub" role="status"></div>
          <div id="detailWarningSlot"></div>
          <div id="detailNoteSlot"></div>
          <div id="detailAuditSlot"></div>
          <div id="detailMediaSlot"></div>
          <div id="detailSummarySlot">
            <div id="detailLensBar" class="lens-bar row" role="group" aria-label="摘要视角"></div>
            <div id="detailLensStatus" class="sub" role="status"></div>
            <div id="detailSummaryContent"></div>
          </div>
          <div id="detailAiActionsSlot">
            <div id="detailAiActionsBar" class="ai-actions-bar row"></div>
            <div id="detailAiStatus" class="sub" role="status"></div>
            <div id="detailAiActionPanel" class="ai-action-panel hidden"></div>
          </div>
          <div id="detailTodosSlot"></div>
          <div id="detailChatSlot"></div>
          <div id="detailRelatedSlot"></div>
          <div id="detailToolsSlot"></div>`;
      }
      if (changed('status','source_type','category','quality_level','signal_score','created_at')) renderDetailHeader(d);
      if (changed('status','parsed_title','source_type','tags','remind_at','is_archived','quality_level','has_snapshot','summary_tldr')) {
        renderDetailHeading(d);
      }
      if (!state.detailEditOpen && document.getElementById('detailEditSlot').firstChild) renderDetailEdit(d);
      if (changed('collection_ids')) renderDetailCollections(d);
      if (changed('status','error_message','degraded_reason','parsed_meta')) renderDetailWarning(d);
      if (changed('user_note')) renderDetailNote(d);
      if (changed('quality_audit','quality_override','quality_level','signal_score','verdict_reason','red_flags','status')) {
        const audit = document.getElementById('detailAuditSlot');
        const open = audit.querySelector('details')?.open;
        audit.innerHTML = buildQualityAuditHtml(d);
        if (open && audit.firstElementChild?.matches('details')) audit.firstElementChild.open = true;
        const warning = ['low','caution'].includes(d.quality_level);
        const anchor = document.getElementById(warning ? 'detailMediaSlot' : 'detailTodosSlot');
        if (audit.nextElementSibling !== anchor) anchor.before(audit);
      }
      if (changed('media_path','source_type') || ['gallery','filename','pages','duration_sec','transcript','images_total_found']
          .some(key => !sameResponse(previous?.parsed_meta?.[key], d.parsed_meta?.[key]))) renderDetailMedia(d);
      if (changed('status','available_lenses','summary_blocks','summary_tldr')) {
        const pending = ['pending','processing'].includes(d.status);
        document.getElementById('detailProgressSlot').textContent = pending
          ? '⏳ ' + (state.liveStages[d.id]?.detail || '正在生成摘要，完成后自动更新…') : '';
        if (first || (displayedLens === 'default' && (!pending || d.summary_blocks))) {
          showDetailSummary(d, 'default', d.summary_blocks);
        }
        renderLensBar(d);
      }
      if (changed('related_items')) {
        renderAiActions(d);
        renderDetailRelated(d);
      }
      if (changed('todos')) renderDetailTodos(d);
      if (first) {
        document.getElementById('detailChatSlot').innerHTML = buildItemChatHtml(d);
        scrollChatToEnd();
      } else {
        if (changed('chat_messages') && !state.itemChatSending) refreshChatMessages(d);
        if (changed('summary_blocks')) document.querySelector('#itemChatBox .chat-chips').innerHTML = chatChipsHtml(d);
      }
      if (changed('raw_url','is_starred','is_archived')) renderDetailTools(d);
      if (changed('is_read','summary_blocks','summary_tldr')) updateReadingBar();
      if (first) restoreReadingPosition(d);
    }

    function renderDetailHeader(d) {
      const sm = SOURCE_MAP[d.source_type] || SOURCE_MAP.web;
      document.getElementById('modalHeaderBadges').innerHTML = `
        <span class="badge ${sm.cls}">${sm.label}</span>
        ${qualityBadgeHtml(d.quality_level, d.signal_score)}
        ${d.category && d.category !== '未分类' ? `<span class="sub category-label">${esc(d.category)}</span>` : ''}
        <span class="sub detail-stamp">${esc(formatLocalTime(d.created_at))}</span>
        ${d.status !== 'completed' ? `<span class="badge b-${esc(d.status)}">${esc(STATUS_MAP[d.status] || d.status)}</span>` : ''}
      `;
    }

    function renderDetailHeading(d) {
      let html = `
        <div class="detail-heading">
          <h2 class="detail-title" style="margin:0;flex:1;">${esc(d.parsed_title || '未命名情报')}</h2>
          <div class="row" style="gap:5px;flex-shrink:0;">
            <span class="sub detail-when">${esc(formatLocalTime(d.created_at))}</span>
            ${!Inquiry.isOpen() && !Study.isOpen() && !d.is_archived && ['completed','degraded'].includes(d.status) && !['caution','low'].includes(d.quality_level) && (d.summary_tldr || d.parsed_content || d.raw_text) ? `<button class="btn btn-xs btn-ai ${state.detailEditOpen ? 'hidden' : ''}" data-study="single" data-id="${esc(d.id)}">${ebIcon('book')}研读</button><button class="btn btn-xs ${state.detailEditOpen ? 'hidden' : ''}" data-iq="attach" data-id="${esc(d.id)}">纳入问题</button>` : ''}
            <button class="btn btn-xs ${state.detailEditOpen ? 'btn-primary' : ''}" data-action="toggle-detail-edit">${ebIcon('edit')}编辑</button>
            <button class="btn btn-xs ${state.detailSnapshotOpen ? 'btn-primary' : ''}" data-action="toggle-detail-snapshot" data-id="${esc(d.id)}">${ebIcon('doc')}${d.has_snapshot || d.snapshot_path ? '原文快照' : '原文缓存'}</button>
          </div>
        </div>
      `;

      // Tags bar (clickable to filter) + Remind indicator
      const tagChips = (d.tags || []).map(t => `<button class="tag" data-action="detail-filter-tag" data-val="${esc(t)}">#${esc(t)}</button>`).join(' ');
      const remInfo = d.remind_at
        ? `<span class="badge b-degraded">⏰ 提醒：${esc(formatLocalTime(d.remind_at))}</span>
           <button class="btn btn-xs" data-action="mark-reviewed" data-id="${esc(d.id)}" data-snooze="">✓ 清除提醒</button>`
        : '';
      if (tagChips || remInfo) {
        html += `<div class="row" style="margin-bottom:10px;gap:5px;">${tagChips}${remInfo}</div>`;
      }
      document.getElementById('detailHeadingSlot').innerHTML = html;
    }

    function renderDetailEdit(d) {
      let html = '';
      // Inline Edit Panel
      if (state.detailEditOpen) {
        const editTagsHtml = (state.detailEditTags || []).map((t, idx) =>
          `<span class="tag" style="display:inline-flex;align-items:center;gap:4px;">#${esc(t)} <button type="button" style="border:none;background:none;color:inherit;cursor:pointer;padding:0;font-weight:700;" data-action="edit-remove-tag" data-idx="${idx}">×</button></span>`
        ).join('');
        let localRemindVal = '';
        if (d.remind_at) {
          const dt = new Date(d.remind_at);
          if (!Number.isNaN(dt.getTime())) {
            const pad = n => String(n).padStart(2, '0');
            localRemindVal = `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
          }
        }
        html += `
          <div class="edit-panel">
            <div class="block-head" style="margin-bottom:8px;"><span>✏️ 站内编辑标题 / 标签 / 备注 / 稍后提醒</span></div>
            <div style="margin-bottom:8px;">
              <label class="sub">标题</label>
              <input id="editTitleInput" class="input" style="margin-top:3px;" value="${esc(d.parsed_title || '')}" />
            </div>
            <div class="grid-2" style="margin-bottom:8px;gap:8px;">
              <div>
                <label class="sub">分类</label>
                <input id="editCategoryInput" class="input" style="margin-top:3px;" value="${esc(d.category || '未分类')}" />
              </div>
              <div>
                <label class="sub">⏰ 稍后提醒我看</label>
                <input id="editRemindInput" class="input" type="datetime-local" style="margin-top:3px;" value="${esc(localRemindVal)}" />
              </div>
            </div>
            <div class="row" style="margin-bottom:8px;gap:5px;">
              <span class="sub">快捷提醒：</span>
              <button class="btn btn-xs" data-action="preset-remind" data-preset="tonight">今晚 20:00</button>
              <button class="btn btn-xs" data-action="preset-remind" data-preset="tomorrow">明早 09:00</button>
              <button class="btn btn-xs" data-action="preset-remind" data-preset="3days">3 天后</button>
              <button class="btn btn-xs" data-action="preset-remind" data-preset="weekend">本周末</button>
              <button class="btn btn-xs" data-action="preset-remind" data-preset="clear">清除</button>
            </div>
            <div style="margin-bottom:8px;">
              <label class="sub">标签</label>
              <div class="row" style="margin:4px 0 6px;gap:5px;" id="editTagsList">${editTagsHtml || '<span class="sub">暂无标签</span>'}</div>
              <div class="row" style="gap:6px;">
                <input id="editNewTagInput" class="input" style="flex:1;padding:6px 10px;" placeholder="输入新标签后点添加..." />
                <button class="btn btn-xs" data-action="edit-add-tag">+ 添加标签</button>
              </div>
            </div>
            <div style="margin-bottom:10px;">
              <label class="sub">个人备注</label>
              <textarea id="editNoteInput" class="textarea" style="margin-top:3px;min-height:66px;">${esc(d.user_note || '')}</textarea>
            </div>
            <div class="row" style="justify-content:flex-end;">
              <button class="btn btn-xs" data-action="toggle-detail-edit">取消</button>
              <button class="btn btn-primary btn-xs" data-action="save-detail-edit" data-id="${esc(d.id)}">💾 保存修改</button>
            </div>
          </div>
        `;
      }
      document.getElementById('detailEditSlot').innerHTML = html;
    }

    function renderDetailSnapshot(d) {
      let html = '';
      const lbImages = state._detailLightboxList;
      // Offline Readable Snapshot Panel
      if (state.detailSnapshotOpen) {
        if (!state.detailSnapshotData) {
          html += `<div class="snapshot-box"><div class="sub">⏳ 正在加载站内离线原文快照...</div></div>`;
        } else {
          const sn = state.detailSnapshotData;
          const paras = (Array.isArray(sn.paragraphs) && sn.paragraphs.length ? sn.paragraphs : String(sn.body_text || '').split('\n').filter(Boolean));
          const snGallery = Array.isArray(sn.gallery) ? sn.gallery : [];
          const bodyHtml = paras.map(p => {
            const m = p.match(/^\[配图(\d+)(?::\s*([^\]]*))?\]$/);
            if (m) {
              const gIdx = Number(m[1]) - 1;
              const gObj = snGallery[gIdx];
              const gRel = typeof gObj === 'string' ? gObj : (gObj?.path || '');
              if (gRel) {
                const gUrl = mediaUrl(gRel);
                if (gUrl) {
                  const lbIdx = lbImages.findIndex(x => x.url === gUrl);
                  return `<div style="margin:8px 0;"><img decoding="async" loading="lazy" src="${esc(gUrl)}" data-action="open-lightbox" data-idx="${lbIdx >= 0 ? lbIdx : 0}" style="max-width:100%;max-height:320px;border-radius:10px;border:1px solid var(--border);cursor:zoom-in;" alt="${esc(m[2] || '配图')}" /></div>`;
                }
              }
            }
            return `<p>${esc(p)}</p>`;
          }).join('');
          const snComments = (sn.comments || []).length
            ? `<div style="margin-top:10px;padding-top:10px;border-top:1px dashed var(--border);"><div class="sub" style="font-weight:700;margin-bottom:6px;">💬 快照留存热评</div>${sn.comments.map(c => `<div style="font-size:13px;margin-bottom:4px;">• ${esc(c)}</div>`).join('')}</div>`
            : '';
          html += `
            <div class="snapshot-box">
              <div class="block-head" style="margin-bottom:8px;">
                <span>📖 原文离线快照${sn.fallback_from_parsed ? '（文本缓存）' : '（原帖删帖/404 仍可回看）'}</span>
                <span class="sub">${sn.author ? esc(sn.author) + ' · ' : ''}${esc(formatLocalTime(sn.saved_at))}</span>
              </div>
              ${bodyHtml || '<div class="sub">暂无原文正文</div>'}
              ${snComments}
            </div>
          `;
        }
      }
      document.getElementById('detailSnapshotSlot').innerHTML = html;
    }

    function renderDetailCollections(d) {
      let html = '';
      // 专题合集快速归类条
      if (state.collections.length) {
        const memberSet = new Set(d.collection_ids || []);
        const cPills = state.collections.map(c => {
          const on = memberSet.has(c.id);
          return `<button class="btn btn-xs ${on ? 'btn-primary' : ''}" data-action="toggle-item-col" data-cid="${esc(c.id)}" data-id="${esc(d.id)}" data-member="${on ? '1' : '0'}">${on ? '✓ ' : '+ '}🏷️ ${esc(c.name)}</button>`;
        }).join('');
        html += `<div class="row" style="margin-bottom:10px;gap:6px;"><span class="sub">专题：</span>${cPills}</div>`;
      }
      document.getElementById('detailCollectionsSlot').innerHTML = html;
    }

    function renderDetailWarning(d) {
      let html = '';
      if (d.status === 'failed' || d.status === 'degraded') {
        const apiHint = d.parsed_meta?.api_message ? `（返回：${d.parsed_meta.api_message}）` : '';
        const degradedText = (DEGRADED_MAP[d.degraded_reason] || `部分原始内容受限，已降级总结（${d.degraded_reason || '未知原因'}）`) + apiHint;
        const msg = d.status === 'failed'
          ? `解析失败：${d.error_message || '请检查模型配置后重试'}`
          : degradedText;
        html += `<div class="warn-box"><span>⚠️ ${esc(msg)}</span><button class="btn btn-xs" data-action="retry-item" data-id="${esc(d.id)}" data-reparse="1">重抓并总结</button></div>`;
      }
      document.getElementById('detailWarningSlot').innerHTML = html;
    }

    function renderDetailNote(d) {
      let html = '';
      if (d.user_note) {
        html += `<div class="note-box">📌 <b>我的备注：</b>\n${esc(d.user_note)}</div>`;
      }
      document.getElementById('detailNoteSlot').innerHTML = html;
    }

    function renderDetailMedia(d) {
      let html = '';
      // Build ONE unified filtered Lightbox list & valid gallery list so thumbnail data-idx always matches
      const mUrl = d.media_path ? mediaUrl(d.media_path) : '';
      const lbImages = [];
      const hasPrimaryImage = Boolean(mUrl && d.source_type !== 'document' && d.source_type !== 'voice');
      if (hasPrimaryImage) {
        lbImages.push({ url: mUrl, caption: d.parsed_title || '原图', name: `echobox_${d.id}.webp` });
      }
      const gallery = Array.isArray(d.parsed_meta?.gallery) ? d.parsed_meta.gallery : [];
      const validGallery = [];
      gallery.forEach((g, idx) => {
        const rel = typeof g === 'string' ? g : (g?.path || '');
        const gUrl = rel ? mediaUrl(rel) : '';
        if (!gUrl) return;
        const cap = (typeof g === 'object' && g?.caption) ? g.caption : `配图 ${validGallery.length + 1}`;
        const lbIdx = lbImages.length;
        const entry = { url: gUrl, caption: cap, name: `echobox_${d.id}_${idx + 1}.webp`, lbIdx };
        lbImages.push({ url: entry.url, caption: entry.caption, name: entry.name });
        validGallery.push(entry);
      });
      state._detailLightboxList = lbImages;

      if (d.media_path) {
        if (d.source_type === 'document') {
          const fname = d.parsed_meta?.filename || '原文档';
          const pages = safeInt(d.parsed_meta?.pages);
          const pagesHint = pages ? `（共 ${pages} 页）` : '';
          html += `<div class="block-box" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
            <span style="min-width:0;overflow-wrap:anywhere;">📄 <b>${esc(fname)}</b> <span class="sub">${esc(pagesHint)}</span></span>
            <button class="btn btn-sm btn-primary" data-action="download-doc" data-path="${esc(d.media_path)}" data-name="${esc(fname)}">下载原文档</button>
          </div>`;
        } else if (d.source_type === 'voice') {
          const durTxt = d.parsed_meta?.duration_sec ? `（${Math.round(Number(d.parsed_meta.duration_sec))} 秒）` : '';
          html += `<div class="block-box">
            <div class="block-head"><span>🎙️ 原始语音录音 ${esc(durTxt)}</span><button class="btn btn-xs" data-action="download-doc" data-path="${esc(d.media_path)}" data-name="${esc(d.parsed_meta?.filename || 'voice.m4a')}">下载音频</button></div>
            ${mUrl ? `<audio class="audio-player" controls preload="metadata" src="${esc(mUrl)}"></audio>` : ''}
            ${d.parsed_meta?.transcript ? `<details><summary class="sub" style="cursor:pointer;">查看完整语音转写原文</summary><div style="margin-top:6px;font-size:13.5px;white-space:pre-wrap;">${esc(d.parsed_meta.transcript)}</div></details>` : ''}
          </div>`;
        } else if (hasPrimaryImage) {
          html += `<div style="margin-bottom:12px;"><img src="${esc(mUrl)}" decoding="async" data-action="open-lightbox" data-idx="0" title="点击全屏缩放查看原图" style="max-width:100%;max-height:360px;border-radius:12px;border:1px solid var(--border);cursor:zoom-in;" /></div>`;
        }
      }

      if (validGallery.length) {
        const totalFound = Math.max(validGallery.length, safeInt(d.parsed_meta?.images_total_found || validGallery.length));
        const extraHint = totalFound > validGallery.length ? `（原帖共 ${totalFound} 张，已取前 ${validGallery.length} 张识图）` : '（点击全屏缩放 / 滑切）';
        const cards = validGallery.map(entry =>
          `<button type="button" class="gallery-card" data-action="open-lightbox" data-idx="${entry.lbIdx}" title="查看大图：${esc(entry.caption)}">
            <img class="gallery-img" src="${esc(entry.url)}" alt="${esc(entry.caption)}" loading="lazy" decoding="async" />
            <div class="gallery-cap">${esc(entry.caption)}</div>
          </button>`
        ).join('');
        const gTitle = d.source_type === 'bilibili' ? '🎬 视频关键帧画面' : '🖼️ 文章配图';
        html += `<div class="block-box"><div class="block-head"><span>${gTitle}</span><span class="sub">共 ${validGallery.length} 张 ${esc(extraHint)}</span></div><div class="gallery-grid">${cards}</div></div>`;
      }
      document.getElementById('detailMediaSlot').innerHTML = html;
    }

    function patchDetailTodos(d) {
      if (!d || d.id !== state.currentDetailId) return;
      // The delegated toggle has already patched the checkbox and label optimistically.
      updateCachedDetail(d.id, {todos:d.todos});
    }

    function renderDetailTodos(d) {
      let html = '';
      if (d.todos && d.todos.length) {
        html += `<div class="block-box"><div class="block-head">✅ 关联待办</div>`;
        for (const td of d.todos) {
          html += `<label class="row" style="margin-bottom:6px;cursor:pointer;">
            <input type="checkbox" data-action="toggle-todo" data-id="${esc(td.id)}" data-in-detail="1" ${td.is_completed ? 'checked' : ''} />
            <span style="${td.is_completed ? 'text-decoration:line-through;color:var(--muted);' : ''}">${esc(td.title)} ${td.due_hint ? `<span class="sub">(⏰ ${esc(td.due_hint)})</span>` : ''}</span>
          </label>`;
        }
        html += `</div>`;
      }
      document.getElementById('detailTodosSlot').innerHTML = html;
    }

    function renderDetailRelated(d) {
      let html = '';
      // 历史相关收藏（零成本 FTS5 关联推荐）
      if (d.related_items && d.related_items.length) {
        const relHtml = d.related_items.map(ri => {
          const rsm = SOURCE_MAP[ri.source_type] || SOURCE_MAP.web;
          return `<div class="related-item" data-action="open-detail" data-id="${esc(ri.id)}">
            <div style="min-width:0;">
              <div style="font-size:13.5px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(ri.parsed_title || '未命名情报')}</div>
              <div class="sub" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(ri.summary_tldr || '')}</div>
            </div>
            <span class="badge ${rsm.cls}">${rsm.label}</span>
          </div>`;
        }).join('');
        html += `<div class="block-box"><div class="block-head"><span>🔗 历史相关收藏</span><span class="sub">点击直达关联情报</span></div>${relHtml}</div>`;
      }
      document.getElementById('detailRelatedSlot').innerHTML = html;
    }

    function renderDetailTools(d) {
      let html = '';
      const safeUrl = safeHttpUrl(d.raw_url);
      html += `
        <div class="row" style="margin-top:14px;padding-top:12px;border-top:1px solid var(--border);justify-content:space-between;">
          <div class="row">
            ${safeUrl ? `<a class="btn btn-sm" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">🔗 原链接</a>` : ''}
            <button class="btn btn-sm" data-action="copy-item-md" data-id="${esc(d.id)}">📋 Markdown</button>
            <button class="btn btn-sm" data-action="retry-item" data-id="${esc(d.id)}" data-reparse="1">🔄 重抓</button>
            <button class="btn btn-sm" data-action="retry-item" data-id="${esc(d.id)}" data-reparse="0">🧠 仅重调AI</button>
          </div>
          <div class="row">
            <button class="btn btn-sm" data-action="patch-item-star" data-id="${esc(d.id)}" data-next="${d.is_starred ? '0' : '1'}">${d.is_starred ? '取消标星' : '⭐ 标星'}</button>
            <button class="btn btn-sm" data-action="patch-item-archive" data-id="${esc(d.id)}" data-next="${d.is_archived ? '0' : '1'}">${d.is_archived ? '取消归档' : '📦 归档'}</button>
            <button class="btn btn-danger btn-sm" data-action="delete-item" data-id="${esc(d.id)}">删除</button>
          </div>
        </div>
      `;
      document.getElementById('detailToolsSlot').innerHTML = html;
    }

    const detailLenses = {
      default:'默认', concise:'极简', deep:'深读', study:'学习', action:'行动',
      critical:'批判', chat_minutes:'纪要', translate:'翻译',
    };
    const detailActions = {checklist:'✅ 行动清单', flashcards:'🧠 记忆卡', counter_questions:'❓ 反方追问'};
    const aiKey = (id, kind, name) => id + ':' + kind + ':' + name;

    function renderLensBar(d) {
      const bar = document.getElementById('detailLensBar');
      const available = new Set(d.available_lenses || []);
      const loading = name => state.aiPending.has(aiKey(d.id, 'perspective', name));
      if (!bar.firstChild) {
        bar.innerHTML = Object.entries(detailLenses).map(([name, label]) =>
          `<button type="button" class="lens-chip" data-action="switch-lens" data-id="${esc(d.id)}" data-lens="${name}">${label}<span class="lens-dot hidden" aria-hidden="true"></span></button>`
        ).join('') + `<button type="button" class="btn btn-xs" data-action="regen-lens" data-id="${esc(d.id)}" data-force="1">↻ 重生成</button>`;
      }
      for (const chip of bar.querySelectorAll('.lens-chip')) {
        const name = chip.dataset.lens;
        const active = name === state.aiLens;
        const ready = available.has(name) || state.aiResults.has(aiKey(d.id, 'perspective', name));
        chip.classList.toggle('active', active);
        chip.classList.toggle('loading', loading(name));
        chip.setAttribute('aria-pressed', String(active));
        chip.querySelector('.lens-dot').classList.toggle('hidden', !ready);
      }
      const regenerate = bar.lastElementChild;
      regenerate.dataset.lens = state.aiLens;
      regenerate.classList.toggle('hidden', state.aiLens === 'default');
      regenerate.disabled = loading(state.aiLens);
    }

    function showDetailSummary(d, lens, summary) {
      const sb = summary || {};
      const lead = sb.tldr || (lens === 'default' ? d.summary_tldr : '');
      const content = document.getElementById('detailSummaryContent');
      const html = lead ? `<div class="block-tldr"><div style="font-size:12px;font-weight:700;margin-bottom:4px;">⚡ 一句话省流</div><div style="font-size:14.5px;font-weight:500;">${esc(lead)}</div></div>` : '';
      if (displayedLens !== lens || !sameResponse(displayedSummary, summary)) stopNarration();
      displayedLens = lens;
      displayedSummary = summary;
      content.innerHTML = html + (sb.blocks || []).map(block =>
        renderBlockHtml(block, d.parsed_meta?.bvid || '', d.parsed_meta?.youtube_id || '', d.parsed_meta?.page)).join('');
      if (!reduceMotion.matches) content.animate?.([{opacity:0.7}, {opacity:1}], {duration:130});
    }

    function requestDetailAi(id, kind, name, force, readOnly = false) {
      const key = aiKey(id, kind, name);
      if (state.aiPending.has(key)) return state.aiPending.get(key);
      const lens = kind === 'perspective';
      const path = '/api/v1/items/' + encodeURIComponent(id) + (lens ? '/perspectives/' + name : '/ai-actions');
      const epoch = sessionEpoch;
      const request = (readOnly
        ? apiFetch(path)
        : apiJson(path, 'POST', lens ? {force} : force ? {action:name, force:true} : {action:name})
      ).then(result => {
        if (epoch !== sessionEpoch || state.aiPending.get(key) !== request) return null;
        const value = lens ? result.summary : result.data;
        if (!value || (result.status && result.status !== 'completed') ||
            (result.item_id && result.item_id !== id) || (result.lens && result.lens !== name) ||
            (result.action && result.action !== name)) throw new Error('未取得有效结果，请稍后重试');
        state.aiResults.delete(key);
        state.aiResults.set(key, value);
        if (state.aiResults.size > 64) state.aiResults.delete(state.aiResults.keys().next().value);
        return value;
      }).catch(error => {
        if (epoch !== sessionEpoch || state.aiPending.get(key) !== request) return null;
        throw error;
      }).finally(() => {
        if (state.aiPending.get(key) === request) state.aiPending.delete(key);
      });
      state.aiPending.set(key, request);
      return request;
    }

    async function switchDetailLens(itemId, lens, force = false, readOnly = false) {
      const d = state.currentDetailObj;
      if (d?.id !== itemId || !Object.hasOwn(detailLenses, lens)) return;
      const generation = detailGeneration;
      const status = document.getElementById('detailLensStatus');
      const key = aiKey(itemId, 'perspective', lens);
      if (state.aiLens === lens && state.aiPending.has(key) && status.textContent) return state.aiPending.get(key).catch(() => {});
      state.aiLens = lens;
      status.textContent = '';
      try {
        let summary = lens === 'default' ? d.summary_blocks : !force && state.aiResults.get(key);
        if (lens !== 'default' && !summary) {
          const request = requestDetailAi(itemId, 'perspective', lens, force, readOnly);
          status.textContent = (readOnly ? '正在更新「' : '正在生成「') + detailLenses[lens] + '」摘要…';
          renderLensBar(d);
          summary = await request;
          if (!summary || generation !== detailGeneration || state.aiLens !== lens) return;
        }
        status.textContent = '';
        showDetailSummary(state.currentDetailObj, lens, summary);
        if (!d.summary_tldr && !d.summary_blocks) updateReadingBar();
      } catch (error) {
        if (generation !== detailGeneration || state.aiLens !== lens) return;
        state.aiLens = displayedLens;
        status.textContent = '暂未切换视角，' + error.message;
      } finally {
        if (generation === detailGeneration) renderLensBar(state.currentDetailObj);
      }
    }

    function handleDetailAiReady(event) {
      const id = event.item_id, name = event.action || event.lens;
      const action = event.result_kind === 'action' || Object.hasOwn(detailActions, name);
      if (!id || !name || name === 'default') return;
      const key = aiKey(id, action ? 'action' : 'perspective', name);
      state.aiResults.delete(key);
      // The server publishes before completing the initiating HTTP request.
      if (state.aiPending.has(key) || state.currentDetailObj?.id !== id ||
          !document.getElementById('detailModal').classList.contains('open')) return;
      if (!action && state.aiLens === name) switchDetailLens(id, name, false, true);
    }

    function renderAiActions(d) {
      const bar = document.getElementById('detailAiActionsBar');
      bar.innerHTML = Object.entries(detailActions).map(([name, label]) =>
        `<button type="button" class="ai-action-chip" data-action="run-ai-action" data-id="${esc(d.id)}" data-kind="${name}">${label}</button>`
      ).join('') + (d.related_items?.length
        ? `<button type="button" class="ai-action-chip" data-action="compare-related" data-mode="comparison" data-id="${esc(d.id)}">📊 与相关收藏对比</button>` : '');
      updateAiActionButtons(d.id);
    }

    function updateAiActionButtons(id) {
      document.querySelectorAll('#detailAiActionsBar [data-kind]').forEach(button => {
        const name = button.dataset.kind;
        button.classList.toggle('active', name === currentAiAction);
        button.classList.toggle('loading', state.aiPending.has(aiKey(id, 'action', name)));
        button.setAttribute('aria-pressed', String(name === currentAiAction));
      });
    }

    function renderAiPanel(id, kind, data) {
      const panel = document.getElementById('detailAiActionPanel');
      let html = '';
      displayedChecklist = kind === 'checklist' ? data.items : null;
      if (kind === 'checklist') {
        html = (data.items || []).map((step, i) => `
          <div style="margin:8px 0;overflow-wrap:anywhere">
            <b>${i + 1}. ${esc(step.title)}</b>
            ${step.prerequisite ? `<div class="sub">前提 · ${esc(step.prerequisite)}</div>` : ''}
            ${step.done_when ? `<div class="sub">完成标准 · ${esc(step.done_when)}</div>` : ''}
            <button type="button" class="btn btn-xs" data-action="add-action-todo" data-id="${esc(id)}" data-idx="${i}">+ 加为待办</button>
          </div>`).join('');
      } else if (kind === 'flashcards') {
        html = (data.cards || []).map(card => `
          <button type="button" class="flashcard-item" data-action="flip-flashcard" style="width:100%;text-align:left;overflow-wrap:anywhere">
            <span class="fc-front">${esc(card.front)}</span>
            <span class="fc-hint"> · 点按翻面</span>
            <span class="fc-back">${esc(card.back)}
              ${card.quote ? `<span class="fc-quote" style="display:block">${esc(card.source_ref || '原文')} · “${esc(card.quote)}”</span>` : ''}
            </span>
          </button>`).join('');
      } else {
        html = (data.questions || []).map(q => `
          <div style="margin:8px 0;overflow-wrap:anywhere">
            <button type="button" class="chat-chip" data-action="quick-item-chat" data-id="${esc(id)}" data-q="${esc(q.question)}">追问 · ${esc(q.question)}</button>
            ${q.why ? `<div>${esc(q.why)}</div>` : ''}
            ${q.verification ? `<div class="sub">如何验证 · ${esc(q.verification)}</div>` : ''}
          </div>`).join('');
      }
      panel.innerHTML = html || '<div class="sub">当前材料没有可展示的内容。</div>';
      panel.classList.remove('hidden');
    }

    async function runDetailAiAction(itemId, actionKind, force = false) {
      const d = state.currentDetailObj;
      if (d?.id !== itemId) return;
      if (!Object.hasOwn(detailActions, actionKind)) return;
      const generation = detailGeneration;
      currentAiAction = actionKind;
      const status = document.getElementById('detailAiStatus');
      try {
        let data = !force && state.aiResults.get(aiKey(itemId, 'action', actionKind));
        if (!data) {
          const request = requestDetailAi(itemId, 'action', actionKind, force);
          status.textContent = '正在生成' + detailActions[actionKind] + '…';
          updateAiActionButtons(itemId);
          data = await request;
          if (!data || generation !== detailGeneration || currentAiAction !== actionKind) return;
        }
        status.textContent = '';
        renderAiPanel(itemId, actionKind, data);
      } catch (error) {
        if (generation === detailGeneration && currentAiAction === actionKind) status.textContent = error.message;
      } finally {
        if (generation === detailGeneration) updateAiActionButtons(itemId);
      }
    }

    async function addAiActionTodo(el) {
      const id = el.dataset.id;
      const step = displayedChecklist?.[Number(el.dataset.idx)];
      if (!step?.title || el.disabled || state.currentDetailId !== id) return;
      const epoch = sessionEpoch;
      el.disabled = true;
      try {
        await createDetailTodo(id, {
          title:step.title.slice(0, 300), priority:step.priority || 'normal',
          due_hint:step.due_hint || null, due_date:step.due_date || null,
        });
        if (epoch === sessionEpoch) el.textContent = '✓ 已添加';
      } catch (error) {
        if (epoch !== sessionEpoch) return;
        el.disabled = false;
        showToast('添加待办失败，' + error.message);
      }
    }

    function getDetailNavIndex(itemId = state.currentDetailId) {
      return itemId && state.feedIndex.has(itemId) ? feedPosition(itemId) : -1;
    }

    function updateDetailPager() {
      const wrap = document.getElementById('modalPagerWrap');
      const idxEl = document.getElementById('detailPagerIdx');
      const btnPrev = document.getElementById('btnDetailPrev');
      const btnNext = document.getElementById('btnDetailNext');
      if (!wrap || !idxEl || !btnPrev || !btnNext) return;
      const idx = getDetailNavIndex();
      const loadedLen = (state.loadedItems || []).length;
      const totalCount = Math.max(loadedLen, Number(state.total || 0));
      if (idx < 0 || totalCount <= 1) {
        wrap.classList.add('hidden');
        return;
      }
      wrap.classList.remove('hidden');
      idxEl.textContent = `${idx + 1} / ${totalCount}`;
      btnPrev.disabled = idx <= 0;
      btnNext.disabled = idx >= totalCount - 1;
    }

    function fetchDetailItem(id) {
      const inFlight = state.detailPrefetching.get(id);
      if (inFlight) return inFlight;
      const epoch = sessionEpoch;
      const request = apiFetch('/api/v1/items/' + encodeURIComponent(id) + '?include_content=false')
        .then(d => {
          if (epoch !== sessionEpoch || state.detailPrefetching.get(id) !== request) return null;
          if (!d || d.id !== id) throw new Error('详情与请求的条目不匹配');
          _lruSet(state.detailCache, id, d, 60);
          return d;
        }).finally(() => {
          if (state.detailPrefetching.get(id) === request) state.detailPrefetching.delete(id);
        });
      state.detailPrefetching.set(id, request);
      return request;
    }

    function prefetchDetail(id) {
      if (!id || !state.token || document.hidden || !navigator.onLine || navigator.connection?.saveData) return;
      const cached = state.detailCache.get(id);
      if (cached && Date.now() - cached.ts < 60000) return;
      if (state.detailPrefetching.has(id)) return state.detailPrefetching.get(id);
      if (state.detailPrefetching.size >= 2) return;
      const request = fetchDetailItem(id);
      request.then(d => {
        if (d?.thumb_path && mediaReady && !navigator.connection?.saveData) {
          const thumbUrl = mediaUrl(d.thumb_path);
          if (thumbUrl) {
            const image = new Image();
            image.decoding = 'async';
            image.src = thumbUrl;
          }
        }
      }).catch(() => {});
      return request;
    }

    function prefetchDetailNeighbors(itemId) {
      const idx = getDetailNavIndex(itemId);
      if (idx < 0) return;
      prefetchDetail(state.loadedItems[idx + 1]?.id);
      prefetchDetail(state.loadedItems[idx - 1]?.id);
    }

    function scheduleDetailPoll(id) {
      clearTimeout(state.detailPollTimer);
      const generation = detailGeneration;
      state.detailPollTimer = setTimeout(() => {
        if (generation !== detailGeneration || state.currentDetailId !== id) return;
        if (document.hidden) return scheduleDetailPoll(id);
        openDetail(id, {silent:true, force:true});
      }, state.sseConnected ? 12000 : 3000);
    }

    async function stepDetail(delta) {
      if (!state.currentDetailId || state.detailPagingBusy) return false;
      const generation = detailGeneration;
      const idx = getDetailNavIndex();
      if (idx < 0) return false;
      let nextIdx = idx + delta;
      if (nextIdx < 0) {
        showToast('已是第一条情报');
        return false;
      }
      if (nextIdx >= state.loadedItems.length) {
        if (state.loadedItems.length < Number(state.total || 0)) {
          state.detailPagingBusy = true;
          try {
            showToast('⏳ 正在加载下一页情报...');
            await loadFeed(true);
          } finally {
            state.detailPagingBusy = false;
          }
          if (generation !== detailGeneration) return false;
          nextIdx = getDetailNavIndex() + delta;
          if (nextIdx >= state.loadedItems.length) {
            showToast('已是最后一条情报');
            return false;
          }
        } else {
          showToast('已是最后一条情报');
          return false;
        }
      }
      const target = state.loadedItems[nextIdx];
      if (!target || !target.id) return false;
      subtleHaptic();
      openDetail(target.id, { dir: delta > 0 ? 1 : -1 });
      return true;
    }

    async function openDetail(itemId, { silent = false, force = false, dir = 0 } = {}) {
      clearTimeout(state.detailPollTimer);
      state.detailPollTimer = null;
      const reqSeq = ++state.detailReqSeq;
      const switched = state.currentDetailId !== itemId;
      if (switched) {
        saveReadingPosition();
        stopNarration();
        state.currentDetailObj = null;
        updateReadingBar();
        resetDetailView();
      }
      state.currentDetailId = itemId;
      document.body.style.overflow = 'hidden';
      const modalEl = document.getElementById('detailModal');
      const bodyEl = document.getElementById('modalBody');
      modalEl.classList.add('open');
      updateDetailPager();

      // 0ms Instant Cache Hit Path (Zero Loading Flash!)
      const memEntry = !force ? state.detailCache.get(itemId) : null;
      if (memEntry && memEntry.data) {
        if (switched && bodyEl) bodyEl.scrollTop = 0;
        renderDetailView(memEntry.data);
        if (dir !== 0) playGeminiSlideIn(bodyEl, dir);
        prefetchDetailNeighbors(itemId);
        const isPending = memEntry.data.status === 'pending' || memEntry.data.status === 'processing';
        const isStale = Date.now() - memEntry.ts > 60000;
        if (!isPending && !isStale) return;
        // Silently revalidate in background without blanking screen
        silent = true;
      } else if (!silent && !state.currentDetailObj) {
        // Optimistic preview from feed list while full detail loads
        const preview = state.feedIndex.get(itemId);
        if (preview) {
          const sm = SOURCE_MAP[preview.source_type] || SOURCE_MAP.web;
          document.getElementById('modalHeaderBadges').innerHTML = `
            <span class="badge ${sm.cls}">${sm.label}</span>
            ${qualityBadgeHtml(preview.quality_level, preview.signal_score)}
            <span class="sub">${esc(preview.category || '未分类')}</span>
          `;
          bodyEl.innerHTML = `
            <h2 class="detail-title">${esc(preview.parsed_title || '加载中...')}</h2>
            ${preview.summary_tldr ? `<div class="block-tldr"><b>💡 一句话核心</b><div style="margin-top:6px;">${esc(preview.summary_tldr)}</div></div>` : ''}
            <div class="empty" style="padding:20px;">⏳ 正在同步完整图文与知识块...</div>
          `;
        } else {
          document.getElementById('modalHeaderBadges').innerHTML = '';
          bodyEl.innerHTML = '<div class="empty">加载详情中...</div>';
        }
        if (switched && bodyEl) bodyEl.scrollTop = 0;
        if (dir !== 0) playGeminiSlideIn(bodyEl, dir);
      }

      try {
        const d = await fetchDetailItem(itemId);
        if (!d || reqSeq !== state.detailReqSeq || state.currentDetailId !== itemId) return;
        saveOfflineCache('detail_' + itemId, d);
        renderDetailView(d);
        updateDetailPager();
        prefetchDetailNeighbors(itemId);
        if (d.status === 'pending' || d.status === 'processing') scheduleDetailPoll(itemId);
      } catch (e) {
        if (reqSeq !== state.detailReqSeq) return;
        if (state.currentDetailObj?.id === itemId) {
          if (['pending','processing'].includes(state.currentDetailObj.status)) scheduleDetailPoll(itemId);
          return;
        }
        const cached = readOfflineCache('detail_' + itemId);
        if (cached) {
          setOfflineMode(true);
          renderDetailView(cached);
          updateDetailPager();
          showToast('📡 离线模式：已展示本地缓存详情');
          return;
        }
        document.getElementById('modalHeaderBadges').innerHTML = '';
        bodyEl.innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`;
      }
    }

    function toggleDetailEdit() {
      if (!state.currentDetailObj) return;
      state.detailEditOpen = !state.detailEditOpen;
      if (state.detailEditOpen) {
        state.detailEditTags = [...(state.currentDetailObj.tags || [])];
      }
      renderDetailEdit(state.currentDetailObj);
      document.querySelector('#detailHeadingSlot [data-action="toggle-detail-edit"]')?.classList.toggle('btn-primary', state.detailEditOpen);
      document.querySelectorAll('#detailHeadingSlot [data-study], #detailHeadingSlot [data-iq]').forEach(
        button => button.classList.toggle('hidden', state.detailEditOpen));
      updateReadingBar();
    }

    function applyRemindPreset(preset) {
      const inp = document.getElementById('editRemindInput');
      if (!inp) return;
      if (preset === 'clear') { inp.value = ''; return; }
      const d = new Date();
      if (preset === 'tonight') {
        if (d.getHours() >= 20) d.setDate(d.getDate() + 1);
        d.setHours(20, 0, 0, 0);
      } else if (preset === 'tomorrow') {
        d.setDate(d.getDate() + 1);
        d.setHours(9, 0, 0, 0);
      } else if (preset === '3days') {
        d.setDate(d.getDate() + 3);
        d.setHours(10, 0, 0, 0);
      } else if (preset === 'weekend') {
        const diff = (6 - d.getDay() + 7) % 7 || 7;
        d.setDate(d.getDate() + diff);
        d.setHours(10, 0, 0, 0);
      }
      const pad = n => String(n).padStart(2, '0');
      inp.value = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
    }

    async function saveDetailEdit(itemId) {
      const title = (document.getElementById('editTitleInput')?.value || '').trim();
      const category = (document.getElementById('editCategoryInput')?.value || '').trim();
      const userNote = (document.getElementById('editNoteInput')?.value || '').trim();
      const remLocal = (document.getElementById('editRemindInput')?.value || '').trim();
      const payload = {
        parsed_title: title || undefined,
        category: category || '未分类',
        tags: state.detailEditTags || [],
        user_note: userNote,
      };
      if (remLocal) {
        const dt = new Date(remLocal);
        if (!Number.isNaN(dt.getTime())) payload.remind_at = dt.toISOString().replace(/\.\d{3}Z$/, 'Z');
      } else {
        payload.clear_remind_at = true;
      }
      const ok = await patchItem(itemId, payload, { silentToast: true });
      if (ok) {
        if (state.currentDetailId === itemId && state.detailEditOpen) toggleDetailEdit();
        showToast('✅ 已保存修改');
        loadFacets();
        loadReview(false);
      }
    }

    async function toggleDetailSnapshot(itemId) {
      if (!state.currentDetailObj) return;
      state.detailSnapshotOpen = !state.detailSnapshotOpen;
      const generation = detailGeneration;
      const button = document.querySelector('#detailHeadingSlot [data-action="toggle-detail-snapshot"]');
      button?.classList.toggle('btn-primary', state.detailSnapshotOpen);
      renderDetailSnapshot(state.currentDetailObj);
      if (state.detailSnapshotOpen && !state.detailSnapshotData) {
        try {
          const snap = await apiFetch(`/api/v1/items/${encodeURIComponent(itemId)}/snapshot`);
          if (generation === detailGeneration && state.currentDetailId === itemId) {
            state.detailSnapshotData = snap;
            if (state.detailSnapshotOpen) renderDetailSnapshot(state.currentDetailObj);
          }
        } catch (e) {
          if (generation !== detailGeneration) return;
          state.detailSnapshotOpen = false;
          button?.classList.remove('btn-primary');
          renderDetailSnapshot(state.currentDetailObj);
          showToast('❌ 加载离线快照失败：' + e.message);
        }
      }
    }

    function updateCachedDetail(id, changes) {
      const current = state.currentDetailObj?.id === id;
      const previous = current ? state.currentDetailObj : state.detailCache.get(id)?.data;
      invalidateDetailCache(id);
      if (!previous) return null;
      const d = {...previous, ...changes};
      _lruSet(state.detailCache, id, d, 60);
      saveOfflineCache('detail_' + id, d);
      if (current) state.currentDetailObj = {...d};
      return current ? d : null;
    }

    async function toggleItemCollection(cid, itemId, isMember) {
      if (state.togglingCol) return;
      const epoch = sessionEpoch;
      state.togglingCol = true;
      try {
        await apiJson(`/api/v1/collections/${encodeURIComponent(cid)}/items/${encodeURIComponent(itemId)}`, isMember ? 'DELETE' : 'POST');
        if (epoch !== sessionEpoch) return;
        const item = state.currentDetailObj?.id === itemId ? state.currentDetailObj : state.detailCache.get(itemId)?.data;
        const ids = new Set(item?.collection_ids || []);
        if (isMember) ids.delete(cid);
        else ids.add(cid);
        const d = updateCachedDetail(itemId, {collection_ids:[...ids]});
        if (d) renderDetailCollections(d);
        showToast(isMember ? '已移出专题' : '✅ 已加入专题');
        loadCollections();
        if (state.tab === 'feed' && state.collectionId === cid) loadFeed(false);
      } catch (e) {
        if (epoch === sessionEpoch) showToast('❌ ' + e.message);
      } finally {
        if (epoch === sessionEpoch) state.togglingCol = false;
      }
    }

    function getQuickAskSuggestions(item) {
      const sourceType = item.source_type;
      if (sourceType === 'bilibili') return ['整理成一步步实操步骤', '视频里提到了哪些工具或参数？', '评论区有哪些避坑点？'];
      if (sourceType === 'heybox') return ['总结核心结论，值不值得照做？', '把正文和配图细节展开讲讲', '评论区主要争议是什么？'];
      if (sourceType === 'douyin') return ['提炼核心步骤和关键干货', '视频画面/配图里有哪些重点信息？', '评论区有没有避坑或打假提醒？'];
      if (sourceType === 'github') return ['帮我写一份最快上手安装步骤', '这个项目适合什么场景，有哪些局限？'];
      if (sourceType === 'document') return ['把这份文档整理成核心行动清单', '提取文档里所有关键数字和结论'];
      if (sourceType === 'image') return ['提取截图里全部文字和关键数据', '结合背景帮我解读这张图'];
      return ['给我 3 条可直接落地的行动建议', '用更通俗的话解释核心原理'];
    }

    function renderAssistantBubble(msg, itemId, extraBadge = '') {
      const key = msg.id || 'reply-' + ++replySeq;
      detailChatTexts.set(key, msg.content);
      return `<div class="chat-msg assistant">
        <div class="chat-md">${renderSimpleMarkdown(msg.content)}</div>
        <div class="row" style="margin-top:8px;justify-content:space-between;gap:6px;">
          <span class="sub" style="font-size:11px;">${esc(formatLocalTime(msg.created_at))}${extraBadge}</span>
          <div class="row" style="gap:4px;">
            <button class="btn btn-xs" data-action="copy-chat-reply" data-message-id="${esc(key)}">复制</button>
            <button class="btn btn-xs" data-action="save-reply-note" data-id="${esc(itemId)}" data-message-id="${esc(key)}">📌 存进备注</button>
            <button class="btn btn-xs" data-action="save-reply-todo" data-id="${esc(itemId)}" data-message-id="${esc(key)}">✅ 转待办</button>
          </div>
        </div>
      </div>`;
    }

    function chatChipsHtml(d) {
      const suggestions = d.summary_blocks?.suggested_questions;
      const valid = Array.isArray(suggestions) ? suggestions.filter(q => typeof q === 'string' && q.trim()) : [];
      return (valid.length ? valid : getQuickAskSuggestions(d)).map(q =>
        `<button class="chat-chip" data-action="quick-item-chat" data-id="${esc(d.id)}" data-q="${esc(q)}">✨ ${esc(q)}</button>`
      ).join('');
    }

    function chatMessagesHtml(d) {
      const msgs = d.chat_messages || [];
      detailChatTexts.clear();
      const listHtml = msgs.length
        ? msgs.map(m => m.role === 'user'
            ? `<div class="chat-msg user">${esc(m.content).replace(/\n/g, '<br/>')}</div>`
            : renderAssistantBubble(m, d.id)
          ).join('')
        : '<div class="sub" style="text-align:center;padding:8px 0;">基于完整原文、字幕、热评与配图，随时向 AI 追问细节</div>';

      return listHtml;
    }

    function scrollChatToEnd() {
      const chat = document.getElementById('itemChatList');
      cancelAnimationFrame(chatScrollFrame);
      chatScrollFrame = requestAnimationFrame(() => {
        if (chat?.isConnected) chat.scrollTop = chat.scrollHeight;
      });
    }

    function refreshChatMessages(d) {
      const chat = document.getElementById('itemChatList');
      const bottom = chat.scrollHeight - chat.clientHeight - chat.scrollTop < 30;
      chat.innerHTML = chatMessagesHtml(d);
      document.getElementById('btnClearItemChat').classList.toggle('hidden', !d.chat_messages?.length);
      if (bottom) scrollChatToEnd();
    }

    function buildItemChatHtml(d) {
      const msgs = d.chat_messages || [];
      const hasMedia = (Boolean(d.media_path) && d.source_type === 'image') || (Array.isArray(d.parsed_meta?.gallery) && d.parsed_meta.gallery.length > 0);
      const chips = chatChipsHtml(d);
      const clearBtn = `<button class="btn btn-xs ${msgs.length ? '' : 'hidden'}" id="btnClearItemChat" data-action="clear-item-chat" data-id="${esc(d.id)}">清空对话</button>`;
      const imgToggle = hasMedia
        ? `<label class="row sub" style="gap:5px;font-size:12px;cursor:pointer;">
            <input type="checkbox" id="chatIncludeImages" ${d.source_type === 'image' ? 'checked' : ''} />
            🖼️ 带原图/配图追问（问“图/画面”时也会自动附带）
          </label>`
        : '';
      const listHtml = chatMessagesHtml(d);
      return `
        <div class="chat-box" id="itemChatBox">
          <div class="block-head" style="margin-bottom:8px;">
            <span>🤖 追问 AI（围绕这条情报多轮对话）</span>
            ${clearBtn}
          </div>
          <div class="chat-list" id="itemChatList">${listHtml}</div>
          <div class="chat-chips">${chips}</div>
          <div class="row" style="align-items:stretch;">
            <input id="itemChatInput" data-item-id="${esc(d.id)}" class="input" style="flex:1;background:var(--card);" placeholder="针对这条内容继续追问..." />
            <button class="btn btn-ai" id="btnSendItemChat" data-action="send-item-chat" data-id="${esc(d.id)}">发送</button>
          </div>
          ${imgToggle ? `<div style="margin-top:8px;">${imgToggle}</div>` : ''}
        </div>
      `;
    }

    async function copyChatReply(btn) {
      try {
        await copyTextToClipboard(kbChatTexts.get(btn.dataset.kbMessageId) ?? detailChatTexts.get(btn.dataset.messageId) ?? '');
        showToast('📋 已复制 AI 回答');
      } catch (e) { showToast('❌ ' + e.message); }
    }

    async function saveReplyToNote(itemId, btn) {
      const reply = (detailChatTexts.get(btn.dataset.messageId) || '').trim();
      if (!reply) return;
      const prev = (state.currentDetailObj && state.currentDetailObj.id === itemId ? (state.currentDetailObj.user_note || '') : '').trim();
      const snippet = reply.slice(0, 600);
      const merged = prev ? `${prev}\n---\n[AI 追问沉淀]\n${snippet}` : `[AI 追问沉淀]\n${snippet}`;
      const ok = await patchItem(itemId, { user_note: merged }, { silentToast: true });
      if (ok) showToast('📌 已沉淀到我的备注！');
    }

    async function createDetailTodo(itemId, payload) {
      const todo = await apiJson('/api/v1/todos', 'POST', { ...payload, item_id: itemId });
      const item = state.currentDetailObj?.id === itemId ? state.currentDetailObj : state.detailCache.get(itemId)?.data;
      const updated = updateCachedDetail(itemId, {todos:[...(item?.todos || []), todo]});
      if (updated) renderDetailTodos(updated);
      if (state.tab === 'todos') loadTodos();
      try { window.EchoBoxNative?.refreshWidgets?.(); } catch {}
    }

    async function saveReplyToTodo(itemId, btn) {
      const raw = (detailChatTexts.get(btn.dataset.messageId) || '').trim();
      const defaultTitle = raw.split('\n').map(x => x.replace(/^[-*#\d.\s]+/, '').trim()).find(Boolean) || '跟进这项内容';
      const title = await openInputDialog({
        title: '✅ 转为关联待办',
        placeholder: '输入待办标题',
        defaultValue: defaultTitle.slice(0, 80),
        confirmText: '添加待办',
      });
      if (!title || !title.trim()) return;
      try {
        await createDetailTodo(itemId, {title:title.trim()});
        showToast('✅ 已转为关联待办');
      } catch (e) { showToast('❌ ' + e.message); }
    }

    async function sendItemChat(itemId, presetText = null) {
      if (state.itemChatSending || state.currentDetailId !== itemId) return;
      const epoch = sessionEpoch, generation = detailGeneration;
      const input = document.getElementById('itemChatInput');
      const btn = document.getElementById('btnSendItemChat');
      const listEl = document.getElementById('itemChatList');
      const chatBox = document.getElementById('itemChatBox');
      const text = (presetText !== null ? presetText : (input?.value || '')).trim();
      if (!text) return showToast('请输入想追问的问题');

      const imgCb = document.getElementById('chatIncludeImages');
      let includeImages = null;
      if (imgCb) {
        if (state.currentDetailObj?.source_type === 'image') {
          includeImages = Boolean(imgCb.checked);
        } else {
          includeImages = imgCb.checked ? true : null;
        }
      }

      state.itemChatSending = true;
      const typedBefore = presetText === null ? text : null;
      if (input && presetText === null) input.value = '';
      if (input) input.disabled = true;
      if (btn) { btn.disabled = true; btn.textContent = '思考中...'; }
      chatBox?.querySelectorAll('.chat-chip').forEach(c => { c.disabled = true; });

      let userEl = null;
      let thinkingEl = null;
      if (listEl) {
        if (!listEl.querySelector('.chat-msg')) listEl.innerHTML = '';
        userEl = document.createElement('div');
        userEl.className = 'chat-msg user';
        userEl.innerHTML = esc(text).replace(/\n/g, '<br/>');
        thinkingEl = document.createElement('div');
        thinkingEl.className = 'chat-msg assistant';
        thinkingEl.textContent = '⏳ AI 正在结合原文思考...';
        listEl.appendChild(userEl);
        listEl.appendChild(thinkingEl);
        listEl.scrollTop = listEl.scrollHeight;
      }

      try {
        const res = await apiJson(`/api/v1/items/${encodeURIComponent(itemId)}/chat`, 'POST', { message: text, include_images: includeImages });
        if (epoch !== sessionEpoch) return;
        if (generation !== detailGeneration) {
          invalidateDetailCache(itemId);
          return;
        }
        const messages = state.currentDetailObj.chat_messages || [];
        updateCachedDetail(itemId, {chat_messages:[...messages, res.user_message || {role:'user', content:text}, res.assistant_message]});
        const nearEnd = listEl && listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight < 32;
        if (thinkingEl && thinkingEl.isConnected) {
          const vBadge = res.used_vision ? '<span class="sub" style="margin-left:6px;">🖼️ 已看图</span>' : '';
          thinkingEl.outerHTML = renderAssistantBubble(res.assistant_message, itemId, vBadge);
        }
        document.getElementById('btnClearItemChat')?.classList.remove('hidden');
        if (nearEnd) scrollChatToEnd();
      } catch (e) {
        if (generation !== detailGeneration) return;
        thinkingEl?.remove();
        userEl?.remove();
        if (typedBefore && input && input.isConnected && !input.value) input.value = typedBefore;
        showToast('❌ ' + e.message);
      } finally {
        if (epoch !== sessionEpoch) return;
        state.itemChatSending = false;
        if (generation !== detailGeneration) return;
        const curBtn = document.getElementById('btnSendItemChat');
        const curInput = document.getElementById('itemChatInput');
        document.getElementById('itemChatBox')?.querySelectorAll('.chat-chip').forEach(c => { c.disabled = false; });
        if (curBtn) { curBtn.disabled = false; curBtn.textContent = '发送'; }
        if (curInput) {
          curInput.disabled = false;
          if (window.innerWidth > 820 && state.currentDetailId === itemId) curInput.focus();
        }
      }
    }

    async function clearItemChat(itemId) {
      if (state.itemChatSending || !confirm('确认清空这条情报的 AI 追问对话记录？')) return;
      const epoch = sessionEpoch;
      try {
        await apiJson(`/api/v1/items/${encodeURIComponent(itemId)}/chat`, 'DELETE');
        const d = updateCachedDetail(itemId, {chat_messages:[]});
        if (d) refreshChatMessages(d);
        showToast('🗑️ 对话记录已清空');
      } catch (e) { if (epoch === sessionEpoch) showToast('❌ ' + e.message); }
    }

    // ==================== Global Knowledge Base Chat ====================
    function renderKbBubble(m) {
      if (m.role === 'user') {
        return `<div class="chat-msg user">${esc(m.content).replace(/\n/g, '<br/>')}</div>`;
      }
      const key = m.id || 'kb-' + ++replySeq;
      kbChatTexts.set(key, m.content);
      const cites = (m.cited_items || []).map((c, idx) =>
        c.id
          ? `<button class="cite-chip" data-action="open-detail" data-id="${esc(c.id)}">[${idx + 1}] ${esc((c.title || '未命名').slice(0, 26))} ↗</button>`
          : `<span class="cite-chip" style="opacity:0.6;cursor:default;">[${idx + 1}] ${esc((c.title || '已删除').slice(0, 26))}</span>`
      ).join('');
      return `<div class="chat-msg assistant">
        <div class="chat-md">${renderSimpleMarkdown(m.content)}</div>
        ${cites ? `<div class="row" style="margin-top:9px;gap:6px;"><span class="sub" style="font-size:11.5px;">溯源收藏：</span>${cites}</div>` : ''}
        <div class="row" style="margin-top:7px;justify-content:space-between;">
          <span class="sub" style="font-size:11px;">${esc(formatLocalTime(m.created_at))}</span>
          <button class="btn btn-xs" data-action="copy-chat-reply" data-kb-message-id="${esc(key)}">复制回答</button>
        </div>
      </div>`;
    }

    async function loadKbChat() {
      const box = document.getElementById('kbChatList');
      try {
        const msgs = await tabRead('/api/v1/kb/chat', 'kb');
        if (unchanged('KbChat', msgs)) return;
        kbChatTexts.clear();
        if (!msgs.length) {
          box.innerHTML = '<div class="empty">你好！我可以同时翻阅你收藏的全部 B站视频、小黑盒攻略、GitHub 项目、PDF 文档与截图，直接向我提问吧。</div>';
          return;
        }
        box.innerHTML = msgs.map(renderKbBubble).join('');
        requestAnimationFrame(() => { if (state.tab === 'kb') box.scrollTop = box.scrollHeight; });
      } catch (e) {
        if (e.name === 'AbortError' || !state.token || signatures.has('KbChat')) return;

        box.innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`;
      }
    }

    async function sendKbQuestion(presetText = null) {
      if (state.kbChatSending) return;
      const input = document.getElementById('kbInput');
      const btn = document.getElementById('btnSendKb');
      const box = document.getElementById('kbChatList');
      const text = (presetText !== null ? presetText : (input?.value || '')).trim();
      if (!text) return showToast('请输入你想问整个知识库的问题');

      const colId = document.getElementById('kbCollectionSelect').value || null;
      const srcType = document.getElementById('kbSourceSelect').value || null;
      signatures.delete('KbChat');
      const epoch = sessionEpoch;
      state.kbChatSending = true;
      document.getElementById('btnClearKb').disabled = true;
      const typedBefore = presetText === null ? text : null;
      if (input && presetText === null) input.value = '';
      if (input) input.disabled = true;
      btn.disabled = true;
      btn.textContent = '召回思考中...';
      document.querySelectorAll('#tab-kb .chat-chip').forEach(c => { c.disabled = true; });

      if (!box.querySelector('.chat-msg')) box.innerHTML = '';
      const userEl = document.createElement('div');
      userEl.className = 'chat-msg user';
      userEl.innerHTML = esc(text).replace(/\n/g, '<br/>');
      const thinkingEl = document.createElement('div');
      thinkingEl.className = 'chat-msg assistant';
      thinkingEl.textContent = '🧠 正在跨收藏检索并融合多条资料，请稍候...';
      box.appendChild(userEl);
      box.appendChild(thinkingEl);
      box.scrollTop = box.scrollHeight;

      try {
        const includeQuarantined = Boolean(document.getElementById('kbIncludeQuarantined')?.checked);
        const res = await apiJson('/api/v1/kb/chat', 'POST', {
          message: text,
          collection_id: colId,
          source_type: srcType,
          include_quarantined: includeQuarantined,
        });
        if (thinkingEl.isConnected) thinkingEl.outerHTML = renderKbBubble(res.assistant_message);
        box.scrollTop = box.scrollHeight;
      } catch (e) {
        if (epoch !== sessionEpoch) return;
        thinkingEl.remove();
        userEl.remove();
        if (typedBefore && input && !input.value) input.value = typedBefore;
        showToast('❌ ' + e.message);
      } finally {
        if (epoch !== sessionEpoch) return;
        state.kbChatSending = false;
        document.getElementById('btnClearKb').disabled = false;
        btn.disabled = false;
        btn.textContent = '提问知识库';
        if (input) input.disabled = false;
        document.querySelectorAll('#tab-kb .chat-chip').forEach(c => { c.disabled = false; });
      }
    }

    async function clearKbChat() {
      if (state.kbChatSending) return showToast('正在生成回答，请稍候再清空');
      if (!confirm('确认清空全局知识库对话记录？')) return;
      try {
        await apiJson('/api/v1/kb/chat', 'DELETE');
        showToast('🗑️ 已清空');
        loadKbChat();
      } catch (e) { showToast('❌ ' + e.message); }
    }

    function renderBlockHtml(blk, fallbackBvid, fallbackYtId = '', page = 1) {
      const title = esc(blk.title || '分块详情');
      if (blk.type === 'key_points') {
        const rows = (blk.items || []).map((pt, i) =>
          `<div class="kp-item"><span class="kp-num">${i + 1}</span><span class="kp-text">${esc(pt)}</span><button type="button" class="kp-pin-btn" data-action="pin-key-point" data-pt="${esc(pt)}" title="一键钉选此金句到我的备注">📌</button></div>`
        ).join('');
        return `<div class="block-box"><div class="block-head">📌 ${title}</div>${rows}</div>`;
      }
      if (blk.type === 'timeline') {
        const bvid = blk.bvid || fallbackBvid;
        const ytId = blk.youtube_id || fallbackYtId;
        const rows = (blk.items || []).map(it => {
          const tSec = safeInt(it.time_sec);
          const part = Number.isSafeInteger(page) && page >= 2 ? 'p=' + safeInt(page) + '&' : '';
          const href = bvid
            ? `https://www.bilibili.com/video/${encodeURIComponent(bvid)}?${part}t=${tSec}`
            : (ytId ? `https://youtu.be/${encodeURIComponent(ytId)}?t=${tSec}` : '#');
          const chip = (bvid || ytId)
            ? `<a class="tl-chip" href="${esc(href)}" target="_blank" rel="noopener noreferrer" title="点击空降该秒数">${esc(it.time_label || '00:00')} ↗</a>`
            : `<span class="tl-chip">${esc(it.time_label || '00:00')}</span>`;
          return `<div class="tl-row">${chip}<span>${esc(it.summary)}</span></div>`;
        }).join('');
        const jumpHint = bvid ? '点击时间空降 B站' : (ytId ? '点击时间空降 YouTube' : '时间轴');
        return `<div class="block-box"><div class="block-head"><span>📺 ${title}</span><span class="sub">${jumpHint}</span></div>${rows}</div>`;
      }
      if (blk.type === 'comments_insight') {
        const items = (blk.items || []).map(c => `<div style="margin-bottom:6px;font-size:13.5px;">• ${esc(c)}</div>`).join('');
        const sent = blk.sentiment ? `<span class="badge b-degraded">${esc(blk.sentiment)}</span>` : '';
        return `<div class="block-box"><div class="block-head"><span>💬 ${title}</span>${sent}</div>${items}</div>`;
      }
      if (blk.type === 'entities') {
        const chips = (blk.items || []).map(e => `<span class="entity-chip"><b>${esc(e.label)}：</b>${esc(e.value)}</span>`).join('');
        return `<div class="block-box"><div class="block-head">🏷️ ${title}</div><div>${chips}</div></div>`;
      }
      if (blk.type === 'note_highlight') {
        return `<div class="note-box"><b>💡 ${title}</b><div style="margin-top:6px;">${esc(blk.content)}</div></div>`;
      }
      return `<div class="block-box"><div class="block-head">${title}</div><div class="chat-md">${renderSimpleMarkdown(blk.markdown || '')}</div></div>`;
    }

    function closeDetail() {
      saveReadingPosition();
      stopNarration();
      clearTimeout(state.detailPollTimer);
      state.detailPollTimer = null;
      state.detailReqSeq++;
      document.getElementById('detailModal')?.classList.remove('open');
      document.body.style.overflow = '';
      state.currentDetailId = null;
      state.currentDetailObj = null;
      resetDetailView();
      document.getElementById('modalBody').replaceChildren();
      updateReadingBar();
      if (Study.isOpen()) Study.resume();
      if (Inquiry.isOpen()) Inquiry.resume();
    }

    async function patchItem(id, patch, { silentToast = false } = {}) {
      const epoch = sessionEpoch;
      try {
        Study.invalidate();
        const updated = await apiJson('/api/v1/items/' + encodeURIComponent(id), 'PATCH', patch);
        if (epoch !== sessionEpoch) return false;
        if (!silentToast) showToast('✅ 状态已更新');
        invalidateDetailCache(id);
        _lruSet(state.detailCache, id, updated, 60);
        saveOfflineCache('detail_' + id, updated);
        const noteOnly = Object.keys(patch).length === 1 && 'user_note' in patch;
        const starOnly = Object.keys(patch).length === 1 && 'is_starred' in patch;
        if (state.currentDetailId === id) {
          state.detailReqSeq++;
          if (noteOnly && state.currentDetailObj) {
            state.currentDetailObj = {...state.currentDetailObj, user_note:updated.user_note, updated_at:updated.updated_at};
            renderDetailNote(state.currentDetailObj);
          } else renderDetailView(updated);
        }
        if (noteOnly || (starOnly && (state.collectionId || state.viewFilter !== 'starred'))) {
          const item = state.feedIndex.get(id);
          if (item) patchFeedCardsIndexed([{...item, ...patch, updated_at:updated.updated_at}]);
        } else {
          loadFacets();
          loadFeed(false, { isPoll:true, syncTail:true });
        }
        return true;
      } catch (e) {
        if (epoch === sessionEpoch) showToast('❌ ' + e.message);
        return false;
      }
    }

    async function setItemQualityLevel(id, level) {
      const ok = await patchItem(id, { quality_level: level, quality_override: true }, { silentToast: true });
      if (ok) {
        const msgMap = {
          normal: '✅ 已放行并恢复为正常条目',
          high: '💎 已设为高干货并放行',
          low: '🟡 已移入「风险与低质库」',
          caution: '🔴 已标为存疑高风险并移入隔离库',
        };
        showToast(msgMap[level] || '✅ 评级已更新');
        loadReview(false);
      }
    }

    function cancelAuditRefresh(id) {
      const timer = auditByItem.get(id);
      if (timer == null) return;
      clearTimeout(timer);
      state.auditTimers.delete(timer);
      auditByItem.delete(id);
    }

    function scheduleAuditRefresh(id = null) {
      cancelAuditRefresh(id);
      const epoch = sessionEpoch;
      const timer = setTimeout(() => {
        cancelAuditRefresh(id);
        if (epoch !== sessionEpoch || !state.token) return;
        if (id) {
          invalidateDetailCache(id);
          if (state.feedIndex.has(id)) queueLiveRefresh(id);
          if (state.currentDetailId === id) openDetail(id, {silent:true, force:true});
        } else {
          // Historical audit jobs may not emit a terminal stage. Recheck just the visible page.
          for (const item of state.loadedItems.slice(0, state.pageSize)) {
            if (!item.quality_level) queueLiveRefresh(item.id);
          }
        }
        scheduleSecondaryRefresh();
      }, state.sseConnected ? 12000 : 4500);
      auditByItem.set(id, timer);
      state.auditTimers.add(timer);
    }

    async function auditSingleItem(id) {
      const epoch = sessionEpoch;
      try {
        await apiJson(`/api/v1/items/${encodeURIComponent(id)}/audit`, 'POST');
        showToast('🛡️ 已提交第 2 阶段 AI 鉴真，几秒后自动刷新...');
        scheduleAuditRefresh(id);
      } catch (e) { if (epoch === sessionEpoch) showToast('❌ ' + e.message); }
    }

    async function triggerAuditBackfill() {
      const epoch = sessionEpoch;
      try {
        const res = await apiJson('/api/v1/items/audit-backfill', 'POST');
        showToast(res.queued > 0 ? `🛡️ ${res.message}` : `✅ ${res.message}`);
        if (res.queued > 0) scheduleAuditRefresh();
      } catch (e) { if (epoch === sessionEpoch) showToast('❌ ' + e.message); }
    }

    async function archiveQuarantineItems(level = 'low') {
      const label = level === 'all' ? '全部风险与低质' : (level === 'caution' ? '存疑高风险' : '软广低质');
      if (!confirm(`确认批量归档当前「${label}」条目？（归档后可在已归档中找回）`)) return;
      try {
        const res = await apiJson('/api/v1/items/quarantine/archive', 'POST', { level });
        showToast(`📦 已批量归档 ${Number(res.archived || 0)} 条`);
        loadFacets();
        loadFeed(false);
      } catch (e) { showToast('❌ ' + e.message); }
    }

    function toggleCollapseCard(id) {
      if (!state.expandedCollapsedIds) state.expandedCollapsedIds = new Set();
      if (state.expandedCollapsedIds.has(id)) state.expandedCollapsedIds.delete(id);
      else state.expandedCollapsedIds.add(id);
      const item = state.feedIndex.get(id);
      if (item) patchFeedCardsIndexed([item]);
    }

    async function retryItem(id, reparse) {
      const epoch = sessionEpoch;
      try {
        await apiJson(`/api/v1/items/${encodeURIComponent(id)}/retry`, 'POST', { reparse });
        if (epoch !== sessionEpoch) return;
        invalidateDetailCache(id);
        if (!reparse && state.currentDetailId === id && state.currentDetailObj) {
          state.currentDetailObj.status = 'pending';
          document.getElementById('detailProgressSlot').textContent = '⏳ 已提交重新总结，完成后自动更新…';
          scheduleDetailPoll(id);
          queueLiveRefresh(id);
          return;
        }
        showToast('🔄 已重新提交处理，几秒后自动刷新');
        if (state.currentDetailId === id) closeDetail();
        loadFeed(false);
      } catch (e) { if (epoch === sessionEpoch) showToast('❌ ' + e.message); }
    }

    function summaryMarkdown(d, summary) {
      const lines = ['# ' + (summary.title || d.parsed_title || detailLenses[displayedLens]), summary.tldr];
      for (const block of summary.blocks || []) {
        if (block.title) lines.push('## ' + block.title);
        if (block.content || block.markdown) lines.push(block.content || block.markdown);
        for (const it of block.items || []) {
          const text = typeof it === 'string' ? it : it.summary ? [it.time_label, it.summary].filter(Boolean).join(' ') :
            [it.label, it.value].filter(Boolean).join(' · ');
          if (text) lines.push('- ' + text);
        }
      }
      return lines.filter(Boolean).join('\n\n');
    }

    async function copyItemMd(id) {
      try {
        const d = state.currentDetailObj;
        const md = d?.id === id && displayedLens !== 'default' && displayedSummary
          ? summaryMarkdown(d, displayedSummary)
          : await apiFetch(`/api/v1/items/${encodeURIComponent(id)}/export`);
        await copyTextToClipboard(md);
        showToast('📋 已复制 Markdown');
      } catch (e) { showToast('❌ ' + e.message); }
    }

    async function deleteItem(id) {
      if (!confirm('确认删除这条情报及关联图片/文档？')) return;
      try {
        await apiJson('/api/v1/items/' + encodeURIComponent(id), 'DELETE');
        showToast('🗑️ 已删除');
        invalidateDetailCache(id);
        cancelAuditRefresh(id);
        tabSnapshots.delete('detail_' + id);
        if (state.currentDetailId === id) closeDetail();
        const pos = feedPosition(id);
        if (pos >= 0) {
          mutableFeedItems().splice(pos, 1);
          state.selectedBatchIds.delete(id);
          state.total = Math.max(0, state.total - 1);
          renderFeedItemsList();
          rememberFeed();
        }
        loadCollections();
        loadFacets();
        loadFeed(false);
      } catch (e) { showToast('❌ ' + e.message); }
    }

    // ==================== Fullscreen Image Lightbox (Pinch-Zoom + Swipe + Save Original) ====================
    function _applyLightboxTransform() {
      const img = document.getElementById('lightboxImg');
      if (!img) return;
      img.style.transform = `translate3d(${state.lightboxTx}px, ${state.lightboxTy}px, 0) scale(${state.lightboxScale})`;
    }

    function _renderLightboxSlide() {
      const imgs = state.lightboxImages || [];
      if (!imgs.length) return;
      const idx = Math.max(0, Math.min(imgs.length - 1, state.lightboxIdx));
      state.lightboxIdx = idx;
      state.lightboxScale = 1;
      state.lightboxTx = 0;
      state.lightboxTy = 0;
      const cur = imgs[idx];
      const imgEl = document.getElementById('lightboxImg');
      if (imgEl) {
        imgEl.src = cur.url;
        imgEl.alt = cur.caption || '原图';
      }
      const ctr = document.getElementById('lightboxCounter');
      if (ctr) ctr.textContent = `${idx + 1} / ${imgs.length}`;
      const cap = document.getElementById('lightboxCaption');
      if (cap) cap.textContent = cur.caption || '';
      document.getElementById('lightboxPrev')?.classList.toggle('hidden', imgs.length <= 1);
      document.getElementById('lightboxNext')?.classList.toggle('hidden', imgs.length <= 1);
      _applyLightboxTransform();
    }

    function openLightbox(images, startIdx = 0) {
      if (!Array.isArray(images) || !images.length) return;
      const requestedIdx = Number.isFinite(Number(startIdx)) ? Math.trunc(Number(startIdx)) : 0;
      const valid = [];
      let mappedIdx = -1;
      images.forEach((img, i) => {
        if (!img || typeof img.url !== 'string' || !img.url) return;
        if (i === requestedIdx) mappedIdx = valid.length;
        valid.push(img);
      });
      if (!valid.length) return;
      state.lightboxImages = valid;
      state.lightboxIdx = mappedIdx >= 0 ? mappedIdx : Math.max(0, Math.min(valid.length - 1, requestedIdx));
      document.getElementById('lightboxModal')?.classList.add('open');
      _renderLightboxSlide();
    }

    function closeLightbox() {
      document.getElementById('lightboxModal')?.classList.remove('open');
      state.lightboxScale = 1;
      state.lightboxTx = 0;
      state.lightboxTy = 0;
    }

    function stepLightbox(delta) {
      const imgs = state.lightboxImages || [];
      if (imgs.length <= 1) return;
      state.lightboxIdx = (state.lightboxIdx + delta + imgs.length) % imgs.length;
      _renderLightboxSlide();
    }

    function toggleLightboxZoom() {
      if (state.lightboxScale > 1.05) {
        state.lightboxScale = 1;
        state.lightboxTx = 0;
        state.lightboxTy = 0;
      } else {
        state.lightboxScale = 2.4;
      }
      _applyLightboxTransform();
    }

    function saveCurrentLightboxImage() {
      const cur = (state.lightboxImages || [])[state.lightboxIdx];
      if (!cur) return;
      downloadProtectedFile(cur.url, cur.name || 'echobox_image.webp');
    }
