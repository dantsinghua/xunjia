"""FIX 4.4 字节帧。先验证整帧长度和校验和，再向上层交付字段。"""
import re

_PREFIX = b'8=FIX.4.4\x019='
_TAG_BYTES = re.compile(rb'[1-9][0-9]{0,5}')


class FixProtocolError(ValueError):
    """Fixed safe code only; never include raw Logon or vendor Text."""


def encode_frame(fields, encoding, max_body, soh):
    """Produce byte-counted SOH framing; no display-pipe substitution."""
    if not isinstance(fields, (list, tuple)) or not fields or str(fields[0][0]) != '35':
        raise FixProtocolError('QT_FIX_MSGTYPE_FIRST')
    seen = set()
    body = bytearray()
    for tag, value in fields:
        tag = str(tag)
        if not re.fullmatch(r'[1-9][0-9]{0,5}', tag) or tag in seen or tag in ('8', '9', '10'):
            raise FixProtocolError('QT_FIX_TAG_INVALID')
        if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise FixProtocolError('QT_FIX_VALUE_INVALID')
        seen.add(tag)
        try:
            body.extend(tag.encode('ascii') + b'=' + value.encode(encoding) + soh)
        except (UnicodeError, LookupError):
            raise FixProtocolError('QT_FIX_ENCODING_INVALID') from None
    if not 0 < len(body) <= max_body:
        raise FixProtocolError('QT_FIX_BODY_TOO_LARGE')
    wire = _PREFIX + str(len(body)).encode() + soh + body
    return wire + b'10=' + f'{sum(wire) % 256:03d}'.encode() + soh


def feed_frames(buffer, chunk, encoding, max_body, soh):
    if not isinstance(chunk, bytes):
        raise FixProtocolError('QT_FIX_BYTES_REQUIRED')
    buffer.extend(chunk)
    if len(buffer) > max_body * 8:
        raise FixProtocolError('QT_FIX_BUFFER_LIMIT')
    messages = []
    while buffer:
        if not (buffer.startswith(_PREFIX) or _PREFIX.startswith(buffer)):
            raise FixProtocolError('QT_FIX_HEADER_INVALID')
        end = buffer.find(soh, len(_PREFIX))
        if end < 0:
            if len(buffer) > len(_PREFIX) + 8:
                raise FixProtocolError('QT_FIX_LENGTH_INVALID')
            break
        length = buffer[len(_PREFIX):end]
        if not _TAG_BYTES.fullmatch(length) or int(length) > max_body:
            raise FixProtocolError('QT_FIX_LENGTH_INVALID')
        trailer = end + 1 + int(length)
        size = trailer + 7
        if len(buffer) < size:
            break
        raw = bytes(buffer[:size])
        if raw[trailer - 1:trailer] != soh or not re.fullmatch(rb'10=[0-9]{3}\x01', raw[trailer:]):
            raise FixProtocolError('QT_FIX_TRAILER_INVALID')
        if sum(raw[:trailer]) % 256 != int(raw[trailer + 3:trailer + 6]):
            raise FixProtocolError('QT_FIX_CHECKSUM_INVALID')
        values = {}
        pairs = raw[:-1].split(soh)
        for part in pairs:
            tag, separator, value = part.partition(b'=')
            if not separator or not _TAG_BYTES.fullmatch(tag):
                raise FixProtocolError('QT_FIX_TAG_INVALID')
            key = tag.decode('ascii')
            if key in values:
                raise FixProtocolError('QT_FIX_DUPLICATE_TAG')
            try:
                decoded = value.decode(encoding)
            except UnicodeError:
                raise FixProtocolError('QT_FIX_ENCODING_INVALID') from None
            if any((ord(c) < 32 and not (key == '18026' and c in '\r\n\t')) or ord(c) == 127 for c in decoded):
                raise FixProtocolError('QT_FIX_VALUE_INVALID')
            values[key] = decoded
        # 固定前缀已验证 8、9，尾部已验证 10，只需检查第三个标签。
        if not pairs[2].startswith(b'35='):
            raise FixProtocolError('QT_FIX_FIELD_ORDER_INVALID')
        del buffer[:size]
        messages.append(values)
    return messages


def positive(value, code):
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]{0,11}', value):
        raise FixProtocolError(code)
    return int(value)
