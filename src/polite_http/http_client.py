# Copyright 2026 Google LLC
# Copyright 2026 polite-http contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# This file is derived from `http_client.py` in google-deepmind/science-skills
# (https://github.com/google-deepmind/science-skills). See the NOTICE file in
# the project root for a description of the modifications.

"""Unified HTTP client with rate limiting, retries, and backoff.

Provides `HttpClient` — a single entry-point that combines:

* **Per-host rate limiting** via `_RateLimiter` (cross-process file-lock).
* **Automatic retries** on transient errors (HTTP 429, 5xx).
* **Exponential backoff** with optional *jitter*.
* **Retry-After header** support (server-directed backoff).
* **X-Throttling-Control** proactive backpressure (PubChem / NCBI).
* **Configurable timeouts** per request.

Transport is `urllib.request` (stdlib) — no third-party dependencies.

Typical usage:

```python
from polite_http import HttpClient

# Scoped to a specific base URL.
api_client = HttpClient(
    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/",
    qps=3,
)

# Simple GET with relative path (returns parsed JSON).
data = api_client.fetch_json("esummary.fcgi?db=pubmed&id=123456")

# POST with a JSON body.
data = api_client.fetch_json(
    "esearch.fcgi",
    method="POST",
    json_body={"db": "pubmed", "term": "cancer"},
)

# Raw bytes (e.g. file / PDF download).
pdf = api_client.fetch_bytes(
    "efetch.fcgi?db=pubmed&id=123456&rettype=abstract",
    timeout=60,
)
```
"""

from __future__ import annotations

import contextlib
import datetime
import email.utils
import errno
import gzip
import http.client
import json
import logging
import math
import os
import random
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Iterator
from typing import Any

# Cross-process exclusive file locking, implemented on the standard library
# only.  POSIX uses ``fcntl.flock``; Windows uses ``msvcrt.locking`` (byte-range
# lock).  If neither is available (rare sandboxed runtimes), the limiter falls
# back to a best-effort in-process timer.
if sys.platform == "win32":  # pragma: no cover - exercised only on Windows
    import msvcrt

    def _lock(f) -> None:
        # Lock one byte at offset 0 as a whole-file mutex.  ``LK_LOCK`` blocks,
        # retrying for ~10s per call before raising, so loop until acquired.
        f.seek(0)
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                return
            except OSError:
                continue

    def _unlock(f) -> None:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)

    _HAS_FILE_LOCK = True
else:
    try:
        import fcntl

        def _lock(f) -> None:
            fcntl.flock(f, fcntl.LOCK_EX)

        def _unlock(f) -> None:
            fcntl.flock(f, fcntl.LOCK_UN)

        _HAS_FILE_LOCK = True
    except ImportError:  # pragma: no cover - rare sandboxed runtimes
        _HAS_FILE_LOCK = False

__all__ = [
    "HttpClient",
    "HttpError",
    "HttpResponse",
    "DEFAULT_BACKOFF_BASE_SECS",
    "DEFAULT_BACKOFF_MAX_SECS",
    "DEFAULT_JITTER_SECS",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_TIMEOUT_SECS",
    "RETRYABLE_STATUS_CODES",
    "USER_AGENT_ENV_VAR",
]

RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
DEFAULT_TIMEOUT_SECS: float = 60.0
DEFAULT_MAX_RETRIES: int = 7
DEFAULT_BACKOFF_BASE_SECS: float = 3.0
DEFAULT_BACKOFF_MAX_SECS: float = 180.0
DEFAULT_JITTER_SECS: float = 0.5
DEFAULT_CHARSET: str = "utf-8"
PROJECT_NAME: str = "polite-http"
USER_AGENT_ENV_VAR: str = "POLITE_HTTP_USER_AGENT"

# Regex for parsing X-Throttling-Control status entries.
# Matches e.g. "Request Count status: Red (82%)".
_THROTTLE_STATUS_RE = re.compile(
    r"(\w[\w ]*?) status:\s*(Green|Yellow|Red|Black)\s*\((\d+)%\)"
)

# Backpressure delays (seconds) keyed by throttle colour.
_THROTTLE_BACKPRESSURE: dict[str, float] = {
    "Green": 0.0,
    "Yellow": 1.0,
    "Red": 5.0,
    "Black": 30.0,
}

# `errno` values for network errors that another attempt is unlikely to fix:
# the host has no route to the network, or a sandbox or firewall forbids the
# connection.
_NON_RETRYABLE_ERRNOS: frozenset[int] = frozenset(
    {errno.ENETUNREACH, errno.EACCES, errno.EPERM}
)

# Lock-file format version suffix.  Bumping this avoids mixing v2 wall-clock
# reservations with <=0.1.4 lock files, which stored raw `time.monotonic()`
# values in ``polite-http-<hostname>.lock`` (writing a ~1.8e9 Unix epoch
# timestamp into a v1 file would make a co-running <=0.1.4 client sleep for
# decades).  The underscore separator in ``polite-http-v2_<hostname>.lock``
# prevents collisions with legacy v1 hostnames starting with ``v2-``.
_LOCK_FORMAT_VERSION: str = "v2"

# Tolerance (seconds) for minor cross-core / NTP wall-clock jitter when
# checking whether a lock file's `written_at` timestamp is in the future.
_MAX_CLOCK_SKEW_SECS: float = 1.0

# Default upper bound (seconds) on how far ahead of `time.time()` a persisted
# reservation may sit before being discarded as corrupt or tampered.
_DEFAULT_MAX_RESERVATION_AHEAD_SECS: float = 600.0

# Headroom (seconds) added above `backoff_max + jitter` when `HttpClient`
# derives `max_reservation_ahead`, absorbing clock skew and concurrent waiters.
_RESERVATION_HEADROOM_SECS: float = 60.0


class _RateLimiter:
    r"""Enforces a minimum interval between requests.

    Uses a shared lock file so multiple processes respect the same rate limit
    (the lock file path is derived from the hostname, e.g.
    ``/tmp/polite-http-v2_ncbi.nlm.nih.gov.lock``).  The cross-process lock
    works on POSIX (``fcntl``) and Windows (``msvcrt``).  On the rare platform
    that provides neither, it falls back to a best-effort, in-process timer.

    The lock file holds a *reservation* as two ASCII Unix-epoch (`time.time()`)
    floats terminated by a newline: ``"<slot> <written_at>\n"``, where `slot`
    is the wall-clock time of the most recently granted request slot and
    `written_at` is when that reservation was recorded.  Using Unix epoch time
    rather than `time.monotonic()` prevents stale lock files left in persistent
    temp directories (such as Windows ``%TEMP%``) from hanging requests for days
    after an OS reboot, while `written_at` lets callers detect and ignore
    reservations from before a backward system-clock jump.  An upper bound
    (`max_reservation_ahead`) also guards against corrupt or tampered far-future
    slots; very low-QPS queues deeper than `max_reservation_ahead * qps`
    concurrent waiters will reset rather than latching a multi-year stall.

    A caller takes the lock only long enough to read the reservation, compute
    its own slot, and write it back; the actual sleep happens *after* the lock
    is released, timed against `time.monotonic()` so clock adjustments during
    the sleep cannot stretch or shorten the delay.  This matters for retry
    back-off: several processes that all received a 429 sleep their back-off
    concurrently rather than queueing behind one another on the lock and
    stacking their delays end to end.  Because a back-off is written into the
    shared reservation, it also pauses the other processes for that host,
    which is what a server asking for `Retry-After` wants.

    Example:
      limiter = _RateLimiter('ncbi.nlm.nih.gov', qps=10)
    """

    def __init__(
        self,
        hostname: str,
        qps: float,
        *,
        max_reservation_ahead: float = _DEFAULT_MAX_RESERVATION_AHEAD_SECS,
    ):
        """Initialize rate limiter.

        Args:
          hostname: Hostname of the API.
          qps: Maximum queries per second.
          max_reservation_ahead: Maximum seconds ahead of `time.time()` a
            persisted reservation may sit before being discarded as corrupt.
        """
        if not (math.isfinite(qps) and qps > 0) or not math.isfinite(1.0 / qps):
            raise ValueError(f"qps must be finite and positive, got {qps!r}")
        if not (math.isfinite(max_reservation_ahead) and max_reservation_ahead > 0):
            raise ValueError(
                "max_reservation_ahead must be finite and positive,"
                f" got {max_reservation_ahead!r}"
            )
        self._min_interval = 1.0 / qps
        self._max_reservation_ahead = max_reservation_ahead
        self._lock_file = os.path.join(
            _lock_dir(), f"{PROJECT_NAME}-{_LOCK_FORMAT_VERSION}_{hostname}.lock"
        )
        # Used only when no cross-process file lock is available.
        self._last_slot: float | None = None

    def wait(self, min_sleep: float = 0.0) -> None:
        """Block until the next request is allowed.

        Args:
          min_sleep: Additional minimum sleep in seconds.  The actual delay is
            `max(rate_limit_gap, min_sleep)`, which lets callers fold retry
            back-off into the same call.

        Raises:
          ValueError: If `min_sleep` is not finite.
        """
        if not math.isfinite(min_sleep):
            raise ValueError(f"min_sleep must be finite, got {min_sleep!r}")
        if not _HAS_FILE_LOCK:  # pragma: no cover - rare sandboxed runtimes
            now = time.monotonic()
            slot = self._reserve(self._last_slot, min_sleep, now)
            self._last_slot = slot
            self._sleep_until(slot)
            return

        # Open read/write in binary mode (no append semantics) so the same
        # seek/truncate/byte-lock logic behaves identically on POSIX and
        # Windows.  ``O_CREAT`` makes the first caller create the lock file.
        fd = os.open(self._lock_file, os.O_RDWR | os.O_CREAT, 0o644)
        with os.fdopen(fd, "r+b") as f:
            _lock(f)
            try:
                f.seek(0)
                content = f.read()
                wall_now = time.time()
                mono_now = time.monotonic()
                last_slot = self._parse_lock(content, wall_now, min_sleep)
                slot_wall = self._reserve(last_slot, min_sleep, wall_now)
                f.seek(0)
                f.truncate()
                f.write(f"{slot_wall!r} {wall_now!r}\n".encode("ascii"))
                f.flush()
                mono_deadline = mono_now + (slot_wall - wall_now)
            finally:
                _unlock(f)
        # Sleep with the lock released so other callers can take their own
        # reservations (and sleep) concurrently.
        self._sleep_until(mono_deadline)

    def _parse_lock(
        self,
        content: bytes,
        wall_now: float,
        min_sleep: float = 0.0,
    ) -> float | None:
        """Parse a lock file reservation, returning `None` if unusable.

        Returns `None` silently when the file is empty (initial creation).
        Logs a warning and returns `None` when the file is truncated (missing
        its trailing newline), malformed, contains non-finite values, appears
        to come from before a backward system-clock jump
        (`written_at > wall_now + _MAX_CLOCK_SKEW_SECS`), is inconsistent
        (`last_slot < written_at`), or sits implausibly far in the future.
        """
        if not content:
            return None
        if not content.endswith(b"\n"):
            logging.warning(
                "Resetting truncated rate-limit lock file %s", self._lock_file
            )
            return None
        parts = content.split()
        if len(parts) != 2:
            logging.warning(
                "Resetting malformed rate-limit lock file %s", self._lock_file
            )
            return None
        try:
            last_slot = float(parts[0])
            written_at = float(parts[1])
        except ValueError:
            logging.warning(
                "Resetting malformed rate-limit lock file %s", self._lock_file
            )
            return None
        if not (math.isfinite(last_slot) and math.isfinite(written_at)):
            logging.warning(
                "Resetting rate-limit lock file %s with non-finite values"
                " (slot=%r, written_at=%r)",
                self._lock_file,
                last_slot,
                written_at,
            )
            return None
        if written_at > wall_now + _MAX_CLOCK_SKEW_SECS:
            logging.warning(
                "Resetting rate-limit lock file %s after backward wall-clock jump"
                " (written_at %.1fs ahead of current wall clock)",
                self._lock_file,
                written_at - wall_now,
            )
            return None
        if last_slot < written_at:
            logging.warning(
                "Resetting inconsistent rate-limit lock file %s"
                " (slot %.1fs earlier than written_at)",
                self._lock_file,
                written_at - last_slot,
            )
            return None
        safe_min_sleep = min_sleep if math.isfinite(min_sleep) else 0.0
        max_ahead = max(self._max_reservation_ahead, self._min_interval, safe_min_sleep)
        if last_slot > wall_now + max_ahead:
            logging.warning(
                "Resetting far-future rate-limit lock file %s"
                " (%.1fs ahead, limit %.1fs)",
                self._lock_file,
                last_slot - wall_now,
                max_ahead,
            )
            return None
        return last_slot

    def _reserve(
        self,
        last_slot: float | None,
        min_sleep: float,
        now: float,
    ) -> float:
        """Return the timestamp of the next request slot.

        The slot is the later of the rate-limit gap after `last_slot` and
        `min_sleep` from `now`, i.e. `now + max(rate_limit_gap, min_sleep)`.
        """
        earliest = now + min_sleep if min_sleep > 0 else now
        if last_slot is not None:
            earliest = max(earliest, last_slot + self._min_interval)
        return earliest

    @staticmethod
    def _sleep_until(slot: float) -> None:
        delay = slot - time.monotonic()
        if delay > 0:
            time.sleep(delay)


def _lock_dir() -> str:
    """Return the directory used for cross-process rate-limit lock files."""
    return os.environ.get("POLITE_HTTP_LOCK_DIR") or _default_tmp_dir()


def _default_tmp_dir() -> str:
    import tempfile

    return tempfile.gettempdir()


def _maybe_decompress(
    response: http.client.HTTPResponse,
) -> http.client.HTTPResponse | gzip.GzipFile:
    """Wrap the response in a gzip decompressor if Content-Encoding says so.

    Args:
      response: The response to wrap. Must support .read() and .headers.

    Returns:
      A `GzipFile` wrapper if the response is gzip-encoded, otherwise the
      original response unchanged.
    """
    encoding = response.headers.get("Content-Encoding", "").lower()
    if encoding in ("gzip", "x-gzip"):
        return gzip.GzipFile(fileobj=response)
    return response


def _gunzip_if_needed(data: bytes) -> bytes | None:
    """Decompress *data* if it starts with the gzip magic number.

    Sniffing the magic number (rather than trusting `Content-Encoding`) also
    covers proxies that strip the header.

    Args:
      data: Possibly gzip-compressed bytes.

    Returns:
      The decompressed bytes, *data* unchanged if it is not gzip-compressed, or
      `None` if it looks gzip-compressed but is truncated or corrupt.
    """
    if not data.startswith(b"\x1f\x8b"):
        return data
    try:
        return gzip.decompress(data)
    except (OSError, EOFError, zlib.error):  # gzip.BadGzipFile is an OSError.
        return None


class HttpError(Exception):
    """Raised when an HTTP request fails with a non-retryable or exhausted error.

    Attributes:
      status_code: HTTP status code (`None` for network-level failures).
      body: Raw error response body bytes, if available.  These may be
        gzip-compressed, since requests send `Accept-Encoding: gzip`; use `text`
        or `json()` to read the decoded body.
      url: The URL that was requested.
    """

    MAX_BODY_SUMMARY_LEN = 500

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        body: bytes | None = None,
        url: str | None = None,
    ):
        # Append server body to message to help callers debug any errors.
        if summary := self._summarize_body(body):
            message = f"{message}\nServer body: {summary}"

        super().__init__(message)
        self.status_code = status_code
        self.body = body
        self.url = url

    def json(self) -> Any:
        """Attempt to parse the error body as JSON, decompressing it if needed."""
        # Let the JSON decode fail with JSONDecodeError if the body is empty.
        return json.loads(self.text)

    @property
    def text(self) -> str:
        """Decode the error body as UTF-8, decompressing gzipped bodies first.

        Never raises: undecodable bytes are replaced, and a body that looks
        gzip-compressed but is corrupt is decoded as-is.
        """
        body = self.body or b""
        decompressed = _gunzip_if_needed(body)
        if decompressed is not None:
            body = decompressed
        return body.decode("utf-8", errors="replace")

    @classmethod
    def _summarize_body(cls, body: bytes | None) -> str | None:
        """Return a short summary of the error body if available."""
        if not body:
            return None
        body = _gunzip_if_needed(body)
        if body is None:
            return None

        decoded = body.decode("utf-8", errors="replace").strip()
        if len(decoded) > cls.MAX_BODY_SUMMARY_LEN:
            return decoded[: cls.MAX_BODY_SUMMARY_LEN] + "..."
        return decoded


class HttpResponse:
    """Lightweight wrapper around an HTTP response.

    Attributes:
      data: Raw response body bytes (decompressed if the server sent
        `Content-Encoding: gzip`).
      status_code: HTTP status code.
      headers: Response headers as a dict.
      url: The final URL after any redirects.
      encoding: Character encoding parsed from the `Content-Type` header.  Falls
        back to `"utf-8"` when absent.
    """

    __slots__ = ("data", "status_code", "headers", "url", "encoding")

    def __init__(
        self,
        data: bytes,
        status_code: int,
        headers: dict[str, str],
        url: str,
        encoding: str | None = None,
    ):
        self.data = data
        self.status_code = status_code
        self.headers = headers
        self.url = url
        self.encoding = encoding or "utf-8"

    def json(self) -> Any:
        """Parse the response body as JSON."""
        return json.loads(self.text)

    @property
    def text(self) -> str:
        """Decode the response body using the detected charset.

        Automatically decompresses gzipped bodies if intermediate proxies stripped
        the `Content-Encoding: gzip` header.
        """
        data = self.data
        if data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
        return data.decode(self.encoding)

    def __repr__(self) -> str:
        return (
            f"HttpResponse(status={self.status_code}, "
            f"url={self.url!r}, size={len(self.data)})"
        )


def _parse_retry_after(headers) -> float | None:
    """Extract `Retry-After` value from HTTP response headers.

    Handles both formats defined in RFC 7231 §7.1.3:

    * **delta-seconds** — `Retry-After: 120`
    * **HTTP-date** — `Retry-After: Mon, 31 Mar 2026 15:10:00 GMT`

    Args:
      headers: Response headers (dict-like or `http.client.HTTPMessage`).

    Returns:
      Delay in seconds, or `None` if the header is absent or not parseable.
    """
    value = headers.get("Retry-After")
    if value is None:
        return None

    try:
        return float(value)
    except ValueError:
        pass

    try:
        retry_dt = email.utils.parsedate_to_datetime(value)
        delta = (
            retry_dt - datetime.datetime.now(datetime.timezone.utc)
        ).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        logging.warning("Failed to parse Retry-After header value: %r", value)
        return None


def _parse_throttle_control(headers) -> float:
    """Parse `X-Throttling-Control` header for proactive backpressure.

    The header (used by PubChem / NCBI) reports real-time usage across three
    dimensions:

        X-Throttling-Control: Request Count status: Green (12%),
            Request Time status: Yellow (55%), Service status: Green (8%)

    Each dimension has a colour: Green (<50%), Yellow (50–75%), Red (>75%), Black
    (blocked).  We return the worst-case backpressure delay across all dimensions
    so the client can slow down **before** hitting a hard 429/503.

    Args:
      headers: Mapping of response headers.

    Returns:
      Recommended additional delay in seconds (0.0 if Green or header
      is absent).
    """
    value = headers.get("X-Throttling-Control")
    if not value:
        return 0.0

    max_delay = 0.0
    for match in _THROTTLE_STATUS_RE.finditer(value):
        colour = match.group(2)
        delay = _THROTTLE_BACKPRESSURE.get(colour, 0.0)
        if delay > max_delay:
            max_delay = delay
    return max_delay


def _is_retryable_network_error(exc: OSError) -> bool:
    """Return whether a network-level failure is worth retrying.

    Timeouts, connection resets, refused connections, and dropped connections
    are usually transient.  DNS failures, unreachable networks, permission
    errors, and TLS certificate errors usually mean that the environment has no
    network access (e.g. a sandbox) or that the request is misconfigured.
    Retrying them only delays the same failure by several minutes of backoff.

    DNS failures include the errors that a sandbox without network access
    reports, and the system resolver already retries before returning them.

    Args:
      exc: The exception raised by `urllib.request.urlopen`, excluding
        `urllib.error.HTTPError`.

    Returns:
      `True` if the request should be retried.
    """
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if not isinstance(reason, OSError):
        # e.g. `URLError("unknown url type: ...")`.
        return False
    if isinstance(reason, (socket.gaierror, ssl.SSLCertVerificationError)):
        return False
    if isinstance(reason, ssl.SSLError):
        # `SSLError.errno` holds an OpenSSL code, not an `errno` value.
        return True
    return reason.errno not in _NON_RETRYABLE_ERRNOS


class HttpClient:
    """Rate-limited HTTP client with automatic retries and backoff.

    Uses `urllib.request` as the transport layer. Handles gzip decompression,
    charset detection, and streaming iteration internally.

    Example:

        chembl_api = HttpClient(
            "https://www.ebi.ac.uk/chembl/api/data/",
            qps=5,
            jitter=0.5,
        )
        data = chembl_api.fetch_json("molecule/CHEMBL25.json")
    """

    def __init__(
        self,
        base_url: str,
        qps: float,
        *,
        default_headers: dict[str, str] | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout: float = DEFAULT_TIMEOUT_SECS,
        backoff_base: float = DEFAULT_BACKOFF_BASE_SECS,
        backoff_max: float = DEFAULT_BACKOFF_MAX_SECS,
        jitter: float = DEFAULT_JITTER_SECS,
        user_agent: str | None = None,
        retryable_status_codes: frozenset[int] = RETRYABLE_STATUS_CODES,
        referer: str | None = None,
    ):
        """Rate-limited HTTP client with automatic retries and backoff.

        Args:
          base_url: Base URL of the API (e.g. "https://eutils.ncbi.nlm.nih.gov/").
          qps: Maximum queries per second (steady-state).
          default_headers: Default HTTP headers to include in every request.
          max_retries: Maximum retry attempts for transient errors.  The total
            number of attempts is `max_retries + 1`.
          timeout: Default per-request timeout in seconds.
          backoff_base: Base delay (seconds) for exponential backoff.
          backoff_max: Cap on backoff delay (seconds).
          jitter: Maximum random jitter (seconds) added uniformly to each backoff
            delay.
          user_agent: Default `User-Agent` header value.  Falls back to the
            `POLITE_HTTP_USER_AGENT` env var.
          retryable_status_codes: HTTP status codes that trigger a retry.
          referer: Optional value for the HTTP `Referer` header sent with every
            request.
        """
        self.base_url = base_url
        parsed = urllib.parse.urlparse(base_url)
        if not parsed.scheme or not parsed.netloc or not parsed.hostname:
            raise ValueError(f"base_url must be an absolute URL: {base_url!r}")
        self.hostname: str = parsed.hostname
        self.max_retries = max_retries
        self.timeout = timeout
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.jitter = jitter
        self.user_agent = user_agent or os.environ.get(USER_AGENT_ENV_VAR, "")
        self.retryable_status_codes = retryable_status_codes
        self.default_headers = default_headers or {}
        safe_backoff = (
            backoff_max if math.isfinite(backoff_max) and backoff_max > 0.0 else 0.0
        )
        safe_jitter = jitter if math.isfinite(jitter) and jitter > 0.0 else 0.0
        backoff_budget = safe_backoff + safe_jitter + _RESERVATION_HEADROOM_SECS
        max_ahead = (
            max(_DEFAULT_MAX_RESERVATION_AHEAD_SECS, backoff_budget)
            if math.isfinite(backoff_budget)
            else _DEFAULT_MAX_RESERVATION_AHEAD_SECS
        )
        self._limiter = _RateLimiter(
            self.hostname, qps=qps, max_reservation_ahead=max_ahead
        )
        self._next_min_sleep = 0.0
        self._referer = referer

    def wait(self, min_sleep: float = 0.0) -> None:
        """Wait for the rate limiter without making a request.

        Useful for non-`fetch` operations that still need to respect the
        cross-process rate limit — for example, polling loops or pre-streaming
        handshakes.

        Args:
          min_sleep: Minimum time to sleep in seconds before returning.
        """
        self._limiter.wait(min_sleep=min_sleep)

    def _compute_backoff(self, attempt: int, retry_after: float | None = None) -> float:
        """Compute the delay before the next retry.

        Uses exponential backoff `base * 2^attempt` capped at `backoff_max`, with
        optional uniform jitter.  If the server provided a `Retry-After` value, the
        returned delay is at least that large.

        Args:
          attempt: Zero-based retry attempt number (0 = first *retry*).
          retry_after: Optional server `Retry-After` value in seconds.

        Returns:
          Delay in seconds.
        """
        delay = self.backoff_base * (2**attempt)
        if retry_after is not None:
            delay = max(delay, retry_after)
        delay = min(delay, self.backoff_max)
        if self.jitter > 0:
            delay += random.uniform(0, self.jitter)
        return delay

    def _resolve_url(self, url: str) -> str:
        """Resolve *url* against `base_url`."""
        if "://" not in url:
            return urllib.parse.urljoin(self.base_url, url)
        if not url.startswith(self.base_url):
            raise ValueError(f"URL {url!r} does not match base_url {self.base_url!r}")
        return url

    def _build_request(
        self,
        url: str,
        method: str,
        headers: dict[str, str] | None,
        data: bytes | None,
        json_body: Any | None,
    ) -> urllib.request.Request:
        """Build a `urllib.request.Request` from the given parameters."""
        merged_headers = {
            "User-Agent": self.user_agent,
            "Accept-Encoding": "gzip",
        }
        if self._referer:
            merged_headers["Referer"] = self._referer
        # Must be last: Give priority to user-provided headers.
        merged_headers.update(self.default_headers)
        if headers:
            merged_headers.update(headers)

        body: bytes | None = data
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            merged_headers.setdefault("Content-Type", "application/json")

        req = urllib.request.Request(
            url,
            data=body,
            headers=merged_headers,
            method=method,
        )
        return req

    def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        json_body: Any | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> HttpResponse:
        """Execute an HTTP request with rate limiting and retries.

        On each attempt the client:

        1. Waits for the rate limiter (cross-process file-lock).
        2. Sends the request via `urllib.request`.
        3. On success (2xx), returns an `HttpResponse`.
        4. On a retryable HTTP error (429, 5xx) or a retryable network error
           (see `_is_retryable_network_error`), sleeps for an exponential
           backoff delay (with optional jitter and `Retry-After` support)
           before retrying.
        5. On a non-retryable HTTP or network error, raises `HttpError`
           immediately.

        Args:
          url: Request URL.
          method: HTTP method (`GET`, `POST`, etc.).
          headers: Extra HTTP headers (merged with the default User-Agent).
          data: Raw request body bytes (mutually exclusive with *json_body*).
          json_body: JSON-serializable request body.  Automatically sets
            `Content-Type: application/json`.
          timeout: Per-request timeout in seconds (overrides the client-level
            default).
          max_retries: Override for the maximum number of retry attempts.

        Returns:
          `HttpResponse` containing the response data.

        Raises:
          HttpError: On non-retryable HTTP errors or after exhausting all
              retry attempts.
          ValueError: If both *data* and *json_body* are provided.
        """
        with self._open_stream(
            url, method, headers, data, json_body, timeout, max_retries
        ) as resp:
            stream = _maybe_decompress(resp)
            body = stream.read()
            encoding = resp.headers.get_content_charset() or DEFAULT_CHARSET
            return HttpResponse(
                data=body,
                status_code=resp.status,
                headers=dict(resp.headers),
                url=resp.url,
                encoding=encoding,
            )

    def fetch_json(self, url: str, **kwargs) -> Any:
        """Fetch a URL and parse the response as JSON.

        Convenience wrapper around `fetch()` that adds an
        `Accept: application/json` header (if not already set) and returns the
        parsed JSON body.

        Args:
          url: URL to fetch.
          **kwargs: Keyword arguments to pass to `fetch()`.

        Returns:
          Parsed JSON (dict, list, str, etc.).

        Raises:
          HttpError: On HTTP or network errors.
          json.JSONDecodeError: If the response body is not valid JSON.
        """
        hdrs = kwargs.pop("headers", None) or {}
        hdrs.setdefault("Accept", "application/json")
        resp = self.fetch(url, headers=hdrs, **kwargs)
        return resp.json()

    def fetch_bytes(self, url: str, **kwargs) -> bytes:
        """Fetch a URL and return the raw response body.

        Convenience wrapper for binary downloads (PDFs, images, archives, etc.).

        Args:
          url: URL to fetch.
          **kwargs: Keyword arguments to pass to `fetch()`.

        Returns:
          Raw response bytes.

        Raises:
          HttpError: On HTTP or network errors.
        """
        return self.fetch(url, **kwargs).data

    def fetch_text(self, url: str, **kwargs) -> str:
        """Fetch a URL and return the response body as a decoded string.

        Convenience wrapper for text-based APIs (XML, TSV, plain text).

        Args:
          url: URL to fetch.
          **kwargs: Keyword arguments to pass to `fetch()`.

        Returns:
          Response body decoded using the charset from Content-Type.

        Raises:
          HttpError: On HTTP or network errors.
        """
        return self.fetch(url, **kwargs).text

    @contextlib.contextmanager
    def _open_stream(
        self,
        url: str,
        method: str,
        headers: dict[str, str] | None,
        data: bytes | None,
        json_body: Any | None,
        timeout: float | None,
        max_retries: int | None = None,
    ) -> Iterator[http.client.HTTPResponse]:
        """Open an HTTP response with rate limiting and retries (internal).

        Handles argument validation, rate limiting, request dispatch, and
        error checking.  Yields the raw `http.client.HTTPResponse` and
        guarantees `response.close()` on exit.

        The **connection phase** (before any data flows) is retried on
        transient errors (429, 5xx) with the same backoff logic as
        `fetch()`.  Once a 2xx response is yielded, no further retries
        are attempted — streaming data is not idempotently resumable.

        On **2xx responses** that include an `X-Throttling-Control`
        header, proactive backpressure is applied so the next request
        is delayed before hitting a hard limit.

        Args:
          url: Request URL.
          method: HTTP method.
          headers: Extra HTTP headers.
          data: Raw request body bytes.
          json_body: JSON-serializable request body.
          timeout: Per-request timeout override.
          max_retries: Override for maximum connection retry attempts.

        Yields:
          An open `http.client.HTTPResponse` ready for streaming reads.

        Raises:
          HttpError: On HTTP errors (non-2xx status) or network errors.
          ValueError: If both *data* and *json_body* are provided.
        """
        if data is not None and json_body is not None:
            raise ValueError("Cannot specify both 'data' and 'json_body'.")

        url = self._resolve_url(url)

        effective_timeout = timeout if timeout is not None else self.timeout
        effective_retries = max_retries if max_retries is not None else self.max_retries

        last_exc: Exception | None = None
        next_min_sleep = 0.0
        for attempt in range(effective_retries + 1):
            current_min_sleep = max(next_min_sleep, self._next_min_sleep)
            self._limiter.wait(min_sleep=current_min_sleep)
            self._next_min_sleep = 0.0
            req = self._build_request(url, method, headers, data, json_body)

            try:
                response = urllib.request.urlopen(req, timeout=effective_timeout)
            except urllib.error.HTTPError as exc:
                status = exc.code
                error_body = exc.read()
                retry_after = _parse_retry_after(exc.headers)
                exc.close()

                if (
                    status in self.retryable_status_codes
                    and attempt < effective_retries
                ):
                    next_min_sleep = self._compute_backoff(attempt, retry_after)
                    logging.info(
                        "HttpClient[%s]: HTTP %d from %s — retrying in ≥%.1fs"
                        " (attempt %d/%d)",
                        self.hostname,
                        status,
                        url,
                        next_min_sleep,
                        attempt + 1,
                        effective_retries + 1,
                    )
                    last_exc = HttpError(
                        f"HTTP Error {status} while fetching {url}",
                        status_code=status,
                        body=error_body,
                        url=url,
                    )
                    continue

                hint = ""
                if status == 403:
                    hint = (
                        f" (Hint: this may be caused by the User-Agent"
                        f" '{self.user_agent}'. Override it by setting the environment"
                        f" variable {USER_AGENT_ENV_VAR}, e.g.:"
                        f' {USER_AGENT_ENV_VAR}="<enter_your_custom_user_agent>"'
                        f" python3 script.py ...)"
                    )
                raise HttpError(
                    f"HTTP Error {status} while fetching {url}{hint}",
                    status_code=status,
                    body=error_body,
                    url=url,
                ) from exc
            except (urllib.error.URLError, OSError) as exc:
                if _is_retryable_network_error(exc) and attempt < effective_retries:
                    next_min_sleep = self._compute_backoff(attempt)
                    logging.info(
                        "HttpClient[%s]: Network error (%s) — retrying in ≥%.1fs"
                        " (attempt %d/%d)",
                        self.hostname,
                        exc,
                        next_min_sleep,
                        attempt + 1,
                        effective_retries + 1,
                    )
                    last_exc = exc
                    continue
                raise HttpError(
                    f"Network error fetching {url}: {exc}", url=url
                ) from exc

            # 2xx success.
            throttle_delay = _parse_throttle_control(response.headers)
            if throttle_delay > 0:
                logging.info(
                    "HttpClient[%s]: X-Throttling-Control backpressure %.1fs from %s",
                    self.hostname,
                    throttle_delay,
                    url,
                )
                self._next_min_sleep = throttle_delay

            try:
                yield response
            finally:
                response.close()
            return

        # Should not be reachable.
        raise HttpError(
            f"Max retries ({effective_retries}) exceeded for {url}",
            url=url,
        ) from last_exc

    def stream_lines(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        json_body: Any | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> Iterator[str]:
        """Stream an HTTP response line-by-line without buffering.

        Useful for large result sets (e.g. UniProt `/stream` which can
        return up to 10M lines).  The response is streamed via
        `urllib.request` with automatic gzip decompression.

        Rate-limits before each attempt.  The **connection phase** is
        retried on transient errors (429, 5xx), but once data starts
        streaming, no further retries are attempted.

        Args:
          url: Request URL.
          method: HTTP method.
          headers: Extra HTTP headers.
          data: Raw request body bytes (mutually exclusive with *json_body*).
          json_body: JSON-serializable request body.
          timeout: Per-request timeout in seconds (overrides the client default).
            This is the timeout for the initial connection, not for reading
            individual lines.
          max_retries: Override for maximum connection retry attempts.

        Yields:
          Each line of the response body, decoded as text (trailing newline
          stripped).

        Raises:
          HttpError: On HTTP errors (non-2xx status).
        """
        with self._open_stream(
            url, method, headers, data, json_body, timeout, max_retries
        ) as response:
            stream = _maybe_decompress(response)
            encoding = response.headers.get_content_charset() or DEFAULT_CHARSET
            for raw_line in stream:
                line = raw_line.decode(encoding).rstrip("\r\n")
                yield line

    def stream_bytes(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        json_body: Any | None = None,
        timeout: float | None = None,
        chunk_size: int = 8192,
        max_retries: int | None = None,
    ) -> Iterator[bytes]:
        """Stream an HTTP response as raw byte chunks without buffering.

        Symmetric with `stream_lines` but for binary content (PDFs, archives,
        images, etc.).  Each iteration yields a chunk of up to *chunk_size* bytes.
        Chunks are **transfer-decoded**: if the server applied
        `Content-Encoding: gzip` in transit, the yielded bytes are the
        decompressed content.

        Rate-limits before each attempt.  The **connection phase** is retried on
        transient errors (429, 5xx), but once data starts streaming, no further
        retries are attempted.

        Example:

            with open("paper.pdf", "wb") as f:
                for chunk in client.stream_bytes(url):
                    f.write(chunk)

        Args:
          url: Request URL.
          method: HTTP method.
          headers: Extra HTTP headers.
          data: Raw request body bytes (mutually exclusive with *json_body*).
          json_body: JSON-serializable request body.
          timeout: Per-request timeout in seconds (overrides the client default).
            This is the timeout for the initial connection, not for reading
            individual chunks.
          chunk_size: Maximum number of bytes per yielded chunk.
          max_retries: Override for maximum connection retry attempts.

        Yields:
          Non-empty `bytes` chunks of the response body.

        Raises:
          HttpError: On HTTP errors (non-2xx status).
        """
        with self._open_stream(
            url, method, headers, data, json_body, timeout, max_retries
        ) as response:
            stream = _maybe_decompress(response)
            while True:
                chunk = stream.read(chunk_size)
                if not chunk:
                    break
                yield chunk
