"""Thread-safe in-memory sliding-window rate limiter for sensitive API endpoints."""

from collections import defaultdict, deque
import threading
import time

from fastapi import Depends, HTTPException, Request, status

from backend.config import Settings, get_settings


class SlidingWindowRateLimiter:
    """Enforces per-client request limits over a sliding 60-second window."""

    def __init__(self, window_seconds: int = 60) -> None:
        self._window_seconds = window_seconds
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, max_requests: int) -> tuple[bool, int]:
        """Record a hit for key and return (allowed, retry_after_seconds)."""
        if max_requests <= 0:
            return True, 0

        now = time.monotonic()
        cutoff = now - self._window_seconds
        with self._lock:
            bucket = self._events[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= max_requests:
                oldest = bucket[0]
                retry_after = max(1, int(self._window_seconds - (now - oldest)) + 1)
                return False, retry_after

            bucket.append(now)
            return True, 0

    def reset(self) -> None:
        """Clear all tracked rate-limit buckets (useful in tests)."""
        with self._lock:
            self._events.clear()


_default_rate_limiter = SlidingWindowRateLimiter(window_seconds=60)


def get_rate_limiter() -> SlidingWindowRateLimiter:
    """Return the shared sliding-window rate limiter instance."""
    return _default_rate_limiter


def enforce_rate_limit(bucket_name: str):
    """Build a FastAPI dependency enforcing per-IP sliding-window rate limiting."""

    def _dependency(
        request: Request,
        settings: Settings = Depends(get_settings),
        limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
    ) -> None:
        client_host = request.client.host if request.client else "unknown"
        key = f"{bucket_name}:{client_host}"
        allowed, retry_after = limiter.check(key, settings.rate_limit_per_minute)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded. Please wait before sending more requests.",
                headers={"Retry-After": str(retry_after)},
            )

    return _dependency
