"""project 级限流：RPM / TPM / 并发（单进程内存滑窗）。

前提声明：计数只在本进程内有效。多 worker / 多实例部署时各进程独立
计数，总量约为单进程限额 × 进程数；需要全局精确限流时应改走外部存储，
本项目单机定位下不引入 Redis。
"""

from __future__ import annotations

import threading
import time
from collections import deque

import config

WINDOW_SECONDS = 60.0

_lock = threading.Lock()
# project -> deque[(timestamp, est_tokens)]
_events: dict[str, deque] = {}
# project -> 在途请求数
_inflight: dict[str, int] = {}


def reset() -> None:
    with _lock:
        _events.clear()
        _inflight.clear()


class RateLimitLease:
    """一次放行的租约：并发计数在 release 时归还（幂等）。"""

    def __init__(self, project: str, counted_concurrency: bool):
        self.project = project
        self._counted = counted_concurrency
        self._released = False

    def release(self) -> None:
        if self._released or not self._counted:
            self._released = True
            return
        self._released = True
        with _lock:
            _inflight[self.project] = max(0, _inflight.get(self.project, 0) - 1)


def check_and_acquire(project: str, est_tokens: int = 0, now: float | None = None) -> dict:
    """检查并占用限流配额。

    返回 {ok, lease?, retry_after, remaining: {rpm, tpm, concurrency}, reason?}
    remaining 为 None 表示该维度不限。TPM 按请求前估算 token 扣减
    （输入估算 + max_tokens），不做事后对账——目的是挡突发，不是记账。
    """
    limits = config.rate_limits_for(project)
    rpm, tpm, concurrency = limits["rpm"], limits["tpm"], limits["concurrency"]
    est = max(0, int(est_tokens))
    ts = time.monotonic() if now is None else now

    with _lock:
        events = _events.setdefault(project, deque())
        cutoff = ts - WINDOW_SECONDS
        while events and events[0][0] <= cutoff:
            events.popleft()
        used_rpm = len(events)
        used_tpm = sum(tok for _, tok in events)
        inflight = _inflight.get(project, 0)

        def remaining() -> dict:
            return {
                "rpm": None if rpm <= 0 else max(0, rpm - used_rpm),
                "tpm": None if tpm <= 0 else max(0, tpm - used_tpm),
                "concurrency": None if concurrency <= 0 else max(0, concurrency - inflight),
            }

        def retry_after() -> int:
            if events:
                return max(1, int(events[0][0] + WINDOW_SECONDS - ts) + 1)
            return 1

        if concurrency > 0 and inflight >= concurrency:
            return {"ok": False, "reason": "concurrency", "retry_after": 1, "remaining": remaining()}
        if rpm > 0 and used_rpm >= rpm:
            return {"ok": False, "reason": "rpm", "retry_after": retry_after(), "remaining": remaining()}
        if tpm > 0 and used_tpm + est > tpm:
            return {"ok": False, "reason": "tpm", "retry_after": retry_after(), "remaining": remaining()}

        events.append((ts, est))
        if concurrency > 0:
            _inflight[project] = inflight + 1
        used_rpm += 1
        used_tpm += est
        inflight += 1 if concurrency > 0 else 0
        return {
            "ok": True,
            "lease": RateLimitLease(project, concurrency > 0),
            "retry_after": 0,
            "remaining": remaining(),
        }
