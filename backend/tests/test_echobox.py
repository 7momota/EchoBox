from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from app.connectors.wecom import WXBizMsgCrypt
from app.core.config import Settings
from app.core.crypto import CryptoManager, mask_secret
from app.models.domain import ParsedContent, SourceType
from app.models.schemas import DigestBlocks, DigestThemeCluster, DigestTopPick, SummaryOutput
from app.parsers.base import ParseInput, ParserContext
from app.parsers.bilibili_parser import BilibiliParser, merge_subtitle_segments, sign_wbi_params
from app.parsers.heybox_parser import _parse_heybox_html
from app.parsers.image_parser import ImageParser
from app.services.llm_service import parse_summary_output
from app.main import create_app


def _make_sample_png(width: int = 2400, height: int = 1200) -> bytes:
    img = Image.new("RGB", (width, height), color=(37, 99, 235))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_crypto_roundtrip_and_mask() -> None:
    crypto = CryptoManager("super-secret-key-for-testing")
    cipher = crypto.encrypt("sk-live-1234567890abcdef")
    assert cipher != "sk-live-1234567890abcdef"
    assert crypto.decrypt(cipher) == "sk-live-1234567890abcdef"
    assert mask_secret("sk-live-1234567890abcdef") == "sk-l****cdef"
    assert mask_secret("abc") == "***"


def test_wecom_crypt_roundtrip() -> None:
    # 43-char valid base64 EncodingAESKey (decodes to 32 bytes)
    aes_key = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"
    crypt = WXBizMsgCrypt(token="my_token", encoding_aes_key=aes_key, corp_id="ww12345678")
    enc, sig = crypt.encrypt_message("hello_echostr_2026", timestamp="1700000000", nonce="nonce123")
    plain = crypt.verify_url(sig, "1700000000", "nonce123", enc)
    assert plain == "hello_echostr_2026"


def test_bilibili_subtitle_merge_and_wbi() -> None:
    body = [
        {"from": 1.0, "content": "大家好欢迎来看"},
        {"from": 12.0, "content": "今天聊黑神话二周目配装"},
        {"from": 30.0, "content": "首先看混铁棍的属性"},
        {"from": 65.0, "content": "最后总结避坑指南"},
    ]
    merged = merge_subtitle_segments(body, window_sec=25)
    assert "[00:01]" in merged
    assert "[00:30]" in merged
    assert "[01:05]" in merged

    signed = sign_wbi_params({"bvid": "BV1xx411c7mD", "cid": 12345}, "imgkey1234567890" * 2, "subkey1234567890" * 2)
    assert "w_rid" in signed and len(signed["w_rid"]) == 32
    assert "wts" in signed


def test_heybox_html_parser_normal_and_captcha() -> None:
    html_ok = """
    <html><head><title>黑神话二周目攻略 - 小黑盒</title></head>
    <body>
      <article class="post-content">
        <p>这是一篇非常详细的黑神话悟空二周目配装实测攻略，核心思路是叠满防御转攻击与暴击率，实测伤害提升显著。</p>
      </article>
      <div class="comment-list"><p class="comment-content">热评提醒：三周目建议换牛魔套霸体！</p></div>
    </body></html>
    """
    title, body, comments, hit_captcha = _parse_heybox_html(html_ok)
    assert "黑神话" in title
    assert "混铁棍" in body or "二周目配装" in body
    assert not hit_captcha
    assert any("牛魔套" in c for c in comments)

    _, _, _, is_cap = _parse_heybox_html("<html><body>请完成滑动验证后继续访问</body></html>")
    assert is_cap is True


def test_llm_json_parser_and_weak_model_fallback() -> None:
    fenced = """```json
    {
      "title": "B站实测",
      "category": "游戏攻略",
      "tags": ["配装", "B站"],
      "tldr": "一句话核心结论",
      "blocks": [
        {
          "type": "timeline",
          "title": "章节大纲",
          "items": [{"time_label": "01:15", "summary": "武器对比"}]
        }
      ],
      "extracted_todos": [{"title": "周六测试配装", "due_hint": "周六", "priority": "high"}],
      "search_keywords": "黑神话 配装"
    }
    ```"""
    parsed, used_fallback = parse_summary_output(fenced, fallback_title="默认标题", default_bvid="BV1test12345")
    assert not used_fallback
    assert parsed.blocks[0].type == "timeline"
    assert parsed.blocks[0].bvid == "BV1test12345"
    assert parsed.blocks[0].items[0].time_sec == 75
    assert len(parsed.extracted_todos) == 1

    # Weak model returns plain markdown instead of JSON -> graceful markdown_fallback
    fallback, used_fb = parse_summary_output("## 总结\n这是一段纯 Markdown 回答", fallback_title="弱模型标题")
    assert used_fb is True
    assert fallback.blocks[0].type == "markdown_fallback"
    assert "Markdown" in fallback.blocks[0].markdown


@pytest.mark.asyncio
async def test_image_parser_compresses_and_creates_thumb(tmp_path: Path) -> None:
    parser = ImageParser()
    settings = Settings(data_dir=str(tmp_path))
    ctx = ParserContext(settings=settings, media_root=settings.media_path, cookies={})
    raw_png = _make_sample_png(2400, 1200)

    result = await parser.parse(
        ParseInput(item_id="01TESTIMG", source_type=SourceType.IMAGE, media_bytes=raw_png, user_note="显卡天梯图"),
        ctx,
    )
    assert result.media_path and result.thumb_path
    assert result.image_base64
    assert result.meta["width"] == 2048
    assert result.meta["height"] == 1024
    assert (settings.media_path / result.media_path).exists()
    assert (settings.media_path / result.thumb_path).exists()


@pytest.mark.asyncio
async def test_full_end_to_end_api_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    aes_key = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"
    settings = Settings(
        access_token="test-token-123",
        app_secret="test-secret-key-000",
        data_dir=str(tmp_path),
        enable_playwright=False,
        wecom_corp_id="ww_test_corp",
        wecom_agent_secret="secret_agent",
        wecom_token="wecom_tok",
        wecom_encoding_aes_key=aes_key,
    )
    app = create_app(custom_settings=settings)
    container = app.state.container

    # Mock LLM calls so integration tests run offline & deterministically
    async def fake_summarize(parsed: ParsedContent, **_kwargs):
        out = SummaryOutput.model_validate(
            {
                "schema_version": 1,
                "title": f"AI总结：{parsed.title}",
                "category": "数码硬件" if parsed.source_type == "image" else "游戏攻略",
                "tags": ["测试标签", "显卡" if parsed.source_type == "image" else "小黑盒"],
                "tldr": f"省流总结：{parsed.title}",
                "blocks": [
                    {"type": "key_points", "title": "核心要点", "items": ["要点一：性能提升显著", "要点二：性价比极高"]},
                    {"type": "entities", "title": "关键信息", "items": [{"label": "型号", "value": "RTX 5070 Ti"}]},
                ],
                "extracted_todos": [
                    {"title": "双十二关注显卡史低价格", "due_hint": "12月12日", "due_date": "2026-12-12", "priority": "high"}
                ],
                "search_keywords": "显卡 天梯图 RTX 5070 Ti 对比 史低",
            }
        )
        return out, False

    async def fake_digest(digest_type, period_label, items_payload, open_todos_payload):
        first_id = items_payload[0]["item_id"]
        return DigestBlocks(
            schema_version=1,
            digest_type=digest_type,
            title=f"{'日报' if digest_type == 'daily' else '周报'} {period_label}",
            overview=f"本期共汇总 {len(items_payload)} 条情报。",
            top_picks=[DigestTopPick(item_id=first_id, title=items_payload[0]["title"], reason="最值得看")],
            theme_clusters=[
                DigestThemeCluster(theme="显卡与游戏专题", summary="融合图文与截图结论。", item_ids=[i["item_id"] for i in items_payload])
            ],
            todo_highlights=[],
        )

    monkeypatch.setattr(container.llm_service, "summarize_item", AsyncMock(side_effect=fake_summarize))
    monkeypatch.setattr(container.llm_service, "generate_digest_blocks", AsyncMock(side_effect=fake_digest))

    headers = {"Authorization": "Bearer test-token-123"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Web Console, OpenAPI Chinese UI, Health & Auth check
            web_resp = await client.get("/")
            assert web_resp.status_code == 200
            assert "EchoBox" in web_resp.text and "情报收件箱" in web_resp.text

            h = await client.get("/health")
            assert h.status_code == 200
            assert h.json()["wecom_enabled"] is True

            unauth = await client.get("/api/v1/items")
            assert unauth.status_code == 401

            # 2. Settings encrypted hot-update & masked read
            put_llm = await client.put(
                "/api/v1/settings/llm",
                headers=headers,
                json={"text": {"api_key": "sk-secret-99998888", "base_url": "https://api.example.com/v1", "model": "deepseek-chat"}},
            )
            assert put_llm.status_code == 200
            assert put_llm.json()["llm"]["text"]["api_key_masked"] == "sk-s****8888"

            # 3. WeCom silent webhook + idempotency deduplication
            crypt = container.connectors.wecom.crypt
            xml_body = (
                "<xml><ToUserName><![CDATA[ww_test_corp]]></ToUserName>"
                "<FromUserName><![CDATA[user1]]></FromUserName>"
                "<CreateTime>1700000000</CreateTime>"
                "<MsgType><![CDATA[text]]></MsgType>"
                "<Content><![CDATA[周末去买新显卡]]></Content>"
                "<MsgId>9988776655</MsgId></xml>"
            )
            enc_xml, sig = crypt.encrypt_message(xml_body, "1700000000", "n1")
            wrapped_xml = f"<xml><Encrypt><![CDATA[{enc_xml}]]></Encrypt></xml>"

            r1 = await client.post(
                "/webhooks/wecom",
                params={"msg_signature": sig, "timestamp": "1700000000", "nonce": "n1"},
                content=wrapped_xml,
            )
            assert r1.status_code == 200
            assert r1.text == ""  # Strictly silent

            # Duplicate WeCom retry must not create a second item
            r2 = await client.post(
                "/webhooks/wecom",
                params={"msg_signature": sig, "timestamp": "1700000000", "nonce": "n1"},
                content=wrapped_xml,
            )
            assert r2.status_code == 200

            # 4. Upload screenshot via /ingest/media
            png_bytes = _make_sample_png(800, 600)
            up = await client.post(
                "/api/v1/ingest/media",
                headers=headers,
                data={"user_note": "最新显卡性能天梯图", "connector": "android_share"},
                files={"file": ("gpu.png", png_bytes, "image/png")},
            )
            assert up.status_code == 202
            img_item_id = up.json()["item_id"]

            # Wait for queue worker to finish both items
            await container.queue_worker._queue.join()

            # 5. Verify FTS5 Chinese semantic screenshot search ("显卡")
            search_resp = await client.get("/api/v1/items", headers=headers, params={"q": "天梯图"})
            assert search_resp.status_code == 200
            found_ids = [i["id"] for i in search_resp.json()["items"]]
            assert img_item_id in found_ids

            # 6. Verify detail, media fetch, and Markdown export
            detail_resp = await client.get(f"/api/v1/items/{img_item_id}", headers=headers)
            assert detail_resp.status_code == 200
            detail = detail_resp.json()
            assert detail["status"] == "completed"
            assert detail["media_path"].endswith(".webp")

            media_resp = await client.get(f"/api/v1/media/{detail['media_path']}", params={"token": "test-token-123"})
            assert media_resp.status_code == 401  # credentials may not travel in URLs
            media_resp = await client.get(f"/api/v1/media/{detail['media_path']}", headers=headers)
            assert media_resp.status_code == 200

            md_resp = await client.get(f"/api/v1/items/{img_item_id}/export", headers=headers)
            assert md_resp.status_code == 200
            assert "一句话省流" in md_resp.text

            # 7. Verify auto-extracted Todos + completion
            todos_resp = await client.get("/api/v1/todos", headers=headers, params={"completed": "false"})
            assert todos_resp.status_code == 200
            todos = todos_resp.json()
            assert len(todos) >= 1
            todo_id = todos[0]["id"]
            assert todos[0]["item_id"] is not None

            done_resp = await client.patch(f"/api/v1/todos/{todo_id}", headers=headers, json={"is_completed": True})
            assert done_resp.status_code == 200
            assert done_resp.json()["is_completed"] is True

            # 8. Generate Daily & Weekly Digests
            daily_resp = await client.post("/api/v1/digests/generate", headers=headers, json={"digest_type": "daily"})
            assert daily_resp.status_code == 200
            assert daily_resp.json()["item_count"] == 2

            weekly_resp = await client.post("/api/v1/digests/generate", headers=headers, json={"digest_type": "weekly"})
            assert weekly_resp.status_code == 200
            assert len(weekly_resp.json()["blocks"]["theme_clusters"]) == 1

            # 9. Delete image item cleans up media files on disk
            media_file = settings.media_path / detail["media_path"]
            assert media_file.exists()
            del_resp = await client.delete(f"/api/v1/items/{img_item_id}", headers=headers)
            assert del_resp.status_code == 204
            assert not media_file.exists()


@pytest.mark.asyncio
async def test_bilibili_parser_full_and_degraded_without_subtitle(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)
    parser = BilibiliParser()
    settings = Settings(data_dir=str(tmp_path))

    # Case 1: Full subtitle + hot comments via b23.tv redirect
    respx_mock.get("https://api.bilibili.com/x/frontend/finger/spi").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"b_3": "buvid3_demo", "b_4": "buvid4_demo"}})
    )
    respx_mock.get("https://b23.tv/abc123").mock(
        return_value=httpx.Response(302, headers={"Location": "https://www.bilibili.com/video/BV1xx411c7mD"})
    )
    respx_mock.get("https://www.bilibili.com/video/BV1xx411c7mD").mock(return_value=httpx.Response(200, text="ok"))
    respx_mock.get("https://api.bilibili.com/x/web-interface/view").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "bvid": "BV1xx411c7mD",
                    "aid": 1001,
                    "cid": 2002,
                    "title": "黑神话二周目实测",
                    "desc": "详细配装测试",
                    "duration": 310,
                    "pic": "https://i0.hdslb.com/cover.jpg",
                    "owner": {"name": "测试UP", "mid": 999},
                },
            },
        )
    )
    respx_mock.get("https://api.bilibili.com/x/web-interface/nav").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "wbi_img": {
                        "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                        "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                    }
                },
            },
        )
    )
    respx_mock.get("https://api.bilibili.com/x/player/v2").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "subtitle": {
                        "subtitles": [{"lan": "ai-zh", "subtitle_url": "//aisub.hdslb.com/sub.json"}]
                    }
                },
            },
        )
    )
    respx_mock.get("https://api.bilibili.com/x/player/wbi/v2").mock(
        return_value=httpx.Response(412, text="<html>blocked</html>")
    )
    respx_mock.get("https://api.bilibili.com/x/web-interface/view/conclusion/get").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"model_result": {}}})
    )
    respx_mock.get("https://aisub.hdslb.com/sub.json").mock(
        return_value=httpx.Response(
            200,
            json={"body": [{"from": 10.0, "content": "这里推荐混铁棍"}, {"from": 45.0, "content": "注意蓝耗管理"}]},
        )
    )
    respx_mock.get("https://api.bilibili.com/x/v2/reply/wbi/main").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "top": {"upper": {"content": {"message": "置顶工具链接：https://example.com/build"}}},
                    "replies": [{"like": 888, "content": {"message": "课代表：二周目暴击流最强"}}],
                },
            },
        )
    )
    respx_mock.get("https://api.bilibili.com/x/tag/archive/tags").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": [{"tag_name": "黑神话悟空"}, {"tag_name": "配装"}]})
    )
    respx_mock.get("https://i0.hdslb.com/cover.jpg").mock(
        return_value=httpx.Response(200, content=_make_sample_png(640, 360), headers={"content-type": "image/png"})
    )
    respx_mock.get("https://api.bilibili.com/x/player/videoshot").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"image": []}})
    )

    ctx = ParserContext(settings=settings, media_root=settings.media_path, cookies={"bilibili_sessdata": "demo"})
    parsed = await parser.parse(
        ParseInput(item_id="01BILI1", source_type=SourceType.BILIBILI, raw_url="https://b23.tv/abc123"),
        ctx,
    )
    assert parsed.degraded_reason is None
    assert parsed.meta["bvid"] == "BV1xx411c7mD"
    assert "[00:10]" in parsed.content
    assert "课代表" in parsed.content
    assert "置顶工具链接" in parsed.content
    assert parsed.thumb_path and (settings.media_path / parsed.thumb_path).exists()

    # Case 2: No subtitle & no conclusion -> graceful degradation
    respx_mock.get("https://api.bilibili.com/x/player/v2").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})
    )
    respx_mock.get("https://api.bilibili.com/x/player/wbi/v2").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})
    )
    degraded = await parser.parse(
        ParseInput(item_id="01BILI2", source_type=SourceType.BILIBILI, raw_url="https://www.bilibili.com/video/BV1xx411c7mD"),
        ctx,
    )
    assert degraded.degraded_reason == "bilibili_no_subtitle"
    assert "课代表" in degraded.content


@pytest.mark.asyncio
async def test_retry_preserves_completed_todos_and_crash_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(access_token="tok", app_secret="sec", data_dir=str(tmp_path), enable_playwright=False)
    app = create_app(custom_settings=settings)
    container = app.state.container

    call_count = 0

    async def fake_summarize(parsed: ParsedContent, **_kwargs):
        nonlocal call_count
        call_count += 1
        out = SummaryOutput.model_validate(
            {
                "schema_version": 1,
                "title": f"版本{call_count}：{parsed.title}",
                "category": "灵感备忘",
                "tags": ["测试"],
                "tldr": f"第{call_count}次总结",
                "blocks": [{"type": "note_highlight", "title": "灵感", "content": parsed.content}],
                "extracted_todos": [{"title": f"待办V{call_count}", "priority": "normal"}],
                "search_keywords": "测试 灵感",
            }
        )
        return out, False

    monkeypatch.setattr(container.llm_service, "summarize_item", AsyncMock(side_effect=fake_summarize))

    headers = {"Authorization": "Bearer tok"}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.post("/api/v1/ingest", headers=headers, json={"raw_text": "周末研究一下新框架"})
            item_id = r.json()["item_id"]
            await container.queue_worker._queue.join()

            # Mark V1 todo completed, then retry item without reparsing
            todos1 = (await client.get("/api/v1/todos", headers=headers)).json()
            assert len(todos1) == 1
            await client.patch(f"/api/v1/todos/{todos1[0]['id']}", headers=headers, json={"is_completed": True})

            retry_resp = await client.post(f"/api/v1/items/{item_id}/retry", headers=headers, json={"reparse": False})
            assert retry_resp.status_code == 202
            await container.queue_worker._queue.join()

            todos2 = (await client.get("/api/v1/todos", headers=headers)).json()
            titles = {t["title"]: t["is_completed"] for t in todos2}
            assert titles["待办V1"] is True
            assert titles["待办V2"] is False

            # Simulate pending row stuck before restart -> recover_pending finds it
            async with container.db.connect() as conn:
                await conn.execute("UPDATE items SET status = 'pending' WHERE id = ?", (item_id,))
                await conn.commit()
            recovered = await container.queue_worker.recover_pending()
            assert recovered == 1
            await container.queue_worker._queue.join()


def test_heybox_link_tree_json_extraction() -> None:
    from app.parsers.heybox_parser import _extract_from_link_tree_json, canonicalize_heybox_url

    canon, lid = canonicalize_heybox_url(
        "https://api.xiaoheihe.cn/v3/bbs/app/api/web/share?h_camp=link&link_id=198434097"
    )
    assert canon == "https://www.xiaoheihe.cn/app/bbs/link/198434097"
    assert lid == "198434097"

    # 1. Normal rich-text JSON post with embedded HTML + grouped comments
    ok_payload = {
        "status": "ok",
        "result": {
            "link": {
                "title": "黑神话二周目实测最强配装",
                "user": {"username": "老玩家"},
                "text": json.dumps(
                    [
                        {"type": "text", "text": "<p><img src='x.png'/>第一段：混铁棍配合牛魔套防御转攻击极强。</p>"},
                        {"type": "img", "url": "https://img.example.com/1.jpg", "desc": "面板截图"},
                        {"type": "text", "text": "<p>第二段：珍玩选猫睛宝串补满暴击率。</p>"},
                    ],
                    ensure_ascii=False,
                ),
            },
            "comments": [
                {"comment": [{"text": "热评补充：三周目霸体更香", "up": 321}]},
                {"text": "已实测确实好用", "up": 88},
            ],
        },
    }
    title, body, comments, author, degraded, msg = _extract_from_link_tree_json(ok_payload)
    assert degraded is None
    assert title == "黑神话二周目实测最强配装"
    assert author == "老玩家"
    assert "混铁棍" in body and "猫睛宝串" in body and "<p>" not in body
    assert len(comments) == 2 and "321" in comments[0]

    # 2. Private/unavailable post surfaces official message
    priv_payload = {
        "status": "failed",
        "msg": "作者已设置为私密内容，不可查看",
        "result": {"failed_msg": "作者已设置为私密内容，不可查看"},
    }
    _, _, _, _, deg2, msg2 = _extract_from_link_tree_json(priv_payload)
    assert deg2 == "heybox_post_unavailable"
    assert "私密内容" in (msg2 or "")

    # 3. Captcha challenge returns explicit captcha code
    cap_payload = {"status": "show_captcha", "result": {}}
    _, _, _, _, deg3, _ = _extract_from_link_tree_json(cap_payload)
    assert deg3 == "heybox_captcha_required"


def test_heybox_image_dedupe_and_url_punctuation_cleanup() -> None:
    from app.parsers.heybox_parser import _extract_from_link_tree_json_with_images
    from app.parsers.registry import extract_first_url

    # Chinese punctuation glued after URL must not be captured
    extracted = extract_first_url("快看这个帖子https://www.xiaoheihe.cn/app/bbs/link/198434097，太实用了！")
    assert extracted == "https://www.xiaoheihe.cn/app/bbs/link/198434097"

    # Real HeyBox structure: HTML block has data-original on imgheybox.max-c.com,
    # followed by duplicate type=img blocks on imgheybox1.max-c.com with imageMogr2 query
    payload = {
        "status": "ok",
        "result": {
            "link": {
                "title": "图文攻略测试",
                "user": {"username": "测试作者"},
                "text": json.dumps(
                    [
                        {
                            "type": "html",
                            "text": (
                                '<p><img data-description="封面图" data-width="1200" data-height="1200" '
                                'data-original="https://imgheybox.max-c.com/web/bbs/2026/12/03/aaa/thumb.png"/></p>'
                                "<p>第一步打开设置面板</p>"
                                '<p><img data-description="设置栏" data-width="1218" data-height="294" '
                                'data-original="https://imgheybox.max-c.com/web/bbs/2026/12/03/bbb/thumb.png"/></p>'
                            ),
                        },
                        {
                            "type": "img",
                            "width": "1200",
                            "height": "1200",
                            "url": "https://imgheybox1.max-c.com/web/bbs/2026/12/03/aaa/thumb.png?imageMogr2/format/jpg",
                        },
                        {
                            "type": "img",
                            "width": "1218",
                            "height": "294",
                            "url": "https://imgheybox1.max-c.com/web/bbs/2026/12/03/bbb/thumb.png?imageMogr2/format/jpg",
                        },
                        {
                            "type": "img",
                            "width": "986",
                            "height": "875",
                            "url": "https://imgheybox1.max-c.com/web/bbs/2026/12/03/ccc/thumb.png?imageMogr2/format/jpg",
                        },
                        {
                            "type": "img",
                            "width": "32",
                            "height": "32",
                            "url": "https://imgheybox1.max-c.com/web/bbs/2026/12/03/tiny/icon.png",
                        },
                    ],
                    ensure_ascii=False,
                ),
            },
            "comments": [],
        },
    }
    title, body, _, _, degraded, _, imgs = _extract_from_link_tree_json_with_images(payload)
    assert degraded is None
    assert title == "图文攻略测试"
    assert len(imgs) == 3  # aaa + bbb (deduped!) + ccc; tiny 32x32 filtered out
    assert imgs[0].caption == "封面图"
    assert imgs[1].caption == "设置栏"
    assert "[配图1: 封面图]" in body
    assert "[配图2: 设置栏]" in body
    assert "[配图3]" in body


@pytest.mark.asyncio
async def test_article_images_download_vision_and_cleanup(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.parsers.media_utils import ArticleImageCandidate, download_and_store_article_images
    from app.services.llm_service import normalize_digest_payload

    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    wide_bar = _make_sample_png(1218, 294)
    tiny_icon = _make_sample_png(48, 48)
    big_pic = _make_sample_png(1800, 1000)

    respx_mock.get("https://img.test/wide.png").mock(
        return_value=httpx.Response(200, content=wide_bar, headers={"content-type": "image/png"})
    )
    respx_mock.get("https://img.test/tiny.png").mock(
        return_value=httpx.Response(200, content=tiny_icon, headers={"content-type": "image/png"})
    )
    respx_mock.get("https://img.test/big.png").mock(
        return_value=httpx.Response(200, content=big_pic, headers={"content-type": "image/png"})
    )

    stored, thumb_rel = await download_and_store_article_images(
        candidates=[
            ArticleImageCandidate(url="https://img.test/tiny.png", caption="图标"),
            ArticleImageCandidate(url="https://img.test/wide.png", caption="设置栏"),
            ArticleImageCandidate(url="https://img.test/big.png", caption="实测图"),
        ],
        item_id="01ARTIMG",
        media_root=tmp_path,
        max_images=6,
    )
    assert len(stored) == 2
    assert thumb_rel is not None and (tmp_path / thumb_rel).exists()
    assert stored[0].caption == "设置栏" and stored[0].width == 1218
    assert stored[1].caption == "实测图" and stored[1].width == 1280  # Compressed to <= 1280px

    # Verify LLMService sends multi-image payload to vision slot and falls back cleanly if rejected
    settings = Settings(access_token="tok", app_secret="sec", data_dir=str(tmp_path), enable_playwright=False)
    app = create_app(custom_settings=settings)
    container = app.state.container
    await container.db.init()
    await container.settings_service.update_llm(
        __import__("app.models.schemas", fromlist=["LlmSettingsUpdate"]).LlmSettingsUpdate(
            text={"api_key": "sk-shared-11112222", "base_url": "https://api.example.com/v1", "model": "deepseek-flash"},
            vision={"base_url": "https://api.example.com/v1", "model": "deepseek-flash"},
            max_article_images=4,
        )
    )
    assert await container.settings_service.get_max_article_images() == 4
    llm_cfg = await container.settings_service.get_llm_config()
    assert llm_cfg["vision"]["api_key"] == "sk-shared-11112222"

    captured_calls: list[tuple[str, object]] = []

    async def fake_chat_complete(
        slot: str, messages, prefer_json: bool = True, temperature: float = 0.2, **kwargs
    ) -> str:
        captured_calls.append((slot, messages[1]["content"]))
        if slot == "vision" and len(captured_calls) == 2:
            raise RuntimeError("unsupported image_url content type")
        return json.dumps(
            {
                "schema_version": 1,
                "title": "图文结合总结",
                "category": "游戏攻略",
                "tags": ["配图"],
                "tldr": "已识别配图内容",
                "blocks": [{"type": "key_points", "title": "要点", "items": ["从配图提取的要点"]}],
                "extracted_todos": [],
                "search_keywords": "配图 设置栏",
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(container.llm_service, "_chat_complete", AsyncMock(side_effect=fake_chat_complete))
    parsed_multi = ParsedContent(
        source_type=SourceType.HEYBOX,
        title="测试帖子",
        content="正文 [配图1] [配图2]",
        images=[img.to_attachment() for img in stored],
    )
    summary, used_fb = await container.llm_service.summarize_item(parsed_multi)
    assert not used_fb
    assert summary.title == "图文结合总结"
    assert captured_calls[0][0] == "vision"
    assert isinstance(captured_calls[0][1], list)
    img_blocks = [p for p in captured_calls[0][1] if isinstance(p, dict) and p.get("type") == "image_url"]
    assert len(img_blocks) == 2

    # Second call triggers vision unsupported error -> automatic fallback to text slot
    summary2, _ = await container.llm_service.summarize_item(parsed_multi)
    assert summary2.title == "图文结合总结"
    assert captured_calls[-1][0] == "text"

    # Digest payload coercion for weak LLM quirks
    norm = normalize_digest_payload(
        {
            "title": "测试周报",
            "overview": "总览",
            "theme_clusters": [{"theme": "游戏", "summary": "汇总", "item_ids": "01SINGLE"}],
            "todo_highlights": [{"title": "待办", "is_completed": None}],
        },
        digest_type="weekly",
    )
    assert norm["theme_clusters"][0]["item_ids"] == ["01SINGLE"]
    assert norm["todo_highlights"][0]["is_completed"] is False


@pytest.mark.asyncio
async def test_web_parser_direct_image_url_routes_to_vision(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.parsers.web_parser import WebParser

    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    raw_png = _make_sample_png(1200, 800)
    img_url = "https://imgheybox1.max-c.com/bbs/2026/12/02/sample.webp"
    respx_mock.get(img_url).mock(
        return_value=httpx.Response(200, content=raw_png, headers={"content-type": "image/webp"})
    )

    parser = WebParser()
    settings = Settings(data_dir=str(tmp_path))
    ctx = ParserContext(settings=settings, media_root=settings.media_path, cookies={})
    parsed = await parser.parse(
        ParseInput(item_id="01DIRECTIMG", source_type=SourceType.WEB, raw_url=img_url, user_note="看下这张图"),
        ctx,
    )
    assert parsed.degraded_reason is None
    assert parsed.source_type == SourceType.IMAGE
    assert parsed.image_base64
    assert parsed.media_path and (settings.media_path / parsed.media_path).exists()
    assert parsed.thumb_path and (settings.media_path / parsed.thumb_path).exists()


@pytest.mark.asyncio
async def test_generalized_local_and_ai_semantic_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.db import extract_search_terms

    # Stopword stripping keeps meaningful search terms intact
    terms = extract_search_terms("帮我找一下之前看过的反重力怎么省钱的帖子")
    assert "重力" in terms and "省钱" in terms
    assert "怎么" not in terms and "帮" not in terms and "我" not in terms

    settings = Settings(access_token="tok", app_secret="sec", data_dir=str(tmp_path), enable_playwright=False)
    app = create_app(custom_settings=settings)
    container = app.state.container

    async def fake_summarize(parsed: ParsedContent, **_kwargs):
        is_ag = "反重力" in parsed.content
        out = SummaryOutput.model_validate(
            {
                "schema_version": 1,
                "title": "反重力双模型缓存省Token技巧" if is_ag else "RTX 5070 Ti 装机实测",
                "category": "AI与技术" if is_ag else "数码硬件",
                "tags": ["Antigravity", "省Token"] if is_ag else ["显卡", "装机"],
                "tldr": "通过双模型搭配与缓存机制显著降低费用" if is_ag else "中高端显卡性价比分析",
                "blocks": [{"type": "key_points", "title": "要点", "items": ["核心结论"]}],
                "extracted_todos": [],
                "search_keywords": "反重力 Antigravity 缓存 省Token 降本" if is_ag else "RTX 5070 显卡 GPU 硬件",
            }
        )
        return out, False

    monkeypatch.setattr(container.llm_service, "summarize_item", AsyncMock(side_effect=fake_summarize))

    headers = {"Authorization": "Bearer tok"}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.post("/api/v1/ingest", headers=headers, json={"raw_text": "反重力双模型省Token技巧"})
            id_ag = r1.json()["item_id"]
            r2 = await client.post("/api/v1/ingest", headers=headers, json={"raw_text": "RTX 5070 显卡装机评测"})
            id_gpu = r2.json()["item_id"]
            await container.queue_worker._queue.join()

            # 1. Local generalized search: prefix match ("anti" -> "Antigravity")
            q_prefix = await client.get("/api/v1/items", headers=headers, params={"q": "anti"})
            assert q_prefix.status_code == 200
            assert [i["id"] for i in q_prefix.json()["items"]] == [id_ag]

            # 2. Local generalized search: stopword + relaxed OR recall ("如何 反重力 不存在的词")
            q_relaxed = await client.get("/api/v1/items", headers=headers, params={"q": "如何 反重力 火星词"})
            assert q_relaxed.status_code == 200
            assert id_ag in [i["id"] for i in q_relaxed.json()["items"]]

            # 3. Updating tags syncs FTS5 immediately
            await client.patch(f"/api/v1/items/{id_gpu}", headers=headers, json={"tags": ["显卡", "性价比神卡"]})
            q_tag = await client.get("/api/v1/items", headers=headers, params={"q": "性价比神卡"})
            assert [i["id"] for i in q_tag.json()["items"]] == [id_gpu]

            # 4. AI Semantic Search endpoint with mocked LLM response
            async def fake_semantic(query: str, candidates, top_k: int = 20):
                return (
                    ["省钱", "省Token", "缓存", "Antigravity"],
                    [{"item_id": id_ag, "score": 96, "reason": "讲解反重力通过缓存省 Token 降本"}],
                )

            monkeypatch.setattr(
                container.llm_service,
                "semantic_search_items",
                AsyncMock(side_effect=fake_semantic),
            )
            sem = await client.get(
                "/api/v1/items/semantic-search",
                headers=headers,
                params={"q": "之前那个谷歌写代码工具怎么省钱"},
            )
            assert sem.status_code == 200
            data = sem.json()
            assert data["used_ai"] is True
            assert "省Token" in data["expanded_terms"]
            assert len(data["hits"]) == 1
            assert data["hits"][0]["item"]["id"] == id_ag
            assert data["hits"][0]["score"] == 96

            # 5. Graceful fallback when LLM fails during semantic search
            monkeypatch.setattr(
                container.llm_service,
                "semantic_search_items",
                AsyncMock(side_effect=RuntimeError("mock timeout")),
            )
            sem_fb = await client.get(
                "/api/v1/items/semantic-search",
                headers=headers,
                params={"q": "显卡"},
            )
            assert sem_fb.status_code == 200
            fb_data = sem_fb.json()
            assert fb_data["used_ai"] is False
            assert fb_data["fallback_note"]
            assert any(h["item"]["id"] == id_gpu for h in fb_data["hits"])


@pytest.mark.asyncio
async def test_bilibili_enhancements_multipart_conclusion_videoshot_and_asr(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.parsers.bilibili_parser import (
        compose_videoshot_sheets,
        extract_page_number,
        parse_bilibili_cookie_input,
        parse_conclusion_result,
    )

    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    # 1. Cookie parser handles both bare SESSDATA and full Cookie header
    assert parse_bilibili_cookie_input("abc123token") == {"SESSDATA": "abc123token"}
    full_ck = parse_bilibili_cookie_input("Cookie: buvid3=xyz; SESSDATA=sess_999; bili_jct=csrf1")
    assert full_ck["SESSDATA"] == "sess_999" and full_ck["buvid3"] == "xyz"
    assert extract_page_number("https://www.bilibili.com/video/BV1xx411c7mD?p=2") == 2

    # 2. Conclusion outline & transcript parser
    summary, outline, transcript = parse_conclusion_result(
        {
            "summary": "讲解接入 Stitch 生成高质量 UI",
            "outline": [
                {
                    "title": "安装配置",
                    "timestamp": 10,
                    "part_outline": [{"timestamp": 35, "content": "绑定 MCP 工具"}],
                }
            ],
            "subtitle": [
                {
                    "part_subtitle": [
                        {"start_timestamp": 5, "content": "大家好今天看 Stitch"},
                        {"start_timestamp": 40, "content": "演示导出 React 代码"},
                    ]
                }
            ],
        }
    )
    assert "Stitch" in summary
    assert "[00:35]" in outline and "MCP" in outline
    assert "[00:05]" in transcript and "[00:40]" in transcript

    # 3. Videoshot sprite sheet slicing skips trailing black tiles and outputs crisp contact sheet
    sprite = Image.new("RGB", (960, 540), (0, 0, 0))
    # Fill 3 non-black tiles (2x2 grid of 480x270), leave 4th tile black
    for idx, color in enumerate([(60, 120, 220), (80, 180, 100), (200, 120, 60)]):
        r, c = divmod(idx, 2)
        tile = Image.new("RGB", (480, 270), color)
        sprite.paste(tile, (c * 480, r * 270))
    sbuf = io.BytesIO()
    sprite.save(sbuf, format="JPEG")
    atts, gallery = compose_videoshot_sheets(
        sheet_bytes_list=[sbuf.getvalue()],
        img_x_len=2,
        img_y_len=2,
        img_x_size=480,
        img_y_size=270,
        timestamps=[10, 60, 120],
        item_id="01SHOT1",
        media_root=tmp_path,
        max_sheets=2,
    )
    assert len(atts) == 1 and len(gallery) == 1
    assert "00:10" in gallery[0]["caption"] and "02:00" in gallery[0]["caption"]
    assert (tmp_path / gallery[0]["path"]).exists()

    # 4. Multi-part (?p=2) + ASR audio fallback when no subtitle & no conclusion
    respx_mock.get("https://api.bilibili.com/x/frontend/finger/spi").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"b_3": "b3"}})
    )
    respx_mock.get("https://api.bilibili.com/x/web-interface/view").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "bvid": "BV1multi12345",
                    "aid": 5001,
                    "cid": 6001,
                    "title": "合集教程",
                    "desc": "系列合集",
                    "duration": 200,
                    "pic": "",
                    "owner": {"name": "教程UP", "mid": 777},
                    "pages": [
                        {"cid": 6001, "part": "第一集", "duration": 100},
                        {"cid": 6002, "part": "进阶实战", "duration": 180},
                    ],
                },
            },
        )
    )
    respx_mock.get("https://api.bilibili.com/x/web-interface/nav").mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"wbi_img": {"img_url": "https://a/img1234567890123456.png", "sub_url": "https://a/sub1234567890123456.png"}}},
        )
    )
    respx_mock.get("https://api.bilibili.com/x/player/v2").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})
    )
    respx_mock.get("https://api.bilibili.com/x/player/wbi/v2").mock(
        return_value=httpx.Response(412, text="blocked")
    )
    respx_mock.get("https://api.bilibili.com/x/web-interface/view/conclusion/get").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"model_result": {}}})
    )
    respx_mock.get("https://api.bilibili.com/x/player/wbi/playurl").mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"dash": {"audio": [{"bandwidth": 64000, "baseUrl": "https://audio.test/p2.m4a"}]}}},
        )
    )
    respx_mock.get("https://audio.test/p2.m4a").mock(
        return_value=httpx.Response(200, content=b"fake-m4a-audio-bytes")
    )
    respx_mock.post("https://asr.test/v1/audio/transcriptions").mock(
        return_value=httpx.Response(
            200,
            json={"segments": [{"start": 12.0, "text": "这里是ASR转写的P2核心实战内容"}]},
        )
    )
    respx_mock.get("https://api.bilibili.com/x/v2/reply/wbi/main").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"replies": []}})
    )
    respx_mock.get("https://api.bilibili.com/x/tag/archive/tags").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": []})
    )
    respx_mock.get("https://api.bilibili.com/x/player/videoshot").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"image": []}})
    )

    parser = BilibiliParser()
    settings = Settings(data_dir=str(tmp_path))
    ctx = ParserContext(
        settings=settings,
        media_root=settings.media_path,
        cookies={"bilibili_sessdata": "demo"},
        asr_config={"api_key": "sk-asr-demo", "base_url": "https://asr.test/v1", "model": "SenseVoiceSmall"},
    )
    parsed = await parser.parse(
        ParseInput(item_id="01BILIP2", source_type=SourceType.BILIBILI, raw_url="https://www.bilibili.com/video/BV1multi12345?p=2"),
        ctx,
    )
    assert parsed.degraded_reason is None
    assert parsed.meta["cid"] == 6002
    assert parsed.meta["page"] == 2
    assert "进阶实战" in parsed.title
    assert parsed.meta["subtitle_source"] == "asr_audio"
    assert "[00:12]" in parsed.content and "ASR转写" in parsed.content


@pytest.mark.asyncio
async def test_wecom_kf_direct_forward_sync_and_message_types(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.connectors.wecom_kf import kf_message_to_payload

    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    # 1. MiniProgram Bilibili / HeyBox deep-link recovery + merged_msg flattening + origin filter
    assert kf_message_to_payload({"origin": 4, "msgtype": "event"}) is None
    assert kf_message_to_payload({"origin": 5, "msgtype": "text", "text": {"content": "客服回复"}}) is None

    mp_bili = kf_message_to_payload(
        {
            "msgid": "m_mp_1",
            "origin": 3,
            "msgtype": "miniprogram",
            "open_kfid": "wk_test",
            "external_userid": "wm_user1",
            "miniprogram": {
                "title": "Antigravity接入Stitch实战",
                "appid": "wx7564fd5313d24844",
                "pagepath": "pages/video/video?bvid=BV1cX1CzdEvz",
            },
        }
    )
    assert mp_bili is not None and mp_bili.raw_url == "https://www.bilibili.com/video/BV1cX1CzdEvz"

    mp_hb = kf_message_to_payload(
        {
            "msgid": "m_mp_2",
            "origin": 3,
            "msgtype": "miniprogram",
            "open_kfid": "wk_test",
            "external_userid": "wm_user1",
            "miniprogram": {
                "title": "小黑盒热帖分享",
                "appid": "wx_hb",
                "pagepath": "pages/link/detail?link_id=198434097",
            },
        }
    )
    assert mp_hb is not None and mp_hb.raw_url == "https://www.xiaoheihe.cn/app/bbs/link/198434097"

    merged = kf_message_to_payload(
        {
            "msgid": "m_merge_1",
            "origin": 3,
            "msgtype": "merged_msg",
            "open_kfid": "wk_test",
            "external_userid": "wm_user1",
            "merged_msg": {
                "title": "硬件交流群聊天记录",
                "item": [
                    {
                        "sender_name": "老王",
                        "msg_content": json.dumps({"msgtype": "text", "text": {"content": "这周末去买 5070 Ti"}}),
                    },
                    {
                        "sender_name": "小李",
                        "msg_content": json.dumps(
                            {"msgtype": "link", "link": {"title": "价格对比", "url": "https://example.com/gpu"}}
                        ),
                    },
                ],
            },
        }
    )
    assert merged is not None
    assert merged.source_type == SourceType.TEXT
    assert "老王：这周末去买 5070 Ti" in (merged.raw_text or "")
    assert "https://example.com/gpu" in (merged.raw_text or "")

    # 2. Full webhook GET verification + POST kf_msg_or_event -> kf/sync_msg -> media/get -> cursor persistence
    aes_key = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"
    settings = Settings(
        access_token="tok",
        app_secret="sec",
        data_dir=str(tmp_path),
        enable_playwright=False,
        wecom_corp_id="ww_kf_corp",
        wecom_agent_secret="agent_sec",
        wecom_token="kf_tok",
        wecom_encoding_aes_key=aes_key,
    )
    app = create_app(custom_settings=settings)
    container = app.state.container

    async def fake_summarize(parsed: ParsedContent, **_kwargs):
        out = SummaryOutput.model_validate(
            {
                "schema_version": 1,
                "title": f"KF总结：{parsed.title}",
                "category": "灵感备忘",
                "tags": ["微信直转"],
                "tldr": "已从微信客服直转入库",
                "blocks": [{"type": "key_points", "title": "要点", "items": ["通过微信客服直接转发"]}],
                "extracted_todos": [],
                "search_keywords": "微信客服 转发",
            }
        )
        return out, False

    monkeypatch.setattr(container.llm_service, "summarize_item", AsyncMock(side_effect=fake_summarize))

    respx_mock.get("https://qyapi.weixin.qq.com/cgi-bin/gettoken").mock(
        return_value=httpx.Response(200, json={"errcode": 0, "access_token": "kf_access_tok", "expires_in": 7200})
    )
    respx_mock.post("https://qyapi.weixin.qq.com/cgi-bin/kf/sync_msg").mock(
        return_value=httpx.Response(
            200,
            json={
                "errcode": 0,
                "errmsg": "ok",
                "next_cursor": "cursor_v2",
                "has_more": 0,
                "msg_list": [
                    {
                        "msgid": "kf_msg_001",
                        "open_kfid": "wk_demo",
                        "external_userid": "wm_owner",
                        "origin": 3,
                        "msgtype": "image",
                        "image": {"media_id": "kf_img_123"},
                    },
                    {
                        "msgid": "kf_msg_002",
                        "open_kfid": "wk_demo",
                        "external_userid": "wm_owner",
                        "origin": 3,
                        "msgtype": "text",
                        "text": {"content": "直接转发过来的测试文字"},
                    },
                ],
            },
        )
    )
    respx_mock.get("https://qyapi.weixin.qq.com/cgi-bin/media/get").mock(
        return_value=httpx.Response(200, content=_make_sample_png(800, 600), headers={"content-type": "image/png"})
    )

    headers = {"Authorization": "Bearer tok"}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            crypt = container.connectors.wecom_kf.crypt

            # GET callback URL verification
            enc_echo, sig_echo = crypt.encrypt_message("kf_echo_ok", "1700000001", "n_echo")
            verify_resp = await client.get(
                "/webhooks/wecom-kf",
                params={"msg_signature": sig_echo, "timestamp": "1700000001", "nonce": "n_echo", "echostr": enc_echo},
            )
            assert verify_resp.status_code == 200
            assert verify_resp.text == "kf_echo_ok"

            # POST kf_msg_or_event triggers silent sync_msg
            evt_xml = (
                "<xml><ToUserName><![CDATA[ww_kf_corp]]></ToUserName>"
                "<CreateTime>1700000002</CreateTime>"
                "<MsgType><![CDATA[event]]></MsgType>"
                "<Event><![CDATA[kf_msg_or_event]]></Event>"
                "<Token><![CDATA[ENC_TOKEN_10MIN]]></Token>"
                "<OpenKfId><![CDATA[wk_demo]]></OpenKfId></xml>"
            )
            enc_evt, sig_evt = crypt.encrypt_message(evt_xml, "1700000002", "n_evt")
            post_resp = await client.post(
                "/webhooks/wecom-kf",
                params={"msg_signature": sig_evt, "timestamp": "1700000002", "nonce": "n_evt"},
                content=f"<xml><Encrypt><![CDATA[{enc_evt}]]></Encrypt></xml>",
            )
            assert post_resp.status_code == 200 and post_resp.text == ""

            # Wait for background KF sync task & queue worker
            import asyncio

            for _ in range(20):
                if (await container.settings_service.get_kf_cursors()).get("wk_demo") == "cursor_v2":
                    break
                await asyncio.sleep(0.05)
            await container.queue_worker._queue.join()

            assert (await container.settings_service.get_kf_cursors()).get("wk_demo") == "cursor_v2"
            items_resp = await client.get("/api/v1/items", headers=headers)
            items = items_resp.json()["items"]
            assert len(items) == 2
            assert {i["source_type"] for i in items} == {"image", "text"}

            # Duplicate sync must deduplicate cleanly
            sync_again = await client.post("/api/v1/settings/wecom-kf/sync", headers=headers, params={"open_kfid": "wk_demo"})
            assert sync_again.status_code == 200
            assert sync_again.json()["ok"] is True
            assert sync_again.json()["ingested"] == 0


@pytest.mark.asyncio
async def test_item_followup_ai_chat_multiturn_and_vision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(access_token="tok", app_secret="sec", data_dir=str(tmp_path), enable_playwright=False)
    app = create_app(custom_settings=settings)
    container = app.state.container

    async def fake_summarize(parsed: ParsedContent, **_kwargs):
        out = SummaryOutput.model_validate(
            {
                "schema_version": 1,
                "title": "AI编程省Token技巧",
                "category": "AI与技术",
                "tags": ["缓存", "省Token"],
                "tldr": "合理切分上下文可大幅省Token",
                "blocks": [{"type": "key_points", "title": "要点", "items": ["开启提示词缓存"]}],
                "extracted_todos": [],
                "search_keywords": "缓存 Token",
            }
        )
        return out, False

    captured_chat_calls: list[tuple[str, list[dict]]] = []

    async def fake_chat_complete(
        slot: str, messages, prefer_json: bool = True, temperature: float = 0.2, **kwargs
    ) -> str:
        captured_chat_calls.append((slot, messages))
        last_q = messages[-1]["content"]
        return f"收到追问（{slot}）：针对「{last_q}」，原文提到了 4 个关键步骤。"

    monkeypatch.setattr(container.llm_service, "summarize_item", AsyncMock(side_effect=fake_summarize))
    monkeypatch.setattr(container.llm_service, "_chat_complete", AsyncMock(side_effect=fake_chat_complete))

    headers = {"Authorization": "Bearer tok"}
    async with app.router.lifespan_context(app):
        await container.settings_service.update_llm(
            __import__("app.models.schemas", fromlist=["LlmSettingsUpdate"]).LlmSettingsUpdate(
                text={"api_key": "sk-chat-1234", "base_url": "https://api.example.com/v1", "model": "deepseek-flash"},
                vision={"base_url": "https://api.example.com/v1", "model": "deepseek-flash"},
            )
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Text item multi-turn follow-up
            r = await client.post("/api/v1/ingest", headers=headers, json={"raw_text": "详细原文：第1步开缓存，第2步压上下文"})
            item_id = r.json()["item_id"]
            await container.queue_worker._queue.join()

            c1 = await client.post(f"/api/v1/items/{item_id}/chat", headers=headers, json={"message": "第一步怎么做？"})
            assert c1.status_code == 200
            d1 = c1.json()
            assert d1["used_vision"] is False
            assert "第一步怎么做" in d1["assistant_message"]["content"]
            # Full original content must be in context anchor message
            assert "第1步开缓存" in captured_chat_calls[-1][1][1]["content"]

            # Turn 2 includes Turn 1 history
            c2 = await client.post(f"/api/v1/items/{item_id}/chat", headers=headers, json={"message": "第二步呢？"})
            assert c2.status_code == 200
            turn2_msgs = captured_chat_calls[-1][1]
            assert any(m["role"] == "user" and m["content"] == "第一步怎么做？" for m in turn2_msgs)
            assert any(m["role"] == "assistant" and "第一步怎么做" in m["content"] for m in turn2_msgs)

            # Detail & GET /chat return all 4 persisted messages
            detail = (await client.get(f"/api/v1/items/{item_id}", headers=headers)).json()
            assert len(detail["chat_messages"]) == 4

            # Clear chat wipes history
            del_r = await client.delete(f"/api/v1/items/{item_id}/chat", headers=headers)
            assert del_r.status_code == 204
            hist_after = (await client.get(f"/api/v1/items/{item_id}/chat", headers=headers)).json()
            assert hist_after == []

            # 2. Screenshot item auto-attaches image for multimodal vision follow-up
            up = await client.post(
                "/api/v1/ingest/media",
                headers=headers,
                data={"user_note": "参数截图"},
                files={"file": ("shot.png", _make_sample_png(600, 400), "image/png")},
            )
            img_id = up.json()["item_id"]
            await container.queue_worker._queue.join()

            ci = await client.post(f"/api/v1/items/{img_id}/chat", headers=headers, json={"message": "图里写着什么？"})
            assert ci.status_code == 200
            assert ci.json()["used_vision"] is True
            assert captured_chat_calls[-1][0] == "vision"
            assert isinstance(captured_chat_calls[-1][1][1]["content"], list)


@pytest.mark.asyncio
async def test_v2_github_document_and_wechat_mp_parsers(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docx import Document as DocxDocument

    from app.connectors.wecom_kf import kf_message_to_payload
    from app.parsers.document_parser import DocumentParser, is_document_filename
    from app.parsers.github_parser import GitHubParser, parse_github_url
    from app.parsers.web_parser import WebParser

    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    # HTTP is mocked below. Keep DNS deterministic on corporate and hosted CI networks
    # while exercising the same URL and resolved-address checks as the production parser.
    import asyncio
    import socket
    from app.core import net_guard

    async def fixture_dns(host, port, **kwargs):
        assert host in {"api.github.com", "github.com", "raw.githubusercontent.com",
                        "mp.weixin.qq.com", "mmbiz.qpic.cn"}
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(net_guard, "_public_host_dns_cache", {})
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fixture_dns)

    # 1. GitHub URL + Repo + Raw README + Release + Issue parsing
    assert parse_github_url("https://github.com/openai/openai-python") == {
        "owner": "openai",
        "repo": "openai-python",
        "kind": "repo",
        "number": "",
        "tag": "",
    }
    assert parse_github_url("https://github.com/explore") is None

    respx_mock.get("https://api.github.com/repos/demo-org/echobox").mock(
        return_value=httpx.Response(
            200,
            json={
                "description": "Self-hosted AI personal inbox",
                "stargazers_count": 1234,
                "language": "Python",
                "license": {"spdx_id": "MIT"},
                "topics": ["ai", "self-hosted"],
                "default_branch": "main",
            },
        )
    )
    respx_mock.get("https://raw.githubusercontent.com/demo-org/echobox/main/README.md").mock(
        return_value=httpx.Response(
            200,
            text="# EchoBox\n\nRun with `docker compose up -d` to launch your private AI knowledge base.",
        )
    )
    respx_mock.get("https://api.github.com/repos/demo-org/echobox/releases/latest").mock(
        return_value=httpx.Response(200, json={"tag_name": "v2.0.0", "body": "Added global KB chat and PDF parsing."})
    )
    respx_mock.get("https://api.github.com/repos/demo-org/echobox/issues/42").mock(
        return_value=httpx.Response(200, json={"title": "Support DOCX", "body": "Please parse uploaded docx files."})
    )

    settings = Settings(data_dir=str(tmp_path), enable_playwright=False)
    ctx = ParserContext(settings=settings, media_root=settings.media_path, cookies={})
    gh_parser = GitHubParser()
    assert gh_parser.can_handle("https://github.com/demo-org/echobox")
    gh_parsed = await gh_parser.parse(
        ParseInput(
            item_id="01GH01",
            source_type=SourceType.GITHUB,
            raw_url="https://github.com/demo-org/echobox/issues/42",
        ),
        ctx,
    )
    assert gh_parsed.degraded_reason is None
    assert "1,234" in gh_parsed.content
    assert "docker compose up -d" in gh_parsed.content
    assert "v2.0.0" in gh_parsed.content
    assert "Support DOCX" in gh_parsed.title

    # 2. DocumentParser (.docx + .md + WeCom KF file routing without filename)
    assert is_document_filename("report.pdf") is True
    assert is_document_filename("notes.docx") is True
    assert is_document_filename("photo.png") is False

    doc = DocxDocument()
    doc.add_paragraph("EchoBox V2 文档解析测试：支持 Word 表格和段落提取。")
    tbl = doc.add_table(rows=1, cols=2)
    tbl.rows[0].cells[0].text = "模型"
    tbl.rows[0].cells[1].text = "DeepSeek-V4.1-Flash"
    docx_buf = io.BytesIO()
    doc.save(docx_buf)
    docx_bytes = docx_buf.getvalue()

    doc_parser = DocumentParser()
    doc_parsed = await doc_parser.parse(
        ParseInput(
            item_id="01DOC01",
            source_type=SourceType.DOCUMENT,
            media_bytes=docx_bytes,
            extra_meta={"filename": "架构方案.docx"},
        ),
        ctx,
    )
    assert doc_parsed.degraded_reason is None
    assert "Word 表格和段落提取" in doc_parsed.content
    assert "DeepSeek-V4.1-Flash" in doc_parsed.content
    assert doc_parsed.media_path and (settings.media_path / doc_parsed.media_path).exists()

    # WeCom KF file message without filename falls back to Content-Disposition / magic bytes
    kf_file = kf_message_to_payload(
        {
            "msgid": "m_file_1",
            "origin": 3,
            "msgtype": "file",
            "open_kfid": "wk_test",
            "external_userid": "wm_u1",
            "file": {"media_id": "mid_docx_1"},
        }
    )
    assert kf_file is not None and kf_file.source_type == SourceType.DOCUMENT

    # 3. WeChat Official Account (mp.weixin.qq.com) parser extraction + data-src images
    wx_img_url = "https://mmbiz.qpic.cn/mmbiz_png/demo/640"
    respx_mock.get("https://mp.weixin.qq.com/s/demoArticle123").mock(
        return_value=httpx.Response(
            200,
            text=(
                "<html><head><title>fallback</title></head><body>"
                '<h1 id="activity-name">深度评测：自建 AI 知识库实战</h1>'
                '<a id="js_name">极客工具观察</a>'
                '<div id="js_content">'
                "<p>第一部分：使用单台云服务器即可零成本部署全套个人情报库，支持 B站字幕与文档解析。</p>"
                f'<p><img data-src="{wx_img_url}" alt="架构图" /></p>'
                "<p>第二部分：开启跨收藏知识库问答后，可以直接汇总多篇文章得出统一结论。</p>"
                "</div></body></html>"
            ),
            headers={"content-type": "text/html; charset=utf-8"},
        )
    )
    respx_mock.get(wx_img_url).mock(
        return_value=httpx.Response(200, content=_make_sample_png(800, 500), headers={"content-type": "image/png"})
    )

    web_parser = WebParser()
    wx_parsed = await web_parser.parse(
        ParseInput(item_id="01WX01", source_type=SourceType.WEB, raw_url="https://mp.weixin.qq.com/s/demoArticle123"),
        ctx,
    )
    assert wx_parsed.degraded_reason is None
    assert "深度评测：自建 AI 知识库实战" in wx_parsed.title
    assert wx_parsed.meta.get("is_wechat_mp") is True
    assert wx_parsed.meta.get("author") == "极客工具观察"
    assert "跨收藏知识库问答" in wx_parsed.content
    assert len(wx_parsed.images) == 1


@pytest.mark.asyncio
async def test_v2_kb_chat_related_items_collections_usage_backup_push_and_pwa(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import zipfile

    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    aes_key = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"
    settings = Settings(
        access_token="tok-v2",
        app_secret="sec-v2",
        data_dir=str(tmp_path),
        enable_playwright=False,
        wecom_corp_id="ww_v2_corp",
        wecom_agent_id="1000002",
        wecom_agent_secret="sec_v2_agent",
        wecom_token="tok_wc",
        wecom_encoding_aes_key=aes_key,
    )
    app = create_app(custom_settings=settings)
    container = app.state.container

    async def fake_summarize(parsed: ParsedContent, **_kwargs):
        is_doc = parsed.source_type == SourceType.DOCUMENT
        out = SummaryOutput.model_validate(
            {
                "schema_version": 1,
                "title": f"文档总结：{parsed.title}" if is_doc else f"攻略：{parsed.title}",
                "category": "AI与技术",
                "tags": ["Antigravity", "省Token"],
                "tldr": f"省流：{parsed.title}",
                "blocks": [{"type": "key_points", "title": "要点", "items": ["开启缓存可省 70% Token"]}],
                "extracted_todos": [],
                "search_keywords": "Antigravity 反重力 省Token 缓存 攻略",
            }
        )
        return out, False

    async def fake_digest(digest_type, period_label, items_payload, open_todos_payload):
        return DigestBlocks(
            schema_version=1,
            digest_type=digest_type,
            title=f"日报 {period_label}",
            overview="今日共收录 2 条反重力省 Token 精华。",
            top_picks=[DigestTopPick(item_id=items_payload[0]["item_id"], title=items_payload[0]["title"], reason="精华")],
            theme_clusters=[],
            todo_highlights=[],
        )

    async def fake_chat_complete(
        slot: str, messages, prefer_json: bool = True, temperature: float = 0.2, **kwargs
    ) -> str:
        # Simulate usage recording when testing KB chat
        await container.usage_service.record(
            operation=kwargs.get("operation", "kb_chat"),
            slot=slot,
            model="DeepSeek-V4.1-Flash",
            prompt_tokens=1200,
            completion_tokens=300,
            total_tokens=1500,
        )
        return "综合你的收藏 [1] 与 [2]，核心省 Token 方法是开启提示词缓存并拆分上下文。"

    monkeypatch.setattr(container.llm_service, "summarize_item", AsyncMock(side_effect=fake_summarize))
    monkeypatch.setattr(container.llm_service, "generate_digest_blocks", AsyncMock(side_effect=fake_digest))
    monkeypatch.setattr(container.llm_service, "_chat_complete", AsyncMock(side_effect=fake_chat_complete))

    respx_mock.get("https://qyapi.weixin.qq.com/cgi-bin/gettoken").mock(
        return_value=httpx.Response(200, json={"errcode": 0, "access_token": "wc_tok_ok", "expires_in": 7200})
    )
    send_route = respx_mock.post("https://qyapi.weixin.qq.com/cgi-bin/message/send").mock(
        return_value=httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})
    )

    headers = {"Authorization": "Bearer tok-v2"}
    async with app.router.lifespan_context(app):
        await container.settings_service.update_llm(
            __import__("app.models.schemas", fromlist=["LlmSettingsUpdate"]).LlmSettingsUpdate(
                text={"api_key": "sk-v2-test", "base_url": "https://api.example.com/v1", "model": "DeepSeek-V4.1-Flash"},
            )
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. PWA manifest & SVG icon
            mf = await client.get("/manifest.json")
            assert mf.status_code == 200 and mf.json()["short_name"] == "EchoBox"
            ic = await client.get("/icon.svg")
            assert ic.status_code == 200 and "<svg" in ic.text

            # 2. Ingest a text item + a Markdown document via /ingest/media (auto-routed to document)
            r1 = await client.post("/api/v1/ingest", headers=headers, json={"raw_text": "反重力 Antigravity 省Token 缓存技巧第一篇"})
            id1 = r1.json()["item_id"]

            r2 = await client.post(
                "/api/v1/ingest/media",
                headers=headers,
                data={"user_note": "反重力缓存补充文档"},
                files={"file": ("antigravity_guide.md", "# 反重力省Token\n开启缓存并合理压缩上下文。".encode("utf-8"), "text/markdown")},
            )
            assert r2.status_code == 202
            id2 = r2.json()["item_id"]
            await container.queue_worker._queue.join()

            # 3. Verify document type + zero-cost related_items cross-link
            d2 = (await client.get(f"/api/v1/items/{id2}", headers=headers)).json()
            assert d2["source_type"] == "document"
            assert any(rel["id"] == id1 for rel in d2["related_items"])

            # 4. Collections CRUD, filtering & Obsidian Markdown ZIP export
            col_r = await client.post(
                "/api/v1/collections",
                headers=headers,
                json={"name": "AI 省钱专题", "icon": "🧠", "description": "反重力与大模型降本合集"},
            )
            assert col_r.status_code == 201
            col_id = col_r.json()["id"]

            add_r = await client.post(f"/api/v1/collections/{col_id}/items/{id1}", headers=headers)
            assert add_r.status_code == 204
            add_r2 = await client.post(f"/api/v1/collections/{col_id}/items/{id2}", headers=headers)
            assert add_r2.status_code == 204

            filtered = (await client.get("/api/v1/items", headers=headers, params={"collection_id": col_id})).json()
            assert {i["id"] for i in filtered["items"]} == {id1, id2}

            zip_resp = await client.get(f"/api/v1/collections/{col_id}/export", params={"token": "tok-v2"})
            assert zip_resp.status_code == 401  # credentials may not travel in URLs
            zip_resp = await client.get(f"/api/v1/collections/{col_id}/export", headers=headers)
            assert zip_resp.status_code == 200
            with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
                names = zf.namelist()
                assert "README.md" in names
                top_level_mds = [n for n in names if "/" not in n and n.endswith(".md") and n != "README.md"]
                assert len(top_level_mds) == 2
                assert any(n.startswith("assets/") for n in names)

            # 5. Global Knowledge Base RAG Q&A (cross-item + persistence + clear)
            kb_r = await client.post(
                "/api/v1/kb/chat",
                headers=headers,
                json={"message": "反重力怎么省Token？", "collection_id": col_id},
            )
            assert kb_r.status_code == 200
            kb_data = kb_r.json()
            assert "提示词缓存" in kb_data["assistant_message"]["content"]
            assert len(kb_data["assistant_message"]["cited_items"]) >= 1

            kb_hist = (await client.get("/api/v1/kb/chat", headers=headers)).json()
            assert len(kb_hist) == 2

            assert (await client.delete("/api/v1/kb/chat", headers=headers)).status_code == 204
            assert (await client.get("/api/v1/kb/chat", headers=headers)).json() == []

            # 6. Token Usage ledger reflects recorded call
            usage = (await client.get("/api/v1/settings/usage", headers=headers)).json()
            assert usage["today"]["total_tokens"] >= 1500
            assert usage["all_time"]["calls"] >= 1
            assert "kb_chat" in usage["by_operation"]

            # 7. SQLite hot backup + list + download
            bk_create = await client.post("/api/v1/settings/backup", headers=headers)
            assert bk_create.status_code == 200
            bk_name = bk_create.json()["filename"]
            bk_list = (await client.get("/api/v1/settings/backups", headers=headers)).json()
            assert any(b["filename"] == bk_name for b in bk_list)
            bk_dl = await client.get(f"/api/v1/settings/backups/{bk_name}", params={"token": "tok-v2"})
            assert bk_dl.status_code == 401  # credentials may not travel in URLs
            bk_dl = await client.get(f"/api/v1/settings/backups/{bk_name}", headers=headers)
            assert bk_dl.status_code == 200 and bk_dl.content.startswith(b"SQLite format 3")

            # 8. WeCom Digest Push + Test Push
            daily = (await client.post("/api/v1/digests/generate", headers=headers, json={"digest_type": "daily"})).json()
            push_r = await client.post(f"/api/v1/digests/{daily['id']}/push-wecom", headers=headers)
            assert push_r.status_code == 200 and push_r.json()["ok"] is True

            test_push = await client.post("/api/v1/settings/wecom/test-push", headers=headers)
            assert test_push.status_code == 200 and test_push.json()["ok"] is True
            assert send_route.call_count == 2



# ==================== Audit Regression Tests (P0 / P1 / P2 Fixes) ====================


@pytest.mark.asyncio
async def test_audit_p0_security_media_cookie_and_ssrf(tmp_path: Path) -> None:
    from app.core.net_guard import UnsafeUrlError, host_matches_domain, validate_public_url

    # 1. SSRF URL guard & strict hostname matching
    for blocked in (
        "http://127.0.0.1:8000/health",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/admin",
        "http://192.168.1.1/",
        "file:///etc/passwd",
        "javascript:alert(1)",
    ):
        with pytest.raises(UnsafeUrlError):
            await validate_public_url(blocked)
    assert await validate_public_url("https://example.com/path?a=1") == "https://example.com/path?a=1"

    assert host_matches_domain("https://www.bilibili.com/video/BV1xx", "bilibili.com", "b23.tv") is True
    assert host_matches_domain("https://b23.tv/abc123", "bilibili.com", "b23.tv") is True
    assert host_matches_domain("https://example.com/?q=bilibili.com", "bilibili.com", "b23.tv") is False
    assert host_matches_domain("https://evil-bilibili.com/video/BV1xx", "bilibili.com", "b23.tv") is False

    # 2. HttpOnly session cookie auth + safe /api/v1/media serving (HTML forced attachment, null byte 404)
    settings = Settings(access_token="sec-tok-99", app_secret="sec-secret-99", data_dir=str(tmp_path), enable_playwright=False)
    app = create_app(custom_settings=settings)
    headers = {"Authorization": "Bearer sec-tok-99"}

    async with app.router.lifespan_context(app):
        # Write both a safe PNG and a potentially malicious HTML file under media_root
        (settings.media_path / "2026-12").mkdir(parents=True, exist_ok=True)
        (settings.media_path / "2026-12" / "evil.html").write_text("<script>alert(1)</script>", encoding="utf-8")
        (settings.media_path / "2026-12" / "pic.png").write_bytes(_make_sample_png(64, 64))

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Unauthenticated media access fails
            assert (await client.get("/api/v1/media/2026-12/pic.png")).status_code == 401

            # Issue HttpOnly media session cookie
            sess = await client.post("/api/v1/settings/session", headers=headers)
            assert sess.status_code == 200
            set_cookie = sess.headers.get("set-cookie", "").lower()
            assert "echobox_session=" in set_cookie
            assert "httponly" in set_cookie

            # Safe PNG serves inline via cookie (no ?token= needed!)
            pic_r = await client.get("/api/v1/media/2026-12/pic.png")
            assert pic_r.status_code == 200
            assert pic_r.headers.get("x-content-type-options") == "nosniff"
            assert "sandbox" in (pic_r.headers.get("content-security-policy") or "")

            # HTML document MUST be forced to octet-stream + attachment + sandbox (prevents stored XSS)
            html_r = await client.get("/api/v1/media/2026-12/evil.html")
            assert html_r.status_code == 200
            assert "application/octet-stream" in (html_r.headers.get("content-type") or "")
            assert "attachment" in (html_r.headers.get("content-disposition") or "").lower()
            assert html_r.headers.get("x-content-type-options") == "nosniff"
            assert "sandbox" in (html_r.headers.get("content-security-policy") or "")

            # Null byte in path returns 404 (not 500)
            nb_r = await client.get("/api/v1/media/2026-12/pic%00.png")
            assert nb_r.status_code == 404

            # Logout clears HttpOnly cookie
            lo_r = await client.post("/api/v1/settings/logout")
            assert lo_r.status_code == 200
            assert (await client.get("/api/v1/media/2026-12/pic.png")).status_code == 401


@pytest.mark.asyncio
async def test_audit_p0_document_image_handoff_and_doc_chat_no_jpeg_mislabel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.parsers.document_parser import DocumentParser

    settings = Settings(access_token="tok-doc", app_secret="sec-doc", data_dir=str(tmp_path), enable_playwright=False)
    ctx = ParserContext(settings=settings, media_root=settings.media_path, cookies={})
    doc_parser = DocumentParser()

    # 1. WeCom KF file message containing raw PNG bytes without filename -> handed off to ImageParser!
    png_bytes = _make_sample_png(320, 200)
    handed = await doc_parser.parse(
        ParseInput(item_id="01HANDOFF1", source_type=SourceType.DOCUMENT, media_bytes=png_bytes, extra_meta={}),
        ctx,
    )
    assert handed.source_type == SourceType.IMAGE
    assert handed.degraded_reason is None
    assert handed.media_path and (settings.media_path / handed.media_path).exists()
    assert handed.thumb_path and (settings.media_path / handed.thumb_path).exists()
    assert handed.image_base64 and handed.image_mime == "image/webp"

    # 2. Unsupported binary blob does NOT decode via latin-1 mojibake
    bin_blob = b"\x89BIN\x00\x01\x02\x03\x04\x05\xff\xfe\x00\x00randombinary" * 20
    bad = await doc_parser.parse(
        ParseInput(
            item_id="01BIN01",
            source_type=SourceType.DOCUMENT,
            media_bytes=bin_blob,
            extra_meta={"filename": "archive.bin"},
        ),
        ctx,
    )
    assert bad.degraded_reason == "document_unsupported_binary"

    # 3. Item chat on a DOCUMENT with visual hint ("图") MUST NOT attach document bytes as image/jpeg!
    app = create_app(custom_settings=settings)
    container = app.state.container
    captured_calls: list[tuple[str, list]] = []

    async def fake_summarize(parsed: ParsedContent, **_kwargs):
        return SummaryOutput.model_validate(
            {
                "schema_version": 1,
                "title": parsed.title or "文档",
                "category": "文档",
                "tags": ["测试"],
                "tldr": "测试文档摘要",
                "blocks": [{"type": "key_points", "title": "要点", "items": ["要点1"]}],
                "extracted_todos": [],
                "search_keywords": "文档 测试",
            }
        ), False

    async def fake_chat_complete(slot: str, messages, prefer_json: bool = True, temperature: float = 0.2, **kwargs) -> str:
        captured_calls.append((slot, messages))
        return "这是纯文本回答"

    monkeypatch.setattr(container.llm_service, "summarize_item", AsyncMock(side_effect=fake_summarize))
    monkeypatch.setattr(container.llm_service, "_chat_complete", AsyncMock(side_effect=fake_chat_complete))

    headers = {"Authorization": "Bearer tok-doc"}
    async with app.router.lifespan_context(app):
        await container.settings_service.update_llm(
            __import__("app.models.schemas", fromlist=["LlmSettingsUpdate"]).LlmSettingsUpdate(
                text={"api_key": "sk-doc", "base_url": "https://api.example.com/v1", "model": "deepseek-flash"},
                vision={"api_key": "sk-doc", "base_url": "https://api.example.com/v1", "model": "deepseek-flash"},
            )
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            up = await client.post(
                "/api/v1/ingest/media",
                headers=headers,
                files={"file": ("spec.md", b"# Spec\nRevenue table shows 42% growth.", "text/markdown")},
            )
            assert up.status_code == 202
            doc_id = up.json()["item_id"]
            await container.queue_worker._queue.join()

            chat_r = await client.post(
                f"/api/v1/items/{doc_id}/chat",
                headers=headers,
                json={"message": "帮我看看图和表格里写了什么？", "include_images": True},
            )
            assert chat_r.status_code == 200
            assert chat_r.json()["used_vision"] is False
            assert captured_calls[-1][0] == "text"
            assert isinstance(captured_calls[-1][1][1]["content"], str)


@pytest.mark.asyncio
async def test_audit_p0_llm_json_fences_coercion_crypto_and_settings_vision_isolation(tmp_path: Path) -> None:
    import hashlib
    import base64
    from cryptography.fernet import Fernet

    from app.core.crypto import CryptoManager
    from app.core.db import Database
    from app.models.schemas import LlmSettingsUpdate
    from app.services.llm_service import (
        _extract_json_object,
        normalize_digest_payload,
        normalize_summary_payload,
    )
    from app.services.settings_service import SettingsService

    # 1. Valid JSON containing inner markdown code fences is NOT truncated
    raw_json = json.dumps(
        {
            "schema_version": 1,
            "title": "Python 技巧",
            "category": "技术",
            "tags": ["python"],
            "tldr": "示例",
            "blocks": [
                {
                    "type": "markdown_fallback",
                    "title": "代码",
                    "markdown": "运行命令：\n```python\nprint('ok')\n```",
                }
            ],
            "extracted_todos": [],
            "search_keywords": ["python", "技巧"],
        },
        ensure_ascii=False,
    )
    extracted = _extract_json_object(raw_json)
    assert extracted is not None
    assert "print('ok')" in extracted["blocks"][0]["markdown"]

    # 2. Numeric entities.value and list search_keywords are cleanly coerced & pass strict Pydantic validation
    summary = SummaryOutput.model_validate(
        normalize_summary_payload(
            {
                "title": "Repo",
                "category": "AI",
                "tags": ["github"],
                "tldr": "Fast tool",
                "blocks": [
                    {"type": "entities", "title": "指标", "items": [{"label": "Stars", "value": 12500}]},
                ],
                "search_keywords": ["repo", "github"],
            }
        )
    )
    assert summary.blocks[0].items[0].value == "12500"
    assert summary.search_keywords == "repo github"

    # 3. Digest payload strips hallucinated item_ids outside valid_item_ids
    digest = DigestBlocks.model_validate(
        normalize_digest_payload(
            {
                "title": "日报",
                "overview": "总览",
                "top_picks": [
                    {"item_id": "VALID_1", "title": "真条目", "reason": "重要"},
                    {"item_id": "HALLUCINATED_999", "title": "假条目", "reason": "幻觉"},
                ],
                "theme_clusters": [
                    {"theme": "主题", "summary": "汇总", "item_ids": ["VALID_1", "FAKE_2"]},
                ],
                "todo_highlights": [],
            },
            digest_type="daily",
            valid_item_ids={"VALID_1"},
        )
    )
    assert len(digest.top_picks) == 1 and digest.top_picks[0].item_id == "VALID_1"
    assert digest.theme_clusters[0].item_ids == ["VALID_1"]

    # 4a. Updating ONLY text (vision omitted) keeps vision unbound so it inherits text's base_url (never api.openai.com!)
    settings = Settings(app_secret="secret-iso", data_dir=str(tmp_path), enable_playwright=False)
    db = Database(settings.db_path)
    await db.init()
    svc = SettingsService(db=db, settings=settings, crypto=CryptoManager(settings.app_secret))
    await svc.update_llm(
        LlmSettingsUpdate(
            text={"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "api_key": "sk-ds-only"},
        )
    )
    cfg = await svc.get_llm_config()
    assert cfg["text"]["api_key"] == "sk-ds-only"
    assert cfg["vision"]["base_url"] == "https://api.deepseek.com/v1"

    # 4b. When vision explicitly points to a different provider (OpenAI), updating text key MUST NOT copy key to OpenAI!
    await svc.update_llm(
        LlmSettingsUpdate(
            text={"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "api_key": "sk-ds-new"},
            vision={"base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
        )
    )
    cfg2 = await svc.get_llm_config()
    assert cfg2["text"]["api_key"] == "sk-ds-new"
    assert cfg2["vision"]["base_url"] == "https://api.openai.com/v1"
    assert cfg2["vision"]["api_key"] == ""

    # 5. CryptoManager v2 PBKDF2 encryption + legacy v1 decryption compatibility
    box = CryptoManager("my-app-secret")
    ct_v2 = box.encrypt("sk-new-secret")
    assert ct_v2.startswith("v2:")
    assert box.decrypt(ct_v2) == "sk-new-secret"
    legacy_fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"my-app-secret").digest()))
    ct_v1 = legacy_fernet.encrypt(b"sk-legacy-secret").decode("ascii")
    assert box.decrypt(ct_v1) == "sk-legacy-secret"


@pytest.mark.asyncio
async def test_audit_p1_kb_latest_order_fts_underscore_routing_and_manual_todos(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.connectors.wecom_kf import WeComKfConnector
    from app.parsers.registry import ParserRegistry

    # 1. ParserRegistry honors explicit SourceType.TEXT even when text contains Bilibili URL (merged_msg safety)
    reg = ParserRegistry()
    resolved = reg.resolve(
        url="https://www.bilibili.com/video/BV1xx411c7mD",
        explicit_source_type=SourceType.TEXT,
    )
    assert resolved.source_type == SourceType.TEXT

    # 2. WeComKfConnector allowlist fails CLOSED when external_userid is missing/empty
    settings_kf = Settings(
        data_dir=str(tmp_path),
        enable_playwright=False,
        wecom_corp_id="ww_test",
        wecom_kf_secret="kf_sec",
        wecom_kf_allowed_external_userids="wm_owner_1",
    )
    kf = WeComKfConnector(settings_kf)
    assert kf.allowed_external_userids == {"wm_owner_1"}

    # 3. End-to-end: FTS5 snake_case search, escaped LIKE & symbol-only query, KB latest-N order, manual todo preservation
    settings = Settings(access_token="tok-p1", app_secret="sec-p1", data_dir=str(tmp_path), enable_playwright=False)
    app = create_app(custom_settings=settings)
    container = app.state.container

    async def fake_summarize(parsed: ParsedContent, **_kwargs):
        is_wecom = "wecom_kf" in (parsed.content or "")
        return SummaryOutput.model_validate(
            {
                "schema_version": 1,
                "title": parsed.title or "测试条",
                "category": "技术" if is_wecom else "生活",
                "tags": ["wecom_kf"] if is_wecom else ["菜谱"],
                "tldr": parsed.content[:60],
                "blocks": [{"type": "key_points", "title": "要点", "items": ["检查 wecom_kf_sync 状态" if is_wecom else "红烧肉做法"]}],
                "extracted_todos": [{"title": "AI自动待办", "due_hint": None}] if is_wecom else [],
                "search_keywords": "wecom_kf_sync 调试" if is_wecom else "周末 做饭 菜谱",
            }
        ), False

    monkeypatch.setattr(container.llm_service, "summarize_item", AsyncMock(side_effect=fake_summarize))

    headers = {"Authorization": "Bearer tok-p1"}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Ingest item with snake_case identifier + literal '%' (verifying escaped LIKE)
            r1 = await client.post("/api/v1/ingest", headers=headers, json={"raw_text": "排查 wecom_kf_sync 同步问题，节省 50% 费用"})
            item_id = r1.json()["item_id"]
            r2 = await client.post("/api/v1/ingest", headers=headers, json={"raw_text": "普通的周末做饭菜谱分享"})
            _other_id = r2.json()["item_id"]
            await container.queue_worker._queue.join()

            # FTS5 snake_case query finds item 1
            s_snake = (await client.get("/api/v1/items", headers=headers, params={"q": "wecom_kf_sync"})).json()
            assert [i["id"] for i in s_snake["items"]] == [item_id]

            # Symbol-only query returns 0 items (does NOT return whole database!)
            s_sym = (await client.get("/api/v1/items", headers=headers, params={"q": "!!!"})).json()
            assert s_sym["total"] == 0 and s_sym["items"] == []

            # Escaped '%' LIKE query only matches items actually containing literal '%'
            s_pct = (await client.get("/api/v1/items", headers=headers, params={"q": "%"})).json()
            assert [i["id"] for i in s_pct["items"]] == [item_id]

            # Add a manual uncompleted todo linked to item_id, then retry item -> manual todo MUST survive!
            mt = await client.post(
                "/api/v1/todos",
                headers=headers,
                json={"title": "用户手动加的重要待办", "item_id": item_id},
            )
            assert mt.status_code == 201
            retry_r = await client.post(f"/api/v1/items/{item_id}/retry", headers=headers, json={"reparse": False})
            assert retry_r.status_code == 202
            await container.queue_worker._queue.join()
            detail = (await client.get(f"/api/v1/items/{item_id}", headers=headers)).json()
            todo_titles = [t["title"] for t in detail["todos"]]
            assert "用户手动加的重要待办" in todo_titles

            # KB chat history > 60 messages (40 turns = 80 rows) returns LATEST 60 messages in chronological order
            async with container.db.connect() as conn:
                for i in range(1, 41):
                    ts = f"2026-12-05T10:{i:02d}:00+00:00"
                    await conn.execute(
                        "INSERT INTO kb_chats (id, role, content, cited_item_ids_json, created_at) VALUES (?, 'user', ?, '[]', ?)",
                        (f"kb_u_{i:02d}", f"问题 #{i}", ts),
                    )
                    await conn.execute(
                        "INSERT INTO kb_chats (id, role, content, cited_item_ids_json, created_at) VALUES (?, 'assistant', ?, '[]', ?)",
                        (f"kb_a_{i:02d}", f"回答 #{i}", f"2026-12-05T10:{i:02d}:30+00:00"),
                    )
                await conn.commit()

            latest_60 = (await client.get("/api/v1/kb/chat", headers=headers)).json()
            assert len(latest_60) == 60
            assert latest_60[0]["content"] == "问题 #11"
            assert latest_60[-1]["content"] == "回答 #40"


# ==================== EchoBox V3 Feature Tests ====================


def test_v3_url_normalization_and_platform_routing() -> None:
    from app.core.url_norm import normalize_url
    from app.parsers.registry import ParserRegistry

    # Tracking params stripped across Bilibili, Xiaohongshu, YouTube, X, Zhihu, generic web
    assert normalize_url(
        "https://www.bilibili.com/video/BV1xx411c7mD/?vd_source=abc&spm_id_from=333.1007"
    ) == "https://www.bilibili.com/video/BV1xx411c7mD"
    assert normalize_url(
        "https://www.bilibili.com/video/BV1xx411c7mD/?p=2&vd_source=abc"
    ) == "https://www.bilibili.com/video/BV1xx411c7mD?p=2"
    assert normalize_url(
        "https://youtu.be/dQw4w9WgXcQ?si=track123&t=42"
    ) == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert normalize_url(
        "https://twitter.com/OpenAI/status/1899999999999999999?s=20&t=xyz"
    ) == "https://x.com/openai/status/1899999999999999999"
    assert normalize_url(
        "https://www.xiaohongshu.com/explore/6750a1b2c3d4e5f6a7b8c9d0?xsec_token=tok1&xhsshare=CopyLink"
    ) == "https://www.xiaohongshu.com/explore/6750a1b2c3d4e5f6a7b8c9d0"
    assert normalize_url(
        "https://example.com/post/42/?utm_source=weibo&utm_medium=social&id=7#section1"
    ) == "https://example.com/post/42?id=7"

    reg = ParserRegistry()
    assert reg.detect_source_type("https://www.xiaohongshu.com/explore/6750a1b2c3d4e5f6a7b8c9d0") == SourceType.XIAOHONGSHU
    assert reg.detect_source_type("https://xhslink.com/a/abc123") == SourceType.XIAOHONGSHU
    assert reg.detect_source_type("https://www.zhihu.com/question/12345/answer/67890") == SourceType.ZHIHU
    assert reg.detect_source_type("https://zhuanlan.zhihu.com/p/99887766") == SourceType.ZHIHU
    assert reg.detect_source_type("https://youtu.be/dQw4w9WgXcQ") == SourceType.YOUTUBE
    assert reg.detect_source_type("https://x.com/elonmusk/status/1234567890") == SourceType.X
    assert reg.detect_source_type(None, explicit_source_type=SourceType.VOICE) == SourceType.VOICE


@pytest.mark.asyncio
async def test_v3_parsers_xhs_zhihu_youtube_x_voice_and_snapshots(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.parsers.voice_parser import VoiceParser
    from app.parsers.x_parser import XParser
    from app.parsers.xiaohongshu_parser import XiaohongshuParser
    from app.parsers.youtube_parser import YouTubeParser
    from app.parsers.zhihu_parser import ZhihuParser

    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    settings = Settings(data_dir=str(tmp_path), enable_playwright=False)
    sample_img = _make_sample_png(800, 600)

    # 1. Xiaohongshu parser (INITIAL_STATE with JS undefined + gallery + offline snapshot)
    xhs_url = "https://www.xiaohongshu.com/explore/6750a1b2c3d4e5f6a7b8c9d0"
    xhs_img = "https://sns-webpic-qc.xhscdn.com/note_pic1.jpg"
    xhs_html = f"""
    <html><head><title>测试 - 小红书</title></head><body>
    <script>window.__INITIAL_STATE__={{"note":{{"noteDetailMap":{{"6750a1b2c3d4e5f6a7b8c9d0":{{"note":{{"title":"装机避坑清单","desc":"主板和电源千万别省钱！","extra":undefined,"user":{{"nickname":"硬件课代表"}},"tagList":[{{"name":"装机"}},{{"name":"避坑"}}],"imageList":[{{"urlDefault":"{xhs_img}","width":800,"height":600}}]}},"comments":{{"list":[{{"content":"电源认准金牌全模组","likeCount":52}}]}}}}}}}}}}</script>
    </body></html>
    """
    respx_mock.get(xhs_url).mock(return_value=httpx.Response(200, text=xhs_html))
    respx_mock.get(xhs_img).mock(return_value=httpx.Response(200, content=sample_img, headers={"content-type": "image/jpeg"}))

    ctx = ParserContext(settings=settings, media_root=settings.media_path, cookies={})
    xhs_res = await XiaohongshuParser().parse(
        ParseInput(item_id="01XHS01", source_type=SourceType.XIAOHONGSHU, raw_url=xhs_url),
        ctx,
    )
    assert xhs_res.degraded_reason is None
    assert xhs_res.title == "装机避坑清单"
    assert "电源认准金牌全模组" in xhs_res.content
    assert len(xhs_res.images) == 1
    assert xhs_res.meta.get("snapshot_path") and (settings.media_path / xhs_res.meta["snapshot_path"]).exists()

    # 2. Zhihu parser (API v4 answer + inline image + snapshot)
    zh_url = "https://www.zhihu.com/question/10001/answer/20002"
    zh_img = "https://picx.zhimg.com/v2-demo.png"
    respx_mock.get("https://www.zhihu.com/api/v4/answers/20002").mock(
        return_value=httpx.Response(
            200,
            json={
                "question": {"title": "如何低成本自建个人知识库？"},
                "author": {"name": "架构师老张"},
                "voteup_count": 1280,
                "content": f"<p>使用 SQLite FTS5 加中文分词即可轻松承载十万级收藏。</p><img data-original='{zh_img}' alt='架构示意图'/>",
            },
        )
    )
    respx_mock.get(zh_img).mock(return_value=httpx.Response(200, content=sample_img, headers={"content-type": "image/png"}))
    zh_res = await ZhihuParser().parse(
        ParseInput(item_id="01ZH01", source_type=SourceType.ZHIHU, raw_url=zh_url),
        ctx,
    )
    assert zh_res.degraded_reason is None
    assert "自建个人知识库" in zh_res.title
    assert zh_res.meta["voteups"] == 1280
    assert len(zh_res.images) == 1
    assert zh_res.meta.get("snapshot_path") and (settings.media_path / zh_res.meta["snapshot_path"]).exists()

    # 3. YouTube parser (ytInitialPlayerResponse + timedtext XML captions)
    yt_id = "dQw4w9WgXcQ"
    yt_player_json = json.dumps(
        {
            "videoDetails": {
                "title": "Deep Dive into Local AI Agents",
                "author": "TechLab",
                "shortDescription": "Building privacy-first self-hosted AI workflows.",
                "lengthSeconds": "420",
                "keywords": ["AI", "Agent"],
            },
            "captions": {
                "playerCaptionsTracklistRenderer": {
                    "captionTracks": [
                        {"languageCode": "en", "baseUrl": "https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ&lang=en"}
                    ]
                }
            },
        }
    )
    respx_mock.get(f"https://www.youtube.com/watch?v={yt_id}").mock(
        return_value=httpx.Response(200, text=f"<html><script>var ytInitialPlayerResponse = {yt_player_json};</script></html>")
    )
    respx_mock.get("https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ&lang=en").mock(
        return_value=httpx.Response(
            200,
            text='<transcript><text start="5.0" dur="4">Welcome to local AI agents.</text><text start="40.0" dur="5">Here is the SQLite architecture.</text></transcript>',
        )
    )
    respx_mock.get(f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg").mock(
        return_value=httpx.Response(200, content=sample_img, headers={"content-type": "image/jpeg"})
    )
    yt_res = await YouTubeParser().parse(
        ParseInput(item_id="01YT01", source_type=SourceType.YOUTUBE, raw_url=f"https://youtu.be/{yt_id}"),
        ctx,
    )
    assert yt_res.degraded_reason is None
    assert yt_res.meta["youtube_id"] == yt_id
    assert "[00:05]" in yt_res.content and "[00:40]" in yt_res.content
    assert yt_res.thumb_path and (settings.media_path / yt_res.thumb_path).exists()

    # 4. X (Twitter) parser via FxTwitter API + photos + quote
    x_img = "https://pbs.twimg.com/media/demo_chart.jpg"
    respx_mock.get("https://api.fxtwitter.com/karpathy/status/1888888888").mock(
        return_value=httpx.Response(
            200,
            json={
                "tweet": {
                    "text": "LLM context engineering is the new art of software.",
                    "author": {"name": "Andrej Karpathy", "screen_name": "karpathy"},
                    "likes": 9500,
                    "retweets": 1800,
                    "media": {"photos": [{"url": x_img, "altText": "diagram", "width": 800, "height": 600}]},
                    "quote": {"text": "Keep prompts crisp.", "author": {"screen_name": "demo_q"}},
                }
            },
        )
    )
    respx_mock.get(x_img).mock(return_value=httpx.Response(200, content=sample_img, headers={"content-type": "image/jpeg"}))
    x_res = await XParser().parse(
        ParseInput(item_id="01X01", source_type=SourceType.X, raw_url="https://x.com/karpathy/status/1888888888?s=20"),
        ctx,
    )
    assert x_res.degraded_reason is None
    assert "context engineering" in x_res.content
    assert "Keep prompts crisp" in x_res.content
    assert len(x_res.images) == 1

    # 5. Voice memo parser with configured ASR
    respx_mock.post("https://asr.v3.test/v1/audio/transcriptions").mock(
        return_value=httpx.Response(200, json={"text": "明天下午三点记得买固态硬盘并测试EchoBox语音速记"})
    )
    voice_ctx = ParserContext(
        settings=settings,
        media_root=settings.media_path,
        cookies={},
        asr_config={"api_key": "sk-asr-v3", "base_url": "https://asr.v3.test/v1", "model": "FunAudioLLM/SenseVoiceSmall"},
    )
    v_res = await VoiceParser().parse(
        ParseInput(
            item_id="01VOICE1",
            source_type=SourceType.VOICE,
            media_bytes=b"\x00\x00\x00\x18ftypM4A fake-audio",
            extra_meta={"filename": "memo.m4a", "duration_sec": 6.5},
        ),
        voice_ctx,
    )
    assert v_res.degraded_reason is None
    assert "买固态硬盘" in v_res.content
    assert v_res.media_path and (settings.media_path / v_res.media_path).exists()


@pytest.mark.asyncio
async def test_v3_end_to_end_dedupe_edit_facets_review_snapshot_voice_and_ota(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    settings = Settings(access_token="tok-v3", app_secret="sec-v3", data_dir=str(tmp_path), enable_playwright=False)
    app = create_app(custom_settings=settings)
    container = app.state.container

    async def fake_summarize(parsed: ParsedContent, **_kwargs):
        return SummaryOutput.model_validate(
            {
                "schema_version": 1,
                "title": parsed.title or "V3情报",
                "category": "AI与技术" if parsed.source_type != SourceType.VOICE else "灵感备忘",
                "tags": ["V3", parsed.source_type],
                "tldr": f"省流：{parsed.title}",
                "blocks": [{"type": "key_points", "title": "要点", "items": ["核心结论"]}],
                "extracted_todos": [{"title": "测试语音提炼待办", "due_hint": "明天", "priority": "high"}]
                if parsed.source_type == SourceType.VOICE
                else [],
                "search_keywords": f"V3 {parsed.title}",
            }
        ), False

    monkeypatch.setattr(container.llm_service, "summarize_item", AsyncMock(side_effect=fake_summarize))
    respx_mock.get(url__startswith="https://example.com/v3-guide").mock(
        return_value=httpx.Response(
            200,
            text=(
                "<html><head><title>V3 离线快照测试文章</title></head><body><article>"
                "<p>这是一篇用于验证离线原文快照与 URL 规范化去重的完整正文内容，确保即便原网页被删除或出现 404 错误，"
                "用户依然可以在 EchoBox 详情页离线回看完整正文和全部本地缓存配图。</p>"
                "</article></body></html>"
            ),
            headers={"content-type": "text/html; charset=utf-8"},
        )
    )
    respx_mock.post("https://asr.v3.test/v1/audio/transcriptions").mock(
        return_value=httpx.Response(200, json={"text": "下周一提交项目周报并备份数据库"})
    )

    headers = {"Authorization": "Bearer tok-v3"}
    async with app.router.lifespan_context(app):
        await container.settings_service.update_llm(
            __import__("app.models.schemas", fromlist=["LlmSettingsUpdate"]).LlmSettingsUpdate(
                asr={"api_key": "sk-asr-v3", "base_url": "https://asr.v3.test/v1", "model": "SenseVoiceSmall"},
            )
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. URL normalization + deduplication + append_note_on_duplicate
            r1 = await client.post(
                "/api/v1/ingest",
                headers=headers,
                json={"raw_url": "https://example.com/v3-guide?utm_source=x&vd_source=123", "user_note": "首条备注"},
            )
            assert r1.status_code == 202 and r1.json()["deduplicated"] is False
            item1 = r1.json()["item_id"]
            await container.queue_worker._queue.join()

            r_dup = await client.post(
                "/api/v1/ingest",
                headers=headers,
                json={"raw_url": "https://example.com/v3-guide?spm_id_from=999", "user_note": "二次追加备注"},
            )
            assert r_dup.status_code == 202
            assert r_dup.json()["deduplicated"] is True
            assert r_dup.json()["item_id"] == item1
            assert r_dup.json()["note_appended"] is False

            r_append = await client.post(
                "/api/v1/ingest",
                headers=headers,
                json={
                    "raw_url": "https://example.com/v3-guide?utm_campaign=abc",
                    "user_note": "二次追加备注",
                    "append_note_on_duplicate": True,
                },
            )
            assert r_append.json()["deduplicated"] is True
            assert r_append.json()["note_appended"] is True

            # 2. Offline snapshot endpoint returns saved body even without hitting original URL again
            snap = await client.get(f"/api/v1/items/{item1}/snapshot", headers=headers)
            assert snap.status_code == 200
            assert "离线原文快照" in snap.json()["body_text"]

            # 3. Inline detail editing (title, tags, category, remind_at) + Tag filter + Facets
            patch_r = await client.patch(
                f"/api/v1/items/{item1}",
                headers=headers,
                json={
                    "parsed_title": "手动修订的V3标题",
                    "tags": ["精读", "架构"],
                    "category": "知识工程",
                    "remind_at": "2020-01-01T00:00:00Z",
                },
            )
            assert patch_r.status_code == 200
            assert patch_r.json()["parsed_title"] == "手动修订的V3标题"
            assert patch_r.json()["tags"] == ["精读", "架构"]
            assert patch_r.json()["remind_at"] == "2020-01-01T00:00:00Z"

            tag_list = (await client.get("/api/v1/items", headers=headers, params={"tag": "精读"})).json()
            assert [i["id"] for i in tag_list["items"]] == [item1]

            facets = (await client.get("/api/v1/items/facets", headers=headers)).json()
            assert any(t["name"] == "精读" for t in facets["tags"])
            assert any(c["name"] == "知识工程" for c in facets["categories"])

            # 4. Anti-dust review + due reminders + mark reviewed + Android event poll
            rev = (await client.get("/api/v1/items/review", headers=headers)).json()
            assert any(i["id"] == item1 for i in rev["due_reminders"])

            ev = (await client.get("/api/v1/events/poll", headers=headers)).json()
            assert any(e["kind"] == "reminder_due" and e["id"] == item1 for e in ev["events"])

            mark_r = await client.post(f"/api/v1/items/{item1}/reviewed", headers=headers, json={"clear_reminder": True})
            assert mark_r.status_code == 200
            assert mark_r.json()["remind_at"] is None
            assert mark_r.json()["last_reviewed_at"] is not None

            # 5. Voice memo upload endpoint + audio playback media header + extracted todo
            v_up = await client.post(
                "/api/v1/ingest/voice",
                headers=headers,
                data={"user_note": "通勤灵感", "duration_sec": "8.2"},
                files={"file": ("commute.m4a", b"fake-m4a-data", "audio/mp4")},
            )
            assert v_up.status_code == 202
            v_id = v_up.json()["item_id"]
            await container.queue_worker._queue.join()
            v_det = (await client.get(f"/api/v1/items/{v_id}", headers=headers)).json()
            assert v_det["source_type"] == "voice"
            assert "提交项目周报" in v_det["parsed_content"]
            assert len(v_det["todos"]) >= 1
            audio_resp = await client.get(f"/api/v1/media/{v_det['media_path']}", headers=headers)
            assert audio_resp.status_code == 200
            assert "audio/" in (audio_resp.headers.get("content-type") or "")

            # 6. Self-hosted OTA release upload, version check & APK download
            v0 = (await client.get("/api/v1/app/version", headers=headers, params={"current_version_code": 1})).json()
            assert v0["has_release"] is False

            fake_apk = b"PK\x03\x04fake-android-apk-payload-for-test"
            pub = await client.post(
                "/api/v1/app/release",
                headers=headers,
                data={"version_code": "2", "version_name": "3.0.1", "changelog": "新增语音速记与小组件"},
                files={"file": ("echobox-v3.0.1.apk", fake_apk, "application/vnd.android.package-archive")},
            )
            assert pub.status_code == 201
            assert pub.json()["version_code"] == 2

            v_check = (await client.get("/api/v1/app/version", headers=headers, params={"current_version_code": 1})).json()
            assert v_check["has_release"] is True and v_check["has_update"] is True
            assert v_check["download_url"] == "/api/v1/app/apk/echobox-v3.0.1.apk"
            named_apk = await client.get(v_check["download_url"], headers=headers)
            assert named_apk.content == fake_apk

            apk_dl = await client.get("/api/v1/app/apk/latest", headers=headers)
            assert apk_dl.status_code == 200
            assert apk_dl.content == fake_apk
            assert "android.package-archive" in (apk_dl.headers.get("content-type") or "")

            # 7. Xiaohongshu & Zhihu encrypted cookies update & masked snapshot
            ck_up = await client.put(
                "/api/v1/settings/cookies",
                headers=headers,
                json={"xiaohongshu_cookie": "a1=xhs_secret_1234", "zhihu_cookie": "z_c0=zhihu_secret_5678"},
            )
            assert ck_up.status_code == 200
            assert ck_up.json()["cookies"]["xiaohongshu_configured"] is True
            assert ck_up.json()["cookies"]["zhihu_configured"] is True


def _make_zip_bytes(entries: dict[str, bytes | str]) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_wechat_chat_export_zip_unpack_and_ingest_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.url_norm import normalize_url
    from app.parsers.wechat_zip_utils import is_zip_archive, unpack_wechat_chat_zip

    # 1. Unit checks: real Android WeChat share ZIP format for HeyBox / Bilibili / multi-link / image / chat log
    hb_zip = _make_zip_bytes(
        {
            "聊天记录.txt": (
                "·[链接] 必须避免的10大变丑习惯 "
                "https://api.xiaoheihe.cn/v3/bbs/app/api/web/share?h_camp=link&link_id=177c72179e9c&new_post_share_style_v2=1"
            )
        }
    )
    assert is_zip_archive("聊天记录_20261205_165256.zip", "application/zip", hb_zip) is True
    unpacked_hb = unpack_wechat_chat_zip(hb_zip, "聊天记录_20261205_165256.zip")
    assert unpacked_hb.is_chat_export is True
    assert unpacked_hb.mode == "urls"
    assert len(unpacked_hb.urls) == 1
    assert unpacked_hb.urls[0].title == "必须避免的10大变丑习惯"
    assert "link_id=177c72179e9c" in unpacked_hb.urls[0].url

    # Ensure DOCX (PK\x03\x04) is NOT mistakenly classified as a generic ZIP archive
    fake_docx = _make_zip_bytes({"word/document.xml": "<w:document/>"})
    assert is_zip_archive("report.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", fake_docx) is False
    assert is_zip_archive("upload", "application/octet-stream", fake_docx) is False

    # URL normalization strips `is_share` on HeyBox collection URL
    assert (
        normalize_url("https://web.xiaoheihe.cn/bbs/content_collection/collection_detail?is_share=1&obj_id=6a093ecb8587d2c4b7c5da32")
        == "https://web.xiaoheihe.cn/bbs/content_collection/collection_detail?obj_id=6a093ecb8587d2c4b7c5da32"
    )

    # 2. End-to-end `/api/v1/ingest/media` routing tests
    settings = Settings(access_token="tok-wxzip", app_secret="sec-wxzip", data_dir=str(tmp_path), enable_playwright=False)
    app = create_app(custom_settings=settings)
    container = app.state.container

    async def fake_parse_passthrough(data, ctx):
        return ParsedContent(
            source_type=data.source_type,
            title=str((data.extra_meta or {}).get("card_title") or data.raw_text or "parsed")[:40],
            content=f"url={data.raw_url or ''}\ntext={data.raw_text or ''}",
            meta={},
        )

    for p in container.parser_registry._parsers:
        if p.source_type in (SourceType.HEYBOX, SourceType.BILIBILI):
            monkeypatch.setattr(p, "parse", AsyncMock(side_effect=fake_parse_passthrough))

    async def fake_summarize(parsed: ParsedContent, **_kwargs):
        return (
            SummaryOutput.model_validate(
                {
                    "schema_version": 1,
                    "title": parsed.title or "测试摘要",
                    "category": "资讯收藏",
                    "tags": ["微信解包"],
                    "tldr": "已解包微信分享内容",
                    "blocks": [{"type": "key_points", "title": "要点", "items": ["自动路由至平台解析器"]}],
                    "extracted_todos": [],
                    "search_keywords": "小黑盒 B站 微信",
                }
            ),
            False,
        )

    monkeypatch.setattr(container.llm_service, "summarize_item", AsyncMock(side_effect=fake_summarize))

    headers = {"Authorization": "Bearer tok-wxzip"}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 2a. HeyBox link wrapped in WeChat `聊天记录_*.zip` routes to HEYBOX (NOT IMAGE!)
            r_hb = await client.post(
                "/api/v1/ingest/media",
                headers=headers,
                data={"connector": "android_share", "user_note": "晚上看"},
                files={"file": ("聊天记录_20261205_165256.zip", hb_zip, "application/zip")},
            )
            assert r_hb.status_code == 202
            assert r_hb.json()["source_type"] == "heybox"
            hb_id = r_hb.json()["item_id"]
            await container.queue_worker._queue.join()
            hb_det = (await client.get(f"/api/v1/items/{hb_id}", headers=headers)).json()
            assert hb_det["source_type"] == "heybox"
            assert hb_det["canonical_url"] == "https://www.xiaoheihe.cn/app/bbs/link/177c72179e9c"
            assert hb_det["user_note"] == "晚上看"

            # 2b. Multi-link WeChat zip (Bilibili + HeyBox collection) ingests both items
            multi_zip = _make_zip_bytes(
                {
                    "聊天记录.txt": (
                        "·[链接] DeepSeek V4.1 传闻 https://b23.tv/kgjF3F5?share_source=weixin\n"
                        "·[链接] 小黑盒合集：变帅教程 https://web.xiaoheihe.cn/bbs/content_collection/collection_detail?is_share=1&obj_id=abc123"
                    )
                }
            )
            r_multi = await client.post(
                "/api/v1/ingest/media",
                headers=headers,
                files={"file": ("聊天记录_20261205_170000.zip", multi_zip, "application/zip")},
            )
            assert r_multi.status_code == 202
            assert r_multi.json()["source_type"] == "bilibili"
            await container.queue_worker._queue.join()
            all_items = (await client.get("/api/v1/items", headers=headers)).json()["items"]
            assert any(i["canonical_url"] == "https://b23.tv/kgjF3F5" for i in all_items)
            assert any("obj_id=abc123" in (i["canonical_url"] or "") for i in all_items)

            # 2c. Image inside WeChat chat export zip unpacks cleanly to IMAGE
            img_zip = _make_zip_bytes({"聊天记录.txt": "·[图片]", "photo_01.png": _make_sample_png(120, 90)})
            r_img = await client.post(
                "/api/v1/ingest/media",
                headers=headers,
                files={"file": ("聊天记录_20261205_170100.zip", img_zip, "application/zip")},
            )
            assert r_img.status_code == 202
            assert r_img.json()["source_type"] == "image"

            # 2d. Multi-turn chat conversation inside WeChat zip routes to TEXT
            chat_zip = _make_zip_bytes(
                {
                    "聊天记录.txt": (
                        "老王 2026-12-05 10:00:\n"
                        "周末装机方案我觉得 9800X3D 配 5070Ti 最稳。\n"
                        "小李 2026-12-05 10:02:\n"
                        "电源选 850W 金牌全模组，散热双塔风冷就够压，主板选 B650M 重炮手。\n"
                        "老王 2026-12-05 10:05:\n"
                        "内存拿 6000 C30 32G 套条，固态来一块 2TB PCIe 4.0，预算刚好压在 1.3 万以内。\n"
                        "小李 2026-12-05 10:08:\n"
                        "好，今晚把京东购物车清单整理好发你确认！"
                    )
                }
            )
            r_chat = await client.post(
                "/api/v1/ingest/media",
                headers=headers,
                files={"file": ("聊天记录_20261205_170200.zip", chat_zip, "application/zip")},
            )
            assert r_chat.status_code == 202
            assert r_chat.json()["source_type"] == "text"

            # 2e. Non-chat generic zip routes to DOCUMENT (NEVER IMAGE!)
            generic_zip = _make_zip_bytes({"bin/data.bin": b"\x00\x01\x02\x03binary"})
            r_gen = await client.post(
                "/api/v1/ingest/media",
                headers=headers,
                files={"file": ("archive.zip", generic_zip, "application/zip")},
            )
            assert r_gen.status_code == 202
            assert r_gen.json()["source_type"] == "document"
            await container.queue_worker._queue.join()


def test_heybox_vue_noscript_and_collection_extraction() -> None:
    from app.parsers.heybox_parser import _extract_from_collection_json, _parse_heybox_html

    vue_shell_html = (
        "<!doctype html><html><head><title></title></head><body>"
        "<noscript><strong>We're sorry but page doesn't work properly without JavaScript enabled. "
        "Please enable it to continue.</strong></noscript><div id='app'></div></body></html>"
    )
    _, body, _, hit_captcha = _parse_heybox_html(vue_shell_html)
    assert body == ""
    assert hit_captcha is False

    title, col_body, author, imgs = _extract_from_collection_json(
        {
            "status": "ok",
            "result": {
                "title": "男生零基础变帅教程",
                "count": 2,
                "image_url": "https://imgheybox.max-c.com/bbs/cover.png",
                "heybox_info": {"username": "阿七的变帅笔记"},
            },
        },
        {
            "status": "ok",
            "result": {
                "articles": [
                    {
                        "title": "必须避免的10大变丑习惯",
                        "linkid": "177c72179e9c",
                        "description": "10个容易忽视的坏习惯",
                        "topics": [{"name": "盒友杂谈"}],
                    },
                    {
                        "title": "零基础健身指南",
                        "linkid": "177c72179e9d",
                        "description": "",
                        "topics": [],
                    },
                ]
            },
        },
    )
    assert title == "小黑盒合集：男生零基础变帅教程"
    assert author == "阿七的变帅笔记"
    assert "必须避免的10大变丑习惯" in col_body
    assert "https://www.xiaoheihe.cn/app/bbs/link/177c72179e9c" in col_body
    assert "零基础健身指南" in col_body
    assert len(imgs) == 1


@pytest.mark.asyncio
async def test_v31_two_stage_quality_audit_isolation_override_and_backfill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.models.schemas import DigestBlocks, QualityAuditOutput
    from app.services.llm_service import parse_quality_audit_output

    # 1. Unit checks: JSON coercion & personal-memo anti-false-positive guard
    memo_res = parse_quality_audit_output(
        json.dumps(
            {
                "quality_level": "spam",
                "signal_score": 1,
                "verdict_reason": "简短水帖无干货",
                "red_flags": ["标题党注水", "软广带货"],
                "ad_promo_likelihood": "confirmed",
            }
        ),
        is_personal_memo=True,
    )
    assert memo_res.quality_level == "normal"
    assert memo_res.signal_score >= 3
    assert memo_res.red_flags == []
    assert memo_res.ad_promo_likelihood == "none"

    # Personal memo WITH genuine dangerous command still gets flagged as caution
    memo_danger = parse_quality_audit_output(
        json.dumps(
            {
                "quality_level": "dangerous",
                "signal_score": 1,
                "verdict_reason": "包含破坏性删库命令",
                "red_flags": ["危险命令"],
                "safety_warning": "切勿直接执行 rm -rf /",
            }
        ),
        is_personal_memo=True,
    )
    assert memo_danger.quality_level == "caution"
    assert "rm -rf" in memo_danger.safety_warning

    # 2. End-to-end 2-stage pipeline + downstream anti-pollution + override + backfill + batch archive
    settings = Settings(access_token="tok-v31", app_secret="sec-v31", data_dir=str(tmp_path), enable_playwright=False)
    app = create_app(custom_settings=settings)
    container = app.state.container

    async def fake_summarize(parsed: ParsedContent, **_kwargs):
        txt = parsed.content or ""
        if "偏方" in txt:
            title = "喝醋三天根治高血压偏方"
            todos = [{"title": "今晚停降压药改喝陈醋", "priority": "high"}]
        elif "软广" in txt:
            title = "998元焦虑变现速成训练营软广"
            todos = [{"title": "立即扫码抢购课程", "priority": "normal"}]
        else:
            title = "SQLite WAL 高并发调优实战指南"
            todos = [{"title": "给生产库开启 busy_timeout", "priority": "normal"}]
        return (
            SummaryOutput.model_validate(
                {
                    "schema_version": 1,
                    "title": title,
                    "category": "知识检验",
                    "tags": ["V31测试"],
                    "tldr": f"摘要：{title}",
                    "blocks": [{"type": "key_points", "title": "要点", "items": [title]}],
                    "extracted_todos": todos,
                    "search_keywords": title,
                }
            ),
            False,
        )

    audit_calls: list[str] = []

    async def fake_audit(parsed: ParsedContent, summary=None, **_kwargs):
        txt = (parsed.content or "") + " " + (summary.title if summary else "")
        audit_calls.append(txt[:30])
        if "偏方" in txt:
            return QualityAuditOutput(
                quality_level="caution",
                signal_score=1,
                verdict_reason="缺乏医学依据且诱导擅自停药，存在严重健康风险",
                red_flags=["伪科学风险", "健康隐患"],
                fact_check="主流临床指南明确禁止高血压患者擅自停药，食醋无降压疗效。",
                critical_counterpoints=["以个案替代随机对照试验", "隐瞒停药引发脑卒中风险"],
                safety_warning="切勿停用处方降压药，请遵医嘱！",
                ad_promo_likelihood="none",
            )
        if "软广" in txt:
            return QualityAuditOutput(
                quality_level="low",
                signal_score=2,
                verdict_reason="典型焦虑贩卖+引流卖课软广，无实操干货",
                red_flags=["软广带货", "焦虑营销"],
                fact_check="收益截图无来源验证。",
                critical_counterpoints=["核心目的为引流售卖998元课程"],
                safety_warning="",
                ad_promo_likelihood="confirmed",
            )
        return QualityAuditOutput(
            quality_level="high",
            signal_score=5,
            verdict_reason="基于官方文档与压测数据的扎实工程经验",
            red_flags=[],
            fact_check="WAL 并发特性与 SQLite 官方文档一致。",
            critical_counterpoints=["写密集跨进程场景仍需注意单写锁瓶颈"],
            safety_warning="",
            ad_promo_likelihood="none",
        )

    kb_seen_titles: list[list[str]] = []

    async def fake_kb_chat(question: str, context_items: list[dict], history: list[dict]):
        kb_seen_titles.append([c["title"] for c in context_items])
        return f"回答：{question}（参考 {len(context_items)} 条）"

    digest_seen_payload: list[tuple[list[str], int]] = []

    async def fake_digest_blocks(digest_type, period_label, items_payload, open_todos_payload, quarantined_count=0):
        digest_seen_payload.append(([it["title"] for it in items_payload], quarantined_count))
        return DigestBlocks(
            digest_type=digest_type,
            title=f"测试日报 {period_label}",
            overview="日报概览",
            top_picks=[],
            theme_clusters=[],
            todo_highlights=[],
        )

    monkeypatch.setattr(container.llm_service, "summarize_item", AsyncMock(side_effect=fake_summarize))
    monkeypatch.setattr(container.llm_service, "audit_item_quality", AsyncMock(side_effect=fake_audit))
    monkeypatch.setattr(container.llm_service, "chat_with_kb", AsyncMock(side_effect=fake_kb_chat))
    monkeypatch.setattr(container.llm_service, "generate_digest_blocks", AsyncMock(side_effect=fake_digest_blocks))

    headers = {"Authorization": "Bearer tok-v31"}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_high = await client.post("/api/v1/ingest", headers=headers, json={"raw_text": "SQLite WAL 调优文档详解"})
            r_caut = await client.post("/api/v1/ingest", headers=headers, json={"raw_text": "震惊！喝醋偏方三天根治高血压"})
            r_low = await client.post("/api/v1/ingest", headers=headers, json={"raw_text": "月入十万软广焦虑训练营限时报名"})
            id_high = r_high.json()["item_id"]
            id_caut = r_caut.json()["item_id"]
            id_low = r_low.json()["item_id"]
            await container.queue_worker._queue.join()

            # Check details & quality_audit
            d_caut = (await client.get(f"/api/v1/items/{id_caut}", headers=headers)).json()
            assert d_caut["quality_level"] == "caution"
            assert d_caut["signal_score"] == 1
            assert "伪科学风险" in d_caut["red_flags"]
            assert d_caut["quality_audit"]["safety_warning"].startswith("切勿停用")
            assert d_caut["todos"] == []  # Anti-pollution: NO auto-extracted todo!

            d_high = (await client.get(f"/api/v1/items/{id_high}", headers=headers)).json()
            assert d_high["quality_level"] == "high"
            assert len(d_high["todos"]) == 1  # High quality item keeps its auto-extracted todo

            # Check Markdown export includes AI audit block
            md = (await client.get(f"/api/v1/items/{id_caut}/export", headers=headers)).text
            assert "## AI 鉴真与批判审视" in md
            assert "伪科学风险" in md

            # Check quality_scope filters & facets counts
            facets = (await client.get("/api/v1/items/facets", headers=headers)).json()
            assert facets["quarantine_count"] == 2
            assert facets["caution_count"] == 1
            assert facets["low_count"] == 1

            q_list = (await client.get("/api/v1/items", headers=headers, params={"quality_scope": "quarantine"})).json()
            assert {i["id"] for i in q_list["items"]} == {id_caut, id_low}

            t_list = (await client.get("/api/v1/items", headers=headers, params={"quality_scope": "trusted"})).json()
            assert [i["id"] for i in t_list["items"]] == [id_high]

            # Check Anti-Dust Review excludes quarantined items
            rev = (await client.get("/api/v1/items/review", headers=headers, params={"limit": 6})).json()
            rev_ids = {i["id"] for i in rev["daily_picks"]}
            assert id_high in rev_ids
            assert id_caut not in rev_ids and id_low not in rev_ids

            # Check KB Chat excludes quarantined by default, includes when toggled
            kb1 = await client.post("/api/v1/kb/chat", headers=headers, json={"message": "总结全部收藏"})
            assert kb1.status_code == 200
            assert all("偏方" not in t and "软广" not in t for t in kb_seen_titles[-1])

            kb2 = await client.post(
                "/api/v1/kb/chat",
                headers=headers,
                json={"message": "总结全部收藏", "include_quarantined": True},
            )
            assert kb2.status_code == 200
            assert any("偏方" in t or "软广" in t for t in kb_seen_titles[-1])

            # Check Daily Digest excludes quarantined items and reports quarantined_count == 2
            dig = await client.post("/api/v1/digests/generate", headers=headers, json={"digest_type": "daily", "force": True})
            assert dig.status_code == 200
            assert digest_seen_payload[-1] == (["SQLite WAL 高并发调优实战指南"], 2)

            # Check manual override ("放行") & lock against backfill overwrite
            ov = await client.patch(
                f"/api/v1/items/{id_caut}",
                headers=headers,
                json={"quality_level": "normal", "quality_override": True},
            )
            assert ov.status_code == 200
            assert ov.json()["quality_level"] == "normal"
            assert ov.json()["quality_override"] is True

            # Simulate a legacy unaudited item (quality_level IS NULL) and trigger batch backfill
            async with container.db.connect() as conn:
                await conn.execute(
                    "UPDATE items SET quality_level = NULL, signal_score = NULL, quality_audit_json = NULL, quality_override = 0 WHERE id = ?",
                    (id_high,),
                )
                await conn.commit()

            bf = (await client.post("/api/v1/items/audit-backfill", headers=headers)).json()
            assert bf["queued"] == 1
            await container.queue_worker._queue.join()
            d_high_after = (await client.get(f"/api/v1/items/{id_high}", headers=headers)).json()
            assert d_high_after["quality_level"] == "high"
            # Overridden item was NOT overwritten by backfill
            d_caut_still = (await client.get(f"/api/v1/items/{id_caut}", headers=headers)).json()
            assert d_caut_still["quality_level"] == "normal" and d_caut_still["quality_override"] is True

            # Single-item explicit re-audit resets override and re-evaluates as caution
            re_a = await client.post(f"/api/v1/items/{id_caut}/audit", headers=headers)
            assert re_a.status_code == 202
            await container.queue_worker._queue.join()
            d_caut_re = (await client.get(f"/api/v1/items/{id_caut}", headers=headers)).json()
            assert d_caut_re["quality_level"] == "caution" and d_caut_re["quality_override"] is False

            # Batch archive only `low` items
            arc = (await client.post("/api/v1/items/quarantine/archive", headers=headers, json={"level": "low"})).json()
            assert arc["archived"] == 1
            q_after = (await client.get("/api/v1/items", headers=headers, params={"quality_scope": "quarantine"})).json()
            assert [i["id"] for i in q_after["items"]] == [id_caut]


@pytest.mark.asyncio
async def test_bilibili_anti_poisoned_subtitle_guards_and_fallback(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.parsers.bilibili_parser import (
        BilibiliParser,
        is_valid_bilibili_subtitle_url,
        validate_subtitle_body,
    )

    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    # 1. URL aid+cid fingerprint guard
    assert (
        is_valid_bilibili_subtitle_url(
            "//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/11768151671077943936319777f172ce291a15",
            aid=117681516710779,
            cid=43936319777,
        )
        is True
    )
    assert (
        is_valid_bilibili_subtitle_url(
            "//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/1133797546403782649286389607dac7f881",
            aid=117643935816533,
            cid=43746921502,
        )
        is False
    )

    # 2. Duration mismatch & pure music noise guards
    ok_dur, reason_dur = validate_subtitle_body(
        [{"from": 0.0, "to": 1195.0, "content": "哈喽大家好我是刘三少聊英雄联盟八强"}],
        duration_sec=15,
    )
    assert ok_dur is False and "duration_mismatch" in reason_dur

    ok_bgm, reason_bgm = validate_subtitle_body(
        [{"from": 0.0, "to": 12.0, "content": "♪ 音乐 ♪ ♪ 音乐 ♪ ♪ 音乐 ♪ ♪ 音乐 ♪"}],
        duration_sec=120,
    )
    assert ok_bgm is False and "music_or_noise" in reason_bgm

    ok_good, _ = validate_subtitle_body(
        [{"from": 1.0, "to": 12.0, "content": "Magpie 是一款开源的 AI 网关管理工具"}],
        duration_sec=15,
    )
    assert ok_good is True

    # 3. Full parser: poisoned player/v2 subtitle is rejected, falls back cleanly to Tier 2 conclusion / Tier 3 ASR (with playurl 412 fallback)
    respx_mock.get("https://api.bilibili.com/x/frontend/finger/spi").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"b_3": "buvid3_ok", "b_4": "buvid4_ok"}})
    )
    respx_mock.get("https://api.bilibili.com/x/web-interface/view").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "bvid": "BV1qfsa6JEp4",
                    "aid": 117643935816533,
                    "cid": 43746921502,
                    "title": "没想到ccswitch这么快就成为前浪了",
                    "desc": "Magpie 交互不错",
                    "duration": 15,
                    "pic": "",
                    "owner": {"name": "轩仔", "mid": 999},
                    "pages": [{"cid": 43746921502, "part": "P1", "duration": 15}],
                },
            },
        )
    )
    respx_mock.get("https://api.bilibili.com/x/web-interface/nav").mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"wbi_img": {"img_url": "https://a/img1234567890123456.png", "sub_url": "https://a/sub1234567890123456.png"}}},
        )
    )
    respx_mock.get("https://api.bilibili.com/x/player/v2").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "subtitle": {
                        "subtitles": [
                            {
                                "lan": "ai-zh",
                                "subtitle_url": "//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/1133797546403782649286389607dac7f881",
                            }
                        ]
                    }
                },
            },
        )
    )
    respx_mock.get("https://api.bilibili.com/x/player/wbi/v2").mock(return_value=httpx.Response(412, text="blocked"))
    respx_mock.get("https://api.bilibili.com/x/web-interface/view/conclusion/get").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"model_result": {}}})
    )
    # wbi/playurl hits 412 -> falls back to legacy /x/player/playurl -> ASR succeeds!
    respx_mock.get("https://api.bilibili.com/x/player/wbi/playurl").mock(return_value=httpx.Response(412, text="blocked"))
    respx_mock.get("https://api.bilibili.com/x/player/playurl").mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"dash": {"audio": [{"bandwidth": 64000, "baseUrl": "https://audio.test/magpie.m4a"}]}}},
        )
    )
    respx_mock.get("https://audio.test/magpie.m4a").mock(return_value=httpx.Response(200, content=b"fake-m4a"))
    respx_mock.post("https://asr.test/v1/audio/transcriptions").mock(
        return_value=httpx.Response(
            200,
            json={"segments": [{"start": 1.0, "text": "这个 Magpie 开源工具可以统一管理多个 AI 模型网关"}]},
        )
    )
    respx_mock.get("https://api.bilibili.com/x/v2/reply/wbi/main").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"replies": []}})
    )
    respx_mock.get("https://api.bilibili.com/x/tag/archive/tags").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": [{"tag_name": "Magpie"}]})
    )
    respx_mock.get("https://api.bilibili.com/x/player/videoshot").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"image": []}})
    )

    parser = BilibiliParser()
    settings = Settings(data_dir=str(tmp_path))
    ctx = ParserContext(
        settings=settings,
        media_root=settings.media_path,
        cookies={"bilibili_sessdata": "demo"},
        asr_config={"api_key": "sk-asr-demo", "base_url": "https://asr.test/v1", "model": "SenseVoiceSmall"},
    )
    parsed = await parser.parse(
        ParseInput(item_id="01MAGPIE", source_type=SourceType.BILIBILI, raw_url="https://www.bilibili.com/video/BV1qfsa6JEp4"),
        ctx,
    )
    assert parsed.degraded_reason is None
    assert parsed.meta["subtitle_source"] == "asr_audio"
    assert "Magpie" in parsed.content
    assert "英雄联盟" not in parsed.content


@pytest.mark.asyncio
async def test_asr_connection_real_auth_probe(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    settings = Settings(access_token="tok-asr", app_secret="sec-asr", data_dir=str(tmp_path), enable_playwright=False)
    app = create_app(custom_settings=settings)
    headers = {"Authorization": "Bearer tok-asr"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await client.put(
                "/api/v1/settings/llm",
                headers=headers,
                json={"asr": {"api_key": "bad-key-32chars", "base_url": "https://asr.probe.test/v1", "model": "SenseVoiceSmall"}},
            )

            # 1. Invalid token -> HTTP 401 -> ok=False (never falsely returns ok=True!)
            respx_mock.post("https://asr.probe.test/v1/audio/transcriptions").mock(
                return_value=httpx.Response(401, json={"code": 30014, "message": "Token is invalid."})
            )
            r1 = (await client.post("/api/v1/settings/test", headers=headers, json={"target": "asr"})).json()
            assert r1["ok"] is False
            assert "401" in r1["message"] and "Token is invalid" in r1["message"]

            # 2. Wrong model -> HTTP 400 -> ok=False
            respx_mock.post("https://asr.probe.test/v1/audio/transcriptions").mock(
                return_value=httpx.Response(400, json={"message": "Model does not exist"})
            )
            r2 = (await client.post("/api/v1/settings/test", headers=headers, json={"target": "asr"})).json()
            assert r2["ok"] is False
            assert "Model does not exist" in r2["message"]

            # 3. Valid token + valid model -> HTTP 200 -> ok=True
            respx_mock.post("https://asr.probe.test/v1/audio/transcriptions").mock(
                return_value=httpx.Response(200, json={"text": ""})
            )
            r3 = (await client.post("/api/v1/settings/test", headers=headers, json={"target": "asr"})).json()
            assert r3["ok"] is True
            assert "鉴权" in r3["message"]

            # 4. Soft-update health ui_hash & no-cache web console header
            h_resp = await client.get("/health")
            assert h_resp.status_code == 200
            h_data = h_resp.json()
            assert isinstance(h_data.get("ui_hash"), str) and len(h_data["ui_hash"]) == 12
            home_resp = await client.get("/")
            assert home_resp.status_code == 200
            assert "no-cache" in (home_resp.headers.get("cache-control") or "").lower()


@pytest.mark.asyncio
async def test_heybox_cookie_live_health_check_and_douyin_cookie(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    settings = Settings(access_token="tok-hb", app_secret="sec-hb", data_dir=str(tmp_path), enable_playwright=False)
    app = create_app(custom_settings=settings)
    headers = {"Authorization": "Bearer tok-hb"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Unconfigured -> ok=False
            r0 = (await client.post("/api/v1/settings/test", headers=headers, json={"target": "cookie_heybox"})).json()
            assert r0["ok"] is False and "尚未配置" in r0["message"]

            # 2. Guest cookie (missing user_pkey) + restore_login returns login -> actionable hint
            await client.put(
                "/api/v1/settings/cookies",
                headers=headers,
                json={"heybox_cookie": "x_xhh_tokenid=guest123; smidV2=abc"},
            )
            respx_mock.get("https://api.xiaoheihe.cn/account/restore_login").mock(
                return_value=httpx.Response(200, json={"status": "login", "msg": "请登录后使用该功能", "result": {}})
            )
            r1 = (await client.post("/api/v1/settings/test", headers=headers, json={"target": "cookie_heybox"})).json()
            assert r1["ok"] is False and "user_pkey" in r1["message"]

            # 3. Expired cookie (has user_pkey) -> expired message
            await client.put(
                "/api/v1/settings/cookies",
                headers=headers,
                json={"heybox_cookie": "user_heybox_id=12345; user_pkey=expired_token; x_xhh_tokenid=tok"},
            )
            r2 = (await client.post("/api/v1/settings/test", headers=headers, json={"target": "cookie_heybox"})).json()
            assert r2["ok"] is False and "失效" in r2["message"]

            # 4. Captcha triggered -> ok=False
            respx_mock.get("https://api.xiaoheihe.cn/account/restore_login").mock(
                return_value=httpx.Response(200, json={"status": "show_captcha", "msg": "需要验证", "result": {}})
            )
            r3 = (await client.post("/api/v1/settings/test", headers=headers, json={"target": "cookie_heybox"})).json()
            assert r3["ok"] is False and "安全验证" in r3["message"]

            # 5. Valid live session -> ok=True with username and expiry days
            future_exp = int(time.time()) + 12 * 86400
            respx_mock.get("https://api.xiaoheihe.cn/account/restore_login").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "msg": "",
                        "result": {
                            "expire_at": future_exp,
                            "account_detail": {"userid": 98765, "username": "盒友测试号"},
                        },
                    },
                )
            )
            r4 = (await client.post("/api/v1/settings/test", headers=headers, json={"target": "cookie_heybox"})).json()
            assert r4["ok"] is True
            assert "盒友测试号" in r4["message"]
            assert "天" in r4["message"]

            # 6. Douyin cookie update & live account verification
            upd_dy = await client.put(
                "/api/v1/settings/cookies",
                headers=headers,
                json={"douyin_cookie": "ttwid=abc123; sessionid=sess_demo_999"},
            )
            assert upd_dy.status_code == 200
            assert upd_dy.json()["cookies"]["douyin_configured"] is True
            respx_mock.get("https://www.douyin.com/passport/web/account/info/").mock(
                return_value=httpx.Response(
                    200,
                    json={"message": "success", "data": {"user_id": 10086, "screen_name": "抖音测试号"}},
                )
            )
            r_dy = (await client.post("/api/v1/settings/test", headers=headers, json={"target": "cookie_douyin"})).json()
            assert r_dy["ok"] is True and "抖音测试号" in r_dy["message"]


@pytest.mark.asyncio
async def test_douyin_url_normalization_and_parser(
    tmp_path: Path,
    respx_mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.url_norm import normalize_url
    from app.parsers.douyin_parser import (
        DouyinParser,
        extract_douyin_aweme_id,
        extract_douyin_share_title_hint,
    )
    from app.parsers.heybox_parser import RenderedDouyinResult, _pw_manager
    from app.parsers.registry import ParserRegistry
    from app.parsers.wechat_zip_utils import parse_wechat_chat_text

    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)

    # 1. URL normalization & ID extraction
    assert normalize_url("https://www.iesdouyin.com/share/video/7713512958747331874/?region=CN") == (
        "https://www.douyin.com/video/7713512958747331874"
    )
    assert normalize_url("https://www.douyin.com/jingxuan?modal_id=7713512958747331874&utm_source=x") == (
        "https://www.douyin.com/video/7713512958747331874"
    )
    assert normalize_url("https://www.iesdouyin.com/share/slides/7713512958747331874/") == (
        "https://www.douyin.com/note/7713512958747331874"
    )
    assert normalize_url("https://v.douyin.com/iRNBxyz1/?from=share") == "https://v.douyin.com/iRNBxyz1"
    assert extract_douyin_aweme_id("https://www.douyin.com/note/7713512958747331874") == (
        "7713512958747331874",
        True,
    )

    # 2. Share copy text routing + title hint + WeChat adjacent Chinese URL extraction
    share_copy = "4.89 复制打开抖音，看看【效率达人的作品】3个必装AI效率插件 #AI工具 #效率 https://v.douyin.com/iRNBxyz1/ 03/22 l@p.qR eOX:/"
    reg = ParserRegistry()
    assert reg.detect_source_type(None, share_copy) == SourceType.DOUYIN
    hint = extract_douyin_share_title_hint(share_copy)
    assert "3个必装AI效率插件" in hint and "https://" not in hint

    wc_urls, _, _ = parse_wechat_chat_text("·[链接] 抖音好物 https://v.douyin.com/iRNBxyz1/复制打开抖音")
    assert len(wc_urls) == 1 and wc_urls[0].url == "https://v.douyin.com/iRNBxyz1/"

    # 3. Full video flow: short-link redirect -> Playwright aweme_detail + big_thumbs keyframes + original-sound ASR + comments
    import app.core.net_guard as net_guard

    monkeypatch.setattr(net_guard, "validate_public_url", AsyncMock(side_effect=lambda u: u))

    respx_mock.get("https://v.douyin.com/iRNBxyz1/").mock(
        return_value=httpx.Response(302, headers={"Location": "https://www.iesdouyin.com/share/video/7713512958747331874/"})
    )
    respx_mock.get("https://www.iesdouyin.com/share/video/7713512958747331874/").mock(
        return_value=httpx.Response(200, text="<html><body>share shell</body></html>")
    )

    # Build a crisp non-black 480x272 sprite sheet (2x2 of 240x136 tiles) & cover image
    sprite_img = Image.new("RGB", (480, 272), color=(48, 120, 210))
    sprite_buf = io.BytesIO()
    sprite_img.save(sprite_buf, format="JPEG")
    sprite_bytes = sprite_buf.getvalue()

    respx_mock.get("https://img.douyin.test/cover.jpg").mock(
        return_value=httpx.Response(200, content=_make_sample_png(640, 360), headers={"Content-Type": "image/png"})
    )
    respx_mock.get("https://img.douyin.test/sprite1.jpg").mock(
        return_value=httpx.Response(200, content=sprite_bytes, headers={"Content-Type": "image/jpeg"})
    )
    respx_mock.get("https://audio.douyin.test/orig.mp3").mock(
        return_value=httpx.Response(200, content=b"ID3" + b"\x00" * 4096, headers={"Content-Type": "audio/mpeg"})
    )
    respx_mock.post("https://asr.douyin.test/v1/audio/transcriptions").mock(
        return_value=httpx.Response(
            200,
            json={"segments": [{"start": 2.0, "text": "今天给大家分享三个真正省时间的效率工具"}]},
        )
    )

    fake_detail = {
        "aweme_id": "7713512958747331874",
        "aweme_type": 0,
        "item_title": "3个必装AI效率插件实测",
        "desc": "3个必装AI效率插件实测，直接省一半时间 #AI工具 #效率",
        "author": {"nickname": "效率达人"},
        "duration": 45000,
        "statistics": {"digg_count": 3210, "collect_count": 880, "comment_count": 45, "share_count": 120},
        "text_extra": [{"hashtag_name": "AI工具"}, {"hashtag_name": "效率"}],
        "chapter_list": [{"timestamp": 0, "desc": "工具一介绍"}, {"timestamp": 20000, "desc": "避坑总结"}],
        "video": {
            "duration": 45000,
            "origin_cover": {"url_list": ["https://img.douyin.test/cover.jpg"]},
            "big_thumbs": [
                {
                    "img_urls": ["https://img.douyin.test/sprite1.jpg"],
                    "img_x_len": 2,
                    "img_y_len": 2,
                    "img_x_size": 240,
                    "img_y_size": 136,
                    "img_num": 4,
                    "interval": 10,
                }
            ],
        },
        "music": {
            "title": "@效率达人创作的原声",
            "author": "效率达人",
            "is_original_sound": True,
            "play_url": {"url_list": ["https://audio.douyin.test/orig.mp3"]},
        },
    }
    monkeypatch.setattr(
        _pw_manager,
        "fetch_douyin_page",
        AsyncMock(
            return_value=RenderedDouyinResult(
                final_url="https://www.douyin.com/video/7713512958747331874",
                page_title="3个必装AI效率插件实测 - 抖音",
                aweme_detail=fake_detail,
                comments=[{"digg_count": 128, "text": "第二个插件需要配合免费 API Key 才能用"}],
            )
        ),
    )

    parser = DouyinParser()
    settings = Settings(data_dir=str(tmp_path), enable_playwright=True)
    ctx = ParserContext(
        settings=settings,
        media_root=settings.media_path,
        cookies={},
        max_article_images=6,
        asr_config={"api_key": "sk-asr-demo", "base_url": "https://asr.douyin.test/v1", "model": "SenseVoiceSmall"},
    )
    parsed = await parser.parse(
        ParseInput(
            item_id="01DYVID",
            source_type=SourceType.DOUYIN,
            raw_url="https://v.douyin.com/iRNBxyz1/",
            raw_text=share_copy,
        ),
        ctx,
    )
    assert parsed.source_type == SourceType.DOUYIN
    assert parsed.degraded_reason is None
    assert parsed.title == "3个必装AI效率插件实测"
    assert parsed.meta["aweme_id"] == "7713512958747331874"
    assert parsed.meta["has_transcript"] is True
    assert parsed.meta["transcript_source"] == "asr_original_sound"
    assert "真正省时间的效率工具" in parsed.content
    assert "第二个插件需要配合免费 API Key" in parsed.content
    assert "[00:20] 避坑总结" in parsed.content
    assert len(parsed.images) >= 1
    assert parsed.thumb_path is not None
    assert parsed.meta["snapshot_path"]

    # 4. Multi-image note (图文) via fast HTTP SSR _ROUTER_DATA (no Playwright needed!)
    router_payload = {
        "loaderData": {
            "note_(id)/page": {
                "videoInfoRes": {
                    "item_list": [
                        {
                            "aweme_id": "7713512958747339999",
                            "aweme_type": 68,
                            "desc": "装机性价比清单2026 #装机 #DIY",
                            "author": {"nickname": "硬件老哥"},
                            "images": [
                                {"url_list": ["https://img.douyin.test/slide1.png"], "width": 800, "height": 1000},
                            ],
                        }
                    ]
                }
            }
        }
    }
    respx_mock.get("https://www.iesdouyin.com/share/note/7713512958747339999/").mock(
        return_value=httpx.Response(
            200,
            text=f"<html><script>window._ROUTER_DATA = {json.dumps(router_payload, ensure_ascii=False)}</script></html>",
        )
    )
    respx_mock.get("https://img.douyin.test/slide1.png").mock(
        return_value=httpx.Response(200, content=_make_sample_png(800, 1000), headers={"Content-Type": "image/png"})
    )
    note_parsed = await parser.parse(
        ParseInput(
            item_id="01DYNOTE",
            source_type=SourceType.DOUYIN,
            raw_url="https://www.iesdouyin.com/share/note/7713512958747339999/",
        ),
        ParserContext(settings=Settings(data_dir=str(tmp_path), enable_playwright=False), media_root=settings.media_path, cookies={}, max_article_images=6),
    )
    assert note_parsed.degraded_reason is None
    assert note_parsed.meta["is_note"] is True
    assert note_parsed.meta["images_count"] == 1
    assert "装机性价比清单2026" in note_parsed.title






