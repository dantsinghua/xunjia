"""QB(羿珩 DM)onshore-ws-gateway-apollo 自定义 ws 协议 —— packet 编解码 + 订阅。

逆自 quote-web SharedWorker(97302 chunk):
Packet(protobuf):
  field1 tag8  int32   type       # e8: PONG=0 PING=1 CONNECT=2 DISCONNECT=3 EVENT=4 ACK=5 ERROR=6
  field2 tag16 uint32  eventType  # I.b 事件枚举(NONE=0, CONNECT_NOTIFICATION/GROUP_MESSAGE_*/JOIN_GROUP…数值待实连确认)
  field3 tag26 bytes   data       # 载荷(JoinGroupRequest / 各 Notification 的 protobuf)
  field4 tag32 uint64  ackId      # "0"=无 ack
JoinGroupRequest(protobuf): field1 tag10 repeated string groupNames
CONNECT_NOTIFICATION 的 data 为 zlib 压缩;GROUP_MESSAGE_* 的 data 内层 messageContent 即旁路已解的报价/成交 protobuf。
握手:url = base?terminalType=1&timestamp=<ms>&sign=md5("1"+ms+token);token 走 Sec-WebSocket-Protocol。
"""
from __future__ import annotations

import hashlib
import time
from urllib.parse import quote


# ---------------- protobuf 最小编解码 ----------------
def _varint(v: int) -> bytes:
    out = b""
    while True:
        b = v & 0x7F
        v >>= 7
        out += bytes([b | 0x80]) if v else bytes([b])
        if not v:
            return out


def encode_packet(ptype: int, event_type: int = 0, data: bytes = b"", ack_id: int = 0) -> bytes:
    out = b""
    if ptype:
        out += _varint(8) + _varint(ptype)          # field1 int32
    if event_type:
        out += _varint(16) + _varint(event_type)     # field2 uint32
    if data:
        out += _varint(26) + _varint(len(data)) + data  # field3 bytes
    if ack_id:
        out += _varint(32) + _varint(ack_id)          # field4 uint64
    return out


def encode_join_group(group_names: list[str]) -> bytes:
    out = b""
    for g in group_names:
        gb = g.encode("utf-8")
        out += _varint(10) + _varint(len(gb)) + gb    # field1 repeated string
    return out


def _read_varint(b: bytes, i: int) -> tuple[int, int]:
    r = s = 0
    while True:
        x = b[i]; i += 1
        r |= (x & 0x7F) << s
        if x < 0x80:
            return r, i
        s += 7


def _wire_fields(data, byte_fields):
    """网关只读取 varint 与指定的字节字段。其他 wire type 终止当前消息。"""
    i = 0
    while i < len(data):
        key, i = _read_varint(data, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _read_varint(data, i)
            yield field, wire, value
        elif wire == 2:
            size, i = _read_varint(data, i)
            if field in byte_fields:
                yield field, wire, data[i:i + size]
            i += size
        else:
            break


def decode_packet(b: bytes) -> dict:
    result = {"type": 0, "eventType": 0, "data": b"", "ackId": 0}
    for field, wire, value in _wire_fields(b, (3,)):
        name = {1: "type", 2: "eventType"}.get(field, "ackId") if wire == 0 else "data"
        result[name] = value
    return result


# ---------------- 握手 ----------------
ORIGIN = "https://web.innodealing.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36")
# Quote/trade frames are a few KB of protobuf; this bounds one hostile or broken frame.
MAX_FRAME_BYTES = 8 * 1024 * 1024
# Application PING period; a connection silent for STALL_HEARTBEATS periods is dead.
HEARTBEAT_SECONDS = 20
STALL_HEARTBEATS = 3


def ws_connect_options(cookie, token, timeout, *, user_agent=UA):
    return dict(subprotocols=[quote(token, safe="")], open_timeout=timeout, ping_interval=None,
                max_size=MAX_FRAME_BYTES, additional_headers={"Origin": ORIGIN, "User-Agent": user_agent,
                                                  "Cookie": cookie, "Accept-Language": "zh-CN,zh;q=0.9"})


def market_connect(url: str, cookie: str, token: str, open_timeout: float):
    """按采集器同一套请求头去连。调用方负责退出上下文，测试连接不会常驻。"""
    import os

    import websockets
    from relay.site_egress import websocket_options

    options = ws_connect_options(cookie, token, open_timeout)
    proxy = os.environ.get("QB_WS_PROXY")
    options.update(websocket_options(url, proxy))
    return websockets.connect(url, **options)


PING, EVENT = 1, 4


def ws_url(base: str, token: str) -> str:
    ms = int(time.time() * 1000)
    sign = hashlib.md5(f"1{ms}{token}".encode()).hexdigest()
    return f"{base}?terminalType=1&timestamp={ms}&sign={sign}"


# ---------------- 事件枚举(I.b) ----------------
EV_CONNECT_NOTIFICATION = 7
EV_JOIN_GROUP = 8
EV_LEAVE_GROUP = 9
EV_GROUP_MESSAGE_NOTIFICATION = 16
# packet type(e8)
PT_PONG, PT_PING, PT_DISCONNECT, PT_EVENT, PT_ACK, PT_ERROR = 0, 1, 3, 4, 5, 6


def decode_group_message(data: bytes) -> dict:
    """GroupMessageNotification: f3(tag26) groupName, f4(tag32) messageType, f5(tag42) messageContent bytes。"""
    result = {"groupName": "", "messageType": 0, "messageContent": b""}
    for field, wire, value in _wire_fields(data, (3, 5)):
        if wire == 0 and field == 4:
            result["messageType"] = value
        elif wire == 2 and field == 3:
            result["groupName"] = value.decode("utf-8", "replace")
        elif wire == 2:
            result["messageContent"] = value
    return result


# QB broker ids subscribed by default (quote group 1_<id>, trade group 5_<id>).
DEFAULT_BROKERS = (1, 2, 3, 6, 7, 8, 9)


def quote_groups(brokers=DEFAULT_BROKERS) -> list[str]:
    return [f'{kind}_{broker}' for kind in (1, 5) for broker in brokers]


def join_packet(groups: list[str]) -> bytes:
    return encode_packet(PT_EVENT, EV_JOIN_GROUP, encode_join_group(groups), ack_id=1)


def subscription_packet() -> bytes:
    return join_packet(quote_groups())


class QuoteProtocolError(ConnectionError):
    """Sanitized protocol stage, never the remote packet body."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def checked_packet(raw: bytes) -> dict:
    packet = decode_packet(raw)
    if packet['type'] == PT_ERROR:
        raise QuoteProtocolError('QUOTE_PROTOCOL_ERROR')
    if packet['type'] == PT_DISCONNECT:
        raise QuoteProtocolError('QUOTE_PROTOCOL_DISCONNECT')
    return packet


def quote_message(packet: dict) -> tuple[int, dict] | None:
    if packet['type'] != PT_EVENT or packet['eventType'] != EV_GROUP_MESSAGE_NOTIFICATION:
        return None
    group = decode_group_message(packet['data'])
    payload, kind = group['messageContent'], group['messageType']
    if not payload:
        return None
    from collector.qb_apollo import parse_group_payload
    row = parse_group_payload(kind, payload)
    return (kind, row) if row else None
