"""Ed25519 signatures over a bundle's SHA256SUMS.txt, verified with the standard library.

The installer may run on the bundled CPython before any wheel is installed, so
verification uses the RFC 8032 reference arithmetic instead of `cryptography`.
Signing happens only on build machines, which have `cryptography` installed.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import stat

SIGNATURE_FILE = 'config/RELEASE-SIGNATURE.json'
ANCHOR_FILE = 'config/release-signing.pub'
_SPKI_PREFIX = bytes.fromhex('302a300506032b6570032100')

_P = 2 ** 255 - 19
_Q = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


class SignatureError(ValueError):
    pass


def _add(a, b):
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    k = (y1 - x1) * (y2 - x2) % _P
    l = (y1 + x1) * (y2 + x2) % _P
    m = 2 * t1 * t2 * _D % _P
    n = 2 * z1 * z2 % _P
    e, f, g, h = l - k, n - m, n + m, l + k
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _multiply(scalar, point):
    result = (0, 1, 1, 0)
    while scalar:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _equal(a, b):
    return (a[0] * b[2] - b[0] * a[2]) % _P == 0 and (a[1] * b[2] - b[1] * a[2]) % _P == 0


def _recover_x(y, sign):
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


def _decompress(data):
    if len(data) != 32:
        return None
    y = int.from_bytes(data, 'little')
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    return None if x is None else (x, y, 1, x * y % _P)


_GY = 4 * pow(5, _P - 2, _P) % _P
_G = (_recover_x(_GY, 0), _GY, 1, _recover_x(_GY, 0) * _GY % _P)


def verify_raw(public, message, signature):
    if len(public) != 32 or len(signature) != 64:
        return False
    point = _decompress(public)
    r = _decompress(signature[:32])
    s = int.from_bytes(signature[32:], 'little')
    if point is None or r is None or s >= _Q:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public + message).digest(), 'little') % _Q
    return _equal(_multiply(s, _G), _add(r, _multiply(h, point)))


def public_key_bytes(pem):
    """Raw 32-byte key from an Ed25519 SubjectPublicKeyInfo PEM."""
    try:
        text = pem.decode('ascii') if isinstance(pem, bytes) else pem
        lines = [line.strip() for line in text.strip().splitlines()]
        if lines[0] != '-----BEGIN PUBLIC KEY-----' or lines[-1] != '-----END PUBLIC KEY-----':
            raise ValueError()
        der = base64.b64decode(''.join(lines[1:-1]), validate=True)
    except (ValueError, UnicodeError, IndexError):
        raise SignatureError('BUNDLE_SIGNING_KEY_INVALID') from None
    if len(der) != 44 or not der.startswith(_SPKI_PREFIX):
        raise SignatureError('BUNDLE_SIGNING_KEY_INVALID')
    return der[12:]


def trust_anchor(prefix):
    """Operator-provisioned public key; None while the site has not opted in."""
    path = Path(prefix) / ANCHOR_FILE
    if not os.path.lexists(path):
        return None
    if path.parent.resolve()!=path.parent:
        raise SignatureError('BUNDLE_SIGNING_ANCHOR_UNSAFE')
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'rb') as source:
            info=os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_size>4096
                    or (Path(prefix)/'.business').is_dir() and info.st_uid!=0):
                raise SignatureError('BUNDLE_SIGNING_ANCHOR_UNSAFE')
            return source.read(4097)
    except OSError:
        raise SignatureError('BUNDLE_SIGNING_ANCHOR_UNSAFE') from None


def signature_record(sums, signature):
    return {'schema': 1, 'algorithm': 'Ed25519', 'signed': 'SHA256SUMS.txt',
            'sha256sums_sha256': hashlib.sha256(sums).hexdigest(),
            'signature': base64.b64encode(signature).decode('ascii')}


def sign_bundle(root, private_pem, *, password=None):
    """Write config/RELEASE-SIGNATURE.json for root/SHA256SUMS.txt (build machines only)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = serialization.load_pem_private_key(private_pem, password=password)
    if not isinstance(key, Ed25519PrivateKey):
        raise SignatureError('BUNDLE_SIGNING_KEY_INVALID')
    root = Path(root)
    sums = (root / 'SHA256SUMS.txt').read_bytes()
    record = signature_record(sums, key.sign(sums))
    target = root / SIGNATURE_FILE
    target.write_text(json.dumps(record, sort_keys=True) + '\n', encoding='ascii')
    target.chmod(0o644)
    return record


def verify_bundle_signature(root, anchor):
    """Verify root's signature with the anchor PEM; unsigned or tampered bundles are refused."""
    root = Path(root)
    path = root / SIGNATURE_FILE
    if not path.is_file() or path.is_symlink():
        raise SignatureError('BUNDLE_SIGNATURE_REQUIRED')
    try:
        record = json.loads(path.read_text(encoding='ascii'))
        signature = base64.b64decode(record['signature'], validate=True)
        valid_record = (isinstance(record, dict) and record.get('schema') == 1
                        and record.get('algorithm') == 'Ed25519' and record.get('signed') == 'SHA256SUMS.txt')
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        raise SignatureError('BUNDLE_SIGNATURE_INVALID') from None
    sums = (root / 'SHA256SUMS.txt').read_bytes()
    if (not valid_record or record.get('sha256sums_sha256') != hashlib.sha256(sums).hexdigest()
            or not verify_raw(public_key_bytes(anchor), sums, signature)):
        raise SignatureError('BUNDLE_SIGNATURE_INVALID')
    return {'signature': 'verified', 'public_key_sha256': hashlib.sha256(public_key_bytes(anchor)).hexdigest()}


def check_bundle(root, prefix):
    anchor = trust_anchor(prefix)
    if anchor is None:
        return {'signature': 'unanchored'}
    return verify_bundle_signature(root, anchor)


if __name__ == '__main__':
    import argparse
    import sys
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--public-key', type=Path, required=True,
                        help='trusted key from the installed site, never from the bundle being checked')
    args = parser.parse_args()
    try:
        print(json.dumps(verify_bundle_signature(args.bundle, args.public_key.read_bytes())))
    except (SignatureError, OSError) as exc:
        print(str(exc) if isinstance(exc, SignatureError) else 'BUNDLE_SIGNATURE_UNREADABLE', file=sys.stderr)
        raise SystemExit(2)
