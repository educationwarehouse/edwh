from __future__ import annotations

import asyncio
import json
import ssl
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

from edwh import k3s_log_transport as transport

pytest.importorskip("aiohttp")
pytest.importorskip("kubernetes.aio.client")

TEST_CERT_PEM = """-----BEGIN CERTIFICATE-----
MIIC6TCCAdGgAwIBAgIEB1vNFTANBgkqhkiG9w0BAQsFADAUMRIwEAYDVQQDDAls
b2NhbGhvc3QwIBcNMjAwMTAxMDAwMDAwWhgPMjExOTEyMDgwMDAwMDBaMBQxEjAQ
BgNVBAMMCWxvY2FsaG9zdDCCASIwDQYJKoZIhvcNAQEBBQADggEPADCCAQoCggEB
ANONSD0xMN3eRkKe6F98OJxEcs8OkpM4rT+g2F6D78v417XmFo7iSZOYT2AQvtyV
HtBvoL0XCJ+pWEMoBlJFsnC91celh2t9ZKGyIlQuOGy5T2/eIyLP9kz6zz6/vQh6
OD6i6NVR6qT7/0Gqqc6xjlP+6aIHLRlp380X7a6SUKKDlkbn8NnACNTZgL4K24Kt
uHD0bPOtItVQYmhWE78Dqdps847OldpHbdakEx6QeiyauGhEGJ0evh7Dt9WcFII0
Ox2r/2+lpmKjVsA2YJc21W0THfK1Ie+9cizQikkbCZEdy51Bu8XB+qVKVOYEZk74
A4usm5hjWrDInjP9+U61oNsCAwEAAaNBMD8wLAYDVR0RBCUwI4IJbG9jYWxob3N0
hwR/AAABhxAAAAAAAAAAAAAAAAAAAAABMA8GA1UdEwEB/wQFMAMBAf8wDQYJKoZI
hvcNAQELBQADggEBABUtSmztp7iTyqP2nFWHWVh/vA9s6UIRSWFreW0bSqhmOMtL
bzq6X99I51Qpo7FDDLwSYOlY/HpsFas7EyMBupQzpi0kM47CjaASZ7P63yp5LFiz
RTJ/49lx6U1WztfrbhBdECM3L+VnPVgC41qiLaH8psE27jOcQYSCb74vKspOz5aF
IL0q65PNZUHy9TjpVIIxj/K74M34dINyRls4ey5/w0wAMUyBB6ksR277xU2IAq69
KinloJaiarIR4EiQxtWBkPmRCkId2sdNYDIuYs8DByTxWXeTq7oIUdO+3qUeprLD
usFwIG1Y8OO5rPsctsMYE2mJ0P7YPv7gauwcSIM=
-----END CERTIFICATE-----
"""

TEST_KEY_PEM = """-----BEGIN RSA PRIVATE KEY-----
MIIEowIBAAKCAQEA041IPTEw3d5GQp7oX3w4nERyzw6SkzitP6DYXoPvy/jXteYW
juJJk5hPYBC+3JUe0G+gvRcIn6lYQygGUkWycL3Vx6WHa31kobIiVC44bLlPb94j
Is/2TPrPPr+9CHo4PqLo1VHqpPv/QaqpzrGOU/7pogctGWnfzRftrpJQooOWRufw
2cAI1NmAvgrbgq24cPRs860i1VBiaFYTvwOp2mzzjs6V2kdt1qQTHpB6LJq4aEQY
nR6+HsO31ZwUgjQ7Hav/b6WmYqNWwDZglzbVbRMd8rUh771yLNCKSRsJkR3LnUG7
xcH6pUpU5gRmTvgDi6ybmGNasMieM/35TrWg2wIDAQABAoIBAFO1N7xe1oM0DIEX
98KwmIXc38Dmd0Eh0Au5TWQ4uI3xLQmgvZRUHeD1B5NvjNYje0nmoaewkYz7qR0J
nVa4lV7e/tQ8v1TdDRCeN88vasw6lyAgua5ws3jKVW7y142fLto6A/9EpqAZxmrp
aL+MqlC6MSAXztSbfB7fNQE6jAWBaweqsWe7Q29MMrUnVHSS8eqYcnKu1NFpEAP0
T4nmBldl+Pibrz+E1MLF10nHJEorqPF/e18NTnRpCyN829x8wWLkfQADVGBEEehL
vf43AQcRf/9jU9Rk/EAdMmf/fZPENb9XJLBB6xP41FogrL9gRdf9hP0BvnU0O89g
oNsGicECgYEA/RyQ2GJbRT0uqatPLrDc3la/BNg18gAinIclOQGDp2Pj0R9Ejbsl
CTsnMfli9OM1hLK6DkI/OR51mxpliC+mlJ7X6n5qS4rlqdEn26qzUs2Aj+V+RtkC
mQDWjc+IHHOs/g8sgmKC3q/EtWi68Sy3SQOjw4kQ18g4kLIS0h34AKMCgYEA1fdO
CtGyIQj2M+VXZkF0OnAILseKi3R+bsJjFormjqukz9dOkHsuCgar99rCNi3zpMBk
6cq8UinP1Zu9wteK3iMolkKc9w+SiIW56eAGk/pAT5KwpOoFg3jid09Xt+SFXHdU
Px6NJNM/VNP+Ad4+n61RQU9EBkuIQ33EnFCdCmkCgYAA233qHbstat2jmX71K4g0
AJs5CvpzzWhQm2yW2th1UrNM3AxBZqbjdx3U34FkTvi5cFmM/tB0AxRm6Bn78h1g
V4Fnu/HkO543iwvVhKiC2UtcMWzSFJ4bopMXe+J8JjAp1CdUcbz7wCCsdKRdeMdO
KgL+AJLcCEOYyeGicJOMfQKBgBD3nIO1H0gJWuTAog6k0B+2NJ/pCO6IHWKRHaRy
/VeA+v/UVhGVAxCeeNKd0VrUiAafjyEPB6IIWMfaotCpoQR+i0BnJeVdocQbvqNy
NXNUm/bzbfiV6jwDwQmvDAi0IXM0r0SWGqE580K50OG7CwJEjzX7oCxTnwmjFo1C
w0FJAoGBAMUAGWOxYv2r4SsPrshxKdX4brNJFvNK8G7vf4COU4SvbXlsZmiDHnrw
Zo7AgB6mREFz3VEN0/WBJTKvGvxRv+4X9cVbERoqucpLLZYIqWMBY914dCL89SPt
El+DAMXpKz/LqaCpo328JZAEmJopAfNkFkkBmZpdRhtfl1LrdT8L
-----END RSA PRIVATE KEY-----
"""


@dataclass
class RequestRecord:
    method: str
    target: str
    headers: dict[str, str]
    path: str
    query: list[tuple[str, str]]
    query_dict: dict[str, str]


@dataclass
class LoopbackServer:
    handler: Any
    certfile: Path | None
    keyfile: Path | None
    requests: list[RequestRecord] = field(default_factory=list)
    server: Any = None
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    port: int = 0

    async def __aenter__(self) -> LoopbackServer:
        ssl_context = None
        if self.certfile is not None and self.keyfile is not None:
            ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_context.load_cert_chain(str(self.certfile), str(self.keyfile))
        self.server = await asyncio.start_server(self._accept, "127.0.0.1", 0, ssl=ssl_context)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._connection(reader, writer))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            method, target, headers = await asyncio.wait_for(_read_request(reader), timeout=5.0)
            parsed = urlsplit(target)
            record = RequestRecord(
                method=method,
                target=target,
                headers=headers,
                path=parsed.path,
                query=parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True),
                query_dict=dict(parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)),
            )
            self.requests.append(record)
            await self.handler(record, reader, writer)
        except (
            asyncio.CancelledError,
            asyncio.IncompleteReadError,
            asyncio.TimeoutError,
            ConnectionError,
            OSError,
            ssl.SSLError,
        ):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionError, OSError, ssl.SSLError):
                pass

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        if self.tasks:
            done, pending = await asyncio.wait(self.tasks, timeout=1.0)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                if not task.cancelled():
                    task.exception()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        return False


async def _read_request(reader: asyncio.StreamReader) -> tuple[str, str, dict[str, str]]:
    head = await reader.readuntil(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    method, target, _version = lines[0].split(" ", 2)
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    return method, target, headers


def _http_response(
    status: int,
    *,
    reason: str = "OK",
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    content_length: bool = True,
) -> bytes:
    lines = [f"HTTP/1.1 {status} {reason}"]
    if content_length:
        lines.append(f"Content-Length: {len(body)}")
    for key, value in (headers or {}).items():
        lines.append(f"{key}: {value}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


async def _write_chunk(writer: asyncio.StreamWriter, data: bytes) -> None:
    writer.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
    await writer.drain()


async def _chunked_head(writer: asyncio.StreamWriter, status: int = 200) -> None:
    writer.write(
        f"HTTP/1.1 {status} OK\r\nContent-Type: text/plain\r\nTransfer-Encoding: chunked\r\n\r\n".encode("ascii")
    )
    await writer.drain()


@pytest.fixture
def cert_files(tmp_path: Path) -> tuple[Path, Path]:
    certfile = tmp_path / "cert.pem"
    keyfile = tmp_path / "key.pem"
    certfile.write_text(TEST_CERT_PEM, encoding="ascii")
    keyfile.write_text(TEST_KEY_PEM, encoding="ascii")
    return certfile, keyfile


def _configuration(
    port: int,
    *,
    ca: Path | None,
    token: str | None = "test-token",
    retries: int | None = None,
    host: str | None = None,
) -> Any:
    from kubernetes.aio import client

    configuration = client.Configuration(host=host or f"https://127.0.0.1:{port}")
    configuration.verify_ssl = True
    configuration.ssl_ca_cert = str(ca) if ca is not None else None
    configuration.retries = retries
    if token is not None:
        configuration.api_key["BearerToken"] = token
        configuration.api_key_prefix["BearerToken"] = "Bearer"
    return configuration


def _source(
    pod: str = "api-0",
    container: str = "main",
    *,
    service: str = "api",
    namespace: str = "fixture-ns",
) -> transport.LogSource:
    return transport.LogSource(namespace=namespace, pod=pod, container=container, service=service)


async def _noop_revalidator(_source: transport.LogSource) -> None:
    return None


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_real_loopback_request_shape_and_line_boundaries(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        chunks = [
            b"2026-01-01T00:00:00Z caf\xc3",
            b"\xa9 one\nsecond-",
            b"\xe2\x82",
            b"\xac-line\r\nfi",
            b"nal partial",
        ]

        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await _chunked_head(writer)
            for chunk in chunks:
                await _write_chunk(writer, chunk)
            writer.write(b"0\r\n\r\n")
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            source = _source()
            seen_sources: list[transport.LogSource] = []
            lines: list[tuple[transport.LogSource, str]] = []

            async def revalidator(item: transport.LogSource) -> None:
                seen_sources.append(item)

            async def line_callback(item: transport.LogSource, line: str) -> None:
                lines.append((item, line))

            result = await transport.read_pod_logs(
                configuration=config,
                sources=[source],
                revalidator=revalidator,
                line_callback=line_callback,
                deadline=time.monotonic() + 3.0,
                follow=False,
                timestamps=True,
                tail_lines=2,
                since_time="2026-01-01T00:00:00Z",
            )

        assert result == transport.LogTransportResult(opened=1, completed=1)
        assert seen_sources == [source]
        assert lines == [
            (source, "2026-01-01T00:00:00Z café one\n"),
            (source, "second-€-line\r\n"),
            (source, "final partial"),
        ]
        assert len(server.requests) == 1
        request = server.requests[0]
        assert request.method == "GET"
        assert request.path == "/api/v1/namespaces/fixture-ns/pods/api-0/log"
        assert request.query == [
            ("container", "main"),
            ("follow", "false"),
            ("timestamps", "true"),
            ("tailLines", "2"),
            ("sinceTime", "2026-01-01T00:00:00Z"),
        ]
        assert request.headers["authorization"] == "Bearer test-token"

    _run(scenario())


def test_multiple_sources_sync_callback_and_empty_body(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        async def handler(request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            body = b"first line\nlast partial" if request.query_dict["container"] == "main" else b""
            writer.write(_http_response(200, body=body))
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            sources = [_source("api-0", "main"), _source("api-1", "sidecar")]
            revalidated: list[transport.LogSource] = []
            lines: list[tuple[transport.LogSource, str]] = []

            async def revalidator(item: transport.LogSource) -> None:
                revalidated.append(item)

            def line_callback(item: transport.LogSource, line: str) -> None:
                lines.append((item, line))

            result = await transport.read_pod_logs(
                configuration=config,
                sources=sources,
                revalidator=revalidator,
                line_callback=line_callback,
                deadline=time.monotonic() + 3.0,
                follow=False,
                timestamps=False,
                tail_lines=500,
            )

        assert result == transport.LogTransportResult(opened=2, completed=2)
        assert sorted(revalidated, key=lambda item: item.pod) == sorted(sources, key=lambda item: item.pod)
        assert lines == [(sources[0], "first line\n"), (sources[0], "last partial")]
        assert sorted(request.query_dict["container"] for request in server.requests) == ["main", "sidecar"]
        assert len(server.requests) == 2

    _run(scenario())


def test_query_shapes_for_follow_snapshot_zero_limit_and_since(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(_http_response(200, body=b""))
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            result_follow = await transport.read_pod_logs(
                configuration=config,
                sources=[_source()],
                revalidator=_noop_revalidator,
                line_callback=lambda _source, _line: None,
                deadline=time.monotonic() + 3.0,
                follow=True,
                timestamps=False,
                since_time=None,
            )
            result_snapshot = await transport.read_pod_logs(
                configuration=config,
                sources=[_source()],
                revalidator=_noop_revalidator,
                line_callback=lambda _source, _line: None,
                deadline=time.monotonic() + 3.0,
                follow=False,
                timestamps=False,
                tail_lines=0,
                since_time="2026-12-18T12:34:56Z",
            )

        assert result_follow == transport.LogTransportResult(1, 1)
        assert result_snapshot == transport.LogTransportResult(1, 1)
        assert [request.query for request in server.requests] == [
            [("container", "main"), ("follow", "true"), ("timestamps", "false"), ("tailLines", "500")],
            [
                ("container", "main"),
                ("follow", "false"),
                ("timestamps", "false"),
                ("tailLines", "0"),
                ("sinceTime", "2026-12-18T12:34:56Z"),
            ],
        ]

    _run(scenario())


@pytest.mark.parametrize(
    ("status", "reason"),
    [(204, "No Content"), (403, "Forbidden"), (404, "Not Found"), (500, "Internal Server Error")],
)
def test_non_200_status_is_error_without_retry(cert_files: tuple[Path, Path], status: int, reason: str) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(_http_response(status, reason=reason, body=b"denied" if status != 204 else b""))
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile, retries=3)
            with pytest.raises(transport.K3sLogTransportError) as caught:
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=time.monotonic() + 3.0,
                    follow=False,
                    tail_lines=10,
                )
        assert caught.value.status == status
        assert caught.value.opened == 0
        assert caught.value.completed == 0
        assert "test-token" not in str(caught.value)
        assert len(server.requests) == 1

    _run(scenario())


def test_redirect_is_not_followed_and_disconnect_is_not_retried(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def redirect_scenario() -> None:
        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(_http_response(302, reason="Found", headers={"Location": "/somewhere-else"}, body=b""))
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile, retries=3)
            with pytest.raises(transport.K3sLogTransportError, match="redirected") as caught:
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=time.monotonic() + 3.0,
                    follow=False,
                    tail_lines=10,
                )
        assert caught.value.status == 302
        assert [request.path for request in server.requests] == ["/api/v1/namespaces/fixture-ns/pods/api-0/log"]

    async def disconnect_scenario() -> None:
        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.close()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile, retries=3)
            with pytest.raises(transport.K3sLogTransportError):
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=time.monotonic() + 3.0,
                    follow=False,
                    tail_lines=10,
                )
        assert len(server.requests) == 1

    _run(redirect_scenario())
    _run(disconnect_scenario())


def test_unknown_ca_is_rejected_without_leaking_token(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(_http_response(200, body=b"should not be read\n"))
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=None, token="super-secret-token")
            with pytest.raises(transport.K3sLogTransportError) as caught:
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=time.monotonic() + 3.0,
                    follow=False,
                    tail_lines=10,
                )
        assert "super-secret-token" not in str(caught.value)
        assert server.requests == []

    _run(scenario())


def test_truncated_content_length_and_chunked_body_are_errors(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def content_length_scenario() -> None:
        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\ncomplete\npart")
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            lines: list[str] = []
            with pytest.raises(transport.K3sLogTransportError) as caught:
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, line: lines.append(line),
                    deadline=time.monotonic() + 3.0,
                    follow=False,
                    tail_lines=10,
                )
        assert set(lines) <= {"complete\n"}
        assert caught.value.status == 200
        assert caught.value.opened == 1
        assert caught.value.completed == 0
        assert len(server.requests) == 1

    async def chunked_scenario() -> None:
        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await _chunked_head(writer)
            await _write_chunk(writer, b"complete\npartial")

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            with pytest.raises(transport.K3sLogTransportError):
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=time.monotonic() + 3.0,
                    follow=False,
                    tail_lines=10,
                )

    _run(content_length_scenario())
    _run(chunked_scenario())


def test_snapshot_deadline_covers_slow_dripping_body(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        closed = asyncio.Event()

        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
            await writer.drain()
            try:
                for _ in range(1000):
                    writer.write(b"line\n")
                    await writer.drain()
                    await asyncio.sleep(0.05)
            except (ConnectionError, OSError):
                pass
            finally:
                closed.set()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            started = time.monotonic()
            with pytest.raises(transport.K3sLogTimeoutError) as caught:
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=started + 0.25,
                    follow=False,
                    tail_lines=10,
                )
            elapsed = time.monotonic() - started
            await asyncio.wait_for(closed.wait(), timeout=1.0)
        assert elapsed < 1.0
        assert caught.value.source == _source()
        assert caught.value.status == 200
        assert caught.value.opened == 1
        assert caught.value.completed == 0

    _run(scenario())


def test_tls_handshake_stall_is_bounded_from_connect_to_headers(cert_files: tuple[Path, Path]) -> None:
    certfile, _keyfile = cert_files

    async def scenario() -> None:
        accepted = asyncio.Event()
        closed = asyncio.Event()

        async def stall(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            accepted.set()
            try:
                while await reader.read(1024):
                    pass
            finally:
                closed.set()
                writer.close()

        server = await asyncio.start_server(stall, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            config = _configuration(port, ca=certfile)
            started = time.monotonic()
            with pytest.raises(transport.K3sLogTimeoutError) as caught:
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=started + 3.0,
                    follow=False,
                    tail_lines=10,
                    connect_timeout=0.15,
                    header_timeout=0.15,
                )
            elapsed = time.monotonic() - started
            await asyncio.wait_for(accepted.wait(), timeout=1.0)
            await asyncio.wait_for(closed.wait(), timeout=1.0)
        finally:
            server.close()
            await server.wait_closed()
        assert elapsed < 0.8
        assert caught.value.opened == 0

    _run(scenario())


def test_header_drip_budget_closes_established_silent_sibling(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        silent_opened = asyncio.Event()
        silent_closed = asyncio.Event()

        async def handler(request: RequestRecord, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            if request.query_dict["container"] == "silent":
                await _chunked_head(writer)
                silent_opened.set()
                try:
                    while await reader.read(1024):
                        pass
                finally:
                    silent_closed.set()
                return
            writer.write(b"HTTP/1.1 200 OK\r\nX-Drip: ")
            await writer.drain()
            try:
                for _ in range(200):
                    writer.write(b"x")
                    await writer.drain()
                    await asyncio.sleep(0.03)
                writer.write(b"\r\n\r\n")
                await writer.drain()
            except (ConnectionError, OSError):
                return

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            sources = [_source("api-0", "silent"), _source("api-1", "drip")]
            started = time.monotonic()
            with pytest.raises(transport.K3sLogTimeoutError) as caught:
                await transport.read_pod_logs(
                    configuration=config,
                    sources=sources,
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=started + 4.0,
                    follow=True,
                    timestamps=False,
                    connect_timeout=1.0,
                    header_timeout=0.25,
                )
            elapsed = time.monotonic() - started
            await asyncio.wait_for(silent_opened.wait(), timeout=1.0)
            await asyncio.wait_for(silent_closed.wait(), timeout=1.0)
        assert elapsed < 1.2
        assert caught.value.source is not None
        assert caught.value.source.container == "drip"
        assert caught.value.opened == 1
        assert caught.value.completed == 0
        assert len(server.requests) == 2

    _run(scenario())


def test_follow_idle_body_is_not_bounded_by_opening_deadline(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await _chunked_head(writer)
            await asyncio.sleep(0.45)
            await _write_chunk(writer, b"late line\n")
            writer.write(b"0\r\n\r\n")
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            lines: list[str] = []
            started = time.monotonic()
            result = await transport.read_pod_logs(
                configuration=config,
                sources=[_source()],
                revalidator=_noop_revalidator,
                line_callback=lambda _source, line: lines.append(line),
                deadline=started + 0.25,
                follow=True,
                timestamps=False,
                connect_timeout=1.0,
                header_timeout=1.0,
            )
            elapsed = time.monotonic() - started
        assert elapsed >= 0.4
        assert lines == ["late line\n"]
        assert result == transport.LogTransportResult(opened=1, completed=1)

    _run(scenario())


@pytest.mark.parametrize("send_headers", [False, True])
def test_external_cancellation_closes_follow_stream(cert_files: tuple[Path, Path], send_headers: bool) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        opened = asyncio.Event()
        closed = asyncio.Event()

        async def handler(_request: RequestRecord, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            if send_headers:
                await _chunked_head(writer)
            opened.set()
            try:
                while await reader.read(1024):
                    pass
            finally:
                closed.set()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            task = asyncio.create_task(
                transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=time.monotonic() + 30.0,
                    follow=True,
                    timestamps=False,
                )
            )
            await asyncio.wait_for(opened.wait(), timeout=2.0)
            await asyncio.sleep(0.05)
            started = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(closed.wait(), timeout=1.5)
            elapsed = time.monotonic() - started
        assert elapsed < 1.5

    _run(scenario())


def test_revalidator_is_awaited_before_log_get_and_failures_abort(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(_http_response(200, body=b"ok\n"))
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            release = asyncio.Event()
            revalidator_started = asyncio.Event()

            async def blocking_revalidator(_source: transport.LogSource) -> None:
                revalidator_started.set()
                await release.wait()

            task = asyncio.create_task(
                transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=blocking_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=time.monotonic() + 3.0,
                    follow=False,
                    tail_lines=10,
                )
            )
            await asyncio.wait_for(revalidator_started.wait(), timeout=1.0)
            await asyncio.sleep(0.05)
            assert server.requests == []
            release.set()
            result = await task
            assert result == transport.LogTransportResult(1, 1)
            assert len(server.requests) == 1

            async def failing_revalidator(_source: transport.LogSource) -> None:
                await asyncio.sleep(0)
                raise RuntimeError("must-not-leak-test-token")

            with pytest.raises(transport.K3sLogTransportError, match="revalidation failed") as caught:
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=failing_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=time.monotonic() + 3.0,
                    follow=False,
                    tail_lines=10,
                )
            assert isinstance(caught.value.__cause__, RuntimeError)
            assert "must-not-leak-test-token" not in str(caught.value)
            assert len(server.requests) == 1

            async def slow_revalidator(_source: transport.LogSource) -> None:
                await asyncio.sleep(1.0)

            started = time.monotonic()
            with pytest.raises(transport.K3sLogTimeoutError):
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=slow_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=started + 0.15,
                    follow=False,
                    tail_lines=10,
                )
            assert time.monotonic() - started < 0.7
            assert len(server.requests) == 1

            with pytest.raises(transport.K3sLogTransportError, match="revalidation failed"):
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=lambda _source: None,  # type: ignore[arg-type]
                    line_callback=lambda _source, _line: None,
                    deadline=time.monotonic() + 3.0,
                )
            assert len(server.requests) == 1

    _run(scenario())


def test_safe_get_bytes_primitive_and_api_client_construction(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        from kubernetes.aio import client as k8s_client

        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.write(
                _http_response(
                    200,
                    body=json.dumps({"items": [{"metadata": {"name": "api"}}]}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
            )
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            api_client = k8s_client.ApiClient(configuration=config)
            try:
                async with transport.SafeKubernetesGetClient(api_client=api_client) as get_client:
                    result = await get_client.get_bytes(
                        "/apis/apps/v1/namespaces/fixture-ns/deployments",
                        query=[("labelSelector", "app.kubernetes.io/part-of=demo")],
                        deadline=time.monotonic() + 2.0,
                    )
            finally:
                await api_client.close()

        assert result.status == 200
        assert json.loads(result.body) == {"items": [{"metadata": {"name": "api"}}]}
        assert result.headers["Content-Type"].startswith("application/json")
        assert len(server.requests) == 1
        request = server.requests[0]
        assert request.method == "GET"
        assert request.path == "/apis/apps/v1/namespaces/fixture-ns/deployments"
        assert request.query == [("labelSelector", "app.kubernetes.io/part-of=demo")]
        assert request.headers["authorization"] == "Bearer test-token"

    _run(scenario())


def test_shared_http_client_supports_revalidator_and_leaves_client_open(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        async def handler(request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            if request.path.endswith("/log"):
                writer.write(_http_response(200, body=b"shared client line\n"))
            else:
                writer.write(
                    _http_response(
                        200,
                        body=b'{"metadata":{"name":"api-0"}}',
                        headers={"Content-Type": "application/json"},
                    )
                )
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            deadline = time.monotonic() + 3.0
            lines: list[str] = []

            async with transport.SafeKubernetesGetClient(configuration=config) as get_client:

                async def revalidator(source: transport.LogSource) -> None:
                    metadata = await get_client.get_bytes(
                        f"/api/v1/namespaces/{source.namespace}/pods/{source.pod}",
                        deadline=deadline,
                    )
                    assert metadata.status == 200
                    assert json.loads(metadata.body)["metadata"]["name"] == "api-0"

                result = await transport.read_pod_logs(
                    http_client=get_client,
                    sources=[_source()],
                    revalidator=revalidator,
                    line_callback=lambda _source, line: lines.append(line),
                    deadline=deadline,
                    follow=False,
                    tail_lines=10,
                )
                after = await get_client.get_bytes(
                    "/api/v1/namespaces/fixture-ns/pods/api-0",
                    deadline=time.monotonic() + 1.0,
                )

        assert result == transport.LogTransportResult(1, 1)
        assert lines == ["shared client line\n"]
        assert after.status == 200
        assert [request.path for request in server.requests] == [
            "/api/v1/namespaces/fixture-ns/pods/api-0",
            "/api/v1/namespaces/fixture-ns/pods/api-0/log",
            "/api/v1/namespaces/fixture-ns/pods/api-0",
        ]

    _run(scenario())


def test_configuration_and_source_validation_rejects_before_network(cert_files: tuple[Path, Path]) -> None:
    certfile, _keyfile = cert_files
    from kubernetes.aio import client as k8s_client

    def config(**kwargs: Any) -> Any:
        result = k8s_client.Configuration(host=kwargs.pop("host", "https://127.0.0.1:1"))
        result.ssl_ca_cert = str(certfile)
        result.api_key["BearerToken"] = "validation-token"
        result.api_key_prefix["BearerToken"] = "Bearer"
        for key, value in kwargs.items():
            setattr(result, key, value)
        return result

    base = _source()

    async def expect_config_error(**overrides: Any) -> None:
        parameters: dict[str, Any] = {
            "configuration": config(),
            "sources": [base],
            "revalidator": _noop_revalidator,
            "line_callback": lambda _source, _line: None,
            "deadline": time.monotonic() + 3.0,
            "follow": False,
            "timestamps": True,
            "tail_lines": 500,
            "since_time": None,
        }
        parameters.update(overrides)
        with pytest.raises(transport.K3sLogTransportConfigError):
            await transport.read_pod_logs(**parameters)

    async def scenario() -> None:
        await expect_config_error(sources=[_source(str(index)) for index in range(17)])
        await expect_config_error(sources=[base, base])
        await expect_config_error(sources=[base, _source(namespace="other-ns")])
        await expect_config_error(sources=[_source("BadPod")])
        await expect_config_error(sources=[_source("../bad")])
        await expect_config_error(sources=[_source(container="bad/name")])
        await expect_config_error(sources=[_source(service="bad service")])
        await expect_config_error(follow=1)
        await expect_config_error(timestamps=0)
        await expect_config_error(tail_lines=True)
        await expect_config_error(tail_lines=None)
        await expect_config_error(tail_lines=-1)
        await expect_config_error(tail_lines=5001)
        await expect_config_error(since_time="2026-01-01T00:00:00.5Z")
        await expect_config_error(since_time="2026-01-01T00:00:00+00:00")
        await expect_config_error(since_time="2026-02-30T00:00:00Z")
        await expect_config_error(since_time="2026-01-01T00:00:60Z")
        await expect_config_error(configuration=config(verify_ssl=False))
        await expect_config_error(configuration=config(host="http://127.0.0.1:1"))
        await expect_config_error(configuration=config(host="https://user:pass@127.0.0.1:1"))
        await expect_config_error(configuration=config(), api_client=object())
        await expect_config_error(revalidator=None)
        await expect_config_error(line_callback=None)
        await expect_config_error(deadline="tomorrow")
        await expect_config_error(http_client=object())
        await expect_config_error(configuration=config(assert_hostname=False))
        await expect_config_error(configuration=config(refresh_api_key_hook=lambda _config: None))
        await expect_config_error(configuration=config(proxy="http://127.0.0.1:2"))

        with pytest.raises(transport.K3sLogTimeoutError):
            await transport.read_pod_logs(
                configuration=config(),
                sources=[],
                revalidator=_noop_revalidator,
                line_callback=lambda _source, _line: None,
                deadline=time.monotonic() - 0.1,
            )
        empty = await transport.read_pod_logs(
            configuration=config(),
            sources=[],
            revalidator=_noop_revalidator,
            line_callback=lambda _source, _line: None,
            deadline=time.monotonic() + 3.0,
        )
        assert empty == transport.LogTransportResult(opened=0, completed=0)

    _run(scenario())


def test_invalid_utf8_and_callback_error_are_transport_errors(cert_files: tuple[Path, Path]) -> None:
    certfile, keyfile = cert_files

    async def scenario() -> None:
        requests_seen = 0

        async def handler(_request: RequestRecord, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal requests_seen
            requests_seen += 1
            body = b"bad \xff bytes\n" if requests_seen == 1 else b"valid line\n"
            writer.write(_http_response(200, body=body))
            await writer.drain()

        server = LoopbackServer(handler, certfile, keyfile)
        async with server:
            config = _configuration(server.port, ca=certfile)
            with pytest.raises(transport.K3sLogTransportError, match="invalid UTF-8"):
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, _line: None,
                    deadline=time.monotonic() + 3.0,
                    follow=False,
                    tail_lines=10,
                )
            with pytest.raises(transport.K3sLogTransportError, match="callback failed") as caught:
                await transport.read_pod_logs(
                    configuration=config,
                    sources=[_source()],
                    revalidator=_noop_revalidator,
                    line_callback=lambda _source, _line: (_ for _ in ()).throw(RuntimeError("boom")),
                    deadline=time.monotonic() + 3.0,
                    follow=False,
                    tail_lines=10,
                )
            assert isinstance(caught.value.__cause__, RuntimeError)

    _run(scenario())
