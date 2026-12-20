"""Run python benchmark_mobile.py with Playwright and Chromium installed.

Starts a loopback server on a random port. The measurement ends at synchronous
layout and excludes network, paint, frame scheduling and native WebView code.
"""
import asyncio
import socket
import statistics
import tempfile
import threading
import time

import uvicorn
from playwright.sync_api import sync_playwright

from app.core.config import Settings
from app.main import create_app
from app.models.schemas import KeyPointsBlock, SummaryOutput


async def seed(app):
    db = app.state.container.db
    await db.init()
    summary = SummaryOutput(
        title="EchoBox 阅读优化",
        tldr="收藏本文，了解如何在移动设备上阅读和搜索长文。",
        blocks=[KeyPointsBlock(items=["先在收件箱打开一篇文章，再阅读要点和笔记。" * 3] * 16)],
    )
    async with db.connect() as conn:
        await conn.executemany(
            """
            INSERT INTO items (id, connector, source_type, status, parsed_title, summary_tldr,
                tags_json, created_at, updated_at, summary_blocks_json, is_read, signal_score, quality_level)
            VALUES (?, 'app_manual', 'web', 'completed', ?, ?, ?, ?, ?, ?, ?, 4, 'high')
            """,
            (
                (
                    f"card{i:04d}", f"第 {i+1} 篇 · 移动端阅读体验和检索性能", summary.tldr,
                    '["移动阅读","软件开发","效率"]',
                    f"2026-09-03T15:{(459-i)//60:02}:{(459-i)%60:02}Z", "2026-09-04T00:00:00Z",
                    summary.model_dump_json(), i % 4 == 3,
                )
                for i in range(460)
            ),
        )
        await conn.execute("""
            INSERT INTO items_fts(rowid, item_id, title_seg, summary_seg, tags_seg)
            SELECT rowid, id, parsed_title, '阅读', '效率' FROM items
        """)
        await conn.commit()
    await db.close()


def measure(page, url):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("sessionStorage.setItem('echobox_access_token', 'test-perf-only')")
    page.goto(url, wait_until="domcontentloaded")
    # Wait through the DevTools driver, without granting unsafe-eval to the page.
    for _ in range(160):
        if page.evaluate("state.loadedItems.length === 40"):
            break
        page.wait_for_timeout(50)
    else:
        raise AssertionError(("initial feed did not load", errors))
    assert page.evaluate("!localStorage.getItem('echobox_access_token') && !!sessionStorage.getItem('echobox_access_token')")
    page.evaluate("async () => { for (let i = 0; i < 9; i++) await loadFeed(true); }")
    assert page.locator("#feedList .feed-card").count() == 400
    page.evaluate("document.querySelector('#feedList .feed-card').scrollIntoView()")
    page.wait_for_timeout(250)
    for kind in ['refresh','append','first']:
        samples = page.evaluate("""async kind => {
            const all=state.loadedItems.slice();
            const samples=[];
            for(let i=0;i<14;i++){
              if (kind!=='refresh') {
                state.loadedItems=all.slice(0,kind==='append'?360:0);
                renderFeedItemsList();
                void document.body.offsetHeight;
              }
              await new Promise(resolve=>requestAnimationFrame(resolve));
              state.loadedItems = kind==='first'?all.slice(0,40):all.slice();
              if(kind==='refresh') state.loadedItems[0]={...all[0],summary_tldr:'正在更新 '+i};
              const start=performance.now();
              renderFeedItemsList();
              void document.getElementById('feedList').offsetHeight;
              samples.push(performance.now()-start);
            }
            return samples.slice(2);
        }""", kind)
        print(kind, "median_ms", round(statistics.median(samples), 2), "samples", samples)
    assert not errors, errors


def benchmark(run=measure):
    with tempfile.TemporaryDirectory() as folder, socket.socket() as sock:
        app = create_app(Settings(
            _env_file=None, data_dir=folder, access_token="test-perf-only",
            app_secret="temp-only-secret", enable_playwright=False,
            wecom_corp_id="", default_llm_api_key="",
        ))
        asyncio.run(seed(app))
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="error", access_log=False, timeout_graceful_shutdown=2,
        ))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(300):
                if server.started:
                    break
                time.sleep(0.05)
            else:
                raise RuntimeError("Local test server did not start")
            with sync_playwright() as playwright:
                try:
                    browser = playwright.chromium.launch(channel="chrome")
                except Exception:
                    browser = playwright.chromium.launch()
                try:
                    page = browser.new_page(
                        viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
                        device_scale_factor=2, locale="zh-CN",
                    )
                    cdp = page.context.new_cdp_session(page)
                    cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
                    print("Browser", browser.version)
                    run(page, f"http://127.0.0.1:{port}/")
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(8)


if __name__ == "__main__":
    benchmark()
