"""Keep HTTP fixture tests independent of public DNS and local proxy configuration."""
import asyncio
import ipaddress
import socket

import pytest


@pytest.fixture(autouse=True)
async def fixture_dns(request, monkeypatch):
    if "respx_mock" not in request.fixturenames and request.node.name not in {
        "test_v4_signal_radar_rss_atom_xxe_ssrf_and_304",
        "test_audit_p0_security_media_cookie_and_ssrf",
    }:
        return
    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo

    async def resolve(host, port, *args, **kwargs):
        if port is not None:
            return await original(host, port, *args, **kwargs)
        address = str(ipaddress.IPv4Address(bytes([8, 8, 8, 8])))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    monkeypatch.setattr(loop, "getaddrinfo", resolve)
