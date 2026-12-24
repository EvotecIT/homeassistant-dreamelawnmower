"""Authenticated, private delivery of mower point-cloud files."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn, TypedDict

from aiohttp import web
from homeassistant.components.http.decorators import require_admin
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.http import HomeAssistantView

from .const import DOMAIN
from .control_options import active_map_index, current_map_index
from .diagnostic_events import record_diagnostic_event
from .dreame_lawn_mower_client import (
    DreameLawnMowerPointCloudDownload,
    DreameLawnMowerPointCloudError,
)
from .dreame_lawn_mower_client.feature_capabilities import FEATURE_POINT_CLOUD
from .feature_capabilities import coordinator_feature_capabilities
from .performance import format_performance_sample
from .runtime_data import get_coordinator

if TYPE_CHECKING:
    from .coordinator import DreameLawnMowerCoordinator


class _PointCloudDownloadOptions(TypedDict, total=False):
    """Existing keyword options supplied to the owning async client."""

    map_index: int
    allow_stored: bool
    allow_unscoped_stored: bool


_LOGGER = logging.getLogger(__name__)

POINT_CLOUD_API_DATA_KEY = "point_cloud_api"
POINT_CLOUD_API_PATH = f"/api/{DOMAIN}/point-cloud"
POINT_CLOUD_CACHE_TTL_SECONDS = 300.0
POINT_CLOUD_CACHE_MAX_ENTRIES = 4
POINT_CLOUD_CACHE_MAX_BYTES = 64 * 1024 * 1024
POINT_CLOUD_PROBLEM_SCHEMA_VERSION = 1

_POINT_CLOUD_PROBLEM_STATUS = {
    "point_cloud_generation_in_progress": 409,
    "point_cloud_invalid_request": 400,
    "point_cloud_timeout": 504,
    "point_cloud_not_published": 504,
    "point_cloud_download_invalid": 504,
    "point_cloud_entry_reloaded": 503,
    "point_cloud_download_unsupported": 503,
    "point_cloud_mower_request_rejected": 502,
}
_POINT_CLOUD_PROBLEM_TITLE = {
    "point_cloud_generation_in_progress": "3D map generation already in progress",
    "point_cloud_invalid_request": "Invalid 3D map request",
    "point_cloud_timeout": "3D map generation timed out",
    "point_cloud_not_published": "The mower did not publish a fresh 3D map",
    "point_cloud_download_invalid": "The generated 3D map could not be used",
    "point_cloud_entry_reloaded": "The mower integration was reloaded",
    "point_cloud_download_unsupported": "3D map download is unavailable",
    "point_cloud_mower_request_failed": "The mower rejected the 3D map request",
    "point_cloud_mower_request_rejected": "The cloud rejected the 3D map request",
    "point_cloud_mower_response_invalid": "The mower returned an invalid response",
    "point_cloud_failed": "3D map unavailable",
}


def _exception_type_name(error: BaseException) -> str:
    """Return a privacy-safe exception classifier without message or payload."""
    exception_type = type(error)
    if exception_type.__module__ == "builtins":
        return exception_type.__qualname__
    return f"{exception_type.__module__}.{exception_type.__qualname__}"


def point_cloud_api_path(entry_id: str, map_index: int) -> str:
    """Return the local authenticated API path advertised to frontends."""
    return f"{POINT_CLOUD_API_PATH}/{entry_id}/{map_index}"


def current_point_cloud_api_path(
    entry_id: str,
    app_maps: Mapping[str, Any] | None,
    batch_device_data: Mapping[str, Any] | None = None,
    *,
    selected_map_index: int | None = None,
) -> str:
    """Return the API path for the coordinator's current map scope."""
    return point_cloud_api_path(
        entry_id,
        current_map_index(
            app_maps,
            batch_device_data,
            selected_map_index=selected_map_index,
        ),
    )


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    """Store a generated point cloud briefly in private process memory."""

    created_at: float
    download: DreameLawnMowerPointCloudDownload


@dataclass(frozen=True, slots=True)
class _FailureEntry:
    """Remember one retryable failure for its advertised backoff window."""

    created_at: float
    epoch: int
    error: DreameLawnMowerPointCloudError


@dataclass(frozen=True, slots=True)
class _InflightGeneration:
    """Track one generation and the config-entry lifetime that started it."""

    epoch: int
    allow_stored: bool
    task: asyncio.Task[DreameLawnMowerPointCloudDownload]


@dataclass(frozen=True, slots=True)
class _StoredPointCloudPolicy:
    """Describe which stored object-discovery routes are safe for one map."""

    allow_indexed: bool = False
    allow_unscoped: bool = False


class DreameLawnMowerPointCloudAPI:
    """Coordinate bounded, de-duplicated point-cloud downloads."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        cache_ttl: float = POINT_CLOUD_CACHE_TTL_SECONDS,
        cache_max_entries: int = POINT_CLOUD_CACHE_MAX_ENTRIES,
        cache_max_bytes: int = POINT_CLOUD_CACHE_MAX_BYTES,
    ) -> None:
        self._hass = hass
        self._cache_ttl = cache_ttl
        self._cache_max_entries = max(0, cache_max_entries)
        self._cache_max_bytes = max(0, cache_max_bytes)
        self._cache: OrderedDict[tuple[str, int], _CacheEntry] = OrderedDict()
        self._cache_expiry_handles: dict[
            tuple[str, int], asyncio.TimerHandle
        ] = {}
        self._failures: OrderedDict[str, _FailureEntry] = OrderedDict()
        self._inflight: dict[tuple[str, int], _InflightGeneration] = {}
        self._entry_epochs: dict[str, int] = {}

    async def async_get(
        self,
        entry_id: str,
        map_index: int,
        *,
        refresh: bool = False,
    ) -> DreameLawnMowerPointCloudDownload:
        """Return one private point cloud, reusing recent/in-flight work."""
        coordinator = self._coordinator(entry_id)
        key = (entry_id, map_index)
        requested_at = time.monotonic()
        cached = self._fresh_cache_entry(key, requested_at)
        if cached is not None and not refresh:
            return cached.download

        epoch = self._entry_epochs.get(entry_id, 0)
        failed = self._fresh_failure_error(key, requested_at, epoch=epoch)
        if failed is not None:
            raise failed

        inflight = self._inflight.get(key)
        if inflight is not None:
            if inflight.epoch == epoch:
                if refresh and inflight.allow_stored:
                    completed = await self._async_wait_for_stored_generation(
                        key,
                        inflight,
                    )
                    if completed is not None and completed.source == "generated":
                        return completed
                    return await self.async_get(
                        entry_id,
                        map_index,
                        refresh=True,
                    )
                return await asyncio.shield(inflight.task)
            await self._async_discard_stale_generation(key, inflight)
            return await self.async_get(entry_id, map_index, refresh=refresh)

        other_generation = next(
            (
                (other_key, generation)
                for other_key, generation in self._inflight.items()
                if other_key[0] == entry_id
            ),
            None,
        )
        if other_generation is not None:
            other_key, inflight = other_generation
            if inflight.epoch != epoch:
                await self._async_discard_stale_generation(other_key, inflight)
                return await self.async_get(entry_id, map_index, refresh=refresh)
            self._reject_request(
                coordinator,
                DreameLawnMowerPointCloudError(
                    "Another point-cloud generation is already in progress "
                    "for this mower.",
                    code="point_cloud_generation_in_progress",
                    stage="queue",
                    public_message=(
                        "A 3D map is already being generated for this mower."
                    ),
                    retry_after_seconds=5,
                ),
            )

        stored_policy = _stored_point_cloud_policy(coordinator, map_index)
        allow_stored = not refresh and stored_policy.allow_indexed
        allow_unscoped_stored = not refresh and stored_policy.allow_unscoped
        generation = self._async_generate(
            key,
            coordinator,
            epoch=epoch,
            allow_stored=allow_stored,
            allow_unscoped_stored=allow_unscoped_stored,
        )
        create_task = getattr(self._hass, "async_create_task", None)
        if callable(create_task):
            task = create_task(
                generation,
                name=f"{DOMAIN} point cloud {entry_id}:{map_index}",
            )
        else:
            task = asyncio.create_task(
                generation,
                name=f"{DOMAIN} point cloud {entry_id}:{map_index}",
            )
        inflight = _InflightGeneration(
            epoch=epoch,
            allow_stored=allow_stored,
            task=task,
        )
        self._inflight[key] = inflight
        task.add_done_callback(
            lambda completed, *, inflight_key=key: self._generation_done(
                inflight_key,
                completed,
            )
        )

        # The HTTP requester may disconnect while asyncio.to_thread keeps running.
        # Shield the shared generation so another request joins it instead of
        # launching a second mower-side job.
        return await asyncio.shield(inflight.task)

    async def _async_wait_for_stored_generation(
        self,
        key: tuple[str, int],
        inflight: _InflightGeneration,
    ) -> DreameLawnMowerPointCloudDownload | None:
        """Wait for stored-capable work before starting a forced refresh."""
        try:
            return await asyncio.shield(inflight.task)
        except Exception:  # noqa: BLE001 - the refresh starts independently.
            return None
        finally:
            if (
                inflight.task.done()
                and self._inflight.get(key) is inflight
            ):
                self._inflight.pop(key, None)

    async def _async_discard_stale_generation(
        self,
        key: tuple[str, int],
        inflight: _InflightGeneration,
    ) -> None:
        """Wait for old-entry work to finish without returning its result."""
        try:
            await asyncio.shield(inflight.task)
        except Exception:  # noqa: BLE001 - stale result and details are discarded.
            pass
        if self._inflight.get(key) is inflight:
            self._inflight.pop(key, None)

    @callback
    def purge_entry(self, entry_id: str) -> None:
        """Discard private cache state for one unloaded entry."""
        for key in [key for key in self._cache if key[0] == entry_id]:
            self._remove_cache_entry(key)
        self._failures.pop(entry_id, None)
        self._entry_epochs[entry_id] = self._entry_epochs.get(entry_id, 0) + 1

    async def _async_generate(
        self,
        key: tuple[str, int],
        coordinator: DreameLawnMowerCoordinator,
        *,
        epoch: int,
        allow_stored: bool,
        allow_unscoped_stored: bool,
    ) -> DreameLawnMowerPointCloudDownload:
        """Run and cache one generation independently of HTTP waiters."""
        performance = getattr(coordinator, "performance", None)
        cycle = (
            performance.start("point_cloud_generation")
            if performance is not None and hasattr(performance, "start")
            else None
        )
        download_options: _PointCloudDownloadOptions = {
            "map_index": key[1],
            "allow_stored": allow_stored,
        }
        if allow_unscoped_stored != allow_stored:
            download_options["allow_unscoped_stored"] = allow_unscoped_stored
        sample = None
        download: DreameLawnMowerPointCloudDownload
        try:
            if self._entry_epochs.get(key[0], 0) != epoch:
                raise DreameLawnMowerPointCloudError(
                    "The mower entry changed before point-cloud generation started.",
                    code="point_cloud_entry_reloaded",
                    stage="lifecycle",
                    public_message=(
                        "The mower integration was reloaded before the 3D map "
                        "request started."
                    ),
                    retry_after_seconds=2,
                )
            if cycle is not None:
                download = await cycle.measure(
                    "generate_download_validate",
                    lambda: coordinator.client.async_download_app_map_point_cloud(
                        **download_options,
                    ),
                )
            else:
                download = (
                    await coordinator.client.async_download_app_map_point_cloud(
                        **download_options,
                    )
                )
            if self._entry_epochs.get(key[0], 0) != epoch:
                raise DreameLawnMowerPointCloudError(
                    "The mower entry changed during point-cloud generation.",
                    code="point_cloud_entry_reloaded",
                    stage="lifecycle",
                    public_message=(
                        "The mower integration was reloaded while generating the "
                        "3D map."
                    ),
                    retry_after_seconds=2,
                )
        except DreameLawnMowerPointCloudError as err:
            sample = cycle.finish(outcome=err.code) if cycle is not None else None
            self._record_generation_failure(
                coordinator,
                err,
                sample,
                map_index=key[1],
                allow_stored=allow_stored,
                allow_unscoped_stored=allow_unscoped_stored,
            )
            self._remember_failure(key, epoch, err)
            raise
        except Exception as err:
            public_error = DreameLawnMowerPointCloudError(
                "Unexpected point-cloud generation failure.",
                code="point_cloud_failed",
                stage="generation",
                public_message="The mower point cloud is temporarily unavailable.",
                retry_after_seconds=10,
            )
            sample = (
                cycle.finish(outcome=public_error.code)
                if cycle is not None
                else None
            )
            self._record_generation_failure(
                coordinator,
                public_error,
                sample,
                map_index=key[1],
                allow_stored=allow_stored,
                allow_unscoped_stored=allow_unscoped_stored,
                unexpected_error=err,
            )
            self._remember_failure(key, epoch, public_error)
            raise public_error from err
        else:
            if cycle is not None:
                sample = cycle.finish()
                total, phases = format_performance_sample(sample)
                _LOGGER.info(
                    "Dreame mower performance: operation=point_cloud_generation "
                    "outcome=completed total=%.3fs phases=%s",
                    total,
                    phases,
                )
            self._record_generation_success(
                coordinator,
                download,
                sample,
            )

        created_at = time.monotonic()
        self._failures.pop(key[0], None)
        self._remove_cache_entry(key)
        self._cache[key] = _CacheEntry(
            created_at=created_at,
            download=download,
        )
        self._cache_expiry_handles[key] = asyncio.get_running_loop().call_later(
            max(0.0, self._cache_ttl),
            self._expire_cache_entry,
            key,
            created_at,
        )
        self._cache.move_to_end(key)
        while (
            len(self._cache) > self._cache_max_entries
            or sum(len(item.download.content) for item in self._cache.values())
            > self._cache_max_bytes
        ):
            oldest_key = next(iter(self._cache))
            self._remove_cache_entry(oldest_key)
        return download

    def _record_generation_success(
        self,
        coordinator: DreameLawnMowerCoordinator,
        download: DreameLawnMowerPointCloudDownload,
        sample: Any,
    ) -> None:
        """Keep coordinate-free evidence that 3D generation recovered."""
        record_observed = getattr(
            coordinator, "record_feature_capability_observed", None
        )
        if callable(record_observed):
            record_observed(FEATURE_POINT_CLOUD)
        context: dict[str, Any] = {
            "map_index": download.map_index,
            "source": download.source,
            "point_count": download.metadata.points,
            "total_bytes": download.metadata.total_bytes,
            "data_encoding": download.metadata.data_encoding,
            "feature_capabilities": coordinator_feature_capabilities(coordinator),
        }
        if sample is not None:
            context["duration_ms"] = round(sample.total_seconds * 1000, 1)
        record_diagnostic_event(
            coordinator,
            code="point_cloud_completed",
            source="point_cloud_api",
            severity="info",
            message="The mower 3D map request completed successfully.",
            context=context,
        )

    def _reject_request(
        self,
        coordinator: DreameLawnMowerCoordinator,
        error: DreameLawnMowerPointCloudError,
    ) -> NoReturn:
        """Record and raise a safe request-level point-cloud failure."""
        record_diagnostic_event(
            coordinator,
            code=error.code,
            source="point_cloud_api",
            message=error.public_message,
            context={
                "stage": error.stage,
                "retryable": error.retryable,
                "retry_after_seconds": error.retry_after_seconds,
            },
        )
        _LOGGER.warning(
            "Dreame point-cloud request failed: code=%s stage=%s retryable=%s",
            error.code,
            error.stage,
            error.retryable,
        )
        raise error

    def _record_generation_failure(
        self,
        coordinator: DreameLawnMowerCoordinator,
        error: DreameLawnMowerPointCloudError,
        sample: Any,
        *,
        map_index: int,
        allow_stored: bool,
        allow_unscoped_stored: bool,
        unexpected_error: Exception | None = None,
    ) -> None:
        """Keep one privacy-safe failure event and benchmark sample."""
        context: dict[str, Any] = {
            "stage": error.stage,
            "retryable": error.retryable,
            "retry_after_seconds": error.retry_after_seconds,
            "timeout_seconds": error.timeout_seconds,
            "vendor_error_code": error.vendor_error_code,
            "map_index": map_index,
            "allow_stored": allow_stored,
            "allow_unscoped_stored": allow_unscoped_stored,
            "feature_capabilities": coordinator_feature_capabilities(coordinator),
        }
        context.update(error.safe_diagnostics())
        exception_type = None
        if unexpected_error is not None:
            exception_type = _exception_type_name(unexpected_error)
            context["exception_type"] = exception_type
            if unexpected_error.__cause__ is not None:
                context["cause_exception_type"] = _exception_type_name(
                    unexpected_error.__cause__
                )
        if sample is not None:
            context["duration_ms"] = round(sample.total_seconds * 1000, 1)
            total, phases = format_performance_sample(sample)
        else:
            total, phases = 0.0, "none"
        record_diagnostic_event(
            coordinator,
            code=error.code,
            source="point_cloud_api",
            message=error.public_message,
            context=context,
        )
        _LOGGER.warning(
            "Dreame mower performance: operation=point_cloud_generation "
            "outcome=%s total=%.3fs phases=%s stage=%s retryable=%s "
            "exception_type=%s",
            error.code,
            total,
            phases,
            error.stage,
            error.retryable,
            exception_type or "none",
        )

    @callback
    def _generation_done(
        self,
        key: tuple[str, int],
        task: asyncio.Task[DreameLawnMowerPointCloudDownload],
    ) -> None:
        """Retire an in-flight generation only after its actual work finishes."""
        inflight = self._inflight.get(key)
        if inflight is not None and inflight.task is task:
            self._inflight.pop(key, None)
        if not task.cancelled():
            task.exception()

    def _coordinator(self, entry_id: str) -> DreameLawnMowerCoordinator:
        coordinator = get_coordinator(self._hass, entry_id)
        if coordinator is None:
            raise web.HTTPNotFound(text="Dreame lawn mower entry not found.")
        return coordinator

    def _fresh_cache_entry(
        self,
        key: tuple[str, int],
        now: float,
    ) -> _CacheEntry | None:
        cached = self._cache.get(key)
        if cached is None:
            return None
        if now - cached.created_at >= self._cache_ttl:
            self._remove_cache_entry(key)
            return None
        self._cache.move_to_end(key)
        return cached

    def _fresh_failure_error(
        self,
        key: tuple[str, int],
        now: float,
        *,
        epoch: int,
    ) -> DreameLawnMowerPointCloudError | None:
        """Return a failure with the remaining safe backoff when still active."""
        entry_id = key[0]
        failed = self._failures.get(entry_id)
        if failed is None:
            return None
        retry_after = failed.error.retry_after_seconds or 0
        elapsed = now - failed.created_at
        if failed.epoch != epoch or elapsed >= retry_after:
            self._failures.pop(entry_id, None)
            return None
        self._failures.move_to_end(entry_id)
        return _copy_point_cloud_error(
            failed.error,
            retry_after_seconds=max(1, math.ceil(retry_after - elapsed)),
        )

    @callback
    def _remember_failure(
        self,
        key: tuple[str, int],
        epoch: int,
        error: DreameLawnMowerPointCloudError,
    ) -> None:
        """Throttle retries without retaining private exception details."""
        retry_after = error.retry_after_seconds or 0
        if (
            not error.retryable
            or retry_after <= 0
            or self._entry_epochs.get(key[0], 0) != epoch
        ):
            return
        entry_id = key[0]
        self._failures[entry_id] = _FailureEntry(
            created_at=time.monotonic(),
            epoch=epoch,
            error=_copy_point_cloud_error(error),
        )
        self._failures.move_to_end(entry_id)
        while len(self._failures) > self._cache_max_entries:
            self._failures.popitem(last=False)

    @callback
    def _expire_cache_entry(
        self,
        key: tuple[str, int],
        created_at: float,
    ) -> None:
        """Evict only the cache generation scheduled by this timer."""
        cached = self._cache.get(key)
        if cached is not None and cached.created_at == created_at:
            self._remove_cache_entry(key)

    @callback
    def _remove_cache_entry(self, key: tuple[str, int]) -> None:
        """Remove one cache entry and cancel its pending expiry timer."""
        self._cache.pop(key, None)
        handle = self._cache_expiry_handles.pop(key, None)
        if handle is not None:
            handle.cancel()


def _copy_point_cloud_error(
    error: DreameLawnMowerPointCloudError,
    *,
    retry_after_seconds: int | None = None,
) -> DreameLawnMowerPointCloudError:
    """Copy public failure metadata without retaining private exception text."""
    return DreameLawnMowerPointCloudError(
        "A recent point-cloud generation attempt failed.",
        code=error.code,
        stage=error.stage,
        retryable=error.retryable,
        public_message=error.public_message,
        timeout_seconds=error.timeout_seconds,
        retry_after_seconds=(
            error.retry_after_seconds
            if retry_after_seconds is None
            else retry_after_seconds
        ),
        vendor_error_code=error.vendor_error_code,
        diagnostic_reason=error.diagnostic_reason,
        discovery_route=error.discovery_route,
        generation_acknowledged=error.generation_acknowledged,
        diagnostic_context=error.diagnostic_context,
    )


def _stored_point_cloud_policy(
    coordinator: DreameLawnMowerCoordinator,
    map_index: int,
) -> _StoredPointCloudPolicy:
    """Return safe stored-object routes for the requested active map."""
    app_maps = getattr(coordinator, "app_maps", None)
    if not isinstance(app_maps, Mapping):
        return _StoredPointCloudPolicy()
    maps = app_maps.get("maps")
    if not isinstance(maps, Sequence) or isinstance(
        maps,
        str | bytes | bytearray,
    ):
        return _StoredPointCloudPolicy()
    indices = {
        entry.get("idx")
        for entry in maps
        if isinstance(entry, Mapping)
        and isinstance(entry.get("idx"), int)
        and not isinstance(entry.get("idx"), bool)
        and entry["idx"] >= 0
        and entry.get("created") is not False
    }
    active_index = active_map_index(
        app_maps,
        selected_map_index=getattr(
            coordinator,
            "selected_map_index",
            None,
        ),
    )
    if active_index != map_index or active_index not in indices:
        return _StoredPointCloudPolicy()

    # Cached app-object inventories and OBJ responses are indexed by map, so
    # they remain safe with multiple maps. The 99.20 announcement has no map
    # identity and may be reused only when one created map can own it.
    return _StoredPointCloudPolicy(
        allow_indexed=True,
        allow_unscoped=len(indices) == 1,
    )


class DreameLawnMowerPointCloudView(HomeAssistantView):
    """Serve a generated PCD file to authenticated Home Assistant admins."""

    url = f"{POINT_CLOUD_API_PATH}/{{entry_id}}/{{map_index}}"
    name = "api:dreame_lawn_mower:point_cloud"
    requires_auth = True

    def __init__(self, api: DreameLawnMowerPointCloudAPI) -> None:
        self._api = api

    @require_admin
    async def get(
        self,
        request: web.Request,
        entry_id: str,
        map_index: str,
    ) -> web.Response:
        """Generate and return one private PCD download."""
        started_at = time.monotonic()
        try:
            normalized_index = int(map_index)
        except ValueError:
            return _point_cloud_problem_response(
                DreameLawnMowerPointCloudError(
                    "Invalid point-cloud map index.",
                    code="point_cloud_invalid_request",
                    stage="request",
                    retryable=False,
                    public_message="The 3D map request contains an invalid map index.",
                ),
                elapsed_seconds=time.monotonic() - started_at,
            )
        if not 0 <= normalized_index <= 255:
            return _point_cloud_problem_response(
                DreameLawnMowerPointCloudError(
                    "Invalid point-cloud map index.",
                    code="point_cloud_invalid_request",
                    stage="request",
                    retryable=False,
                    public_message="The 3D map request contains an invalid map index.",
                ),
                elapsed_seconds=time.monotonic() - started_at,
            )

        refresh = request.query.get("refresh") == "1"
        try:
            download = await self._api.async_get(
                entry_id,
                normalized_index,
                refresh=refresh,
            )
        except web.HTTPException:
            raise
        except DreameLawnMowerPointCloudError as err:
            return _point_cloud_problem_response(
                err,
                elapsed_seconds=time.monotonic() - started_at,
            )
        except Exception as err:  # noqa: BLE001 - keep private cloud details private.
            elapsed_seconds = time.monotonic() - started_at
            exception_type = _exception_type_name(err)
            _LOGGER.warning(
                "Dreame point-cloud request failed: code=point_cloud_failed "
                "stage=delivery elapsed=%.3fs retryable=True exception_type=%s",
                elapsed_seconds,
                exception_type,
            )
            return _point_cloud_problem_response(
                DreameLawnMowerPointCloudError(
                    "Unexpected point-cloud delivery failure.",
                    code="point_cloud_failed",
                    stage="delivery",
                    public_message=(
                        "The mower point cloud is temporarily unavailable."
                    ),
                    retry_after_seconds=10,
                ),
                elapsed_seconds=elapsed_seconds,
            )

        elapsed_ms = round((time.monotonic() - started_at) * 1000, 1)
        etag = f'"sha256-{download.content_sha256}"'
        if_none_match = getattr(request, "headers", {}).get("If-None-Match", "")
        cache_control = (
            "private, no-store"
            if refresh
            else (
                f"private, max-age={int(POINT_CLOUD_CACHE_TTL_SECONDS)}, "
                "must-revalidate"
            )
        )
        if not refresh and any(
            candidate.strip() in {etag, "*"}
            for candidate in if_none_match.split(",")
        ):
            return web.Response(
                status=304,
                headers={
                    "Cache-Control": cache_control,
                    "ETag": etag,
                    "Vary": "Authorization",
                    "X-Content-Type-Options": "nosniff",
                    "X-Dreame-Operation-Elapsed-Ms": str(elapsed_ms),
                    "Server-Timing": f"dreame-point-cloud;dur={elapsed_ms}",
                },
            )
        return web.Response(
            body=download.content,
            content_type="application/octet-stream",
            headers={
                "Cache-Control": cache_control,
                "ETag": etag,
                "Vary": "Authorization",
                "Content-Disposition": (
                    f'attachment; filename="dreame-map-{normalized_index}.pcd"'
                ),
                "X-Content-Type-Options": "nosniff",
                "X-Dreame-Operation-Elapsed-Ms": str(elapsed_ms),
                "Server-Timing": f"dreame-point-cloud;dur={elapsed_ms}",
            },
        )


def _point_cloud_problem_response(
    error: DreameLawnMowerPointCloudError,
    *,
    elapsed_seconds: float,
) -> web.Response:
    """Return a bounded, machine-readable, privacy-safe failure response."""
    status = _POINT_CLOUD_PROBLEM_STATUS.get(error.code, 502)
    elapsed_ms = round(max(0.0, elapsed_seconds) * 1000, 1)
    headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Dreame-Problem-Code": error.code,
        "X-Dreame-Problem-Stage": error.stage,
        "X-Dreame-Operation-Elapsed-Ms": str(elapsed_ms),
        "Server-Timing": f"dreame-point-cloud;dur={elapsed_ms}",
    }
    if error.retry_after_seconds is not None:
        headers["Retry-After"] = str(error.retry_after_seconds)
    return web.json_response(
        {
            "schema_version": POINT_CLOUD_PROBLEM_SCHEMA_VERSION,
            "title": _POINT_CLOUD_PROBLEM_TITLE.get(
                error.code,
                "3D map unavailable",
            ),
            "status": status,
            "detail": error.public_message,
            "code": error.code,
            "stage": error.stage,
            "retryable": error.retryable,
            "retry_after_seconds": error.retry_after_seconds,
            "elapsed_ms": elapsed_ms,
            "timeout_seconds": error.timeout_seconds,
            "diagnostics": error.safe_diagnostics(),
        },
        status=status,
        content_type="application/problem+json",
        headers=headers,
    )


@callback
def async_setup_point_cloud_api(
    hass: HomeAssistant,
) -> DreameLawnMowerPointCloudAPI:
    """Register the point-cloud view once per Home Assistant instance."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    existing = domain_data.get(POINT_CLOUD_API_DATA_KEY)
    if isinstance(existing, DreameLawnMowerPointCloudAPI):
        return existing

    api = DreameLawnMowerPointCloudAPI(hass)
    hass.http.register_view(DreameLawnMowerPointCloudView(api))
    domain_data[POINT_CLOUD_API_DATA_KEY] = api
    return api
