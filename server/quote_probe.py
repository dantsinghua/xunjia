"""行情接入测试：换令牌并连上 WebSocket，然后关掉。

不把 cookie、sid、device_id、token 写进返回说明。不在这里常驻重连。
"""
from __future__ import annotations

import asyncio
import math
import time
from typing import Any, Callable
from contextlib import suppress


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


from collector.qb_gateway import merge_sid as _merge_sid
from server.quote_credentials import resolve_device_id
from collector import qb_ws, qb_apollo
from collector.qb_gateway import QuoteAuthenticationError


def validated_token(payload: Any) -> tuple[str, float | None]:
    """One token contract for the probe and collector; ea is epoch milliseconds."""
    token = (payload.get('t') or payload.get('token')) if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise QuoteAuthenticationError('QUOTE_TOKEN_MISSING')
    expiration = payload.get('ea')
    if expiration is None:
        return token, None
    try:
        if isinstance(expiration, bool): raise ValueError()
        deadline = float(expiration) / 1000 - 60
        if not math.isfinite(deadline): raise ValueError()
    except (ValueError, TypeError, OverflowError):
        raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRY_INVALID') from None
    if deadline <= time.time():
        raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRED')
    return token, deadline


class QuoteProtocolError(ConnectionError):
    """Sanitized protocol stage, never the remote packet body."""
    def __init__(self, code):
        self.code=code
        super().__init__(code)


def subscription_packet() -> bytes:
    groups = [f'{kind}_{broker}' for kind in (1, 5) for broker in (1, 2, 3, 6, 7, 8, 9)]
    return qb_ws.encode_packet(qb_ws.PT_EVENT, qb_ws.EV_JOIN_GROUP,
                               qb_ws.encode_join_group(groups), ack_id=1)


def checked_packet(raw: bytes) -> dict:
    packet = qb_ws.decode_packet(raw)
    if packet['type'] == 6: raise QuoteProtocolError('QUOTE_PROTOCOL_ERROR')
    if packet['type'] == 3: raise QuoteProtocolError('QUOTE_PROTOCOL_DISCONNECT')
    return packet


def quote_message(packet: dict) -> tuple[int, dict] | None:
    if packet['type'] != qb_ws.PT_EVENT or packet['eventType'] != qb_ws.EV_GROUP_MESSAGE_NOTIFICATION:
        return None
    group = qb_ws.decode_group_message(packet['data'])
    payload, kind = group['messageContent'], group['messageType']
    if not payload or kind not in (1, 5): return None
    row = qb_apollo.parse_push_quote(payload) if kind == 1 else qb_apollo.parse_push_trade(payload)
    return (kind, row) if row else None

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
        auth_task = asyncio.create_task(asyncio.to_thread(authenticate, cookie, device_id.strip()))
        try: tok = await asyncio.shield(auth_task)
        except asyncio.CancelledError:
            while not auth_task.done():
                try: await asyncio.shield(auth_task)
                except asyncio.CancelledError: continue
                except Exception: break
            with suppress(Exception, asyncio.CancelledError): auth_task.result()
            raise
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
                if received or (packet['type'] == 5 and packet['ackId'] == 1):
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


def market_connect(url: str, cookie: str, token: str, open_timeout: float):
    """按采集器同一套请求头去连。调用方负责退出上下文，测试连接不会常驻。"""
    import os
    import urllib.parse

    import websockets
    from relay.site_egress import websocket_options

    subproto = urllib.parse.quote(token, safe="")
    options = dict(
        subprotocols=[subproto],
        open_timeout=open_timeout,
        ping_interval=None,
        max_size=None,
        additional_headers={
            "Origin": "https://web.innodealing.com",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
            ),
            "Cookie": cookie,
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    )
    proxy = os.environ.get("QB_WS_PROXY")
    options.update(websocket_options(url, proxy))
    return websockets.connect(url, **options)
