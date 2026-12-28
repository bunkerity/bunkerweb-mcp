"""Application configuration powered by Pydantic settings."""

import re
from functools import lru_cache
from pathlib import Path
from typing import cast

from pydantic import (
    AnyHttpUrl,
    Field,
    PositiveInt,
    SecretStr,
    ValidationInfo,
    field_validator,
)
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Runtime settings resolved from environment variables or `.env`."""

    bunkerweb_base_url: AnyHttpUrl = Field(
        default=cast(AnyHttpUrl, "http://localhost:8888"),
        description="Base URL for the BunkerWeb control-plane API.",
        alias="BUNKERWEB_BASE_URL",
    )
    bunkerweb_api_token: SecretStr | None = Field(
        default=None,
        description="Static API token used for Authorization bearer header (masked in logs).",
        alias="BUNKERWEB_API_TOKEN",
    )
    bunkerweb_basic_username: str | None = Field(
        default=None,
        description="Username for HTTP Basic authentication.",
        alias="BUNKERWEB_BASIC_USERNAME",
    )
    bunkerweb_basic_password: SecretStr | None = Field(
        default=None,
        description="Password for HTTP Basic authentication (masked in logs).",
        alias="BUNKERWEB_BASIC_PASSWORD",
    )
    request_timeout_seconds: float = Field(
        default=30.0,
        ge=1.0,
        description="HTTP request timeout in seconds.",
        alias="BUNKERWEB_REQUEST_TIMEOUT_SECONDS",
    )
    max_retries: PositiveInt = Field(
        default=3,
        description=(
            "Attempts per request on transient errors, the first included. A write is sent "
            "again only if it never reached BunkerWeb."
        ),
        alias="BUNKERWEB_MAX_RETRIES",
    )
    retry_backoff_initial: float = Field(
        default=0.5,
        ge=0.0,
        description="Initial backoff delay in seconds.",
        alias="BUNKERWEB_RETRY_BACKOFF_INITIAL",
    )
    retry_backoff_max: float = Field(
        default=5.0,
        ge=0.0,
        description="Maximum backoff delay in seconds.",
        alias="BUNKERWEB_RETRY_BACKOFF_MAX",
    )
    websocket_token: SecretStr | None = Field(
        default=None,
        description="Shared secret for /mcp, /rpc and /ws; HTTP refuses to start without it "
        "unless MCP_READ_ONLY or MCP_ALLOW_UNAUTHENTICATED is true (masked in logs).",
        alias="BUNKERWEB_WEBSOCKET_TOKEN",
    )
    read_token: SecretStr | None = Field(
        default=None,
        description="Second shared secret for /mcp, /rpc and /ws whose holder can only read; "
        "must differ from BUNKERWEB_WEBSOCKET_TOKEN (masked in logs).",
        alias="MCP_READ_TOKEN",
    )
    oidc_issuer: str | None = Field(
        default=None,
        description="Issuer URL of the OpenID Connect provider. Setting it turns OIDC sign-in "
        "on; MCP_OIDC_AUDIENCE and MCP_PUBLIC_URL are then required.",
        alias="MCP_OIDC_ISSUER",
    )
    oidc_audience: str | None = Field(
        default=None,
        description="Accepted 'aud' values of an access token, comma-separated.",
        alias="MCP_OIDC_AUDIENCE",
    )
    public_url: str | None = Field(
        default=None,
        description="Public URL of the MCP endpoint, for example https://mcp.example.com/mcp.",
        alias="MCP_PUBLIC_URL",
    )
    oidc_claim: str = Field(
        default="scope",
        description="Claim of the access token that carries the permission.",
        alias="MCP_OIDC_CLAIM",
    )
    oidc_read_values: str = Field(
        default="bunkerweb:read",
        description="Comma-separated claim values that allow reading.",
        alias="MCP_OIDC_READ_VALUES",
    )
    oidc_write_values: str = Field(
        default="bunkerweb:write",
        description="Comma-separated claim values that allow writing, and so reading.",
        alias="MCP_OIDC_WRITE_VALUES",
    )
    oidc_scopes: str | None = Field(
        default=None,
        description="Scopes clients are told to request. Defaults to the read and write values "
        "when MCP_OIDC_CLAIM is 'scope'; required otherwise.",
        alias="MCP_OIDC_SCOPES",
    )
    allow_unauthenticated: bool = Field(
        default=False,
        description="Let the HTTP server start with writes enabled and no token. "
        "Anyone who reaches the port can then change BunkerWeb.",
        alias="MCP_ALLOW_UNAUTHENTICATED",
    )
    confirm_destructive: bool = Field(
        default=False,
        description="Ask the person before a destructive tool runs, on clients that can answer "
        "(protocol 2026-07-28 with form elicitation). Prevents mistakes; not a security control.",
        alias="MCP_CONFIRM_DESTRUCTIVE",
    )
    state_key: SecretStr | None = Field(
        default=None,
        description="Key that seals a confirmation question, at least 32 bytes; random per "
        "process when unset. Required with WORKERS above 1 (masked in logs).",
        alias="MCP_STATE_KEY",
    )
    log_level: str = Field(
        default="INFO",
        description="Application log level.",
        alias="BUNKERWEB_LOG_LEVEL",
    )
    bunkerweb_logs_path: Path | None = Field(
        default=None,
        description="Optional read-only BunkerWeb runtime log directory.",
        alias="BUNKERWEB_LOGS_PATH",
    )
    prompt_catalog_path: Path | None = Field(
        default=None,
        description="Optional filesystem path to the tool prompt catalog (JSON).",
        alias="BUNKERWEB_PROMPT_CATALOG",
    )
    redact_secrets: bool = Field(
        default=False,
        description="Mask BunkerWeb secrets in tool outputs and refuse writes to sensitive settings.",
        alias="BUNKERWEB_REDACT_SECRETS",
    )
    redact_pattern: str | None = Field(
        default=None,
        description="Optional regular expression overriding the sensitive setting name pattern.",
        alias="BUNKERWEB_REDACT_PATTERN",
    )

    # Search Service Settings
    search_mode: str = Field(
        default="remote",
        description="Search mode: 'remote' to use search API, 'disabled' to disable search.",
        alias="SEARCH_MODE",
    )
    search_api_url: str = Field(
        default="http://localhost:8000",
        description="URL of the remote search service API.",
        alias="SEARCH_API_URL",
    )
    search_timeout: float = Field(
        default=10.0,
        ge=1.0,
        description="Search API request timeout in seconds.",
        alias="SEARCH_TIMEOUT",
    )

    # MCP Transport Security Settings
    mcp_enable_dns_rebinding_protection: bool = Field(
        default=True,
        description="Enable DNS rebinding protection for MCP endpoints (recommended for production).",
        alias="MCP_ENABLE_DNS_REBINDING_PROTECTION",
    )
    mcp_allowed_hosts: str = Field(
        default="localhost,127.0.0.1",
        description="Comma-separated list of allowed Host header values for MCP endpoints. "
        "Include both hostname and hostname:port variants. Example: 'localhost,localhost:8080,apps,apps:8085'",
        alias="MCP_ALLOWED_HOSTS",
    )
    mcp_allowed_origins: str = Field(
        default="",
        description="Comma-separated list of allowed Origin header values for MCP endpoints (CORS).",
        alias="MCP_ALLOWED_ORIGINS",
    )

    skills_enabled: bool = Field(
        default=True,
        description="Serve the bundled BunkerWeb Agent Skills as skill:// resources.",
        alias="MCP_ENABLE_SKILLS",
    )
    skills_path: Path | None = Field(
        default=None,
        description="Folder of the operator's own skills, one sub-folder per skill, served next "
        "to the bundled ones, unredacted. Read once at startup.",
        alias="MCP_SKILLS_PATH",
    )
    read_only: bool = Field(
        default=False,
        description="Register only read-only tools; write tools are not available on any transport.",
        alias="MCP_READ_ONLY",
    )

    # Performance Settings (Sprint 2)
    rate_limit_enabled: bool = Field(
        default=False,
        description="Enable rate limiting on endpoints.",
        alias="RATE_LIMIT_ENABLED",
    )
    rate_limit_tools: str = Field(
        default="30/minute",
        description="Rate limit for /tools endpoint (format: '30/minute'). Only applies if RATE_LIMIT_ENABLED=true.",
        alias="RATE_LIMIT_TOOLS",
    )
    rate_limit_rpc: str = Field(
        default="100/minute",
        description="Rate limit for /rpc endpoint (format: '100/minute'). Only applies if RATE_LIMIT_ENABLED=true.",
        alias="RATE_LIMIT_RPC",
    )
    rate_limit_ws: str = Field(
        default="500/minute",
        description="Rate limit for /ws WebSocket endpoint (format: '500/minute'). Only applies if RATE_LIMIT_ENABLED=true.",
        alias="RATE_LIMIT_WS",
    )
    rate_limit_mcp: str = Field(
        default="120/minute",
        description="Rate limit for /mcp endpoint (format: '120/minute'). Only applies if RATE_LIMIT_ENABLED=true.",
        alias="RATE_LIMIT_MCP",
    )
    cache_enabled: bool = Field(
        default=True,
        description="Enable caching layer for read-only operations.",
        alias="CACHE_ENABLED",
    )

    model_config = {
        "env_file": ".env",
        "case_sensitive": False,
        "populate_by_name": True,
    }

    @field_validator("bunkerweb_logs_path", "skills_path", mode="before")
    @classmethod
    def empty_path_is_disabled(cls, value: object) -> object:
        """Keep an empty environment variable from resolving to the current directory."""
        return None if value == "" else value

    @field_validator(
        "oidc_issuer", "oidc_audience", "public_url", "oidc_scopes", "state_key", mode="before"
    )
    @classmethod
    def empty_is_unset(cls, value: object) -> object:
        """A Compose file passes an unset variable through as an empty one."""
        return None if value == "" else value

    @field_validator("websocket_token", "read_token", mode="before")
    @classmethod
    def strip_token(cls, value: object, info: ValidationInfo) -> object:
        """A token read from a file keeps its line end; one of only white space is refused.

        Reading that one as unset would start a read-only server that answers anyone. An empty
        value is unset: Compose files pass an unset variable that way.
        """
        if not isinstance(value, str):
            return value
        token = value.strip()
        if value and not token:
            name = cls.model_fields[str(info.field_name)].alias
            raise ValueError(
                f"{name} holds only white space. Set a token, or remove the variable if you do "
                "not use this token."
            )
        return token or None

    @field_validator("redact_pattern", mode="before")
    @classmethod
    def compile_redact_pattern(cls, value: object) -> object:
        """Treat an empty pattern as unset and reject invalid expressions at startup."""
        if value == "":
            return None
        if isinstance(value, str):
            try:
                re.compile(value)
            except re.error as exc:
                raise ValueError(f"BUNKERWEB_REDACT_PATTERN is not a valid regex: {exc}") from exc
        return value

    def get_api_token(self) -> str | None:
        """Get API token value securely.

        Returns:
            The API token string, or None if not configured.

        Note:
            Use this method cautiously and never log the returned value.
        """
        if self.bunkerweb_api_token is None:
            return None
        return self.bunkerweb_api_token.get_secret_value()

    def get_basic_password(self) -> str | None:
        """Get Basic auth password securely.

        Returns:
            The password string, or None if not configured.

        Note:
            Use this method cautiously and never log the returned value.
        """
        if self.bunkerweb_basic_password is None:
            return None
        return self.bunkerweb_basic_password.get_secret_value()

    def get_websocket_token(self) -> str | None:
        """Get WebSocket token securely.

        Returns:
            The WebSocket token string, or None if not configured.

        Note:
            Use this method cautiously and never log the returned value.
        """
        if self.websocket_token is None:
            return None
        return self.websocket_token.get_secret_value()

    def get_read_token(self) -> str | None:
        """Get the read-only token securely.

        Returns:
            The token string, or None if not configured.

        Note:
            Use this method cautiously and never log the returned value.
        """
        if self.read_token is None:
            return None
        return self.read_token.get_secret_value()

    def get_state_key(self) -> str | None:
        """Get the confirmation key securely.

        Returns:
            The key string, or None if not configured.

        Note:
            Use this method cautiously and never log the returned value.
        """
        if self.state_key is None:
            return None
        return self.state_key.get_secret_value()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached `Settings` instance."""

    return Settings()
