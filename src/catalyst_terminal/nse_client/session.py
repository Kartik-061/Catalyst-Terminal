"""Cookie-warmed, politely paced NSE HTTP session with retry/backoff and allowlisted XML fetch."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Self
from urllib.parse import urljoin, urlparse

import httpx

from catalyst_terminal.nse_client.contracts import (
    MAX_TEXT_BYTES,
    MAX_XBRL_BYTES,
    NseFetchError,
    NseValidationError,
    validate_nsearchives_url,
)

NSE_DEFAULT_WARMUP_URL = (
    "https://www.nseindia.com/companies-listing/corporate-filings-financial-results"
)
NSE_QUOTE_WARMUP_TEMPLATE = "https://www.nseindia.com/get-quotes/equity?symbol={symbol}"
_MAX_REDIRECT_HOPS = 3

BROWSER_HEADERS: Mapping[str, str] = MappingProxyType(
    {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
)
HTML_WARMUP_HEADERS: Mapping[str, str] = MappingProxyType(
    {
        **BROWSER_HEADERS,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
)


def _validate_positive_finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0.0:
        raise NseValidationError(f"{name} must be positive and finite, got {value!r}")
    return float(value)


def _validate_non_negative_finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value < 0.0:
        raise NseValidationError(f"{name} must be non-negative and finite, got {value!r}")
    return float(value)


class NseHttpSession:
    """Pooled synchronous HTTP session enforcing non-root warmup, pacing, and safe XML fetch."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 10.0,
        min_request_interval_seconds: float = 0.35,
        max_retries: int = 2,
        max_xbrl_bytes: int = MAX_XBRL_BYTES,
        max_text_bytes: int = MAX_TEXT_BYTES,
        warm_cookies: bool = True,
        http_client: httpx.Client | None = None,
        clock_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.timeout_seconds = _validate_positive_finite(timeout_seconds, "timeout_seconds")
        self.min_request_interval_seconds = _validate_non_negative_finite(
            min_request_interval_seconds,
            "min_request_interval_seconds",
        )
        if isinstance(max_retries, bool) or max_retries < 0:
            raise NseValidationError(f"max_retries must be >= 0, got {max_retries!r}")
        if isinstance(max_xbrl_bytes, bool) or max_xbrl_bytes <= 0:
            raise NseValidationError(f"max_xbrl_bytes must be > 0, got {max_xbrl_bytes!r}")
        if isinstance(max_text_bytes, bool) or max_text_bytes <= 0:
            raise NseValidationError(f"max_text_bytes must be > 0, got {max_text_bytes!r}")

        self.max_retries = max_retries
        self.max_xbrl_bytes = max_xbrl_bytes
        self.max_text_bytes = max_text_bytes
        self._warm_cookies_default = warm_cookies
        self._http_client = http_client
        self._owned_client: httpx.Client | None = None
        self._clock_fn = clock_fn or time.monotonic
        self._sleep_fn = sleep_fn or time.sleep
        self._lock = threading.Lock()
        self._last_request_at: float | None = None
        self._warmed_origins: set[str] = set()

    def _acquire_client(self) -> httpx.Client:
        if self._http_client is not None:
            return self._http_client
        with self._lock:
            if self._owned_client is None:
                self._owned_client = httpx.Client(
                    timeout=self.timeout_seconds,
                    follow_redirects=False,
                )
            return self._owned_client

    def close(self) -> None:
        """Close the internally owned pooled httpx.Client (never closes injected clients)."""
        with self._lock:
            client = self._owned_client
            self._owned_client = None
            self._warmed_origins.clear()
        if client is not None:
            client.close()

    def reset_session(self) -> None:
        """Reset cookie jar and warmed origins (closes owned client; preserves injected)."""
        with self._lock:
            owned = self._owned_client
            self._owned_client = None
            self._warmed_origins.clear()
            if owned is None and self._http_client is not None:
                self._http_client.cookies.clear()
        if owned is not None:
            owned.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _pace(self) -> None:
        if self.min_request_interval_seconds <= 0.0:
            return
        with self._lock:
            now = self._clock_fn()
            if self._last_request_at is not None:
                elapsed = now - self._last_request_at
                wait = self.min_request_interval_seconds - elapsed
                if wait > 0.0:
                    self._sleep_fn(wait)
                    now = self._clock_fn()
            self._last_request_at = now

    def _warm_origin(
        self,
        client: httpx.Client,
        warmup_url: str,
        *,
        force: bool = False,
    ) -> None:
        origin = (urlparse(warmup_url).hostname or "default").lower()
        with self._lock:
            if not force and origin in self._warmed_origins:
                return
        self._pace()
        try:
            resp = client.get(
                warmup_url,
                headers=dict(HTML_WARMUP_HEADERS),
                timeout=self.timeout_seconds,
                follow_redirects=True,
            )
        except httpx.HTTPError as exc:
            raise NseFetchError(f"Warmup request failed for {warmup_url}: {exc}") from exc
        if resp.status_code < 400:
            with self._lock:
                self._warmed_origins.add(origin)

    def _backoff_seconds(self, attempt_index: int) -> float:
        return 0.5 * (3.0**attempt_index)

    def _read_bounded_bytes(self, resp: httpx.Response, *, max_bytes: int, label: str) -> bytes:
        content_length = resp.headers.get("Content-Length")
        content_encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
        if content_length is not None and content_encoding in {"", "identity"}:
            try:
                declared = int(content_length)
            except ValueError:
                declared = -1
            if declared > max_bytes:
                raise NseFetchError(f"{label} Content-Length {declared} exceeds {max_bytes} bytes")
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise NseFetchError(f"{label} payload size exceeds {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)

    def _execute_get_streamed(
        self,
        client: httpx.Client,
        url: str,
        *,
        referer: str | None,
        warmup_url: str,
        warm_cookies: bool,
        follow_redirects: bool,
        max_bytes: int,
        label: str,
    ) -> tuple[int, httpx.Headers, bytes, str]:
        headers = dict(BROWSER_HEADERS)
        if referer is not None:
            headers["Referer"] = referer
        if warm_cookies:
            self._warm_origin(client, warmup_url, force=False)

        rewarmed_on_403 = False
        backoff_attempt = 0

        while True:
            self._pace()
            try:
                with client.stream(
                    "GET",
                    url,
                    headers=headers,
                    timeout=self.timeout_seconds,
                    follow_redirects=follow_redirects,
                ) as resp:
                    status = resp.status_code
                    if status == 403 and warm_cookies and not rewarmed_on_403:
                        rewarmed_on_403 = True
                        should_retry = "rewarm"
                    elif status in {429, 500, 502, 503, 504}:
                        should_retry = "backoff"
                    elif status >= 400:
                        raise NseFetchError(f"HTTP {status} from {url}")
                    elif status in {301, 302, 303, 307, 308}:
                        return status, resp.headers, b"", resp.encoding or "utf-8"
                    else:
                        body = self._read_bounded_bytes(resp, max_bytes=max_bytes, label=label)
                        return status, resp.headers, body, resp.encoding or "utf-8"
            except httpx.HTTPError as exc:
                if backoff_attempt >= self.max_retries:
                    raise NseFetchError(f"HTTP request failed for {url}: {exc}") from exc
                self._sleep_fn(self._backoff_seconds(backoff_attempt))
                backoff_attempt += 1
                continue

            if should_retry == "rewarm":
                self._warm_origin(client, warmup_url, force=True)
                continue
            if backoff_attempt >= self.max_retries:
                raise NseFetchError(
                    f"HTTP {status} from {url} after {self.max_retries} retry/retries"
                )
            self._sleep_fn(self._backoff_seconds(backoff_attempt))
            backoff_attempt += 1

    def get_text(
        self,
        url: str,
        *,
        referer: str | None = None,
        warmup_url: str | None = None,
        warm_cookies: bool | None = None,
    ) -> str:
        """Fetch bounded UTF-8 response text using pooled cookie warmup, pacing, and backoff."""
        resolved_warmup = warmup_url or NSE_DEFAULT_WARMUP_URL
        should_warm = self._warm_cookies_default if warm_cookies is None else warm_cookies

        client = self._acquire_client()
        _status, _headers, body, encoding = self._execute_get_streamed(
            client,
            url,
            referer=referer,
            warmup_url=resolved_warmup,
            warm_cookies=should_warm,
            follow_redirects=True,
            max_bytes=self.max_text_bytes,
            label="Text",
        )
        return body.decode(encoding, errors="replace")

    def _fetch_validated_archive(
        self,
        client: httpx.Client,
        start_url: str,
        *,
        referer: str,
        warmup_url: str,
        warm_cookies: bool,
    ) -> bytes:
        current_url = validate_nsearchives_url(start_url)
        for _hop in range(_MAX_REDIRECT_HOPS + 1):
            status, headers, body, _encoding = self._execute_get_streamed(
                client,
                current_url,
                referer=referer,
                warmup_url=warmup_url,
                warm_cookies=warm_cookies,
                follow_redirects=False,
                max_bytes=self.max_xbrl_bytes,
                label="XBRL",
            )
            if status in {301, 302, 303, 307, 308}:
                location = headers.get("Location")
                if not location:
                    raise NseFetchError(f"Redirect without Location header from {current_url}")
                current_url = validate_nsearchives_url(urljoin(current_url, location))
                continue
            return body
        raise NseFetchError(f"Exceeded {_MAX_REDIRECT_HOPS} redirects fetching {start_url}")

    def fetch_xbrl_bytes(
        self,
        url: str,
        *,
        referer: str = NSE_DEFAULT_WARMUP_URL,
        warmup_url: str = NSE_DEFAULT_WARMUP_URL,
    ) -> bytes:
        """Fetch an allowlisted HTTPS nsearchives XBRL XML payload capped at max_xbrl_bytes."""
        should_warm = self._warm_cookies_default
        client = self._acquire_client()
        return self._fetch_validated_archive(
            client,
            url,
            referer=referer,
            warmup_url=warmup_url,
            warm_cookies=should_warm,
        )
