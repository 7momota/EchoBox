(() => {
  const invoke = window.__TAURI__.core.invoke;
  const listen = window.__TAURI__.event.listen;

  const $ = (id) => document.getElementById(id);
  const inName = $('inName');
  const inUrl = $('inUrl');
  const inToken = $('inToken');
  const inPairCode = $('inPairCode');
  const statusBox = $('statusBox');
  const serverList = $('serverList');
  const savedCard = $('savedCard');
  const btnSaveConnect = $('btnSaveConnect');
  const btnPairConnect = $('btnPairConnect');
  const btnTest = $('btnTest');
  const btnFillLocal = $('btnFillLocal');
  const btnOpenWorkspace1 = $('btnOpenWorkspace1');
  const btnOpenWorkspace2 = $('btnOpenWorkspace2');
  const btnOpenDocs = $('btnOpenDocs');
  const chkAutostart = $('chkAutostart');
  const lblAutostart = $('lblAutostart');
  const envDropZone = $('envDropZone');
  const envFileInput = $('envFileInput');

  const localUrl = 'http://127.0.0.1:8000';
  function serverName() {
    if (inName.value.trim()) return inName.value.trim();
    return inUrl.value.trim().replace(/\/$/, '') === localUrl ? '本机 EchoBox' : '';
  }

  async function probeLocal() {
    try {
      const version = await invoke('probe_local_server');
      $('localHint').hidden = !version;
      if (version) $('localStatus').textContent = '检测到本机 EchoBox v' + version + ' 正在运行';
    } catch {
      $('localHint').hidden = true;
    }
  }

  $('importLocal').addEventListener('click', () => {
    switchMode('env');
    btnFillLocal.click();
    envFileInput.click();
  });
  inPairCode.addEventListener('input', () => {
    const code = inPairCode.value.toUpperCase().replace(/[^A-Z0-9]/g, '').slice(0, 8);
    inPairCode.value = code.length > 4 ? code.slice(0, 4) + '-' + code.slice(4) : code;
  });
  for (const field of [inName, inUrl, inToken, inPairCode]) {
    field.addEventListener('keydown', event => {
      if (event.key !== 'Enter' || event.isComposing || event.repeat) return;
      event.preventDefault();
      const mode = document.querySelector('.mode-tab.active').dataset.mode;
      if (mode === 'pair' && !inPairCode.value) return inPairCode.focus();
      ({pair:btnPairConnect, env:envFileInput, token:btnSaveConnect})[mode].click();
    });
  }
  inUrl.addEventListener('input', () => {
    if (!inName.closest('details').open) inName.value = '';
  });

  function setStatus(ok, msg) {
    statusBox.className = 'status ' + (ok ? 'ok' : 'err');
    statusBox.textContent = (ok ? '✅ ' : '❌ ') + msg;
  }

  function clearStatus() {
    statusBox.className = 'status';
    statusBox.textContent = '';
  }

  function switchMode(mode) {
    document.querySelectorAll('.mode-tab').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.mode === mode);
    });
    document.querySelectorAll('.mode-pane').forEach((pane) => {
      pane.classList.toggle('active', pane.id === 'pane-' + mode);
    });
    document.querySelector('label[for=inUrl]').textContent = mode === 'env'
      ? '服务器地址（留空从 .env 识别本机端口）' : '服务器地址（远程需 HTTPS）';
    clearStatus();
  }

  document.querySelectorAll('.mode-tab').forEach((btn) => {
    btn.addEventListener('click', () => switchMode(btn.dataset.mode));
  });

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
      const hasServers = st.servers && st.servers.length > 0;
      savedCard.style.display = hasServers ? 'block' : 'none';
      btnOpenWorkspace1.style.display = hasServers ? 'inline-block' : 'none';
      btnOpenWorkspace2.style.display = hasServers ? 'inline-block' : 'none';

      if (hasServers) {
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
      }
    } catch (err) {
      setStatus(false, '加载状态失败：' + String(err));
    }
  }

  btnFillLocal.addEventListener('click', () => {
    inName.value = '本机 EchoBox';
    inUrl.value = localUrl;
    clearStatus();
  });

  btnPairConnect.addEventListener('click', async () => {
    if (!/^[A-Z0-9]{4}-[A-Z0-9]{4}$/.test(inPairCode.value)) {
      setStatus(false, '请输入 8 位配对码');
      return;
    }
    btnPairConnect.disabled = true;
    setStatus(true, '正在用配对码换取本机加密凭据...');
    try {
      const res = await invoke('pair_and_connect_server', {
        name: serverName(),
        url: inUrl.value,
        code: inPairCode.value,
      });
      if (res.normalized_url) inUrl.value = res.normalized_url;
      setStatus(res.ok, res.message);
      if (res.ok) {
        inPairCode.value = '';
        await refreshState();
      }
    } catch (err) {
      setStatus(false, String(err));
    } finally {
      btnPairConnect.disabled = false;
    }
  });

  async function handleEnvFile(file) {
    if (!file) return;
    if (file.size > 128 * 1024) {
      setStatus(false, '文件过大，请确认选择的是 EchoBox 的 .env 文件');
      return;
    }
    setStatus(true, '正在读取 .env 并验证服务器连通性...');
    try {
      const text = await file.text();
      const res = await invoke('import_env_and_connect', {
        envText: text,
        customUrl: inUrl.value,
        name: serverName(),
      });
      if (res.normalized_url) inUrl.value = res.normalized_url;
      setStatus(res.ok, res.message);
      if (res.ok) await refreshState();
    } catch (err) {
      setStatus(false, String(err));
    } finally {
      envFileInput.value = '';
    }
  }

  envDropZone.addEventListener('click', () => envFileInput.click());
  envFileInput.addEventListener('change', (e) => handleEnvFile(e.target.files?.[0]));
  envDropZone.addEventListener('dragover', (e) => {
    e.preventDefault();
    envDropZone.classList.add('dragover');
  });
  envDropZone.addEventListener('dragleave', () => envDropZone.classList.remove('dragover'));
  envDropZone.addEventListener('drop', (e) => {
    e.preventDefault();
    envDropZone.classList.remove('dragover');
    handleEnvFile(e.dataTransfer?.files?.[0]);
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
        name: serverName(),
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

  const openWs = async () => {
    try {
      await invoke('open_workspace');
    } catch (err) {
      setStatus(false, String(err));
    }
  };
  btnOpenWorkspace1.addEventListener('click', openWs);
  btnOpenWorkspace2.addEventListener('click', openWs);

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
    probeLocal();
  });

  refreshState();
  probeLocal();
})();
