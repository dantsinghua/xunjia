"""FIX 4.4 字节帧。先验证整帧长度和校验和，再向上层交付字段。"""
import re

_PREFIX = b'8=FIX.4.4\x019='
_TAG_BYTES = re.compile(rb'[1-9][0-9]{0,5}')


class FixProtocolError(ValueError):
    """Fixed safe code only; never include raw Logon or vendor Text."""


def _group(delimiter, *members, nested=()):
    return delimiter, frozenset((delimiter, *members, *nested)), frozenset(nested)


# FIX 4.4 repeating groups that may appear in session messages or a Quote (35=S):
# NoXXX count tag -> (first member tag, member tags, nested count tags). QTrade's
# manual defines no group among its dialogue-quote fields; these keep a standard
# group from colliding with, or overwriting, top-level business fields.
REPEATING_GROUPS = {
    '627': _group('628', '629', '630'),                                   # NoHops
    '453': _group('448', '447', '452', nested=('802',)),                  # NoPartyIDs
    '802': _group('523', '803'),                                          # NoPartySubIDs
    '539': _group('524', '525', '538', nested=('804',)),                  # NoNestedPartyIDs
    '804': _group('545', '805'),                                          # NoNestedPartySubIDs
    '454': _group('455', '456'),                                          # NoSecurityAltID
    '864': _group('865', '866', '867', '868'),                            # NoEvents
    '735': _group('695'),                                                 # NoQuoteQualifiers
    '232': _group('233', '234'),                                          # NoStipulations
    '683': _group('688', '689'),                                          # NoLegStipulations
    '604': _group('605', '606'),                                          # NoLegSecurityAltID
    '457': _group('458', '459'),                                          # NoUnderlyingSecurityAltID
    '887': _group('888', '889'),                                          # NoUnderlyingStips
    '555': _group('600', '601', '602', '603', '607', '608', '609', '764', '610', '611', '248', '249',
                  '250', '251', '252', '253', '257', '599', '596', '597', '598', '254', '612', '942',
                  '613', '614', '615', '616', '617', '620', '623', '624', '556', '740', '739', '955',
                  '956', '687', '690', '564', '565', '654', '566', '587', '588', '686', '681', '684',
                  '676', '677', '678', '679', '680', nested=('604', '683', '539')),  # NoLegs
    '711': _group('311', '312', '309', '305', '462', '463', '310', '763', '313', '542', '241', '242',
                  '243', '244', '245', '246', '256', '595', '592', '593', '594', '247', '316', '941',
                  '317', '436', '435', '308', '306', '307', '318', '879', '810', '882', '883', '884',
                  '885', '886', nested=('457', '887')),                    # NoUnderlyings
}
MAX_GROUP_ENTRIES = 256


def _parse_group(pairs, index, count_tag, depth):
    """Read one NoXXX group starting at pairs[index]; return (entries, next_index)."""
    count = positive(pairs[index - 1][1], 'QT_FIX_GROUP_COUNT_INVALID') if pairs[index - 1][1] != '0' else 0
    if count > MAX_GROUP_ENTRIES or depth > 3:
        raise FixProtocolError('QT_FIX_GROUP_COUNT_INVALID')
    delimiter, members, nested = REPEATING_GROUPS[count_tag]
    entries = []
    while index < len(pairs) and pairs[index][0] in members:
        key, value = pairs[index]
        if key == delimiter:
            entries.append({})
        elif not entries:
            raise FixProtocolError('QT_FIX_GROUP_ORDER_INVALID')
        entry = entries[-1]
        if key in entry:
            raise FixProtocolError('QT_FIX_DUPLICATE_TAG')
        index += 1
        if key in nested:
            entry[key], index = _parse_group(pairs, index, key, depth + 1)
        else:
            entry[key] = value
    if len(entries) != count:
        raise FixProtocolError('QT_FIX_GROUP_COUNT_INVALID')
    return entries, index


def _fields(pairs):
    """Top-level tags must be unique; a standard group becomes a list of entries."""
    values = {}
    index = 0
    while index < len(pairs):
        key, value = pairs[index]
        if key in values:
            raise FixProtocolError('QT_FIX_DUPLICATE_TAG')
        index += 1
        if key in REPEATING_GROUPS:
            values[key], index = _parse_group(pairs, index, key, 1)
        else:
            values[key] = value
    return values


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
        decoded_pairs = []
        pairs = raw[:-1].split(soh)
        for part in pairs:
            tag, separator, value = part.partition(b'=')
            if not separator or not _TAG_BYTES.fullmatch(tag):
                raise FixProtocolError('QT_FIX_TAG_INVALID')
            key = tag.decode('ascii')
            try:
                decoded = value.decode(encoding)
            except UnicodeError:
                raise FixProtocolError('QT_FIX_ENCODING_INVALID') from None
            if any((ord(c) < 32 and not (key == '18026' and c in '\r\n\t')) or ord(c) == 127 for c in decoded):
                raise FixProtocolError('QT_FIX_VALUE_INVALID')
            decoded_pairs.append((key, decoded))
        # 固定前缀已验证 8、9，尾部已验证 10，只需检查第三个标签。
        if not pairs[2].startswith(b'35='):
            raise FixProtocolError('QT_FIX_FIELD_ORDER_INVALID')
        values = _fields(decoded_pairs)
        del buffer[:size]
        messages.append(values)
    return messages


def positive(value, code):
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]{0,11}', value):
        raise FixProtocolError(code)
    return int(value)
