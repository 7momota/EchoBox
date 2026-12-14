// Two-step verification for the private WeCom intake. The raw sender ID never enters the UI.
const Privacy = (() => {
  const box=document.getElementById('kfPrivacy'), path='/api/v1/settings/kf-gate';
  let code='', until=0, timer, epoch=0, busy=false;
  const button=(key,title,member='')=>`<button type="button" class="btn btn-sm" data-kf="${key}" data-member="${esc(member)}">${title}</button>`;
  function hideCode() {
    ++epoch; clearTimeout(timer);
    code=''; until=0;
    box.querySelector('[data-pair-secret]')?.remove();
  }
  function reset() {
    hideCode(); box.hidden=true; box.replaceChildren();
  }
  async function refresh() {
    const stamp=epoch;
    if (!state.token || state.tab!=='settings' || document.hidden) return;
    try {
      const info=await apiFetch(path);
      if(stamp===epoch) render(info);
    } catch {
      if (stamp===epoch && code && until>Date.now()) timer=setTimeout(refresh,5000);
    }
  }
  function render(info) {
    if (!state.token || !info || info.mode==='disabled') return reset();
    clearTimeout(timer);
    box.hidden=false;
    let html=`<div class="card-title"><span>微信客服收件保护</span></div>`;
    if(info.mode==='configured') html+='<p class="sub">服务器已指定允许的微信账号，仅接收名单内的消息。</p>';
    if(info.mode==='unrestricted') html+='<p class="sub">暂未限制发送人。可在服务器配置允许的微信账号，或启用受保护的 HTTPS 入口。</p>';
    if(info.mode==='paired'){
      if (!info.expires_in || until<=Date.now() || info.pending) code='';
      html+=`<p class="sub">仅接收已绑定账号的消息。未绑定的转发会跳过，绑定后需要重新发送。</p>
        ${info.members.map(m=>`<div class="row" style="justify-content:space-between;margin-top:10px"><span>${m.preserved?'原有微信':'已绑定微信'} · ${esc(m.id.slice(-6))}</span>${info.members.length>1?button('remove','移除',m.id):''}</div>`).join('')}
        <div style="margin-top:13px">`;
      if (info.pending) {
        html+=`<p>收到账号 ${esc(info.pending.slice(-6))} 的请求。仅在你刚用本人微信发送绑定码时确认。</p>
            <div class="row">${button('confirm','确认绑定',info.pending)}${button('cancel','取消')}</div>`;
      } else if(code && state.tab==='settings'){
        html+=`<div data-pair-secret><p class="sub">在 3 分钟内，用要绑定的微信把这串文字单独发送给已配置的微信客服，再回来确认。请勿转发给别人。</p>
          <p style="overflow-wrap:anywhere"><code>${esc(code)}</code></p>
          <div class="row">${button('copy','复制绑定码')}${button('refresh','检查请求')}${button('cancel','取消')}</div></div>`;
      } else {
        html+=`<div class="row">${button('issue',info.members.length?'绑定其他微信':'绑定微信')}${button('refresh','刷新')}</div>`;
      }
      html+='</div>';
      if (info.expires_in && !document.hidden && state.tab==='settings') timer=setTimeout(refresh,4500);
    }
    box.innerHTML=html;
  }
  box.addEventListener('click',async event=>{
    const trigger=event.target.closest('[data-kf]');
    if(!trigger || busy || !state.token) return;
    const {kf:action,member}=trigger.dataset;
    if(action==='refresh') return refresh();
    if(action==='remove'&&!confirm('移除绑定后，这个微信的后续消息将不再入库。确定移除？')) return;
    const stamp=++epoch;
    busy=true;
    try {
      if(action==='copy'){
        if (!code || until<=Date.now()) return refresh();
        await copyTextToClipboard(code);
        return showToast('已复制，发送给自己的微信客服后回来确认');
      }
      const result=await apiFetch(path,{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({action,member})});
      if(stamp!==epoch || !state.token) return;
      code=result.code||'';
      until=Date.now()+(result.expires_in||0)*1000;
      if(action==='confirm') showToast('绑定成功，现在可以转发收藏了');
      await refresh();
    } catch(e) {
      if(stamp===epoch) { showToast(e.message); refresh(); }
    } finally { busy=false; }
  });
  document.addEventListener('visibilitychange',()=>{
    if (document.hidden) clearTimeout(timer);
    else if (state.token && state.tab==='settings') refresh();
  });
  return {reset,render,refresh,hideCode};
})();
