"""行情接入测试：换令牌并连上 WebSocket，然后关掉。

不把 cookie、sid、device_id、token 写进返回说明。不在这里常驻重连。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable
from collector import qb_ws, qb_apollo
from collector.qb_gateway import QuoteAuthenticationError, merge_sid as _merge_sid, validated_token
from collector.qb_ws import QuoteProtocolError, checked_packet, market_connect, quote_message, subscription_packet
from server.quote_credentials import resolve_device_id
from server.quote_io import run_quote_io


def _auth_note(exc: BaseException) -> str:
    """网络失败不要说成凭据错误。说明里不带异常原文，避免把地址或令牌带出去。"""
    name = type(exc).__name__
    text = str(exc).lower()
    network = name in {
        "ConnectTimeout", "ConnectError", "ReadTimeout", "WriteTimeout",
        "PoolTimeout", "ProxyError", "TimeoutException", "NetworkError",
    }
    if network or "timed out" in text or "proxy" in text or "connect" in text:
        return "连不上行情认证服务。请检查到 rest.innodealing.com:443 的网络。"
    return "换令牌失败，请检查 Cookie、SID 和设备标识"


async def probe_quote(
    *,
    creds: Callable[[], tuple[str, str, str]],
    authenticate: Callable[[str, str], dict],
    connect: Callable[..., Any],
    ws_url: Callable[[str, str], str],
    ws_base: str,
    timeout_s: float = 8,
) -> dict[str, Any]:
    """creds 返回 cookie、device_id、sid。connect 是 websockets.connect。"""
    cookie, device_id, sid = creds()
    cookie = _merge_sid(cookie.strip(), sid.strip())
    try:
        device_id = resolve_device_id(cookie, device_id)
    except ValueError as exc:
        return {"ok": False, "wss_open": False, "code": "QUOTE_DEVICE_MISMATCH", "note": str(exc)}
    if not cookie or not device_id.strip():
        return {"ok": False, "wss_open": False, "code": "QUOTE_CONFIG_INCOMPLETE", "note": "请先填写 Cookie 和设备标识"}
    try:
        tok = await run_quote_io(authenticate, cookie, device_id.strip())
    except Exception as exc:
        import httpx
        network = isinstance(exc,(httpx.TransportError,TimeoutError,ConnectionError)) or (
            isinstance(exc,httpx.HTTPStatusError) and (exc.response.status_code>=500 or exc.response.status_code==429))
        code = 'QUOTE_TOKEN_NETWORK_FAILED' if network else 'QUOTE_TOKEN_MISSING' if isinstance(exc,QuoteAuthenticationError) else 'QUOTE_AUTH_REJECTED'
        return {"ok": False, "wss_open": False, "code": code,
                "note": "行情认证服务暂不可用，请检查网络后重试" if network else _auth_note(exc)}
    try:
        token, deadline = validated_token(tok)
    except QuoteAuthenticationError as exc:
        return {"ok": False, "wss_open": False, "code": str(exc), "note": "行情令牌无效或已进入刷新窗口，请重新登录后重试"}
    url = ws_url(ws_base, token)
    opened = False
    try:
        async with connect(url, cookie, token, timeout_s) as ws:
            opened = True
            await asyncio.wait_for(ws.send(subscription_packet()), timeout=timeout_s)
            end = asyncio.get_running_loop().time() + timeout_s
            while True:
                remaining = end - asyncio.get_running_loop().time()
                if deadline is not None and time.time() >= deadline:
                    return {"ok": False, "wss_open": True, "code": "QUOTE_TOKEN_EXPIRED", "note": "行情令牌已进入刷新窗口"}
                if remaining <= 0: break
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except asyncio.TimeoutError: break
                if deadline is not None and time.time() >= deadline:
                    return {"ok": False, "wss_open": True, "code": "QUOTE_TOKEN_EXPIRED", "note": "行情令牌已进入刷新窗口"}
                if not isinstance(raw, bytes): continue
                try:
                    packet = checked_packet(raw)
                    received = quote_message(packet) is not None
                except (ValueError, TypeError, IndexError, KeyError, OverflowError):
                    continue
                if received or (packet['type'] == qb_ws.PT_ACK and packet['ackId'] == 1):
                    return {"ok": True, "wss_open": True, "subscribed": True,
                            "data_received": received, "code": "QUOTE_DATA_RECEIVED" if received else "QUOTE_SUBSCRIBED",
                            "note": "已收到有效行情推送；测试不入库" if received else "订阅已确认，尚未收到行情数据"}
            return {"ok": False, "wss_open": True, "subscribed": False, "data_received": False,
                    "code": "QUOTE_SUBSCRIPTION_UNCONFIRMED", "note": "连接已建立并发出订阅，尚未确认订阅或收到有效行情"}
    except QuoteProtocolError as exc:
        return {"ok": False, "wss_open": False, "code": str(exc), "note": "行情协议拒绝或断开，订阅测试未通过"}
    except Exception:
        if opened:
            return {"ok": False, "wss_open": False, "code": "QUOTE_WS_DISCONNECTED", "note": "行情 WebSocket 握手后已断开，未通过测试"}
        return {"ok": False, "wss_open": False, "code": "QUOTE_WS_CONNECT_FAILED", "note": "WebSocket 没有连上"}
