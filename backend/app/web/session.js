    // Upgrade previously saved credentials only in a browser tab. Android injects its
    // selected profile after unlocking. Never import a fragment into the native vault.
    const sessionKey = 'echobox_access_token';
    function browserSession(token) {
      try {
        if (window.EchoBoxNative || !token) sessionStorage.removeItem(sessionKey);
        else sessionStorage.setItem(sessionKey, token);
        localStorage.removeItem(sessionKey);
      } catch {}
    }

    function bootstrapSession() {
      if (location.protocol !== 'https:' && !['localhost','127.0.0.1','[::1]'].includes(location.hostname)) return '';
      let token = '';
      try {
        if (!window.EchoBoxNative) {
          token = sessionStorage.getItem(sessionKey) || localStorage.getItem(sessionKey) || '';
        }
        // Legacy WeCom bookmarks. New links never embed the access token.
        const fragment = new URLSearchParams(location.hash.slice(1));
        if (fragment.has('token')) {
          history.replaceState(null, '', location.pathname + location.search);
          if (!window.EchoBoxNative && location.protocol === 'https:') {
            token = (fragment.get('token') || '').trim() || token;
          }
        }
        for (const key of Object.keys(localStorage)) {
          if (key.startsWith('echobox_cache_')) localStorage.removeItem(key);
        }
      } catch {}
      browserSession(token);
      return token;
    }

    function saveOfflineCache(key, data) {
      if (!state.token) return;
      try {
        const s = JSON.stringify(data);
        if (window.EchoBoxNative) window.EchoBoxNative.cacheOfflineSnapshot(key, s);
        else if (s.length < 400000) {
          tabSnapshots.delete(key);
          tabSnapshots.set(key, s);
          if (tabSnapshots.size > 25) tabSnapshots.delete(tabSnapshots.keys().next().value);
        }
      } catch {}
    }
    function readOfflineCache(key) {
      try {
        const nativeRaw = window.EchoBoxNative?.readOfflineSnapshot?.(key);
        if (nativeRaw) return JSON.parse(nativeRaw);
      } catch {}
      try {
        const raw = tabSnapshots.get(key);
        return raw ? JSON.parse(raw) : null;
      } catch {}
      return null;
    }
    function setOfflineMode(isOffline) {
      state.offline = Boolean(isOffline);
      document.getElementById('offlineBanner')?.classList.toggle('hidden', !state.offline);
    }
    function retryReconnect() {
      if (!state.token) return;
      if (!mediaReady) return renderAuthGate();
      setOfflineMode(false);
      loadFeed(false);
      loadReview(false);
    }

    // ==================== Native Bridge Helpers ====================
    function isAndroidNative() {
      try { return Boolean((window.EchoBoxAndroid || window.EchoBoxNative)?.isNative?.()); } catch { return false; }
    }
    function initNativeBridgeUi() {
      if (!isAndroidNative()) return;
      document.getElementById('btnNativeSettings')?.classList.remove('hidden');
      document.getElementById('nativeCookieHelperRow')?.classList.remove('hidden');
      document.getElementById('btnCheckNativeOta')?.classList.remove('hidden');
      document.getElementById('btnOpenNativeCfgCard')?.classList.remove('hidden');
      try { window.EchoBoxNative.setThemeMode(resolveEffectiveDark(state.themeMode)); } catch {}
      try {
        const ssJson = window.EchoBoxNative.getRecentScreenshots?.();
        if (ssJson) window.EchoBoxWeb.onRecentScreenshotsLoaded(ssJson);
      } catch {}
      try {
        const clipUrl = window.EchoBoxNative.checkClipboardLink?.();
        if (clipUrl) window.EchoBoxWeb.onClipboardDetected(clipUrl);
      } catch {}
    }
    function openNativeSettings() {
      try { window.EchoBoxNative?.openNativeSettings(); } catch {}
    }
    function openNativeCookieHelper(platform) {
      try { window.EchoBoxNative?.openCookieHelper(platform); } catch {}
    }
    function triggerNativeOtaCheck() {
      try {
        window.EchoBoxNative?.checkAppUpdate();
        showToast('🔄 正在检查更新...');
      } catch {}
    }

    function maybeTriggerNativeOta(remoteApkCode) {
      if (!Number.isSafeInteger(remoteApkCode) || remoteApkCode <= 0 || !isAndroidNative()) return;
      if (remoteApkCode <= state.lastNotifiedApkCode) return;
      try {
        const bridge = window.EchoBoxAndroid || window.EchoBoxNative;
        if (!bridge.checkAppUpdateSilent) return;
        const localCode = JSON.parse(bridge.getAppInfo()).versionCode;
        if (!Number.isSafeInteger(localCode) || remoteApkCode <= localCode) return;
        state.lastNotifiedApkCode = remoteApkCode;
        bridge.checkAppUpdateSilent?.();
      } catch {}
    }

    function clearSensitiveDom() {
      clearSelectedFile();
      closeLightbox();
      hideDupPrompt();
      document.getElementById('lightboxImg')?.removeAttribute('src');
      document.querySelectorAll('input[type=password], #mainApp textarea, #mainApp input:not([type]), #mainApp input[type=text], #mainApp input[type=search], #mainApp input[type=url], #mainApp input[type=file], #promptModalInput, #cmdPaletteInput, #searchInput, #ingestText, #ingestNote')
        .forEach(el => { el.value = ''; });
      ['graphHubsStrip','graphTelemetryHud','graphInspectorPane','dossierList','dossierDetailPane',
       'radarFeedList','analyticsContainer','rulesList','llmStatusHint','asrStatusHint','cookieStatusHint',
       'sysStatusText','dbDiagBox','mcpConfigPreview','smartClusterBody','flashReviewBody','lightboxCaption',
       'cmdPaletteList','nativeScreenshotsStrip','clipboardBanner','selectedDocBadge',
       'uTodayTok','uTodayCost','uMonthTok','uMonthCost','uAllTok','uAllCost',
       'feedList','feedNotice','facetsStrip','activeFilterBanner','quarantineBanner', 'modalBody', 'modalHeaderBadges', 'backupListBox', 'kbChatList',
       'digestList', 'digestDetailPane', 'todoList', 'desktopCollectionList',
       'mobileColStrip', 'activeCollectionBanner', 'usageOpBreakdown'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.innerHTML = '';
      });
      document.getElementById('activeCollectionBanner')?.classList.add('hidden');
    }

    function unchanged(key, value) {
      const signature = responseTags.get(value) || JSON.stringify(value);
      if (signatures.get(key) === signature) return true;
      signatures.set(key, signature);
      return false;
    }

    function cancelReads(except) {
      for (const [path, job] of pendingReads) {
        if (job.scope !== except) {
          job.controller.abort();
          pendingReads.delete(path);
        }
      }
    }

    // An intent and the subsequent navigation share one request. A completed
    // intent is consumed once. Explicit refreshes after writes always revalidate.
    function tabRead(path, scope, prefetch = false, signal) {
      const active = pendingReads.get(path);
      if (signal?.aborted) return Promise.reject(new DOMException('已取消', 'AbortError'));
      if (active && !active.controller.signal.aborted) {
        if (!prefetch) {
          active.scope = scope;
          active.prefetch = false;
        }
        return active.promise;
      }
      const hit = intents.get(path);
      if (hit && Date.now() - hit.ts < 5000) {
        if (!prefetch) intents.delete(path);
        return Promise.resolve(hit.data);
      }
      const controller = new AbortController();
      const cancel = () => controller.abort();
      signal?.addEventListener('abort', cancel, {once:true});
      const job = {scope, prefetch, controller, promise:null};
      job.promise = apiFetch(path, {signal: controller.signal}).then(data => {
        if (controller.signal.aborted) throw new DOMException('已取消', 'AbortError');
        if (job.prefetch) _lruSet(intents, path, data, 16);
        return data;
      }).finally(() => {
        signal?.removeEventListener('abort', cancel);
        if (pendingReads.get(path) === job) pendingReads.delete(path);
      });
      pendingReads.set(path, job);
      return job.promise;
    }

    function resetReadState() {
      cancelReads();
      responseTags = new WeakMap();
      for (const cache of [etags, signatures, todoBuckets, intents, markdownCache, timeCache]) cache.clear();
      if (idleWarmup !== null) (window.cancelIdleCallback || clearTimeout)(idleWarmup);
      idleWarmup = null;
      mediaReady = false;
      healthRequest = null;
      cancelAnimationFrame(scrollFrame);
      modelDirty = standaloneVision = false;
      guideDismissed = false;
      try { sessionStorage.removeItem('echobox_guide_dismissed'); } catch {}
      feedReady = false;
      setPairMode(false);
      document.getElementById('onboardingGuide').classList.add('hidden');
      document.getElementById('guideModel').textContent = '🤖 30 秒配置 AI 摘要';
      document.querySelectorAll('#tab-settings details').forEach(el => { el.open = false; });
      document.querySelectorAll('#settingsOverview span, .settings-fold summary .badge').forEach(el => { el.textContent = ''; });
      document.querySelectorAll('#modelPresets button').forEach(el => el.removeAttribute('aria-pressed'));
      document.getElementById('promptSelect').replaceChildren();
      for (const id of ['kbCollectionSelect','graphCollectionFilter','dossierColSelect','radarColSelect','ruleColSelect']) {
        document.getElementById(id)?.replaceChildren();
      }
      state.radarPresets = [];
      state.facets = null;
      state.tagFilter = state.categoryFilter = null;
      state.viewFilter = 'active';
      state.sourceFilter = 'all';
      document.querySelectorAll('#sourcePills [data-source]').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.source === 'all');
      });
      state.trustedOnly = false;
      document.getElementById('btnTrustedOnly')?.classList.remove('active');
      setPairedControls(false);
      document.getElementById('todoList').removeAttribute('data-filter');
    }

    function clearAuthSession(clearServerCookie = false) {
      devicesPanel.replaceChildren();
      clearPairCode();
      sessionEpoch++;
      state.lastNotifiedApkCode = 0;
      state.lastSoftUpdateCheckMs = 0;
      resetReadState();
      if (state.voiceRecording) cancelVoiceRecord();
      state.voiceChunks = [];
      state.clipboardPromptUrl = null;
      state.nativeScreenshots = [];
      state.lightboxImages = [];
      state.detailSnapshotData = null;
      state.detailEditTags = [];
      state.prompts = {};
      state.schedule = null;
      state.dossiers = [];
      state.activeDossierId = null;
      state.radarFeeds = [];
      state.autoRules = [];
      state.graphData = state.graphSelectedId = null;
      state.cmdPaletteEntries = [];
      state.liveStages = {};
      state.expandedCollapsedIds.clear();
      state.liveDirtyIds.clear();
      clearTimeout(state.liveRefreshTimer);
      state.digestSeq++;
      state.detailReqSeq++;
      if (typeof disconnectEventStream === 'function') disconnectEventStream();
      clearTimeout(state.pollTimer);
      clearTimeout(state.detailPollTimer);
      state.pollTimer = null;
      state.detailPollTimer = null;
      closeCmdPalette();
      closeInputDialog(null);
      closeDetail();
      if (typeof closeSmartClustersModal === 'function') closeSmartClustersModal();
      if (typeof closeFlashReview === 'function') closeFlashReview();
      state.batchMode = false;
      state.selectedBatchIds.clear();
      state.smartClusters = [];
      state.flashDeck = [];
      state.flashIdx = 0;
      clearTimeout(state.searchDebounceTimer);
      state.searchDebounceTimer = null;
      if (typeof updateBatchDock === 'function') updateBatchDock();
      browserSession('');
      tabSnapshots.clear();
      document.getElementById('gateTokenInput').value = '';
      clearTimeout(mediaRenewTimer);
      Study.reset();
      Inquiry.reset();
      Privacy.reset();
      state.reviewData = null;
      document.getElementById('reviewCardWrap').replaceChildren();
      document.getElementById('reviewCardWrap').classList.add('hidden');
      state.token = '';
      state.tab = 'feed';
      state.collectionId = null;
      state.collections = [];
      state.feedSeq++;
      state.feedRequest?.abort();
      state.semanticResult = null;
      state.loadedItems = [];
      state.page = 1;
      state.total = 0;
      state.tabScrollY = {};
      if (typeof pauseGraphSimulation === 'function') pauseGraphSimulation();
      _graphSim.nodes = []; _graphSim.edges = []; _graphSim.adj.clear();
      _graphSim.nodeById.clear();
      _graphSim.physics = null;
      _graphSim.rect = null;
      _graphSim.draggingNode = null; _graphSim.hoverId = null;
      const canvas = document.getElementById('intelGraphCanvas');
      if (canvas) canvas.width = canvas.width;
      state.detailCache.clear();
      state.detailPrefetching.clear();
      state.digestListData = [];
      state.activeDigestId = null;
      state.digestCache.clear();
      state.dossierCache.clear();
      clearSensitiveDom();
      if (clearServerCookie) {
        fetch('/api/v1/settings/logout', { method: 'POST', credentials: 'same-origin' }).catch(() => {});
      }
      renderAuthGate();
    }

    function trustedApi(path) {
      const target = new URL(path, location.origin);
      if (target.origin !== location.origin || target.username || target.password ||
          !(target.pathname.startsWith('/api/v1/') || target.pathname === '/health')) {
        throw new Error('仅允许访问当前服务器的接口');
      }
      return target.href;
    }

    function planMediaRenewal(delay = 8 * 3600000) {
      clearTimeout(mediaRenewTimer);
      mediaRenewTimer = setTimeout(() => {
        if (!state.token) return;
        if (document.hidden) return planMediaRenewal(60000);
        apiFetch('/api/v1/settings/session', {method: 'POST'}).catch(() => {
          if (state.token) planMediaRenewal(60000);
        });
      }, delay);
    }

    function sessionHeaders(extra = {}) {
      const headers = Object.assign({}, extra);
      if (state.token) headers['Authorization'] = 'Bearer ' + state.token;
      return headers;
    }

    async function apiFetch(path, options = {}) {
      const headers = sessionHeaders(options.headers);
      const active = state.token, epoch = sessionEpoch;
      const get = !options.method || options.method === 'GET';
      const cached = get && etags.get(path)?.data;
      if (cached) headers['If-None-Match'] = cached.tag;
      const resp = await fetch(trustedApi(path), { ...options, credentials: 'same-origin', redirect: 'error', headers });
      if (state.token !== active || epoch !== sessionEpoch) throw new Error('已切换登录状态');
      if (resp.status === 304 && cached) return cached.value;
      if (resp.ok && path === '/api/v1/settings/session') planMediaRenewal();
      else if (!get && resp.ok) {
        intents.clear();
        if (path.startsWith('/api/v1/todos')) invalidateTodos();
        for (const job of pendingReads.values()) if (job.prefetch) job.controller.abort();
      }
      if (resp.status === 401 && path !== '/api/v1/settings/pair/claim') {
        clearAuthSession(true);
        throw new Error('访问密码无效，请重新输入 ACCESS_TOKEN');
      }
      if (!resp.ok) {
        let detail = `请求失败 (${resp.status})`;
        try {
          const j = await resp.json();
          detail = parseErrorDetail(j.detail, detail);
        } catch {}
        throw Object.assign(new Error(detail), { status: resp.status });
      }
      if (resp.status === 204) return null;
      const ct = resp.headers.get('content-type') || '';
      const result = await (ct.includes('application/json') ? resp.json() : resp.text());
      if (state.token !== active || epoch !== sessionEpoch) throw new Error('已切换登录状态');
      const tag = get && resp.headers.get('etag');
      if (tag && !options.signal?.aborted) {
        _lruSet(etags, path, {tag, value:result}, 64);
        if (result && typeof result === 'object') responseTags.set(result, tag);
      }
      return result;
    }

    async function downloadProtectedFile(url, fallbackName = 'download.bin') {
      try {
        url = trustedApi(url);
        if (isAndroidNative() && window.EchoBoxNative.downloadFile) {
          const absUrl = new URL(url, window.location.origin).href;
          window.EchoBoxNative.downloadFile(absUrl, fallbackName, state.token || '');
          showToast('⬇️ 已交由系统下载到 Download/EchoBox/');
          return;
        }
        const headers = sessionHeaders();
        const epoch = sessionEpoch;
        const resp = await fetch(url, { credentials: 'same-origin', redirect: 'error', headers });
        if (epoch !== sessionEpoch) return;
        if (resp.status === 401) {
          clearAuthSession(true);
          showToast('❌ 登录状态已失效，请重新输入 ACCESS_TOKEN');
          return;
        }
        if (!resp.ok) {
          let detail = `下载失败 (${resp.status})`;
          try {
            const j = await resp.json();
            detail = parseErrorDetail(j.detail, detail);
          } catch {}
          throw new Error(detail);
        }
        let filename = fallbackName;
        const cd = resp.headers.get('content-disposition') || '';
        const utf8Match = cd.match(/filename\*=UTF-8''([^;]+)/i);
        const asciiMatch = cd.match(/filename="?([^";]+)"?/i);
        if (utf8Match && utf8Match[1]) {
          try { filename = decodeURIComponent(utf8Match[1]); } catch {}
        } else if (asciiMatch && asciiMatch[1]) {
          filename = asciiMatch[1];
        }
        const blob = await resp.blob();
        if (epoch !== sessionEpoch) return;
        const blobUrl = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = blobUrl;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(blobUrl), 5000);
      } catch (e) {
        showToast('❌ ' + (e.message || '下载失败'));
      }
    }

    function mediaUrl(relPath) {
      const encoded = String(relPath || '')
        .split('/')
        .filter(Boolean)
        .map(encodeURIComponent)
        .join('/');
      return `/api/v1/media/${encoded}`;
    }

    async function renderAuthGate(interactive = false) {
      const loggedIn = Boolean(state.token);
      if (!loggedIn) {
        const secure = location.protocol === 'https:';
        const local = ['localhost','127.0.0.1','[::1]'].includes(location.hostname);
        document.getElementById('gateHost').textContent = location.host;
        document.getElementById('gateTransport').textContent = secure ? 'HTTPS 已加密' : local ? '本机连接' : '连接未加密';
        document.getElementById('gateSwitch').classList.toggle('hidden', !window.EchoBoxNative?.openNativeSettings);
        document.getElementById('gatePrivacy').textContent = !secure && !local ? '请先切换到 HTTPS 地址，再输入密钥。' :
          window.EchoBoxNative ? '请核对服务器地址。密钥由安卓客户端保管。' : '请核对服务器地址。登录状态仅在当前标签页保留。';
        document.getElementById('gateConnect').disabled = !secure && !local;
        keyInput.disabled = pairInput.disabled = gateMethod.disabled = !canConnect;
      }
      document.getElementById('loginGate').classList.toggle('hidden', loggedIn);
      document.getElementById('mainApp').classList.toggle('hidden', !loggedIn);
      document.getElementById('appSidebar')?.classList.toggle('hidden', !loggedIn);
      document.getElementById('bottomNav').classList.toggle('hidden', !loggedIn);
      if (!loggedIn) closeMobileSidebar();
      initNativeBridgeUi();
      if (loggedIn) {
        applyTabUi('feed');
        const epoch = sessionEpoch;
        try { guideDismissed = sessionStorage.getItem('echobox_guide_dismissed') === '1'; } catch {}
        const session = apiFetch('/api/v1/settings/session', {method:'POST'});
        const initialFeed = loadFeed(false);
        loadCollections();
        loadFacets();
        loadReview(false);
        Inquiry.refreshHome(true);
        try {
          await session;
        } catch (err) {
          if (interactive) {
            if (sessionEpoch === epoch) clearAuthSession();
            throw err;
          }
          if (!state.token || epoch !== sessionEpoch) return;
          cancelReads();
          setOfflineMode(true);
          const cached = readOfflineCache('feed');
          if (cached && Array.isArray(cached.items)) {
            state.loadedItems = cached.items;
            state.total = cached.items.length;
            renderFeedItemsList();
          }
          return;
        }
        if (!state.token || epoch !== sessionEpoch) return;
        mediaReady = true;
        setOfflineMode(false);
        document.querySelectorAll('img[data-media]').forEach(img => {
          img.src = img.dataset.media;
          delete img.dataset.media;
        });
        connectEventStream();
        initialFeed.then(() => {
          if (!state.token || epoch !== sessionEpoch) return;
          const warm = () => {
            if (epoch !== sessionEpoch || state.tab !== 'feed') return;
            prefetchTab('todos');
            prefetchTab('digest');
          };
          idleWarmup = window.requestIdleCallback ? requestIdleCallback(warm, {timeout:1800}) : setTimeout(warm, 500);
        });
      }
    }

    async function saveGateToken() {
      const connect = document.getElementById('gateConnect');
      if (!canConnect || connect.disabled) return;
      const code = pairInput.value.replace('-', '');
      if (pairMode && !/^[A-Z0-9]{8}$/.test(code)) return showToast('请输入 8 位配对码');
      let val = keyInput.value.trim();
      if (!pairMode && !val) return showToast('请先粘贴 ACCESS_TOKEN');
      connect.disabled = gateMethod.disabled = true;
      try {
        if (pairMode) {
          const device = await apiFetch('/api/v1/settings/pair/claim', {
            method:'POST', headers:{'Content-Type':'application/json'},
            body:JSON.stringify({code, label:'浏览器'})
          });
          val = device.access_token;
          if (!val) throw new Error('未取得设备密钥');
        }
        keyInput.value = pairInput.value = '';
        state.token = val;
        await renderAuthGate(true);
        if (state.token !== val) return;
        browserSession(val);
        setPairMode(false);
        try { window.EchoBoxNative?.syncTokenFromWeb(val); } catch {}
        showToast('已登录');
      } catch (e) {
        showToast(e.message);
      } finally { connect.disabled = gateMethod.disabled = !canConnect; }
    }

    function logoutToken() {
      if (state.voiceRecording) cancelVoiceRecord();
      try { window.EchoBoxNative?.clearNativeAuth?.(); } catch {}
      document.getElementById('gateTokenInput').value = '';
      clearAuthSession(true);
    }

    function _lruSet(map, key, value, maxSize = 60) {
      if (!key) return;
      if (map.has(key)) map.delete(key);
      map.set(key, { data: value, ts: Date.now() });
      while (map.size > maxSize) {
        const oldestKey = map.keys().next().value;
        map.delete(oldestKey);
      }
    }

    function invalidateDetailCache(itemId) {
      if (itemId) state.detailCache.delete(itemId);
      else state.detailCache.clear();
    }

    // ==================== Automatic Soft Update (ui_hash Hot-Reload) ====================
    function isUserBusyForSoftReload() {
      if (Study.isOpen() || Inquiry.isOpen()) return true;
      if (state.voiceRecording || state.itemChatSending || state.kbChatSending || state.selectedFile) return true;
      if (state.tab === 'settings') return true;
      if (document.getElementById('detailModal')?.classList.contains('open')) return true;
      if (document.getElementById('promptModal')?.classList.contains('open')) return true;
      if (document.getElementById('cmdPaletteModal')?.classList.contains('open')) return true;
      if (document.getElementById('lightboxModal')?.classList.contains('open')) return true;
      const dirtyIds = ['ingestText', 'ingestNote', 'kbInput', 'newTodoTitle', 'dossierTopicInput', 'radarNameInput', 'radarUrlInput', 'ruleNameInput'];
      for (const id of dirtyIds) {
        if ((document.getElementById(id)?.value || '').trim()) return true;
      }
      return false;
    }

    function applySoftUiReload(targetHash = '') {
      if (targetHash) {
        try { sessionStorage.setItem('echobox_soft_reloaded_hash', targetHash); } catch {}
      }
      showToast('✨ 正在软更新至最新界面...');
      fetch('/', { cache: 'reload', credentials: 'same-origin' })
        .catch(() => {})
        .finally(() => window.location.reload());
    }

    function showSoftUpdateBanner(newHash) {
      const box = document.getElementById('softUpdateBanner');
      if (!box) return;
      state.pendingUiHash = newHash;
      box.classList.remove('hidden');
      box.innerHTML = `
        <div class="semantic-banner" style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:9px 13px;">
          <span>✨ <b>检测到界面软更新</b>，无需下载安装包即可秒刷新版</span>
          <div class="row" style="gap:6px;flex-shrink:0;">
            <button class="btn btn-xs btn-primary" data-action="apply-soft-update">立即刷新</button>
            <button class="btn btn-xs" data-action="dismiss-soft-update">稍后</button>
          </div>
        </div>
      `;
    }

    function readHealth() {
      const loggedIn = Boolean(state.token);
      if (!healthRequest || healthRequest.loggedIn !== loggedIn || Date.now() - healthRequest.ts >= 15000) {
        healthRequest = {loggedIn, ts:Date.now(), promise:apiFetch('/health', {cache:'no-store'})};
      }
      return healthRequest.promise;
    }

    async function checkSoftUiUpdate(force = false) {
      if (!navigator.onLine) return;
      const now = Date.now();
      if (!force && now - (state.lastSoftUpdateCheckMs || 0) < 15000) return;
      state.lastSoftUpdateCheckMs = now;
      try {
        const data = await readHealth();
        maybeTriggerNativeOta(data?.latest_apk_code);
        const remoteHash = String(data?.ui_hash || '').trim();
        if (!remoteHash) return;
        if (!state.loadedUiHash) {
          state.loadedUiHash = remoteHash;
          return;
        }
        if (remoteHash !== state.loadedUiHash) {
          let alreadyTried = '';
          try { alreadyTried = sessionStorage.getItem('echobox_soft_reloaded_hash') || ''; } catch {}
          if (alreadyTried !== remoteHash && !isUserBusyForSoftReload()) {
            applySoftUiReload(remoteHash);
          } else {
            showSoftUpdateBanner(remoteHash);
          }
        }
      } catch {}
    }

    // ==================== Real-Time SSE Event Stream (/api/v1/events/stream) ====================
    function setLivePillState(connected, text = '') {
      state.sseConnected = Boolean(connected);
      const pill = document.getElementById('livePill');
      const lbl = document.getElementById('livePillText');
      if (pill) pill.classList.toggle('connected', connected);
      if (lbl) lbl.textContent = text || (connected ? '在线' : '同步');
    }

    function disconnectEventStream() {
      clearTimeout(state.liveRefreshTimer);
      state.liveRefreshTimer = null;
      state.liveDirtyIds.clear();
      state.liveFullRefresh = false;
      clearTimeout(state.sseRetryTimer);
      state.sseRetryTimer = null;
      if (state.sseSource) {
        try { state.sseSource.close(); } catch {}
        state.sseSource = null;
      }
      setLivePillState(false, '同步');
    }

    // Merge bursts from the queue and RSS into one visual refresh.
    function queueLiveRefresh(itemId = null) {
      if (!state.token || state.tab !== 'feed' || state.semanticResult) return;
      if (itemId && state.liveDirtyIds.size < 100) state.liveDirtyIds.add(itemId);
      else state.liveFullRefresh = true;
      scheduleLiveRefresh();
    }

    function scheduleLiveRefresh() {
      if (!state.liveRefreshTimer && !document.hidden) {
        state.liveRefreshTimer = setTimeout(flushLiveRefresh, 180);
      }
    }

    async function flushLiveRefresh() {
      state.liveRefreshTimer = null;
      if (!state.token || state.tab !== 'feed' || state.semanticResult || document.hidden) return;
      if (state.feedRequest || state.liveUpdating || state.readSaving) {
        state.liveRefreshTimer = setTimeout(flushLiveRefresh, 250);
        return;
      }
      const ids = [...state.liveDirtyIds];
      const filtered = !defaultFeed();
      const refreshAll = state.liveFullRefresh || filtered || ids.length > 100;
      state.liveDirtyIds.clear();
      state.liveFullRefresh = false;
      if (ids.length) {
        Study.invalidate(true);
        Inquiry.refreshHome();
        loadFacets();
      }
      if (refreshAll) return loadFeed(false, { isPoll: true, syncTail: filtered || ids.length > 0 });
      const visible = new Map(state.loadedItems.map(it => [it.id, it]));
      const target = ids.filter(id => visible.has(id));
      if (!target.length) return;
      const seq = state.feedSeq;
      state.liveUpdating = true;
      try {
        const cards = await apiFetch('/api/v1/items/cards', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(target),
        });
        if (seq !== state.feedSeq || state.tab !== 'feed') return;
        if (cards.length !== target.length || cards.some(it => it.is_archived)) {
          return loadFeed(false, { isPoll: true, syncTail: true });
        }
        const changed = new Map(cards.map(it => [it.id, it]));
        // Preserve any local edit completed while the refresh was in flight.
        state.loadedItems = state.loadedItems.map(it =>
          visible.get(it.id) === it ? changed.get(it.id) || it : it);
        renderFeedItemsList();
        rememberFeed();
      } catch {
        if (seq === state.feedSeq && state.token) loadFeed(false, { isPoll: true, syncTail: true });
      } finally {
        state.liveUpdating = false;
      }
    }

    function connectEventStream() {
      if (!mediaReady || !state.token || typeof EventSource === 'undefined') return;
      disconnectEventStream();
      try {
        const es = new EventSource('/api/v1/events/stream');
        state.sseSource = es;
        es.addEventListener('hello', (ev) => {
          if (es !== state.sseSource) return;
          setLivePillState(true, '在线');
          try {
            const payload = JSON.parse(ev.data || '{}');
            maybeTriggerNativeOta(payload.latest_apk_code);
            (payload.active_stages || []).forEach(st => {
              state.liveStages[st.item_id] = st;
            });
          } catch {}
        });
        es.addEventListener('app_update_available', (ev) => {
          if (es !== state.sseSource) return;
          try { maybeTriggerNativeOta(JSON.parse(ev.data).version_code); } catch {}
        });
        es.addEventListener('item_stage', (ev) => {
          try {
            const d = JSON.parse(ev.data || '{}');
            if (!d.item_id) return;
            if (['completed', 'degraded', 'failed'].includes(d.stage)) {
              delete state.liveStages[d.item_id];
              queueLiveRefresh(d.item_id);
            } else {
              state.liveStages[d.item_id] = d;
              const badge = document.querySelector(`[data-live-stage="${CSS.escape(d.item_id)}"]`);
              if (badge) {
                badge.className = 'stage-pill';
                badge.textContent = '⚡ ' + (d.detail || d.stage);
              }
            }
          } catch {}
        });
        es.addEventListener('item_completed', (ev) => {
          try {
            const d = JSON.parse(ev.data || '{}');
            delete state.liveStages[d.item_id];
            queueLiveRefresh(d.item_id);
            if (state.currentDetailId && state.currentDetailId === d.item_id) {
              invalidateDetailCache(d.item_id);
              openDetail(d.item_id, { silent: true, force: true });
            } else if (d.item_id) {
              invalidateDetailCache(d.item_id);
            }
          } catch {}
        });
        es.addEventListener('item_created', () => {
          queueLiveRefresh();
        });
        es.addEventListener('radar_polled', (ev) => {
          try {
            const d = JSON.parse(ev.data || '{}');
            if (d.ingested_count > 0) {
              showToast(`📡 情报雷达「${d.feed_name || ''}」自动捕获 ${d.ingested_count} 条新情报`);
              queueLiveRefresh();
              if (state.tab === 'intel' && state.intelSub === 'radar') loadRadar();
            }
          } catch {}
        });
        es.addEventListener('rule_triggered', (ev) => {
          try {
            const d = JSON.parse(ev.data || '{}');
            if (Array.isArray(d.rules) && d.rules.length) {
              showToast(`⚡ 自动规则命中：${d.rules.join(' / ')}`);
            }
          } catch {}
        });
        es.onerror = () => {
          if (es !== state.sseSource) return;
          setLivePillState(false, '重连中');
          try { es.close(); } catch {}
          state.sseSource = null;
          if (state.token) {
            scheduleFeedPoll();
            clearTimeout(state.sseRetryTimer);
            state.sseRetryTimer = setTimeout(() => {
              if (state.token && document.visibilityState !== 'hidden') connectEventStream();
            }, 6000);
          }
        };
      } catch {
        setLivePillState(false, '同步');
      }
    }
