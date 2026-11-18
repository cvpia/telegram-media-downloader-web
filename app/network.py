"""Outbound network connectivity checks used by the setup wizard."""

from __future__ import annotations

import ipaddress
import json
import time

import httpx

from app.version import APP_VERSION


IP_ECHO_URLS = (
    "https://api.ipify.org?format=json",
    "https://www.cloudflare.com/cdn-cgi/trace",
    "https://ifconfig.co/json",
)


class NetworkTestError(RuntimeError):
    """Raised when the Telegram connectivity probe fails."""


def _extract_ip_response(response: httpx.Response) -> str | None:
    """Extract an IP address from common plain-text and JSON echo formats."""

    text = response.text.strip()
    candidates: list[str] = []
    content_type = response.headers.get("content-type", "")
    if "json" in content_type or text.startswith("{"):
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            for key in ("ip", "ip_addr", "address", "query"):
                value = payload.get(key)
                if isinstance(value, str):
                    candidates.append(value.strip())
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip().lower() in {"ip", "ip_addr", "address"}:
            candidates.append(value.strip())
    candidates.append(text)
    for candidate in candidates:
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            continue
    return None


async def _lookup_public_ip(
    client: httpx.AsyncClient,
    ip_urls: tuple[str, ...],
    timeout: float,
) -> tuple[str | None, int | None, str | None]:
    started = time.perf_counter()
    last_error: str | None = None
    for url in ip_urls:
        try:
            response = await client.get(url, timeout=timeout)
            if response.status_code >= 400:
                last_error = f"IP 服务返回 HTTP {response.status_code}"
                continue
            ip = _extract_ip_response(response)
            if ip:
                return ip, round((time.perf_counter() - started) * 1000), None
            last_error = "IP 服务未返回有效地址"
        except Exception as exc:
            last_error = str(exc) or exc.__class__.__name__
    return None, None, last_error


async def test_network_connection(
    proxy_url: str,
    target_url: str,
    timeout: float = 12.0,
    ip_urls: tuple[str, ...] | None = None,
) -> dict[str, object]:
    """Check Telegram reachability and report the public egress IP."""

    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            proxy=proxy_url or None,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": f"Telegram-Media-Downloader/{APP_VERSION}"},
        ) as client:
            response = await client.get(target_url)
            latency_ms = round((time.perf_counter() - started) * 1000)
            if response.status_code < 500:
                ip, ip_latency_ms, ip_error = await _lookup_public_ip(
                    client,
                    ip_urls or IP_ECHO_URLS,
                    min(timeout, 4.0),
                )
            else:
                ip, ip_latency_ms, ip_error = None, None, None
    except Exception as exc:
        mode = "代理" if proxy_url else "直连"
        raise NetworkTestError(f"{mode}网络测试失败: {exc}") from exc

    if response.status_code >= 500:
        raise NetworkTestError(f"目标服务器返回 HTTP {response.status_code}")
    return {
        "ok": True,
        "latency_ms": latency_ms,
        "status_code": response.status_code,
        "mode": "proxy" if proxy_url else "direct",
        "ip": ip,
        "ip_latency_ms": ip_latency_ms,
        "ip_error": ip_error,
    }
