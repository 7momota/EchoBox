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
      for (const id of ['kbSourceSelect', 'ruleSourceSelect', 'ruleQualitySelect']) {
        document.getElementById(id).selectedIndex = 0;
      }
      for (const id of ['kbIncludeQuarantined', 'dossierIncludeQ', 'ruleActStar', 'ruleActArchive', 'ruleActWecom']) {
        document.getElementById(id).checked = false;
      }
      closeLightbox();
      hideDupPrompt();
      const image = document.getElementById('lightboxImg');
      if (image) {
        image.removeAttribute('src');
        image.alt = '';
      }
      const toast = document.getElementById('toast');
      if (toast) {
        clearTimeout(toast._t);
        toast._t = null;
        toast.classList.remove('show');
        toast.textContent = '';
      }
      const chip = document.getElementById('workspaceModeChip');
      if (chip) chip.textContent = '情报收件箱';
      document.getElementById('btnBatchMode')?.classList.remove('active');
      document.querySelectorAll('input[type=password], #mainApp textarea, #mainApp input:not([type]), #mainApp input[type=text], #mainApp input[type=search], #mainApp input[type=url], #mainApp input[type=file], #promptModalInput, #cmdPaletteInput, #searchInput, #ingestText, #ingestNote')
        .forEach(el => { el.value = ''; });
      ['graphHubsStrip','graphTelemetryHud','graphInspectorPane','dossierList','dossierDetailPane',
       'radarQueryList','radarPlatformPicker','radarQueryPresetsStrip','radarPresetsStrip','radarFeedList','cookieProbeResults',
       'analyticsContainer','rulesList','llmStatusHint','asrStatusHint','cookieStatusHint',
       'sysStatusText','dbDiagBox','mcpConfigPreview','smartClusterBody','flashReviewBody','lightboxCaption','lightboxCounter','detailPagerIdx','studioPreviewBox','studioPresetDesc','promptBadge',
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

    // API representations are immutable. Most reads share either a reference or
    // an ETag, including nested responses in short UI dependency tuples.
    function sameResponse(a, b) {
      if (a === b) return true;
      if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false;
      const tag = responseTags.get(a);
      if (tag || responseTags.has(b)) return tag === responseTags.get(b);
      if (Array.isArray(a) !== Array.isArray(b)) return false;
      if (Array.isArray(a)) return a.length === b.length && a.every((v, i) => sameResponse(v, b[i]));
      const keys = Object.keys(a);
      return keys.length === Object.keys(b).length &&
        keys.every(k => Object.hasOwn(b, k) && sameResponse(a[k], b[k]));
    }

    function unchanged(key, value) {
      if (signatures.has(key) && sameResponse(signatures.get(key), value)) return true;
      signatures.set(key, value);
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

    // A cancelled subscriber must not terminate a different tab's promoted read.
    function subscribeRead(job, signal) {
      if (!signal) {
        job.shared = true;
        return job.promise;
      }
      job.readers++;
      return new Promise((resolve, reject) => {
        const cancel = () => {
          if (--job.readers === 0 && !job.shared) job.controller.abort();
          reject(new DOMException('已取消', 'AbortError'));
        };
        signal.addEventListener('abort', cancel, {once:true});
        job.promise.then(resolve, reject).finally(() => {
          signal.removeEventListener('abort', cancel);
          if (!signal.aborted) job.readers--;
        });
      });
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
        return subscribeRead(active, signal);
      }
      const hit = intents.get(path);
      if (hit && Date.now() - hit.ts < 5000) {
        if (!prefetch) intents.delete(path);
        return Promise.resolve(hit.data);
      }
      const controller = new AbortController();
      const job = {scope, prefetch, controller, promise:null, readers:0, shared:false};
      job.promise = apiFetch(path, {signal: controller.signal}).then(data => {
        if (controller.signal.aborted) throw new DOMException('已取消', 'AbortError');
        if (job.prefetch) _lruSet(intents, path, data, 16);
        return data;
      }).finally(() => {
        if (pendingReads.get(path) === job) pendingReads.delete(path);
      });
      pendingReads.set(path, job);
      return subscribeRead(job, signal);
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
      for (const id of ['kbCollectionSelect','graphCollectionFilter','dossierColSelect','radarColSelect','rqColSelect','ruleColSelect']) {
        document.getElementById(id)?.replaceChildren();
      }
      state.radarPresets = [];
      state.radarQueryPresets = [];
      state.radarPlatforms = [];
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

    function disposeVoiceRecorder() {
      clearInterval(state.voiceTimer);
      state.voiceTimer = null;
      state.voiceCancelRequested = true;
      if (state.voiceMode === 'native' && state.voiceRecording) {
        try { window.EchoBoxNative?.cancelVoiceRecord?.(); } catch {}
      }
      const recorder = state.voiceRecorder;
      if (recorder) {
        recorder.onstop = recorder.ondataavailable = recorder.onerror = null;
        recorder.onstart = recorder.onpause = recorder.onresume = null;
        try { if (recorder.state !== 'inactive') recorder.stop(); } catch {}
      }
      for (const stream of new Set([recorder?.stream, state.voiceStream])) {
        for (const track of stream?.getTracks?.() || []) {
          try { track.stop(); } catch {}
        }
      }
      state.voiceMode = state.voiceRecorder = state.voiceStream = null;
      state.voiceChunks = [];
      state.voiceStartMs = 0;
      _setVoiceUi(false);
    }

    function clearAuthSession(clearServerCookie = false) {
      devicesPanel.replaceChildren();
      clearPairCode();
      sessionEpoch++;
      state.lastNotifiedApkCode = 0;
      state.lastSoftUpdateCheckMs = 0;
      state.pendingUiHash = '';
      document.getElementById('softUpdateBanner')?.classList.add('hidden');
      resetReadState();
      disposeVoiceRecorder();
      discardPendingVoice();
      state._detailLightboxList = [];
      state.lightboxIdx = 0;
      state.liveUpdating = state.readSaving = state.detailPagingBusy = false;
      state.itemChatSending = state.kbChatSending = state.togglingCol = false;
      state.promptStudio = null;
      if (typeof _todoToggleSeq !== 'undefined') _todoToggleSeq.clear();
      if (typeof renderPromptStudio === 'function') renderPromptStudio({});
      document.getElementById('studioPreviewBox')?.classList.add('hidden');
      const kb = document.getElementById('btnSendKb');
      if (kb) { kb.disabled = false; kb.textContent = '提问知识库'; }
      const testAllBtn = document.getElementById('btnTestAllCookies');
      if (testAllBtn) { testAllBtn.disabled = false; testAllBtn.textContent = '一键检测全部'; }
      const ingestBtn = document.getElementById('btnSendIngest');
      if (ingestBtn) ingestBtn.disabled = false;
      document.querySelectorAll('#btnClearKb, #kbInput, #tab-kb .chat-chip').forEach(el => { el.disabled = false; });
      state.aiLens = 'default';
      state.aiResults.clear();
      state.aiPending.clear();
      for (const timer of state.auditTimers) clearTimeout(timer);
      state.auditTimers.clear();
      resetFeedSession();
      resetDetailSession();
      clearTimeout(secondaryRefreshTimer);
      secondaryRefreshTimer = null;
      sseFailures = 0;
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
      state.radarQueries = [];
      state.radarPlatforms = [];
      state.radarQueryPresets = [];
      state.radarSelectedPlatforms = ['heybox', 'perfectworld', 'bilibili', 'xiaohongshu', 'douyin'];
      state.cookieProbeMap = {};
      state.configuredCookies = null;
      state.autoRules = [];
      state.graphData = state.graphSelectedId = null;
      state.cmdPaletteEntries = [];
      state.liveStages = Object.create(null);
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
      try { localStorage.removeItem('echobox_positions'); } catch {}
      state.detailEditOpen = state.detailSnapshotOpen = false;
      if (typeof closeSmartClustersModal === 'function') closeSmartClustersModal();
      if (typeof closeFlashReview === 'function') closeFlashReview();
      state.batchMode = false;
      state.selectedBatchIds.clear();
      state._lastBatchFilterKey = null;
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
      for (const module of [Study, Inquiry, Privacy]) {
        try { module.reset(); } catch { /* Continue clearing the other session owners. */ }
      }
      state.reviewData = null;
      document.getElementById('reviewCardWrap').replaceChildren();
      document.getElementById('reviewCardWrap').classList.add('hidden');
      state.token = '';
      state.tab = 'feed';
      state.collectionId = null;
      state.collections = [];
      state.feedSeq++;
      state.feedRequest?.abort();
      state.feedRequest = null;
      state.semanticResult = null;
      state.loadedItems = [];
      state.page = 1;
      state.total = 0;
      state.tabScrollY = {};
      if (typeof pauseGraphSimulation === 'function') pauseGraphSimulation();
      _graphSim.nodes = []; _graphSim.edges = []; _graphSim.adj.clear();
      _graphSim.nodeById.clear();
      _graphSim.hitGrid = null;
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
      const method = (options.method || 'GET').toUpperCase();
      const get = method === 'GET';
      const read = get || (method === 'POST' && path === '/api/v1/items/cards');
      const cached = get && etags.get(path)?.data;
      if (cached) headers['If-None-Match'] = cached.tag;
      const resp = await fetch(trustedApi(path), { ...options, credentials: 'same-origin', redirect: 'error', headers });
      if (state.token !== active || epoch !== sessionEpoch) throw new Error('已切换登录状态');
      if (resp.status === 304 && cached) return cached.value;
      if (resp.ok && path === '/api/v1/settings/session') planMediaRenewal();
      else if (!read && resp.ok) {
        intents.clear();
        if (path.startsWith('/api/v1/todos')) invalidateTodos();
        for (const job of pendingReads.values()) if (job.prefetch) job.controller.abort();
      }
      if (resp.status === 401 && path !== '/api/v1/settings/pair/claim') {
        try { window.EchoBoxNative?.clearNativeAuth?.(); } catch {}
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

    function apiJson(path, method = 'POST', body) {
      const opts = { method };
      if (body !== undefined) {
        opts.headers = { 'Content-Type': 'application/json' };
        opts.body = JSON.stringify(body);
      }
      return apiFetch(path, opts);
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
          try { window.EchoBoxNative?.clearNativeAuth?.(); } catch {}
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
      const normalized = String(relPath || '').replace(/^\/+/, '');
      if (!normalized) return '';
      const segments = normalized.split('/').filter(Boolean);
      if (!segments.length || segments.some(seg => seg === '.' || seg === '..' || seg.includes('\\'))) return '';
      return `/api/v1/media/${segments.map(encodeURIComponent).join('/')}`;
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
          paintCachedFeed();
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
          const device = await apiJson('/api/v1/settings/pair/claim', 'POST', { code, label: '浏览器' });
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

    function invalidateAiResultsForItem(itemId) {
      // Removing pending requests also revokes their permission to populate the cache.
      for (const cache of [state.aiResults, state.aiPending]) {
        if (!itemId) cache.clear();
        else for (const key of cache.keys()) if (key.startsWith(itemId + ':')) cache.delete(key);
      }
    }

    function invalidateDetailCache(itemId) {
      invalidateAiResultsForItem(itemId);
      if (itemId) {
        state.detailCache.delete(itemId);
        state.detailPrefetching.delete(itemId);
      } else {
        state.detailCache.clear();
        state.detailPrefetching.clear();
      }
    }

    // ==================== Automatic Soft Update (ui_hash Hot-Reload) ====================
    function isUserBusyForSoftReload() {
      if (Study.isOpen() || Inquiry.isOpen()) return true;
      if (state.voiceRecording || state.pendingVoice || state.itemChatSending || state.kbChatSending || state.selectedFile) return true;
      if (state.tab === 'settings') return true;
      if (document.getElementById('detailModal')?.classList.contains('open')) return true;
      if (document.getElementById('promptModal')?.classList.contains('open')) return true;
      if (document.getElementById('cmdPaletteModal')?.classList.contains('open')) return true;
      if (document.getElementById('lightboxModal')?.classList.contains('open')) return true;
      if (document.getElementById('btnSendIngest')?.disabled) return true;
      const fields = document.querySelectorAll('#mainApp textarea, #mainApp input');
      for (const field of fields) {
        if (['text', 'search', 'url', 'textarea', 'password'].includes(field.type) && field.value &&
            (!field.closest('#tab-settings') || field.value !== field.defaultValue)) return true;
      }
      return false;
    }

    function applySoftUiReload(targetHash = '', automatic = false) {
      showToast('✨ 正在软更新至最新界面...');
      fetch('/', { cache: 'reload', credentials: 'same-origin' })
        .catch(() => {})
        .finally(() => {
          if (automatic && isUserBusyForSoftReload()) return showSoftUpdateBanner(targetHash);
          if (targetHash) {
            try { sessionStorage.setItem('echobox_soft_reloaded_hash', targetHash); } catch {}
          }
          window.location.reload();
        });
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
            applySoftUiReload(remoteHash, true);
          } else {
            showSoftUpdateBanner(remoteHash);
          }
        }
      } catch {}
    }

    // ==================== Real-Time SSE Event Stream (/api/v1/events/stream) ====================
    let sseFailures = 0, secondaryRefreshTimer = null;

    function handleNativeForeground() {
      checkSoftUiUpdate(false);
      if (!state.token || !mediaReady || !navigator.onLine) return;
      if (!state.sseSource && !state.sseRetryTimer) connectEventStream();
      if (state.tab === 'feed' && !state.semanticResult && !state.feedRequest) {
        return loadFeed(false, { isPoll: true });
      }
    }

    function scheduleSecondaryRefresh() {
      clearTimeout(secondaryRefreshTimer);
      const epoch = sessionEpoch;
      secondaryRefreshTimer = setTimeout(() => {
        secondaryRefreshTimer = null;
        if (epoch !== sessionEpoch || !state.token) return;
        const home = state.tab === 'feed' && !document.hidden;
        Study.invalidate(home);
        if (home) {
          Inquiry.refreshHome();
          loadFacets();
        }
      }, 900);
    }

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
        const source = state.sseSource;
        state.sse = state.sseSource = null;
        try { source.close(); } catch {}
      }
      setLivePillState(false, '同步');
    }

    // Merge bursts from the queue and RSS into one visual refresh.
    function queueLiveRefresh(itemId = null) {
      if (!state.token || state.tab !== 'feed' || state.semanticResult) return;
      if (itemId && pendingArrivalIds.has(itemId)) return;
      if (itemId && state.liveDirtyIds.size < 500) state.liveDirtyIds.add(itemId);
      else state.liveFullRefresh = true;
      scheduleLiveRefresh();
    }

    function scheduleLiveRefresh() {
      if (!state.liveRefreshTimer && !document.hidden) {
        state.liveRefreshTimer = setTimeout(flushLiveRefresh, 120);
      }
    }

    async function flushLiveRefresh() {
      clearTimeout(state.liveRefreshTimer);
      state.liveRefreshTimer = null;
      if (!state.token || state.tab !== 'feed' || state.semanticResult || document.hidden) return;
      if (state.feedRequest || state.liveUpdating || state.readSaving) {
        state.liveRefreshTimer = setTimeout(flushLiveRefresh, 250);
        return;
      }
      if (!state.liveFullRefresh && !state.liveDirtyIds.size) return;
      const search = document.getElementById('searchInput').value.trim();
      if (state.liveFullRefresh || search || state.collectionId) {
        state.liveDirtyIds.clear();
        state.liveFullRefresh = false;
        return loadFeed(false, { isPoll:true, syncTail:true });
      }
      const target = new Map();
      for (const id of state.liveDirtyIds) {
        state.liveDirtyIds.delete(id);
        if (pendingArrivalIds.has(id)) continue;
        const item = state.feedIndex.get(id);
        if (!item) {
          state.liveDirtyIds.clear();
          return loadFeed(false, {isPoll:true});
        }
        target.set(id, item);
        if (target.size === 100) break;
      }
      if (!target.size) return;
      const seq = state.feedSeq, epoch = sessionEpoch;
      state.liveUpdating = true;
      try {
        const cards = await apiJson('/api/v1/items/cards', 'POST', [...target.keys()]);
        if (epoch !== sessionEpoch || state.tab !== 'feed') return;
        if (seq !== state.feedSeq) {
          for (const id of target.keys()) if (state.feedIndex.has(id)) queueLiveRefresh(id);
          return;
        }
        if (cards.length !== target.size || new Set(cards.map(it => it.id)).size !== target.size ||
            cards.some(it => !target.has(it.id) || !cardMatchesView(it))) {
          return loadFeed(false, { isPoll:true, syncTail:true });
        }
        // Preserve local edits and parse events that arrived while the read was in flight.
        const fresh = [];
        for (const item of cards) {
          const current = state.feedIndex.get(item.id);
          if (target.get(item.id) === current) fresh.push(item);
          else if (current && ['pending','processing'].includes(current.status)) queueLiveRefresh(item.id);
        }
        patchFeedCardsIndexed(fresh);
      } catch {
        if (seq === state.feedSeq && state.token && state.tab === 'feed') return loadFeed(false, { isPoll:true, syncTail:true });
      } finally {
        if (epoch === sessionEpoch) {
          state.liveUpdating = false;
          if (state.liveDirtyIds.size || state.liveFullRefresh) scheduleLiveRefresh();
        }
      }
    }

    function cardMatchesView(item) {
      if (Boolean(item.is_archived) !== (state.viewFilter === 'archived')) return false;
      if (state.viewFilter === 'unread' && item.is_read) return false;
      if (state.viewFilter === 'starred' && !item.is_starred) return false;
      if (state.sourceFilter !== 'all' && state.sourceFilter !== item.source_type) return false;
      if (state.tagFilter && !item.tags?.includes(state.tagFilter)) return false;
      if (state.categoryFilter && item.category !== state.categoryFilter) return false;
      const flagged = ['low','caution'].includes(item.quality_level);
      if (state.viewFilter === 'quarantine') {
        return state.quarantineSubFilter === 'quarantine' ? flagged : item.quality_level === state.quarantineSubFilter;
      }
      return !state.trustedOnly || !flagged;
    }

    function updateLiveStage(id, stage) {
      if (stage) state.liveStages[id] = stage;
      else delete state.liveStages[id];
      const node = state.cardNodes.get(id);
      const badge = node?.querySelector('[data-live-stage]');
      const item = state.feedIndex.get(id);
      if (badge && item) {
        badge.className = stage ? 'stage-pill' : 'badge b-' + item.status;
        badge.textContent = stage ? '⚡ ' + (stage.detail || stage.stage) : STATUS_MAP[item.status] || item.status;
        const record = cardVersions.get(node);
        if (record) record.flags = cardFlags(item);
      }
      if (state.currentDetailId === id) {
        const strip = document.getElementById('detailProgressSlot');
        if (strip) strip.textContent = stage ? '⚡ ' + (stage.detail || stage.stage) : '';
      }
    }

    function scheduleStreamRetry(epoch) {
      if (epoch !== sessionEpoch || !state.token) return;
      setLivePillState(false, '重连中');
      scheduleFeedPoll();
      clearTimeout(state.sseRetryTimer);
      const delay = Math.min(30000, 2000 * 2 ** Math.min(4, sseFailures++) * (1 + Math.random() * 0.2));
      state.sseRetryTimer = setTimeout(() => {
        if (epoch !== sessionEpoch) return;
        state.sseRetryTimer = null;
        if (state.token && !document.hidden && !state.sseSource) connectEventStream();
      }, delay);
    }

    function connectEventStream() {
      if (!mediaReady || !state.token || typeof EventSource === 'undefined') return;
      const epoch = sessionEpoch, reconnect = sseFailures > 0;
      clearTimeout(state.sseRetryTimer);
      state.sseRetryTimer = null;
      if (state.sseSource) disconnectEventStream();
      let es;
      try {
        es = new EventSource('/api/v1/events/stream');
      } catch {
        scheduleStreamRetry(epoch);
        return;
      }
      state.sse = state.sseSource = es;
      const stale = () => epoch !== sessionEpoch || es !== state.sse || es !== state.sseSource || !state.token;
      function listen(type, handler) {
        es.addEventListener(type, ev => {
          if (stale()) return;
          let payload;
          try { payload = JSON.parse(ev.data || '{}'); } catch { return; }
          if (payload && typeof payload === 'object') handler(payload);
        });
      }
      listen('hello', payload => {
        sseFailures = 0;
        setLivePillState(true, '在线');
        clearTimeout(state.pollTimer);
        maybeTriggerNativeOta(payload.latest_apk_code);
        const old = state.liveStages;
        state.liveStages = Object.create(null);
        if (Array.isArray(payload.active_stages)) {
          for (const stage of payload.active_stages) {
            if (stage?.item_id) updateLiveStage(stage.item_id, stage);
          }
        }
        for (const id of Object.keys(old)) {
          if (!state.liveStages[id]) {
            updateLiveStage(id, null);
            if (state.feedIndex.has(id)) queueLiveRefresh(id);
          }
        }
        if (state.currentDetailObj && ['pending','processing'].includes(state.currentDetailObj.status)) {
          scheduleDetailPoll(state.currentDetailId);
        }
        if (reconnect && !state.pendingNewCount) queueLiveRefresh();
      });
      listen('app_update_available', d => maybeTriggerNativeOta(d.version_code));
      listen('item_stage', d => {
        if (!d.item_id) return;
        if (['completed','degraded','failed'].includes(d.stage)) {
          updateLiveStage(d.item_id, null);
          queueLiveRefresh(d.item_id);
          scheduleSecondaryRefresh();
        } else updateLiveStage(d.item_id, d);
      });
      listen('item_audited', d => {
        const id = d.item_id;
        if (!id) return;
        cancelAuditRefresh(id);
        invalidateDetailCache(id);
        queueLiveRefresh(id);
        if (state.currentDetailId === id) openDetail(id, { silent: true, force: true });
        scheduleSecondaryRefresh();
        if (d.status === 'failed' || d.status === 'skipped') {
          showToast((d.status === 'failed' ? '审核失败' : '审核已跳过') + (d.detail ? '：' + String(d.detail).slice(0, 60) : ''));
        }
      });
      listen('item_completed', d => {
        const id = d.item_id;
        if (!id) return;
        updateLiveStage(id, null);
        queueLiveRefresh(id);
        scheduleSecondaryRefresh();
        cancelAuditRefresh(id);
        invalidateDetailCache(id);
        if (state.currentDetailId === id) openDetail(id, {silent:true, force:true});
      });
      listen('item_created', d => {
        if (!d.item_id) return queueLiveRefresh();
        prependOptimisticCard(d);
      });
      listen('item_parsed', d => {
        if (d.item_id) invalidateDetailCache(d.item_id);
        const item = state.feedIndex.get(d.item_id);
        if (!item || !['pending','processing'].includes(item.status)) return;
        patchFeedCardsIndexed([{
          ...item, parsed_title:d.parsed_title || d.title || item.parsed_title,
          thumb_path:d.thumb_path ?? item.thumb_path, source_type:d.source_type || item.source_type,
        }]);
      });
      listen('ai_result_ready', handleDetailAiReady);
      listen('radar_polled', d => {
        if (d.ingested_count > 0) {
          showToast('📡 情报雷达「' + (d.feed_name || '') + '」自动捕获 ' + d.ingested_count + ' 条新情报');
          if (!state.pendingNewCount) queueLiveRefresh();
          if (state.tab === 'intel' && state.intelSub === 'radar') loadRadar();
        }
      });
      listen('radar_query_probed', d => {
        const cnt = Number(d.total_ingested || d.ingested_count || 0);
        if (cnt > 0) {
          showToast('🔥 关键词探测「' + (d.query_name || '') + '」捕获 ' + cnt + ' 条新热讯');
          if (!state.pendingNewCount) queueLiveRefresh();
          if (state.tab === 'intel' && state.intelSub === 'radar') loadRadar();
        }
      });
      listen('rule_triggered', d => {
        if (Array.isArray(d.rules) && d.rules.length) showToast('⚡ 自动规则命中：' + d.rules.join(' / '));
      });
      es.onerror = () => {
        if (stale()) return;
        state.sse = state.sseSource = null;
        try { es.close(); } catch {}
        scheduleStreamRetry(epoch);
      };
    }
