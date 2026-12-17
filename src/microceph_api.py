# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Client for MicroCeph's local REST API over its Unix control socket.

Every unit talks only to its own daemon on ``CONTROL_SOCKET``, so TLS private
keys stay in request bodies on the local host and never appear on a command
line or in logs.
"""

import http.client
import json
import logging
import socket
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CONTROL_SOCKET = Path("/var/snap/microceph/common/state/control.socket")

_QUERY_TIMEOUT = 30.0
# MicroCeph's Go client allows 7 minutes for RGW enable/update: pending
# recovery, activation, and verified rollback each take up to 2 minutes.
_ENABLE_RGW_TIMEOUT = 420.0
_DELETE_RGW_TIMEOUT = 120.0


class MicroCephAPIError(Exception):
    """Raised when a MicroCeph API call fails or returns an invalid response."""


class MicroCephAPIUnavailableError(MicroCephAPIError):
    """Raised when the MicroCeph socket is absent, unreachable, or times out."""


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 connection over a local Unix domain socket."""

    def __init__(self, socket_path: Path, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = str(socket_path)

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._socket_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


class MicroCephClient:
    """Minimal REST client for MicroCeph's local MicroCluster control socket."""

    def __init__(self, socket_path: Path | str = CONTROL_SOCKET) -> None:
        self._socket_path = Path(socket_path)

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = _QUERY_TIMEOUT,
        allow_not_found: bool = False,
    ) -> Any:
        encoded = json.dumps(body).encode() if body is not None else None
        headers = {"Connection": "close"}
        if encoded is not None:
            headers["Content-Type"] = "application/json"

        conn = _UnixHTTPConnection(self._socket_path, timeout=timeout)
        try:
            conn.request(method, path, body=encoded, headers=headers)
            response = conn.getresponse()
            status = response.status
            reason = response.reason
            raw = response.read()
        except (
            FileNotFoundError,
            ConnectionError,
            TimeoutError,
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
        ) as exc:
            raise MicroCephAPIUnavailableError(
                f"MicroCeph {method} {path} unavailable: {exc}"
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise MicroCephAPIError(f"MicroCeph {method} {path} failed: {exc}") from exc
        finally:
            conn.close()

        if status == 404 and allow_not_found:
            return None

        if not raw.strip():
            if status >= 400:
                raise MicroCephAPIError(
                    f"MicroCeph {method} {path} failed (HTTP {status}): {reason}"
                )
            return None

        try:
            envelope = json.loads(raw.decode())
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MicroCephAPIError(
                f"Invalid JSON from MicroCeph {method} {path} (HTTP {status}): {exc}"
            ) from exc

        if not isinstance(envelope, dict):
            raise MicroCephAPIError(f"Unexpected response from MicroCeph {method} {path}")

        if status >= 400 or envelope.get("type") == "error":
            detail = envelope.get("error") or reason
            raise MicroCephAPIError(f"MicroCeph {method} {path} failed (HTTP {status}): {detail}")

        return envelope.get("metadata")

    def capabilities(self) -> set[str]:
        """Return the capability markers advertised by this MicroCeph snap."""
        metadata = self._request("GET", "/1.0/cluster/capabilities", allow_not_found=True)
        if metadata is None:
            return set()
        if not isinstance(metadata, dict):
            raise MicroCephAPIError("Unexpected response for /1.0/cluster/capabilities")
        return {str(item) for item in metadata.get("supported") or []}

    def services(self) -> list[dict[str, Any]]:
        """Return every MicroCeph service record across the cluster."""
        metadata = self._request("GET", "/1.0/services")
        if metadata is None:
            return []
        if not isinstance(metadata, list):
            raise MicroCephAPIError("Unexpected response for /1.0/services")
        return [entry for entry in metadata if isinstance(entry, dict)]

    def has_rgw(self, member_name: str) -> bool:
        """Return True if MicroCeph's service records list RGW on ``member_name``."""
        return any(
            entry.get("service") == "rgw" and entry.get("location") == member_name
            for entry in self.services()
        )

    def enable_rgw(
        self,
        *,
        bind_address: str,
        port: int = 0,
        ssl_port: int = 0,
        ssl_certificate: str = "",
        ssl_private_key: str = "",
    ) -> None:
        """Enable or update the local RGW gateway synchronously.

        ``EnableService.Wait`` uses the JSON key ``"bool"`` in MicroCeph
        (``microceph/api/types/services.go``). Without ``"bool": true``,
        MicroCeph runs enablement in a background goroutine and returns 200
        before RGW starts or validates the certificate.
        """
        rgw_payload: dict[str, Any] = {}
        if bind_address:
            rgw_payload["BindAddress"] = bind_address
        if port:
            rgw_payload["Port"] = port
        if ssl_certificate or ssl_private_key:
            rgw_payload["SSLPort"] = ssl_port or 443
            rgw_payload["SSLCertificate"] = ssl_certificate
            rgw_payload["SSLPrivateKey"] = ssl_private_key

        logger.info(
            "Applying MicroCeph RGW frontend on %s (port=%s, ssl_port=%s)",
            bind_address or "*",
            port,
            rgw_payload.get("SSLPort", 0),
        )
        # Never log the request body: it carries the base64 TLS private key.
        self._request(
            "PUT",
            "/1.0/services/rgw",
            body={
                "name": "rgw",
                "bool": True,
                "payload": json.dumps(rgw_payload, sort_keys=True),
            },
            timeout=_ENABLE_RGW_TIMEOUT,
        )

    def disable_rgw(self) -> None:
        """Disable and remove the local RGW service."""
        logger.info("Disabling local MicroCeph RGW service")
        self._request("DELETE", "/1.0/services/rgw", timeout=_DELETE_RGW_TIMEOUT)
