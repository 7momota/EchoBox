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
      speech.classList.toggle('hidden', !canSpeak || !(d.summary_tldr || d.summary_blocks));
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
      if (window.EchoBoxNative?.stopReading) window.EchoBoxNative.stopReading();
      else window.speechSynthesis?.cancel();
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
      const sb = d.summary_blocks || {};
      const parts = [d.parsed_title, sb.tldr || d.summary_tldr];
      for (const block of sb.blocks || []) {
        if (block.type === 'key_points') parts.push(...block.items);
        if (block.type === 'timeline') parts.push(...block.items.map(item => item.summary));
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
      const token = state.token;
      state.readSaving = true;
      updateReadingBar();
      try {
        await apiFetch('/api/v1/items/batch', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ item_ids: [d.id], action: read ? 'read' : 'unread' }),
        });
        if (token !== state.token) return;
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
            state.loadedItems.splice(idx, 1);
            state.page = Math.floor(state.loadedItems.length / state.pageSize);
            state.total = Math.max(0, state.total - 1);
            if (state.semanticResult) {
              state.semanticResult.hits.delete(d.id);
              state.semanticResult.banner = state.semanticResult.banner.replace(/共命中 \d+ 条/, `共命中 ${state.total} 条`);
            }
          } else {
            state.loadedItems[idx] = { ...state.loadedItems[idx], is_read: read };
          }
          renderFeedItemsList();
          rememberFeed();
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
        showToast('阅读状态保存失败：' + e.message);
      } finally {
        state.readSaving = false;
        updateReadingBar();
      }
    }

    function renderDetailView(d) {
      const firstRender = state.currentDetailObj?.id !== d.id;
      state.currentDetailObj = {...d};
      updateReadingBar();
      const sm = SOURCE_MAP[d.source_type] || SOURCE_MAP.web;
      document.getElementById('modalHeaderBadges').innerHTML = `
        <span class="badge ${sm.cls}">${sm.label}</span>
        ${qualityBadgeHtml(d.quality_level, d.signal_score)}
        ${d.category && d.category !== '未分类' ? `<span class="sub category-label">${esc(d.category)}</span>` : ''}
        <span class="sub detail-stamp">${esc(formatLocalTime(d.created_at))}</span>
        ${d.status !== 'completed' ? `<span class="badge b-${esc(d.status)}">${esc(STATUS_MAP[d.status] || d.status)}</span>` : ''}
      `;

      // Build unified Lightbox image list for this item
      const lbImages = [];
      if (d.media_path && d.source_type === 'image') {
        lbImages.push({ url: mediaUrl(d.media_path), caption: d.parsed_title || '原图', name: `echobox_${d.id}.webp` });
      }
      const gallery = Array.isArray(d.parsed_meta?.gallery) ? d.parsed_meta.gallery : [];
      gallery.forEach((g, idx) => {
        const rel = typeof g === 'string' ? g : (g?.path || '');
        if (!rel) return;
        const cap = (typeof g === 'object' && g?.caption) ? g.caption : `配图 ${idx + 1}`;
        lbImages.push({ url: mediaUrl(rel), caption: cap, name: `echobox_${d.id}_${idx + 1}.webp` });
      });
      state._detailLightboxList = lbImages;

      let html = `
        <div class="detail-heading">
          <h2 class="detail-title" style="margin:0;flex:1;">${esc(d.parsed_title || '未命名情报')}</h2>
          <div class="row" style="gap:5px;flex-shrink:0;">
            <span class="sub detail-when">${esc(formatLocalTime(d.created_at))}</span>
            ${!Inquiry.isOpen() && !Study.isOpen() && !state.detailEditOpen && !d.is_archived && ['completed','degraded'].includes(d.status) && !['caution','low'].includes(d.quality_level) && (d.summary_tldr || d.parsed_content || d.raw_text) ? `<button class="btn btn-xs btn-ai" data-study="single" data-id="${esc(d.id)}">${ebIcon('book')}研读</button><button class="btn btn-xs" data-iq="attach" data-id="${esc(d.id)}">纳入问题</button>` : ''}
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
                const lbIdx = lbImages.findIndex(x => x.url === mediaUrl(gRel));
                return `<div style="margin:8px 0;"><img src="${mediaUrl(gRel)}" data-action="open-lightbox" data-idx="${lbIdx >= 0 ? lbIdx : 0}" style="max-width:100%;max-height:320px;border-radius:10px;border:1px solid var(--border);cursor:zoom-in;" alt="${esc(m[2] || '配图')}" /></div>`;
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

      // 专题合集快速归类条
      if (state.collections.length) {
        const memberSet = new Set(d.collection_ids || []);
        const cPills = state.collections.map(c => {
          const on = memberSet.has(c.id);
          return `<button class="btn btn-xs ${on ? 'btn-primary' : ''}" data-action="toggle-item-col" data-cid="${esc(c.id)}" data-id="${esc(d.id)}" data-member="${on ? '1' : '0'}">${on ? '✓ ' : '+ '}🏷️ ${esc(c.name)}</button>`;
        }).join('');
        html += `<div class="row" style="margin-bottom:10px;gap:6px;"><span class="sub">专题：</span>${cPills}</div>`;
      }

      if (d.status === 'failed' || d.status === 'degraded') {
        const apiHint = d.parsed_meta?.api_message ? `（返回：${d.parsed_meta.api_message}）` : '';
        const degradedText = (DEGRADED_MAP[d.degraded_reason] || `部分原始内容受限，已降级总结（${d.degraded_reason || '未知原因'}）`) + apiHint;
        const msg = d.status === 'failed'
          ? `解析失败：${d.error_message || '请检查模型配置后重试'}`
          : degradedText;
        html += `<div class="warn-box"><span>⚠️ ${esc(msg)}</span><button class="btn btn-xs" data-action="retry-item" data-id="${esc(d.id)}" data-reparse="1">重抓并总结</button></div>`;
      }

      if (d.user_note) {
        html += `<div class="note-box">📌 <b>我的备注：</b>\n${esc(d.user_note)}</div>`;
      }

      const isQuarantinedDetail = d.quality_level === 'caution' || d.quality_level === 'low';
      const auditHtml = buildQualityAuditHtml(d);
      if (isQuarantinedDetail && auditHtml) {
        html += auditHtml;
      }

      if (d.media_path) {
        const mUrl = mediaUrl(d.media_path);
        if (d.source_type === 'document') {
          const fname = d.parsed_meta?.filename || '原文档';
          const pagesHint = d.parsed_meta?.pages ? `（共 ${d.parsed_meta.pages} 页）` : '';
          html += `<div class="block-box" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
            <span style="min-width:0;overflow-wrap:anywhere;">📄 <b>${esc(fname)}</b> <span class="sub">${esc(pagesHint)}</span></span>
            <button class="btn btn-sm btn-primary" data-action="download-doc" data-path="${esc(d.media_path)}" data-name="${esc(fname)}">下载原文档</button>
          </div>`;
        } else if (d.source_type === 'voice') {
          const durTxt = d.parsed_meta?.duration_sec ? `（${Math.round(Number(d.parsed_meta.duration_sec))} 秒）` : '';
          html += `<div class="block-box">
            <div class="block-head"><span>🎙️ 原始语音录音 ${esc(durTxt)}</span><button class="btn btn-xs" data-action="download-doc" data-path="${esc(d.media_path)}" data-name="${esc(d.parsed_meta?.filename || 'voice.m4a')}">下载音频</button></div>
            <audio class="audio-player" controls preload="metadata" src="${mUrl}"></audio>
            ${d.parsed_meta?.transcript ? `<details><summary class="sub" style="cursor:pointer;">查看完整语音转写原文</summary><div style="margin-top:6px;font-size:13.5px;white-space:pre-wrap;">${esc(d.parsed_meta.transcript)}</div></details>` : ''}
          </div>`;
        } else {
          html += `<div style="margin-bottom:12px;"><img src="${mUrl}" decoding="async" data-action="open-lightbox" data-idx="0" title="点击全屏缩放查看原图" style="max-width:100%;max-height:360px;border-radius:12px;border:1px solid var(--border);cursor:zoom-in;" /></div>`;
        }
      }

      if (gallery.length) {
        const totalFound = Number(d.parsed_meta?.images_total_found || gallery.length);
        const extraHint = totalFound > gallery.length ? `（原帖共 ${totalFound} 张，已取前 ${gallery.length} 张识图）` : '（点击全屏缩放 / 滑切）';
        const baseOffset = (d.media_path && d.source_type === 'image') ? 1 : 0;
        const cards = gallery.map((g, idx) => {
          const rel = typeof g === 'string' ? g : (g?.path || '');
          if (!rel) return '';
          const cap = (typeof g === 'object' && g?.caption) ? g.caption : `配图 ${idx + 1}`;
          const gUrl = mediaUrl(rel);
          return `<button type="button" class="gallery-card" data-action="open-lightbox" data-idx="${baseOffset + idx}" title="查看大图：${esc(cap)}">
            <img class="gallery-img" src="${gUrl}" alt="${esc(cap)}" loading="lazy" decoding="async" />
            <div class="gallery-cap">${esc(cap)}</div>
          </button>`;
        }).join('');
        if (cards) {
          const gTitle = d.source_type === 'bilibili' ? '🎬 视频关键帧画面' : '🖼️ 文章配图';
          html += `<div class="block-box"><div class="block-head"><span>${gTitle}</span><span class="sub">共 ${gallery.length} 张 ${esc(extraHint)}</span></div><div class="gallery-grid">${cards}</div></div>`;
        }
      }

      const sb = d.summary_blocks;
      if (sb) {
        if (sb.tldr) {
          html += `<div class="block-tldr"><div style="font-size:12px;font-weight:700;margin-bottom:4px;">⚡ 一句话省流</div><div style="font-size:14.5px;font-weight:500;">${esc(sb.tldr)}</div></div>`;
        }
        if (!isQuarantinedDetail && auditHtml) {
          html += auditHtml;
        }
        const bvid = d.parsed_meta?.bvid || '';
        const ytId = d.parsed_meta?.youtube_id || '';
        for (const blk of (sb.blocks || [])) {
          html += renderBlockHtml(blk, bvid, ytId);
        }
      } else if (d.status === 'pending' || d.status === 'processing') {
        html += `<div class="block-box">⏳ AI 正在后台解析并生成分块卡片，稍等几秒将自动刷新。</div>`;
      } else if (!isQuarantinedDetail && auditHtml) {
        html += auditHtml;
      }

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

      // 单条追问 AI
      html += buildItemChatHtml(d);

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
      document.getElementById('modalBody').innerHTML = html;
      if (firstRender) restoreReadingPosition(d);
      const chatListEl = document.getElementById('itemChatList');
      if (chatListEl) chatListEl.scrollTop = chatListEl.scrollHeight;
    }

    function getDetailNavIndex(itemId = state.currentDetailId) {
      if (!itemId || !Array.isArray(state.loadedItems)) return -1;
      return state.loadedItems.findIndex(x => x && x.id === itemId);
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

    function prefetchDetailNeighbors(itemId) {
      const idx = getDetailNavIndex(itemId);
      if (idx < 0) return;
      [idx - 1, idx + 1].forEach(nIdx => {
        const it = state.loadedItems[nIdx];
        if (!it || !it.id) return;
        const cached = state.detailCache.get(it.id);
        if (cached && (Date.now() - cached.ts < 90000)) return;
        if (state.detailPrefetching.has(it.id)) return;
        state.detailPrefetching.add(it.id);
        apiFetch('/api/v1/items/' + encodeURIComponent(it.id))
          .then(d => {
            if (d && d.id) {
              _lruSet(state.detailCache, d.id, d, 60);
              if (d.thumb_path || d.media_path) {
                try { const im = new Image(); im.src = mediaUrl(d.thumb_path || d.media_path); } catch {}
              }
            }
          })
          .catch(() => {})
          .finally(() => state.detailPrefetching.delete(it.id));
      });
    }

    async function stepDetail(delta) {
      if (!state.currentDetailId || state.detailPagingBusy) return false;
      const idx = getDetailNavIndex();
      if (idx < 0) return false;
      const nextIdx = idx + delta;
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
        state.detailEditOpen = false;
        state.detailSnapshotOpen = false;
        state.detailSnapshotData = null;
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
      } else if (!silent) {
        // Optimistic preview from feed list while full detail loads
        const preview = (state.loadedItems || []).find(x => x && x.id === itemId);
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
        const d = await apiFetch('/api/v1/items/' + encodeURIComponent(itemId));
        if (reqSeq !== state.detailReqSeq || state.currentDetailId !== itemId) return;
        _lruSet(state.detailCache, itemId, d, 60);
        saveOfflineCache('detail_' + itemId, d);
        renderDetailView(d);
        updateDetailPager();
        prefetchDetailNeighbors(itemId);
        if (d.status === 'pending' || d.status === 'processing') {
          state.detailPollTimer = setTimeout(() => {
            if (state.currentDetailId === itemId) openDetail(itemId, { silent: true, force: true });
          }, 3000);
        }
      } catch (e) {
        if (reqSeq !== state.detailReqSeq) return;
        if (memEntry && memEntry.data) return;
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
      renderDetailView(state.currentDetailObj);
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
      state.detailEditOpen = false;
      const ok = await patchItem(itemId, payload, { silentToast: true });
      if (ok) {
        showToast('✅ 已保存修改');
        loadFacets();
        loadReview(false);
      }
    }

    async function toggleDetailSnapshot(itemId) {
      if (!state.currentDetailObj) return;
      state.detailSnapshotOpen = !state.detailSnapshotOpen;
      renderDetailView(state.currentDetailObj);
      if (state.detailSnapshotOpen && !state.detailSnapshotData) {
        try {
          const snap = await apiFetch(`/api/v1/items/${encodeURIComponent(itemId)}/snapshot`);
          if (state.currentDetailId === itemId) {
            state.detailSnapshotData = snap;
            renderDetailView(state.currentDetailObj);
          }
        } catch (e) {
          showToast('❌ 加载离线快照失败：' + e.message);
        }
      }
    }

    async function toggleItemCollection(cid, itemId, isMember) {
      if (state.togglingCol) return;
      state.togglingCol = true;
      try {
        await apiFetch(`/api/v1/collections/${encodeURIComponent(cid)}/items/${encodeURIComponent(itemId)}`, {
          method: isMember ? 'DELETE' : 'POST',
        });
        showToast(isMember ? '已移出专题' : '✅ 已加入专题');
        await loadCollections();
        if (state.tab === 'feed' && (state.collectionId === cid || state.collectionId)) {
          loadFeed(false);
        }
        if (state.currentDetailId === itemId) {
          openDetail(itemId, { silent: true });
        }
      } catch (e) {
        showToast('❌ ' + e.message);
      } finally {
        state.togglingCol = false;
      }
    }

    function getQuickAskSuggestions(sourceType) {
      if (sourceType === 'bilibili') return ['整理成一步步实操步骤', '视频里提到了哪些工具或参数？', '评论区有哪些避坑点？'];
      if (sourceType === 'heybox') return ['总结核心结论，值不值得照做？', '把正文和配图细节展开讲讲', '评论区主要争议是什么？'];
      if (sourceType === 'douyin') return ['提炼核心步骤和关键干货', '视频画面/配图里有哪些重点信息？', '评论区有没有避坑或打假提醒？'];
      if (sourceType === 'github') return ['帮我写一份最快上手安装步骤', '这个项目适合什么场景，有哪些局限？'];
      if (sourceType === 'document') return ['把这份文档整理成核心行动清单', '提取文档里所有关键数字和结论'];
      if (sourceType === 'image') return ['提取截图里全部文字和关键数据', '结合背景帮我解读这张图'];
      return ['给我 3 条可直接落地的行动建议', '用更通俗的话解释核心原理'];
    }

    function renderAssistantBubble(msg, itemId, extraBadge = '') {
      return `<div class="chat-msg assistant">
        <div class="chat-md">${renderSimpleMarkdown(msg.content)}</div>
        <div class="row" style="margin-top:8px;justify-content:space-between;gap:6px;">
          <span class="sub" style="font-size:11px;">${esc(formatLocalTime(msg.created_at))}${extraBadge}</span>
          <div class="row" style="gap:4px;">
            <button class="btn btn-xs" data-action="copy-chat-reply" data-raw="${esc(msg.content)}">复制</button>
            <button class="btn btn-xs" data-action="save-reply-note" data-id="${esc(itemId)}" data-raw="${esc(msg.content)}">📌 存进备注</button>
            <button class="btn btn-xs" data-action="save-reply-todo" data-id="${esc(itemId)}" data-raw="${esc(msg.content)}">✅ 转待办</button>
          </div>
        </div>
      </div>`;
    }

    function buildItemChatHtml(d) {
      const msgs = d.chat_messages || [];
      const hasMedia = (Boolean(d.media_path) && d.source_type === 'image') || (Array.isArray(d.parsed_meta?.gallery) && d.parsed_meta.gallery.length > 0);
      const chips = getQuickAskSuggestions(d.source_type).map(q =>
        `<button class="chat-chip" data-action="quick-item-chat" data-id="${esc(d.id)}" data-q="${esc(q)}">✨ ${esc(q)}</button>`
      ).join('');
      const clearBtn = `<button class="btn btn-xs ${msgs.length ? '' : 'hidden'}" id="btnClearItemChat" data-action="clear-item-chat" data-id="${esc(d.id)}">清空对话</button>`;
      const imgToggle = hasMedia
        ? `<label class="row sub" style="gap:5px;font-size:12px;cursor:pointer;">
            <input type="checkbox" id="chatIncludeImages" ${d.source_type === 'image' ? 'checked' : ''} />
            🖼️ 带原图/配图追问（问“图/画面”时也会自动附带）
          </label>`
        : '';
      const listHtml = msgs.length
        ? msgs.map(m => m.role === 'user'
            ? `<div class="chat-msg user">${esc(m.content).replace(/\n/g, '<br/>')}</div>`
            : renderAssistantBubble(m, d.id)
          ).join('')
        : '<div class="sub" style="text-align:center;padding:8px 0;">基于完整原文、字幕、热评与配图，随时向 AI 追问细节</div>';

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
        await copyTextToClipboard(btn.dataset.raw || '');
        showToast('📋 已复制 AI 回答');
      } catch (e) { showToast('❌ ' + e.message); }
    }

    async function saveReplyToNote(itemId, btn) {
      const reply = (btn.dataset.raw || '').trim();
      if (!reply) return;
      const prev = (state.currentDetailObj && state.currentDetailObj.id === itemId ? (state.currentDetailObj.user_note || '') : '').trim();
      const snippet = reply.slice(0, 600);
      const merged = prev ? `${prev}\n---\n[AI 追问沉淀]\n${snippet}` : `[AI 追问沉淀]\n${snippet}`;
      const ok = await patchItem(itemId, { user_note: merged }, { silentToast: true });
      if (ok) showToast('📌 已沉淀到我的备注！');
    }

    async function saveReplyToTodo(itemId, btn) {
      const raw = (btn.dataset.raw || '').trim();
      const defaultTitle = raw.split('\n').map(x => x.replace(/^[-*#\d.\s]+/, '').trim()).find(Boolean) || '跟进这项内容';
      const title = await openInputDialog({
        title: '✅ 转为关联待办',
        placeholder: '输入待办标题',
        defaultValue: defaultTitle.slice(0, 80),
        confirmText: '添加待办',
      });
      if (!title || !title.trim()) return;
      try {
        await apiFetch('/api/v1/todos', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ title: title.trim(), item_id: itemId }),
        });
        showToast('✅ 已转为关联待办');
        invalidateDetailCache(itemId);
        if (state.currentDetailId === itemId) openDetail(itemId, { silent: true, force: true });
        if (state.tab === 'todos') loadTodos();
      } catch (e) { showToast('❌ ' + e.message); }
    }

    async function sendItemChat(itemId, presetText = null) {
      if (state.itemChatSending) return;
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
        const res = await apiFetch(`/api/v1/items/${encodeURIComponent(itemId)}/chat`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ message: text, include_images: includeImages }),
        });
        invalidateDetailCache(itemId);
        if (state.currentDetailId !== itemId) return;
        if (thinkingEl && thinkingEl.isConnected) {
          const vBadge = res.used_vision ? '<span class="sub" style="margin-left:6px;">🖼️ 已看图</span>' : '';
          thinkingEl.outerHTML = renderAssistantBubble(res.assistant_message, itemId, vBadge);
        }
        document.getElementById('btnClearItemChat')?.classList.remove('hidden');
        if (listEl) listEl.scrollTop = listEl.scrollHeight;
      } catch (e) {
        thinkingEl?.remove();
        userEl?.remove();
        if (typedBefore && input && input.isConnected && !input.value) input.value = typedBefore;
        showToast('❌ ' + e.message);
      } finally {
        state.itemChatSending = false;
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
      if (!confirm('确认清空这条情报的 AI 追问对话记录？')) return;
      try {
        await apiFetch(`/api/v1/items/${encodeURIComponent(itemId)}/chat`, { method: 'DELETE' });
        showToast('🗑️ 对话记录已清空');
        if (state.currentDetailId === itemId) openDetail(itemId, { silent: true });
      } catch (e) { showToast('❌ ' + e.message); }
    }

    // ==================== Global Knowledge Base Chat ====================
    function renderKbBubble(m) {
      if (m.role === 'user') {
        return `<div class="chat-msg user">${esc(m.content).replace(/\n/g, '<br/>')}</div>`;
      }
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
          <button class="btn btn-xs" data-action="copy-chat-reply" data-raw="${esc(m.content)}">复制回答</button>
        </div>
      </div>`;
    }

    async function loadKbChat() {
      const box = document.getElementById('kbChatList');
      try {
        const msgs = await tabRead('/api/v1/kb/chat', 'kb');
        if (unchanged('KbChat', msgs)) return;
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
      state.kbChatSending = true;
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
        const res = await apiFetch('/api/v1/kb/chat', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            message: text,
            collection_id: colId,
            source_type: srcType,
            include_quarantined: includeQuarantined,
          }),
        });
        if (thinkingEl.isConnected) thinkingEl.outerHTML = renderKbBubble(res.assistant_message);
        box.scrollTop = box.scrollHeight;
      } catch (e) {
        thinkingEl.remove();
        userEl.remove();
        if (typedBefore && input && !input.value) input.value = typedBefore;
        showToast('❌ ' + e.message);
      } finally {
        state.kbChatSending = false;
        btn.disabled = false;
        btn.textContent = '提问知识库';
        if (input) input.disabled = false;
        document.querySelectorAll('#tab-kb .chat-chip').forEach(c => { c.disabled = false; });
      }
    }

    async function clearKbChat() {
      if (!confirm('确认清空全局知识库对话记录？')) return;
      try {
        await apiFetch('/api/v1/kb/chat', { method: 'DELETE' });
        showToast('🗑️ 已清空');
        loadKbChat();
      } catch (e) { showToast('❌ ' + e.message); }
    }

    function renderBlockHtml(blk, fallbackBvid, fallbackYtId = '') {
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
          const tSec = Math.max(0, Number(it.time_sec || 0));
          const href = bvid
            ? `https://www.bilibili.com/video/${encodeURIComponent(bvid)}?t=${tSec}`
            : (ytId ? `https://youtu.be/${encodeURIComponent(ytId)}?t=${tSec}` : '#');
          const chip = (bvid || ytId)
            ? `<a class="tl-chip" href="${href}" target="_blank" rel="noopener noreferrer" title="点击空降该秒数">${esc(it.time_label || '00:00')} ↗</a>`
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
      if (Study.isOpen()) Study.resume();
      if (Inquiry.isOpen()) Inquiry.resume();
    }

    async function patchItem(id, patch, { silentToast = false } = {}) {
      try {
        Study.invalidate();
        const updated = await apiFetch('/api/v1/items/' + encodeURIComponent(id), {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(patch),
        });
        if (!silentToast) showToast('✅ 状态已更新');
        _lruSet(state.detailCache, id, updated, 60);
        saveOfflineCache('detail_' + id, updated);
        if (state.currentDetailId === id) {
          state.detailReqSeq++;
          renderDetailView(updated);
        }
        if (Object.keys(patch).length === 1 && 'is_starred' in patch && (state.collectionId || state.viewFilter !== 'starred')) {
          const idx = getDetailNavIndex(id);
          if (idx >= 0) {
            state.loadedItems[idx] = { ...state.loadedItems[idx], is_starred: updated.is_starred };
            renderFeedItemsList();
            rememberFeed();
          }
        } else {
          loadFacets();
          loadFeed(false, { isPoll: true, syncTail: true });
        }
        return true;
      } catch (e) {
        showToast('❌ ' + e.message);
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

    async function auditSingleItem(id) {
      try {
        await apiFetch(`/api/v1/items/${encodeURIComponent(id)}/audit`, { method: 'POST' });
        showToast('🛡️ 已提交第 2 阶段 AI 鉴真，几秒后自动刷新...');
        setTimeout(() => {
          invalidateDetailCache(id);
          loadFacets();
          loadFeed(false);
          if (state.currentDetailId === id) openDetail(id, { silent: true, force: true });
        }, 3500);
      } catch (e) { showToast('❌ ' + e.message); }
    }

    async function triggerAuditBackfill() {
      try {
        const res = await apiFetch('/api/v1/items/audit-backfill', { method: 'POST' });
        showToast(res.queued > 0 ? `🛡️ ${res.message}` : `✅ ${res.message}`);
        if (res.queued > 0) {
          setTimeout(() => { loadFacets(); if (state.tab === 'feed') loadFeed(false); }, 4500);
        }
      } catch (e) { showToast('❌ ' + e.message); }
    }

    async function archiveQuarantineItems(level = 'low') {
      const label = level === 'all' ? '全部风险与低质' : (level === 'caution' ? '存疑高风险' : '软广低质');
      if (!confirm(`确认批量归档当前「${label}」条目？（归档后可在已归档中找回）`)) return;
      try {
        const res = await apiFetch('/api/v1/items/quarantine/archive', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ level }),
        });
        showToast(`📦 已批量归档 ${Number(res.archived || 0)} 条`);
        loadFacets();
        loadFeed(false);
      } catch (e) { showToast('❌ ' + e.message); }
    }

    function toggleCollapseCard(id) {
      if (!state.expandedCollapsedIds) state.expandedCollapsedIds = new Set();
      if (state.expandedCollapsedIds.has(id)) state.expandedCollapsedIds.delete(id);
      else state.expandedCollapsedIds.add(id);
      renderFeedItemsList();
    }

    async function retryItem(id, reparse) {
      try {
        await apiFetch(`/api/v1/items/${encodeURIComponent(id)}/retry`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ reparse }),
        });
        showToast('🔄 已重新提交处理，几秒后自动刷新');
        invalidateDetailCache(id);
        closeDetail();
        loadFeed(false);
      } catch (e) { showToast('❌ ' + e.message); }
    }

    async function copyItemMd(id) {
      try {
        const md = await apiFetch(`/api/v1/items/${encodeURIComponent(id)}/export`);
        await copyTextToClipboard(md);
        showToast('📋 已复制 Markdown');
      } catch (e) { showToast('❌ ' + e.message); }
    }

    async function deleteItem(id) {
      if (!confirm('确认删除这条情报及关联图片/文档？')) return;
      try {
        await apiFetch('/api/v1/items/' + encodeURIComponent(id), { method: 'DELETE' });
        showToast('🗑️ 已删除');
        invalidateDetailCache(id);
        closeDetail();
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
      state.lightboxImages = images;
      state.lightboxIdx = Math.max(0, Math.min(images.length - 1, Number(startIdx) || 0));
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
