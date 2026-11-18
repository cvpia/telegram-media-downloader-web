from __future__ import annotations

import json

import pytest

from app import network


class FakeResponse:
    def __init__(self, status_code: int, body: str, content_type: str):
        self.status_code = status_code
        self.text = body
        self.headers = {"content-type": content_type}


class FakeClient:
    def __init__(self, responses: dict[str, FakeResponse], proxy: str | None):
        self.responses = responses
        self.proxy = proxy
        self.urls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def get(self, url: str, timeout: float | None = None):
        self.urls.append(url)
        return self.responses[url]


@pytest.mark.asyncio
async def test_network_probe_reports_public_ip(monkeypatch):
    responses = {
        "https://telegram.test": FakeResponse(200, "{}", "application/json"),
        "https://ip.test": FakeResponse(
            200,
            json.dumps({"ip": "203.0.113.42"}),
            "application/json",
        ),
    }
    created: list[FakeClient] = []

    def fake_client(**kwargs):
        client = FakeClient(responses, kwargs.get("proxy"))
        created.append(client)
        return client

    monkeypatch.setattr(network.httpx, "AsyncClient", fake_client)
    result = await network.test_network_connection(
        "socks5://127.0.0.1:1080",
        "https://telegram.test",
        ip_urls=("https://ip.test",),
    )

    assert result["ok"] is True
    assert result["mode"] == "proxy"
    assert result["ip"] == "203.0.113.42"
    assert result["ip_error"] is None
    assert created[0].proxy == "socks5://127.0.0.1:1080"
    assert created[0].urls == ["https://telegram.test", "https://ip.test"]


@pytest.mark.asyncio
async def test_network_probe_falls_back_between_ip_services(monkeypatch):
    responses = {
        "https://telegram.test": FakeResponse(200, "{}", "application/json"),
        "https://bad-ip.test": FakeResponse(503, "down", "text/plain"),
        "https://trace-ip.test": FakeResponse(
            200,
            "fl=abc\nip=198.51.100.17\nloc=HK\n",
            "text/plain",
        ),
    }

    def fake_client(**kwargs):
        return FakeClient(responses, kwargs.get("proxy"))

    monkeypatch.setattr(network.httpx, "AsyncClient", fake_client)
    result = await network.test_network_connection(
        "",
        "https://telegram.test",
        ip_urls=("https://bad-ip.test", "https://trace-ip.test"),
    )

    assert result["mode"] == "direct"
    assert result["ip"] == "198.51.100.17"
    assert result["ip_latency_ms"] is not None


@pytest.mark.asyncio
async def test_network_probe_keeps_success_when_ip_lookup_fails(monkeypatch):
    responses = {
        "https://telegram.test": FakeResponse(200, "{}", "application/json"),
        "https://ip.test": FakeResponse(200, "<html>no ip</html>", "text/html"),
    }

    def fake_client(**kwargs):
        return FakeClient(responses, kwargs.get("proxy"))

    monkeypatch.setattr(network.httpx, "AsyncClient", fake_client)
    result = await network.test_network_connection(
        "",
        "https://telegram.test",
        ip_urls=("https://ip.test",),
    )

    assert result["ok"] is True
    assert result["ip"] is None
    assert result["ip_error"] == "IP 服务未返回有效地址"
