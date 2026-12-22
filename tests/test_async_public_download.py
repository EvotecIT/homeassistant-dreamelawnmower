"""Anonymous HTTP boundary, catalog decoding and native read lifetime."""

from __future__ import annotations

import asyncio
import gzip
import time
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, web
from yarl import URL

from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
    public_download,
)

from .test_async_app_preferences import make_client
from .test_async_cloud_session import (
    DreameLawnMowerConnectionError,
    cloud_strings,
    login_response,
    server,
)


@pytest.mark.parametrize("default_auth", [False, True])
def test_download_isolates_credentials_redirects_and_shared_pool(
    monkeypatch, tmp_path, default_auth,
):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login netrc-user password netrc-password\n")
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    seen = []

    async def handler(request):
        seen.append(dict(request.headers))
        for key in ("Authorization", "Cookie", "X-Account-Token"):
            assert key not in request.headers
        if request.path == "/redirect":
            response = web.Response(status=302, headers={"Location": "/payload"})
            response.set_cookie("download-cookie", "private")
            return response
        return web.Response(body=b"public data")

    async def scenario():
        async with server(monkeypatch, handler) as url, ClientSession(
            headers={
                "X-Account-Token": "private", "Cookie": "private=1",
                **({"Authorization": "Bearer borrowed"} if default_auth else {}),
            },
            cookies={"account": "private"}, trust_env=True,
        ) as session:
            connector = session.connector
            for _ in range(2):
                assert await public_download.async_download_public_file(
                    session, url + "/redirect", deadline=time.monotonic() + 5,
                ) == b"public data"
            assert not connector.closed
            assert not session.closed
            assert session.headers["X-Account-Token"] == "private"
            cookies = session.cookie_jar.filter_cookies(URL(url))
            assert "download-cookie" not in cookies

    asyncio.run(scenario())
    assert len(seen) == 4


@pytest.mark.parametrize("mode", [
    "compressed", "deadline", "retry", "invalid_redirect",
])
def test_download_limits_deadlines_retry_and_redirect_credentials(monkeypatch, mode):
    calls = []

    async def scenario():
        release = asyncio.Event()

        async def handler(request):
            calls.append(request.path)
            if mode == "compressed":
                return web.Response(body=gzip.compress(b"x" * 1025),
                                    headers={"Content-Encoding": "gzip"})
            if mode == "deadline":
                await release.wait()
            if mode == "invalid_redirect":
                return web.Response(status=302, headers={
                    "Location": "http://user:private@127.0.0.1/forbidden",
                })
            if mode == "retry" and len(calls) == 1:
                return web.Response(status=503)
            return web.Response(body=b"ok")

        async with server(monkeypatch, handler) as url, ClientSession() as session:
            try:
                operation = public_download.async_download_public_file(
                    session, url, deadline=time.monotonic() + (
                        0.1 if mode == "deadline" else 5
                    ), max_bytes=1024, attempts=2,
                )
                if mode == "retry":
                    assert await operation == b"ok"
                    assert len(calls) == 2
                else:
                    with pytest.raises(DreameLawnMowerConnectionError) as error:
                        await operation
                    assert "private" not in str(error.value)
                    assert len(calls) == 1
                assert not session.closed
                assert not session.connector.closed
            finally:
                release.set()

    asyncio.run(scenario())


@pytest.mark.parametrize("api", ["async", "sync"])
@pytest.mark.parametrize("version", [None, "1.0"])
def test_retired_catalog_rejects_reads_before_network_or_device_access(
    monkeypatch, api, version,
):
    from unittest.mock import Mock

    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        cloud_session,
    )

    download = AsyncMock(side_effect=AssertionError("unexpected public download"))
    sync_download = Mock(side_effect=AssertionError("unexpected sync download"))
    monkeypatch.setattr(cloud_session.DreameCloudSession, "async_get_public_file",
                        download)
    monkeypatch.setattr("urllib.request.urlopen", sync_download)

    async def scenario():
        async with ClientSession() as session:
            client = make_client(session)
            refresh = Mock(side_effect=AssertionError("unexpected device refresh"))
            monkeypatch.setattr(client, "_sync_update_device", refresh)
            async_refresh = AsyncMock(side_effect=AssertionError("unexpected refresh"))
            monkeypatch.setattr(client, "_async_update_device", async_refresh)
            ensure_device = Mock(side_effect=AssertionError("unexpected device access"))
            monkeypatch.setattr(client, "_ensure_device", ensure_device)
            try:
                with pytest.raises(DreameLawnMowerConnectionError,
                                   match="disabled.*no longer trusted"):
                    if api == "async":
                        await client.async_get_debug_ota_catalog(
                            current_version=version, include_raw=True,
                        )
                    else:
                        client._sync_get_debug_ota_catalog(
                            current_version=version, include_raw=True,
                        )
                refresh.assert_not_called()
                async_refresh.assert_not_awaited()
                ensure_device.assert_not_called()
                download.assert_not_awaited()
                sync_download.assert_not_called()
                assert not client._cloud_read_tasks
                assert not session.closed
            finally:
                await client.async_close()

    asyncio.run(scenario())


def test_firmware_support_retains_approved_evidence_when_retired_catalog_requested():
    async def scenario():
        async with ClientSession() as session:
            client = make_client(session)
            client.async_get_batch_ota_info = AsyncMock(return_value={
                "available": True, "update_available": False,
            })
            client._device.info = type("Info", (), {"firmware_version": "1.0"})()
            try:
                result = await client.async_get_firmware_update_support(
                    include_cloud=False, include_debug_ota_catalog=True,
                )
                assert result.current_version == "1.0"
                assert result.debug_catalog_available is False
                assert result.update_available is False
                catalog = result.evidence["debug_ota_catalog"]
                assert catalog["available"] is False
                assert catalog["status"] == "disabled"
                assert catalog["reason"] == "source_no_longer_trusted"
                assert catalog["errors"] == {"type": "array", "count": 1}
                assert not result.debug_catalog_latest_release_candidates
                client.async_get_batch_ota_info.assert_awaited_once()
                assert not client._cloud_read_tasks
            finally:
                await client.async_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["info", "list", "missing", "malformed", "failure"])
def test_native_key_definition_keeps_discovery_and_result_contract(monkeypatch, mode):
    strings = cloud_strings("dreame")
    downloads = []
    inventory = []

    async def scenario():
        async def handler(request):
            if request.path == strings[17]:
                return web.json_response(login_response(strings))
            definition = {"url": base + "/definition", "ver": 10}
            if request.path.endswith("/device/info"):
                return web.json_response({"code": 0, "data": {
                    "did": "42", strings[8]: "user", strings[35]: "dreame.mower.g2408",
                    strings[9]: "hub.example.invalid", strings[10]: "{}",
                    "keyDefine": {} if mode in ("list", "missing") else definition,
                }})
            if request.path == "/definition":
                downloads.append(request.path)
                assert "Authorization" not in request.headers
                assert "Cookie" not in request.headers
                if mode == "failure":
                    return web.Response(status=404)
                if mode == "malformed":
                    return web.Response(body=b"bad JSON")
                return web.json_response({"keyDefine": {"2.1": "Charging"}})
            inventory.append(request.path)
            return web.json_response({"code": 0, "data": {"page": {"records": [
                {"did": "42", "keyDefine": definition} if mode == "list" else {},
            ]}}})

        async with server(monkeypatch, handler) as base, ClientSession() as session:
            client = make_client(session)
            try:
                result = await client.async_get_cloud_key_definition(language="en")
                assert result["url_present"] is (mode != "missing")
                assert result["fetched"] is (mode in ("info", "list"))
                assert len(inventory) == (1 if mode in ("list", "missing") else 0)
                assert len(downloads) == (0 if mode == "missing" else 1)
                if mode == "missing":
                    assert result["source"] is None
                    assert result["error"] == "key_define_url_missing"
                else:
                    assert result["source"] == (
                        "device_list_v2" if mode == "list" else "device_info"
                    )
                    assert result["ver"] == 10
                    if mode in ("info", "list"):
                        assert result["payload"] == {"keyDefine": {"2.1": "Charging"}}
                    else:
                        assert result["error"] == (
                            "key_definition_parse_failed" if mode == "malformed"
                            else "key_definition_fetch_failed"
                        )
            finally:
                await client.async_close()
            assert not session.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("explicit", [False, True])
def test_download_honors_proxy_without_origin_credentials(monkeypatch, explicit):
    seen = []

    async def handler(request):
        seen.append(request.raw_path)
        assert "Authorization" not in request.headers
        assert request.headers["Proxy-Authorization"] == "Basic cHJveHk6cHc="
        return web.Response(body=b"proxied")

    async def scenario():
        async with server(monkeypatch, handler) as proxy:
            monkeypatch.setenv("http_proxy", proxy.replace("http://", "http://proxy:pw@"))
            monkeypatch.setenv("no_proxy", "")
            monkeypatch.setenv("NO_PROXY", "")
            headers = {"Authorization": "private", "Cookie": "private=1"}
            if explicit:
                headers["Proxy-Authorization"] = "Basic cHJveHk6cHc="
            async with ClientSession(
                proxy=proxy if explicit else None, trust_env=not explicit,
                headers=headers,
            ) as session:
                assert await public_download.async_download_public_file(
                    session, "http://download.example.invalid/file",
                    deadline=time.monotonic() + 5,
                ) == b"proxied"
                assert not session.connector.closed

    asyncio.run(scenario())
    assert seen == ["http://download.example.invalid/file"]


def test_https_proxy_connect_carries_only_proxy_credentials(monkeypatch):
    async def scenario():
        requests = []

        async def proxy(reader, writer):
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_server(proxy, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            monkeypatch.setenv("https_proxy", f"http://proxy:pw@127.0.0.1:{port}")
            monkeypatch.setenv("no_proxy", "")
            monkeypatch.setenv("NO_PROXY", "")
            async with ClientSession(
                trust_env=True, headers={"Authorization": "Bearer borrowed"},
            ) as session:
                with pytest.raises(DreameLawnMowerConnectionError):
                    await public_download.async_download_public_file(
                        session, "https://download.example.invalid/file",
                        deadline=time.monotonic() + 5, attempts=1,
                    )
        request, = requests
        assert request.startswith(b"CONNECT download.example.invalid:443 ")
        assert b"\r\nProxy-Authorization: Basic cHJveHk6cHc=\r\n" in request
        assert b"\r\nauthorization:" not in request.lower()
        assert b"borrowed" not in request

    asyncio.run(scenario())


def test_public_download_response_preserves_file_identity(monkeypatch):
    async def handler(request):
        return web.Response(
            body=b"file bytes", content_type="application/pcd", headers={
            "ETag": "version-2", "Last-Modified": "Tue, 06 Oct 2026 12:00:00 GMT",
        })

    async def scenario():
        async with server(monkeypatch, handler) as url, ClientSession() as session:
            response = await public_download.async_download_public_response(
                session, url, deadline=time.monotonic() + 2,
            )
            assert response.content == b"file bytes"
            assert response.content_type == "application/pcd"
            assert response.etag == "version-2"
            assert response.last_modified == "Tue, 06 Oct 2026 12:00:00 GMT"
            assert not session.closed

    asyncio.run(scenario())


def test_https_only_download_rejects_cleartext_before_dispatch(monkeypatch):
    seen = []

    async def handler(request):
        seen.append(request.path)
        return web.Response(body=b"unexpected")

    async def scenario():
        async with server(monkeypatch, handler) as url, ClientSession() as session:
            with pytest.raises(public_download.PublicDownloadError) as failure:
                await public_download.async_download_public_response(
                    session, url, deadline=time.monotonic() + 2, https_only=True,
                )
            assert failure.value.reason == "https_redirect"
            assert not seen
            assert not session.closed

    asyncio.run(scenario())
