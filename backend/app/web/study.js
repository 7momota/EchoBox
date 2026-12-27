// Shared line icons. No font, external artwork or network request is required.
function ebIcon(name) {
  const paths = {
    auto: '<circle cx="12" cy="12" r="8.5"/><path fill="currentColor" stroke="none" d="M12 3a9 9 0 010 18z"/>',
    moon: '<path d="M20.8 14A9 9 0 0110 3.2 9 9 0 1020.8 14Z"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.4 1.4m11.2 11.2L19 19M5 19l1.4-1.4M17.6 6.4 19 5"/>',
    plus: '<path d="M5 12h14M12 5v14"/>',
    x: '<path d="m6 6 12 12M18 6 6 18"/>',
    chevron: '<path d="m6 9 6 6 6-6"/>',
    arrow: '<path d="M3 12h17m-6-6 6 6-6 6"/>',
    search: '<circle cx="10.8" cy="10.8" r="6.8"/><path d="m16 16 5 5"/>',
    spark: '<path d="M10.5 4C11.6 10 13 11.4 19 12.5c-6 1.1-7.4 2.5-8.5 8.5C9.4 15 8 13.6 2 12.5 8 11.4 9.4 10 10.5 4ZM19 2v5m-2.5-2.5h5"/>',
    filter: '<path d="M3 7h4m4 0h10M3 17h10m4 0h4"/><circle cx="9" cy="7" r="2.3"/><circle cx="15" cy="17" r="2.3"/>',
    check: '<rect x="3.5" y="3.5" width="17" height="17" rx="4.5"/><path d="m8 12 3 3 5-6"/>',
    book: '<path d="M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1Zm0 0v14"/>',
    cards: '<rect x="7" y="7" width="14" height="14" rx="3"/><path d="M3 16V6q0-3 3-3h10M12 14h4m-2-2v4"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/>',
    refresh: '<path d="M3 11a9 9 0 0115-5l2 2m0-5v5h-5m6 5A9 9 0 016 18l-2-2m0 5v-5h5"/>',
    mic: '<rect x="9" y="2" width="6" height="13" rx="3"/><path d="M5 11a7 7 0 0014 0M12 18v4"/>',
    clip: '<path d="m9 13 6-6a2 2 0 013 3l-8 8a4 4 0 01-6-6l9-9a6 6 0 018 8L11 21"/>',
    send: '<path d="M21 3 3 10l7 3 3 8 8-18Zm-11 10L21 3"/>',
    edit: '<path d="m15 5 4 4M4 20l5-1L21 7l-4-4L5 15Z"/>',
    doc: '<path d="M14 3H6a1 1 0 00-1 1v16a1 1 0 001 1h12a1 1 0 001-1V8Zm0 0v5h5M9 12h6m-6 4h4"/>',
    link: '<path d="m9 15 6-6m-5-2 2-2a5 5 0 017 7l-2 2M7 10l-2 2a5 5 0 007 7l2-2"/>',
    copy: '<rect x="8" y="8" width="13" height="13" rx="3"/><path d="M4 15V6a2 2 0 012-2h9"/>',
  };
  return `<svg class="eb-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name] || ''}</svg>`;
}

const Study = (() => {
  const el = id => document.getElementById(id);
  const modal = el('studyModal'), body = el('studyBody'), footer = el('studyFooter');
  const isOpen = () => modal.classList.contains('open');
  const grades = {again: '没记住', partial: '有印象', clear: '能讲清'};
  const drafts = new Map();
  let plan = null, planRequest = null, planAt = 0, planError = false;
  let deck = [], index = 0, current = null, done = [], historyRows = [];
  let view = '', session = 0, storing = false, coachRequest = null;
  let historyRequest = null, lookup = '', focusOrigin = null, anchor = null;
  let lastTarget = null, refreshTimer = null, focusablesCache = null;
  const invalidateFocusables = () => { focusablesCache = null; };
  const post = (data, signal) => ({
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data), signal,
  });
  const day = iso => {
    const d = new Date(iso);
    return Number.isNaN(d.valueOf()) ? '' : `${d.getMonth() + 1} 月 ${d.getDate()} 日`;
  };
  const uid = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
    b => b.toString(16).padStart(2,'0')).join('');
  const srcName = source => (SOURCE_MAP[source.source_type] || SOURCE_MAP.web).label;
  const sourceLink = (id, label) => `<button type="button" class="study-open" data-study="source" data-id="${esc(id)}">${esc(label)} ${ebIcon('arrow')}</button>`;

  // The ribbon is one composited graphic, drawn once. No JS animation loop.
  function echoArt() {
    const rings = Array.from({length: 14}, (_, i) => {
      const t = i / 13, a = t * Math.PI * 2, angle = 48 * Math.sin(a) - 28;
      const cx = 148 + Math.cos(a) * 28, cy = 119 + Math.sin(a) * 23;
      return `<ellipse cx="${cx.toFixed(2)}" cy="${cy.toFixed(2)}" rx="99" ry="${(53+10*Math.cos(2*a)).toFixed(2)}"
        transform="rotate(${angle.toFixed(1)} ${cx.toFixed(2)} ${cy.toFixed(2)})"
        opacity="${(.42 + .46 * t).toFixed(2)}" />`;
    }).join('');
    return `<svg viewBox="0 0 296 240" fill="none">
      <defs>
        <linearGradient id="echoRibbon" x1="0" y1="0" x2="1" y2="1">
          <stop stop-color="#00bce4"/><stop offset=".34" stop-color="#3575ff"/>
          <stop offset=".65" stop-color="#9160fc"/><stop offset="1" stop-color="#f188b3"/>
        </linearGradient>
        <radialGradient id="echoGlow">
          <stop stop-color="#a8c9ff" stop-opacity=".55"/><stop offset="1" stop-color="#b5a1ff" stop-opacity="0"/>
        </radialGradient>
      </defs>
      <circle cx="148" cy="120" r="120" fill="url(#echoGlow)"/>
      <g stroke="url(#echoRibbon)" stroke-width="1.65">${rings}</g>
      <g fill="currentColor"><path d="M148 93Q150 117 174 119Q150 121 148 145Q146 121 122 119Q146 117 148 93Z"/>
        <path d="M172 89Q173 98 182 99Q173 100 172 109Q171 100 162 99Q171 98 172 89Z"/>
      </g></svg>`;
  }

  function renderHero() {
    const dt = plan?.local_date ? new Date(plan.local_date + 'T12:00:00') : new Date();
    el('studyDate').textContent = `${dt.getMonth()+1} 月 ${dt.getDate()} 日   ·   周${'日一二三四五六'[dt.getDay()]}`;
    const startBtn = el('btnStudyStart');
    const histBtn = el('btnStudyHistory');
    const cards = Array.isArray(plan?.cards) ? plan.cards : [];
    const hasCards = !!cards.length;
    const goal = safeInt(plan?.goal) || 3, count = safeInt(plan?.completed);
    const topics = cards.filter(c => c.peer).length;
    el('studyHeading').textContent = count >= goal ? '今日已达标' : '今日研读';
    let caption = '从收藏中挑几篇，留给今天。';
    if (plan) {
      const due = safeInt(plan.due);
      const detail = cards.some(c => c.revisit) ? '有新线索可回访' : due ? `${due} 篇待复习` : topics ? `${topics} 组对读` : '复述要点，回看原文';
      caption = hasCards ? `${count ? `已研读 ${count} 篇` : `精选 ${cards.length} 篇`} · ${detail}` :
        count ? `今天已研读 ${count} 篇 · 暂时没有待复习内容` : '收藏有摘要或正文的内容后，就能开始研读。';
    }
    if (planError && !plan) caption = '暂未连接到研读服务';
    el('studyCaption').textContent = caption;
    const nextStartLabel = plan && !hasCards ? '查看进度' : count ? '继续研读' : '开始研读';
    if (startBtn.dataset.label !== nextStartLabel) {
      startBtn.dataset.label = nextStartLabel;
      startBtn.innerHTML = nextStartLabel + ebIcon('arrow');
    }
    if (!histBtn.dataset.ready) {
      histBtn.dataset.ready = '1';
      histBtn.innerHTML = ebIcon('book') + '研读本';
    }
  }

  function syncHome() {
    const filtered = !defaultFeed() || state.batchMode;
    const hide = filtered || state.tab !== 'feed';
    el('studyHero').classList.toggle('hidden', hide);
    el('studyHero').parentElement.classList.toggle('condensed', hide);
    const review = el('reviewCardWrap');
    if (hide) review.classList.add('hidden');
    else if (state.reviewData && review.classList.contains('hidden')) renderReviewCard();
    const filterOn = !!(state.tagFilter || state.categoryFilter || state.sourceFilter !== 'all' || state.trustedOnly);
    el('btnFilters').classList.toggle('selected', filterOn);
    el('feedHeading').textContent = state.collectionId ? '专题收藏' :
      ({active:'收件箱',unread:'未读',starred:'标星',quarantine:'风险库',archived:'归档'})[state.viewFilter] || '收件箱';
  }

  async function loadPlan(force = false) {
    if (!state.token) return null;
    if (planRequest && !force) return planRequest.task;
    if (!force && plan && Date.now() - planAt < 60000) return plan;
    planRequest?.controller.abort();
    const controller = new AbortController(), token = state.token;
    const task = (async () => {
      try {
        const next = await tabRead('/api/v1/study/today', 'feed', false, controller.signal);
        if (controller.signal.aborted || state.token !== token) return null;
        plan = next;
        planAt = Date.now();
        planError = false;
        renderHero();
        return plan;
      } catch (err) {
        if (err.name !== 'AbortError' && !controller.signal.aborted && state.token === token) {
          planError = true;
          renderHero();
        }
        return null;
      } finally {
        if (planRequest?.controller === controller) planRequest = null;
      }
    })();
    planRequest = {task, controller};
    return task;
  }

  function setView(type, title) {
    session++;
    view = type;
    invalidateFocusables();
    coachRequest?.abort();
    historyRequest?.abort();
    if (!isOpen()) focusOrigin = document.activeElement;
    el('studyModalTitle').textContent = title;
    el('studyCounter').textContent = '';
    el('studyTrack').classList.toggle('hidden', type !== 'card');
    footer.innerHTML = '';
    footer.classList.add('hidden');
    modal.classList.add('open');
    resume();
    body.scrollTop = 0;
    return session;
  }

  function resume() {
    document.body.style.overflow = 'hidden';
    body.focus({preventScroll:true});
  }

  function close(force = false) {
    if (storing && !force && view !== 'history') return showToast('正在保存，请稍候');
    session++;
    view = '';
    invalidateFocusables();
    coachRequest?.abort();
    historyRequest?.abort();
    modal.classList.remove('open');
    document.body.style.overflow = '';
    body.innerHTML = footer.innerHTML = '';
    deck = []; done = []; current = null; historyRows = [];
    anchor = null; lastTarget = null;
    if (!force && focusOrigin?.isConnected) focusOrigin.focus({preventScroll:true});
    focusOrigin = null;
  }

  function reset() {
    close(true);
    planRequest?.controller.abort();
    planRequest = null;
    clearTimeout(refreshTimer);
    plan = null; planAt = 0; planError = false; storing = false;
    drafts.clear();
    lookup = '';
    renderHero();
  }

  function trouble(message, retry = 'start') {
    body.innerHTML = `<div class="study-empty"><h3>${esc(message)}</h3><button class="btn" data-study="${retry}">重新加载</button></div>`;
  }

  async function start(id, peerId) {
    if (!state.token || storing) return;
    if (id && state.currentDetailId) closeDetail();
    lastTarget = {id, peerId};
    const seq = setView('loading', peerId ? '自选对读' : '今日研读');
    body.innerHTML = '<div class="empty">正在整理研读材料…</div>';
    done = [];
    index = 0;
    try {
      const query = peerId ? '?' + new URLSearchParams({peer_id:peerId}) : '';
      const cards = id ? [await apiFetch('/api/v1/study/cards/' + encodeURIComponent(id) + query)] :
        (await loadPlan())?.cards;
      if (seq !== session) return;
      if (!cards) return trouble('暂时无法载入研读，请检查连接');
      deck = cards.slice();
      if (!deck.length) return history();
      showCard();
    } catch (error) {
      if (seq === session) trouble(error.message, 'retry');
    }
  }

  function sourcePanel(s, label) {
    const clean = v => String(v || '').replace(/[\s。,.，！!?？]+/g, '');
    const summary = clean(s.summary);
    const points = (Array.isArray(s.points) ? s.points : []).filter(p => !summary.includes(clean(p)));
    const distinctExcerpt = s.excerpt && !summary.includes(clean(s.excerpt));
    return `<article class="study-source">
      <div class="study-meta"><strong>${esc(label)}</strong> <span>${esc(srcName(s))} · ${esc(day(s.created_at))}</span></div>
      ${sourceLink(s.id, s.title)}
      ${s.summary ? `<p><span class="study-kind">摘要</span>${esc(s.summary)}</p>` : ''}
      ${points.length ? `<ul>${points.map(line => `<li>${esc(line)}</li>`).join('')}</ul>` : ''}
      ${distinctExcerpt ? `<blockquote><span class="study-kind">原文摘录</span>${esc(s.excerpt)}</blockquote>` : ''}
    </article>`;
  }

  // Use only literal substrings of the displayed material. A short or
  // ambiguous source gets a free-recall question alone.
  function makeExercise(card) {
    const src = card.source;
    const srcKeywords = Array.isArray(src?.keywords) ? src.keywords : [];
    const peerKeywords = Array.isArray(card.peer?.keywords) ? card.peer.keywords : [];
    const candidates = [...new Set([...srcKeywords, ...peerKeywords])]
      .filter(k => typeof k === 'string' && k.length >= 2 && k.length <= 14);
    const srcPoints = Array.isArray(src?.points) ? src.points : [];
    for (const [kind, text] of [['原文', src?.excerpt], ['摘要', src?.summary],
      ...srcPoints.map(p => ['要点', p])]) {
      if (typeof text !== 'string' || text.length < 12) continue;
      const matches = srcKeywords.filter(k => candidates.includes(k) && text.includes(k));
      matches.sort((a,b) => Number(src.title.includes(a)) - Number(src.title.includes(b)) || b.length-a.length);
      for (const word of matches) {
        const start = text.indexOf(word);
        const lead = Math.max(0, start - 42), end = start + word.length + 66;
        const context = text.slice(lead, end);
        const alternatives = candidates.filter(k => !text.includes(k) && !word.includes(k) && !k.includes(word));
        if (alternatives.length < 2 || context.length - word.length < 10) continue;
        const choices = alternatives.slice(0, 2);
        const place = Array.from(src.id).reduce((v,ch) => v + ch.charCodeAt(0), 0) % 3;
        choices.splice(place, 0, word);
        return {word, kind, choices,
          line:(lead ? '…' : '') + context.split(word).join('______') + (end < text.length ? '…' : '')};
      }
    }
    return null;
  }

  function drawExercise() {
    const box = el('studyExercise'), item = current.exercise;
    if (!box || !item) return;
    invalidateFocusables();
    const answer = current.guess, show = !!answer || current.revealed;
    const response = answer === item.word ? '答对了' : answer ? '再看一眼' : '参考答案';
    box.innerHTML = `<div class="study-meta"><strong>选词回忆</strong><span>来自${item.kind} · 可跳过</span></div>
      <p>${esc(item.line)}</p><div class="exercise-choices">${item.choices.map((choice,i) =>
      `<button data-study="guess" data-choice="${i}" class="btn btn-xs ${show && choice === item.word ? 'right' : answer===choice ? 'wrong' : ''}" ${show?'disabled':''}>${esc(choice)}</button>`
      ).join('')}</div>
      ${show ? `<div class="exercise-reply" role="status">${response} · ${esc(item.line.split('______').join(item.word))}</div>` : ''}`;
  }

  function showCard() {
    const card = deck[index];
    setView('card', card.revisit ? '观点回访' : card.reason === '自选对读' ? '自选对读' : '今日研读');
    const source = card.source;
    const draftKey = JSON.stringify([source.id, card.peer?.id, card.previous_id, card.revisit?.created_at]);
    current = drafts.get(draftKey);
    if (current && current.material !== JSON.stringify([source, card.peer])) {
      // Preserve user input but regenerate questions if a source was edited.
      current.exercise = makeExercise(card);
      current.feedback = current.guess = null;
      current.material = JSON.stringify([source, card.peer]);
    }
    if (!current || current.previous !== card.previous_id) {
      current = {attempt:uid(), previous:card.previous_id, reflection:'', action:'', revealed:false, feedback:null,
        exercise:makeExercise(card), guess:null};
      current.draftKey = draftKey;
      current.material = JSON.stringify([source, card.peer]);
      drafts.set(draftKey, current);
      if (drafts.size > 30) drafts.delete(drafts.keys().next().value);
    }
    el('studyCounter').textContent = `${index+1} / ${deck.length}`;
    el('studyTrack').firstElementChild.style.width = `${(index+1)/deck.length*100}%`;
    body.innerHTML = `<div class="study-question">
      <div class="study-meta"><strong>${esc(card.reason)}</strong><span>${esc(srcName(source))} · ${esc(day(source.created_at))}</span></div>
      <h2>${esc(source.title)}</h2>
      ${card.revisit ? `<div class="sub">回看 ${esc(day(card.revisit.created_at))} 的复述${card.peer?.title ? ` · ${esc(card.peer.title)}` : ''}</div>` : ''}
      <div id="studyExercise"></div>
      <p>${current.exercise && typeof card.prompt === 'string' && card.prompt.includes(current.exercise.word) ? '这段话有哪些适用条件？试着举一个自己的例子。' : esc(card.prompt || '')}</p>
      <label for="studyAnswer">我的复述 <small>选填</small></label>
      <textarea id="studyAnswer" rows="3" maxlength="1000" placeholder="试着用自己的话说说，哪里可以用到它？"></textarea>
      <div id="studyKeywords"></div>
    </div>
    <div id="studyEvidence"></div>`;
    drawExercise();
    el('studyAnswer').value = current.reflection;
    footer.classList.remove('hidden');
    if (current.revealed) reveal(false);
    else {
      footer.innerHTML = `<div class="study-actions"><button class="btn" data-study="source" data-id="${esc(source.id)}">看原文</button>
        <button class="btn btn-primary" id="btnRevealStudy" data-study="reveal">${card.peer ? '揭晓与对读' : '查看要点'} ${ebIcon('arrow')}</button></div>`;
    }
  }

  function keywords() {
    const box = el('studyKeywords');
    if (!current?.revealed || !box) return;
    const words = deck[index]?.source?.keywords || [];
    const answer = current.reflection.toLowerCase();
    if (!words.length || !answer.trim()) {
      if (box.childElementCount) box.classList.add('hidden');
      return;
    }
    box.classList.remove('hidden');
    if (box.dataset.kwKey !== current.draftKey) {
      box.dataset.kwKey = current.draftKey || '';
      box.innerHTML = '<span>对照标签</span>' + words.map(w => {
        const hit = answer.includes(w.toLowerCase());
        return `<span class="keyword${hit ? ' mentioned' : ''}" data-kw="${esc(w.toLowerCase())}" data-label="${esc(w)}">${hit ? '✓ ' : ''}${esc(w)}</span>`;
      }).join('');
      return;
    }
    const chips = box.querySelectorAll('.keyword');
    for (const chip of chips) {
      const hit = answer.includes(chip.dataset.kw || '');
      const wasHit = chip.classList.contains('mentioned');
      if (hit !== wasHit) {
        chip.classList.toggle('mentioned', hit);
        chip.textContent = (hit ? '✓ ' : '') + (chip.dataset.label || '');
      }
    }
  }

  function reveal(scroll = true) {
    const c = deck[index];
    current.revealed = true;
    invalidateFocusables();
    drawExercise();
    keywords();
    const shared = Array.isArray(c.shared) ? c.shared : [];
    const intervals = c.intervals && typeof c.intervals === 'object' ? c.intervals : {};
    el('studyEvidence').innerHTML = `
      ${c.previous_reflection ? `<div class="study-earlier"><b>上次我是这样想的</b><p>${esc(c.previous_reflection)}</p></div>` : ''}
      ${c.revisit ? `<div class="study-earlier"><b>${esc(day(c.revisit.created_at))} · 我当时的判断</b><p>${esc(c.revisit.reflection)}</p></div>` : ''}
      <h3>${c.revisit ? '新材料与旧依据' : c.peer ? '两篇对读' : '回看要点'}</h3>
      ${shared.length ? `<p class="study-link">${ebIcon('link')}共同线索 · ${shared.map(esc).join('、')}</p>` : ''}
      <div class="study-pair ${c.peer ? 'paired' : ''}">
        ${sourcePanel(c.source, c.revisit ? '新材料' : '本篇')}
        ${c.peer ? sourcePanel(c.peer, c.revisit ? '上次研读' : '关联收藏') : ''}
      </div>
      <section class="study-coach">
        <div class="study-coach-label">${ebIcon('spark')}AI 追问</div>
        <div id="studyFeedback"></div>
        <p class="sub">仅在点击时向已配置的模型发送标题、摘录、摘要要点和本次复述，可能消耗额度。</p>
        <button class="btn btn-ai" data-study="coach" id="btnStudyCoach">${c.peer ? '比较两篇，找出前提' : '帮我找出遗漏'} ${ebIcon('arrow')}</button>
      </section>
      <label class="study-action-label" for="studyAction">我的下一步 <small>选填，填写后随评价加入待办</small></label>
      <input class="input" id="studyAction" maxlength="300" placeholder="比如，用一个反例检验上面的判断" />
      <div class="study-save-note">选择下方的记忆程度，保存复述并安排复习。</div>`;
    el('studyAction').value = current.action;
    if (current.feedback) showFeedback();
    footer.innerHTML = `<div class="study-schedule" aria-label="自评并保存">${Object.entries(grades).map(([key, label]) =>
      `<button data-study="grade" data-grade="${key}" class="btn ${key==='clear' ? 'btn-primary' : ''}">${label}<small>${safeInt(intervals[key])} 天后复习</small></button>`
    ).join('')}</div>`;
    if (scroll) {
      const seq = session;
      requestAnimationFrame(() => {
        if (seq !== session || !isOpen()) return;
        const ev = el('studyEvidence');
        if (!ev) return;
        body.scrollTop = Math.max(0, ev.getBoundingClientRect().top - body.getBoundingClientRect().top + body.scrollTop - 35);
      });
    }
  }

  function showFeedback() {
    invalidateFocusables();
    const answer = current.feedback;
    const card = deck[index];
    const evidence = answer.evidence.map(r => {
      const s = r.source_id === card.source.id ? card.source : card.peer;
      if (!s) return '';
      const kind = s.excerpt.includes(r.quote) ? '原文' : '摘要';
      return `<div class="evidence-quote">${sourceLink(s.id, (s === card.source ? '本篇' : '对读') + ' · ' + kind)}<p>${esc(r.quote)}</p></div>`;
    }).join('');
    el('studyFeedback').innerHTML = `<p><b>${answer.mode === 'ai' ? '模型反馈' : '本地练习'}</b> · ${esc(answer.feedback)}</p>
      <p class="study-challenge">${esc(answer.challenge)}</p>
      <details><summary>核对引用（${answer.evidence.length}）</summary>${evidence}</details>
      <div class="study-advice">${esc(answer.action)} <button class="btn btn-xs" data-study="adopt">填入下一步</button></div>`;
  }

  async function askCoach() {
    if (!current?.revealed || storing || coachRequest) return;
    const seq = session, card = deck[index], answer = current.reflection;
    coachRequest = new AbortController();
    const request = coachRequest;
    const btn = el('btnStudyCoach');
    btn.disabled = true;
    btn.textContent = '正在核对材料…';
    try {
      const result = await apiFetch('/api/v1/study/coach', post({
        item_id:card.source.id, peer_id:card.peer?.id || null, reflection:answer,
      }, request.signal));
      if (seq !== session || request.signal.aborted) return;
      if (current.reflection !== answer) return showToast('复述已修改，请重新提问');
      const sources = [card.source, card.peer].filter(Boolean);
      if (!Array.isArray(result.evidence) || result.evidence.length !== sources.length || sources.some((s,i) => {
        const e = result.evidence[i];
        return e.source_id !== s.id || !e.quote || ![s.excerpt, s.summary, ...s.points].some(t => t.includes(e.quote));
      })) return showToast('材料已更新，请重新打开研读后再核对');
      current.feedback = result;
      showFeedback();
      el('studyFeedback').scrollIntoView({block:'nearest'});
    } catch (e) {
      if (seq === session && !request.signal.aborted) showToast('追问失败，请稍后再试');
    } finally {
      if (request === coachRequest) coachRequest = null;
      btn.disabled = false;
      btn.textContent = '再次追问';
    }
  }

  async function save(grade) {
    if (storing || !current?.revealed || view !== 'card') return;
    const seq = session, card = deck[index];
    storing = true;
    coachRequest?.abort();
    const controls = modal.querySelectorAll('button, textarea, input');
    for (const node of controls) node.disabled = true;
    try {
      const row = await apiFetch('/api/v1/study/reviews', post({
        id:current.attempt, item_id:card.source.id, peer_id:card.peer?.id || null, rating:grade,
        reflection:current.reflection, action:current.action, previous_id:card.previous_id,
      }));
      if (seq !== session) return;
      drafts.delete(current.draftKey);
      done.push(row);
      if (row.todo_id) {
        invalidateTodos();
        invalidateDetailCache(row.item_id);
        if (state.tab === 'todos') loadTodos();
      }
      loadPlan(true);
      if (++index < deck.length) {
        showCard();
        showToast(`已保存${row.todo_id ? '并加入待办' : ''} · ${safeInt(row.interval_days)} 天后复习`);
      } else finish();
    } catch (err) {
      if (seq === session) {
        planAt = 0;
        showToast(err instanceof TypeError ? '保存结果未确认，网络恢复后可重试' :
          (err.message || '保存失败，复述仍保留在本页'));
      }
    } finally {
      storing = false;
      for (const node of controls) node.disabled = false;
    }
  }

  function finish() {
    setView('finish', '本轮完成');
    current = null;
    const notes = done.filter(d => d.reflection).length, actions = done.filter(d => d.todo_id).length;
    body.innerHTML = `<div class="study-finish">
      <div class="finish-symbol">${ebIcon('check')}</div>
      <h2>研读了 ${done.length} 篇</h2>
      <p>留下 ${notes} 条复述 · 新增 ${actions} 项待办</p>
      </div>
      ${done.map(d => `<div class="study-schedule-row">${sourceLink(d.item_id,d.title)}<span>${safeInt(d.interval_days)} 天后</span></div>`).join('')}
      <div class="study-actions study-complete"><button class="btn" data-study="history">查看研读本</button>
      <button class="btn btn-primary" data-study="close">完成</button></div>`;
  }

  function weekPanel() {
    if (!plan) return '';
    const week = (Array.isArray(plan.week) ? plan.week : []).map(safeInt);
    const max = Math.max(1, ...week);
    const days = week.map((n, idx) => {
      const d = new Date(plan.local_date + 'T12:00:00');
      d.setDate(d.getDate() + idx - 6);
      const weekday = Number.isNaN(d.valueOf()) ? '' : ['日','一','二','三','四','五','六'][d.getDay()];
      return `<div><b>${n}</b><i style="height:${3+Math.round(n/max*30)}px"></i><span>${idx === 6 ? '今天' : weekday}</span></div>`;
    }).join('');
    return `<section class="study-week">
      <div><div class="sub">近七天研读</div><b>${week.reduce((a,b)=>a+b,0)} 篇次</b>
      <p>${safeInt(plan.saved_notes)} 条复述<br/>${safeInt(plan.due)} 篇待复习</p></div>
      <div class="study-chart" aria-label="每天研读的不同收藏数">${days}</div></section>`;
  }

  function entryRow(entry) {
    return `<article class="study-entry">
      <div class="study-meta"><span>${esc(day(entry.created_at))} · ${esc(grades[entry.rating] || '')}</span>
        ${entry.latest && entry.available ? `<span>${esc(day(entry.due_at))} 复习</span>` : ''}</div>
      ${sourceLink(entry.item_id,entry.title)}
      ${entry.reflection ? `<p>${esc(entry.reflection)}</p>` : ''}
      ${entry.peer_id ? `<div class="sub">对读 · ${sourceLink(entry.peer_id,entry.peer_title || '关联收藏')}${anchor ? '' : `<button class="study-thread" data-study="peer-thread" data-id="${esc(entry.id)}">轨迹</button>`}</div>` : ''}
      ${entry.action ? `<div class="study-task">${ebIcon('check')}${esc(entry.action)}</div>` : ''}
      <div class="study-actions">
        ${entry.available ? `<button class="btn btn-xs" data-study="single" data-id="${esc(entry.item_id)}">再练一次</button>` : ''}
        ${anchor ? '' : `<button class="btn btn-xs" data-study="thread" data-id="${esc(entry.id)}">看轨迹</button>`}
        <button class="btn btn-xs" data-study="copy" data-id="${esc(entry.id)}">${ebIcon('copy')}复制</button>
        ${entry.latest ? `<button class="undo-review" data-study="undo" data-id="${esc(entry.id)}">撤销</button>` : ''}
      </div>
    </article>`;
  }

  async function history(target = null) {
    if (!state.token || storing) return;
    anchor = target;
    const seq = setView('history', anchor ? '研读轨迹' : '研读本');
    current = null;
    lookup = '';
    body.innerHTML = `${anchor ? `<div class="study-anchor">
        <button data-study="history">← 全部研读记录</button><b>${esc(anchor.title)}</b>
        <div class="sub">作为本篇或对读材料的记录，最近的排在前面。</div>
      </div>` : `<div id="studyWeek">${weekPanel()}</div>`}
      <form class="study-search" id="studyFind">
        <input class="input" type="search" id="studyQuery" maxlength="100" placeholder="搜索复述、来源或行动" aria-label="搜索研读本" />
        <button class="btn" type="submit">搜索</button>
      </form>
      <div id="studyEntries" aria-live="polite"></div>`;
    el('studyFind').addEventListener('submit', event => {
      event.preventDefault();
      lookup = el('studyQuery').value.trim();
      loadHistory(false);
    });
    el('studyQuery').addEventListener('input', () => {
      if (!el('studyQuery').value && lookup) { lookup = ''; loadHistory(false); }
    });
    if (!anchor) loadPlan(true).then(() => { if (seq === session) el('studyWeek').innerHTML = weekPanel(); });
    await loadHistory(false);
  }

  async function loadHistory(append) {
    const seq = session;
    historyRequest?.abort();
    historyRequest = new AbortController();
    const signal = historyRequest.signal;
    const params = new URLSearchParams({q:lookup, limit:20});
    if (anchor) params.set('anchor_id', anchor.id);
    const box = el('studyEntries');
    const prevMore = append ? box.querySelector('[data-study="more"]') : null;
    if (!append) {
      historyRows = [];
      box.innerHTML = '<div class="empty">读取研读记录…</div>';
    } else if (historyRows.length) {
      params.set('before', historyRows[historyRows.length-1].seq);
      if (prevMore) { prevMore.disabled = true; prevMore.textContent = '加载中…'; }
    }
    try {
      const rows = await apiFetch('/api/v1/study/history?' + params, {signal});
      if (seq !== session || signal.aborted) return;
      historyRows.push(...rows);
      invalidateFocusables();
      if (!historyRows.length) {
        box.innerHTML = `<div class="study-empty">${lookup ? '没有找到相关记录' : '每次研读后的复述和行动都会留在这里。'}
          ${!lookup && plan?.cards.length ? '<button class="btn btn-primary" data-study="start">开始研读</button>' : ''}</div>`;
        return;
      }
      const moreHtml = rows.length === 20 ? '<button class="btn" data-study="more">更多记录</button>' : '';
      if (append) {
        prevMore?.remove();
        if (rows.length || moreHtml) box.insertAdjacentHTML('beforeend', rows.map(entryRow).join('') + moreHtml);
      } else {
        box.innerHTML = historyRows.map(entryRow).join('') + moreHtml;
      }
    } catch {
      if (seq !== session || signal.aborted) return;
      invalidateFocusables();
      if (append && prevMore?.isConnected) {
        prevMore.disabled = false;
        prevMore.textContent = '加载失败，点此重试';
      } else {
        box.innerHTML = '<button class="btn" data-study="history">加载失败，点此重试</button>';
      }
    }
  }

  async function undo(id) {
    if (storing || !confirm('撤销这次研读并移除本次复述？已加入的待办会保留。')) return;
    const seq = session;
    storing = true;
    try {
      await apiFetch('/api/v1/study/reviews/' + encodeURIComponent(id), {method:'DELETE'});
      if (session !== seq) return;
      showToast('已恢复上次复习安排');
      storing = false;
      await Promise.all([loadPlan(true), loadHistory(false)]);
      if (session === seq && el('studyWeek')) el('studyWeek').innerHTML = weekPanel();
    } catch (err) {
      if (seq === session) showToast(err.message);
    } finally {
      storing = false;
    }
  }

  async function copyEntry(id) {
    const e = historyRows.find(r => r.id === id);
    if (!e) return;
    const lines = [e.title, day(e.created_at) + ' · ' + grades[e.rating],
      e.reflection, e.peer_title && '对读 · ' + e.peer_title, e.action && '行动 · ' + e.action];
    try {
      await copyTextToClipboard(lines.filter(Boolean).join('\n'));
      showToast('研读记录已复制');
    } catch { showToast('当前浏览器不支持自动复制，请长按选中文字'); }
  }

  modal.addEventListener('input', event => {
    if (view !== 'card' || !current) return;
    if (event.target.id === 'studyAnswer') {
      current.reflection = event.target.value;
      keywords();
      if (current.feedback) { current.feedback = null; el('studyFeedback').innerHTML = ''; }
    }
    if (event.target.id === 'studyAction') current.action = event.target.value;
  });
  modal.addEventListener('click', event => { if (event.target === modal) close(); });
  modal.addEventListener('toggle', invalidateFocusables, true);
  modal.addEventListener('keydown', event => {
    if (event.key !== 'Tab') return;
    if (!focusablesCache) {
      focusablesCache = [...modal.querySelectorAll('button, input, textarea, summary')]
        .filter(e => !e.hidden && !e.closest('.hidden') && e.offsetWidth > 0);
    }
    const nodes = focusablesCache.filter(e => e.isConnected && !e.disabled);
    const first = nodes[0], last = nodes[nodes.length-1];
    if (event.shiftKey && (event.target === first || event.target === body)) { event.preventDefault(); last?.focus(); }
    else if (!event.shiftKey && event.target === last) { event.preventDefault(); first?.focus(); }
  });
  el('feedList').addEventListener('keydown', ev => {
    if ((ev.key === 'Enter' || ev.key === ' ') && ev.target.matches('.feed-card')) {
      ev.preventDefault();
      ev.target.click();
    }
  });
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-study]');
    if (!button || button.disabled) return;
    const {study, id, grade} = button.dataset;
    switch (study) {
      case 'filters': {
        const panel = el('feedFiltersPanel');
        const expanded = !panel.classList.toggle('hidden');
        button.setAttribute('aria-expanded', String(expanded));
        break;
      }
      case 'single': start(id); break;
      case 'retry': start(lastTarget?.id, lastTarget?.peerId); break;
      case 'pair': {
        const ids = [...state.selectedBatchIds];
        if (ids.length === 2) start(ids[0], ids[1]);
        break;
      }
      case 'thread':
      case 'peer-thread': {
        const row = historyRows.find(r => r.id === id);
        if (row) history(study === 'peer-thread' ?
          {id:row.peer_id, title:row.peer_title || '关联收藏'} : {id:row.item_id, title:row.title});
        break;
      }
      case 'start': start(); break;
      case 'history': history(); break;
      case 'close': close(); break;
      case 'source': openDetail(id); break;
      case 'guess':
        if (current?.exercise && !current.guess && !current.revealed) {
          current.guess = current.exercise.choices[Number(button.dataset.choice)];
          drawExercise();
        }
        break;
      case 'reveal': reveal(); break;
      case 'grade': save(grade); break;
      case 'coach': askCoach(); break;
      case 'more': loadHistory(true); break;
      case 'undo': undo(id); break;
      case 'copy': copyEntry(id); break;
      case 'adopt':
        if (current.action && !confirm('用这条建议替换已填写的下一步？')) break;
        current.action = current.feedback.action;
        el('studyAction').value = current.action;
        el('studyAction').focus();
        break;
    }
  });

  document.querySelectorAll('[data-icon]').forEach(n => n.innerHTML = ebIcon(n.dataset.icon));
  el('studyArt').innerHTML = echoArt();
  renderHero();
  return {start, history, isOpen, reset, close, resume, syncHome, loadPlan,
    back() {
      if (view === 'history' && anchor) history();
      else close();
    },
    invalidate(refresh = false) {
      planAt = 0;
      if (!refresh) return;
      clearTimeout(refreshTimer);
      refreshTimer = setTimeout(() => {
        if (state.token && !document.hidden && state.tab === 'feed' && !planAt && !isOpen()) loadPlan();
      }, 850);
    },
  };
})();
