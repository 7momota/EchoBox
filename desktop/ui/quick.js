(() => {
  const invoke = window.__TAURI__.core.invoke;
  const listen = window.__TAURI__.event.listen;

  const qText = document.getElementById('qText');
  const qNote = document.getElementById('qNote');
  const qStatus = document.getElementById('qStatus');
  const btnSend = document.getElementById('btnSend');
  const btnCancel = document.getElementById('btnCancel');
  const btnGrabClip = document.getElementById('btnGrabClip');

  function setStatus(ok, msg) {
    qStatus.className = 'status ' + (ok ? 'ok' : 'err');
    qStatus.textContent = (ok ? '✅ ' : '❌ ') + msg;
  }

  async function pullClipboard(autoOnlyIfEmpty) {
    try {
      const clip = await invoke('get_clipboard_preview');
      if (clip && (!autoOnlyIfEmpty || !qText.value.trim())) {
        qText.value = clip;
      }
    } catch {}
  }

  async function submit() {
    btnSend.disabled = true;
    setStatus(true, '正在投递并同步到服务器...');
    try {
      const res = await invoke('submit_quick_ingest', {
        rawText: qText.value,
        userNote: qNote.value,
      });
      setStatus(res.ok, res.message);
      if (res.ok) {
        qText.value = '';
        qNote.value = '';
        setTimeout(() => {
          qStatus.className = 'status';
          invoke('hide_quick_window').catch(() => {});
        }, 700);
      }
    } catch (err) {
      setStatus(false, String(err));
    } finally {
      btnSend.disabled = false;
    }
  }

  btnGrabClip.addEventListener('click', () => pullClipboard(false));
  btnCancel.addEventListener('click', () => invoke('hide_quick_window').catch(() => {}));
  btnSend.addEventListener('click', submit);

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      invoke('hide_quick_window').catch(() => {});
    } else if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      submit();
    }
  });

  listen('echobox:quick-opened', () => {
    qStatus.className = 'status';
    pullClipboard(true).finally(() => qText.focus());
  });

  pullClipboard(true);
})();
