"""Retry pacing shared by the market feed supervisors.

Terminal conditions (authentication or contract rejection) stay with each
caller; this only decides how long to wait before the next attempt.
"""
from __future__ import annotations


class RetryBackoff:
    """Delays step through ``delays``; after ``fast_attempts`` failures each retry waits ``slow_delay``."""
    def __init__(self, delays, *, fast_attempts=None, slow_delay=None):
        if not delays or any(delay < 0 for delay in delays):raise ValueError('退避间隔无效')
        if (fast_attempts is None) != (slow_delay is None):raise ValueError('长周期重试须同时指定次数和间隔')
        self.delays=tuple(delays);self.fast_attempts=fast_attempts;self.slow_delay=slow_delay
        self.attempts=0

    def reset(self):
        self.attempts=0

    @property
    def slow(self):
        return self.fast_attempts is not None and self.attempts>self.fast_attempts

    def failure(self):
        self.attempts+=1
        if self.slow:return self.slow_delay
        return self.delays[min(self.attempts-1,len(self.delays)-1)]
