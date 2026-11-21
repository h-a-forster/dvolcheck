"""Minimal client for Deribit's public REST API (no key): rate limit, backoff, loud errors."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "https://www.deribit.com/api/v2"
USER_AGENT = "dvolcheck/0.1"
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class DeribitError(RuntimeError):
    pass


class RateLimiter:
    """At most `rate` calls per second across all threads sharing this object."""

    def __init__(self, rate: float):
        if rate <= 0:
            raise ValueError("rate must be > 0")
        self.interval = 1.0 / rate
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self.interval
        delay = slot - now
        if delay > 0:
            time.sleep(delay)


class Client:
    def __init__(
        self,
        base_url: str = BASE_URL,
        rate: float = 8.0,
        max_attempts: int = 8,
        backoff_base: float = 1.0,
        backoff_max: float = 60.0,
        timeout: float = 30.0,
        sleep=time.sleep,
    ):
        self.base_url = base_url.rstrip("/")
        self.limiter = RateLimiter(rate)
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.timeout = timeout
        self.sleep = sleep
        self.calls = 0
        self.retries = 0
        self._count_lock = threading.Lock()

    def get(self, method: str, params: dict) -> dict:
        url = f"{self.base_url}/{method}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        last = None
        for attempt in range(self.max_attempts):
            self.limiter.wait()
            with self._count_lock:
                self.calls += 1
            retry_after = None
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.loads(resp.read())
                if "error" in body:
                    raise DeribitError(f"{method} {params}: {body['error']}")
                return body["result"]
            except urllib.error.HTTPError as e:
                if e.code not in RETRYABLE_STATUS:
                    raise DeribitError(f"{method} {params}: HTTP {e.code} {e.read()[:300]!r}") from e
                last = f"HTTP {e.code}"
                ra = e.headers.get("Retry-After") if e.headers else None
                if ra is not None:
                    try:
                        retry_after = float(ra)
                    except ValueError:
                        retry_after = None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last = repr(e)
            with self._count_lock:
                self.retries += 1
            delay = retry_after if retry_after is not None else min(self.backoff_max, self.backoff_base * 2**attempt)
            self.sleep(delay)
        raise DeribitError(f"{method} {params}: gave up after {self.max_attempts} attempts, last error {last}")
