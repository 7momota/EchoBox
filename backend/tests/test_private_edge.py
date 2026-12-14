from __future__ import annotations

import base64
import hashlib
import re
from unittest.mock import patch

import httpx
import pytest

from app.core.config import Settings
from app.core.security import MEDIA_SESSION_TTL, make_media_session_value, verify_media_session_cookie
from app.main import create_app

AUTH = {"Authorization":"Bearer edge-access-only"}
GATE = "/api/v1/settings/kf-gate"


def config(folder, **kw):
    return Settings(_env_file=None, data_dir=str(folder), app_secret="test-app-secret", access_token="edge-access-only",
                    echobox_edge=True, echobox_legacy_ota_origin="https://test.example:8000", enable_playwright=False,
                    wecom_corp_id="wwexample", wecom_agent_secret="local-test", wecom_agent_id="1001",
                    wecom_token="wecom-test", wecom_encoding_aes_key=base64.b64encode(b"A"*32).decode()[:-1], **kw)


@pytest.fixture
async def edge(tmp_path):
    app=create_app(config(tmp_path))
    c=app.state.container
    await c.db.init()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app,client=("172.16.0.1",8080)),
                                     base_url="https://edge") as client:
            yield c,client
    finally:
        await c.db.close()


async def test_gateway_csp_and_private_health(edge):
    c,client=edge
    assert (await client.get("/docs")).status_code==404
    assert set((await client.get("/health")).json())=={"status","version","ui_hash"}
    assert "worker_active" in (await client.get("/health", headers=AUTH)).json()
    page=await client.get("/")
    policy=page.headers["content-security-policy"]
    assert "'unsafe-eval'" not in policy and "frame-ancestors 'none'" in policy
    assert page.headers["x-frame-options"]=="DENY"
    assert not re.search(r'\son(?:click|change|keydown)=',page.text)
    assert 'data-ota-local="1" hidden' in page.text
    script=page.content.split(b"<script>")[1].split(b"</script>")[0]
    assert "'sha256-"+base64.b64encode(hashlib.sha256(script).digest()).decode()+"'" in policy
    assert 'const Inquiry =' in page.text and 'const Privacy =' in page.text
    assert 'localStorage.setItem(\'echobox_access_token\'' not in page.text
    assert (await client.post("/webhooks/wecom",params={"nonce":"x","timestamp":1,"msg_signature":"0"*40})).status_code==403
    assert (await client.post("/webhooks/wecom-kf",params={"nonce":"x","timestamp":1,"msg_signature":"异常"})).status_code==403
    assert (await client.post("/api/v1/settings/session",params={"token":c.settings.access_token})).status_code==401
    with pytest.raises(RuntimeError):
        create_app(Settings(_env_file=None,echobox_edge=True))
    with pytest.raises(RuntimeError):
        create_app(Settings(_env_file=None,echobox_edge=True,
                            access_token="change-me-to-a-strong-random-token",
                            app_secret="change-me-to-a-32-char-random-secret"))


async def test_media_server_expiry_and_rotation(edge):
    c,client=edge
    session=await client.post("/api/v1/settings/session",headers=AUTH)
    for term in ("HttpOnly","Secure","SameSite=strict","Path=/api/v1/"):
        assert term in session.headers["set-cookie"]
    assert "no-store" in session.headers["cache-control"]
    cookie=session.cookies["echobox_session"]
    assert verify_media_session_cookie(cookie,c.settings)
    assert cookie!=make_media_session_value(c.settings)
    for invalid in ("中文",cookie[:50],"",None,cookie+"a","x.y.z","9"*500):
        assert not verify_media_session_cookie(invalid,c.settings)
    with patch("app.core.security.time.time",return_value=int(cookie.split(".")[0])+1):
        assert not verify_media_session_cookie(cookie,c.settings)
    assert MEDIA_SESSION_TTL<86400
    c.settings.access_token="updated"
    assert not verify_media_session_cookie(cookie,c.settings)
    assert (await client.get("/api/v1/settings/backups/nonexistent")).status_code==401
    assert (await client.post("/api/v1/settings/logout")).status_code==200


async def test_legacy_ota_and_private_publish(edge):
    c,client=edge
    args=dict(headers=AUTH,data={"version_code":"7","version_name":"4.4.0"},
              files={"file":("EchoBox-v4.4.0.apk",b"PK\x03\x04"+b"0"*4096)})
    publish="/api/v1/app/release"
    assert (await client.post(publish,**args)).status_code==403
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client._transport.app),
                                 base_url="http://loop") as local:
        assert (await local.post(publish,**args)).status_code==201
        assert (await local.post(publish,**args)).status_code==409
    version="/api/v1/app/version"
    result=(await client.get(version,headers=AUTH,params={"current_version_code":7})).json()
    assert not result["has_update"] and result["download_url"].startswith("/api/v1/app/apk/")
    assert (await client.get(version)).status_code==401
    for offered in range(7):
        profile=(await client.get(version,headers={**AUTH,"x-echobox-legacy":"1","host":"untrusted.invalid"},
                                  params={"current_version_code":offered})).json()
        assert profile["has_update"] and profile["version_code"]==7 and profile["force_update"] is False
        expected="https://test.example:8000" if offered in (5,6) else ""
        assert profile["download_url"]==expected+result["download_url"]
        payload=(await client.get(profile["download_url"],headers=AUTH)).content
        assert hashlib.sha256(payload).hexdigest()==result["sha256"]


async def test_kf_binding_never_auto_confirms_or_leaks(edge):
    c,client=edge
    gate=c.settings_service.kf_gate
    assert gate.mode=="paired"
    assert (await client.get(GATE)).status_code==401
    assert (await client.post(GATE,json={"action":"issue"})).status_code==401
    def message(user,text="普通材料"):
        return {"external_userid":user,"origin":3,"msgtype":"text","text":{"content":text}}
    await gate.preserve("existing-sender-001")
    assert await gate.allow_message(message("existing-sender-001"))
    assert not await gate.allow_message(message("untrusted"))
    assert not await gate.allow_message(message(""))
    code=(await client.post(GATE,headers=AUTH,json={"action":"issue"})).json()["code"]
    assert not await gate.allow_message({**message("new-sender",code),"origin":5})
    assert not (await gate.status())["pending"]
    assert not await gate.allow_message(message("new-sender",code))
    assert not await gate.allow_message(message("new-sender"))
    info=(await client.get(GATE,headers=AUTH)).json()
    assert info["pending"] and len(info["members"])==1
    assert "existing-sender" not in str(info) and "new-sender" not in str(info) and code not in str(info)
    assert not await gate.allow_message(message("other",code))
    assert (await gate.status())["pending"]==info["pending"]
    assert (await client.post(GATE,headers=AUTH,json={"action":"confirm","member":"bad"})).status_code==409
    confirm={"action":"confirm","member":info["pending"]}
    assert (await client.post(GATE,headers=AUTH,json=confirm)).status_code==200
    assert (await client.post(GATE,headers=AUTH,json=confirm)).status_code==409
    assert await gate.allow_message(message("new-sender"))
    assert not await gate.allow_message(message("new-sender",code))
    assert not await gate.allow_message(message("other"))
    c.settings_service.invalidate_cache()
    assert len((await gate.status())["members"])==2
    remove={"action":"remove","member":info["pending"]}
    assert (await client.post(GATE,headers=AUTH,json=remove)).status_code==200
    assert not await gate.allow_message(message("new-sender"))
    remove["member"]=info["members"][0]["id"]
    assert (await client.post(GATE,headers=AUTH,json=remove)).status_code==409
    other=(await gate.edit("issue"))["code"]
    gate._until=0
    assert not await gate.allow_message(message("late",other))
    assert not (await gate.status())["pending"]
    c.settings.wecom_kf_allowed_external_userids="specified"
    assert (await gate.status())=={"mode":"configured"}
    assert (await client.post(GATE,headers=AUTH,json={"action":"issue"})).status_code==409

async def test_cookie_cannot_authorize_exports_installs_or_api_requests(edge):
    _, client = edge
    assert (await client.post("/api/v1/settings/session",headers=AUTH)).status_code == 200
    denied = ["/collections/export/all", "/collections/any/export",
              "/intelligence/dossiers/any/export", "/settings/backups/none",
              "/app/apk/latest","/app/apk/sample.apk","/items","/inquiries"]
    for path in denied:
        assert (await client.get("/api/v1"+path)).status_code == 401, path
    media="/api/v1/media/nothing.png"
    assert (await client.get(media,headers={"Authorization":"Bearer invalid"})).status_code == 401
    assert (await client.get(media)).status_code != 401
    await client.post("/api/v1/settings/logout")
    assert (await client.get(media)).status_code == 401


async def test_disable_sqlite_mapping(tmp_path):
    app = create_app(config(tmp_path, sqlite_mmap_mb=0))
    db = app.state.container.db
    await db.init()
    async with db.connect() as con:
        row = await (await con.execute("PRAGMA mmap_size")).fetchone()
        assert row is None or not row[0]
    await db.close()

async def test_public_card_links_preserve_config_but_never_include_a_login(edge):
    c, _ = edge
    root = "https://test.example:8000/"
    assert c.settings.card_link() == root
    assert c.settings.card_link("http://127.0.0.1:8000/") == root
    assert c.settings.card_link("http://test.example:8000/x?id=42") == root + "x?id=42"
    assert c.settings.card_link("https://custom.example/summary#today") == "https://custom.example/summary#today"
    for bad in ["http://external.example/", "https://x:y@test.example/", "javascript:alert(1)",
                root+"?token=old", root+"#token=old", root+"?t=edge-access-only", root+"?t=edge%2Daccess-only"]:
        assert c.settings.card_link(bad) == root
    source = {"wecom_push_url":"http://127.0.0.1:8000/#token=old", "daily_hour":15}
    await c.settings_service._set_raw("digest_schedule", source, is_secret=False)
    computed = await c.settings_service.get_digest_schedule()
    assert computed["wecom_push_url"] == root and computed["daily_hour"] == 15
    assert await c.settings_service._get_raw("digest_schedule") == source


async def test_device_pair_code_single_use_and_lockout(edge):
    c, client = edge
    assert (await client.post("/api/v1/settings/pair", json={"action": "issue"})).status_code == 401
    issued = (await client.post("/api/v1/settings/pair", headers=AUTH, json={"action": "issue"})).json()
    assert issued["active"] and len(issued["code"]) == 9 and "-" in issued["code"]

    # Wrong code fails; valid code succeeds once and is consumed immediately
    assert (await client.post("/api/v1/settings/pair/claim", json={"code": "XXXX-YYYY"})).status_code == 401
    ok_resp = await client.post("/api/v1/settings/pair/claim", json={"code": issued["code"].lower()})
    assert ok_resp.status_code == 200
    assert ok_resp.json()["access_token"] == c.settings.access_token
    assert "no-store" in ok_resp.headers["cache-control"]
    assert (await client.post("/api/v1/settings/pair/claim", json={"code": issued["code"]})).status_code == 401

    # Brute-force lockout after 5 failed attempts invalidates active code
    issued2 = (await client.post("/api/v1/settings/pair", headers=AUTH, json={"action": "issue"})).json()
    for _ in range(5):
        assert (await client.post("/api/v1/settings/pair/claim", json={"code": "AAAA-BBBB"})).status_code == 401
    assert (await client.post("/api/v1/settings/pair/claim", json={"code": issued2["code"]})).status_code == 401

    # Cancel immediately revokes active code
    issued3 = (await client.post("/api/v1/settings/pair", headers=AUTH, json={"action": "issue"})).json()
    assert (await client.post("/api/v1/settings/pair", headers=AUTH, json={"action": "cancel"})).json()["active"] is False
    assert (await client.post("/api/v1/settings/pair/claim", json={"code": issued3["code"]})).status_code == 401
