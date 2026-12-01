"""QB(羿珩 DM)行情自建连接器 —— 完全脱离浏览器/篡改猴,程序直连。

链路(逆自 quote-web bundle):
  1. 登录 cookie(含 sid)+ device_id(sign 盐)由用户名密码 HTTP 登录写入 ~/.config/qb/(600)；也可沿用已保存会话
  2. POST rest.innodealing.com/onshore-auth-service/api/token/v1/web/authenticate?…&sign=
     body {"cm":{}} → 返回 {"data":{"t":<token>,"ea":<过期ms>}}
  3. 连 wss://bosh2.innodealing.com/onshore-ws-gateway-apollo,token 走 Sec-WebSocket-Protocol(subprotocol)
  4. 上行 JOIN_GROUP(protobuf {groupNames:[...]}),下行 protobuf 报价/成交帧(与旁路同构,qb_apollo 解)
直连 443，不走本机代理。凭据只读、单连接、低频。
"""
from __future__ import annotations

import json
import math
import os
import pathlib
import time
from typing import Any

import httpx

from collector.qb_ws import ORIGIN, UA
from collector.qb_sign import sign_params
from relay.site_egress import httpx_request

CFG = pathlib.Path.home() / ".config" / "qb"
API = os.environ.get("QB_API_BASE", "https://rest.innodealing.com")
WS = os.environ.get("QB_WS_URL", "wss://bosh2.innodealing.com/onshore-ws-gateway")
# QB web front-end build sent with every signed request; QB_FE_VER follows a vendor upgrade.
DEFAULT_FE_VER = "14260"
FE_VER = os.environ.get("QB_FE_VER", DEFAULT_FE_VER)


class QuoteAuthenticationError(RuntimeError):
    """The authentication response did not provide a usable market identity."""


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



def merge_sid(cookie: str, sid: str) -> str:
    """Cookie 的 sid 优先；独立 SID 只补缺，按完整 cookie 名判断。"""
    cookie, sid = cookie.strip(), sid.strip()
    if not sid or any(part.partition("=")[0].strip() == "sid" for part in cookie.split(";")):
        return cookie
    return cookie + (" " if cookie.endswith(";") else "; " if cookie else "") + "sid=" + sid


def load_creds() -> tuple[str, str]:
    from server.quote_credentials import load_for_probe
    cookie, device, sid = load_for_probe()
    cookie = merge_sid(cookie, sid)
    if not cookie or not device:
        raise ValueError("缺行情 Cookie/SID 或设备标识")
    return cookie, device


def authenticate(cookie: str, device_id: str) -> dict:
    """用 cookie 换 ws token。返回 {'t':token,'ea':过期ms,...}。"""
    params = sign_params({}, device_id, FE_VER)
    url = f"{API}/onshore-auth-service/api/token/v1/web/authenticate"
    headers = {
        "Cookie": cookie,
        "Content-Type": "application/json",
        "Origin": ORIGIN,
        "Referer": ORIGIN + "/",
        "User-Agent": UA,
    }
    url, headers, extensions = httpx_request(url, headers)
    request_options = {'extensions': extensions} if extensions else {}
    with httpx.Client(proxy=None, timeout=15, verify=True, trust_env=False) as c:
        r = c.post(url, params=params, headers=headers,
                   content=json.dumps({"cm": {}}), **request_options)
        r.raise_for_status()
        body = r.json()
    data = body.get("data") if isinstance(body, dict) else None
    if not data or not (data.get("t") or data.get("token")):
        raise QuoteAuthenticationError("authenticate 未返回 token")
    return data


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--auth-only", action="store_true", help="只验证换 token(不连 ws)")
    ap.parse_args()
    cookie, dev = load_creds()
    tok = authenticate(cookie, dev)
    t = tok.get("t") or tok.get("token")
    ea = tok.get("ea")
    print(f"✅ 换到 token(长度 {len(str(t))}),过期 ea={ea}")
    print("→ sign/cookie/device_id 全部正确,自建连接可行")


if __name__ == "__main__":
    main()
