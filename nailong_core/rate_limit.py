import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AccessDecision:
    allowed: bool
    retry_after: float = 0
    reason: str = ""


class AccessAndRateLimiter:
    def __init__(self, guard, *, clock: Callable[[], float] = time.monotonic):
        self.guard = guard
        self._clock = clock
        self._expires = {}
        self._next_cleanup = 0

    def inherit(self, previous: "AccessAndRateLimiter") -> None:
        now = self._clock()
        self._expires = {key: expiry for key, expiry in previous._expires.items() if expiry > now}

    def allows_group(self, group_id: str = "", *, is_group: bool = False) -> bool:
        if self.guard.group_mode == "off":
            return True
        if not group_id:
            return not is_group
        listed = str(group_id) in self.guard.group_list
        return listed if self.guard.group_mode == "whitelist" else not listed

    def check_and_acquire(self, group_id: str, user_id: str, *, is_group: bool = False,
                          commit: bool = True) -> AccessDecision:
        if not self.allows_group(group_id, is_group=is_group):
            return AccessDecision(False, reason="forbidden")
        now = self._clock()
        if now >= self._next_cleanup:
            self._expires = {key: expiry for key, expiry in self._expires.items() if expiry > now}
            self._next_cleanup = now + 60
        durations = {("group", str(group_id or "")): self.guard.group_cooldown_seconds,
                     ("user", str(user_id or "")): self.guard.user_cooldown_seconds}
        active = {key: duration for key, duration in durations.items() if key[1] and duration > 0}
        remaining = max((self._expires.get(key, now) - now for key in active), default=0)
        if remaining > 0:
            return AccessDecision(False, remaining, "cooldown")
        if commit:
            for key, duration in active.items():
                self._expires[key] = now + duration
        return AccessDecision(True)
