// Long-running questions. Drafts and selected excerpts stay in memory for this login.
const Inquiry = (() => {
  const el = id => document.getElementById(id);
  const modal = el('inquiryModal'), body = el('iqBody'), foot = el('iqFoot');
  const base = '/api/v1/inquiries', label = {support:'支持', against:'反对', pending:'待核'};
  const drafts = new Map(), picked = new Set();
  const isOpen = () => modal.classList.contains('open');
  const id = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2,'0')).join('');
  const day = v => new Date(v).toLocaleDateString('zh-CN', {month:'long', day:'numeric'});
  const date = v => new Date(v).toLocaleDateString('zh-CN', {year:'numeric', month:'short', day:'numeric'});
  const uri = v => encodeURIComponent(v);
  let board = null, screen = 'list', pane = 'sources', session = 0, ticket = 0, refreshTimer = null;
  let returningTo = null, fromItem = null, feedback = null, busy = false, homeTicket = 0;
  let form = {}, readController = null;
  const call = (path, method, data, signal) => apiFetch(base + path, method ? {
    method, headers:{'Content-Type':'application/json'}, body: data ? JSON.stringify(data) : undefined, signal
  } : (signal ? {signal} : {}));
  function nextReadSignal() {
    readController?.abort();
    readController = new AbortController();
    return readController.signal;
  }
  const btn = (action, text, cls='', attrs='') =>
    `<button type="button" class="btn ${cls}" data-iq="${action}" ${attrs}>${text}</button>`;
  const attr = value => `data-id="${esc(value)}"`;
  const sourceText = (source, text) => btn('source', esc(text), 'iq-link', attr(source.id));
  const path = () => '/' + uri(board.id);
  const selected = () => ({revision: board.revision, fingerprint: board.fingerprint});
  function draft() {
    if (!drafts.has(board.id)) {
      drafts.set(board.id, {judgment:'',reversal:'',action:'',days:7});
      while (drafts.size > 30) {
        let evictKey = null;
        for (const [k, v] of drafts) {
          if (k !== board.id && !v.judgment && !v.reversal && !v.action) { evictKey = k; break; }
        }
        drafts.delete(evictKey ?? drafts.keys().next().value);
      }
    } else {
      const existing = drafts.get(board.id);
      drafts.delete(board.id);
      drafts.set(board.id, existing);
    }
    return drafts.get(board.id);
  }
  function orbit() {
    return `<svg class="iq-orbit" viewBox="0 0 172 140" aria-hidden="true" fill="none">
       <defs><linearGradient id="iqWave" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#247cff"/><stop offset=".57" stop-color="#8d62ec"/><stop offset="1" stop-color="#ee8abc"/></linearGradient></defs>
       <g transform="translate(88 70) rotate(-19)" stroke="url(#iqWave)">
       ${Array.from({length:16},(_,i)=>`<ellipse rx="77" ry="${20+i*1.5}" opacity="${.3+i*.033}" transform="rotate(${i*5-35})"/>`).join('')}
       <path fill="currentColor" stroke="none" d="M-16 0 Q-2 -2 0 -19 Q2 -2 16 0 Q2 2 0 19 Q-2 2 -16 0"/>
       <circle cx="57" cy="-20" r="5" fill="#e5efff"/><circle cx="-60" cy="27" r="3" fill="#8459eb"/></g></svg>`;
  }
  function setAlert(list) {
    const signals = list.filter(q => q.due || q.fresh);
    el('iqDot').hidden = !signals.length;
    el('btnInquiries').setAttribute('aria-label', signals.length ? `长期问题，${signals.length} 个问题有新线索或待回访` : '长期问题');
  }
  function refreshHome(immediate = false) {
    clearTimeout(refreshTimer);
    const request = ++homeTicket;
    const refresh = async () => {
      if (!state.token || document.hidden || isOpen()) return;
      try {
        const list = await tabRead(base, 'feed');
        if (request === homeTicket && state.token) setAlert(list);
      } catch {} // Never block the feed when upgrading or offline.
    };
    if (immediate) refresh();
    else refreshTimer = setTimeout(refresh, 1200);
  }
  function resume() {
    document.body.style.overflow = 'hidden';
  }
  function mount() {
    if (!isOpen()) {
      returningTo = document.activeElement;
      modal.classList.add('open');
    }
    resume();
  }
  function heading(title, back=true, refresh=true) {
    el('iqTitle').textContent = title;
    el('iqBack').hidden = !back;
    el('iqRefresh').hidden = !refresh;
    foot.replaceChildren();
  }
  function close(silent = false) {
    const active = isOpen();
    ++session; ++ticket; busy = false;
    readController?.abort(); readController = null;
    modal.removeAttribute('aria-busy');
    modal.classList.remove('open');
    body.replaceChildren(); foot.replaceChildren();
    board = fromItem = feedback = null; picked.clear();
    const prevFocus = returningTo;
    returningTo = null;
    if (!active) return;
    document.body.style.overflow = '';
    if (!silent) {
      if (prevFocus?.isConnected) prevFocus.focus({preventScroll:true});
      refreshHome();
    }
  }
  function reset() {
    close(true); drafts.clear(); form = {}; returningTo = null;
    clearTimeout(refreshTimer); ++homeTicket; setAlert([]);
  }
  function back() {
    if (busy && !confirm('操作还在处理中，离开后可重新打开核对结果。要离开吗？')) return;
    if (screen === 'list' || screen === 'first') close();
    else open(fromItem);
  }
  function focusTop() {
    body.scrollTop = 0;
    body.focus({preventScroll:true});
  }
  function message(error) {
    if (error.status === 409) {
      feedback = null; picked.clear();
      showToast(error.message + '，已保留本次草稿');
      if (board) load(board.id, pane, true);
      else open(fromItem);
    } else showToast(error.message || '网络中断，请重试');
  }
  async function run(task) {
    if (busy || !state.token) return;
    busy = true;
    const token = ++ticket;
    modal.setAttribute('aria-busy','true');
    const valid = () => token === ticket && isOpen() && state.token;
    try { await task(valid); }
    catch (e) { if (valid()) message(e); }
    finally {
      if (token === ticket) {
        busy = false;
        modal.removeAttribute('aria-busy');
      }
    }
  }
  async function open(item=null) {
    if (!state.token) return;
    mount();
    ++session; ++ticket; busy = false;
    const current = session;
    fromItem = item; board = feedback = null;
    picked.clear(); screen = 'list';
    heading(item ? '纳入长期问题' : '长期问题', false);
    body.innerHTML = '<p class="iq-note">正在整理问题…</p>';
    focusTop();
    try {
      const signal = nextReadSignal();
      const items = await call('', undefined, undefined, signal);
      if (current !== session || signal.aborted) return;
      setAlert(items);
      if (!items.length) return newQuestion(true);
      body.innerHTML = `<div class="iq-intro"><div>
        <small>${item?'添加依据':'我的研究'}</small><h2>${item?'放到哪个问题？':'哪些判断值得再看？'}</h2>
        <p>${item ? esc(item.title) : `${items.filter(q=>!q.paused).length} 个跟踪中 · ${items.filter(q=>q.due).length} 个待回访`}</p></div>${orbit()}</div>
        <div class="iq-list">${items.map(q => {
          const fresh = safeInt(q.fresh);
          const marked = safeInt(q.marked);
          return `<button class="iq-row" data-iq="board" ${attr(q.id)} ${q.paused && item ? 'disabled':''}>
          <span class="iq-line"><small>${q.paused ? '已暂停' : q.due ? '今天回访' : q.due_at ? day(q.due_at)+' 回访' : '尚未判断'}</small>
          ${fresh?`<b>${fresh} 条新线索</b>`:''}</span><strong>${esc(q.question)}</strong>
          ${q.last_judgment?`<span class="iq-preview">${esc(q.last_judgment)}</span>`:''}
          <span class="iq-line"><span>${marked} 条依据 · ${esc(q.terms.slice(0,2).join(' / '))}</span>${ebIcon('arrow')}</span>
        </button>`;
        }).join('')}</div>`;
      foot.innerHTML = btn('new',ebIcon('plus')+'新建问题','btn-primary');
    } catch (e) {
      if (e?.name === 'AbortError' || current !== session) return;
      body.innerHTML = `<div class="iq-empty">${esc(e.message)}<br>${btn('refresh','重试')}</div>`;
    }
  }
  function newQuestion(first=false) {
    ++session; screen = first ? 'first' : 'new';
    if (!form.id) form = {id:id(), question:'', terms:(fromItem?.tags||[]).filter(v=>v.length>=2 && v.length<=40).slice(0,3).join('，')};
    heading('新建长期问题',!first,false);
    body.innerHTML = `<div class="iq-intro"><div><small>长期问题</small><h2>想弄清什么？</h2><p>记下每次改变想法的理由。</p></div>${orbit()}</div>
      ${fromItem?`<p class="iq-note">第一条待核材料 · ${esc(fromItem.title)}</p>`:''}
      <label class="iq-field" for="iqQuestion">你的问题</label>
      <textarea class="textarea" id="iqQuestion" rows="3" maxlength="160" placeholder="例如，复习时先回忆，比直接重读记得更久吗？">${esc(form.question)}</textarea>
      <label class="iq-field" for="iqTerms">用哪些词找线索？</label>
      <input class="input" id="iqTerms" value="${esc(form.terms)}" maxlength="245" placeholder="主动回忆，间隔复习，重读" />
      <p class="iq-note">输入 1 到 6 个关键词，用逗号分开。任一词匹配就会推荐，归类由你决定。</p>
      ${fromItem ? '' : btn('example','填入示例','iq-text')}
      <div class="iq-local">${ebIcon('search')}<span>只匹配自己的收藏。新材料出现时，首页的长期问题会亮起提示。</span></div>`;
    foot.innerHTML=btn('create','开始跟踪 '+ebIcon('arrow'),'btn-primary');
    focusTop();
  }
  async function create() {
    const terms = form.terms.split(/[,，、;；\n]/).map(v=>v.trim()).filter(Boolean);
    if (form.question.trim().length < 3) return showToast('请写一个至少 3 个字的问题');
    if (!terms.length || terms.length>6 || terms.some(v=>v.length<2 || v.length>40)) return showToast('请填 1 到 6 个关键词，每个 2 到 40 字');
    await run(async valid => {
      const result = await call('', 'POST',{id:form.id, question:form.question.trim(), terms});
      if (!valid()) return;
      form = {};
      await load(result.id);
    });
  }
  async function load(key, next='sources', keep=false) {
    const req = ++session;
    ++ticket; busy = false;
    modal.removeAttribute('aria-busy');
    screen = 'board'; pane = next;
    const scroll = keep ? body.scrollTop : 0;
    if (!keep) {
      feedback = null; picked.clear(); board = null;
      heading('问题详情');
      body.innerHTML='<p class="iq-note">正在匹配收藏…</p>';
    }
    try {
      const signal = nextReadSignal();
      const data = await call('/'+uri(key), undefined, undefined, signal);
      if (req !== session || signal.aborted) return;
      if (fromItem && !data.paused) {
        const item = fromItem;
        if (!data.marked.some(s=>s.id===item.id)) {
          await call('/'+uri(key)+'/sources/'+uri(item.id),'PUT',{revision:data.revision,side:'pending'});
          if (req !== session) return;
          fromItem=null; showToast('已纳入待核材料');
          return load(key);
        }
        fromItem=null; showToast('这篇收藏已在问题中');
      }
      if (board && (data.revision !== board.revision || data.fingerprint !== board.fingerprint)) {
        feedback = null; picked.clear();
      }
      board = data;
      render(scroll);
      if (!keep) focusTop();
    } catch (e) {
      if (e?.name === 'AbortError' || req !== session) return;
      if (!board) {
        heading('未能打开问题',true,false);
        body.innerHTML=`<div class="iq-empty">${esc(e.message)}<br>${btn('back','返回列表')}</div>`;
      } else showToast('未能刷新，请检查网络后重试');
    }
  }
  function render(scroll=0) {
    heading('长期问题');
    const n = board.marked.length, last = board.history[0];
    const count = side => board.marked.filter(r=>r.side===side).length;
    const tally = Object.keys(label).map(side=>`<span class="iq-${side}">${label[side]} <b>${count(side)}</b></span>`).join('');
    body.innerHTML = `<header class="iq-summary">
      <div class="iq-line"><small>${board.paused?'已暂停': board.due?'待回访':last? day(last.due_at)+' 回访':'跟踪中'}</small><span>${esc(board.terms.join(' · '))}</span></div>
      <h2>${esc(board.question)}</h2>
      <div class="iq-tally">${tally}</div>
    </header><nav class="iq-tabs" aria-label="问题视图">
      ${[['sources','线索与依据'],['think','写判断'],['history','时间线']].map(([k,t])=>btn('tab',t,'',`data-pane="${k}" aria-pressed="${pane===k}"`)).join('')}
    </nav>
    ${pane==='sources' ? evidence() : pane==='think' ? judgment() : timeline()}`;
    if (board.paused) foot.innerHTML=btn('resume','恢复跟踪','btn-primary')+btn('delete','删除问题','iq-danger');
    else if (pane==='sources') foot.innerHTML=btn('pause','暂停','iq-text')+btn('think',n ? '写下判断 '+ebIcon('arrow'):'请先归类一条依据','btn-primary',n?'':'disabled');
    else if (pane==='think' && n) foot.innerHTML=btn('save', '记录判断并安排回访','btn-primary');
    else foot.innerHTML=btn('sources','看看线索','btn-primary');
    body.scrollTop = scroll;
  }
  function evidenceRow(s, marked) {
    const tag = board.changes[s.id] || (s.fresh ? '新线索' : '');
    return `<article class="iq-card" data-source="${esc(s.id)}">
      <div class="iq-line"><span>${day(s.created_at)} · ${esc(s.hits.join(' / ') || s.kind)}</span>${tag?`<b>${esc(tag)}</b>`:''}</div>
      <h4>${sourceText(s,s.title)}</h4>
      ${s.text?`<p class="iq-preview">${esc(s.text)}</p>`:''}
      ${!board.paused ? `<div class="iq-choices">
        ${Object.keys(label).map(k=>btn('mark',label[k], 'iq-'+k,`${attr(s.id)} data-side="${k}" aria-pressed="${s.side===k}"`)).join('')}
        ${btn('mark',marked?'移除':'忽略','iq-text',`${attr(s.id)} data-side="${marked?'remove':'dismissed'}"`)}
      </div>` : `<small>${esc(label[s.side] || '')}</small>`}
    </article>`;
  }
  function comparePassages() {
    const pairs = board.overlaps || [];
    if (!pairs.length) return '';
    const sources = new Map(board.marked.map(s=>[s.id,s]));
    const passage = id => {
      const s = sources.get(id);
      if (!s) return '';
      return `<div class="iq-match"><small>${esc(label[s.side] || '')} · ${esc(s.kind)}</small><h4>${sourceText(s,s.title)}</h4><p>${esc(s.text)}</p></div>`;
    };
    const opposite = pairs.some(p=>p.opposite);
    return `<details class="iq-compare"><summary>${opposite?'相似摘录被分到相反立场':'几条依据可能引用了同一段话'}</summary>
      <p class="iq-note">仅在你的服务器上比较摘录文字。请打开标题核对原始出处，看看是否为转载，或引用了同一项研究。相似程度无法证明来源相同。</p>
      ${pairs.map((pair,i)=>`<section><b>对照 ${i+1} · ${pair.opposite?'核对分歧发生在哪个条件':'检查出处是否独立'}</b>
        ${passage(pair.left)}${passage(pair.right)}</section>`).join('')}</details>`;
  }
  function evidence() {
    const {marked, candidates, dismissed, removed, history, paused} = board;
    const changes = Object.keys(board.changes).length;
    const removedCount = safeInt(removed);
    return `${history.length ? `<div class="iq-last">
       <small>上次判断 · ${date(history[0].created_at)}</small><p>${esc(history[0].judgment)}</p>
       <p class="iq-note">改变条件 · ${esc(history[0].reversal)}</p>
       ${changes+removedCount?`<b>依据有变化 · ${changes} 条新增或变更，${removedCount} 条移除或不可用</b>`:''}
       </div>`:''}
      ${comparePassages()}
      ${!paused && candidates.length ? `<h3>待判断 <small>${candidates.length} 条</small></h3>
        ${candidates.map(s=>evidenceRow(s,false)).join('')}`:''}
      ${!paused && !candidates.length ? `<div class="iq-empty">${marked.length?'当前线索已看完':'还没找到合适的材料'}<p>也可以打开任意收藏，在详情里点「纳入问题」。</p></div>`:''}
      ${marked.length ? `<h3>我的依据 <small>${marked.length} 条</small></h3>${marked.map(s=>evidenceRow(s,true)).join('')}`:''}
      ${board.unavailable?.length && !paused ? `<details class="iq-ignored"><summary>暂不可用的依据 · ${board.unavailable.length}</summary>
        <p class="iq-note">这些收藏已归档、待解析或不符合质量筛选。可保留等待恢复，也可解除关联腾出名额。原收藏和历史判断都会保留。</p>
        ${board.unavailable.map((s,i)=>`<p class="iq-line">${i+1} · ${esc(label[s.side] || '')}${btn('detach','解除关联','iq-text',attr(s.id))}</p>`).join('')}</details>`:''}
      ${dismissed.length && !paused?`<details class="iq-ignored"><summary>最近忽略的材料 · ${dismissed.length}</summary>
        ${dismissed.map(s=>`<p class="iq-line">${esc(s.title)}${btn('mark','恢复','iq-text',`${attr(s.id)} data-side="remove"`)}</p>`).join('')}</details>`:''}
      <p class="iq-note iq-end">匹配最近 360 条未归档收藏的标题、摘要和标签，同时查找历史标签和实体。每次最多展示 12 条候选，同一链接只推荐一次。</p>`;
  }
  function judgment() {
    const d = draft();
    if (board.paused) return '<p class="iq-empty">恢复跟踪后可继续记录判断。</p>';
    if (!board.marked.length) return '<p class="iq-empty">先在「线索与依据」选出值得参考的收藏。</p>';
    const last = board.history[0];
    return `<div class="iq-reason"><b>${ebIcon('spark')} 换个角度</b><p>${esc(board.gap)}</p></div>
      ${comparePassages()}
      <details id="iqChallenge" ${feedback || picked.size ? 'open':''}>
        <summary>请 AI 做反方推演</summary>
        <p class="iq-note">只发送问题和你勾选的 1 至 6 段材料给已配置的模型。不会附带你的判断、批注或聊天记录。请先确认摘录适合发送。</p>
        ${board.marked.map(s=>`<label class="iq-pick"><input type="checkbox" data-iq-pick="${esc(s.id)}" ${picked.has(s.id)?'checked':''} ${s.text.length<5?'disabled':''}/>
          <span><b>${esc(label[s.side] || '')} · ${esc(s.title)}</b><small>${esc(s.kind)}</small>${esc(s.text || '文字不足，请换一条材料')}</span></label>`).join('')}
        ${btn('ai','推演所选材料（'+picked.size+'）','btn-ai',`id="iqAsk" ${!picked.size?'disabled':''}`)}
        <div id="iqResult" aria-live="polite">${resultHtml()}</div>
      </details>
      ${last ? `<details class="iq-prev"><summary>上次的判断与推翻条件</summary><p>${esc(last.judgment)}</p><p>${esc(last.reversal)}</p></details>`:''}
      <label class="iq-field" for="iqJudgment">目前怎么看？</label>
      <textarea id="iqJudgment" class="textarea" rows="3" maxlength="1200" placeholder="写下暂时的判断，也可以写还不能确定的原因">${esc(d.judgment)}</textarea>
      <label class="iq-field" for="iqReversal">什么会让你改变想法？</label>
      <textarea id="iqReversal" class="textarea" rows="2" maxlength="500" placeholder="例如，同样的复习时间下，一周后得分没有提高">${esc(d.reversal)}</textarea>
      <label class="iq-field" for="iqAction">下一步验证 <small>选填，填写后加入待办</small></label>
      <input id="iqAction" class="input" maxlength="180" value="${esc(d.action)}" placeholder="安排一次对照，或补充缺失的依据"/>
      <label class="iq-field" for="iqDays">多久后回访？</label>
      <select class="input" id="iqDays">${[1,3,7,14,30,90].map(v=>`<option value="${v}" ${d.days===v?'selected':''}>${v} 天后</option>`).join('')}</select>
      <p class="iq-note">保存时关联全部 ${board.marked.length} 条已归类依据。到期后在首页提示，草稿只保留在本次页面中。</p>`;
  }
  function resultHtml() {
    if (!feedback) return '';
    return `<div class="iq-feedback"><small>${feedback.mode==='ai'?'AI 追问 · 引文已逐条匹配':'模型不可用或引文未通过核对 · 本地提示'}</small>
      <h4>${esc(feedback.question)}</h4>
      ${feedback.references.map(ref=>{
        const found=board.marked.find(s=>s.id===ref.id);
        return found?`<blockquote>${esc(ref.quote)}<br>${sourceText(found,ref.kind+' · '+found.title)}</blockquote>`:'';
      }).join('')}
      <p>${esc(feedback.test)}</p>
      ${btn('adopt','填入下一步验证','iq-text')}</div>`;
  }
  function timelineEntry(record, i) {
    return `<article class="iq-entry">
        <div class="iq-line"><small>${date(record.created_at)} · ${i?'历史判断':'最近判断'}</small>
        ${btn('copy',ebIcon('copy')+'复制','iq-text',attr(i))}</div>
        <h4>${esc(record.judgment)}</h4><b>改变想法的条件</b><p>${esc(record.reversal)}</p>
        ${record.action?`<p class="iq-task">${ebIcon('check')} ${record.action_done===null?'已移出待办':record.action_done?'已完成':'待验证'} · ${esc(record.action)}</p>`:''}
        <details class="iq-record-sources"><summary>当时的依据 · ${record.sources.length} 条</summary>
        ${record.sources.map(s=>`<p><small>${esc(label[s.side] || '')}　</small>${s.title?sourceText(s,s.title):'已移除或不可用'}</p>`).join('')}</details>
      </article>`;
  }
  function timeline() {
    return board.history.length ? `<div class="iq-history">${board.history.map((record,i) => timelineEntry(record,i)).join('')}</div>
      ${board.history.length%10===0&&!board.end?btn('more','更早的判断','iq-text'):''}`
      : '<div class="iq-empty">还没有记录。<p>写下第一次判断，回访时就能对照。</p></div>';
  }
  async function mark(item,side) {
    if (board.marked.some(s=>s.id===item && s.side===side)) return;
    const card = body.querySelector(`.iq-card[data-source="${CSS.escape(item)}"]`);
    const buttons = card ? Array.from(card.querySelectorAll('[data-iq="mark"][data-side]')) : [];
    const prevPressed = new Map(buttons.map(b => [b, b.getAttribute('aria-pressed')]));
    if (card) {
      card.classList.add('iq-pending-save');
      for (const b of buttons) {
        if (b.dataset.side === 'support' || b.dataset.side === 'against' || b.dataset.side === 'pending') {
          b.setAttribute('aria-pressed', String(b.dataset.side === side));
        }
      }
    }
    let succeeded = false;
    await run(async valid=>{
      await call(path()+'/sources/'+uri(item),'PUT',{revision:board.revision,side});
      if (!valid()) return;
      succeeded = true;
      showToast(label[side] ? '已标为'+label[side] : side==='dismissed'?'已忽略，可在页面底部恢复':'已移出分类');
      await load(board.id,'sources',true);
    });
    if (!succeeded && card?.isConnected) {
      card.classList.remove('iq-pending-save');
      for (const [b, val] of prevPressed) {
        if (val === null) b.removeAttribute('aria-pressed');
        else b.setAttribute('aria-pressed', val);
      }
    }
  }
  async function save() {
    const d = draft();
    if (d.judgment.trim().length<2 || d.reversal.trim().length<2) return showToast('请填写判断和改变想法的条件');
    if (!d.attempt) d.attempt=id();
    const { _ver: submittedVer, ...snap } = d;
    const key=board.id;
    return run(async valid=>{
      try {
        await call(path()+'/judgments','POST',{...selected(), ...snap});
      } catch (e) {
        if (!e.status && valid()) return showToast('保存结果未确认，可直接重试，不会重复创建待办');
        throw e;
      }
      if (!valid()) return;
      if (drafts.get(key) === d && d._ver === submittedVer) drafts.delete(key);
      invalidateTodos();
      showToast(snap.action.trim()?'已记录，验证行动已加入待办':'已记录，回访时会提醒你');
      await load(key,'history');
    });
  }
  async function challenge() {
    if (!picked.size || picked.size>6) return;
    return run(async valid=>{
      el('iqResult').innerHTML='<p class="iq-note" role="status">正在对照材料，核对引文…</p>';
      try {
        const response=await call(path()+'/challenge','POST',{...selected(),item_ids:[...picked]});
        if (!valid()) return;
        feedback=response;
        el('iqResult').innerHTML=resultHtml();
        el('iqResult').scrollIntoView({block:'nearest'});
      } catch (err) {
        if (valid()) el('iqResult').replaceChildren();
        throw err;
      }
    });
  }
  function pause(paused) {
    return run(async valid=>{
      await call(path(),'PATCH',{revision:board.revision,paused});
      if (valid()) await load(board.id);
    });
  }
  function remove() {
    if (!confirm('删除这个问题及其全部判断记录？原收藏和待办将保留。此操作不可撤销。')) return;
    return run(async valid=>{
      await call(path()+'?revision='+board.revision,'DELETE');
      if (!valid()) return;
      drafts.delete(board.id);
      open();
    });
  }
  function copyRecord(record) {
    const lines=[board.question,date(record.created_at),record.judgment,'','改变想法的条件',record.reversal];
    if(record.action) lines.push('','下一步',record.action);
    lines.push('','当时的依据',...record.sources.map(s=>`· ${label[s.side]}　${s.title||'已移除或不可用'}`));
    return copyTextToClipboard(lines.join('\n')).then(()=>showToast('已复制这次判断')).catch(()=>showToast('无法访问剪贴板'));
  }
  body.addEventListener('input', event=>{
    const target=event.target, value=target.value;
    if (target.id==='iqQuestion') form.question=value;
    if (target.id==='iqTerms') form.terms=value;
    const field={iqJudgment:'judgment',iqReversal:'reversal',iqAction:'action',iqDays:'days'}[target.id];
    if (field && board) {
      const d=draft();
      d[field]=field==='days'?Number(value):value;
      d._ver=(d._ver || 0)+1;
      delete d.attempt;
    }
  });
  body.addEventListener('change',event=>{
    const field=event.target, source=field.dataset.iqPick;
    if (!source) return;
    if (busy || (field.checked && picked.size>=6)) {
      field.checked=picked.has(source);
      if (!busy) showToast('每次最多选 6 段材料');
      return;
    }
    if (field.checked) picked.add(source); else picked.delete(source);
    feedback=null; el('iqResult').replaceChildren();
    el('iqAsk').disabled=!picked.size;
    el('iqAsk').textContent='推演所选材料（'+picked.size+'）';
  });
  document.addEventListener('click', event=>{
    const button=event.target.closest('[data-iq]');
    if (event.target===modal && !busy) return close();
    if (!button || !state.token || button.disabled) return;
    const {iq,id:key,pane:next,side}=button.dataset;
    if (busy && iq!=='back' && iq!=='close') return;
    switch(iq) {
      case 'open': return open();
      case 'attach': {
        const item=state.currentDetailObj;
        if (!item || item.id!==key) return;
        const attached={id:key,title:item.parsed_title || '未命名收藏',tags:item.tags||[]};
        closeDetail();
        return open(attached);
      }
      case 'back': return back();
      case 'close': return close();
      case 'new': return newQuestion();
      case 'example':
        form.question='复习时先回忆，比直接重读记得更久吗？';
        form.terms='主动回忆，间隔复习，重读';
        el('iqQuestion').value=form.question;
        el('iqTerms').value=form.terms;
        return;
      case 'create': return create();
      case 'board': return load(key);
      case 'refresh': return board ? load(board.id,pane,true) : open(fromItem);
      case 'sources': case 'think': case 'tab':
        pane=next||iq; render(); focusTop(); return;
      case 'source': return openDetail(key);
      case 'detach':
        if (confirm('解除这条暂不可用的关联？原收藏和历史判断会保留。')) return mark(key,'remove');
        return;
      case 'mark': return mark(key,side);
      case 'pause': return pause(true);
      case 'resume': return pause(false);
      case 'delete': return remove();
      case 'save': return save();
      case 'ai': return challenge();
      case 'adopt':
        if (!feedback || (draft().action && !confirm('用这个建议替换下一步？'))) return;
        draft().action=feedback.test;
        delete draft().attempt;
        el('iqAction').value=feedback.test; el('iqAction').focus(); return;
      case 'copy': return copyRecord(board.history[Number(key)]);
      case 'more':
        return run(async valid=>{
          const startIdx = board.history.length;
          const older=await call(path()+'/judgments?before='+board.history[startIdx-1].seq);
          if (!valid()) return;
          board.history.push(...older); board.end=older.length<10;
          const histEl = body.querySelector('.iq-history');
          const moreBtn = body.querySelector('[data-iq="more"]');
          if (histEl) {
            if (older.length) {
              histEl.insertAdjacentHTML('beforeend', older.map((rec, offset) => timelineEntry(rec, startIdx + offset)).join(''));
            }
            if (moreBtn && (board.end || board.history.length % 10 !== 0)) moreBtn.remove();
          } else {
            render(body.scrollTop);
          }
        });
    }
  });
  return {open,isOpen,back,reset,refreshHome,resume};
})();
