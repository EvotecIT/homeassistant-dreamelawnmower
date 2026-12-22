"""Async HTTP health checks using the existing FLV result contract."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from urllib.parse import urljoin, urlsplit

from aiohttp import (
    ClientError,
    ClientResponse,
    ClientSession,
    ClientTimeout,
    DummyCookieJar,
)

from .public_download import request_proxy
from .stream_health import (
    DreameLawnMowerStreamUrlProbeResult,
    _probe_chunk,
    _with_elapsed,
)


async def _open_stream(
    session: ClientSession, probe: ClientSession, url: str,
) -> ClientResponse:
    # A redirect can switch between an authenticated proxy and a direct route.
    for _ in range(10):
        headers: dict[str, str] = {}
        proxy, proxy_headers = await request_proxy(session, url, headers)
        response = await probe.get(
            url, headers=headers, proxy=proxy, proxy_headers=proxy_headers,
            allow_redirects=False,
        )
        location = response.headers.get("Location")
        if response.status not in (301, 302, 303, 307, 308) or not location:
            return response
        response.release()
        try:
            url = urljoin(url, location)
            parsed = urlsplit(url)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname
                    or parsed.username is not None):
                raise ClientError("Invalid stream redirect")
        except ValueError as error:
            raise ClientError("Invalid stream redirect") from error
    raise ClientError("Too many stream redirects")


async def async_probe_stream_url(
    stream_url: str | None,
    *,
    session: ClientSession,
    timeout: float = 3.0,
    read_bytes: int = 16,
    attempts: int = 1,
    local_runtime: bool = False,
    retry_interval: float = 0.25,
    on_stream_open: Callable[[], Awaitable[None]] | None = None,
) -> DreameLawnMowerStreamUrlProbeResult:
    """Read only the FLV signature, retaining the response during the callback.

    The callback owns its cancellation cleanup. HTTP deadlines cover opening and
    reading the stream; they must not close it during native route inspection.
    """
    if not stream_url:
        return DreameLawnMowerStreamUrlProbeResult(
            available=False,
            error_category="missing_url",
            error="stream_url_missing",
        )
    started = time.monotonic()
    if session.closed or session.connector is None:
        return DreameLawnMowerStreamUrlProbeResult(
            available=False,
            error_category="url_error",
            error="session_closed",
        )
    max_attempts = max(int(attempts), 1)
    async with ClientSession(
        connector=session.connector,
        connector_owner=False,
        cookie_jar=DummyCookieJar(),
        timeout=ClientTimeout(total=None),
        auto_decompress=False,
        headers={
            "User-Agent": "dreame-lawn-mower-probe",
            "Accept-Encoding": "identity",
        },
    ) as probe_session:
        for attempt in range(1, max_attempts + 1):
            response = None
            try:
                async with asyncio.timeout(max(timeout, 0.1)):
                    if local_runtime:
                        # Only the XP2P endpoint itself can qualify this route.
                        response = await probe_session.get(
                            stream_url, allow_redirects=False,
                        )
                    else:
                        response = await _open_stream(
                            session, probe_session, stream_url,
                        )
                    if response.status >= (300 if local_runtime else 400):
                        result = DreameLawnMowerStreamUrlProbeResult(
                            available=False,
                            error_category="http_error",
                            status_code=response.status,
                            content_type=response.headers.get("Content-Type"),
                            attempts=attempt,
                            error=f"http_error_{response.status}",
                        )
                    else:
                        try:
                            chunk = await response.content.readexactly(
                                min(max(read_bytes, 0), 3),
                            )
                        except asyncio.IncompleteReadError as err:
                            chunk = err.partial
                        result = _probe_chunk(
                            response.status,
                            response.headers.get("Content-Type"),
                            chunk,
                            attempts=attempt,
                            elapsed_seconds=0,
                        )
                if result.flv_header_present and on_stream_open is not None:
                    await on_stream_open()
            except TimeoutError:
                result = DreameLawnMowerStreamUrlProbeResult(
                    available=False,
                    error_category="timeout",
                    attempts=attempt,
                    error="timeout",
                )
            except (ClientError, OSError) as err:
                result = DreameLawnMowerStreamUrlProbeResult(
                    available=False,
                    error_category="url_error",
                    attempts=attempt,
                    error=f"url_error_{type(err).__name__}",
                )
            finally:
                if response is not None:
                    response.close()
            if result.flv_header_present or attempt == max_attempts:
                return _with_elapsed(result, started)
            await asyncio.sleep(max(retry_interval, 0))
    raise AssertionError("At least one stream probe attempt is required")
