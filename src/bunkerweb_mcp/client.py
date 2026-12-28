"""Async client for the BunkerWeb control-plane API."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from collections.abc import Iterable
from functools import partial
from http import HTTPStatus
from typing import Any, TypeVar
from urllib.parse import quote

import httpx
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential

from . import __version__
from .config import Settings, get_settings
from .exceptions import BunkerWebError, ToolValidationError
from .metrics import api_duration_seconds, api_errors_total, api_requests_total
from .schemas.bans import BanRequestModel, BansResponse, UnbanRequestModel
from .schemas.cache import CacheFilesDeleteRequest, CacheResponse
from .schemas.common import ApiResponse, JsonDict
from .schemas.configs import (
    ConfigCreateRequest,
    ConfigKey,
    ConfigResponse,
    ConfigsDeleteRequest,
    ConfigsResponse,
    ConfigUpdateRequest,
)
from .schemas.core import AuthResponse, PingResponse
from .schemas.global_config import GlobalConfigResponse, GlobalConfigUpdate
from .schemas.instances import (
    InstanceCreateRequest,
    InstancesDeleteRequest,
    InstancesResponse,
    InstanceUpdateRequest,
)
from .schemas.jobs import JobsResponse, RunJobsRequest
from .schemas.plugins import PluginsResponse
from .schemas.services import (
    ServiceCreateRequest,
    ServiceResponse,
    ServicesResponse,
    ServiceUpdateRequest,
)

LOGGER = logging.getLogger(__name__)
T = TypeVar("T", bound=ApiResponse)
R = TypeVar("R")


# The request never left, so sending it again cannot repeat a change.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_NO_ANSWER = "BunkerWeb's API could not be reached or did not answer in time."
_MAX_DETAIL = 1000


def _is_retryable(exc: BaseException, *, repeatable: bool) -> bool:
    """Retry anything transient if the request may be repeated, else only if it was not sent."""
    if isinstance(exc, _NOT_SENT):
        return True
    if not repeatable:
        return False
    if isinstance(exc, httpx.HTTPStatusError):
        response = getattr(exc, "response", None)
        if response is None:
            return False
        return bool(response.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR)
    return isinstance(exc, httpx.RequestError)


_BANS_502_MESSAGE = {
    "partial": "BunkerWeb answered 502: the ban list is incomplete.",
    "error": "BunkerWeb answered 502: no instance returned its bans.",
}


def _bans_502_message(status: str | None, detail: str | None) -> str:
    """Word a 502 on ``GET /bans``, keeping BunkerWeb's own detail when there is one."""
    base = _BANS_502_MESSAGE.get(status or "", _BANS_502_MESSAGE["error"])
    return f"{base} ({detail})" if detail else base


def _is_host_entry(value: Any) -> bool:
    """A per-instance entry carries its own string ``status`` (ApiCaller.send_to_apis)."""
    return isinstance(value, dict) and isinstance(value.get("status"), str)


# A ban row in BunkerWeb 1.6 (bw/lua/bunkerweb/banlease.lua).
_BAN_FIELDS = frozenset(
    {"ip", "reason", "service", "date", "country"}
    | {"ban_scope", "exp", "permanent", "kind", "reason_data"}
)


def _ban_rows(value: Any) -> list[dict[str, Any]]:
    """The ban rows of a list, filtered by name so that text put beside a ban does not pass."""
    if not isinstance(value, list):
        return []
    return [
        {key: field for key, field in row.items() if key in _BAN_FIELDS}
        for row in value
        if isinstance(row, dict) and "ip" in row
    ]


def _successes_and_errors(value: Any) -> dict[str, Any] | None:
    """The instance entries of a map: a successful one with its bans, any other as a bare error."""
    if not isinstance(value, dict):
        return None
    entries = {
        host: {"status": "success", "data": _ban_rows(entry.get("data"))}
        if entry["status"].lower() == "success"
        else {"status": "error"}
        for host, entry in value.items()
        if _is_host_entry(entry)
    }
    return entries or None


def _without_upstream_text(payload: Any) -> Any:
    """Cut a failed answer on the ban list down to statuses and the bans that came with it.

    An allow-list, so that a field not known here does not pass.
    """
    failed = {"status": "error"}
    if not isinstance(payload, dict):
        return failed
    if not _is_status_envelope(payload):
        return _successes_and_errors(payload) or failed
    data = payload.get("data")
    data = _ban_rows(data) if isinstance(data, list) else _successes_and_errors(data)
    if data is None:
        return failed
    # "success" beside a 5xx is not one: what is left is a part of the answer.
    partial = data and str(payload.get("status")).lower() in ("success", "partial")
    return {"status": "partial" if partial else "error", "data": data}


def _server_error_message(response: httpx.Response) -> str:
    """Word a 5xx: the status, then BunkerWeb's message or its per-instance results, bounded.

    A body that is not BunkerWeb's JSON, such as a proxy's error page, is left out.
    """
    message = f"BunkerWeb answered {response.status_code}"
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return f"{message}."
    hosts = [(host, entry) for host, entry in payload.items() if _is_host_entry(entry)]
    if hosts:
        # Failures first, so that the cut never hides one.
        hosts.sort(key=lambda item: item[1]["status"] == "success")
        results = "; ".join(
            f"{host}: {entry['status']}"
            + (
                f" ({str(entry['msg'])[:200]})"
                if entry["status"] != "success" and entry.get("msg")
                else ""
            )
            for host, entry in hosts
        )
        if len(results) > _MAX_DETAIL:
            results = f"{results[:_MAX_DETAIL]}..."
        return f"{message}. Results per instance: {results}. An instance not listed did not answer."
    detail = payload.get("message") or payload.get("msg")
    return f"{message}: {str(detail)[:_MAX_DETAIL]}" if detail else f"{message}."


def split_credentials(url: str) -> tuple[str, httpx.BasicAuth | None]:
    """Take ``user:password@`` out of a URL, which httpx would otherwise log and quote in errors.

    Returns:
        The URL without credentials, and the authentication httpx would have derived from them.
    """
    parsed = httpx.URL(url)
    if not parsed.userinfo:
        return url, None
    bare = str(parsed.copy_with(username=None, password=None)).rstrip("/")
    return bare, httpx.BasicAuth(parsed.username, parsed.password)


def _is_json(response: httpx.Response) -> bool:
    try:
        response.json()
    except ValueError:
        return False
    return True


def _is_status_envelope(payload: dict[str, Any]) -> bool:
    """Tell a status envelope from an instance map by the shape of its values.

    Instance hostnames are keys of the map, so ``status``, ``message`` or ``data`` can be a
    hostname. The envelope's ``status``/``message``/``msg`` are strings; a host's value is an
    object with its own status.
    """
    if any(isinstance(payload.get(key), str) for key in ("status", "message", "msg")):
        return True
    return "data" in payload and not _is_host_entry(payload["data"])


def _segment(value: str, field: str) -> str:
    """Validate and percent-encode one API path segment.

    Args:
        value: Caller-supplied segment.
        field: Parameter name shown in the error message.

    Returns:
        The segment, percent-encoded with no safe characters.

    Raises:
        ToolValidationError: If the segment is empty, ``.``/``..``, or contains a
            path separator, a percent sign or a control character.
    """
    if (
        value in ("", ".", "..")
        or any(c in "/\\%" for c in value)
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise ToolValidationError(
            f"Invalid {field}: path separators, percent signs, control characters "
            "and '.'/'..' are not allowed"
        )
    return quote(value, safe="")


def _cache_path(service: str, plugin_id: str, job_name: str, file_name: str) -> str:
    return (
        f"/cache/{_segment(service, 'service')}/{_segment(plugin_id, 'plugin_id')}"
        f"/{_segment(job_name, 'job_name')}/{_segment(file_name, 'file_name')}"
    )


def _config_path(key: ConfigKey) -> str:
    return (
        f"/configs/{_segment(key.service or 'global', 'service')}"
        f"/{_segment(key.type, 'type')}/{_segment(key.name, 'name')}"
    )


class BunkerWebClient:
    """Typed async wrapper around the BunkerWeb API."""

    def __init__(
        self, settings: Settings | None = None, *, client: httpx.AsyncClient | None = None
    ) -> None:
        self._settings = settings or get_settings()
        headers = {
            "Accept": "application/json",
            "User-Agent": f"mcp-bunkerweb/{__version__}",
        }
        # Use secure methods to get secret values
        api_token = self._settings.get_api_token()
        basic_password = self._settings.get_basic_password()

        if api_token:
            headers["Authorization"] = f"Bearer {api_token}"
        elif self._settings.bunkerweb_basic_username and basic_password:
            basic_token = base64.b64encode(
                f"{self._settings.bunkerweb_basic_username}:{basic_password}".encode()
            ).decode("ascii")
            headers["Authorization"] = f"Basic {basic_token}"

        base_url, url_auth = split_credentials(str(self._settings.bunkerweb_base_url).rstrip("/"))
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            auth=url_auth,
            headers=headers,
            timeout=self._settings.request_timeout_seconds,
            http2=True,
        )

    @property
    def client(self) -> httpx.AsyncClient:
        return self._client

    @property
    def base_url(self) -> str:
        return split_credentials(str(self._settings.bunkerweb_base_url).rstrip("/"))[0]

    async def get_openapi_version(self) -> str | None:
        """Discover the version when the deployment exposes its OpenAPI document."""
        try:
            response = await self._request("GET", "/openapi.json")
            version = response.json()["info"]["version"]
            return version if isinstance(version, str) else None
        except Exception:
            return None

    async def close(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        url: str,
        *,
        allowed_statuses: set[int] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        # POST /auth only hands out a token: sending it again changes nothing.
        repeatable = method == "GET" or url == "/auth"
        retrying = AsyncRetrying(
            reraise=True,
            stop=stop_after_attempt(self._settings.max_retries),
            wait=wait_exponential(
                multiplier=self._settings.retry_backoff_initial or 0.5,
                max=self._settings.retry_backoff_max or 5.0,
            ),
            retry=retry_if_exception(partial(_is_retryable, repeatable=repeatable)),
        )
        # The first path segment only: later ones hold service and host names.
        endpoint = "/" + url.lstrip("/").partition("/")[0]

        try:
            async for attempt in retrying:  # pragma: no cover - tenacity handles iteration
                with attempt:
                    response = await self._send(method, url, **kwargs)
                    if (
                        allowed_statuses
                        and response.status_code in allowed_statuses
                        and _is_json(response)
                    ):
                        return response
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as exc:
                        if response.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR:
                            raise
                        raise BunkerWebError(
                            message=self._extract_error_message(response),
                            status=response.status_code,
                        ) from exc
                    return response
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            LOGGER.warning("BunkerWeb API %s %s answered %d", method, endpoint, status)
            raise BunkerWebError(_server_error_message(exc.response), status=status) from exc
        except httpx.RequestError as exc:
            LOGGER.warning("BunkerWeb API %s %s failed: %s", method, endpoint, type(exc).__name__)
            raise BunkerWebError(_NO_ANSWER, unanswered=not isinstance(exc, _NOT_SENT)) from exc

        raise RuntimeError("Retry loop exhausted")

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Send one attempt and record it, before any status handling."""
        # The first path segment only: later ones hold service and host names.
        endpoint = "/" + url.lstrip("/").partition("/")[0]
        start = time.monotonic()
        status = error_type = None
        try:
            response = await self._client.request(method, url, **kwargs)
            status = str(response.status_code)
            if response.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR:
                error_type = "http_5xx"
            return response
        except httpx.RequestError as exc:
            status = "error"
            error_type = "timeout" if isinstance(exc, httpx.TimeoutException) else "connection"
            raise
        except asyncio.CancelledError:
            # Not an API error: the cause can be a client that left.
            status = "cancelled"
            raise
        finally:
            # No status: not sent or not a transport failure, so there is no outcome to record.
            if status is not None:
                api_requests_total.labels(endpoint=endpoint, method=method, status=status).inc()
                api_duration_seconds.labels(endpoint=endpoint, method=method).observe(
                    time.monotonic() - start
                )
            if error_type is not None:
                api_errors_total.labels(endpoint=endpoint, error_type=error_type).inc()

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        response_model: type[R],
        allowed_statuses: set[int] | None = None,
        **kwargs: Any,
    ) -> R:
        response = await self._request(method, url, allowed_statuses=allowed_statuses, **kwargs)
        payload: JsonDict = response.json()
        return response_model.model_validate(payload)  # type: ignore[no-any-return, attr-defined]

    async def authenticate(
        self,
        *,
        username: str | None = None,
        password: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> AuthResponse:
        headers: dict[str, str] = {}
        body: dict[str, Any] = payload.copy() if payload else {}
        if username is not None:
            body.setdefault("username", username)
        if password is not None:
            body.setdefault("password", password)
        if username and password:
            token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        kwargs: dict[str, Any] = {}
        if body:
            kwargs["json"] = body
        if headers:
            kwargs["headers"] = {**self._client.headers, **headers}
        response = await self._request("POST", "/auth", **kwargs)
        return AuthResponse.model_validate(response.json())

    async def ping(self) -> PingResponse:
        return await self._request_json("GET", "/ping", response_model=PingResponse)

    async def list_instances(self) -> InstancesResponse:
        return await self._request_json("GET", "/instances", response_model=InstancesResponse)

    async def ping_instances(self) -> ApiResponse:
        return await self._request_json("GET", "/instances/ping", response_model=ApiResponse)

    async def stop_instances(self) -> ApiResponse:
        return await self._request_json("POST", "/instances/stop", response_model=ApiResponse)

    async def get_instance(self, hostname: str) -> InstancesResponse:
        return await self._request_json(
            "GET", f"/instances/{_segment(hostname, 'hostname')}", response_model=InstancesResponse
        )

    async def ping_instance(self, hostname: str) -> ApiResponse:
        return await self._request_json(
            "GET", f"/instances/{_segment(hostname, 'hostname')}/ping", response_model=ApiResponse
        )

    async def stop_instance(self, hostname: str) -> ApiResponse:
        return await self._request_json(
            "POST", f"/instances/{_segment(hostname, 'hostname')}/stop", response_model=ApiResponse
        )

    async def create_instance(self, payload: InstanceCreateRequest) -> InstancesResponse:
        return await self._request_json(
            "POST",
            "/instances",
            json=payload.model_dump(exclude_none=True),
            response_model=InstancesResponse,
        )

    async def update_instance(
        self, hostname: str, payload: InstanceUpdateRequest
    ) -> InstancesResponse:
        return await self._request_json(
            "PATCH",
            f"/instances/{_segment(hostname, 'hostname')}",
            json=payload.model_dump(exclude_none=True),
            response_model=InstancesResponse,
        )

    async def delete_instances(self, payload: InstancesDeleteRequest) -> InstancesResponse:
        return await self._request_json(
            "DELETE",
            "/instances",
            json=payload.model_dump(exclude_none=True),
            response_model=InstancesResponse,
        )

    async def reload_instances(self, *, test: bool = True) -> ApiResponse:
        return await self._request_json(
            "POST",
            "/instances/reload",
            params={"test": str(test).lower()},
            response_model=ApiResponse,
        )

    async def reload_instance(self, hostname: str, *, test: bool = True) -> ApiResponse:
        return await self._request_json(
            "POST",
            f"/instances/{_segment(hostname, 'hostname')}/reload",
            params={"test": str(test).lower()},
            response_model=ApiResponse,
        )

    async def list_bans(self) -> BansResponse:
        response = await self._request(
            "GET",
            "/bans",
            allowed_statuses={HTTPStatus.BAD_GATEWAY},
        )
        payload = response.json()
        # A 502 means BunkerWeb could not reach every instance (ApiCaller.send_to_apis); the
        # body only holds the instances that answered, so it can never read as plain success.
        upstream_failed = response.status_code == HTTPStatus.BAD_GATEWAY
        if upstream_failed and self._settings.redact_secrets:
            payload = _without_upstream_text(payload)
        if isinstance(payload, dict) and _is_status_envelope(payload):
            wrapped = BansResponse.model_validate(payload)
            if upstream_failed and (wrapped.status or "").lower() in {"", "success"}:
                wrapped.status = "partial" if wrapped.data else "error"
            if upstream_failed:
                detail = wrapped.message or (wrapped.model_extra or {}).get("msg")
                wrapped.message = _bans_502_message(wrapped.status, detail and str(detail))
            return wrapped

        overall_status = "success"
        messages: list[str] = []
        failures: list[str] = []
        node_statuses: list[str] = []
        if isinstance(payload, dict):
            for host, details in payload.items():
                if isinstance(details, dict):
                    status_value = details.get("status")
                    if isinstance(status_value, str):
                        node_statuses.append(status_value.lower())
                    msg = details.get("msg") or details.get("message")
                    if msg:
                        messages.append(str(msg))
                    if isinstance(status_value, str) and status_value.lower() != "success":
                        failures.append(f"{host}: {status_value}" + (f" ({msg})" if msg else ""))
        if node_statuses:
            if all(status == "success" for status in node_statuses):
                overall_status = "success"
            elif any(status == "success" for status in node_statuses):
                overall_status = "partial"
            else:
                overall_status = "error"
        if upstream_failed:
            overall_status = "partial" if "success" in node_statuses else "error"
            message: str | None = _bans_502_message(overall_status, "; ".join(failures))
        else:
            message = "; ".join(filter(None, messages)) or None
        return BansResponse(status=overall_status, message=message, data=payload)

    async def ban(self, bans: Iterable[BanRequestModel]) -> BansResponse:
        payload = [item.model_dump(exclude_none=True, mode="json") for item in bans]
        body: Any
        if not payload:
            raise BunkerWebError("Ban payload must not be empty")
        body = payload if len(payload) > 1 else payload[0]
        # Masked, a 502 here holds nothing to keep, so it fails like any other write (unban too).
        return await self._request_json(
            "POST",
            "/bans",
            json=body,
            response_model=BansResponse,
            allowed_statuses=None if self._settings.redact_secrets else {HTTPStatus.BAD_GATEWAY},
        )

    async def unban(self, bans: Iterable[UnbanRequestModel]) -> BansResponse:
        payload = [item.model_dump(exclude_none=True, mode="json") for item in bans]
        if not payload:
            raise BunkerWebError("Unban payload must not be empty")
        body = payload if len(payload) > 1 else payload[0]
        return await self._request_json(
            "DELETE",
            "/bans",
            json=body,
            response_model=BansResponse,
            allowed_statuses=None if self._settings.redact_secrets else {HTTPStatus.BAD_GATEWAY},
        )

    async def list_services(self, *, with_drafts: bool = True) -> ServicesResponse:
        return await self._request_json(
            "GET",
            "/services",
            params={"with_drafts": str(with_drafts).lower()},
            response_model=ServicesResponse,
        )

    async def get_service(
        self,
        service: str,
        *,
        full: bool = False,
        methods: bool = True,
        with_drafts: bool = True,
    ) -> ServiceResponse:
        return await self._request_json(
            "GET",
            f"/services/{_segment(service, 'service')}",
            params={
                "full": str(full).lower(),
                "methods": str(methods).lower(),
                "with_drafts": str(with_drafts).lower(),
            },
            response_model=ServiceResponse,
        )

    async def create_service(self, payload: ServiceCreateRequest) -> ServiceResponse:
        return await self._request_json(
            "POST",
            "/services",
            json=payload.model_dump(exclude_none=True),
            response_model=ServiceResponse,
        )

    async def update_service(self, service: str, payload: ServiceUpdateRequest) -> ServiceResponse:
        return await self._request_json(
            "PATCH",
            f"/services/{_segment(service, 'service')}",
            json=payload.model_dump(exclude_none=True),
            response_model=ServiceResponse,
        )

    async def delete_service(self, service: str) -> ApiResponse:
        return await self._request_json(
            "DELETE",
            f"/services/{_segment(service, 'service')}",
            response_model=ApiResponse,
        )

    async def read_global_config(
        self, *, full: bool = False, methods: bool = False
    ) -> GlobalConfigResponse:
        params = {
            "full": str(full).lower(),
            "methods": str(methods).lower(),
        }
        try:
            return await self._request_json(
                "GET",
                "/global_settings",
                params=params,
                response_model=GlobalConfigResponse,
            )
        except BunkerWebError as exc:
            if exc.status != HTTPStatus.NOT_FOUND:
                raise
            return await self._request_json(
                "GET",
                "/global_config",
                params=params,
                response_model=GlobalConfigResponse,
            )

    async def update_global_config(self, payload: dict[str, Any]) -> GlobalConfigResponse:
        validated = GlobalConfigUpdate.model_validate(payload)
        return await self._request_json(
            "PATCH",
            "/global_settings",
            json=validated.model_dump(),
            response_model=GlobalConfigResponse,
        )

    async def list_configs(
        self,
        *,
        service: str | None = None,
        config_type: str | None = None,
        with_drafts: bool = True,
        with_data: bool = False,
    ) -> ConfigsResponse:
        params: dict[str, Any] = {
            "with_drafts": str(with_drafts).lower(),
            "with_data": str(with_data).lower(),
        }
        if service is not None:
            params["service"] = service
        if config_type is not None:
            params["type"] = config_type
        return await self._request_json(
            "GET",
            "/configs",
            params=params,
            response_model=ConfigsResponse,
        )

    async def create_config(self, payload: ConfigCreateRequest) -> ConfigResponse:
        return await self._request_json(
            "POST",
            "/configs",
            json=payload.model_dump(exclude_none=True),
            response_model=ConfigResponse,
        )

    async def delete_configs(self, payload: ConfigsDeleteRequest) -> ApiResponse:
        return await self._request_json(
            "DELETE",
            "/configs",
            json=payload.model_dump(exclude_none=True, by_alias=True),
            response_model=ApiResponse,
        )

    async def get_config(
        self,
        key: ConfigKey,
        *,
        with_data: bool = True,
    ) -> ConfigResponse:
        params = {"with_data": str(with_data).lower()}
        return await self._request_json(
            "GET",
            _config_path(key),
            params=params,
            response_model=ConfigResponse,
        )

    async def update_config(self, key: ConfigKey, payload: ConfigUpdateRequest) -> ConfigResponse:
        return await self._request_json(
            "PATCH",
            _config_path(key),
            json=payload.model_dump(exclude_none=True),
            response_model=ConfigResponse,
        )

    async def upload_configs(
        self,
        *,
        files: list[tuple[str, bytes]],
        config_type: str,
        service: str | None = None,
        is_draft: bool = False,
    ) -> ConfigsResponse:
        form_files = [("files", (filename, content)) for filename, content in files]
        data = {"type": config_type, "is_draft": str(is_draft).lower()}
        if service is not None:
            data["service"] = service
        response = await self._request(
            "POST",
            "/configs/upload",
            files=form_files,
            data=data,
        )
        return ConfigsResponse.model_validate(response.json())

    async def update_config_upload(
        self,
        key: ConfigKey,
        *,
        file_name: str,
        content: bytes,
        new_service: str | None = None,
        new_type: str | None = None,
        new_name: str | None = None,
        new_is_draft: bool | None = None,
    ) -> ConfigResponse:
        data: dict[str, Any] = {}
        if new_service is not None:
            data["new_service"] = new_service
        if new_type is not None:
            data["new_type"] = new_type
        if new_name is not None:
            data["new_name"] = new_name
        if new_is_draft is not None:
            data["new_is_draft"] = str(new_is_draft).lower()
        response = await self._request(
            "PATCH",
            f"{_config_path(key)}/upload",
            files={"file": (file_name, content)},
            data=data,
        )
        return ConfigResponse.model_validate(response.json())

    async def list_plugins(
        self, *, plugin_type: str = "all", with_data: bool = False
    ) -> PluginsResponse:
        params = {"type": plugin_type, "with_data": str(with_data).lower()}
        return await self._request_json(
            "GET",
            "/plugins",
            params=params,
            response_model=PluginsResponse,
        )

    async def upload_plugins(
        self,
        *,
        files: list[tuple[str, bytes]],
        method: str = "ui",
    ) -> PluginsResponse:
        form_files = [("files", (filename, content)) for filename, content in files]
        data = {"method": method}
        response = await self._request(
            "POST",
            "/plugins/upload",
            files=form_files,
            data=data,
        )
        return PluginsResponse.model_validate(response.json())

    async def delete_plugin(self, plugin_id: str) -> ApiResponse:
        return await self._request_json(
            "DELETE",
            f"/plugins/{_segment(plugin_id, 'plugin_id')}",
            response_model=ApiResponse,
        )

    async def list_cache(
        self,
        *,
        service: str | None = None,
        plugin: str | None = None,
        job_name: str | None = None,
        with_data: bool = False,
    ) -> CacheResponse:
        params: dict[str, Any] = {"with_data": str(with_data).lower()}
        if service is not None:
            params["service"] = service
        if plugin is not None:
            params["plugin"] = plugin
        if job_name is not None:
            params["job_name"] = job_name
        return await self._request_json(
            "GET",
            "/cache",
            params=params,
            response_model=CacheResponse,
        )

    async def delete_cache_files(self, payload: CacheFilesDeleteRequest) -> ApiResponse:
        return await self._request_json(
            "DELETE",
            "/cache",
            json=payload.model_dump(exclude_none=True, by_alias=True),
            response_model=ApiResponse,
        )

    async def fetch_cache_file(
        self,
        *,
        service: str,
        plugin_id: str,
        job_name: str,
        file_name: str,
        download: bool = False,
    ) -> dict[str, Any]:
        params = {"download": str(download).lower()}
        response = await self._request(
            "GET",
            _cache_path(service, plugin_id, job_name, file_name),
            params=params,
        )
        content_type = response.headers.get("content-type", "")
        if content_type.startswith("application/json"):
            return response.json()  # type: ignore[no-any-return]
        return {
            "filename": file_name,
            "content_type": content_type,
            "data_base64": base64.b64encode(response.content).decode("ascii"),
        }

    async def list_jobs(self) -> JobsResponse:
        return await self._request_json("GET", "/jobs", response_model=JobsResponse)

    async def run_jobs(self, payload: RunJobsRequest) -> ApiResponse:
        return await self._request_json(
            "POST",
            "/jobs/run",
            json=payload.model_dump(exclude_none=True),
            response_model=ApiResponse,
        )

    def _extract_error_message(self, response: httpx.Response) -> str:
        try:
            payload = response.json()
        except ValueError:
            return response.text
        if isinstance(payload, dict):
            return str(payload.get("message") or payload)
        return str(payload)

    async def __aenter__(self) -> BunkerWebClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()
