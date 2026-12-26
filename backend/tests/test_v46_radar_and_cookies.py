"""Regression & feature test suite for EchoBox v4.6 (offline, deterministic, zero live network)."""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import app.services.keyword_probe as keyword_probe_mod
import app.services.radar_service as radar_service_mod
from app.core.config import Settings
from app.core.http_client import close_shared_http_client
from app.main import create_app
from app.parsers.browser_runtime import _guard_request, _tree_ready
from app.parsers.heybox_parser import _extract_from_link_tree_json_with_images
from app.services.cookie_probe import clear_probe_cache, probe_platform_cookie
from app.services.keyword_probe import (
    PlatformProbeOutcome,
    ProbeCandidate,
    parse_bilibili_search_json,
    parse_douyin_search_json,
    parse_heybox_search_json,
    parse_perfectworld_index_html,
    parse_perfectworld_list_json,
    parse_xhs_search_json,
)


def _auth(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


def _make_mock_route(url: str, resource_type: str) -> SimpleNamespace:
    request = SimpleNamespace(
        url=url,
        resource_type=resource_type,
        is_navigation_request=lambda: resource_type == "document",
        redirected_from=None,
    )
    return SimpleNamespace(
        request=request,
        fulfill=AsyncMock(),
        abort=AsyncMock(),
        continue_=AsyncMock(),
    )


@pytest.fixture
async def box(tmp_path):
    cfg = Settings(
        _env_file=None,
        data_dir=str(tmp_path),
        access_token=secrets.token_urlsafe(32),
        app_secret=secrets.token_hex(32),
        default_llm_api_key="",
        enable_playwright=False,
    )
    app = create_app(cfg)
    c = app.state.container
    c.db.enable_pool()
    await c.db.init()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers=_auth(cfg.access_token),
        ) as client:
            yield app, c, client
    finally:
        await c.queue_worker.stop()
        await c.db.close()
        await c.llm_service.close()
        await close_shared_http_client()


# ==============================================================================
# 1. HeyBox Playwright Request Guard & Link-Tree Readiness / Field Fallbacks
# ==============================================================================


async def test_heybox_guard_request_fulfills_stylesheet_and_tree_ready_guard():
    # 1. Public stylesheet is fulfilled synthetically (prevents Vue/Webpack chunk hang)
    css_route = _make_mock_route("https://www.xiaoheihe.cn/assets/chunk.css", "stylesheet")
    await _guard_request(css_route)
    css_route.fulfill.assert_awaited_once_with(status=200, content_type="text/css", body="")
    css_route.abort.assert_not_awaited()
    css_route.continue_.assert_not_awaited()

    # 2. Heavy binary subresources (image / font / media) are aborted immediately
    for rtype, sub_url in (
        ("image", "https://cdn.xiaoheihe.cn/img/cover.webp"),
        ("font", "https://cdn.xiaoheihe.cn/fonts/main.woff2"),
        ("media", "https://cdn.xiaoheihe.cn/video/preview.mp4"),
    ):
        r = _make_mock_route(sub_url, rtype)
        await _guard_request(r)
        r.abort.assert_awaited_once()
        r.fulfill.assert_not_awaited()
        r.continue_.assert_not_awaited()

    # 3. SSRF guard runs BEFORE CSS fulfill (private loopback stylesheet MUST abort)
    ssrf_css_route = _make_mock_route("http://127.0.0.1/secret.css", "stylesheet")
    await _guard_request(ssrf_css_route)
    ssrf_css_route.abort.assert_awaited_once()
    ssrf_css_route.fulfill.assert_not_awaited()
    ssrf_css_route.continue_.assert_not_awaited()

    # 4. _tree_ready rejects empty payloads so DOM fallback is not short-circuited
    assert _tree_ready({}) is False
    assert _tree_ready({"status": "ok", "result": {"link": {}}}) is False
    assert _tree_ready({"status": "ok", "result": {"link": {"text": "   ", "imgs": []}}}) is False
    assert _tree_ready({"status": "ok", "result": {"link": {"text": "正文"}}}) is True
    assert _tree_ready({"status": "ok", "result": {"link": {"content": "新字段正文"}}}) is True
    assert _tree_ready({"status": "show_captcha"}) is True
    assert _tree_ready({"status": "failed"}) is True

    # 5. _extract_from_link_tree_json_with_images reads link.content & link.article fallbacks
    title_c, body_c, _, author_c, degraded_c, _, imgs_c = _extract_from_link_tree_json_with_images(
        {
            "status": "ok",
            "result": {
                "link": {
                    "title": "内容字段回退测试",
                    "content": "这是来自 link.content 字段的新版帖子正文内容，长度超过十五个字符。",
                    "user": {"username": "盒友一号"},
                }
            },
        }
    )
    assert degraded_c is None
    assert title_c == "内容字段回退测试"
    assert author_c == "盒友一号"
    assert "link.content 字段" in body_c
    assert imgs_c == []

    title_a, body_a, _, author_a, degraded_a, _, imgs_a = _extract_from_link_tree_json_with_images(
        {
            "status": "ok",
            "result": {
                "link": {
                    "title": "文章字段回退测试",
                    "article": [
                        {"type": "text", "text": "这是来自 link.article 字段的结构化正文内容。"},
                        {
                            "type": "img",
                            "url": "https://cdn.xiaoheihe.cn/post/pic_01.jpg",
                            "desc": "实测帧率图",
                            "width": 1280,
                            "height": 720,
                        },
                    ],
                    "user": {"username": "盒友二号"},
                }
            },
        }
    )
    assert degraded_a is None
    assert title_a == "文章字段回退测试"
    assert author_a == "盒友二号"
    assert "link.article 字段" in body_a
    assert "[配图1: 实测帧率图]" in body_a
    assert len(imgs_a) == 1
    assert imgs_a[0].url == "https://cdn.xiaoheihe.cn/post/pic_01.jpg"


# ==============================================================================
# 2. Xiaohongshu Cookie Live Probe Matrix + Cache + Invalidation + Secret Hygiene
# ==============================================================================


async def test_xiaohongshu_cookie_live_probe_matrix(box, respx_mock):
    _, _, client = box
    clear_probe_cache()
    secret_tokens = [
        "xhs_live_sess_secret_901",
        "xhs_a1_secret_901",
        "xhs_guest_a1_secret_902",
        "xhs_expired_sess_secret_903",
    ]
    collected_messages: list[str] = []

    try:
        # 1. Unconfigured
        r_unconf = (await client.post("/api/v1/settings/test", json={"target": "cookie_xiaohongshu"})).json()
        collected_messages.append(r_unconf["message"])
        assert r_unconf["ok"] is False
        assert r_unconf["target"] == "cookie_xiaohongshu"
        assert "尚未配置" in r_unconf["message"]

        # 2. Logged-in state via window.__INITIAL_STATE__
        live_cookie = f"a1={secret_tokens[1]}; web_session={secret_tokens[0]}"
        put_live = await client.put("/api/v1/settings/cookies", json={"xiaohongshu_cookie": live_cookie})
        assert put_live.status_code == 200

        logged_in_html = (
            '<html><head><script>window.__INITIAL_STATE__ = '
            '{"user":{"loggedIn":true,"userInfo":{"userId":"u1","nickname":"薯队长"}}};'
            "</script></head><body>explore</body></html>"
        )
        route_live = respx_mock.get("https://www.xiaohongshu.com/explore").mock(
            return_value=httpx.Response(200, text=logged_in_html)
        )

        r_ok1 = (await client.post("/api/v1/settings/test", json={"target": "cookie_xiaohongshu"})).json()
        collected_messages.append(r_ok1["message"])
        assert r_ok1["ok"] is True
        assert "薯队长" in r_ok1["message"]
        assert route_live.call_count == 1

        # 3. Cache hit on second valid call (still 1 upstream request)
        r_ok2 = (await client.post("/api/v1/settings/test", json={"target": "cookie_xiaohongshu"})).json()
        collected_messages.append(r_ok2["message"])
        assert r_ok2["ok"] is True
        assert "薯队长" in r_ok2["message"]
        assert route_live.call_count == 1

        # PUT /api/v1/settings/cookies invalidates probe cache immediately
        put_refresh = await client.put("/api/v1/settings/cookies", json={"xiaohongshu_cookie": live_cookie})
        assert put_refresh.status_code == 200
        r_ok3 = (await client.post("/api/v1/settings/test", json={"target": "cookie_xiaohongshu"})).json()
        collected_messages.append(r_ok3["message"])
        assert r_ok3["ok"] is True
        assert route_live.call_count == 2

        # 4. Guest state (loggedIn: false, missing web_session)
        guest_html = (
            '<html><head><script>window.__INITIAL_STATE__ = '
            '{"user":{"loggedIn":false,"userInfo":{}}};'
            "</script></head><body>explore</body></html>"
        )
        await client.put(
            "/api/v1/settings/cookies",
            json={"xiaohongshu_cookie": f"a1={secret_tokens[2]}; webId=guest_wid_1"},
        )
        respx_mock.get("https://www.xiaohongshu.com/explore").mock(
            return_value=httpx.Response(200, text=guest_html)
        )
        r_guest = (await client.post("/api/v1/settings/test", json={"target": "cookie_xiaohongshu"})).json()
        collected_messages.append(r_guest["message"])
        assert r_guest["ok"] is False
        assert "访客" in r_guest["message"]
        assert "web_session" in r_guest["message"]

        # 5. Expired state (loggedIn: false, has web_session)
        await client.put(
            "/api/v1/settings/cookies",
            json={"xiaohongshu_cookie": f"a1=exp_a1; web_session={secret_tokens[3]}"},
        )
        r_exp = (await client.post("/api/v1/settings/test", json={"target": "cookie_xiaohongshu"})).json()
        collected_messages.append(r_exp["message"])
        assert r_exp["ok"] is False
        assert "失效" in r_exp["message"]
        assert "访客" not in r_exp["message"]

        # 6. Risk / HTTP 461 (must report 风控, NOT misreport as 失效)
        respx_mock.get("https://www.xiaohongshu.com/explore").mock(
            return_value=httpx.Response(461, text="risk verification required")
        )
        r_risk = (await client.post("/api/v1/settings/test", json={"target": "cookie_xiaohongshu"})).json()
        collected_messages.append(r_risk["message"])
        assert r_risk["ok"] is False
        assert "风控" in r_risk["message"]
        assert "失效" not in r_risk["message"]

        # 7. Zero raw cookie leakage across all returned messages
        for msg in collected_messages:
            for secret_val in secret_tokens:
                assert secret_val not in msg
            assert "web_session=" not in msg
    finally:
        clear_probe_cache()


# ==============================================================================
# 3. Douyin Cookie Live Probe Matrix (Primary / Fallback / Expired / Guest / Risk)
# ==============================================================================


async def test_douyin_cookie_live_probe_matrix(respx_mock):
    clear_probe_cache()
    passport_url = "https://www.douyin.com/passport/web/account/info/"
    profile_url = "https://www.douyin.com/aweme/v1/web/user/profile/self/"
    secret_values = ["dy_sess_secret_001", "dy_sess_secret_002", "xyz_expired_secret", "guest123_secret"]
    collected_messages: list[str] = []

    try:
        # 1. Unconfigured
        r_unconf = await probe_platform_cookie("douyin", "")
        collected_messages.append(r_unconf.message)
        assert r_unconf.ok is False
        assert r_unconf.target == "cookie_douyin"
        assert "尚未配置" in r_unconf.message

        # 2. Valid via primary passport/web/account/info/
        respx_mock.get(passport_url).mock(
            return_value=httpx.Response(
                200,
                json={"message": "success", "data": {"user_id": 10001, "screen_name": "音符测试"}},
            )
        )
        r_primary = await probe_platform_cookie("douyin", f"sessionid={secret_values[0]}; ttwid=tw_1")
        collected_messages.append(r_primary.message)
        assert r_primary.ok is True
        assert "音符测试" in r_primary.message

        # 3. Valid via fallback user/profile/self/ when primary returns non-200
        clear_probe_cache()
        respx_mock.get(passport_url).mock(return_value=httpx.Response(502, text="bad gateway"))
        respx_mock.get(profile_url).mock(
            return_value=httpx.Response(
                200,
                json={"status_code": 0, "user": {"uid": "1", "nickname": "备用昵称"}},
            )
        )
        r_fallback = await probe_platform_cookie("douyin", f"sessionid={secret_values[1]}; ttwid=tw_2")
        collected_messages.append(r_fallback.message)
        assert r_fallback.ok is True
        assert "备用昵称" in r_fallback.message

        # 4. Expired session (has sessionid + error_code=1 + 会话过期)
        clear_probe_cache()
        respx_mock.get(passport_url).mock(
            return_value=httpx.Response(
                200,
                json={"message": "error", "data": {"error_code": 1, "description": "会话过期"}},
            )
        )
        r_expired = await probe_platform_cookie("douyin", f"sessionid={secret_values[2]}")
        collected_messages.append(r_expired.message)
        assert r_expired.ok is False
        assert "已失效" in r_expired.message

        # 5. Guest cookie (ttwid only + status_code=8 + 用户未登录)
        clear_probe_cache()
        respx_mock.get(passport_url).mock(
            return_value=httpx.Response(
                200,
                json={"status_code": 8, "status_msg": "用户未登录"},
            )
        )
        r_guest = await probe_platform_cookie("douyin", f"ttwid={secret_values[3]}")
        collected_messages.append(r_guest.message)
        assert r_guest.ok is False
        assert "访客" in r_guest.message

        # 6. Risk / HTTP 403 (must report 风控, NOT misreport as 已失效)
        clear_probe_cache()
        respx_mock.get(passport_url).mock(return_value=httpx.Response(403, text="forbidden"))
        respx_mock.get(profile_url).mock(return_value=httpx.Response(403, text="forbidden"))
        r_risk = await probe_platform_cookie("douyin", f"sessionid={secret_values[0]}; ttwid=tw_risk")
        collected_messages.append(r_risk.message)
        assert r_risk.ok is False
        assert "风控" in r_risk.message
        assert "已失效" not in r_risk.message

        # Zero raw cookie leakage
        for msg in collected_messages:
            for secret_val in secret_values:
                assert secret_val not in msg
            assert "sessionid=" not in msg
    finally:
        clear_probe_cache()
        await close_shared_http_client()


# ==============================================================================
# 4. Pure-Function Parsers for All 5 Keyword Radar Platforms
# ==============================================================================


def test_five_platform_keyword_probe_parsers():
    # 1. Bilibili search JSON: strips <em class="keyword">, builds BV URL, sorts newest first
    bili_payload = {
        "code": 0,
        "data": {
            "result": [
                {
                    "bvid": "BV1OldVid001",
                    "title": '旧视频 <em class="keyword">CS2</em> 实战复盘',
                    "description": '含 <em class="keyword">完美平台</em> 教学',
                    "author": "老UP主",
                    "pubdate": 1735000100,
                },
                {
                    "bvid": "BV1NewVid002",
                    "title": '最新 <em class="keyword">CS2</em> 版本更新速览',
                    "description": "完整改动解析",
                    "author": "新UP主",
                    "pubdate": 1735009900,
                },
            ]
        },
    }
    bili = parse_bilibili_search_json(bili_payload)
    assert [c.native_id for c in bili] == ["BV1NewVid002", "BV1OldVid001"]
    assert bili[0].url == "https://www.bilibili.com/video/BV1NewVid002"
    assert bili[0].title == "最新 CS2 版本更新速览"
    assert "<em" not in bili[0].title and "<em" not in bili[1].summary
    assert bili[0].published_ts > bili[1].published_ts

    # 2. PerfectWorld list JSON & index HTML: normalizes //www.csgo.com.cn/..., strips trailing dates, sorts newest first
    pw_json = {
        "code": 0,
        "data": [
            {
                "id": "1001",
                "title": "完美平台 S18 赛季开启公告",
                "url": "//www.csgo.com.cn/article/details/20261220/1001.html",
                "summary": "新赛季天梯规则说明",
                "publish_time": "2026-12-20 12:00:00",
            },
            {
                "id": "1002",
                "title": "CS2 12月25日反作弊系统升级",
                "url": "//www.csgo.com.cn/article/details/20261225/1002.html",
                "summary": "PAC 反作弊更新",
                "publish_time": "2026-12-25 18:30:00",
            },
        ],
    }
    pw_list = parse_perfectworld_list_json(pw_json, source_tag="完美平台公告")
    assert [c.native_id for c in pw_list] == ["1002", "1001"]
    assert all(c.url.startswith("https://www.csgo.com.cn/") for c in pw_list)
    assert pw_list[0].published_ts > pw_list[1].published_ts

    pw_html = """
    <html><body><ul class="news-list">
      <li><a href="//www.csgo.com.cn/article/details/20261221/2001.html">CS2 国服赛事前瞻 2026-12-21</a></li>
      <li><a href="//www.csgo.com.cn/article/details/20261226/2002.html">完美世界竞技平台维护完成公告 - 2026-12-26</a></li>
    </ul></body></html>
    """
    pw_idx = parse_perfectworld_index_html(pw_html)
    assert [c.native_id for c in pw_idx] == ["2002", "2001"]
    assert pw_idx[0].url == "https://www.csgo.com.cn/article/details/20261226/2002.html"
    assert pw_idx[0].title == "完美世界竞技平台维护完成公告"
    assert "2026-12-26" not in pw_idx[0].title
    assert "2026-12-21" not in pw_idx[1].title
    assert pw_idx[0].published_ts > pw_idx[1].published_ts

    # 3. HeyBox search JSON: skips filter_tag/space/tool, extracts type=='link', strips <em>, sorts by create_at DESC
    hb_payload = {
        "status": "ok",
        "result": {
            "items": [
                {"type": "filter_tag", "info": {"linkid": "999001", "title": "标签过滤项"}},
                {"type": "space", "info": {"linkid": "999002", "title": "社区板块"}},
                {"type": "tool", "info": {"linkid": "999003", "title": "实用工具"}},
                {
                    "type": "link",
                    "info": {
                        "linkid": "11223344",
                        "title": "旧贴：<em>CS2</em> 烟雾弹点位合集",
                        "description": "<em>实用</em>教学",
                        "user": {"username": "老盒友"},
                        "create_at": 1735010000,
                    },
                },
                {
                    "type": "link",
                    "info": {
                        "linkid": "55667788",
                        "title": "新贴：<em>Steam</em> 冬季特卖史低推荐",
                        "description": "精选高分游戏",
                        "user": {"username": "新盒友"},
                        "create_at": 1735090000,
                    },
                },
            ]
        },
    }
    hb = parse_heybox_search_json(hb_payload)
    assert [c.native_id for c in hb] == ["55667788", "11223344"]
    assert hb[0].url == "https://www.xiaoheihe.cn/app/bbs/link/55667788"
    assert hb[0].title == "新贴：Steam 冬季特卖史低推荐"
    assert "<em>" not in hb[0].title and "<em>" not in hb[1].title and "<em>" not in hb[1].summary
    assert hb[0].published_ts > hb[1].published_ts

    # 4. Xiaohongshu search JSON: extracts note_card.display_title, preserves xsec_token, skips non-note entries
    xhs_payload = {
        "success": True,
        "data": {
            "items": [
                {"id": "hot_query_1", "model_type": "hot_query", "note_card": {"display_title": "相关搜索词"}},
                {"id": "user_entry_2", "model_type": "user", "note_card": {"display_title": "博主卡片"}},
                {
                    "id": "676a1b2c3d4e5f6a7b8c9d01",
                    "model_type": "note",
                    "xsec_token": "v+1/2=",
                    "note_card": {
                        "display_title": "AI Agent 提效工作流实操",
                        "user": {"nickname": "效率笔记"},
                        "interact_info": {"liked_count": "1.2万"},
                        "time": 1735080000000,
                    },
                },
                {
                    "id": "676a1b2c3d4e5f6a7b8c9d02",
                    "model_type": "note",
                    "xsec_token": "old_tk",
                    "note_card": {
                        "display_title": "旧笔记：本地知识库搭建",
                        "user": {"nickname": "老博主"},
                        "time": 1735000000000,
                    },
                },
            ]
        },
    }
    xhs = parse_xhs_search_json(xhs_payload)
    assert [c.native_id for c in xhs] == ["676a1b2c3d4e5f6a7b8c9d01", "676a1b2c3d4e5f6a7b8c9d02"]
    assert xhs[0].title == "AI Agent 提效工作流实操"
    assert xhs[0].url.startswith("https://www.xiaohongshu.com/explore/676a1b2c3d4e5f6a7b8c9d01?xsec_token=")
    assert "xsec_token=v%2B1%2F2%3D" in xhs[0].url
    assert xhs[1].url == "https://www.xiaohongshu.com/explore/676a1b2c3d4e5f6a7b8c9d02?xsec_token=old_tk"

    # 5. Douyin search JSON: video (/video/{id}) & aweme_type==68 note (/note/{id}), sorted by create_time DESC
    dy_payload = {
        "status_code": 0,
        "data": [
            {
                "type": 1,
                "aweme_info": {
                    "aweme_id": "7450000000000000001",
                    "aweme_type": 0,
                    "desc": "旧视频：CS2 身法训练地图推荐",
                    "create_time": 1735001000,
                    "author": {"nickname": "身法哥"},
                },
            },
            {
                "type": 1,
                "aweme_info": {
                    "aweme_id": "7450000000000000002",
                    "aweme_type": 68,
                    "desc": "新图文：2026 外设与鼠标选购清单",
                    "create_time": 1735099000,
                    "author": {"nickname": "外设评测君"},
                },
            },
        ],
    }
    dy = parse_douyin_search_json(dy_payload)
    assert [c.native_id for c in dy] == ["7450000000000000002", "7450000000000000001"]
    assert dy[0].url == "https://www.douyin.com/note/7450000000000000002"
    assert dy[1].url == "https://www.douyin.com/video/7450000000000000001"
    assert dy[0].published_ts > dy[1].published_ts


# ==============================================================================
# 5. Keyword Radar CRUD, Mixed Probe, Deduplication & Frequency Scheduling
# ==============================================================================


async def test_keyword_radar_crud_probe_dedupe_and_frequency_schedule(box, monkeypatch):
    _, c, client = box
    # Prevent background queue worker from fetching mocked candidate URLs
    c.queue_worker.enqueue = AsyncMock()

    # 1. GET /api/v1/radar/platforms reflects all 5 platforms & accurate cookie_configured status
    plats_resp = await client.get("/api/v1/radar/platforms")
    assert plats_resp.status_code == 200
    plats = {p["id"]: p for p in plats_resp.json()}
    assert set(plats) == {"heybox", "perfectworld", "bilibili", "xiaohongshu", "douyin"}
    assert plats["perfectworld"]["cookie_configured"] is True
    assert plats["heybox"]["cookie_configured"] is False
    assert plats["bilibili"]["cookie_configured"] is False
    assert plats["xiaohongshu"]["cookie_configured"] is False
    assert plats["douyin"]["cookie_configured"] is False

    # Configure one platform cookie and confirm cookie_configured reflects live settings
    await client.put("/api/v1/settings/cookies", json={"bilibili_sessdata": "demo_sessdata_v46"})
    plats_after = {p["id"]: p for p in (await client.get("/api/v1/radar/platforms")).json()}
    assert plats_after["bilibili"]["cookie_configured"] is True
    assert plats_after["xiaohongshu"]["cookie_configured"] is False

    # 2. GET /api/v1/radar/query-presets returns non-empty built-in presets
    presets_resp = await client.get("/api/v1/radar/query-presets")
    assert presets_resp.status_code == 200
    presets = presets_resp.json()
    assert len(presets) >= 3
    assert all(p.get("name") and p.get("keywords") and p.get("platforms") for p in presets)

    # 3. POST /api/v1/radar/queries creates rule with configurable poll_interval_min=15
    create_resp = await client.post(
        "/api/v1/radar/queries",
        json={
            "name": "CS2 全平台追踪",
            "keywords": "CS2, 完美世界",
            "keyword_exclude": "代练, 菠菜",
            "platforms": ["bilibili", "perfectworld", "heybox", "xiaohongshu"],
            "poll_interval_min": 15,
            "max_items_per_platform": 5,
        },
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    qid = created["id"]
    assert created["poll_interval_min"] == 15
    assert created["is_enabled"] is True
    assert created["last_status"] == "idle"
    assert created["total_ingested"] == 0

    # 4. PATCH /api/v1/radar/queries/{id} updates frequency to 30 & toggles enabled state cleanly
    p_disable = await client.patch(
        f"/api/v1/radar/queries/{qid}",
        json={"poll_interval_min": 30, "is_enabled": False},
    )
    assert p_disable.status_code == 200
    assert p_disable.json()["poll_interval_min"] == 30
    assert p_disable.json()["is_enabled"] is False

    p_enable = await client.patch(f"/api/v1/radar/queries/{qid}", json={"is_enabled": True})
    assert p_enable.status_code == 200
    assert p_enable.json()["is_enabled"] is True

    # 5. Monkeypatch probe_platforms_for_keywords with mixed ok=True + 1 ok=False (xiaohongshu missing cookie)
    probe_calls: list[dict] = []

    async def fake_probe(**kwargs) -> list[PlatformProbeOutcome]:
        probe_calls.append(kwargs)
        return [
            PlatformProbeOutcome(
                platform="bilibili",
                ok=True,
                fetched_count=2,
                candidates=[
                    ProbeCandidate(
                        platform="bilibili",
                        native_id="BV1RadTest01",
                        title="CS2 最新更新解说",
                        url="https://www.bilibili.com/video/BV1RadTest01",
                        summary="改动逐条拆解",
                        author="测试UP",
                        published_ts=1735100200,
                    ),
                    ProbeCandidate(
                        platform="bilibili",
                        native_id="BV1RadTest02",
                        title="完美世界竞技平台新赛季上分攻略",
                        url="https://www.bilibili.com/video/BV1RadTest02",
                        summary="地图道具分享",
                        author="测试UP2",
                        published_ts=1735100100,
                    ),
                ],
            ),
            PlatformProbeOutcome(
                platform="perfectworld",
                ok=True,
                fetched_count=1,
                candidates=[
                    ProbeCandidate(
                        platform="perfectworld",
                        native_id="pw9001",
                        title="完美平台官方反作弊升级公告",
                        url="https://www.csgo.com.cn/article/details/20261225/9001.html",
                        summary="官方公告详情",
                        author="完美平台公告",
                        published_ts=1735100300,
                    ),
                ],
            ),
            PlatformProbeOutcome(
                platform="heybox",
                ok=True,
                fetched_count=1,
                candidates=[
                    ProbeCandidate(
                        platform="heybox",
                        native_id="hb778899",
                        title="小黑盒 CS2 饰品与更新速报",
                        url="https://www.xiaoheihe.cn/app/bbs/link/hb778899",
                        summary="社区热议汇总",
                        author="盒友速报",
                        published_ts=1735100400,
                    ),
                ],
            ),
            PlatformProbeOutcome(
                platform="xiaohongshu",
                ok=False,
                fetched_count=0,
                candidates=[],
                error="小红书搜索需先配置并验活小红书 Cookie",
            ),
        ]

    monkeypatch.setattr(radar_service_mod, "probe_platforms_for_keywords", fake_probe)
    monkeypatch.setattr(keyword_probe_mod, "probe_platforms_for_keywords", fake_probe)

    orig_ingest_batch = c.item_service.ingest_batch
    batch_call_sizes: list[int] = []

    async def spy_ingest_batch(payloads, *args, **kwargs):
        batch_call_sizes.append(len(payloads))
        return await orig_ingest_batch(payloads, *args, **kwargs)

    monkeypatch.setattr(c.item_service, "ingest_batch", spy_ingest_batch)

    # First probe: ingests all 4 new candidates via ingest_batch, sets last_status='partial'
    r1_resp = await client.post(f"/api/v1/radar/queries/{qid}/probe")
    assert r1_resp.status_code == 200
    r1 = r1_resp.json()
    assert r1["ok"] is True
    assert r1["total_fetched"] == 4
    assert r1["total_ingested"] == 4
    assert r1["skipped_duplicates"] == 0
    assert r1["error"] and "小红书" in r1["error"]
    assert batch_call_sizes == [4]

    listed_after_1 = {q["id"]: q for q in (await client.get("/api/v1/radar/queries")).json()}
    q_state = listed_after_1[qid]
    assert q_state["last_status"] == "partial"
    assert q_state["total_ingested"] == 4
    assert q_state["last_checked_at"] is not None
    assert set(q_state["platform_status"]) == {"bilibili", "perfectworld", "heybox", "xiaohongshu"}
    assert q_state["platform_status"]["bilibili"]["ingested"] == 2
    assert q_state["platform_status"]["perfectworld"]["ingested"] == 1
    assert q_state["platform_status"]["heybox"]["ingested"] == 1
    assert q_state["platform_status"]["xiaohongshu"]["ok"] is False

    # Second probe: deduplicates 100% of previously ingested items
    r2_resp = await client.post(f"/api/v1/radar/queries/{qid}/probe")
    assert r2_resp.status_code == 200
    r2 = r2_resp.json()
    assert r2["ok"] is True
    assert r2["total_ingested"] == 0
    assert r2["skipped_duplicates"] == 4
    assert batch_call_sizes == [4]  # No redundant ingest_batch call when everything is deduplicated

    q_after_2 = {q["id"]: q for q in (await client.get("/api/v1/radar/queries")).json()}[qid]
    assert q_after_2["total_ingested"] == 4

    # 6. Frequency schedule: probe_due_queries(force_all=False) skips just-checked query
    calls_before_due = len(probe_calls)
    not_due = await c.radar_service.probe_due_queries(force_all=False)
    assert not_due == []
    assert len(probe_calls) == calls_before_due

    # Once last_checked_at is older than poll_interval_min (30m), probe_due_queries executes it
    stale_ts = (datetime.now(timezone.utc) - timedelta(minutes=35)).strftime("%Y-%m-%dT%H:%M:%SZ")
    async with c.db.connect() as conn:
        await conn.execute("UPDATE radar_queries SET last_checked_at = ? WHERE id = ?", (stale_ts, qid))
        await conn.commit()

    due_ran = await c.radar_service.probe_due_queries(force_all=False)
    assert len(due_ran) == 1
    assert due_ran[0].query_id == qid
    assert due_ran[0].skipped_duplicates == 4
    assert len(probe_calls) == calls_before_due + 1

    # 7. DELETE /api/v1/radar/queries/{id} returns 204 and removes query
    del_resp = await client.delete(f"/api/v1/radar/queries/{qid}")
    assert del_resp.status_code == 204
    remaining_ids = [q["id"] for q in (await client.get("/api/v1/radar/queries")).json()]
    assert qid not in remaining_ids
    assert (await client.delete(f"/api/v1/radar/queries/{qid}")).status_code == 404


# ==============================================================================
# 6. Web Console Warm Radar Palette, Cookie Probe Controls & Strict CSP Invariant
# ==============================================================================


async def test_web_console_warm_radar_and_cookie_check_controls(box):
    _, _, client = box
    resp = await client.get("/")
    assert resp.status_code == 200
    raw_bytes = resp.content
    html_text = resp.text

    # Warm #intel-sub-radar palette tokens & keyword radar inputs
    for token in (
        "#intel-sub-radar",
        "--radar-accent",
        "--radar-card",
        'id="rqKeywordsInput"',
        'id="radarPlatformPicker"',
        'id="rqIntervalInput"',
    ):
        assert token in html_text, f"Missing radar console token: {token}"

    # Cookie live-probe UI controls & result container
    for token in (
        "testConnXhs",
        "testConnDouyin",
        "testAllCookies",
        'id="cookieProbeResults"',
    ):
        assert token in html_text, f"Missing cookie probe UI control: {token}"

    # Single-script bundle, zero inline on*= event handlers, strict CSP with hash + script-src-attr 'none'
    assert raw_bytes.count(b"<script>") == 1
    assert raw_bytes.count(b"</script>") == 1
    assert not re.search(rb"\son[a-z]+\s*=", raw_bytes, re.I)

    inline_script = raw_bytes.split(b"<script>", 1)[1].split(b"</script>", 1)[0]
    expected_sig = base64.b64encode(hashlib.sha256(inline_script).digest()).decode("ascii")
    csp = resp.headers.get("content-security-policy", "")
    assert "script-src-attr 'none'" in csp
    assert f"script-src 'sha256-{expected_sig}';" in csp
