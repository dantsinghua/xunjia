"""One global context setting; no unmeasured aggregation-window default."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Mapping
from .prices import InvalidFact


@dataclass(frozen=True)
class Settings:
    context_messages: int = 20
    command_ttl_seconds: int = 120
    explicit_command_ttl_seconds: int = 300
    retry_seconds: int = 5
    unresponsive_seconds: int = 3600
    preview_ttl_seconds: int = 900
    max_active_counterparties: int = 50
    page_size: int = 100
    receipt_window: int = 64
    retry_max_seconds: int = 60
    reply_max_attempts: int = 5
    analysis_max_attempts: int = 5
    pending_grace_seconds: int = 900
    audit_retention_days: int = 180
    snapshot_retention_days: int = 30
    inbound_retry_attempts: int = 5
    engine_workers: int = 4

    _BOUNDS = {'explicit_command_ttl_seconds': (10, 3600), 'command_ttl_seconds': (10, 3600), 'retry_seconds': (1, 300), 'unresponsive_seconds': (60, 86400),
               'preview_ttl_seconds': (60, 86400), 'max_active_counterparties': (1, 500), 'page_size': (10, 1000),
               'receipt_window': (8, 1024), 'retry_max_seconds': (1, 3600), 'reply_max_attempts': (1, 100),
               'analysis_max_attempts': (1, 100), 'pending_grace_seconds': (0, 86400),
               'audit_retention_days': (7, 3650), 'snapshot_retention_days': (1, 3650),
               'inbound_retry_attempts': (1, 100), 'engine_workers': (1, 16)}

    def __post_init__(self):
        if type(self.context_messages) is not int or not 10 <= self.context_messages <= 30:
            raise InvalidFact("Context message count must be an integer between 10 and 30")
        for name, (low, high) in self._BOUNDS.items():
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise InvalidFact(f"{name} must be an integer between {low} and {high}")

    def retry_delay(self, attempts: int) -> int:
        """Exponential backoff shared by analysis and reply jobs."""
        return min(self.retry_max_seconds, 2 ** min(max(attempts, 0), 16))

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Settings":
        raw = env.get("XUNJIA_BOND_CONTEXT_MESSAGES", "20")
        if not isinstance(raw, str) or not raw.isdecimal():
            raise InvalidFact("XUNJIA_BOND_CONTEXT_MESSAGES must be 10..30")
        values = {}
        for name in cls._BOUNDS:
            key = "XUNJIA_NEGOTIATION_" + name.upper()
            if key in env:
                if not isinstance(env[key], str) or not env[key].isdecimal():
                    raise InvalidFact(key + " must be a decimal integer")
                values[name] = int(env[key])
        return cls(int(raw), **values)


@dataclass(frozen=True)
class Aggregation:
    quiet_ms: int
    max_wait_ms: int
    reference_ms: float
    measurement_id: str

    def __post_init__(self):
        if type(self.quiet_ms) is not int or type(self.max_wait_ms) is not int:
            raise InvalidFact("Aggregation windows must use integral milliseconds")
        if (isinstance(self.reference_ms, bool) or
                not isinstance(self.reference_ms, (int, float)) or
                not math.isfinite(self.reference_ms) or self.reference_ms <= 0):
            raise InvalidFact("Reference must be a positive measured successful Chatflow duration")
        if not 0 <= self.quiet_ms <= self.max_wait_ms < self.reference_ms / 2:
            raise InvalidFact("Cumulative aggregation wait must be less than half the reference duration")
        if not isinstance(self.measurement_id, str) or not self.measurement_id:
            raise InvalidFact("A measured latency report reference is required")

    def ready(self, *, now: float, first_pending: float, last_received: float) -> bool:
        return (now >= last_received + self.quiet_ms / 1000 or
                now >= first_pending + self.max_wait_ms / 1000)
