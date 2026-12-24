"""Native cloud HTTP contracts against a local aiohttp server."""

from __future__ import annotations

import asyncio
import gzip
import json
from contextlib import asynccontextmanager

import aiohttp
import pytest
from aiohttp import BasicAuth, ClientSession, web

from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.client import (
    DreameLawnMowerClient,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.cloud_session import (
    MAX_CLOUD_RESPONSE_BYTES,
    DreameCloudSession,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.cloud_wire import (
    cloud_headers,
    cloud_login_data,
    cloud_strings,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.exceptions import (
    DreameLawnMowerAuthError,
    DreameLawnMowerConnectionError,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.models import (
    DreameLawnMowerDescriptor,
)

OPTIONS = {
    "username": "account@example.invalid",
    "password": "private-password",
    "country": "eu",
    "account_type": "dreame",
}


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("cached_host", [False, True])
def test_public_current_map_read_uses_native_http(
    monkeypatch, account_type, cached_host,
):
    strings = cloud_strings(account_type)
    seen = []

    async def handler(request):
        seen.append(request.path)
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        if request.path.endswith("/device/info"):
            return web.json_response({"code": 0, "data": {
                "did": "42", strings[8]: "user", strings[35]: "dreame.mower.g2408",
                strings[9]: "hub.example.invalid", strings[10]: "{}",
            }})
        assert request.path == f"/{strings[37]}-hub/{strings[27]}/{strings[38]}"
        body = await request.json()
        assert body["id"] == 101
        assert body["data"]["params"] == {
            "did": "42", "siid": 2, "aiid": 50, "in": [{"m": "g", "t": "MAPL"}],
        }
        return web.json_response({"code": 0, "data": {"result": {"out": [
            {"r": 0, "d": [[0, 0, 1, 1, 0], [1, 1, 1, 1, 0]]},
        ]}}})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": account_type},
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type=account_type, country="eu",
                ), session=session,
            )
            device = client._ensure_device()
            protocol = device._protocol.cloud
            protocol._id = 100
            if cached_host:
                protocol._host = "hub.example.invalid"

            def unexpected_sync(*args, **kwargs):
                pytest.fail("Native map read used synchronous HTTP or MQTT startup")

            monkeypatch.setattr(protocol, "request", unexpected_sync)
            monkeypatch.setattr(protocol, "connect", unexpected_sync)
            try:
                assert await client.async_get_current_app_map_index() == 1
                assert protocol._id == 101
                assert len(seen) == (2 if cached_host else 3)
                assert not client._cloud_read_tasks
            finally:
                await client.async_close()
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["cancel", "close", "deadline"])
@pytest.mark.parametrize("read_kind", ["map", "batch", "batch_hint", "plugin"])
def test_native_read_releases_ownership_when_interrupted(monkeypatch, stop, read_kind):
    import time

    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        client_app_reads,
    )

    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        strings = cloud_strings("dreame")

        async def handler(request):
            if request.path == strings[17]:
                return web.json_response(login_response(strings))
            entered.set()
            await release.wait()
            return web.json_response({"code": 0, "data": {"result": None}})

        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ),
            )
            protocol = client._ensure_device()._protocol.cloud
            protocol._host = "hub.example.invalid"
            timeout = 0.5 if stop == "deadline" else 5
            if read_kind == "map":
                operation = client_app_reads.async_read_app_action(
                    client, {"m": "g", "t": "MAPL"},
                    deadline=time.monotonic() + timeout,
                )
            elif read_kind == "plugin":
                operation = client._async_cloud_read(
                    lambda cloud: cloud.async_get_app_plugin_version(
                        "dreame.mower.g2408", timeout=timeout,
                    )
                )
            else:
                operation = client.async_get_batch_schedules(
                    discover_map_index=read_kind == "batch_hint", timeout=timeout,
                )
            task = asyncio.create_task(operation)
            try:
                await asyncio.wait_for(entered.wait(), 3)
                if stop == "close":
                    await asyncio.wait_for(client.async_close(), 3)
                elif stop == "cancel":
                    task.cancel()
                expected = (
                    DreameLawnMowerConnectionError if stop == "deadline"
                    else asyncio.CancelledError
                )
                with pytest.raises(expected):
                    await task
                assert not client._cloud_read_tasks
                if read_kind in {"map", "batch_hint"}:
                    assert not protocol._async_rpc_gate.locked()

                def can_acquire():
                    acquired = protocol._operation_lock().acquire(blocking=False)
                    if acquired:
                        protocol._operation_lock().release()
                    return acquired

                assert await asyncio.to_thread(can_acquire)
                assert not session.closed
            finally:
                release.set()
                await client.async_close()

    asyncio.run(scenario())


@asynccontextmanager
async def server(monkeypatch, handler):
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    monkeypatch.setattr(
        DreameCloudSession,
        "_base_url",
        property(lambda _: f"http://127.0.0.1:{port}"),
    )
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize(
    "hint_mode", ["explicit", "skip", "discover", "failed", "missing"],
)
def test_public_batch_schedule_read_uses_native_http(
    monkeypatch, account_type, hint_mode,
):
    strings = cloud_strings(account_type)
    seen = []
    schedule = json.dumps({"d": [], "v": 19383})

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        seen.append(request.path)
        body = await request.json()
        if "data" in body:
            assert body["data"]["params"]["in"] == [{"m": "g", "t": "MAPL"}]
            if hint_mode == "failed":
                return web.json_response({"code": 500})
            return web.json_response({"code": 0, "data": {"result": {"out": [
                {"r": 0, "d": [[2, 1, 1, 1, 0]]},
            ]}}})
        assert request.path == "/" + "/".join(strings[i] for i in (23, 26, 44))
        assert body == {
            "did": "42",
            strings[35]: [*(f"SCHEDULE.{i}" for i in range(10)), "SCHEDULE.info"],
        }
        return web.json_response({
            "code": 0,
            "data": None if hint_mode == "missing" else {"SCHEDULE.0": schedule},
        })

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": account_type}, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type=account_type, country="eu",
                ),
            )
            if hint_mode in {"discover", "failed"}:
                client._ensure_device()._protocol.cloud._host = "hub.example.invalid"
            try:
                result = await client.async_get_batch_schedules(
                    include_raw=True,
                    map_index_hint=0 if hint_mode == "explicit" else None,
                    discover_map_index=hint_mode not in {"skip", "missing"},
                )
                expected_hint = {"explicit": 0, "discover": 2}.get(hint_mode)
                if hint_mode == "missing":
                    assert result["schedules"] == []
                    assert result["available"] is False
                    assert result["errors"] == [{
                        "stage": "schedule",
                        "error": "Batch device data returned no schedule payload.",
                    }]
                else:
                    assert result["schedules"][0]["idx"] == expected_hint
                    assert result["active_schedule_version"] == 19383
                assert len(seen) == (2 if hint_mode in {"discover", "failed"} else 1)
                assert not client._cloud_read_tasks
                if hint_mode in {"explicit", "skip", "missing"}:
                    assert client._device is None
            finally:
                await client.async_close()
            assert not session.closed

    asyncio.run(scenario())


def login_response(strings, token="access-secret"):
    return {
        strings[18]: token,
        strings[19]: "refresh-secret",
        strings[20]: 3600,
        strings[22]: "tenant-value",
    }


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("kind", ["features", "otc", "firmware"])
@pytest.mark.parametrize("rejected", [False, True])
def test_public_device_metadata_reads_preserve_endpoint_contracts(
    monkeypatch, account_type, kind, rejected,
):
    strings = cloud_strings(account_type)
    paths = {
        "features": "/dreame-user-iot/iotuserbind/queryDevicePermit",
        "otc": "/dreame-user-iot/iotstatus/devOTCInfo",
        "firmware": "/dreame-user-iot/iotuserbind/checkDeviceVersion",
    }
    payload = {"curVersion": "1.0", "newVersion": "1.1", "hasNewFirmware": True}
    response = {"code": 17, "msg": "unavailable"} if rejected else {
        "code": 0, "data": payload,
    }
    language = None if rejected else "pl"
    requests = []

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        requests.append(request.path)
        assert request.path == paths[kind]
        assert request.method == "POST"
        assert await request.json() == (
            {"did": "42", "lang": "pl"} if language else {"did": "42"}
        )
        return web.json_response(response)

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": account_type}, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type=account_type, country="eu",
                ),
            )
            try:
                if kind == "features":
                    result = await client.async_get_cloud_user_features(
                        language=language,
                    )
                elif kind == "otc":
                    result = await client.async_get_cloud_device_otc_info(
                        language=language,
                    )
                else:
                    result = await client.async_get_cloud_firmware_check(
                        language=language, include_raw=True,
                    )
                if kind != "firmware":
                    assert result == (None if rejected else payload)
                else:
                    assert result["source"] == "cloud_check_device_version"
                    assert result["available"] is not rejected
                    assert result["raw"] == (response if rejected else payload)
                    if rejected:
                        assert result["errors"][0]["code"] == 17
                        assert result["errors"][0]["error"] == "cloud_error"
                    else:
                        assert result["current_version"] == "1.0"
                        assert result["latest_version"] == "1.1"
                        assert result["update_available"] is True
                assert requests == [paths[kind]]
                assert client._device is None
                assert not client._cloud_read_tasks
            finally:
                await client.async_close()
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("mode", ["normal", "reauth", "disconnect", "rejected"])
def test_public_plugin_metadata_uses_get_with_owned_retries(
    monkeypatch, account_type, mode,
):
    strings = cloud_strings(account_type)
    logins = []
    queries = []

    async def handler(request):
        if request.path == strings[17]:
            assert request.method == "POST"
            logins.append(request.path)
            return web.json_response(login_response(strings, f"token-{len(logins)}"))
        assert request.method == "GET"
        assert request.path == "/dreame-product/upgrades/appplugin"
        assert await request.read() == b""
        query = dict(request.query)
        assert query == {
            "model": "dreame.mower.g2408", "appVer": "123456", "os": "2",
        }
        queries.append(query)
        if len(queries) == 1:
            if mode == "reauth":
                return web.Response(status=401, text="expired")
            if mode == "disconnect":
                request.transport.close()
                return web.Response()
        return web.json_response({
            "code": 5 if mode == "rejected" else 0,
            "data": {"version": 123, "url": "https://example.invalid/plugin"},
        })

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": account_type}, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type=account_type, country="eu",
                ),
            )
            try:
                result = await client.async_get_app_plugin_version(
                    app_version_code=123456, os=2,
                )
                assert result == (None if mode == "rejected" else {
                    "version": 123, "url": "https://example.invalid/plugin",
                })
                assert len(queries) == (2 if mode in {"reauth", "disconnect"} else 1)
                assert len(logins) == (2 if mode == "reauth" else 1)
                assert client._device is None
                assert not client._cloud_read_tasks
            finally:
                await client.async_close()
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
def test_discovery_uses_borrowed_session_and_shared_wire(monkeypatch, account_type):
    strings = cloud_strings(account_type)
    seen = []

    async def handler(request):
        seen.append(request.path)
        if request.path == strings[17]:
            assert await request.text() == cloud_login_data(
                strings,
                OPTIONS["username"],
                OPTIONS["password"],
                None,
            )
            return web.json_response(login_response(strings))
        assert request.headers[strings[46]] == "access-secret"
        assert request.headers[strings[50]] == "tenant-value"
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "page": {
                        "records": [
                            {
                                "did": "42",
                                "model": "dreame.mower.p2255",
                                "customName": "Garden",
                            },
                        ]
                    }
                },
            }
        )

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            result = await DreameLawnMowerClient.async_discover_devices(
                **{**OPTIONS, "account_type": account_type},
                session=session,
            )
            assert [item.did for item in result] == ["42"]
            assert result[0].account_type == account_type
            assert not session.closed
            assert len(seen) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("oversized", "size limit"),
        ("gzip_oversized", "size limit"),
        ("malformed", "not valid JSON"),
        ("wrong_shape", "not an object"),
        ("redirect", "not valid JSON"),
    ],
)
def test_bad_responses_fail_closed_without_closing_session(
    monkeypatch, mode, message, caplog
):
    calls = []

    async def handler(request):
        calls.append(request.path)
        if mode == "oversized":
            return web.Response(body=b"x" * (MAX_CLOUD_RESPONSE_BYTES + 1))
        if mode == "gzip_oversized":
            return web.Response(
                body=gzip.compress(b"x" * (MAX_CLOUD_RESPONSE_BYTES + 1)),
                headers={"Content-Encoding": "gzip"},
            )
        if mode == "wrong_shape":
            return web.json_response(["private-response"])
        if mode == "redirect":
            return web.Response(
                status=302, headers={"Location": "/other"}, text="private"
            )
        return web.Response(text="private-response")

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(session, **OPTIONS)
            with pytest.raises(DreameLawnMowerConnectionError, match=message):
                await cloud.async_login()
            assert not session.closed

    asyncio.run(scenario())
    assert len(calls) == 1
    assert "private-response" not in caplog.text


def test_cancelled_login_releases_response_and_operation_lock(monkeypatch):
    strings = cloud_strings("dreame")

    async def scenario():
        started = asyncio.Event()
        finish = asyncio.Event()
        calls = 0

        async def handler(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                response = web.StreamResponse()
                await response.prepare(request)
                started.set()
                await finish.wait()
                return response
            return web.json_response(login_response(strings))

        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(session, **OPTIONS)
            task = asyncio.create_task(cloud.async_login())
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            finish.set()
            await cloud.async_login(timeout=1)
            assert not session.closed

    asyncio.run(scenario())


def test_timeout_includes_waiting_for_another_operation(monkeypatch):
    strings = cloud_strings("dreame")

    async def scenario():
        started = asyncio.Event()
        finish = asyncio.Event()
        calls = 0

        async def handler(request):
            nonlocal calls
            calls += 1
            started.set()
            await finish.wait()
            return web.json_response(login_response(strings))

        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(session, **OPTIONS)
            first = asyncio.create_task(cloud.async_login())
            await started.wait()
            try:
                with pytest.raises(DreameLawnMowerConnectionError, match="timed out"):
                    await cloud.async_login(timeout=0.02)
                assert calls == 1
            finally:
                finish.set()
                await first

    asyncio.run(scenario())


def test_rejected_refresh_token_falls_back_once_to_credentials(monkeypatch):
    strings = cloud_strings("dreame")
    payloads = []

    async def handler(request):
        data = await request.text()
        payloads.append(data)
        if len(payloads) == 2:
            return web.json_response(
                {"error_description": "invalid refresh token"},
                status=401,
            )
        return web.json_response(login_response(strings))

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(session, **OPTIONS)
            await cloud.async_login()
            await cloud.async_login()

    asyncio.run(scenario())
    password_data = cloud_login_data(
        strings,
        OPTIONS["username"],
        OPTIONS["password"],
        None,
    )
    assert payloads == [
        password_data,
        cloud_login_data(strings, "", "", "refresh-secret"),
        password_data,
    ]


@pytest.mark.parametrize("status", [400, 401, 403])
@pytest.mark.parametrize(
    "body",
    [b'{"error_description":"private-password"}', b"", b"private-password", b"[]"],
)
def test_auth_rejection_does_not_expose_server_secrets(
    monkeypatch, caplog, status, body
):
    async def handler(request):
        return web.Response(body=body, status=status)

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            with pytest.raises(
                DreameLawnMowerAuthError, match=f"HTTP {status}"
            ) as error:
                await DreameCloudSession(session, **OPTIONS).async_login()
            assert "private-password" not in str(error.value)
            assert not session.closed

    asyncio.run(scenario())
    assert "private-password" not in caplog.text


@pytest.mark.parametrize("body", [b'{"code":401}', b"", b"Unauthorized", b"[]"])
@pytest.mark.parametrize("raise_status", [False, True])
def test_inventory_reauthentication_uses_new_token_and_tenant(
    monkeypatch, body, raise_status
):
    strings = cloud_strings("dreame")
    login_payloads = []
    inventory_headers = []

    async def handler(request):
        if request.path == strings[17]:
            login_payloads.append(await request.text())
            response = login_response(strings, token=f"token-{len(login_payloads)}")
            response[strings[22]] = f"tenant-{len(login_payloads)}"
            return web.json_response(response)
        inventory_headers.append(
            (request.headers[strings[46]], request.headers[strings[50]])
        )
        if len(inventory_headers) == 1:
            return web.Response(body=body, status=401)
        return web.json_response({"code": 0, "data": [{"did": "42"}]})

    async def scenario():
        async with (
            server(monkeypatch, handler),
            ClientSession(raise_for_status=raise_status) as session,
        ):
            result = await DreameCloudSession(session, **OPTIONS).async_get_devices()
            assert result == [{"did": "42"}]
            assert not session.closed

    asyncio.run(scenario())
    assert inventory_headers == [("token-1", "tenant-1"), ("token-2", "tenant-2")]
    assert login_payloads == [
        cloud_login_data(strings, OPTIONS["username"], OPTIONS["password"], None),
        cloud_login_data(strings, "", "", "refresh-secret"),
    ]


@pytest.mark.parametrize("oversized", [False, True])
def test_borrowed_session_cannot_disable_decoded_response_contract(
    monkeypatch, oversized
):
    strings = cloud_strings("dreame")

    async def handler(request):
        body = (
            b"x" * (MAX_CLOUD_RESPONSE_BYTES + 1)
            if oversized else json.dumps(login_response(strings)).encode()
        )
        return web.Response(
            body=gzip.compress(body), headers={"Content-Encoding": "gzip"}
        )

    async def scenario():
        async with (
            server(monkeypatch, handler),
            ClientSession(auto_decompress=False) as session,
        ):
            cloud = DreameCloudSession(session, **OPTIONS)
            if oversized:
                with pytest.raises(DreameLawnMowerConnectionError, match="size limit"):
                    await cloud.async_login()
            else:
                await cloud.async_login()
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("reject", [False, True])
def test_standalone_discovery_closes_only_its_owned_session(monkeypatch, reject):
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import client

    strings = cloud_strings("dreame")
    sessions = []

    def create_session(**kwargs):
        session = ClientSession(**kwargs)
        sessions.append(session)
        return session

    async def handler(request):
        if reject:
            return web.json_response({"error": "rejected"}, status=403)
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        return web.json_response({"code": 0, "data": []})

    async def scenario():
        async with server(monkeypatch, handler):
            monkeypatch.setattr(client, "_ClientSession", create_session)
            if reject:
                with pytest.raises(DreameLawnMowerAuthError):
                    await DreameLawnMowerClient.async_discover_devices(**OPTIONS)
            else:
                assert (
                    await DreameLawnMowerClient.async_discover_devices(**OPTIONS) == []
                )
            assert len(sessions) == 1
            assert sessions[0].closed

    asyncio.run(scenario())


def test_read_only_inventory_retries_connection_failure(monkeypatch):
    strings = cloud_strings("dreame")
    calls = 0

    async def handler(request):
        nonlocal calls
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        calls += 1
        if calls == 1:
            request.transport.close()
            return web.Response()
        return web.json_response({"code": 0, "data": []})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            result = await DreameCloudSession(session, **OPTIONS).async_get_devices()
            assert result == []
            assert calls == 2

    asyncio.run(scenario())


def test_slow_response_body_obeys_total_deadline(monkeypatch):
    async def scenario():
        finish = asyncio.Event()

        async def handler(request):
            response = web.StreamResponse()
            await response.prepare(request)
            await finish.wait()
            return response

        async with server(monkeypatch, handler), ClientSession() as session:
            try:
                with pytest.raises(DreameLawnMowerConnectionError, match="timed out"):
                    await DreameCloudSession(session, **OPTIONS).async_login(
                        timeout=0.05
                    )
                assert not session.closed
            finally:
                finish.set()

    asyncio.run(scenario())


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
def test_borrowed_default_auth_is_overridden_without_mutating_session(
    monkeypatch, account_type
):
    strings = cloud_strings(account_type)
    expected = cloud_headers(strings, "eu", None)["Authorization"]
    seen = []

    async def handler(request):
        seen.append(request.headers.get("Authorization") == expected)
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        return web.json_response({"code": 0, "data": []})

    async def scenario():
        # Exercise callers still using the legacy session default. Only its
        # construction is expected to warn, never our requests.
        if hasattr(aiohttp, "encode_basic_auth"):
            with pytest.warns(DeprecationWarning, match="BasicAuth is deprecated"):
                default_auth = BasicAuth("unrelated-user", "unrelated-password")
            with pytest.warns(DeprecationWarning, match="'auth' parameter"):
                borrowed = ClientSession(auth=default_auth)
        else:
            default_auth = BasicAuth("unrelated-user", "unrelated-password")
            borrowed = ClientSession(auth=default_auth)
        async with borrowed as session, server(monkeypatch, handler):
            assert await DreameLawnMowerClient.async_discover_devices(
                **{**OPTIONS, "account_type": account_type}, session=session
            ) == []
            assert session.auth == default_auth
            assert not session.closed

    asyncio.run(scenario())
    assert seen == [True, True]


@pytest.mark.parametrize(
    ("session_options", "message"),
    [
        ({"base_url": "http://127.0.0.1:1"}, "without base_url"),
        ({"headers": {"Authorization": "Bearer unrelated-token"}},
         "without a default Authorization header"),
    ],
)
def test_incompatible_borrowed_session_is_rejected_before_http(
    monkeypatch, session_options, message
):
    calls = []
    strings = cloud_strings("dreame")

    async def handler(request):
        calls.append(request.path)
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        return web.json_response({"code": 0, "data": []})

    async def scenario():
        async with (
            server(monkeypatch, handler),
            ClientSession(**session_options) as session,
        ):
            with pytest.raises(ValueError, match=message):
                await DreameLawnMowerClient.async_discover_devices(
                    **OPTIONS, session=session
                )
            assert not session.closed
            assert calls == []

    asyncio.run(scenario())


def test_default_proxy_header_authenticates_cloud_connect(monkeypatch):
    async def run():
        requests = []

        async def proxy(reader, writer):
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        monkeypatch.setattr(
            DreameCloudSession, "_base_url", property(lambda _: "https://cloud.invalid"),
        )
        async with await asyncio.start_server(proxy, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            async with ClientSession(
                proxy=f"http://127.0.0.1:{port}",
                headers={"proxy-authorization": "Bearer proxy-only"},
            ) as session:
                with pytest.raises(DreameLawnMowerConnectionError):
                    await DreameCloudSession(session, **OPTIONS).async_login()
        assert requests
        for request in requests:
            assert request.startswith(b"CONNECT cloud.invalid:443 ")
            assert b"\r\nproxy-authorization: bearer proxy-only\r\n" in request.lower()
            assert b"\r\nauthorization:" not in request.lower()

    asyncio.run(run())


def test_default_proxy_header_never_reaches_direct_cloud_origin(monkeypatch):
    async def run():
        seen = []

        async def handler(request):
            seen.append(request.headers.get("Proxy-Authorization"))
            return web.json_response(login_response(cloud_strings("dreame")))

        async with (
            server(monkeypatch, handler),
            ClientSession(
                headers={"proxy-authorization": "Bearer proxy-only"},
            ) as session,
        ):
            await DreameCloudSession(session, **OPTIONS).async_login()
            assert seen == [None]
            assert session.headers["Proxy-Authorization"] == "Bearer proxy-only"

    asyncio.run(run())


def test_isolated_cloud_session_uses_borrowed_response_class(monkeypatch):
    async def run():
        responses = []

        class CallerResponse(aiohttp.ClientResponse):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                responses.append(self)

        async def handler(request):
            return web.json_response(login_response(cloud_strings("dreame")))

        monkeypatch.setenv("no_proxy", "127.0.0.1")
        async with (
            server(monkeypatch, handler),
            ClientSession(trust_env=True, response_class=CallerResponse) as session,
        ):
            await DreameCloudSession(session, **OPTIONS).async_login()
            response, = responses
            assert response.status == 200
            assert not session.closed

    asyncio.run(run())


@pytest.mark.parametrize("policy", ["middleware", "request_class"])
def test_isolated_cloud_session_honors_borrowed_policy(monkeypatch, policy):
    if policy == "middleware" and not hasattr(aiohttp, "ClientMiddlewareType"):
        pytest.skip("aiohttp predates client middleware")

    async def run():
        events = []

        async def deny(request, handler):
            events.append("denied")
            raise RuntimeError("blocked by caller")

        class DeniedRequest(aiohttp.ClientRequest):
            def __init__(self, *args, **kwargs):
                events.append("denied")
                raise RuntimeError("blocked by caller")

        options = (
            {"middlewares": (deny,)}
            if policy == "middleware" else {"request_class": DeniedRequest}
        )

        async def origin(request):
            events.append("sent")
            return web.json_response({}, status=401)

        monkeypatch.setenv("no_proxy", "127.0.0.1")
        async with (
            server(monkeypatch, origin),
            ClientSession(trust_env=True, **options) as session,
        ):
            with pytest.raises(RuntimeError, match="blocked by caller"):
                await DreameLawnMowerClient.async_discover_devices(
                    **OPTIONS, session=session,
                )
            assert events == ["denied"]
            assert not session.closed

    asyncio.run(run())


@pytest.mark.parametrize("explicit", [False, True])
def test_proxy_precedence_and_vendor_auth(monkeypatch, tmp_path, explicit):
    strings = cloud_strings("dreame")
    expected = cloud_headers(strings, "eu", None)["Authorization"]
    seen = []
    netrc = tmp_path / "test.netrc"
    netrc.write_text(
        "machine 127.0.0.2 login unrelated-user password unrelated-password\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NETRC", str(netrc))
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "")

    async def handler(request):
        assert request.headers.get("Proxy-Authorization") == "Basic cHJveHk6cHc="
        seen.append((request.host, request.headers.get("Authorization") == expected))
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        return web.json_response({"code": 0, "data": []})

    async def scenario():
        async with server(monkeypatch, handler) as proxy_url:
            proxy = proxy_url.replace("http://", "http://proxy:pw@")
            for name in ("HTTP_PROXY", "http_proxy"):
                monkeypatch.setenv(name, "http://127.0.0.1:1" if explicit else proxy)
            monkeypatch.setattr(
                DreameCloudSession, "_base_url",
                property(lambda _: "http://127.0.0.2:1"),
            )
            if explicit:
                async with ClientSession(proxy=proxy, trust_env=True) as borrowed:
                    assert await DreameLawnMowerClient.async_discover_devices(
                        **OPTIONS, session=borrowed,
                    ) == []
                    assert not borrowed.closed
            else:
                devices = await DreameLawnMowerClient.async_discover_devices(**OPTIONS)
                assert devices == []

    asyncio.run(scenario())
    assert seen == [("127.0.0.2", True), ("127.0.0.2", True)]


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("wrapped", [True, False])
def test_device_page_preserves_filters_and_reuses_auth(
    monkeypatch, account_type, wrapped,
):
    strings = cloud_strings(account_type)
    calls = []
    page = {"records": [{"did": "42"}], "current": 2, "pages": 3}

    async def handler(request):
        calls.append(request.path)
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        assert request.path == "/dreame-user-iot/iotuserbind/device/listV2"
        assert await request.json() == {
            "current": 2, "size": 5, "lang": "pl", "master": False,
            "sharedStatus": 0,
        }
        assert request.headers[strings[46]] == "access-secret"
        return web.json_response(
            {"code": 0, "data": {"page": page} if wrapped else page}
        )

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(
                session, **{**OPTIONS, "account_type": account_type}
            )
            for _ in range(2):
                assert await cloud.async_get_device_list_page(
                    current=2, size=5, language="pl", master=False, shared_status=0,
                ) == page
            assert not session.closed

    asyncio.run(scenario())
    assert calls.count(strings[17]) == 1
    assert len(calls) == 3


@pytest.mark.parametrize("payload", [[], {"page": []}, {"page": None}])
def test_device_page_rejects_malformed_page(monkeypatch, payload):
    strings = cloud_strings("dreame")

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        return web.json_response({"code": 0, "data": payload})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(session, **OPTIONS)
            with pytest.raises(DreameLawnMowerConnectionError, match="page is invalid"):
                await cloud.async_get_device_list_page()

    asyncio.run(scenario())


def test_cancelled_page_releases_response_and_allows_next_read(monkeypatch):
    strings = cloud_strings("dreame")

    async def scenario():
        started = asyncio.Event()
        finish = asyncio.Event()
        page_calls = 0

        async def handler(request):
            nonlocal page_calls
            if request.path == strings[17]:
                return web.json_response(login_response(strings))
            page_calls += 1
            if page_calls == 1:
                response = web.StreamResponse()
                await response.prepare(request)
                started.set()
                await finish.wait()
                return response
            return web.json_response({"code": 0, "data": {"records": []}})

        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(session, **OPTIONS)
            first = asyncio.create_task(cloud.async_get_device_list_page())
            await started.wait()
            first.cancel()
            try:
                with pytest.raises(asyncio.CancelledError):
                    await first
                assert await cloud.async_get_device_list_page(timeout=1) == {
                    "records": []
                }
                assert not session.closed
            finally:
                finish.set()

    asyncio.run(scenario())


@pytest.mark.parametrize("borrowed", [True, False])
def test_client_page_reads_own_only_standalone_session(monkeypatch, borrowed):
    strings = cloud_strings("dreame")
    calls = []

    async def handler(request):
        calls.append(request.path)
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        assert await request.json() == {"current": 3, "size": 7, "lang": "en"}
        return web.json_response({"code": 0, "data": {"page": {"records": []}}})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as shared:
            client = DreameLawnMowerClient(
                **OPTIONS,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ),
                session=shared if borrowed else None,
            )
            try:
                for _ in range(2):
                    assert await client.async_get_cloud_device_list_page(
                        current=3, size=7,
                    ) == {"records": []}
                used_session = client._http_session
                if borrowed:
                    assert used_session is shared
                else:
                    assert used_session is not shared
            finally:
                await client.async_close()
            assert used_session.closed is (not borrowed)
            assert not shared.closed
            with pytest.raises(DreameLawnMowerConnectionError, match="closing"):
                await client.async_get_cloud_device_list_page()
            await client.async_close()

    asyncio.run(scenario())
    assert calls.count(strings[17]) == 1
    assert len(calls) == 3


@pytest.mark.parametrize("borrowed", [True, False])
@pytest.mark.parametrize("caller_continues", [True, False])
@pytest.mark.parametrize("read_kind", ["info", "page", "properties", "rpc"])
def test_client_close_cancels_active_native_read(
    monkeypatch, borrowed, caller_continues, read_kind,
):
    strings = cloud_strings("dreame")

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        caller_release = asyncio.Event()

        async def handler(request):
            if request.path == strings[17]:
                return web.json_response(login_response(strings))
            response = web.StreamResponse()
            await response.prepare(request)
            started.set()
            await release.wait()
            return response

        async with server(monkeypatch, handler), ClientSession() as shared:
            client = DreameLawnMowerClient(
                **OPTIONS,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ),
                session=shared if borrowed else None,
            )
            async def read_then_continue():
                try:
                    if read_kind == "info":
                        await client.async_get_cloud_device_info()
                    elif read_kind == "properties":
                        await client.async_get_cloud_properties("1.1")
                    elif read_kind == "rpc":
                        device = await asyncio.to_thread(client._ensure_device)
                        await client._async_read_device_properties(
                            device, [],
                            deadline=asyncio.get_running_loop().time() + 2,
                        )
                    else:
                        await client.async_get_cloud_device_list_page()
                except asyncio.CancelledError:
                    if not caller_continues:
                        raise
                    await caller_release.wait()

            task = asyncio.create_task(read_then_continue())
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                used_session = client._http_session
                await asyncio.wait_for(client.async_close(), timeout=1)
                if caller_continues:
                    assert not task.done()
                else:
                    assert task.cancelled()
                assert used_session.closed is (not borrowed)
                assert not shared.closed
            finally:
                release.set()
                caller_release.set()
                await asyncio.gather(task, return_exceptions=True)
                await client.async_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("borrowed", [True, False])
def test_cancelled_close_still_disconnects_legacy_device(monkeypatch, borrowed):
    async def scenario():
        started = asyncio.Event()
        cleanup_started = asyncio.Event()
        cleanup_release = asyncio.Event()
        device_events = []

        async def stalled_read(self, **kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleanup_started.set()
                await cleanup_release.wait()

        class Device:
            def listen(self, callback):
                assert callback is None
                device_events.append("detached")

            def disconnect(self):
                device_events.append("disconnected")

        monkeypatch.setattr(
            DreameCloudSession, "async_get_device_list_page", stalled_read,
        )
        async with ClientSession() as shared:
            client = DreameLawnMowerClient(
                **OPTIONS,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ),
                session=shared if borrowed else None,
            )
            client._device = Device()
            read = asyncio.create_task(client.async_get_cloud_device_list_page())
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
                used_session = client._http_session
                closing = asyncio.create_task(client.async_close())
                await asyncio.wait_for(cleanup_started.wait(), timeout=1)
                closing.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await closing
                assert device_events == ["detached", "disconnected"]
                assert used_session.closed is (not borrowed)
                assert not shared.closed
            finally:
                cleanup_release.set()
                await asyncio.gather(read, return_exceptions=True)
                await client.async_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [400, 403, 500])
@pytest.mark.parametrize("paged", [False, True])
def test_inventory_http_failure_stays_a_connection_error(monkeypatch, status, paged):
    strings = cloud_strings("dreame")
    calls = []

    async def handler(request):
        calls.append(request.path)
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        return web.Response(status=status, text="private-response")

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(session, **OPTIONS)
            read = (
                cloud.async_get_device_list_page if paged else cloud.async_get_devices
            )
            with pytest.raises(
                DreameLawnMowerConnectionError, match=f"HTTP {status}"
            ) as error:
                await read()
            assert "private-response" not in str(error.value)
            assert not session.closed

    asyncio.run(scenario())
    assert len(calls) == 2


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("language", [None, "pl"])
def test_device_info_preserves_identity_language_and_borrowed_session(
    monkeypatch, account_type, language,
):
    strings = cloud_strings(account_type)
    calls = []
    info = {"did": "42", "online": True}

    async def handler(request):
        calls.append(request.path)
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        assert request.path == "/dreame-user-iot/iotuserbind/device/info"
        expected = {"did": "42"}
        if language:
            expected["lang"] = language
        assert await request.json() == expected
        return web.json_response({"code": 0, "data": info})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(
                session, **{**OPTIONS, "account_type": account_type}
            )
            for _ in range(2):
                result = await cloud.async_get_device_info("42", language=language)
                assert result == info
            assert not session.closed

    asyncio.run(scenario())
    assert calls.count(strings[17]) == 1
    assert len(calls) == 3


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("borrowed", [True, False])
def test_public_device_info_uses_native_http_and_updates_mqtt(
    monkeypatch, account_type, borrowed,
):
    import requests

    strings = cloud_strings(account_type)
    info = {
        "did": "42", strings[8]: "owner", strings[35]: "dreame.mower.g2408",
        strings[9]: "mqtt.example.invalid",
        strings[10]: json.dumps({strings[11]: "stream-key"}),
    }
    calls = []

    def reject_sync_http(*args, **kwargs):
        pytest.fail("Public native read attempted synchronous HTTP")

    monkeypatch.setattr(requests.Session, "request", reject_sync_http)

    async def handler(request):
        calls.append(request.path)
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        assert await request.json() == {"did": "42", "lang": "pl"}
        return web.json_response({"code": 0, "data": info})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as shared:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": account_type},
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type=account_type, country="eu",
                ),
                session=shared if borrowed else None,
            )
            try:
                for _ in range(2):
                    result = await client.async_get_cloud_device_info(language="pl")
                    assert result == info
                cloud = client._device._protocol.cloud
                assert (cloud._uid, cloud._did, cloud._model, cloud._host) == (
                    "owner", "42", "dreame.mower.g2408", "mqtt.example.invalid",
                )
                assert cloud._stream_key == "stream-key"
                assert not cloud._logged_in
                used_session = client._http_session
            finally:
                await client.async_close()
            assert used_session.closed is (not borrowed)
            assert not shared.closed
            with pytest.raises(DreameLawnMowerConnectionError, match="closing"):
                await client.async_get_cloud_device_info()

    asyncio.run(scenario())
    assert calls.count(strings[17]) == 1
    assert len(calls) == 3


@pytest.mark.parametrize("entrypoint", ["direct", "firmware"])
@pytest.mark.parametrize("stop", ["cancel", "close"])
def test_cancelled_device_info_drains_before_return(monkeypatch, entrypoint, stop):
    from threading import Event

    strings = cloud_strings("dreame")
    info = {
        "did": "late-device", strings[8]: "owner",
        strings[35]: "dreame.mower.g2408", strings[9]: "mqtt.example.invalid",
        strings[10]: "",
    }

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        return web.json_response({"code": 0, "data": info})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ),
                session=session,
            )
            device = await asyncio.to_thread(client._ensure_device)
            cloud = device._protocol.cloud
            entered = Event()
            finished = Event()
            apply_info = client._sync_apply_cloud_device_info

            def apply_and_signal(*args):
                entered.set()
                try:
                    apply_info(*args)
                finally:
                    finished.set()

            monkeypatch.setattr(
                client, "_sync_apply_cloud_device_info", apply_and_signal,
            )
            lock = cloud._operation_lock()
            lock.acquire()
            task = asyncio.create_task(
                client.async_get_cloud_device_info() if entrypoint == "direct"
                else client.async_get_firmware_update_support()
            )
            close = None
            released = False
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                if stop == "cancel":
                    task.cancel()
                else:
                    close = asyncio.create_task(client.async_close())
                await asyncio.sleep(0.02)
                assert not task.done()
                assert client._cloud_read_tasks
                if close is not None:
                    assert not close.done()
                lock.release()
                released = True
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert finished.is_set()
            finally:
                if not released:
                    lock.release()
                await asyncio.gather(task, return_exceptions=True)
                if close is not None:
                    await asyncio.gather(close, return_exceptions=True)
                await client.async_close()
            assert cloud._did == "42"
            assert cloud._host is None
            assert not session.closed

    asyncio.run(scenario())


def test_device_info_deadline_includes_executor_queue(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from importlib import import_module
    from threading import Event

    monkeypatch.setattr(
        import_module(DreameLawnMowerClient.__module__),
        "_CLOUD_DEVICE_INFO_TIMEOUT_SECONDS", 2.0,
    )
    strings = cloud_strings("dreame")
    release_worker = Event()
    requests = []

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        requests.append(request.path)
        return web.json_response({"code": 0, "data": {"did": "42"}})

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        occupied = loop.run_in_executor(None, release_worker.wait)
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ),
                session=session,
            )
            try:
                with pytest.raises(
                    DreameLawnMowerConnectionError,
                    match="timed out waiting for device state",
                ):
                    await asyncio.wait_for(client.async_get_cloud_device_info(), 10)
                assert len(requests) == 1
                assert not occupied.done()
                assert client._device is None
            finally:
                release_worker.set()
                await occupied
                await client.async_close()
            assert client._device is None
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("keys,expected", [
    ("1.1,2.2", "1.1,2.2"), ([" 1.1 ", "", "2.2"], "1.1,2.2"), ([], ""),
])
def test_public_cloud_properties_preserves_wire_and_raw_values(
    monkeypatch, account_type, keys, expected,
):
    strings = cloud_strings(account_type)
    values = [{"key": "1.1", "value": [1, 2], "time": 42}]
    calls = []

    async def handler(request):
        calls.append(request.path)
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        assert request.path == "/dreame-user-iot/iotstatus/props"
        assert await request.json() == {"did": "42", "keys": expected}
        return web.json_response({"code": 0, "data": values})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": account_type},
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type=account_type, country="eu",
                ),
                session=session,
            )
            try:
                for _ in range(2):
                    assert await client.async_get_cloud_properties(keys) == values
                assert client._device is None
            finally:
                await client.async_close()
            assert not session.closed
            with pytest.raises(DreameLawnMowerConnectionError, match="closing"):
                await client.async_get_cloud_properties(keys)

    asyncio.run(scenario())
    assert calls.count(strings[17]) == 1
    assert len(calls) == 3


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("response,expected", [
    ({"code": 0, "data": {"result": [{"code": 0, "value": 7}]}},
     [{"code": 0, "value": 7}]),
    ({"code": 80001, "data": {"result": [{"value": "stale"}]}}, None),
    ({"code": 0, "success": True, "data": ""}, None),
    ({"code": 0, "data": {}}, None),
])
def test_native_device_read_preserves_rpc_envelope_and_absent_results(
    monkeypatch, account_type, response, expected,
):
    strings = cloud_strings(account_type)
    properties = [{"did": "1", "siid": 2, "piid": 1}]

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        assert request.path == f"/{strings[37]}-hub/{strings[27]}/{strings[38]}"
        assert await request.json() == {
            "did": "42", "id": 19,
            "data": {
                "did": "42", "id": 19,
                "method": "get_properties", "params": properties,
            },
        }
        return web.json_response(response)

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(
                session, **{**OPTIONS, "account_type": account_type},
            )
            assert await cloud.async_read_device_properties(
                "42", "hub.example.invalid", 19, properties,
            ) == expected
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("read_kind", ["properties", "app_action"])
def test_native_device_read_rejects_failed_rpc_even_with_result(monkeypatch, read_kind):
    strings = cloud_strings("dreame")

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        return web.json_response({"code": 500, "data": {"result": [{"value": 7}]}})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(session, **OPTIONS)
            with pytest.raises(DreameLawnMowerConnectionError, match="rejected"):
                if read_kind == "properties":
                    await cloud.async_read_device_properties("42", None, 1, [])
                else:
                    await cloud.async_read_app_action(
                        "42", None, 1, {"m": "g", "t": "MAPL"},
                    )

    asyncio.run(scenario())


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("result,expected", [
    ({"out": [{"r": 0, "d": [1, 2]}]}, {"r": 0, "d": [1, 2]}),
    ({"out": []}, None),
    ({"r": 5}, {"r": 5}),
    (None, None),
])
def test_native_app_read_preserves_wire_and_unwraps_result(
    monkeypatch, account_type, result, expected,
):
    strings = cloud_strings(account_type)
    action = {"m": "g", "t": "SCHDT", "d": {"t": 0}}

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        assert request.path == f"/{strings[37]}-hub/{strings[27]}/{strings[38]}"
        assert await request.json() == {
            "did": "42", "id": 19,
            "data": {
                "did": "42", "id": 19, "method": "action",
                "params": {"did": "42", "siid": 2, "aiid": 50, "in": [action]},
            },
        }
        return web.json_response({"code": 0, "data": {"result": result}})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(
                session, **{**OPTIONS, "account_type": account_type},
            )
            assert await cloud.async_read_app_action(
                "42", "hub.example.invalid", 19, action,
            ) == expected
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("action", [{}, {"m": "s", "t": "SCHDT"}, {"m": "a"}])
def test_native_app_read_rejects_mutation_before_http(monkeypatch, action):
    async def unexpected_request(*args, **kwargs):
        pytest.fail("Mutation reached retryable HTTP transport")

    monkeypatch.setattr(DreameCloudSession, "_async_read_response", unexpected_request)

    async def scenario():
        async with ClientSession() as session:
            cloud = DreameCloudSession(session, **OPTIONS)
            with pytest.raises(ValueError, match="requires"):
                await cloud.async_read_app_action("42", None, 1, action)
            assert cloud._token is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "result_code", [0, 80001, 5, "missing_did", "bad_did", "callback"],
)
def test_public_refresh_uses_native_rpc_and_applies_real_device_state(
    monkeypatch, result_code,
):
    from unittest.mock import AsyncMock

    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        device_types,
    )
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.device import (
        DreameMowerDevice,
    )


    strings = cloud_strings("dreame")
    battery = device_types.DreameMowerProperty.BATTERY_LEVEL
    requests = []
    monkeypatch.setattr(
        DreameMowerDevice, "cloud_connected", property(lambda _: True),
    )
    monkeypatch.setattr(
        DreameMowerDevice, "device_connected", property(lambda _: False),
    )

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        payload = await request.json()
        requests.append(payload)
        row = {"did": str(battery.value), "code": 0, "value": 55}
        if result_code == "missing_did":
            del row["did"]
        elif result_code == "bad_did":
            row["did"] = "invalid"
        return web.json_response({
            "code": result_code if isinstance(result_code, int) else 0,
            "data": {"result": [row]},
        })

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ), session=session,
            )
            device = client._ensure_device()
            device._ready = True
            device.data = {battery.value: 20}
            device._last_settings_request = 10**20
            client.async_get_status_blob = AsyncMock(return_value=None)
            client._async_get_cached_cloud_device_info = AsyncMock(return_value=None)
            client._snapshot_from_device = lambda mower: mower.data[battery.value]
            if result_code == "callback":
                def fail_callback(_previous):
                    raise ValueError("callback rejected state")

                device._property_update_callback[battery.value] = [fail_callback]
            try:
                if result_code not in (0, 80001):
                    with pytest.raises(DreameLawnMowerConnectionError):
                        await client.async_refresh()
                    if result_code != "callback":
                        assert device.data[battery.value] == 20
                else:
                    assert await client.async_refresh() == (
                        55 if result_code == 0 else 20
                    )
                assert len(requests) == 1
                assert requests[0]["data"]["method"] == "get_properties"
            finally:
                await client.async_close()
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["cancel", "close"])
def test_refresh_keeps_state_callback_owned_through_shutdown(monkeypatch, stop):
    from threading import Event, get_ident
    from unittest.mock import AsyncMock

    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        device as device_module,
    )
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        device_types,
    )

    strings = cloud_strings("dreame")
    battery = device_types.DreameMowerProperty.BATTERY_LEVEL
    monkeypatch.setattr(
        device_module.DreameMowerDevice,
        "cloud_connected", property(lambda _: True),
    )
    monkeypatch.setattr(
        device_module.DreameMowerDevice,
        "device_connected", property(lambda _: False),
    )

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        return web.json_response({"code": 0, "data": {"result": [{
            "did": str(battery.value), "code": 0, "value": 55,
        }]}})

    async def scenario():
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        started = asyncio.Event()
        release = Event()
        callback_finished = Event()
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ), session=session,
            )
            device = client._ensure_device()
            device._ready = True
            device.data = {battery.value: 20}
            device._last_settings_request = 10**20
            client.async_get_status_blob = AsyncMock(return_value=None)
            client._async_get_cached_cloud_device_info = AsyncMock(return_value=None)
            client._snapshot_from_device = lambda mower: mower.data[battery.value]

            def callback(_previous):
                assert get_ident() != loop_thread
                lock = device._protocol.cloud._operation_lock()
                assert lock.acquire(blocking=False)
                lock.release()
                loop.call_soon_threadsafe(started.set)
                assert release.wait(3)
                callback_finished.set()

            device._property_update_callback[battery.value] = [callback]
            refresh = asyncio.create_task(client.async_refresh())
            close = None
            try:
                await asyncio.wait_for(started.wait(), 2)
                if stop == "close":
                    close = asyncio.create_task(client.async_close())
                else:
                    refresh.cancel()
                await asyncio.sleep(0.02)
                assert not refresh.done()
                assert client._cloud_read_tasks
                if close is not None:
                    assert not close.done()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(refresh, 2)
                if close is not None:
                    await asyncio.wait_for(close, 2)
                assert callback_finished.is_set()
                assert not client._cloud_read_tasks
                assert not session.closed
            finally:
                release.set()
                await asyncio.gather(refresh, return_exceptions=True)
                if close is not None:
                    await asyncio.gather(close, return_exceptions=True)
                await client.async_close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure", [None, "missing", "duplicate", "rejected", "offline"],
)
def test_authoritative_native_read_rejects_incomplete_evidence(monkeypatch, failure):
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        device as device_module,
    )
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        device_property_read,
    )

    strings = cloud_strings("dreame")
    required = device_property_read.TASK_DECISION_PROPERTIES
    requests = []
    monkeypatch.setattr(
        device_module.DreameMowerDevice,
        "cloud_connected", property(lambda _: True),
    )
    monkeypatch.setattr(
        device_module.DreameMowerDevice,
        "device_connected", property(lambda _: True),
    )

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        requests.append(await request.json())
        rows = [{"did": str(prop.value), "code": 0, "value": 0}
                for prop in required]
        if failure == "missing":
            rows.pop()
        elif failure == "duplicate":
            rows.append(dict(rows[-1]))
        elif failure == "rejected":
            rows[-1]["code"] = -1
        return web.json_response({
            "code": 80001 if failure == "offline" else 0,
            "data": {"result": rows},
        })

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ), session=session,
            )
            device = client._ensure_device()
            device._ready = True
            device.data = {prop.value: 0 for prop in required}
            device._last_settings_request = 10**20
            previous = {"legacy_task_status": 6, "received_at": 0}
            device._fresh_task_state = dict(previous)
            client._snapshot_from_device = (
                lambda mower, **kwargs: dict(mower._fresh_task_state)
            )
            try:
                if failure:
                    with pytest.raises(DreameLawnMowerConnectionError):
                        await client.async_refresh_authoritative_snapshot()
                    assert device._fresh_task_state == previous
                else:
                    evidence = await client.async_refresh_authoritative_snapshot()
                    assert evidence["legacy_task_status"] == 0
                    assert evidence["received_at"] > 0
                assert len(requests) == 1
                requested = requests[0]["data"]["params"]
                assert {str(prop.value) for prop in required} <= {
                    row["did"] for row in requested
                }
                assert {"did": "100001", "siid": 1, "piid": 1} in requested
            finally:
                await client.async_close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "case",
    ["outside", "paused_without_saved_map", "newer_equivalent_outside",
     "fresh_realtime_heartbeat", "stale_realtime_heartbeat", "queued_before_read",
     "older_docked_heartbeat", "older_resumable_heartbeat",
     "newer_docked_heartbeat", "clock_rollback_dock",
     "raw_idle_normalizes_to_paused", "idle_blocks_video", "docked",
     "returning", "missing_state",
     "duplicate_state", "wrong_heartbeat", "wrong_heartbeat_with_realtime",
     "other_model", "newer_state",
     "repeated_returning", "clock_rollback_return",
     "reconnect_before_snapshot", "fresh_legacy_task"],
)
def test_lidax_1200_video_read_requires_fresh_out_of_station_evidence(
    monkeypatch, case,
):
    import time

    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        client_mqtt_messages,
        device_property_read,
        device_types,
    )
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.device import (
        DreameMowerDevice,
    )
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.models import (
        camera_stream_block_reason,
    )

    strings = cloud_strings("mova")
    state = device_types.DreameMowerProperty.STATE
    mower_state = device_types.DreameMowerState
    heartbeat = [0xCE] + [0] * 19 + [0xCE]
    heartbeat[11:15] = [70, 1, 0xFF, 0x84]
    paused_outside_heartbeat = heartbeat.copy()
    paused_outside_heartbeat[11:15] = [98, 3, 0xFF, 0x04]
    outside_message = {
        "method": "properties_changed",
        "params": [{"siid": 1, "piid": 1, "value": paused_outside_heartbeat}],
    }
    docked_heartbeat = heartbeat.copy()
    docked_heartbeat[14] = 0x80
    paused_at_dock_heartbeat = heartbeat.copy()
    paused_at_dock_heartbeat[12:15] = [5, 36, 0]
    state_value = {
        "raw_idle_normalizes_to_paused": mower_state.IDLE,
        "idle_blocks_video": mower_state.IDLE,
        "docked": mower_state.CHARGING,
        "returning": mower_state.RETURNING,
    }.get(case, mower_state.PAUSED)
    if case in {"wrong_heartbeat", "wrong_heartbeat_with_realtime"}:
        heartbeat[14] = 0x85
    monkeypatch.setattr(DreameMowerDevice, "cloud_connected", property(lambda _: True))
    monkeypatch.setattr(DreameMowerDevice, "device_connected", property(lambda _: True))

    async def publish_during_request(siid, piid, value):
        with monkeypatch.context() as mqtt_clock:
            if case.startswith("clock_rollback_"):
                earlier = time.time() - 60
                mqtt_clock.setattr(time, "time", lambda: earlier)
            await asyncio.to_thread(device._message_callback, {
                "method": "properties_changed",
                "params": [{"siid": siid, "piid": piid, "value": value}],
            })

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        payload = await request.json()
        assert payload["data"]["method"] == "get_properties"
        requested = payload["data"]["params"]
        assert {"did": str(state.value), "siid": 2, "piid": 1} in requested
        assert {"did": "100001", "siid": 1, "piid": 1} in requested
        if case in {"newer_state", "repeated_returning", "clock_rollback_return"}:
            await publish_during_request(2, 1, mower_state.RETURNING)
        if case in {"newer_docked_heartbeat", "clock_rollback_dock"}:
            await publish_during_request(1, 1, docked_heartbeat)
        if case in {
            "newer_equivalent_outside", "fresh_realtime_heartbeat",
            "wrong_heartbeat_with_realtime",
        }:
            await asyncio.to_thread(device._message_callback, outside_message)
        if case in {"fresh_realtime_heartbeat", "queued_before_read"}:
            release_messages.set()
            assert message_owner._task is not None
            await asyncio.wait_for(message_owner._task, 2)
        rows = []
        if case not in {
            "fresh_realtime_heartbeat",
            "stale_realtime_heartbeat",
            "queued_before_read",
        }:
            rows.append({
                "did": "100001", "siid": 1, "piid": 1, "code": 0,
                "value": (
                    paused_outside_heartbeat if case == "paused_without_saved_map"
                    else heartbeat
                ),
            })
        state_row = {"did": str(state.value), "code": 0, "value": state_value}
        if case != "missing_state":
            rows.append(state_row)
        if case == "duplicate_state":
            rows.append(state_row.copy())
        if case == "idle_blocks_video":
            rows.append({
                "did": str(device_types.DreameMowerProperty.STATUS.value),
                "code": 0, "value": device_types.DreameMowerStatus.IDLE,
            })
        if case == "fresh_legacy_task":
            rows.extend(
                {"did": str(prop.value), "code": 0, "value": 0}
                for prop in device_property_read.TASK_DECISION_PROPERTIES - {state}
            )
        return web.json_response({"code": 0, "data": {"result": rows}})

    async def scenario():
        nonlocal device, message_owner, release_messages
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": "mova"},
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden",
                    model=("mova.mower.g2529c" if case == "other_model"
                           else "mova.mower.g2529d"),
                    display_model="LiDAX Ultra", account_type="mova", country="eu",
                ), session=session,
            )
            device = client._ensure_device()
            device._ready = True
            device.available = True
            device.data = {
                state.value: (
                    mower_state.RETURNING
                    if case in {"repeated_returning", "clock_rollback_return"}
                    else mower_state.PAUSED
                )
            }
            device._last_settings_request = time.time()
            monkeypatch.setattr(device, "schedule_update", lambda *_args: None)
            if case in {"fresh_realtime_heartbeat", "queued_before_read"}:
                release_messages = asyncio.Event()
                message_owner = client_mqtt_messages.NativeMqttMessages(client, device)
                device._native_message_receiver = message_owner.request
                consume = message_owner._consume

                async def consume_during_request():
                    await release_messages.wait()
                    await consume()

                monkeypatch.setattr(message_owner, "_consume", consume_during_request)
                if case == "queued_before_read":
                    message_owner.request(outside_message)
            if case == "reconnect_before_snapshot":
                update = client._async_update_device

                async def update_then_reconnect(**options):
                    result = await update(**options)
                    await asyncio.to_thread(device._apply_connected_callback)
                    return result

                monkeypatch.setattr(
                    client, "_async_update_device", update_then_reconnect,
                )
            try:
                if case == "stale_realtime_heartbeat":
                    device.realtime_properties["1.1"] = {
                        "value": paused_outside_heartbeat,
                        "last_seen": time.time() - 60,
                        "mqtt_received_monotonic": time.monotonic() - 60,
                    }
                if case in {"older_docked_heartbeat", "older_resumable_heartbeat"}:
                    assert (await client.async_get_cached_snapshot()).state == "paused"
                    device.realtime_properties["1.1"] = {
                        "value": (
                            paused_at_dock_heartbeat
                            if case == "older_resumable_heartbeat"
                            else docked_heartbeat
                        ),
                        "last_seen": time.time(),
                    }
                    assert (await client.async_get_cached_snapshot()).docked
                if case in {
                    "outside",
                    "paused_without_saved_map",
                    "newer_equivalent_outside",
                    "fresh_realtime_heartbeat",
                    "raw_idle_normalizes_to_paused",
                    "older_docked_heartbeat",
                    "older_resumable_heartbeat",
                }:
                    snapshot = await client.async_refresh_video_safety_snapshot()
                    assert snapshot.available
                    assert snapshot.state == "paused"
                    assert camera_stream_block_reason(snapshot) is None
                    if case == "paused_without_saved_map":
                        assert not snapshot.raw_attributes.get("has_saved_map")
                    if case == "older_resumable_heartbeat":
                        status = await client.async_get_status_blob(
                            refresh=True, include_cloud=True,
                        )
                        assert status is not None and status.task_resumable is True
                    else:
                        assert snapshot.mowing_session_active is None
                        assert snapshot.task_resumable is None
                    if case in {"older_docked_heartbeat", "older_resumable_heartbeat"}:
                        cached = await client.async_get_cached_snapshot()
                        assert camera_stream_block_reason(cached) is None
                    if case == "older_docked_heartbeat":
                        await asyncio.to_thread(device._message_callback, {
                            "method": "properties_changed",
                            "params": [
                                {"siid": 1, "piid": 1, "value": docked_heartbeat},
                            ],
                        })
                        redocked = await client.async_get_cached_snapshot()
                        assert "docked" in (camera_stream_block_reason(redocked) or "")
                    with pytest.raises(DreameLawnMowerConnectionError):
                        await client.async_refresh_authoritative_snapshot()
                elif case == "idle_blocks_video":
                    snapshot = await client.async_refresh_video_safety_snapshot()
                    assert snapshot.state == "idle"
                    assert "docked" in (camera_stream_block_reason(snapshot) or "")
                elif case == "fresh_legacy_task":
                    snapshot = await client.async_refresh_video_safety_snapshot()
                    assert snapshot.task_status_source == "fresh_legacy_properties"
                    assert snapshot.task_resumable is False
                elif case in {"stale_realtime_heartbeat", "queued_before_read"}:
                    with pytest.raises(
                        DreameLawnMowerConnectionError,
                        match="No current mower heartbeat was returned",
                    ):
                        await client.async_refresh_video_safety_snapshot()
                else:
                    with pytest.raises(DreameLawnMowerConnectionError):
                        await client.async_refresh_video_safety_snapshot()
            finally:
                await client.async_close()

    device = message_owner = release_messages = None
    asyncio.run(scenario())


@pytest.mark.parametrize(
    "case", ["missing_mqtt", "expired_mqtt", "missing_reply", "paused_reply",
             "moving_reply", "newer_pause", "newer_pause_missing_reply", "reconnect",
             "standby_gap", "repeated_charging", "newer_redock", "native_redock",
             "short_native_redock", "running", "standby_expired", "cloud_pause",
             "realtime_pause_during_refresh", "authoritative_idle"],
)
def test_docked_lidax_refresh_uses_only_confirmed_idle_task_evidence(monkeypatch, case):
    import time
    from unittest.mock import AsyncMock

    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        device_types,
    )
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.device import (
        DreameMowerDevice,
    )

    strings = cloud_strings("mova")
    prop = device_types.DreameMowerProperty
    state = prop.STATE
    heartbeat = [0xCE] + [0] * 19 + [0xCE]
    heartbeat[11:15] = [218, 1, 0xFF, 0x80]
    paused = heartbeat.copy()
    paused[12:15] = [5, 36, 0]
    standby_ages = {
        "standby_gap": 300,
        "repeated_charging": 60,
        "newer_redock": 60,
        "native_redock": 300,
        "short_native_redock": 60,
        "running": 300,
        "standby_expired": 366,
        "realtime_pause_during_refresh": 300,
    }
    requests = []
    monkeypatch.setattr(DreameMowerDevice, "cloud_connected", property(lambda _: True))
    monkeypatch.setattr(DreameMowerDevice, "device_connected", property(lambda _: True))

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        payload = await request.json()
        assert payload["data"]["method"] == "get_properties"
        requests.append(payload["data"]["params"])
        if case.startswith("newer_pause"):
            await asyncio.to_thread(device._message_callback, {
                "method": "properties_changed",
                "params": [{"siid": 1, "piid": 1, "value": paused}],
            })
        if case == "reconnect":
            await asyncio.to_thread(device._apply_connected_callback)
        state_row = {"did": str(state.value), "code": 0,
                     "value": 1 if case == "moving_reply" else 6}
        if case != "missing_mqtt":
            state_row.update(siid=2, piid=1)
        rows = [state_row]
        if case not in {"missing_reply", "newer_pause_missing_reply", *standby_ages}:
            rows.append({
                "did": "100001", "code": 0, "siid": 1, "piid": 1,
                "value": paused if case == "paused_reply" else heartbeat,
            })
        return web.json_response({"code": 0, "data": {"result": rows}})

    async def scenario():
        nonlocal device
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": "mova"},
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="mova.mower.g2529b",
                    display_model="LiDAX Ultra 800", account_type="mova", country="eu",
                ), session=session,
            )
            device = client._ensure_device()
            device._ready = True
            device.available = True
            device.data = {
                state.value: 6,
                prop.BATTERY_LEVEL.value: 90,
                prop.ERROR.value: 48,
            }
            device._last_settings_request = 10**20
            monkeypatch.setattr(device, "schedule_update", lambda *_args: None)
            client.async_get_cloud_properties = AsyncMock(return_value=[])
            if case == "cloud_pause":
                client.async_get_cloud_properties.return_value = [{
                    "key": "1.1", "value": paused, "last_seen": time.time(),
                }]
            client._async_get_cached_cloud_device_info = AsyncMock(return_value=None)
            if case == "expired_mqtt":
                device.realtime_properties["1.1"] = {
                    "value": heartbeat, "last_seen": time.time() - 600,
                }
            try:
                if case == "authoritative_idle":
                    now = time.time()

                    def tick():
                        nonlocal now
                        now += 0.01
                        return now

                    monkeypatch.setattr(time, "time", tick)
                    device.data[state.value] = 1
                    authoritative = await client.async_refresh_authoritative_snapshot()
                    assert authoritative.state == "charging"
                    assert authoritative.task_status == "idle"
                    cached = await client.async_get_cached_snapshot()
                    assert cached.state == "charging"
                    assert cached.task_status_source == "heartbeat_property_read"
                    assert cached.task_status == "idle"
                    assert cached.mowing_session_active is False
                    assert cached.task_resumable is False
                    now += 300
                    expired = await client.async_get_cached_snapshot()
                    assert expired.mowing_session_active is None
                    assert expired.task_resumable is None
                    assert len(requests) == 1
                    return

                if case in standby_ages:
                    async def publish(siid, piid, value):
                        await asyncio.to_thread(device._message_callback, {
                            "method": "properties_changed",
                            "params": [{"siid": siid, "piid": piid, "value": value}],
                        })

                    received_at = time.time()
                    now = received_at
                    monkeypatch.setattr(time, "time", lambda: now)
                    del device.data[state.value]
                    await publish(2, 1, 6)
                    await publish(1, 1, heartbeat)
                    initial = await client.async_get_cached_snapshot()
                    assert initial.task_status_source == "heartbeat_realtime"
                    assert initial.realtime_property_count == 2
                    now += standby_ages[case]
                    if case == "newer_redock":
                        await publish(2, 1, 1)
                    if case in {"native_redock", "short_native_redock"}:
                        for value in (1, 6):
                            await asyncio.to_thread(device._handle_properties, [{
                                "did": str(state.value), "code": 0, "value": value,
                            }])
                    if case in {"repeated_charging", "newer_redock", "native_redock"}:
                        await publish(2, 1, 6)
                    if case == "running":
                        await asyncio.to_thread(device._handle_properties, [{
                            "did": str(prop.STATUS.value), "code": 0, "value": 2,
                        }])
                        assert device.status.running
                    if case == "realtime_pause_during_refresh":
                        read_status = client.async_get_status_blob

                        async def read_after_pause():
                            await publish(1, 1, paused)
                            return await read_status()

                        cached = await client.async_get_cached_snapshot()
                        assert cached.task_status == "idle"
                        client.async_get_status_blob = read_after_pause
                        snapshot = await client.async_refresh()
                        assert snapshot.task_status == "paused"
                        assert snapshot.task_status_source == "heartbeat_realtime"
                        assert snapshot.mowing_session_active is True
                        assert snapshot.task_resumable is True
                        assert requests == []
                        return

                    for snapshot in (
                        await client.async_get_cached_snapshot(),
                        await client.async_refresh(),
                    ):
                        assert snapshot.available
                        assert snapshot.activity == "docked"
                        assert snapshot.realtime_property_count == 2
                        if case in {"standby_gap", "repeated_charging"}:
                            assert snapshot.task_status == "idle"
                            assert snapshot.task_status_source == "heartbeat_realtime"
                            assert snapshot.mowing_session_active is False
                            assert snapshot.task_resumable is False
                            assert snapshot.task_status_event_at == pytest.approx(
                                received_at, abs=1e-6, rel=0,
                            )
                        else:
                            assert snapshot.task_status == "unknown"
                            assert snapshot.task_status_source is None
                            assert snapshot.mowing_session_active is None
                            assert snapshot.task_resumable is None
                    assert len(requests) == (
                        0 if case in {"standby_gap", "repeated_charging"} else 1
                    )
                    return

                before = await client.async_get_cached_snapshot()
                assert before.activity == "docked"
                assert before.mowing_session_active is None
                snapshot = await client.async_refresh()
                assert snapshot.available
                if case in {"missing_mqtt", "expired_mqtt"}:
                    assert snapshot.task_status == "idle"
                    assert (
                        snapshot.task_status_source == "heartbeat_docked_property_read"
                    )
                    assert snapshot.mowing_session_active is False
                    assert snapshot.task_resumable is False
                    assert (await client.async_get_cached_snapshot()) == snapshot
                    assert snapshot.realtime_property_count == (
                        before.realtime_property_count
                    )
                    assert (await client.async_refresh()).task_resumable is False
                    await asyncio.to_thread(device._message_callback, {
                        "method": "properties_changed",
                        "params": [{"siid": 1, "piid": 1, "value": [0xCE, 0xCE]}],
                    })
                    updated = await client.async_get_cached_snapshot()
                    assert updated.task_status == "unknown"
                    assert updated.mowing_session_active is None
                    assert updated.task_resumable is None
                elif case.startswith("newer_pause") or case == "cloud_pause":
                    assert snapshot.task_status == "paused"
                    assert snapshot.task_status_source == (
                        "heartbeat_cloud" if case == "cloud_pause"
                        else "heartbeat_realtime"
                    )
                    assert snapshot.mowing_session_active is True
                    assert snapshot.task_resumable is True
                else:
                    assert snapshot.task_status == "unknown"
                    assert snapshot.task_status_source is None
                    assert snapshot.mowing_session_active is None
                    assert snapshot.task_resumable is None
                if case == "cloud_pause":
                    assert requests == []
                else:
                    assert len(requests) == 1
                    assert {(row["siid"], row["piid"]) for row in requests[0]} == {
                        (1, 1), (2, 1),
                    }
            finally:
                await client.async_close()

    device = None
    asyncio.run(scenario())


@pytest.mark.parametrize("blocked", ["gate", "busy", "expired"])
def test_authoritative_read_fails_closed_before_network_when_blocked(blocked):
    async def scenario():
        async with ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ), session=session,
            )
            if blocked == "gate":
                await client._refresh_lock.acquire()
            elif blocked == "busy":
                client._ensure_device()._update_running = True
            deadline = asyncio.get_running_loop().time() + (
                -1 if blocked == "expired" else 0.05
            )
            try:
                with pytest.raises(DreameLawnMowerConnectionError):
                    await asyncio.wait_for(
                        client.async_refresh_authoritative_snapshot(deadline=deadline),
                        1,
                    )
                if blocked != "busy":
                    assert client._device is None
                assert not client._cloud_read_tasks
            finally:
                if blocked == "gate":
                    client._refresh_lock.release()
                await client.async_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["cancel", "close"])
def test_authoritative_snapshot_worker_remains_owned_until_finished(stop):
    from threading import Event
    from unittest.mock import AsyncMock

    async def scenario():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()
        async with ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ), session=session,
            )
            device = client._ensure_device()
            client._async_update_device = AsyncMock(return_value=device)

            def snapshot(_device, **_kwargs):
                loop.call_soon_threadsafe(started.set)
                assert release.wait(3)
                return object()

            client._snapshot_from_device = snapshot
            refresh = asyncio.create_task(client.async_refresh_authoritative_snapshot())
            close = None
            try:
                await asyncio.wait_for(started.wait(), 1)
                if stop == "close":
                    close = asyncio.create_task(client.async_close())
                else:
                    refresh.cancel()
                await asyncio.sleep(0.02)
                assert not refresh.done()
                assert client._cloud_read_tasks
                if close is not None:
                    assert not close.done()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(refresh, 1)
                if close is not None:
                    await asyncio.wait_for(close, 1)
                assert not client._cloud_read_tasks
                assert not session.closed
            finally:
                release.set()
                await asyncio.gather(refresh, return_exceptions=True)
                if close is not None:
                    await asyncio.gather(close, return_exceptions=True)
                await client.async_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
def test_native_login_retains_mqtt_identity_atomically(monkeypatch, account_type):
    strings = cloud_strings(account_type)
    payload = login_response(strings)
    payload.update({"uid": 123, strings[21]: "eu"})

    async def handler(_request):
        return web.json_response(payload)

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            cloud = DreameCloudSession(
                session, **{**OPTIONS, "account_type": account_type},
            )
            await cloud.async_login()
            assert cloud._user_id == "123"
            assert cloud._region == "eu"
            previous = (cloud._token, cloud._refresh_token, cloud._expires_at,
                        cloud._user_id, cloud._region)
            payload.update({strings[18]: "replacement-access", "uid": []})
            with pytest.raises(DreameLawnMowerAuthError):
                await cloud.async_login()
            assert (cloud._token, cloud._refresh_token, cloud._expires_at,
                    cloud._user_id, cloud._region) == previous

    asyncio.run(scenario())


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("kind", ["ota", "preferences"])
@pytest.mark.parametrize("missing", [False, True])
def test_public_batch_metadata_reads_use_native_http(
    monkeypatch, account_type, kind, missing,
):
    strings = cloud_strings(account_type)
    seen = []

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        seen.append(request.path)
        assert request.path == "/" + "/".join(strings[i] for i in (23, 26, 44))
        keys = ([*(f"OTA_INFO.{i}" for i in range(4)), "OTA_INFO.info",
                 "prop.s_auto_upgrade"] if kind == "ota" else
                [*(f"SETTINGS.{i}" for i in range(10)), "SETTINGS.info"])
        assert await request.json() == {"did": "42", strings[35]: keys}
        data = ({"OTA_INFO.0": "[2,35]", "prop.s_auto_upgrade": "1"}
                if kind == "ota" else {"SETTINGS.0": "[]"})
        return web.json_response({"code": 0, "data": None if missing else data})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": account_type}, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type=account_type, country="eu",
                ),
            )
            try:
                result = (await client.async_get_batch_ota_info(include_raw=True)
                          if kind == "ota" else
                          await client.async_get_batch_mowing_preferences(
                              include_raw=True,
                          ))
                if missing:
                    assert result["available"] is False
                    label = "OTA" if kind == "ota" else "settings"
                    assert result["errors"] == [{
                        "stage": "ota" if kind == "ota" else "settings",
                        "error": f"Batch device data returned no {label} payload.",
                    }]
                elif kind == "ota":
                    assert result["ota_state"] == 2
                    assert result["ota_progress"] == 35
                    assert result["auto_upgrade_enabled"] is True
                    assert result["raw_text"] == "[2,35]"
                else:
                    assert result["maps"] == []
                    assert result["errors"] == []
                assert len(seen) == 1
                assert client._device is None
                assert not client._cloud_read_tasks
            finally:
                await client.async_close()
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("mode", ["normal", "partial", "batch_only"])
def test_firmware_support_uses_native_metadata(monkeypatch, account_type, mode):
    strings = cloud_strings(account_type)
    seen = []

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        seen.append(request.path)
        if request.path.endswith("device/info"):
            if mode == "partial":
                return web.Response(status=403)
            return web.json_response({"code": 0, "data": None})
        if request.path.endswith("device/listV2"):
            return web.json_response({"code": 0, "data": None})
        if request.path.endswith("checkDeviceVersion"):
            return web.json_response({"code": 0, "data": {
                "curVersion": "1.0", "newVersion": "1.1", "hasNewFirmware": True,
            }})
        assert request.path == "/" + "/".join(strings[i] for i in (23, 26, 44))
        return web.json_response({"code": 0, "data": {
            "OTA_INFO.0": "[2,35]", "prop.s_auto_upgrade": "1",
        }})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": account_type}, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type=account_type, country="eu",
                ),
            )
            try:
                result = await client.async_get_firmware_update_support(
                    include_cloud=mode != "batch_only",
                )
                assert result.ota_state == 2
                assert result.ota_progress == 35
                assert result.auto_upgrade_enabled is True
                assert result.debug_catalog_available is None
                assert len(seen) == (1 if mode == "batch_only" else 4)
                if mode != "batch_only":
                    assert result.latest_version == "1.1"
                    assert result.cloud_check_update_available is True
                if mode == "partial":
                    assert "cloud_device_info:" in result.cloud_error
                else:
                    assert result.cloud_error is None
                assert not client._cloud_read_tasks
            finally:
                await client.async_close()
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["cancel", "close"])
def test_firmware_support_drains_started_workers(monkeypatch, stop):
    from threading import Event
    from unittest.mock import AsyncMock

    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        client_firmware_reads,
    )

    async def scenario():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()
        finished = Event()
        async with ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ),
            )
            client.async_get_batch_ota_info = AsyncMock(return_value={})

            def blocked(*args, **kwargs):
                loop.call_soon_threadsafe(started.set)
                assert release.wait(3)
                finished.set()
                return {}

            monkeypatch.setattr(
                client_firmware_reads,
                "firmware_update_support_from_device", blocked,
            )
            task = asyncio.create_task(client.async_get_firmware_update_support(
                include_cloud=False,
            ))
            close = None
            try:
                await asyncio.wait_for(started.wait(), 2)
                if stop == "close":
                    close = asyncio.create_task(client.async_close())
                else:
                    task.cancel()
                await asyncio.sleep(0.02)
                assert not task.done()
                assert client._cloud_read_tasks
                if close is not None:
                    assert not close.done()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
                if close is not None:
                    await asyncio.wait_for(close, 2)
                assert finished.is_set()
                assert not client._cloud_read_tasks
                assert not session.closed
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
                if close is not None:
                    await asyncio.gather(close, return_exceptions=True)
                await client.async_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("account_type", ["dreame", "mova"])
@pytest.mark.parametrize("protocol", ["document2", "document3", "tables", "partial"])
def test_native_schedule_read_preserves_protocol_results(
    monkeypatch, account_type, protocol,
):
    strings = cloud_strings(account_type)
    text = json.dumps({"v": 42, "d": [[0, 1, ""]]})
    seen = []

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        body = await request.json()
        action = body["data"]["params"]["in"][0]
        seen.append(action)
        assert action["m"] == "g"
        command = action["t"]
        response = {"r": -1}
        if command == "MAPL":
            response = {"r": 0, "d": [[0, 1, 1, 1, 0]]}
        elif command == "SCHDT":
            response = {"r": 0, "d": []}
        elif command == "SCHDI" and protocol in {"tables", "partial"}:
            response = {"r": 0, "d": [
                [0, 1, 0, "Morning", [[10, 2]]], [1, 0, 0, "Evening", []],
            ]}
        elif command == "SCHDC" and protocol == "tables":
            response = {"r": 0, "d": [10, 1, 0, 480, [1], []]}
        elif command == "SCHDIV" + protocol.removeprefix("document"):
            response = {"r": 0, "d": {"i": action["d"]["i"], "v": 42, "l": len(text)}}
        elif command.startswith("SCHDDV"):
            offset = action["d"]["s"]
            chunk = text[offset:offset + action["d"]["l"]]
            response = {"r": 0, "d": {
                "d": chunk, "l": len(chunk), "s": offset, "v": 42,
            }}
        return web.json_response({"code": 0, "data": {"result": {"out": [response]}}})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": account_type}, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type=account_type, country="eu",
                ),
            )
            client._ensure_device()._protocol.cloud._host = "hub.example.invalid"
            try:
                result = await client.async_get_app_schedules(
                    map_indices=(
                        None if protocol == "document2" and account_type == "dreame"
                        else [0]
                    ),
                    include_raw=True, chunk_size=10,
                )
                schedule = result["schedules"][-1]
                if protocol == "document2" and account_type == "dreame":
                    assert [item["idx"] for item in result["schedules"]] == [-1, 0]
                    assert seen[1]["t"] == "MAPL"
                assert result["available"] is True
                assert result["errors"] == []
                assert seen[0]["t"] == "SCHDT"
                if protocol.startswith("document"):
                    assert schedule["protocol"] == "document"
                    assert schedule["document_version"] == int(protocol[-1])
                    assert schedule["raw_text"] == text
                    assert schedule["downloaded_size"] == len(text)
                    assert schedule["chunk_count"] > 1
                    assert schedule["plan_count"] == 1
                else:
                    assert schedule["protocol"] == "tables"
                    assert schedule["plan_count"] == 2
                    assert schedule["plans"][0]["enabled"] is True
                    assert schedule["plans"][0]["tasks_complete"] is (
                        protocol == "tables"
                    )
                assert schedule["read_status"] == (
                    "partial" if protocol == "partial" else "complete"
                )
                assert not client._cloud_read_tasks
                assert not client._schedule_async_gate.locked()
            finally:
                await client.async_close()
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["cancel", "close"])
@pytest.mark.parametrize("start_evidence", [False, "inventory", "schedule"])
def test_native_schedule_serializes_threads_and_tasks(
    monkeypatch, stop, start_evidence,
):
    strings = cloud_strings("dreame")

    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def handler(request):
            if request.path == strings[17]:
                return web.json_response(login_response(strings))
            body = await request.json()
            calls.append(body)
            action = body["data"]["params"]["in"][0]
            if start_evidence == "schedule" and action["t"] == "MAPL":
                return web.json_response({"code": 0, "data": {"result": {"out": [
                    {"r": 0, "d": [[0, 1, 1, 1, 0]]},
                ]}}})
            entered.set()
            await release.wait()
            return web.json_response({"code": 0, "data": {"result": {"out": [
                {"r": 0, "d": {"l": 0, "v": 65535}},
            ]}}})

        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ),
            )
            client._ensure_device()._protocol.cloud._host = "hub.example.invalid"

            def legacy_operation_can_enter():
                acquired = client._schedule_operation_lock.acquire(blocking=False)
                if acquired:
                    client._schedule_operation_lock.release()
                return acquired

            first = asyncio.create_task(
                client.async_get_schedule_start_evidence() if start_evidence
                else client.async_get_app_schedules(
                    map_indices=[0], include_current_task=False,
                )
            )
            second = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                assert not await asyncio.to_thread(legacy_operation_can_enter)
                second = asyncio.create_task(client.async_get_app_schedules(
                    map_indices=[0], include_current_task=False,
                ))
                await asyncio.sleep(0.02)
                assert len(calls) == (2 if start_evidence == "schedule" else 1)
                assert not second.done()
                if stop == "close":
                    await asyncio.wait_for(client.async_close(), 2)
                else:
                    first.cancel()
                    second.cancel()
                for task in (first, second):
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 2)
                assert await asyncio.to_thread(legacy_operation_can_enter)
                assert not client._schedule_async_gate.locked()
                assert not client._cloud_read_tasks
                assert not session.closed
            finally:
                release.set()
                first.cancel()
                if second is not None:
                    second.cancel()
                    await asyncio.gather(second, return_exceptions=True)
                await asyncio.gather(first, return_exceptions=True)
                await client.async_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("inventory", [
    {"r": 0, "d": [[0, 1, 1, 1, 0], [1, 0, 0, 0, 0]]},
    {"r": 0, "d": []},
    {"r": -1, "d": [[0, 1, 1, 1, 0]]},
    {"r": 0, "d": "unknown"},
    None,
    42,
])
def test_native_schedule_start_requires_authoritative_inventory(monkeypatch, inventory):
    strings = cloud_strings("dreame")
    seen = []

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        body = await request.json()
        action = body["data"]["params"]["in"][0]
        seen.append(action)
        assert action["m"] == "g"
        response = inventory if action["t"] == "MAPL" else {
            "r": 0, "d": {"i": action["d"]["i"], "l": 0, "v": 65535},
        }
        output = [] if response is None else [response]
        return web.json_response({"code": 0, "data": {"result": {"out": output}}})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ),
            )
            client._ensure_device()._protocol.cloud._host = "hub.example.invalid"
            try:
                if (
                    not isinstance(inventory, dict) or inventory["r"] != 0
                    or inventory["d"] == "unknown"
                ):
                    with pytest.raises(
                        DreameLawnMowerConnectionError,
                        match="inventory is unknown|App action failed",
                    ):
                        await client.async_get_schedule_start_evidence()
                    assert len(seen) == 1
                else:
                    result = await client.async_get_schedule_start_evidence()
                    indices = [0] if inventory["d"] else []
                    assert result["map_inventory_valid"] is True
                    assert result["map_indices"] == indices
                    assert result["current_map_index"] == (0 if indices else None)
                    assert [item["idx"] for item in result["schedules"]] == [
                        -1, *indices,
                    ]
                    assert all(
                        item["read_status"] == "complete"
                        for item in result["schedules"]
                    )
                    assert seen[0]["t"] == "MAPL"
                    assert all(action["t"] != "SCHDT" for action in seen)
                assert not client._schedule_async_gate.locked()
                assert not client._cloud_read_tasks
            finally:
                await client.async_close()
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("method,scenario_name", [
    ("device_settings", "valid"), ("weather_protection", "valid"),
    ("weather_protection", "partial"), ("weather_protection", "unavailable"),
    ("maintenance_status", "valid"), ("maintenance_status", "fallback"),
    ("voice_settings", "valid"), ("voice_settings", "fallback"),
])
def test_native_settings_preserve_read_evidence(monkeypatch, method, scenario_name):
    strings = cloud_strings("dreame")
    seen = []
    config = {
        "BAT": [15, 95, 1, 0, 1080, 480], "WRF": 1, "WRP": [1, 8, 1],
        "CMS": [4896, 16752, 6849, -1], "LANG": [8, 13], "VOL": 75,
    }

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        body = await request.json()
        action = body["data"]["params"]["in"][0]
        assert action["m"] == "g"
        command = action["t"]
        seen.append(command)
        response = {"r": 0, "d": config}
        if command == "RPET":
            response = {"r": 0, "d": {"endTime": 12345}}
        elif command == "CMS":
            response = {"r": 0, "d": {"value": config["CMS"]}}
        if scenario_name == "unavailable":
            response = {"r": -1}
        elif scenario_name == "partial" and command == "CFG":
            response = {"r": -1}
        elif scenario_name == "fallback" and len(seen) == 1:
            response = {"r": 0, "d": None}
        return web.json_response({"code": 0, "data": {"result": {"out": [response]}}})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ),
            )
            client._ensure_device()._protocol.cloud._host = "hub.example.invalid"
            try:
                result = await getattr(client, "async_get_" + method)(include_raw=True)
                assert result["available"] is (scenario_name != "unavailable")
                if method in {"device_settings", "weather_protection"}:
                    assert result["source"] == "app_action_" + method
                    assert seen == ["CFG", "RPET"]
                    if scenario_name == "valid":
                        assert result["recharge_battery_level"] == 15
                        assert result["charging_period_enabled"] is False
                        assert result["raw_config"]["d"]["WRP"] == [1, 8, 1]
                    else:
                        assert result["errors"][0]["stage"] == "config"
                    if scenario_name == "unavailable":
                        assert result["warnings"][0]["stage"] == "rain_end_time"
                    else:
                        assert result["rain_protect_end_time"] == 12345
                elif method == "maintenance_status":
                    assert result["raw_cms"] == config["CMS"]
                    assert result["due_items"] == ["robot"]
                    assert seen == (["CMS", "CFG"] if scenario_name == "fallback"
                                    else ["CMS"])
                else:
                    assert result["volume"] == 75
                    assert result["present_config_keys"] == ["LANG", "VOL"]
                    assert "voice_prompt_flags" not in result
                    assert seen == (["CFG", "CFG", "RPET"]
                                    if scenario_name == "fallback" else ["CFG"])
                assert not client._cloud_read_tasks
            finally:
                await client.async_close()
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["cancel", "close"])
@pytest.mark.parametrize("phase", ["CFG", "RPET"])
def test_native_settings_cancel_without_followup_reads(monkeypatch, stop, phase):
    strings = cloud_strings("dreame")

    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        seen = []

        async def handler(request):
            if request.path == strings[17]:
                return web.json_response(login_response(strings))
            body = await request.json()
            command = body["data"]["params"]["in"][0]["t"]
            seen.append(command)
            if command == phase:
                entered.set()
                await release.wait()
            return web.json_response({"code": 0, "data": {"result": {"out": [
                {"r": 0, "d": {}},
            ]}}})

        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **OPTIONS, session=session,
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="dreame.mower.g2408",
                    display_model="A2", account_type="dreame", country="eu",
                ),
            )
            client._ensure_device()._protocol.cloud._host = "hub.example.invalid"
            task = asyncio.create_task(client.async_get_device_settings())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                if stop == "close":
                    await asyncio.wait_for(client.async_close(), 2)
                else:
                    task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
                assert seen == (["CFG"] if phase == "CFG" else ["CFG", "RPET"])
                assert not client._cloud_read_tasks
                assert not session.closed
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await client.async_close()

    asyncio.run(scenario())
