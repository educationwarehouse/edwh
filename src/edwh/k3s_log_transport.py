"""Scoped, read-only async Kubernetes Pod logs transport for the K3s backend."""

from __future__ import annotations

import asyncio
import inspect
import math
import re
import ssl
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlsplit

MAX_LOG_SOURCES = 16
CONNECT_TIMEOUT_SECONDS = 5.0
HEADER_TIMEOUT_SECONDS = 5.0
MAX_TAIL_LINES = 5000
_CEIL_THRESHOLD = 1_000_000_000.0

_DNS_LABEL = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")
_LABEL_VALUE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?$")
_SINCE_TIME = re.compile(
    r"^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})Z$",
    re.ASCII,
)


class K3sLogTransportConfigError(ValueError):
    """A transport configuration or caller argument was rejected before use."""


class K3sLogTransportError(RuntimeError):
    """A sanitized operational error from the pod logs transport."""

    def __init__(
        self,
        message: str,
        *,
        source: LogSource | None = None,
        status: int | None = None,
        opened: int = 0,
        completed: int = 0,
    ) -> None:
        super().__init__(message)
        self.source = source
        self.status = status
        self.opened = opened
        self.completed = completed


class K3sLogTimeoutError(K3sLogTransportError):
    """A pod logs transport operation exceeded its connect/header/deadline budget."""


@dataclass(frozen=True, slots=True)
class LogSource:
    """A frozen, scoped Pod log source; namespace is the configured namespace."""

    namespace: str
    pod: str
    container: str
    service: str

    @property
    def locator(self) -> str:
        return f"{self.pod}/{self.container}"


@dataclass(frozen=True, slots=True)
class LogTransportResult:
    """Counts for successfully opened and normally completed log sources."""

    opened: int
    completed: int


@dataclass(frozen=True, slots=True)
class KubernetesHttpGetResult:
    """A complete safe HTTP GET response for metadata/client integration."""

    status: int
    headers: Mapping[str, str]
    body: bytes


LineCallback = Callable[[LogSource, str], Awaitable[None] | None]
Revalidator = Callable[[LogSource], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class _ValidatedConfiguration:
    url_prefix: str
    ssl_context: Any
    tls_server_name: str | None
    connection_limit: int
    trace_configs: tuple[Any, ...]


@dataclass(slots=True)
class _OpenContext:
    timeout: asyncio.Timeout
    deadline: float
    header_timeout: float
    connected: bool = False


@dataclass(slots=True)
class _RunState:
    opened: int = 0
    completed: int = 0


def _validate_timeout(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise K3sLogTransportConfigError(f"{name} must be a finite positive number of seconds.")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise K3sLogTransportConfigError(f"{name} must be a finite positive number of seconds.")
    return result


def _validate_deadline(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise K3sLogTransportConfigError("deadline must be a finite monotonic timestamp.")
    result = float(value)
    if not math.isfinite(result):
        raise K3sLogTransportConfigError("deadline must be a finite monotonic timestamp.")
    return result


def _validate_since_time(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise K3sLogTransportConfigError("since_time must be a whole-second UTC RFC3339 string.")
    match = _SINCE_TIME.fullmatch(value)
    if match is None:
        raise K3sLogTransportConfigError("since_time must be a whole-second UTC RFC3339 string.")
    year, month, day, hour, minute, second = (int(part) for part in match.groups())
    try:
        datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError as exc:
        raise K3sLogTransportConfigError("since_time is not a valid UTC calendar timestamp.") from exc
    return value


def _validate_tail_lines(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_TAIL_LINES:
        raise K3sLogTransportConfigError(f"tail_lines must be an integer from 0 to {MAX_TAIL_LINES}.")
    return value


def _validate_source(source: Any) -> LogSource:
    if not isinstance(source, LogSource):
        raise K3sLogTransportConfigError("Log sources must be LogSource instances.")
    if (
        not isinstance(source.namespace, str)
        or len(source.namespace) > 63
        or not _DNS_LABEL.fullmatch(source.namespace)
    ):
        raise K3sLogTransportConfigError("Log source namespace must be a valid Kubernetes namespace name.")
    if not isinstance(source.pod, str) or not 1 <= len(source.pod) <= 253:
        raise K3sLogTransportConfigError("Log source pod must be a valid Kubernetes Pod name.")
    if any(len(part) > 63 or not _DNS_LABEL.fullmatch(part) for part in source.pod.split(".")):
        raise K3sLogTransportConfigError("Log source pod must be a valid Kubernetes Pod name.")
    if (
        not isinstance(source.container, str)
        or len(source.container) > 63
        or not _DNS_LABEL.fullmatch(source.container)
    ):
        raise K3sLogTransportConfigError("Log source container must be a valid Kubernetes container name.")
    if not isinstance(source.service, str) or len(source.service) > 63 or not _LABEL_VALUE.fullmatch(source.service):
        raise K3sLogTransportConfigError("Log source service must be a valid Kubernetes label value.")
    return source


def _validate_sources(sources: Any) -> tuple[LogSource, ...]:
    if isinstance(sources, str | bytes) or not isinstance(sources, Sequence):
        raise K3sLogTransportConfigError("sources must be a sequence of scoped LogSource values.")
    normalized = tuple(_validate_source(source) for source in sources)
    if len(normalized) > MAX_LOG_SOURCES:
        raise K3sLogTransportConfigError(f"At most {MAX_LOG_SOURCES} log sources may be opened in one call.")
    if not normalized:
        return normalized
    namespace = normalized[0].namespace
    if any(source.namespace != namespace for source in normalized):
        raise K3sLogTransportConfigError("All log sources must belong to the same scoped namespace.")
    pairs = [(source.pod, source.container) for source in normalized]
    if len(pairs) != len(set(pairs)):
        raise K3sLogTransportConfigError("Log sources must not contain duplicate Pod/container pairs.")
    return normalized


def _resolve_configuration(configuration: Any | None, api_client: Any | None) -> Any:
    if (configuration is None) == (api_client is None):
        raise K3sLogTransportConfigError("Provide exactly one Kubernetes aio configuration or api_client.")
    if api_client is not None:
        configuration = getattr(api_client, "configuration", None)
        if configuration is None:
            raise K3sLogTransportConfigError("api_client must expose a validated kubernetes.aio Configuration.")
    return configuration


def _validate_configuration(configuration: Any) -> _ValidatedConfiguration:
    host = getattr(configuration, "host", None)
    if not isinstance(host, str) or not host:
        raise K3sLogTransportConfigError("The Kubernetes API configuration must have an HTTPS server URL.")
    try:
        parsed = urlsplit(host)
        parsed.port
    except ValueError as exc:
        raise K3sLogTransportConfigError("The Kubernetes API server URL is invalid.") from exc
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise K3sLogTransportConfigError(
            "The Kubernetes API configuration must use an HTTPS server URL without credentials."
        )
    base_path = parsed.path.rstrip("/")
    if any(part in (".", "..") for part in base_path.split("/")) or any(
        ord(char) < 32 or ord(char) == 127 or char == "\\" for char in base_path
    ):
        raise K3sLogTransportConfigError("The Kubernetes API server URL has an invalid base path.")
    if getattr(configuration, "verify_ssl", None) is not True:
        raise K3sLogTransportConfigError("The Kubernetes API configuration must have TLS verification enabled.")
    if getattr(configuration, "assert_hostname", None) is False:
        raise K3sLogTransportConfigError("The Kubernetes API configuration must verify the server hostname.")
    if getattr(configuration, "refresh_api_key_hook", None) is not None:
        raise K3sLogTransportConfigError(
            "Dynamic Kubernetes credential refresh hooks are not supported by the log transport."
        )
    tls_server_name = getattr(configuration, "tls_server_name", None)
    if tls_server_name is not None and (not isinstance(tls_server_name, str) or not tls_server_name.strip()):
        raise K3sLogTransportConfigError("The Kubernetes API tls_server_name must be a non-empty string when set.")
    if getattr(configuration, "proxy", None) or getattr(configuration, "proxy_headers", None):
        raise K3sLogTransportConfigError("Kubernetes API proxy settings are not supported by the log transport.")
    try:
        ssl_context = ssl.create_default_context(
            cafile=getattr(configuration, "ssl_ca_cert", None) or None,
            cadata=getattr(configuration, "ca_cert_data", None),
        )
        cert_file = getattr(configuration, "cert_file", None)
        if cert_file:
            key_file = getattr(configuration, "key_file", None)
            if not isinstance(cert_file, str) or (key_file is not None and not isinstance(key_file, str)):
                raise TypeError("invalid client certificate path")
            ssl_context.load_cert_chain(cert_file, keyfile=key_file)
    except (OSError, ssl.SSLError, TypeError, ValueError) as exc:
        raise K3sLogTransportConfigError(
            "Could not build the TLS context from the Kubernetes API configuration."
        ) from exc
    try:
        pool_size = int(getattr(configuration, "connection_pool_maxsize", 100) or 100)
    except (TypeError, ValueError) as exc:
        raise K3sLogTransportConfigError("The Kubernetes API connection pool size must be an integer.") from exc
    trace_configs = getattr(configuration, "trace_configs", None) or ()
    if not isinstance(trace_configs, tuple | list):
        raise K3sLogTransportConfigError("The Kubernetes API trace_configs must be a sequence.")
    return _ValidatedConfiguration(
        url_prefix=f"{parsed.scheme.lower()}://{parsed.netloc}{base_path}",
        ssl_context=ssl_context,
        tls_server_name=tls_server_name,
        connection_limit=max(MAX_LOG_SOURCES, pool_size),
        trace_configs=tuple(trace_configs),
    )


async def _resolve_auth_headers(configuration: Any) -> dict[str, str]:
    try:
        auth_settings = await configuration.auth_settings()
    except Exception as exc:
        raise K3sLogTransportConfigError("Could not resolve Kubernetes API credentials.") from exc
    if not isinstance(auth_settings, Mapping):
        raise K3sLogTransportConfigError("Kubernetes API credentials did not produce valid authentication settings.")
    setting = auth_settings.get("BearerToken")
    if setting is None:
        return {}
    if not isinstance(setting, Mapping):
        raise K3sLogTransportConfigError("Kubernetes API bearer credentials have an invalid shape.")
    if setting.get("in") != "header":
        raise K3sLogTransportConfigError("Kubernetes API bearer credentials must be sent in an HTTP header.")
    key = setting.get("key")
    value = setting.get("value")
    if not isinstance(key, str) or not key or not isinstance(value, str) or not value:
        raise K3sLogTransportConfigError("Kubernetes API bearer credentials are incomplete.")
    if key.lower() != "authorization":
        raise K3sLogTransportConfigError("Kubernetes API bearer credentials use an unsupported header.")
    return {"Authorization": value}


async def _signal_connected(_session: Any, trace_config_ctx: Any, _params: Any) -> None:
    context = getattr(trace_config_ctx, "trace_request_ctx", None)
    if isinstance(context, _OpenContext):
        context.connected = True
        loop_time = asyncio.get_running_loop().time()
        context.timeout.reschedule(min(context.deadline, loop_time + context.header_timeout))


def _validate_api_path(path: Any) -> str:
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        raise K3sLogTransportConfigError("The Kubernetes API path must be an absolute namespaced path.")
    if "?" in path or "#" in path or "\\" in path or any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise K3sLogTransportConfigError("The Kubernetes API path contains unsupported characters.")
    if any(part in (".", "..") for part in path.split("/")):
        raise K3sLogTransportConfigError("The Kubernetes API path must not contain relative segments.")
    return path


def _validate_query(query: Any) -> list[tuple[str, str]]:
    if query is None:
        return []
    if isinstance(query, str | bytes) or not isinstance(query, Sequence):
        raise K3sLogTransportConfigError("query must be a sequence of string key/value pairs.")
    normalized: list[tuple[str, str]] = []
    keys: set[str] = set()
    for item in query:
        if not isinstance(item, tuple | list) or len(item) != 2:
            raise K3sLogTransportConfigError("query entries must be string key/value pairs.")
        key, value = item
        if not isinstance(key, str) or not key or not isinstance(value, str):
            raise K3sLogTransportConfigError("query keys and values must be non-empty strings.")
        if any(ord(char) < 32 or ord(char) == 127 for char in key + value):
            raise K3sLogTransportConfigError("query keys and values must not contain control characters.")
        if key in keys:
            raise K3sLogTransportConfigError("query keys must not be duplicated.")
        keys.add(key)
        normalized.append((key, value))
    return normalized


def _log_query(
    source: LogSource,
    *,
    follow: bool,
    timestamps: bool,
    tail_lines: int,
    since_time: str | None,
) -> list[tuple[str, str]]:
    query = [
        ("container", source.container),
        ("follow", "true" if follow else "false"),
        ("timestamps", "true" if timestamps else "false"),
        ("tailLines", str(tail_lines)),
    ]
    if since_time is not None:
        query.append(("sinceTime", since_time))
    return query


def _pod_log_path(source: LogSource) -> str:
    return f"/api/v1/namespaces/{quote(source.namespace, safe='')}/pods/{quote(source.pod, safe='')}/log"


class SafeKubernetesGetClient:
    """Small read-only HTTP GET primitive derived from a validated kubernetes.aio config.

    The client creates its own aiohttp session and never uses the retrying/redirecting
    REST client. It refuses redirects and automatic retries, splits connection/TLS and
    HTTP-header budgets, and requires an absolute monotone deadline for every request.
    """

    def __init__(
        self,
        *,
        configuration: Any | None = None,
        api_client: Any | None = None,
        connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
        header_timeout: float = HEADER_TIMEOUT_SECONDS,
    ) -> None:
        self._configuration = _resolve_configuration(configuration, api_client)
        self._config = _validate_configuration(self._configuration)
        self.connect_timeout = min(_validate_timeout(connect_timeout, "connect_timeout"), CONNECT_TIMEOUT_SECONDS)
        self.header_timeout = min(_validate_timeout(header_timeout, "header_timeout"), HEADER_TIMEOUT_SECONDS)
        self._session: Any = None
        self._aiohttp: Any = None
        self._auth_headers: dict[str, str] = {}
        self._depth = 0

    async def __aenter__(self) -> SafeKubernetesGetClient:
        if self._depth == 0:
            headers = await _resolve_auth_headers(self._configuration)
            try:
                session = self._create_session()
            except K3sLogTransportConfigError:
                raise
            except Exception as exc:
                raise K3sLogTransportConfigError("Could not initialize the safe Kubernetes HTTP client.") from exc
            self._auth_headers = headers
            self._session = session
        self._depth += 1
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        self._depth = max(0, self._depth - 1)
        if self._depth == 0:
            session, self._session = self._session, None
            self._auth_headers = {}
            if session is not None:
                await session.close()
        return False

    def _create_session(self) -> Any:
        try:
            import aiohttp
        except ImportError as exc:
            raise K3sLogTransportConfigError(
                "The K3s backend requires the optional 'k3s' extra (kubernetes>=37,<38)."
            ) from exc
        trace_config = aiohttp.TraceConfig()
        trace_config.on_connection_create_end.append(_signal_connected)
        trace_config.on_connection_reuseconn.append(_signal_connected)
        connector = aiohttp.TCPConnector(ssl=self._config.ssl_context, limit=self._config.connection_limit)
        session = aiohttp.ClientSession(
            connector=connector,
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
            skip_auto_headers=("Accept-Encoding",),
            timeout=aiohttp.ClientTimeout(total=None),
            trace_configs=[trace_config, *self._config.trace_configs],
            read_bufsize=2**16,
        )
        # aiohttp may transparently retry an idempotent request on a reused connection.
        # A log GET must never be retried, even if a caller supplied retry configuration.
        if hasattr(session, "_retry_connection"):
            session._retry_connection = False
        self._aiohttp = aiohttp
        return session

    def _require_session(self) -> Any:
        if self._session is None or self._aiohttp is None:
            raise K3sLogTransportConfigError("SafeKubernetesGetClient must be entered with 'async with' before use.")
        return self._session

    def _url(self, path: str) -> str:
        return f"{self._config.url_prefix}{path}"

    async def _do_request(
        self,
        *,
        path: str,
        query: list[tuple[str, str]],
        accept: str,
        connect_limit: float,
        context: _OpenContext,
    ) -> Any:
        aiohttp = self._aiohttp
        session = self._require_session()
        headers = {**self._auth_headers, "Accept": accept}
        return await session.request(
            "GET",
            self._url(path),
            params=query or None,
            headers=headers,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(
                total=None,
                connect=connect_limit,
                sock_connect=connect_limit,
                sock_read=None,
                ceil_threshold=_CEIL_THRESHOLD,
            ),
            trace_request_ctx=context,
            server_hostname=self._config.tls_server_name or None,
        )

    async def _open_response(
        self,
        path: str,
        query: list[tuple[str, str]],
        *,
        accept: str,
        deadline: float,
    ) -> Any:
        self._require_session()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise K3sLogTimeoutError("Kubernetes API request deadline elapsed before connecting.")
        loop = asyncio.get_running_loop()
        loop_deadline = loop.time() + remaining
        connect_limit = min(self.connect_timeout, remaining)
        timeout = asyncio.timeout_at(loop_deadline)
        context = _OpenContext(timeout, loop_deadline, self.header_timeout)
        response: Any = None
        try:
            async with timeout:
                response = await self._do_request(
                    path=path,
                    query=query,
                    accept=accept,
                    connect_limit=connect_limit,
                    context=context,
                )
                expires_at = timeout.when()
                if expires_at is not None and loop.time() >= expires_at:
                    raise TimeoutError
        except TimeoutError:
            if response is not None:
                response.close()
            phase = "waiting for HTTP headers" if context.connected else "connecting"
            raise K3sLogTimeoutError(f"Kubernetes API request timed out while {phase}.") from None
        except Exception as exc:
            raise K3sLogTransportError(
                f"Kubernetes API request failed before HTTP headers ({type(exc).__name__})."
            ) from exc
        return response

    async def get_bytes(
        self,
        path: str,
        *,
        query: Sequence[tuple[str, str]] | None = None,
        deadline: float,
        max_bytes: int | None = None,
        accept: str = "application/json",
    ) -> KubernetesHttpGetResult:
        """Perform one redirect-free, retry-free GET and read its complete body by deadline."""
        self._require_session()
        validated_path = _validate_api_path(path)
        validated_query = _validate_query(query)
        validated_deadline = _validate_deadline(deadline)
        if not isinstance(accept, str) or not accept or any(ord(char) < 32 for char in accept):
            raise K3sLogTransportConfigError("accept must be a non-empty header value.")
        if max_bytes is not None and (isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0):
            raise K3sLogTransportConfigError("max_bytes must be a positive integer or None.")
        response = await self._open_response(
            validated_path,
            validated_query,
            accept=accept,
            deadline=validated_deadline,
        )
        try:
            body = await self._read_body_bytes(response, validated_deadline, max_bytes)
            return KubernetesHttpGetResult(
                status=response.status,
                headers={str(key): str(value) for key, value in response.headers.items()},
                body=body,
            )
        finally:
            response.close()

    async def _read_body_bytes(self, response: Any, deadline: float, max_bytes: int | None) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise K3sLogTimeoutError("Kubernetes API response deadline elapsed while reading the body.")
            try:
                async with asyncio.timeout(remaining):
                    chunk = await response.content.readany()
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                raise K3sLogTimeoutError("Kubernetes API response deadline elapsed while reading the body.") from None
            except Exception as exc:
                raise K3sLogTransportError(
                    f"Kubernetes API response body failed ({type(exc).__name__}).",
                    status=response.status,
                ) from exc
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise K3sLogTransportError("Kubernetes API response body exceeds the configured size limit.")
            chunks.append(chunk)
        if not response.content.at_eof():
            raise K3sLogTransportError(
                "Kubernetes API response body ended before the HTTP message was complete.",
                status=response.status,
            )
        return b"".join(chunks)


def _raise_if_deadline_elapsed(
    deadline: float,
    *,
    source: LogSource | None = None,
    opened: int = 0,
    completed: int = 0,
) -> None:
    if time.monotonic() >= deadline:
        raise K3sLogTimeoutError(
            "Kubernetes pod log operation exceeded its absolute deadline.",
            source=source,
            opened=opened,
            completed=completed,
        )


async def _revalidate_source(
    revalidator: Revalidator,
    source: LogSource,
    deadline: float,
    state: _RunState,
) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise K3sLogTimeoutError(
            "Kubernetes pod log revalidation exceeded its absolute deadline.",
            source=source,
            opened=state.opened,
            completed=state.completed,
        )
    try:
        async with asyncio.timeout(remaining):
            await revalidator(source)
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        raise K3sLogTimeoutError(
            "Kubernetes pod log revalidation exceeded its absolute deadline.",
            source=source,
            opened=state.opened,
            completed=state.completed,
        ) from None
    except K3sLogTransportError:
        raise
    except Exception as exc:
        raise K3sLogTransportError(
            f"Kubernetes pod log revalidation failed for {source.locator} ({type(exc).__name__}).",
            source=source,
            opened=state.opened,
            completed=state.completed,
        ) from exc


async def _emit_line(
    raw: bytes,
    *,
    source: LogSource,
    line_callback: LineCallback,
    status: int,
    state: _RunState,
) -> None:
    try:
        line = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise K3sLogTransportError(
            f"Kubernetes pod log stream contained invalid UTF-8 for {source.locator}.",
            source=source,
            status=status,
            opened=state.opened,
            completed=state.completed,
        ) from exc
    try:
        result = line_callback(source, line)
        if inspect.isawaitable(result):
            await result
    except asyncio.CancelledError:
        raise
    except K3sLogTransportError:
        raise
    except Exception as exc:
        raise K3sLogTransportError(
            f"Log line callback failed for {source.locator} ({type(exc).__name__}).",
            source=source,
            status=status,
            opened=state.opened,
            completed=state.completed,
        ) from exc


async def _feed_chunk(
    chunk: bytes,
    buffer: bytearray,
    *,
    source: LogSource,
    line_callback: LineCallback,
    status: int,
    state: _RunState,
) -> None:
    buffer.extend(chunk)
    while True:
        newline = buffer.find(b"\n")
        if newline < 0:
            break
        raw = bytes(buffer[: newline + 1])
        del buffer[: newline + 1]
        await _emit_line(
            raw,
            source=source,
            line_callback=line_callback,
            status=status,
            state=state,
        )


async def _consume_log_body(
    response: Any,
    *,
    source: LogSource,
    line_callback: LineCallback,
    deadline: float | None,
    state: _RunState,
) -> None:
    buffer = bytearray()
    while True:
        try:
            if deadline is None:
                chunk = await response.content.readany()
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise K3sLogTimeoutError(
                        "Kubernetes pod log snapshot exceeded its absolute deadline.",
                        source=source,
                        status=response.status,
                        opened=state.opened,
                        completed=state.completed,
                    )
                async with asyncio.timeout(remaining):
                    chunk = await response.content.readany()
        except asyncio.CancelledError:
            raise
        except K3sLogTransportError:
            raise
        except TimeoutError:
            raise K3sLogTimeoutError(
                "Kubernetes pod log snapshot exceeded its absolute deadline.",
                source=source,
                status=response.status,
                opened=state.opened,
                completed=state.completed,
            ) from None
        except Exception as exc:
            raise K3sLogTransportError(
                f"Kubernetes pod log stream failed for {source.locator} ({type(exc).__name__}).",
                source=source,
                status=response.status,
                opened=state.opened,
                completed=state.completed,
            ) from exc
        if not chunk:
            break
        await _feed_chunk(
            chunk,
            buffer,
            source=source,
            line_callback=line_callback,
            status=response.status,
            state=state,
        )
    if not response.content.at_eof():
        raise K3sLogTransportError(
            f"Kubernetes pod log stream ended before the HTTP body was complete for {source.locator}.",
            source=source,
            status=response.status,
            opened=state.opened,
            completed=state.completed,
        )
    if buffer:
        await _emit_line(
            bytes(buffer),
            source=source,
            line_callback=line_callback,
            status=response.status,
            state=state,
        )


async def _run_source(
    client: SafeKubernetesGetClient,
    source: LogSource,
    *,
    revalidator: Revalidator,
    line_callback: LineCallback,
    deadline: float,
    follow: bool,
    timestamps: bool,
    tail_lines: int,
    since_time: str | None,
    state: _RunState,
) -> None:
    try:
        await _revalidate_source(revalidator, source, deadline, state)
        _raise_if_deadline_elapsed(
            deadline,
            source=source,
            opened=state.opened,
            completed=state.completed,
        )
        response = await client._open_response(
            _pod_log_path(source),
            _log_query(
                source,
                follow=follow,
                timestamps=timestamps,
                tail_lines=tail_lines,
                since_time=since_time,
            ),
            accept="text/plain",
            deadline=deadline,
        )
        try:
            if response.status != 200:
                kind = "redirected" if 300 <= response.status < 400 else "failed"
                raise K3sLogTransportError(
                    f"Kubernetes pod log request {kind} (HTTP {response.status}) for {source.locator}.",
                    source=source,
                    status=response.status,
                    opened=state.opened,
                    completed=state.completed,
                )
            state.opened += 1
            await _consume_log_body(
                response,
                source=source,
                line_callback=line_callback,
                deadline=None if follow else deadline,
                state=state,
            )
            state.completed += 1
        finally:
            response.close()
    except asyncio.CancelledError:
        raise
    except K3sLogTransportError as exc:
        if exc.source is None:
            exc.source = source
        raise
    except Exception as exc:
        raise K3sLogTransportError(
            f"Kubernetes pod log stream failed for {source.locator} ({type(exc).__name__}).",
            source=source,
            opened=state.opened,
            completed=state.completed,
        ) from exc


async def read_pod_logs(
    *,
    sources: Sequence[LogSource],
    revalidator: Revalidator,
    line_callback: LineCallback,
    deadline: float,
    follow: bool = False,
    timestamps: bool = True,
    tail_lines: int = 500,
    since_time: str | None = None,
    configuration: Any | None = None,
    api_client: Any | None = None,
    http_client: SafeKubernetesGetClient | None = None,
    connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
    header_timeout: float = HEADER_TIMEOUT_SECONDS,
) -> LogTransportResult:
    """Read scoped Pod log streams and feed decoded lines to the caller callback.

    The caller owns selection, revalidation, kubeconfig policy, signal handling and
    formatting. Each source is revalidated and opened after its awaited revalidator
    succeeds. Complete callback lines include their line endings. Source errors
    cancel all sibling streams and normal EOF completes a source.
    """
    normalized_sources = _validate_sources(sources)
    if not isinstance(follow, bool):
        raise K3sLogTransportConfigError("follow must be a boolean.")
    if not isinstance(timestamps, bool):
        raise K3sLogTransportConfigError("timestamps must be a boolean.")
    validated_tail = _validate_tail_lines(tail_lines)
    validated_since = _validate_since_time(since_time)
    validated_deadline = _validate_deadline(deadline)
    if not callable(revalidator):
        raise K3sLogTransportConfigError("revalidator must be callable.")
    if not callable(line_callback):
        raise K3sLogTransportConfigError("line_callback must be callable.")
    _validate_timeout(connect_timeout, "connect_timeout")
    _validate_timeout(header_timeout, "header_timeout")
    if http_client is not None and (configuration is not None or api_client is not None):
        raise K3sLogTransportConfigError("Provide either http_client or a configuration/api_client, not both.")
    if http_client is not None and not isinstance(http_client, SafeKubernetesGetClient):
        raise K3sLogTransportConfigError("http_client must be a SafeKubernetesGetClient instance.")

    _raise_if_deadline_elapsed(validated_deadline)
    owns_client = http_client is None
    client = (
        SafeKubernetesGetClient(
            configuration=configuration,
            api_client=api_client,
            connect_timeout=connect_timeout,
            header_timeout=header_timeout,
        )
        if http_client is None
        else http_client
    )
    _raise_if_deadline_elapsed(validated_deadline)
    if not normalized_sources:
        return LogTransportResult(opened=0, completed=0)
    if not owns_client:
        client._require_session()

    state = _RunState()

    async def run() -> LogTransportResult:
        try:
            async with asyncio.TaskGroup() as task_group:
                for source in normalized_sources:
                    task_group.create_task(
                        _run_source(
                            client,
                            source,
                            revalidator=revalidator,
                            line_callback=line_callback,
                            deadline=validated_deadline,
                            follow=follow,
                            timestamps=timestamps,
                            tail_lines=validated_tail,
                            since_time=validated_since,
                            state=state,
                        )
                    )
        except BaseExceptionGroup as group:
            transport_error = next(
                (error for error in group.exceptions if isinstance(error, K3sLogTransportError)),
                None,
            )
            if transport_error is not None:
                transport_error.opened = state.opened
                transport_error.completed = state.completed
                raise transport_error from transport_error.__cause__
            if len(group.exceptions) == 1:
                raise group.exceptions[0]
            raise
        if state.completed != len(normalized_sources):
            raise K3sLogTransportError(
                "A Kubernetes pod log source was cancelled.",
                opened=state.opened,
                completed=state.completed,
            )
        return LogTransportResult(opened=state.opened, completed=state.completed)

    if not owns_client:
        return await run()
    async with AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(validated_deadline - time.monotonic()):
                await stack.enter_async_context(client)
        except TimeoutError:
            raise K3sLogTimeoutError("Kubernetes API client initialization exceeded the absolute deadline.") from None
        return await run()
