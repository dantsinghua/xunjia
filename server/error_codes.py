"""HTTP mapping for ValueError raised through the business API.

Business code reports user-facing hints as ValueError: Chinese prompts, stable
UPPER_SNAKE codes, or dedicated subclasses. Those texts reach the page as
``hint``. Anything else is an internal parsing or programming error; its text
is logged and replaced with a generic hint.
"""
from __future__ import annotations
import json
import logging
import re

# Channel/collector conditions that a retry after recovery can satisfy.
UNAVAILABLE_CODES = frozenset({
    'DISPATCH_DISABLED', 'DISPATCH_NOT_RUNNING', 'GATEWAY_UNAVAILABLE', 'COLLECTOR_HEARTBEAT_STALE',
    'COLLECTOR_NOT_READY', 'COLLECTOR_NOT_DISCOVERED', 'COLLECTOR_IDENTITY_CONFLICT', 'CONTEXT_NOT_READY',
    'CHANNEL_WORKER_FAILED', 'MARKET_PROJECTION_CHANGED',
})
GENERIC_HINT = '请求未通过校验，请检查输入后重试'

_CODE = re.compile(r'[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+')
logger = logging.getLogger(__name__)


def status_for(exc):
    return 503 if getattr(exc, 'code', '') in UNAVAILABLE_CODES else 400


def _business(exc):
    if type(exc) is not ValueError and not isinstance(exc, (json.JSONDecodeError, UnicodeError)):
        # Dedicated subclasses (InvalidFact, AuthError, configuration/busy errors, ...) are deliberate.
        return True
    text = str(exc)
    return any(ord(c) > 127 for c in text) or bool(_CODE.match(text))


def public_hint(exc):
    if _business(exc):
        return str(exc)
    logger.warning('Unclassified ValueError hidden from response: %r', exc)
    return GENERIC_HINT
