(() => {
  const invoke = window.__TAURI__.core.invoke;
  const listen = window.__TAURI__.event.listen;

  const $ = (id) => document.getElementById(id);
  const inName = $('inName');
  const inUrl = $('inUrl');
  const inToken = $('inToken');
  const statusBox = $('statusBox');
  const serverList = $('serverList');
  const savedCard = $('savedCard');
  const btnSaveConnect = $('btnSaveConnect');
  const btnTest = $('btnTest');
  const btnFillLocal = $('btnFillLocal');
  const btnOpenWorkspace = $('btnOpenWorkspace');
  const btnOpenDocs = $('btnOpenDocs');
  const chkAutostart = $('chkAutostart');
  const lblAutostart = $('lblAutostart');

  function setStatus(ok, msg) {
    statusBox.className = 'status ' + (ok ? 'ok' : 'err');
    statusBox.textContent = (ok ? '✅ ' : '❌ ') + msg;
  }

  function clearStatus() {
    statusBox.className = 'status';
    statusBox.textContent = '';
  }

  async function refreshState() {
    try {
      const st = await invoke('get_app_state');
      $('badgeVersion').textContent = 'v' + st.version;
      const hk = st.hotkey || '托盘菜单触发';
      $('badgeHotkey').textContent = '全局速记：' + hk;
      $('inlineHotkey').textContent = hk;
      chkAutostart.checked = Boolean(st.autostart);
      lblAutostart.textContent = st.autostart ? '已开启' : '已关闭';

      serverList.innerHTML = '';
      if (st.servers && st.servers.length > 0) {
        savedCard.style.display = 'block';
        btnOpenWorkspace.style.display = 'inline-block';
        for (const srv of st.servers) {
          const isActive = srv.id === st.active_server_id;
          if (isActive && !inUrl.value.trim()) {
            inName.value = srv.name;
            inUrl.value = srv.base_url;
          }
          const row = document.createElement('div');
          row.className = 'srv-item' + (isActive ? ' active' : '');

          const meta = document.createElement('div');
          meta.className = 'srv-meta';
          const nameEl = document.createElement('div');
          nameEl.className = 'srv-name';
          nameEl.textContent = (isActive ? '✓ ' : '') + srv.name + (srv.is_local ? ' · 本机' : ' · 云同步');
          const urlEl = document.createElement('div');
          urlEl.className = 'srv-url';
          urlEl.textContent = srv.base_url;
          meta.appendChild(nameEl);
          meta.appendChild(urlEl);

          const actions = document.createElement('div');
          actions.style.display = 'flex';
          actions.style.gap = '6px';

          const btnUse = document.createElement('button');
          btnUse.type = 'button';
          btnUse.className = isActive ? 'btn btn-primary' : 'btn';
          btnUse.style.padding = '6px 11px';
          btnUse.style.fontSize = '12px';
          btnUse.textContent = isActive ? '打开' : '切换';
          btnUse.addEventListener('click', async () => {
            try {
              await invoke('activate_server', { id: srv.id });
            } catch (err) {
              setStatus(false, String(err));
            }
          });

          const btnDel = document.createElement('button');
          btnDel.type = 'button';
          btnDel.className = 'btn btn-danger';
          btnDel.textContent = '删除';
          btnDel.addEventListener('click', async () => {
            try {
              await invoke('delete_server', { id: srv.id });
              inName.value = '';
              inUrl.value = '';
              inToken.value = '';
              await refreshState();
            } catch (err) {
              setStatus(false, String(err));
            }
          });

          actions.appendChild(btnUse);
          actions.appendChild(btnDel);
          row.appendChild(meta);
          row.appendChild(actions);
          serverList.appendChild(row);
        }
      } else {
        savedCard.style.display = 'none';
        btnOpenWorkspace.style.display = 'none';
      }
    } catch (err) {
      setStatus(false, '加载状态失败：' + String(err));
    }
  }

  btnFillLocal.addEventListener('click', () => {
    inName.value = '本机 EchoBox';
    inUrl.value = 'http://127.0.0.1:8000';
    inToken.focus();
    clearStatus();
  });

  btnTest.addEventListener('click', async () => {
    btnTest.disabled = true;
    setStatus(true, '正在检测服务器连通性与鉴权...');
    try {
      const res = await invoke('test_server_connection', {
        url: inUrl.value,
        token: inToken.value,
      });
      if (res.normalized_url) inUrl.value = res.normalized_url;
      setStatus(res.ok, res.message);
    } catch (err) {
      setStatus(false, String(err));
    } finally {
      btnTest.disabled = false;
    }
  });

  btnSaveConnect.addEventListener('click', async () => {
    btnSaveConnect.disabled = true;
    setStatus(true, '正在验证并加密保存配置...');
    try {
      const res = await invoke('save_and_connect_server', {
        name: inName.value,
        url: inUrl.value,
        token: inToken.value,
      });
      if (res.normalized_url) inUrl.value = res.normalized_url;
      setStatus(res.ok, res.message);
      if (res.ok) {
        inToken.value = '';
        await refreshState();
      }
    } catch (err) {
      setStatus(false, String(err));
    } finally {
      btnSaveConnect.disabled = false;
    }
  });

  btnOpenWorkspace.addEventListener('click', async () => {
    try {
      await invoke('open_workspace');
    } catch (err) {
      setStatus(false, String(err));
    }
  });

  chkAutostart.addEventListener('change', async () => {
    try {
      const enabled = await invoke('set_autostart', { enabled: chkAutostart.checked });
      chkAutostart.checked = Boolean(enabled);
      lblAutostart.textContent = enabled ? '已开启' : '已关闭';
    } catch (err) {
      chkAutostart.checked = !chkAutostart.checked;
      setStatus(false, String(err));
    }
  });

  btnOpenDocs.addEventListener('click', () => {
    invoke('open_external_url', {
      url: 'https://github.com/7momota/EchoBox/blob/main/docs/DEPLOYMENT.md',
    }).catch(() => {});
  });

  listen('echobox:refresh-state', () => {
    refreshState();
  });

  refreshState();
})();
