"""Mobile WebView flows on a synthetic, disposable EchoBox server.
Use python check_mobile.py [--screens DIR] after installing Playwright and Chrome or Chromium.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sqlite3
from contextlib import closing
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from app.core.config import Settings
from app.main import create_app

TOKEN = "synthetic-study-ui-only"

SAMPLES = [
    ("让知识留下来的三个习惯", "阅读之后合上材料，用自己的话复述，再在真实任务里检验理解。", "主动回忆", "学习方法"),
    ("从一个反例开始做笔记", "给一条熟悉的结论加上限制条件，找出它何时不再成立。", "反例思维", "学习方法"),
    ("把碎片时间变成一次小实验", "把想验证的问题写成一个十分钟就能完成的小动作。", "实践", "效率"),
    ("间隔复习的第一步", "先回忆，后查阅。根据每次回忆的难易程度决定下一次复习时间。", "主动回忆", "学习方法"),
    ("一次只解决一个问题", "给一次学习设置一个可回答的问题，在结束时核对答案。", "实践", "效率"),
    ("如何把读书笔记写成检验题", "从笔记里提取一个观点，试着解释它的依据和适用范围。", "反例思维", "学习方法"),
]


async def seed(app):
    db = app.state.container.db
    await db.init()
    async with db.connect() as conn:
        clock = datetime.now(timezone.utc) - timedelta(minutes=10)
        for i, (title, text, tag, category) in enumerate(SAMPLES):
            tags = [tag, "读书笔记", "知识管理"]
            lead = {
                0: f"尝试{tag}时，先把书合上，写出三条自己还记得的结论，再用另一种颜色补充遗漏的条件。",
                3: f"练习{tag}时，先把书合上，写出三条自己还记得的结论，再用另一种颜色补充遗漏的条件。隔一天再做，用遗忘的细节来调整下次复习时间。",
            }.get(i, f"{tag}可以从一个具体的问题开始练习，随后对照材料。")
            blocks = {"title": title, "tldr": text, "tags": tags,
                      "blocks": [{"type": "key_points", "items": [text.split("。")[0]]}]}
            stamp = (clock - timedelta(days=i, minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            await conn.execute("""
                INSERT INTO items(id, connector, source_type, status, parsed_title, summary_tldr,
                   parsed_content, tags_json, created_at, updated_at, summary_blocks_json,
                   category, quality_level, signal_score)
                VALUES (?, 'app_manual', ?, 'completed', ?, ?, ?, ?, ?, ?, ?, ?, 'high', ?)
            """, (f"sample{i}", ["web","bilibili","github","zhihu","text","web"][i],
                  title, text, lead + text, json.dumps(tags), stamp, stamp,
                  json.dumps(blocks), category, 5 if i == 0 else 4))
            await db.sync_item_fts(conn, f"sample{i}", title, text, " ".join(tags))
        await conn.commit()
    await db.close()


def add_new_evidence(db_path):
    # A new collection after the first reflection, with a more specific tag than "知识管理".
    con = sqlite3.connect(db_path, timeout=5)
    try:
        con.execute("""
            INSERT INTO items(id, connector, source_type, status, parsed_title, summary_tldr,
                parsed_content, tags_json, created_at, updated_at, category, quality_level, signal_score)
            VALUES ('new-idea','app_manual','web','completed',?,?,?,?,
                    strftime('%Y-%m-%dT%H:%M:%SZ','now','+1 second'),
                    strftime('%Y-%m-%dT%H:%M:%SZ','now','+1 second'),'学习方法','high',4)
        """, ("复述之后，怎样发现记忆偏差？", "回忆后应尽快核对原文，找到遗漏和理解错误。",
              "主动回忆之后，请用另一种颜色记录遗漏的前提和容易混淆的细节。",
              json.dumps(["主动回忆", "纠错", "学习方法"])))
        con.commit()
    finally:
        con.close()


def verify(browser, url, screens, db_path, width=390, height=844):
    page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=width <= 820,
                            device_scale_factor=1, has_touch=width <= 820, locale="zh-CN")
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda ev: errors.append(ev.text[:280])
            if "Content Security Policy" in ev.text else None)
    page.on("response", lambda r: errors.append(f"{r.status} {r.url.split('?')[0]}")
            if r.status >= 400 and '/favicon' not in r.url else None)
    page.on("dialog", lambda d: d.accept())
    page.add_init_script("""
      window.EchoBoxNative = {
        isNative: () => true, setThemeMode: () => {}, openNativeSettings: () => {},
        checkAppUpdate: () => window.updateChecked = true,
        getAppInfo: () => JSON.stringify({versionCode:9}),
        checkAppUpdateSilent: () => window.silentChecks = (window.silentChecks || 0) + 1,
        readSummary: (text,id) => window.spoken = [text,id],
        stopReading: () => window.stopped = true,
        cacheOfflineSnapshot: () => {}, readOfflineSnapshot: () => null,
      };
    """)
    click = lambda sel: page.locator(sel).first.click()
    # Playwright's wait_for_function uses eval in page context, blocked by production CSP.
    def wait(expr, timeout=6000):
        deadline = time.monotonic() + timeout / 1000
        while time.monotonic() < deadline:
            if page.evaluate(expr):
                return
            page.wait_for_timeout(50)
        raise AssertionError((expr, errors))
    def capture(label):
        page.wait_for_timeout(280)
        overflow = page.evaluate("""() => {
          const errors = [];
          for (const node of [document.documentElement, ...document.querySelectorAll(
            '#studyBody, #studyFooter, .study-source, .search-line, .inbox-heading, .study-week, .home-grid, #modalBody, .study-schedule, #readingBar, .study-question, .ingest-actions, #iqBody, #iqFoot, .iq-tabs, .iq-card, .iq-entry, .iq-pick, .iq-compare, .iq-match, .study-actions, .todo-record, .todo-actions, #todoFilterPills, #todoList')]) {
            if (!node.offsetWidth || node.closest('.modal-backdrop:not(.open)')) continue;
            if (node.scrollWidth > node.clientWidth + 2) errors.push([node.id || node.className, node.scrollWidth, node.clientWidth]);
          }
          return errors;
        }""")
        if screens:
            wait("!document.querySelector('#toast').classList.contains('show') && getComputedStyle(document.querySelector('#toast')).opacity === '0'")
            page.screenshot(path=screens / f"{width}-{label}.png")
        assert not overflow, (label, overflow)
        assert not errors, errors

    try:
        page.goto(url, wait_until="domcontentloaded")
        assert page.evaluate("!!window.EchoBoxWeb"), errors
        page.evaluate("t => window.EchoBoxWeb.applyNativeAuth(t)", TOKEN)
        wait("state.total === 6 && document.querySelector('#studyCaption').innerText.includes('精选')")
        capture("home")
        if width == 390:
            wait("state.sseConnected")
            # The production uploader replaces the metadata directly, outside the API.
            meta = db_path.parent / "releases" / "latest.json"
            tmp = meta.with_suffix(".tmp")
            tmp.write_text(json.dumps({"version_code": 10, "version_name": "4.4.3"}), encoding="utf-8")
            tmp.replace(meta)
            wait("window.silentChecks === 1 && state.lastNotifiedApkCode === 10")
            assert page.evaluate("""async () => {
              healthRequest = null;
              await checkSoftUiUpdate(true);
              maybeTriggerNativeOta(9);
              return window.silentChecks === 1 && !window.updateChecked;
            }""")
            assert page.evaluate("""async () => {
              const original = window.fetch, size = state.pageSize, calls = [];
              window.fetch = async (...args) => {
                const response = await original(...args);
                const url = new URL(response.url);
                if (url.pathname === '/api/v1/items') calls.push(url.searchParams.get('page') + ':' + response.status);
                if (url.pathname === '/api/v1/items/cards') calls.push('cards');
                return response;
              };
              try {
                state.pageSize = 2;
                await loadFeed();
                await loadFeed(true);
                await loadFeed(true);
                const list = document.getElementById('feedList'), last = list.children[5];
                last.focus({preventScroll:true});
                calls.length = 0;
                await loadFeed(false, {isPoll:true});
                if (calls.join() !== '1:304' || state.loadedItems.length !== 6 || last !== list.children[5]) return false;
                state.liveDirtyIds.add(state.loadedItems[5].id);
                await flushLiveRefresh();
                if (calls.join() !== '1:304,cards') return false;
                state.loadedItems = state.loadedItems.toReversed();
                renderFeedItemsList();
                if (document.activeElement !== last || list.firstElementChild !== last) return false;
                calls.length = 0;
                etags.clear();
                state.total++;
                await loadFeed(false, {isPoll:true});
                return calls.length === 3 && state.total === 6 && state.loadedItems.length === 6;
              } finally {
                window.fetch = original;
                state.pageSize = size;
                await loadFeed();
              }
            }""")
        # Preserve card identity for a live text edit, safely display literal text,
        # then verify pagination, trimming, order changes and a failed load-more retry.
        assert page.evaluate("""() => {
          const list=document.querySelector('#feedList'), initial=state.loadedItems, total=state.total;
          const rows=() => Array.from(list.querySelectorAll(':scope > [data-id]'));
          const check=() => rows().map(el=>el.dataset.id).join()===state.loadedItems.map(it=>it.id).join();
          const top=list.firstElementChild;
          const changed={...initial[0],summary_tldr:'<b>literal</b>'};
          state.loadedItems=[changed,...initial.slice(1)]; renderFeedItemsList();
          if (!check() || top!==list.firstElementChild || top.querySelector('.feed-tldr').textContent!=='<b>literal</b>') return false;
          state.total=19; state.loadedItems=initial.slice(0,3); renderFeedItemsList();
          const more=list.querySelector('#btnLoadMoreFeed'); more.disabled=true;
          renderFeedItemsList();
          if (list.querySelector('#btnLoadMoreFeed').disabled || !check()) return false;
          state.loadedItems=initial.slice(); renderFeedItemsList();
          if (!check() || list.querySelectorAll('[data-feed-footer]').length!==1) return false;
          state.loadedItems=[initial[4],initial[0],initial[3],initial[2]]; renderFeedItemsList();
          if (!check()) return false;
          state.loadedItems=[];state.total=0;renderFeedItemsList();
          if (list.childElementCount) return false;
          state.loadedItems=initial; state.total=total;renderFeedItemsList();
          return check() && !list.querySelector('#btnLoadMoreFeed');
        }""")
        assert page.evaluate("!localStorage.getItem('echobox_access_token') && !sessionStorage.getItem('echobox_access_token')")
        click("#btnInquiries")
        wait("!!document.querySelector('#iqQuestion')")
        click("#iqBody [data-iq=example]")
        capture("question")
        click("#iqFoot [data-iq=create]")
        wait("!!document.querySelector('.iq-card')")
        capture("evidence")
        click(".iq-card [data-side=support]")
        wait("document.querySelector('.iq-tally .iq-support b').innerText==='1'")
        click(".iq-card [data-side=against]")
        wait("document.querySelector('.iq-tally .iq-against b').innerText==='1'")
        wait("document.querySelector('.iq-compare')?.innerText.includes('相反立场')")
        click(".iq-compare summary")
        assert page.locator(".iq-match").count() == 2
        capture("overlap")
        click(".iq-compare summary")
        click(".iq-card [data-iq=source]")
        wait("!!state.currentDetailObj")
        page.evaluate("EchoBoxWeb.handleBackPress()")
        assert page.evaluate("Inquiry.isOpen() && !state.currentDetailObj")
        click("#iqFoot [data-iq=think]")
        click("#iqChallenge summary")
        assert page.locator("[data-iq-pick]:checked").count()==0
        page.locator("[data-iq-pick]").first.check()
        click("#iqAsk")
        wait("document.querySelector('#iqResult')?.innerText.includes('本地提示')")
        click("[data-iq=adopt]")
        assert page.locator("#iqAction").input_value()
        click("#iqChallenge summary")
        page.locator("#iqJudgment").fill("对于需要长期记住的材料，先回忆再核对可能更有效。")
        page.locator("#iqReversal").fill("在相同复习时间下，间隔一周后重读组得分更高。")
        page.locator("#iqAction").fill("用两段笔记做一次等时对照")
        page.locator("#iqDays").select_option("14")
        click("#iqBody [data-pane=sources]")
        click("#iqBody [data-pane=think]")
        assert "长期" in page.locator("#iqJudgment").input_value()
        assert page.locator("#iqDays").input_value()=="14"
        capture("judgment")
        def lost_judgment(route):
            assert route.fetch().status == 201
            route.abort()
        page.route("**/inquiries/*/judgments",lost_judgment,times=1)
        click("#iqFoot [data-iq=save]")
        wait("document.querySelector('#toast').innerText.includes('保存结果未确认')")
        click("#iqFoot [data-iq=save]")
        wait("document.querySelectorAll('.iq-entry').length===1")
        click(".iq-record-sources summary")
        assert page.locator(".iq-record-sources [data-iq=source]").count()==2
        capture("trajectory")
        page.evaluate("EchoBoxWeb.handleBackPress()")
        wait("!!document.querySelector('.iq-row')")
        capture("tracking")
        page.evaluate("EchoBoxWeb.handleBackPress()")
        assert not page.evaluate("Inquiry.isOpen()")
        with closing(sqlite3.connect(db_path)) as con:
            assert con.execute("SELECT count(*) FROM inquiry_judgments").fetchone()[0] == 1
            assert con.execute("SELECT count(*) FROM todos WHERE title LIKE '%等时对照%'").fetchone()[0] == 1

        click("#btnThemeToggle")
        wait("document.documentElement.dataset.theme==='dark'")
        wait("!document.querySelector('#toast').classList.contains('show')")
        capture("night")
        click("#btnInquiries")
        click(".iq-row")
        wait("!!document.querySelector('.iq-last')")
        capture("night-evidence")
        click("#inquiryModal [data-iq=close]")
        click("#btnThemeToggle")
        if width <= 820:
            click("#composerDetails summary")
            capture("capture")
            click("#composerDetails summary")
        click("#btnFilters")
        click("#sourcePills [data-source='github']")
        wait("state.total === 1")
        assert not page.locator("#studyHero").is_visible()
        click("#sourcePills [data-source='all']")
        wait("state.total === 6")
        click("#btnFilters")
        click("#btnBatchMode")
        click("#feedList .feed-card[data-id=sample0]")
        assert not page.locator("#btnBatchCompare").is_visible()
        click("#feedList .feed-card[data-id=sample1]")
        click("#btnBatchCompare")
        wait("!!document.querySelector('#studyAnswer')")
        page.locator("#studyAnswer").fill("自选材料的独立草稿")
        click("#btnRevealStudy")
        assert "从一个反例" in page.locator(".study-source").last.inner_text()
        assert "自选对读" in page.locator("#studyModalTitle").inner_text()
        # Exercise both branches without contacting a model provider.
        capture("custom")
        def fake_coach(route):
            data=route.request.post_data_json
            assert data['item_id']=='sample0' and data['peer_id']=='sample1'
            assert data['reflection']=='自选材料的独立草稿'
            route.fulfill(json={"mode":"ai","feedback":"该结论需要限定场景","challenge":"举出一个反例。",
                                "action":"用一段笔记做验证","evidence":[
                                    {"source_id":"sample0","quote":"先把书合上，写出三条"},
                                    {"source_id":"sample1","quote":"找出它何时不再成立"}]})
        page.route("**/api/v1/study/coach",fake_coach,times=1)
        click("#btnStudyCoach")
        wait("document.querySelector('#studyFeedback').innerText.includes('模型反馈')")
        click("#studyFeedback summary")
        assert page.locator("#studyFeedback .evidence-quote").count()==2
        assert "本篇 · 原文" in page.locator("#studyFeedback .evidence-quote").first.inner_text()
        assert "对读 · 摘要" in page.locator("#studyFeedback .evidence-quote").last.inner_text()
        click("#studyFeedback [data-study=adopt]")
        assert page.locator("#studyAction").input_value()=="用一段笔记做验证"
        page.locator("#studyAnswer").fill("改写这次复述")
        assert not page.locator("#studyFeedback").inner_text().strip()
        page.evaluate("EchoBoxWeb.handleBackPress()")
        click("#batchActionDock [data-action=toggle-batch-mode]")
        click("#btnStudyStart")
        wait("!!document.querySelector('#studyAnswer')")
        assert not page.locator("#studyAnswer").input_value()
        click("[data-study=guess]")
        assert "主动回忆" in page.locator(".exercise-reply").inner_text()
        page.locator("#studyAnswer").fill("主动回忆时，先不用看原文。")
        capture("recall")
        page.evaluate("EchoBoxWeb.handleBackPress()")
        click("#btnStudyStart")
        assert "主动回忆" in page.locator("#studyAnswer").input_value()
        click("#btnRevealStudy")
        assert page.locator(".study-source").count() == 2
        capture("compare")
        click(".study-source .study-open")
        wait("!!state.currentDetailObj")
        click("#btnSpeak")
        assert page.evaluate("window.spoken[0].includes('复述')")
        page.evaluate("EchoBoxWeb.handleBackPress()")
        assert page.evaluate("Study.isOpen() && window.stopped")
        assert "主动回忆" in page.locator("#studyAnswer").input_value()
        click("#btnStudyCoach")
        wait("document.querySelector('#studyFeedback')?.innerText.includes('本地练习')")
        click("#studyFeedback [data-study=adopt]")
        assert page.locator("#studyAction").input_value()
        capture("coach")

        # Commit on the synthetic server and then disconnect just before the response arrives.
        saved = []
        def lose_response(route):
            result = route.fetch()
            assert result.status == 200
            saved.append(result.json()["id"])
            route.abort("failed")
        page.route("**/api/v1/study/reviews", lose_response, times=1)
        click("[data-grade=clear]")
        wait("document.querySelector('#toast').innerText.includes('保存结果未确认')")
        assert len(saved) == 1 and "主动回忆" in page.locator("#studyAnswer").input_value()
        click("[data-grade=clear]")
        wait("document.querySelector('#studyCounter').innerText.includes('2 / 3')")
        for n in [2, 3]:
            click("#btnRevealStudy")
            click("[data-grade=partial]")
            if n == 2:
                wait("document.querySelector('#studyCounter').innerText.includes('3 / 3')")
        wait("!!document.querySelector('.study-finish')")
        capture("complete")
        click("#studyBody [data-study=history]")
        wait("document.querySelectorAll('.study-entry').length===3")
        assert page.locator(".study-task").count() == 1
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM todos").fetchone() == (2,)
            assert conn.execute("SELECT COUNT(*) FROM study_reviews WHERE id=?", saved).fetchone() == (1,)
        conn.close()
        capture("history")
        click("#studyModal [data-study=close]")
        add_new_evidence(db_path)
        page.evaluate("Study.loadPlan(true)")
        wait("document.querySelector('#studyCaption').innerText.includes('新线索')")
        click("#btnStudyStart")
        wait("document.querySelector('#studyModalTitle').innerText.includes('回访')")
        assert "不用看原文" not in page.locator("#studyBody").inner_text()
        page.locator("#studyAnswer").fill("复述后还要主动核对遗漏，记录犯过的错。")
        click("#btnRevealStudy")
        assert "不用看原文" in page.locator(".study-earlier").inner_text()
        capture("revisit")
        click("[data-grade=clear]")
        wait("document.querySelector('#studyCounter').innerText.includes('2 / 3')")
        click("#studyModal [data-study=close]")
        click("#btnStudyHistory")
        wait("document.querySelectorAll('.study-entry').length===4")
        click("[data-study=peer-thread]")
        wait("document.querySelector('.study-anchor') && document.querySelectorAll('.study-entry').length===2")
        assert "主动核对遗漏" in page.locator("#studyEntries").inner_text()
        assert "不用看原文" in page.locator("#studyEntries").inner_text()
        capture("timeline")
        page.evaluate("EchoBoxWeb.handleBackPress()")
        wait("document.querySelectorAll('.study-entry').length===4")
        page.locator("#studyQuery").fill("不用看原文")
        page.locator("#studyQuery").press("Enter")
        wait("document.querySelectorAll('.study-entry').length===1")
        assert page.locator(".study-task").count() == 1
        click("[data-study=undo]")
        wait("document.querySelectorAll('.study-entry').length===0")
        click("#studyModal [data-study=close]")
        click("#feedList .feed-card")
        wait("!!state.currentDetailObj")
        capture("detail")
        click("#detailModal [data-iq=attach]")
        click(".iq-row")
        wait("!!document.querySelector('.iq-summary')")
        click("#inquiryModal [data-iq=close]")
        click("#feedList .feed-card")
        wait("!!state.currentDetailObj")
        click("#detailModal [data-study=single]")
        # Wait for the single-card view and its counter together, including async modal transitions.
        wait("""Study.isOpen() && !!document.querySelector('#studyModal #studyAnswer') &&
                document.querySelector('#studyCounter')?.textContent.trim() === '1 / 1'""")
        assert page.locator("#studyCounter").text_content().strip() == "1 / 1"
        page.keyboard.press("Escape")
        assert not page.evaluate("Study.isOpen()")
        with closing(sqlite3.connect(db_path, timeout=5)) as db:
            db.execute("""INSERT INTO todos(id,item_id,title,priority,created_at,updated_at)
                          VALUES('sample-todo','sample0','试试先回忆，再翻开笔记','normal','2026-12-10','2026-12-10')""")
            db.execute("""INSERT INTO todo_replacements(id,item_id,title,due_hint,priority,created_at,replaced_at)
                          VALUES('past-sample','sample0','隔一周再做一次相同的测验','下周一','high',
                          '2026-12-10T02:00:00Z','2026-12-13T03:30:00Z')""")
            db.commit()
        page.evaluate("switchTab('todos', {forceReload:true})")
        wait("document.querySelector('#todoList').innerText.includes('检验')")
        click('#todoList [data-action="keep-todo"][data-id="sample-todo"]')
        wait("!document.querySelector('#todoList [data-action=keep-todo][data-id=sample-todo]')")
        click('#todoFilterPills [data-tfilter=replacements]')
        wait("!!document.querySelector('#todoList [data-action=restore-todo]')")
        capture("recover")
        click('#todoList [data-action=restore-todo]')
        wait("state.todoFilter === 'false' && document.querySelector('#todoList').innerText.includes('隔一周再做')")
        with closing(sqlite3.connect(db_path, timeout=5)) as db:
            assert db.execute("SELECT count(*) FROM todos WHERE id IN ('past-sample','sample-todo') AND is_manual=1").fetchone()[0] == 2
            assert db.execute("SELECT count(*) FROM todo_replacements").fetchone()[0] == 0
        click('#todoFilterPills [data-tfilter=replacements]')
        wait("document.querySelector('#todoList').innerText.includes('暂无可找回')")
        click('#todoFilterPills [data-tfilter=false]')
        wait("document.querySelector('#todoList').innerText.includes('隔一周再做')")
        page.evaluate("switchTab('settings')")
        wait("document.querySelector('#btnDevices').offsetWidth > 0")
        click("#btnIssuePairCode")
        wait("document.querySelector('#pairCodeText').textContent.length === 9")
        label = "Desktop <test> 模拟设备"
        response = page.request.post(url + "api/v1/settings/pair/claim", data={
            "code": page.locator("#pairCodeText").text_content(), "label": label,
        })
        assert response.status == 200
        auth = {"Authorization": "Bearer " + response.json()["access_token"]}
        assert page.request.get(url + "api/v1/settings", headers=auth).status == 200
        click("#btnCancelPairCode")
        wait("!document.querySelector('#pairCodeText').textContent")
        click("#btnDevices")
        wait("document.querySelector('#pairedDevices').textContent.includes('<test>')")
        assert page.locator("#pairedDevices test").count() == 0
        capture("devices")
        click("#pairedDevices button")
        wait("document.querySelector('#pairedDevices').textContent.includes('暂无独立配对设备')")
        assert page.request.get(url + "api/v1/settings", headers=auth).status == 401
        click("#btnIssuePairCode")
        wait("document.querySelector('#pairCodeText').textContent.length === 9")
        click("#btnCheckNativeOta")
        assert page.evaluate("window.updateChecked")
        page.evaluate("""() => {
            document.querySelector('#cfgTextKey').value='synthetic-key-in-field';
            document.querySelector('#cfgBiliCookie').value='synthetic-cookie-in-field';
            document.querySelector('#ingestNote').value='draft-synthetic';
            state.nativeScreenshots=[{uri:'test'}];
            state.lightboxImages=['synthetic'];
            state.selectedFile=new File(['demo'], 'demo.txt');
            state.graphData={nodes:[{id:'private-node'}]};
            logoutToken();
        }""")
        assert page.evaluate("""!document.querySelector('#cfgTextKey').value && !document.querySelector('#cfgBiliCookie').value &&
                !document.querySelector('#ingestNote').value && !state.selectedFile && !state.graphData &&
                !state.nativeScreenshots.length && !state.lightboxImages.length && !state.lastNotifiedApkCode &&
                [state.detailCache, state.detailPrefetching, state.digestCache, state.dossierCache].every(c => !c.size) &&
                !document.getElementById('feedList').childNodes.length""")
        assert page.evaluate("!document.querySelector('#pairCodeText').textContent && !document.querySelector('#pairedDevices').textContent")
        assert page.evaluate("!state.token && !document.querySelector('#studyBody').innerText && !document.querySelector('#iqBody').innerText")
        assert not errors, errors
        print(f"PASS {width}x{height}, theme, auth, capture, filters, study, comparison, audio bridge, "
              "return, drafts, mock AI citations, local fallback, recall, task, notebook, custom pair, "
              "revisit, timeline, undo, lost response, inquiry board, AI privacy, history, keep & restore, device pairing and revocation, OTA, logout", flush=True)
    except Exception:
        print("Browser errors", errors, flush=True)
        if screens:
            page.screenshot(path=screens / f"{width}-error.png")
        raise
    finally:
        page.close()


def verify_pair_login(page, url):
    """Claim a real one-time device token, with a simulated first empty inbox."""
    owner = {"Authorization": "Bearer " + TOKEN}
    settings = url + "api/v1/settings"
    issued = page.request.post(settings + "/pair", headers=owner, data={"action": "issue"})
    assert issued.status == 200
    code = issued.json()["code"]
    page.route("**/api/v1/items?*", lambda route: route.fulfill(json={"items": [], "total": 0}), times=1)
    page.locator("#gateMethod").click()
    pair = page.locator("#gatePairInput")
    pair.fill(code.lower().replace("-", ""))
    assert pair.input_value() == code
    with page.expect_response("**/settings/pair/claim") as claim:
        pair.press("Enter")
    assert claim.value.status == 200
    device = claim.value.json()["device_id"]
    try:
        page.locator("#onboardingGuide").wait_for(state="visible")
        assert page.evaluate("""!!sessionStorage.getItem('echobox_access_token')
            && !localStorage.getItem('echobox_access_token') && !pairInput.value
            && document.querySelector('#feedList').childElementCount === 0""")
        page.locator("#guideNote").click()
        assert page.evaluate("document.activeElement.id === 'ingestText'")
        page.locator("#guideModel").click()
        page.locator("#deviceStatus", has_text="配对设备").wait_for()
        assert page.locator("#btnDevices").is_hidden()
        assert page.locator("#tab-settings > details.settings-fold:not([open])").count() == 6
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.evaluate("switchTab('feed')")
        page.locator("#feedList .feed-card").first.wait_for(state="visible")
        assert page.locator("#onboardingGuide").is_hidden()
        assert page.evaluate("""async () => {
            const path = '/api/v1/items/facets';
            const data = await apiFetch(path);
            return etags.has(path) && data === await apiFetch(path);
        }""")
        requests = []
        page.on("request", lambda r: requests.append(r.url) if r.url.endswith("/intelligence/analytics") else None)
        page.evaluate("""() => {
            const pill = document.querySelector('#intelSubPills [data-sub="analytics"]');
            pill.dispatchEvent(new PointerEvent('pointerenter'));
            pill.dispatchEvent(new PointerEvent('pointerdown'));
            state.intelSub = 'analytics';
            switchTab('intel');
        }""")
        page.locator("#analyticsContainer .kpi-val").first.wait_for(state="visible")
        assert len(requests) == 1
        assert page.evaluate("""async () => {
            const old = document.querySelector('#analyticsContainer .kpi-val');
            await loadAnalytics();
            return old === document.querySelector('#analyticsContainer .kpi-val');
        }""")
        page.evaluate("logoutToken()")
        assert page.evaluate("""[etags, intents, pendingReads, todoBuckets, signatures,
            timeCache, markdownCache, tabSnapshots].every(cache => !cache.size)
            && !pairInput.value && !sessionStorage.getItem('echobox_access_token')""")
    finally:
        assert page.request.delete(settings + "/devices/" + device, headers=owner).status == 200


def verify_browser(browser, url, screens, width, height):
    page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=width<=820,
                            device_scale_factor=1, has_touch=width<=820, locale="zh-CN")
    page.set_default_timeout(6500)
    problems = []
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.on("console",lambda m: problems.append(m.text[:240]) if "Content Security Policy" in m.text else None)
    try:
        page.goto(url,wait_until="domcontentloaded")
        page.locator("#gateConnect").wait_for(state="visible")
        assert page.locator("#gateSwitch").is_hidden()
        assert page.locator("#gateHost").inner_text() in url
        if screens:
            page.screenshot(path=screens / f"{width}-login.png")
        page.locator("#gateTokenInput").fill(TOKEN)
        page.locator("#gateConnect").click()
        page.locator("#feedList .feed-card").first.wait_for(state="visible")
        assert page.evaluate("!localStorage.getItem('echobox_access_token') && !!sessionStorage.getItem('echobox_access_token')")
        assert page.evaluate("!Object.keys(localStorage).some(k=>k.startsWith('echobox_cache_'))")
        assert page.evaluate("""() => {try {trustedApi('https://invalid.example/api/v1/media/sample')}
                                        catch {return true} return false}""")
        page.reload(wait_until="domcontentloaded")
        page.locator("#feedList .feed-card").first.wait_for(state="visible")
        page.evaluate("logoutToken()")
        page.locator("#loginGate").wait_for(state="visible")
        assert page.evaluate("!localStorage.getItem('echobox_access_token') && !sessionStorage.getItem('echobox_access_token')")
        assert page.locator("#gateTokenInput").input_value()==""
        page.evaluate("t => localStorage.setItem('echobox_access_token', t)",TOKEN)
        page.reload(wait_until="domcontentloaded")
        page.locator("#feedList .feed-card").first.wait_for(state="visible")
        assert page.evaluate("!localStorage.getItem('echobox_access_token') && !!sessionStorage.getItem('echobox_access_token')")
        page.evaluate("logoutToken()")
        verify_pair_login(page, url)
        assert not problems, problems
        print(f"PASS browser {width}x{height}, gate, session, CSP, private cache, same-origin, migration, logout",flush=True)
    finally:
        page.close()


def run(browser, width, height, screens):
    with tempfile.TemporaryDirectory() as folder, socket.socket() as sock:
        app = create_app(Settings(_env_file=None, data_dir=folder, access_token=TOKEN, app_secret=TOKEN,
                                  enable_playwright=False, wecom_corp_id="", default_llm_api_key=""))
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(asyncio.run, seed(app)).result()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False, timeout_graceful_shutdown=2))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(300):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            verify_browser(browser, f"http://127.0.0.1:{port}/", screens, width, height)
            verify(browser, f"http://127.0.0.1:{port}/", screens, Path(folder) / "echobox.db", width, height)
        finally:
            server.should_exit = True
            thread.join(8)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--screens", type=Path)
    parser.add_argument("--quick", action="store_true")
    args = parser.parse_args()
    if args.screens:
        args.screens.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(channel="chrome")
        except Exception:
            browser = pw.chromium.launch()
        try:
            sizes = [(390,844)] if args.quick else [(390,844), (320,640), (430,932), (1366,900)]
            for width, height in sizes:
                run(browser, width, height, args.screens)
        finally:
            browser.close()
