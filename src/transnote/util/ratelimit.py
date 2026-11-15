"""令牌桶限速。

M0 只有单 P，看起来多余；但 200P 的批量会直接复用它。
宁可现在写十行，也不要以后在 500 个并发请求里找 bug。
"""

from __future__ import annotations

import threading
import time


class RateLimiter:
    def __init__(self, min_interval_ms: int = 1500, bucket_size: int = 3) -> None:
        self.min_interval = max(0, min_interval_ms) / 1000.0
        self.bucket_size = max(1, bucket_size)
        self._tokens = float(self.bucket_size)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """阻塞直到拿到一个令牌，返回实际等待秒数。"""
        if self.min_interval <= 0:
            # min_interval_ms=0 是合法配置（= 不限速）。不做这个短路，
            # 下面的 elapsed / self.min_interval 会直接除零。
            return 0.0
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last
            self._last = now
            self._tokens = min(self.bucket_size, self._tokens + elapsed / self.min_interval)
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return 0.0
            wait = (1.0 - self._tokens) * self.min_interval
            self._tokens = 0.0
            self._last = now + wait
        time.sleep(wait)
        return wait


class Backoff:
    """指数退避：5s → 15s → 60s，超出则用最后一档。"""

    def __init__(self, schedule_ms: list[int] | None = None) -> None:
        self.schedule = [s / 1000.0 for s in (schedule_ms or [5000, 15000, 60000])]

    def sleep(self, attempt: int) -> float:
        idx = min(max(0, attempt - 1), len(self.schedule) - 1)
        d = self.schedule[idx]
        time.sleep(d)
        return d
