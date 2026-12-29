import asyncio
import time
from collections import defaultdict, deque

from config import config

_COOLDOWN_STEPS = (600, 3600)


class RateLimiter:
    def __init__(self):
        self.user_message_timestamps = defaultdict(deque)
        self.user_warnings: dict[int, bool] = {}
        self.user_cooldowns: dict[int, float] = {}
        self.user_rate_strikes: dict[int, int] = {}
        self.lock = asyncio.Lock()

    def _prune_idle(self, now: float) -> None:
        if len(self.user_message_timestamps) > 500:
            for key in [k for k, dq in self.user_message_timestamps.items() if not dq or dq[-1] < now - 60.0]:
                self.user_message_timestamps.pop(key, None)
        if len(self.user_cooldowns) > 500:
            for uid in [u for u, until in self.user_cooldowns.items() if until <= now]:
                self.user_cooldowns.pop(uid, None)

    def get_cooldown_remaining(self, user_id: int) -> int:
        until = self.user_cooldowns.get(user_id)
        if until is None:
            return 0
        remaining = int(until - time.time())
        if remaining <= 0:
            self.user_cooldowns.pop(user_id, None)
            return 0
        return remaining

    async def check_user_rate_limit(self, user_id: int, count: int = 1, scope: str = 'message') -> tuple[bool, bool]:
        async with self.lock:
            now = time.time()
            self._prune_idle(now)
            key = (user_id, scope)
            timestamps = self.user_message_timestamps[key]
            while timestamps and timestamps[0] < now - 60.0:
                timestamps.popleft()
            limit = max(1, config.MAX_MESSAGES_PER_MINUTE)
            is_over_limit = len(timestamps) + count > limit
            if is_over_limit:
                was_warned = self.user_warnings.get(user_id, False)
                return True, was_warned
            timestamps.extend([now] * count)
            if scope == 'message':
                self.user_warnings.pop(user_id, None)
            return False, False

    async def mark_user_warned(self, user_id: int):
        async with self.lock:
            self.user_warnings[user_id] = True

    async def escalate_after_warning(self, user_id: int) -> tuple[str, int]:
        async with self.lock:
            self.user_warnings.pop(user_id, None)
            strikes = self.user_rate_strikes.get(user_id, 0) + 1
            self.user_rate_strikes[user_id] = strikes
            if strikes <= len(_COOLDOWN_STEPS):
                duration = _COOLDOWN_STEPS[strikes - 1]
                self.user_cooldowns[user_id] = time.time() + duration
                return "cooldown", duration
            self.user_cooldowns.pop(user_id, None)
            return "ban", 0

    async def clear_user_warning(self, user_id: int):
        async with self.lock:
            self.user_warnings.pop(user_id, None)
            self.user_cooldowns.pop(user_id, None)
            self.user_rate_strikes.pop(user_id, None)
            for key in [k for k in self.user_message_timestamps if k[0] == user_id]:
                del self.user_message_timestamps[key]


rate_limiter = RateLimiter()
