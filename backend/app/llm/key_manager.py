"""Gemini API key rotation and quota error classification."""

import re
import threading
import time


class KeyManager:
    """Round-robin Gemini key pool with quota cool-downs.

    A key that hit its quota is parked for a while so later calls skip it (and fall through to the
    fallback provider immediately) instead of failing again on every request.
    """

    def __init__(self, keys: list[str]):
        self._keys = list(keys)
        self._index = 0
        self._cooling: dict[str, float] = {}  # key -> monotonic time when usable again
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._keys)

    @property
    def available(self) -> bool:
        """Any keys configured at all (even if currently cooling down)."""
        return bool(self._keys)

    def _is_cooling(self, key: str) -> bool:
        until = self._cooling.get(key)
        if until is None:
            return False
        if time.monotonic() >= until:
            del self._cooling[key]
            return False
        return True

    def all_keys(self) -> list[str]:
        """Every configured key."""
        return list(self._keys)

    def is_cooling(self, key: str) -> bool:
        """Whether `key` is currently parked."""
        with self._lock:
            return self._is_cooling(key)

    @property
    def usable(self) -> bool:
        """Whether at least one key is not parked."""
        with self._lock:
            return any(not self._is_cooling(k) for k in self._keys)

    def current(self) -> str | None:
        """The key to use now, or None if every key is cooling down."""
        with self._lock:
            for offset in range(len(self._keys)):
                key = self._keys[(self._index + offset) % len(self._keys)]
                if not self._is_cooling(key):
                    self._index = (self._index + offset) % len(self._keys)
                    return key
            return None

    def rotate(self) -> str | None:
        """Move to the next key and return it."""
        with self._lock:
            if not self._keys:
                return None
            self._index = (self._index + 1) % len(self._keys)
        return self.current()

    def cool_down(self, key: str, seconds: float) -> None:
        """Park `key` for `seconds`."""
        with self._lock:
            self._cooling[key] = time.monotonic() + seconds


def is_quota_error(exc: Exception) -> bool:
    """A rate or quota limit was hit."""
    text = f"{type(exc).__name__} {exc}".lower()
    return any(
        m in text for m in ("429", "quota", "resource_exhausted", "resourceexhausted", "rate limit", "rate_limit")
    )


def is_permanent_error(exc: Exception) -> bool:
    """The key/project itself is refused: retrying will not help until the user fixes it."""
    text = f"{type(exc).__name__} {exc}".lower()
    return any(
        m in text
        for m in (
            "denied access",
            "permission_denied",
            "permissiondenied",
            "api key not valid",
            "api_key_invalid",
            "no longer available to new users",
            "has been suspended",
        )
    )


def cooldown_seconds(exc: Exception) -> float:
    """Daily quotas park the key for hours; per-minute limits only for about a minute."""
    text = str(exc).lower()
    return 6 * 3600 if re.search(r"per\s?day|daily|perday", text) else 70
