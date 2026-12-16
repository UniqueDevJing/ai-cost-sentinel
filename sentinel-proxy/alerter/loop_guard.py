"""Agent 死循环滑窗熔断器（借鉴生产级 AI Gateway 止损护栏）"""

from __future__ import annotations

import hashlib
import time
from collections import defaultdict, deque


class LoopGuard:
    """按 (project, session_id, body_sha256) 在滑动时间窗内统计重复请求并熔断。"""

    def __init__(self) -> None:
        self._hits: dict[tuple[str, str, str], deque[float]] = defaultdict(deque)

    def check_and_record(
        self,
        *,
        project: str,
        session_id: str,
        body: bytes,
        limit: int,
        window_seconds: float,
        now: float | None = None,
    ) -> tuple[bool, int]:
        """返回 (是否触发熔断, 当前窗口内命中次数)。limit <= 0 时关闭检测。"""
        if limit <= 0 or window_seconds <= 0:
            return False, 0

        ts = time.monotonic() if now is None else now
        digest = hashlib.sha256(body).hexdigest()
        key = (project or "default", session_id or "_global", digest)
        q = self._hits[key]

        cutoff = ts - window_seconds
        while q and q[0] <= cutoff:
            q.popleft()

        if len(q) >= limit:
            return True, len(q)

        q.append(ts)
        return False, len(q)

    def reset(self) -> None:
        self._hits.clear()


loop_guard = LoopGuard()
