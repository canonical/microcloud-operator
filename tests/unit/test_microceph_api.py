# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for MicroCeph's Unix-socket REST API client."""

import http.server
import json
import logging
import socketserver
import threading
from pathlib import Path
from typing import Any

import pytest

from microceph_api import (
    MicroCephAPIError,
    MicroCephAPIUnavailableError,
    MicroCephClient,
)


class _UnixHTTPServer(socketserver.UnixStreamServer):
    allow_reuse_address = True


class _FakeMicroCephServer:
    """Minimal HTTP/1.1 server over a temp Unix socket for protocol tests."""

    def __init__(self, socket_path: Path) -> None:
        self.socket_path = socket_path
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.responses: dict[tuple[str, str], tuple[int, dict[str, Any] | str]] = {}
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw.decode()) if raw else None
                parent.requests.append((self.command, self.path, body))
                status, payload = parent.responses.get(
                    (self.command, self.path),
                    (404, {"type": "error", "error_code": 404, "error": "not found"}),
                )
                encoded = (
                    payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
                )
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            do_GET = _handle
            do_PUT = _handle
            do_DELETE = _handle

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self._server = _UnixHTTPServer(str(socket_path), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def server(tmp_path: Path):
    srv = _FakeMicroCephServer(tmp_path / "control.socket")
    try:
        yield srv
    finally:
        srv.close()


class TestMicroCephClient:
    def test_capabilities_returns_supported_set_and_treats_404_as_empty(
        self, server: _FakeMicroCephServer
    ):
        client = MicroCephClient(server.socket_path)
        # Older MicroCeph without /1.0/cluster/capabilities returns 404.
        assert client.capabilities() == set()

        server.responses[("GET", "/1.0/cluster/capabilities")] = (
            200,
            {
                "type": "sync",
                "status_code": 200,
                "metadata": {"supported": ["placement-rgw", "rgw-bind-address"]},
            },
        )
        assert client.capabilities() == {"placement-rgw", "rgw-bind-address"}

    def test_has_rgw_matches_service_and_member_location(self, server: _FakeMicroCephServer):
        server.responses[("GET", "/1.0/services")] = (
            200,
            {
                "type": "sync",
                "status_code": 200,
                "metadata": [
                    {"service": "mon", "location": "node-1"},
                    {"service": "rgw", "location": "node-2"},
                ],
            },
        )
        client = MicroCephClient(server.socket_path)
        assert not client.has_rgw("node-1")
        assert client.has_rgw("node-2")

    def test_enable_rgw_sends_sync_bool_flag_and_never_logs_private_key(
        self, server: _FakeMicroCephServer, caplog: pytest.LogCaptureFixture
    ):
        server.responses[("PUT", "/1.0/services/rgw")] = (
            200,
            {"type": "sync", "status_code": 200, "metadata": None},
        )
        secret_key = "SUPER_SECRET_PRIVATE_KEY_B64"
        client = MicroCephClient(server.socket_path)
        with caplog.at_level(logging.DEBUG, logger="microceph_api"):
            client.enable_rgw(
                bind_address="fd00:400::10",
                port=80,
                ssl_port=443,
                ssl_certificate="CERT_B64",
                ssl_private_key=secret_key,
            )

        assert len(server.requests) == 1
        method, path, body = server.requests[0]
        assert (method, path) == ("PUT", "/1.0/services/rgw")
        assert body is not None
        assert body["name"] == "rgw"
        assert body["bool"] is True
        inner = json.loads(body["payload"])
        assert inner == {
            "BindAddress": "fd00:400::10",
            "Port": 80,
            "SSLPort": 443,
            "SSLCertificate": "CERT_B64",
            "SSLPrivateKey": secret_key,
        }
        assert secret_key not in caplog.text

    def test_disable_rgw_and_error_envelopes(self, server: _FakeMicroCephServer):
        server.responses[("DELETE", "/1.0/services/rgw")] = (
            200,
            {"type": "sync", "status_code": 200, "metadata": {}},
        )
        client = MicroCephClient(server.socket_path)
        client.disable_rgw()
        assert server.requests[-1] == ("DELETE", "/1.0/services/rgw", None)

        server.responses[("PUT", "/1.0/services/rgw")] = (
            400,
            {"type": "error", "error_code": 400, "error": "invalid TLS pair"},
        )
        with pytest.raises(MicroCephAPIError, match="invalid TLS pair") as exc_info:
            client.enable_rgw(bind_address="10.0.0.1", port=80)
        assert not isinstance(exc_info.value, MicroCephAPIUnavailableError)

        # MicroCluster can also return an error envelope inside HTTP 200.
        server.responses[("DELETE", "/1.0/services/rgw")] = (
            200,
            {"type": "error", "error_code": 500, "error": "rgw busy"},
        )
        with pytest.raises(MicroCephAPIError, match="rgw busy"):
            client.disable_rgw()

    def test_missing_socket_raises_unavailable(self, tmp_path: Path):
        client = MicroCephClient(tmp_path / "missing.socket")
        with pytest.raises(MicroCephAPIUnavailableError):
            client.capabilities()
