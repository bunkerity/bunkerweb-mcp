import base64
from http import HTTPStatus
from ipaddress import IPv4Address
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from bunkerweb_mcp.client import BunkerWebClient
from bunkerweb_mcp.config import Settings
from bunkerweb_mcp.exceptions import BunkerWebError, ToolValidationError
from bunkerweb_mcp.schemas.bans import BanRequestModel, BansResponse, UnbanRequestModel
from bunkerweb_mcp.schemas.cache import CacheFileKey, CacheFilesDeleteRequest, CacheResponse
from bunkerweb_mcp.schemas.common import ApiResponse
from bunkerweb_mcp.schemas.configs import (
    ConfigCreateRequest,
    ConfigKey,
    ConfigResponse,
    ConfigsDeleteRequest,
    ConfigsResponse,
    ConfigUpdateRequest,
)
from bunkerweb_mcp.schemas.core import AuthResponse, PingResponse
from bunkerweb_mcp.schemas.global_config import GlobalConfigResponse
from bunkerweb_mcp.schemas.instances import (
    InstanceCreateRequest,
    InstancesDeleteRequest,
    InstancesResponse,
    InstanceUpdateRequest,
)
from bunkerweb_mcp.schemas.jobs import JobItem, JobsResponse, RunJobsRequest
from bunkerweb_mcp.schemas.plugins import PluginsResponse
from bunkerweb_mcp.schemas.services import (
    ServiceCreateRequest,
    ServiceResponse,
    ServicesResponse,
    ServiceUpdateRequest,
)


def _make_settings() -> Settings:
    return Settings.model_validate({"BUNKERWEB_BASE_URL": "http://testserver"})


@pytest.mark.asyncio
async def test_read_global_config_falls_back_to_global_config_on_404() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/global_settings":
            return httpx.Response(404, json={"detail": "Not found"})
        return httpx.Response(200, json={"config": {"USE_MODSECURITY": "yes"}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://testserver"
    ) as async_client:
        client = BunkerWebClient(_make_settings(), client=async_client)
        result = await client.read_global_config(full=True, methods=True)
    assert result.data == {"USE_MODSECURITY": "yes"}
    assert [request.url.path for request in requests] == ["/global_settings", "/global_config"]
    assert all(
        dict(request.url.params) == {"full": "true", "methods": "true"} for request in requests
    )


@pytest.mark.asyncio
async def test_read_global_config_does_not_fall_back_on_other_errors() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(403, json={"detail": "Forbidden"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://testserver"
    ) as async_client:
        client = BunkerWebClient(_make_settings(), client=async_client)
        with pytest.raises(BunkerWebError) as caught:
            await client.read_global_config()
    assert caught.value.status == 403
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_get_openapi_version_returns_none_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/openapi.json"
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://testserver"
    ) as async_client:
        client = BunkerWebClient(_make_settings(), client=async_client)
        assert await client.get_openapi_version() is None


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"info":{"version":"1.6.17"}}', "1.6.17"),
        (b"not json", None),
        (b"{}", None),
        (b"[]", None),
        (b'{"info":null}', None),
        (b'{"info":{"version":17}}', None),
    ],
)
@pytest.mark.asyncio
async def test_get_openapi_version_validates_document(body: bytes, expected: str | None) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body)),
        base_url="http://testserver",
    ) as async_client:
        client = BunkerWebClient(_make_settings(), client=async_client)
        assert await client.get_openapi_version() == expected


@pytest.mark.asyncio
async def test_get_openapi_version_swallows_transport_and_server_errors() -> None:
    settings = _make_settings().model_copy(update={"max_retries": 1})

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    for handler in (offline, lambda _: httpx.Response(503)):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://testserver"
        ) as async_client:
            client = BunkerWebClient(settings, client=async_client)
            assert await client.get_openapi_version() is None


@pytest.mark.asyncio
async def test_base_url_uses_configured_url_without_trailing_slash() -> None:
    settings = Settings(BUNKERWEB_BASE_URL="http://configured:8888/api/")
    async with httpx.AsyncClient(base_url="http://injected") as async_client:
        client = BunkerWebClient(settings, client=async_client)
        assert client.base_url == "http://configured:8888/api"


@pytest.mark.asyncio
async def test_client_uses_basic_auth_when_configured() -> None:
    settings = Settings.model_validate(
        {
            "BUNKERWEB_BASE_URL": "http://testserver",
            "BUNKERWEB_API_TOKEN": None,
            "BUNKERWEB_BASIC_USERNAME": "alice",
            "BUNKERWEB_BASIC_PASSWORD": "secret",
        }
    )
    client = BunkerWebClient(settings)
    try:
        auth_header = client.client.headers.get("Authorization")
        expected = base64.b64encode(b"alice:secret").decode("ascii")
        assert auth_header == f"Basic {expected}"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_client_prefers_bearer_over_basic() -> None:
    settings = Settings.model_validate(
        {
            "BUNKERWEB_BASE_URL": "http://testserver",
            "BUNKERWEB_API_TOKEN": "token",
            "BUNKERWEB_BASIC_USERNAME": "alice",
            "BUNKERWEB_BASIC_PASSWORD": "secret",
        }
    )
    client = BunkerWebClient(settings)
    try:
        auth_header = client.client.headers.get("Authorization")
        assert auth_header == "Bearer token"
    finally:
        await client.close()


def _json_case(
    method_name: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    expected_args: tuple[Any, ...],
    expected_kwargs: dict[str, Any],
    return_value: Any,
) -> tuple[str, tuple[Any, ...], dict[str, Any], tuple[Any, ...], dict[str, Any], Any]:
    return method_name, args, kwargs, expected_args, expected_kwargs, return_value


INSTANCE_CREATE_PAYLOAD = InstanceCreateRequest(
    hostname="edge-1",
    name="edge-1",
    port=8080,
    listen_https=True,
    https_port=8443,
    server_name="edge.local",
    method="api",
)

INSTANCE_UPDATE_PAYLOAD = InstanceUpdateRequest(
    name="Edge",
    port=8081,
    listen_https=False,
    https_port=8444,
    server_name="edge.local",
    method="api",
)

BAN_PAYLOAD = BanRequestModel(ip=IPv4Address("1.2.3.4"), exp=60, reason="api")
UNBAN_PAYLOAD = UnbanRequestModel(ip=IPv4Address("1.2.3.4"))

SERVICE_CREATE_PAYLOAD = ServiceCreateRequest(
    server_name="svc.example",
    is_draft=True,
    variables={"key": "value"},
)

SERVICE_UPDATE_PAYLOAD = ServiceUpdateRequest(
    server_name="svc-new",
    is_draft=False,
    variables={"key": "updated"},
)

SERVICE_CONFIG_PAYLOAD = {
    "SERVER_NAME": {
        "value": "integration.api.test",
        "global": False,
        "method": "api",
        "default": "",
        "template": None,
    },
    "IS_DRAFT": {
        "value": "no",
        "global": False,
        "method": "default",
        "default": "no",
        "template": None,
    },
    "USE_TEMPLATE": {
        "value": "",
        "global": True,
        "method": "default",
        "default": "",
        "template": None,
    },
}

CONFIG_CREATE_PAYLOAD = ConfigCreateRequest(
    service="svc",
    type="http",
    name="snippet",
    data="content",
    is_draft=True,
)

CONFIG_UPDATE_PAYLOAD = ConfigUpdateRequest(
    service="svc2",
    type="http",
    name="snippet2",
    data="updated",
    is_draft=True,
)

CONFIG_KEY_GLOBAL = ConfigKey(service=None, type="http", name="snippet")
CONFIG_KEY_SERVICE = ConfigKey(service="svc", type="http", name="snippet")

CACHE_DELETE_PAYLOAD = CacheFilesDeleteRequest(
    cache_files=[
        CacheFileKey.model_validate(
            {"service": "svc", "plugin": "plug", "jobName": "job", "fileName": "file"}
        )
    ]
)

RUN_JOBS_PAYLOAD = RunJobsRequest(jobs=[JobItem(plugin="plug", name="job")])

REQUEST_JSON_CASES = [
    _json_case(
        "ping",
        (),
        {},
        ("GET", "/ping"),
        {"response_model": PingResponse},
        PingResponse(status="success"),
    ),
    _json_case(
        "list_instances",
        (),
        {},
        ("GET", "/instances"),
        {"response_model": InstancesResponse},
        InstancesResponse(status="success"),
    ),
    _json_case(
        "ping_instances",
        (),
        {},
        ("GET", "/instances/ping"),
        {"response_model": ApiResponse},
        ApiResponse(status="success"),
    ),
    _json_case(
        "stop_instances",
        (),
        {},
        ("POST", "/instances/stop"),
        {"response_model": ApiResponse},
        ApiResponse(status="success"),
    ),
    _json_case(
        "get_instance",
        ("edge-1",),
        {},
        ("GET", "/instances/edge-1"),
        {"response_model": InstancesResponse},
        InstancesResponse(status="success"),
    ),
    _json_case(
        "ping_instance",
        ("edge-1",),
        {},
        ("GET", "/instances/edge-1/ping"),
        {"response_model": ApiResponse},
        ApiResponse(status="success"),
    ),
    _json_case(
        "stop_instance",
        ("edge-1",),
        {},
        ("POST", "/instances/edge-1/stop"),
        {"response_model": ApiResponse},
        ApiResponse(status="success"),
    ),
    _json_case(
        "create_instance",
        (INSTANCE_CREATE_PAYLOAD,),
        {},
        ("POST", "/instances"),
        {
            "json": INSTANCE_CREATE_PAYLOAD.model_dump(exclude_none=True),
            "response_model": InstancesResponse,
        },
        InstancesResponse(status="success"),
    ),
    _json_case(
        "update_instance",
        ("edge-1", INSTANCE_UPDATE_PAYLOAD),
        {},
        ("PATCH", "/instances/edge-1"),
        {
            "json": INSTANCE_UPDATE_PAYLOAD.model_dump(exclude_none=True),
            "response_model": InstancesResponse,
        },
        InstancesResponse(status="success"),
    ),
    _json_case(
        "delete_instances",
        (InstancesDeleteRequest(instances=["edge-1", "edge-2"]),),
        {},
        ("DELETE", "/instances"),
        {
            "json": {"instances": ["edge-1", "edge-2"]},
            "response_model": InstancesResponse,
        },
        InstancesResponse(status="success"),
    ),
    _json_case(
        "reload_instances",
        (),
        {"test": False},
        ("POST", "/instances/reload"),
        {
            "params": {"test": "false"},
            "response_model": ApiResponse,
        },
        ApiResponse(status="success"),
    ),
    _json_case(
        "reload_instance",
        ("edge-1",),
        {"test": False},
        ("POST", "/instances/edge-1/reload"),
        {
            "params": {"test": "false"},
            "response_model": ApiResponse,
        },
        ApiResponse(status="success"),
    ),
    _json_case(
        "ban",
        ([BAN_PAYLOAD],),
        {},
        ("POST", "/bans"),
        {
            "json": BAN_PAYLOAD.model_dump(exclude_none=True, mode="json"),
            "response_model": BansResponse,
            "allowed_statuses": {HTTPStatus.BAD_GATEWAY},
        },
        BansResponse(status="success"),
    ),
    _json_case(
        "unban",
        ([UNBAN_PAYLOAD],),
        {},
        ("DELETE", "/bans"),
        {
            "json": UNBAN_PAYLOAD.model_dump(exclude_none=True, mode="json"),
            "response_model": BansResponse,
            "allowed_statuses": {HTTPStatus.BAD_GATEWAY},
        },
        BansResponse(status="success"),
    ),
    _json_case(
        "list_services",
        (),
        {"with_drafts": False},
        ("GET", "/services"),
        {
            "params": {"with_drafts": "false"},
            "response_model": ServicesResponse,
        },
        ServicesResponse(status="success"),
    ),
    _json_case(
        "get_service",
        ("svc",),
        {"full": True, "methods": False, "with_drafts": False},
        ("GET", "/services/svc"),
        {
            "params": {
                "full": "true",
                "methods": "false",
                "with_drafts": "false",
            },
            "response_model": ServiceResponse,
        },
        ServiceResponse(status="success", service="svc", data=SERVICE_CONFIG_PAYLOAD),
    ),
    _json_case(
        "create_service",
        (SERVICE_CREATE_PAYLOAD,),
        {},
        ("POST", "/services"),
        {
            "json": SERVICE_CREATE_PAYLOAD.model_dump(exclude_none=True),
            "response_model": ServiceResponse,
        },
        ServiceResponse(status="success"),
    ),
    _json_case(
        "update_service",
        ("svc", SERVICE_UPDATE_PAYLOAD),
        {},
        ("PATCH", "/services/svc"),
        {
            "json": SERVICE_UPDATE_PAYLOAD.model_dump(exclude_none=True),
            "response_model": ServiceResponse,
        },
        ServiceResponse(status="success"),
    ),
    _json_case(
        "delete_service",
        ("svc",),
        {},
        ("DELETE", "/services/svc"),
        {"response_model": ApiResponse},
        ApiResponse(status="success"),
    ),
    _json_case(
        "read_global_config",
        (),
        {"full": True, "methods": True},
        ("GET", "/global_settings"),
        {
            "params": {"full": "true", "methods": "true"},
            "response_model": GlobalConfigResponse,
        },
        GlobalConfigResponse(status="success"),
    ),
    _json_case(
        "update_global_config",
        ({"feature": True},),
        {},
        ("PATCH", "/global_settings"),
        {
            "json": {"feature": True},
            "response_model": GlobalConfigResponse,
        },
        GlobalConfigResponse(status="success"),
    ),
    _json_case(
        "list_configs",
        (),
        {"service": "svc", "config_type": "http", "with_drafts": False, "with_data": True},
        ("GET", "/configs"),
        {
            "params": {
                "with_drafts": "false",
                "with_data": "true",
                "service": "svc",
                "type": "http",
            },
            "response_model": ConfigsResponse,
        },
        ConfigsResponse(status="success"),
    ),
    _json_case(
        "create_config",
        (CONFIG_CREATE_PAYLOAD,),
        {},
        ("POST", "/configs"),
        {
            "json": CONFIG_CREATE_PAYLOAD.model_dump(exclude_none=True),
            "response_model": ConfigResponse,
        },
        ConfigResponse(status="success"),
    ),
    _json_case(
        "delete_configs",
        (ConfigsDeleteRequest(configs=[ConfigKey(service=None, type="http", name="snippet")]),),
        {},
        ("DELETE", "/configs"),
        {
            "json": {
                "configs": [
                    {"type": "http", "name": "snippet"},
                ]
            },
            "response_model": ApiResponse,
        },
        ApiResponse(status="success"),
    ),
    _json_case(
        "get_config",
        (CONFIG_KEY_GLOBAL,),
        {"with_data": True},
        ("GET", "/configs/global/http/snippet"),
        {
            "params": {"with_data": "true"},
            "response_model": ConfigResponse,
        },
        ConfigResponse(status="success"),
    ),
    _json_case(
        "update_config",
        (CONFIG_KEY_SERVICE, CONFIG_UPDATE_PAYLOAD),
        {},
        ("PATCH", "/configs/svc/http/snippet"),
        {
            "json": CONFIG_UPDATE_PAYLOAD.model_dump(exclude_none=True),
            "response_model": ConfigResponse,
        },
        ConfigResponse(status="success"),
    ),
    _json_case(
        "list_plugins",
        (),
        {"plugin_type": "external", "with_data": True},
        ("GET", "/plugins"),
        {
            "params": {"type": "external", "with_data": "true"},
            "response_model": PluginsResponse,
        },
        PluginsResponse(status="success"),
    ),
    _json_case(
        "delete_plugin",
        ("plugin-id",),
        {},
        ("DELETE", "/plugins/plugin-id"),
        {"response_model": ApiResponse},
        ApiResponse(status="success"),
    ),
    _json_case(
        "list_cache",
        (),
        {"service": "svc", "plugin": "plug", "job_name": "job", "with_data": True},
        ("GET", "/cache"),
        {
            "params": {
                "with_data": "true",
                "service": "svc",
                "plugin": "plug",
                "job_name": "job",
            },
            "response_model": CacheResponse,
        },
        CacheResponse(status="success"),
    ),
    _json_case(
        "delete_cache_files",
        (CACHE_DELETE_PAYLOAD,),
        {},
        ("DELETE", "/cache"),
        {
            "json": CACHE_DELETE_PAYLOAD.model_dump(exclude_none=True, by_alias=True),
            "response_model": ApiResponse,
        },
        ApiResponse(status="success"),
    ),
    _json_case(
        "list_jobs",
        (),
        {},
        ("GET", "/jobs"),
        {"response_model": JobsResponse},
        JobsResponse(status="success"),
    ),
    _json_case(
        "run_jobs",
        (RUN_JOBS_PAYLOAD,),
        {},
        ("POST", "/jobs/run"),
        {
            "json": RUN_JOBS_PAYLOAD.model_dump(exclude_none=True),
            "response_model": ApiResponse,
        },
        ApiResponse(status="success"),
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method_name,args,kwargs,expected_args,expected_kwargs,return_value",
    REQUEST_JSON_CASES,
)
async def test_client_request_json_methods(
    monkeypatch: pytest.MonkeyPatch,
    method_name: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    expected_args: tuple[Any, ...],
    expected_kwargs: dict[str, Any],
    return_value: Any,
) -> None:
    client = BunkerWebClient(_make_settings())
    mock = AsyncMock(return_value=return_value)
    monkeypatch.setattr(client, "_request_json", mock)
    method = getattr(client, method_name)
    result = await method(*args, **kwargs)
    assert result is return_value
    mock.assert_awaited_once_with(*expected_args, **expected_kwargs)
    await client.close()


@pytest.mark.asyncio
async def test_ban_requires_payload() -> None:
    settings = _make_settings()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    ) as async_client:
        client = BunkerWebClient(settings, client=async_client)
        with pytest.raises(BunkerWebError):
            await client.ban([])
        await client.close()


async def _list_bans_for(status_code: int, payload: Any) -> BansResponse:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=payload)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://testserver"
    ) as async_client:
        client = BunkerWebClient(_make_settings(), client=async_client)
        try:
            return await client.list_bans()
        finally:
            await client.close()


@pytest.mark.asyncio
async def test_list_bans_502_with_only_successful_instances_is_partial() -> None:
    # BunkerWeb answers 502 with a map of the instances that responded when another one is down;
    # the unreachable instance is absent from the map (ApiCaller.send_to_apis).
    payload = {"node-a": {"status": "success", "data": [{"ip": "1.2.3.4", "exp": 0}]}}
    result = await _list_bans_for(502, payload)
    assert isinstance(result, BansResponse)
    assert result.status == "partial"
    assert result.message
    assert result.data == payload


@pytest.mark.asyncio
async def test_list_bans_502_all_down_body_is_error() -> None:
    # BunkerWeb answers 502 with this body when no instance responds (routers/bans.py).
    result = await _list_bans_for(502, {"status": "error", "msg": "internal error"})
    assert result.status == "error"
    assert result.message


@pytest.mark.asyncio
async def test_list_bans_502_wrapped_success_is_not_plain_success() -> None:
    with_data = await _list_bans_for(502, {"status": "success", "data": [{"ip": "1.2.3.4"}]})
    assert with_data.status == "partial"
    assert with_data.data == [{"ip": "1.2.3.4"}]
    without_data = await _list_bans_for(502, {"status": "success", "data": []})
    assert without_data.status == "error"


@pytest.mark.asyncio
async def test_list_bans_502_unusable_payload_is_error() -> None:
    assert (await _list_bans_for(502, {})).status == "error"
    assert (await _list_bans_for(502, {"node-a": {"status": "error", "msg": "x"}})).status == (
        "error"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [200, 502])
@pytest.mark.parametrize("host", ["status", "message", "data", "msg"])
async def test_list_bans_hostnames_that_match_envelope_keys_keep_their_bans(
    status_code: int, host: str
) -> None:
    # Hostnames are map keys, so one can be named like an envelope key.
    payload = {
        host: {"status": "success", "data": [{"ip": "1.2.3.4", "exp": 0}]},
        "node-b": {"status": "success", "data": [{"ip": "5.6.7.8", "exp": 0}]},
    }
    result = await _list_bans_for(status_code, payload)
    assert result.data == payload
    assert result.status == ("success" if status_code == 200 else "partial")


@pytest.mark.asyncio
async def test_list_bans_502_host_named_status_does_not_hide_a_failure() -> None:
    payload = {
        "status": {"status": "success", "data": []},
        "node-b": {"status": "error", "msg": "boom"},
    }
    result = await _list_bans_for(502, payload)
    assert result.data == payload
    assert result.status == "partial"
    assert result.message
    assert "node-b: error (boom)" in result.message


@pytest.mark.asyncio
async def test_list_bans_502_every_instance_responded_one_answered_500() -> None:
    # ApiCaller keeps the body of an instance that answered HTTP 500, so every instance is in
    # the map and BunkerWeb still answers 502.
    payload = {
        "node-a": {"status": "success", "data": [{"ip": "1.2.3.4", "exp": 0}]},
        "node-b": {"status": "error", "msg": "internal error"},
    }
    result = await _list_bans_for(502, payload)
    assert result.status == "partial"
    assert result.data == payload
    assert result.message == (
        "BunkerWeb answered 502: the ban list is incomplete. (node-b: error (internal error))"
    )
    assert "did not respond" not in result.message


@pytest.mark.asyncio
async def test_list_bans_502_envelope_keeps_the_upstream_detail() -> None:
    result = await _list_bans_for(502, {"status": "error", "msg": "internal error"})
    assert result.status == "error"
    assert result.message == (
        "BunkerWeb answered 502: no instance returned its bans. (internal error)"
    )
    kept = await _list_bans_for(502, {"status": "partial", "message": "one down", "data": [1]})
    assert kept.status == "partial"
    assert kept.message == "BunkerWeb answered 502: the ban list is incomplete. (one down)"


@pytest.mark.asyncio
async def test_list_bans_200_map_keeps_status_derivation() -> None:
    ok = {"node-a": {"status": "success", "data": []}}
    assert (await _list_bans_for(200, ok)).status == "success"
    mixed = {"node-a": {"status": "success", "data": []}, "node-b": {"status": "error"}}
    assert (await _list_bans_for(200, mixed)).status == "partial"
    assert (await _list_bans_for(200, {"node-b": {"status": "error"}})).status == "error"


@pytest.mark.asyncio
async def test_list_instances_accepts_instances_key() -> None:
    payload = {"status": "success", "instances": [{"hostname": "edge"}]}

    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://testserver"
    ) as async_client:
        client = BunkerWebClient(_make_settings(), client=async_client)
        result = await client.list_instances()
        assert isinstance(result, InstancesResponse)
        assert result.data == payload["instances"]
        await client.close()


@pytest.mark.asyncio
async def test_ban_accepts_bad_gateway() -> None:
    payload = BansResponse(status="success", data={"node": {"status": "success"}})

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/bans"
        return httpx.Response(502, json=payload.model_dump(mode="json"))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://testserver"
    ) as async_client:
        client = BunkerWebClient(_make_settings(), client=async_client)
        result = await client.ban([BAN_PAYLOAD])
        assert isinstance(result, BansResponse)
        assert result.status == "success"
        assert result.data == payload.data
        await client.close()


@pytest.mark.asyncio
async def test_unban_accepts_bad_gateway() -> None:
    payload = BansResponse(status="partial", data={"node": {"status": "success"}})

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/bans"
        return httpx.Response(502, json=payload.model_dump(mode="json"))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://testserver"
    ) as async_client:
        client = BunkerWebClient(_make_settings(), client=async_client)
        result = await client.unban([UNBAN_PAYLOAD])
        assert isinstance(result, BansResponse)
        assert result.status == "partial"
        assert result.data == payload.data
        await client.close()


class DummyResponse:
    def __init__(
        self,
        data: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> None:
        self._data = data
        self.headers = headers or {}
        self.content = content or b""

    def json(self) -> dict[str, Any]:
        return self._data


@pytest.mark.asyncio
async def test_authenticate_builds_basic_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BunkerWebClient(_make_settings())
    mock = AsyncMock(return_value=DummyResponse({"token": "biscuit"}))
    monkeypatch.setattr(client, "_request", mock)

    result = await client.authenticate(username="alice", password="secret")

    assert isinstance(result, AuthResponse)
    assert result.token == "biscuit"
    mock.assert_awaited_once()
    await_call = mock.await_args_list[0]
    assert await_call.kwargs["json"] == {"username": "alice", "password": "secret"}
    headers = await_call.kwargs["headers"]
    assert "Authorization" in headers and headers["Authorization"].startswith("Basic ")
    await client.close()


@pytest.mark.asyncio
async def test_upload_configs_forms_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BunkerWebClient(_make_settings())
    mock = AsyncMock(return_value=DummyResponse({"status": "success"}))
    monkeypatch.setattr(client, "_request", mock)

    files = [("config.conf", b"content")]
    result = await client.upload_configs(
        files=files,
        config_type="http",
        service="svc",
        is_draft=True,
    )

    assert isinstance(result, ConfigsResponse)
    mock.assert_awaited_once_with(
        "POST",
        "/configs/upload",
        files=[("files", ("config.conf", b"content"))],
        data={"type": "http", "is_draft": "true", "service": "svc"},
    )
    await client.close()


@pytest.mark.asyncio
async def test_update_config_upload_accepts_rename(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BunkerWebClient(_make_settings())
    mock = AsyncMock(return_value=DummyResponse({"status": "success"}))
    monkeypatch.setattr(client, "_request", mock)

    key = ConfigKey(service=None, type="http", name="snippet")
    result = await client.update_config_upload(
        key,
        file_name="config.conf",
        content=b"content",
        new_service="svc",
        new_type="http",
        new_name="renamed",
        new_is_draft=True,
    )

    assert isinstance(result, ConfigResponse)
    mock.assert_awaited_once_with(
        "PATCH",
        "/configs/global/http/snippet/upload",
        files={"file": ("config.conf", b"content")},
        data={
            "new_service": "svc",
            "new_type": "http",
            "new_name": "renamed",
            "new_is_draft": "true",
        },
    )
    await client.close()


@pytest.mark.parametrize(
    ("model", "payload", "expected"),
    [
        (
            GlobalConfigResponse,
            {"status": "success", "settings": {"MULTISITE": "yes"}},
            {"MULTISITE": "yes"},
        ),
        (
            PluginsResponse,
            {"status": "success", "plugins": [{"id": "example"}]},
            [{"id": "example"}],
        ),
        (
            CacheResponse,
            {"status": "success", "cache": [{"file_name": "jobs.json"}]},
            [{"file_name": "jobs.json"}],
        ),
    ],
)
def test_oss_collection_response_shapes(
    model: type[ApiResponse],
    payload: dict[str, Any],
    expected: Any,
) -> None:
    response = model.model_validate(payload)

    assert response.data == expected


def test_api_response_preserves_endpoint_metadata() -> None:
    response = ApiResponse.model_validate(
        {
            "status": "partial",
            "created": ["global/http/example"],
            "errors": [{"file": "bad.conf", "error": "invalid"}],
        }
    )

    assert response.model_dump(exclude_none=True)["created"] == ["global/http/example"]


@pytest.mark.asyncio
async def test_upload_plugins_sends_archives(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BunkerWebClient(_make_settings())
    mock = AsyncMock(return_value=DummyResponse({"status": "success"}))
    monkeypatch.setattr(client, "_request", mock)

    files = [("plugin.zip", b"binary")]
    result = await client.upload_plugins(files=files, method="ui")

    assert isinstance(result, PluginsResponse)
    mock.assert_awaited_once_with(
        "POST",
        "/plugins/upload",
        files=[("files", ("plugin.zip", b"binary"))],
        data={"method": "ui"},
    )
    await client.close()


@pytest.mark.asyncio
async def test_fetch_cache_file_json(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BunkerWebClient(_make_settings())
    mock = AsyncMock(
        return_value=DummyResponse(
            {"status": "success"},
            headers={"content-type": "application/json"},
        )
    )
    monkeypatch.setattr(client, "_request", mock)

    result = await client.fetch_cache_file(
        service="svc",
        plugin_id="plug",
        job_name="job",
        file_name="file",
        download=False,
    )

    assert result == {"status": "success"}
    mock.assert_awaited_once_with(
        "GET",
        "/cache/svc/plug/job/file",
        params={"download": "false"},
    )
    await client.close()


@pytest.mark.asyncio
async def test_fetch_cache_file_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BunkerWebClient(_make_settings())
    mock = AsyncMock(
        return_value=DummyResponse(
            {},
            headers={"content-type": "application/octet-stream"},
            content=b"data",
        )
    )
    monkeypatch.setattr(client, "_request", mock)

    result = await client.fetch_cache_file(
        service="svc",
        plugin_id="plug",
        job_name="job",
        file_name="file",
        download=True,
    )

    assert result["filename"] == "file"
    assert result["content_type"] == "application/octet-stream"
    assert result["data_base64"] == "ZGF0YQ=="
    await client.close()


@pytest.mark.asyncio
async def test_request_converts_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BunkerWebClient(_make_settings())

    request = httpx.Request("GET", "http://testserver/error")
    response = httpx.Response(400, json={"message": "bad"}, request=request)

    async def fake_request(*_: Any, **__: Any) -> httpx.Response:
        return response

    monkeypatch.setattr(client.client, "request", AsyncMock(side_effect=fake_request))

    with pytest.raises(BunkerWebError) as exc:
        await client._request("GET", "/error")

    assert "bad" in str(exc.value)
    await client.close()


@pytest.mark.asyncio
async def test_request_propagates_server_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BunkerWebClient(_make_settings())

    request = httpx.Request("GET", "http://testserver/error")
    response = httpx.Response(502, json={"message": "fail"}, request=request)

    async def fake_request(*_: Any, **__: Any) -> httpx.Response:
        return response

    monkeypatch.setattr(client.client, "request", AsyncMock(side_effect=fake_request))

    with pytest.raises(BunkerWebError, match="^BunkerWeb answered 502: fail$") as caught:
        await client._request("GET", "/error")
    assert caught.value.status == 502
    assert isinstance(caught.value.__cause__, httpx.HTTPStatusError)

    await client.close()


def test_extract_error_message_variants() -> None:
    client = BunkerWebClient(_make_settings())

    request = httpx.Request("GET", "http://testserver/error")
    dict_response = httpx.Response(400, json={"message": "bad"}, request=request)
    list_response = httpx.Response(400, json=["oops"], request=request)
    text_response = httpx.Response(400, content=b"plain", request=request)

    assert client._extract_error_message(dict_response) == "bad"
    assert client._extract_error_message(list_response) == "['oops']"
    assert client._extract_error_message(text_response) == "plain"


ROUTE_ALIASES = [
    ("bunkernet", "job", "%69nstance.id"),
    ("misc/../letsencrypt", "job", "credentials.ini"),
    ("misc", "x/../../letsencrypt/job", "credentials.ini"),
    ("misc", "job", "x/../../../letsencrypt/job/credentials.ini"),
    ("other", "job", "client%2ekey"),
    ("misc", "job", ".."),
    ("misc", "job", "a\\b"),
    ("misc", "job", "a\nb"),
]


def _recording_client(
    requests: list[httpx.Request],
) -> tuple[BunkerWebClient, httpx.AsyncClient]:
    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": "success"})

    async_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://testserver"
    )
    return BunkerWebClient(_make_settings(), client=async_client), async_client


@pytest.mark.asyncio
@pytest.mark.parametrize(("plugin_id", "job_name", "file_name"), ROUTE_ALIASES)
async def test_path_segment_rejects_route_aliases(
    plugin_id: str, job_name: str, file_name: str
) -> None:
    requests: list[httpx.Request] = []
    client, async_client = _recording_client(requests)
    async with async_client:
        with pytest.raises(ToolValidationError, match="Invalid .*: path separators"):
            await client.fetch_cache_file(
                service="global", plugin_id=plugin_id, job_name=job_name, file_name=file_name
            )
        await client.close()
    assert requests == []


@pytest.mark.asyncio
async def test_path_segment_encodes_once() -> None:
    requests: list[httpx.Request] = []
    client, async_client = _recording_client(requests)
    async with async_client:
        await client.get_instance("bw-1:5000")
        await client.fetch_cache_file(
            service="global", plugin_id="misc", job_name="job", file_name="ip list.txt"
        )
        await client.get_service("exämple.com")
        await client.close()
    assert [r.url.raw_path.decode().split("?")[0] for r in requests] == [
        "/instances/bw-1%3A5000",
        "/cache/global/misc/job/ip%20list.txt",
        "/services/ex%C3%A4mple.com",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "kwargs"),
    [
        ("delete_service", {"service": ".."}),
        ("delete_plugin", {"plugin_id": ".."}),
        ("stop_instance", {"hostname": "."}),
        (
            "fetch_cache_file",
            {"service": "global", "plugin_id": "misc", "job_name": "job", "file_name": ".."},
        ),
    ],
)
async def test_path_segment_rejects_dot_segments_everywhere(
    method: str, kwargs: dict[str, str]
) -> None:
    requests: list[httpx.Request] = []
    client, async_client = _recording_client(requests)
    async with async_client:
        with pytest.raises(ToolValidationError):
            await getattr(client, method)(**kwargs)
        await client.close()
    assert requests == []
