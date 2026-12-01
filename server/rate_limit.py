"""Per-source token buckets for the token-free public tool endpoints."""
from __future__ import annotations
import threading
import time


class TokenBuckets:
    def __init__(self, rate_per_minute, burst, *, clock=time.monotonic, max_sources=4096):
        if rate_per_minute <= 0 or burst < 1:raise ValueError('工具限流参数无效')
        self.rate=rate_per_minute/60.0;self.burst=float(burst);self.clock=clock;self.max_sources=max_sources
        self._lock=threading.Lock();self._buckets={}

    def allow(self, source):
        now=self.clock()
        with self._lock:
            tokens,stamp=self._buckets.get(source,(self.burst,now))
            tokens=min(self.burst,tokens+(now-stamp)*self.rate)
            allowed=tokens>=1
            self._buckets[source]=(tokens-1 if allowed else tokens,now)
            if len(self._buckets)>self.max_sources:
                # Refilled buckets carry no state worth keeping.
                self._buckets={key:value for key,value in self._buckets.items()
                               if value[0]+(now-value[1])*self.rate<self.burst}
            return allowed
