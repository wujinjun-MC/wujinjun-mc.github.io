#!/usr/bin/env python3
"""Dependency-free visitor counter API.

The service exposes three small endpoints behind a reverse proxy:

    GET  /api/stats   current counters for the requesting site origin
    POST /api/hit     count one page load and return the updated counters
    GET  /healthz     liveness probe (restricted to loopback by nginx)

Site separation is based on the request ``Origin`` header, with a strict
allowlist. No cookies are used; visitors are deduplicated with an HMAC of
network metadata that is never stored in raw form. TLS, rate limiting, and
request size limits at the edge belong to nginx (see deploy/).
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import signal
import socket
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

from config import (
    Config,
    ConfigError,
    describe_config,
    load_config,
    load_or_create_salt,
    normalize_origin,
)
from store import StoreError, VisitsStore

LOGGER = logging.getLogger("wujinjunmc-ghio-visits.server")

MAX_BODY_BYTES = 1024
REQUEST_TIMEOUT_SECONDS = 15
DEFAULT_LOG_LEVEL = "INFO"


def parse_request_origin(
    headers: Any,
) -> Optional[Tuple[str, Optional[str]]]:
    """Resolve the site origin from Origin or Referer.

    Returns ``(normalized_origin, raw_origin_header)``. ``raw_origin_header`` is
    only set when the request carried an ``Origin`` header, because that is the
    value CORS response headers must echo exactly.
    """

    raw_origin = headers.get("Origin")
    if raw_origin:
        try:
            return normalize_origin(raw_origin), raw_origin
        except ConfigError:
            return None

    referer = headers.get("Referer")
    if not referer:
        return None
    try:
        parsed = urlsplit(referer.strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    try:
        return normalize_origin("{}://{}".format(parsed.scheme, parsed.netloc)), None
    except ConfigError:
        return None


class VisitsHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the counter API."""

    server_version = "visits-counter"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = REQUEST_TIMEOUT_SECONDS

    def version_string(self) -> str:
        return self.server_version

    # --------------------------------------------------------------- utilities

    @property
    def app_config(self) -> Config:
        return self.server.config  # type: ignore[attr-defined]

    @property
    def store(self) -> VisitsStore:
        return self.server.store  # type: ignore[attr-defined]

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        try:
            path = urlsplit(self.path).path
        except (AttributeError, ValueError):
            path = self.path
        LOGGER.info(
            "%s %s -> %s origin=%s",
            self.command,
            path,
            code,
            getattr(self, "_log_origin", "-"),
        )

    def log_message(self, fmt: str, *args: Any) -> None:
        # Protocol-level messages can contain client input; keep them at debug.
        LOGGER.debug(fmt, *args)

    def _resolve_origin(self) -> Tuple[Optional[str], Optional[str]]:
        resolved = parse_request_origin(self.headers)
        if resolved is None:
            self._log_origin = "-"
            return None, None
        normalized, raw_origin = resolved
        if normalized not in self.app_config.allowed_origins:
            self._log_origin = normalized
            return None, raw_origin
        self._log_origin = normalized
        return normalized, raw_origin

    def _client_ip(self) -> str:
        config = self.app_config
        if config.trust_proxy:
            candidate = self.headers.get("X-Real-IP")
            if not candidate:
                forwarded = self.headers.get("X-Forwarded-For")
                if forwarded:
                    candidate = forwarded.split(",")[0]
            if candidate:
                try:
                    return str(ipaddress.ip_address(candidate.strip()))
                except ValueError:
                    pass
        return self.client_address[0]

    def _user_agent(self) -> str:
        return self.headers.get("User-Agent", "")

    # ---------------------------------------------------------------- responses

    def _send_json(
        self,
        status: int,
        payload: Dict[str, Any],
        raw_origin: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if raw_origin:
            self.send_header("Access-Control-Allow-Origin", raw_origin)
            self.send_header("Vary", "Origin")
        if extra_headers:
            for name, value in extra_headers.items():
                self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_error_json(
        self,
        status: int,
        code: str,
        raw_origin: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self._send_json(
            status,
            {"ok": False, "error": code},
            raw_origin=raw_origin,
            extra_headers=extra_headers,
        )

    def _send_preflight(self, raw_origin: str) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", raw_origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _read_body(self, raw_origin: Optional[str]) -> bool:
        """Drain and validate the optional request body.

        Returns False when an error response was already sent.
        """

        raw_length = self.headers.get("Content-Length")
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._send_error_json(400, "bad_request", raw_origin)
            return False
        if raw_length is None:
            return True
        try:
            length = int(raw_length)
        except ValueError:
            self.close_connection = True
            self._send_error_json(400, "bad_request", raw_origin)
            return False
        if length < 0 or length > MAX_BODY_BYTES:
            self.close_connection = True
            self._send_error_json(413, "payload_too_large", raw_origin)
            return False
        if length:
            data = self.rfile.read(length)
            if len(data) < length:
                self.close_connection = True
                self._send_error_json(400, "bad_request", raw_origin)
                return False
        return True

    # ------------------------------------------------------------------ routing

    def do_OPTIONS(self) -> None:  # noqa: N802 - required by http.server
        origin, raw_origin = self._resolve_origin()
        if origin is None or raw_origin is None:
            self._send_error_json(403, "origin_not_allowed")
            return
        self._send_preflight(raw_origin)

    def do_GET(self) -> None:  # noqa: N802 - required by http.server
        try:
            path = urlsplit(self.path).path
        except ValueError:
            self._send_error_json(400, "bad_request")
            return

        if path == "/healthz":
            healthy = self.store.health()
            self._send_json(
                200 if healthy else 503,
                {"ok": healthy, "schemaVersion": 1},
            )
            return

        origin, raw_origin = self._resolve_origin()
        if origin is None:
            self._send_error_json(403, "origin_not_allowed")
            return

        try:
            if path == "/api/stats":
                self._send_json(200, self.store.snapshot(origin), raw_origin)
                return
            if path == "/api/hit":
                self._send_error_json(
                    405,
                    "method_not_allowed",
                    raw_origin,
                    {"Allow": "POST"},
                )
                return
            self._send_error_json(404, "not_found", raw_origin)
        except Exception:
            self._handle_internal_error(raw_origin)

    def do_POST(self) -> None:  # noqa: N802 - required by http.server
        try:
            path = urlsplit(self.path).path
        except ValueError:
            self._send_error_json(400, "bad_request")
            return

        # Drain the optional body before any early response so keep-alive
        # connections are not desynchronized by unread bytes.
        origin, raw_origin = self._resolve_origin()
        cors_origin = raw_origin if origin is not None else None
        if not self._read_body(cors_origin):
            return

        if origin is None:
            self._send_error_json(403, "origin_not_allowed")
            return

        try:
            if path != "/api/hit":
                if path == "/api/stats":
                    self._send_error_json(
                        405,
                        "method_not_allowed",
                        raw_origin,
                        {"Allow": "GET"},
                    )
                else:
                    self._send_error_json(404, "not_found", raw_origin)
                return

            snapshot = self.store.record(
                origin, self._client_ip(), self._user_agent()
            )
            self._send_json(200, snapshot, raw_origin)
        except Exception:
            self._handle_internal_error(raw_origin)

    def _reject_method(self) -> None:
        origin, raw_origin = self._resolve_origin()
        if origin is None:
            self._send_error_json(403, "origin_not_allowed")
            return
        self._send_error_json(
            405,
            "method_not_allowed",
            raw_origin,
            {"Allow": "GET, POST, OPTIONS"},
        )

    def do_PUT(self) -> None:  # noqa: N802 - required by http.server
        self._reject_method()

    def do_PATCH(self) -> None:  # noqa: N802 - required by http.server
        self._reject_method()

    def do_DELETE(self) -> None:  # noqa: N802 - required by http.server
        self._reject_method()

    def _handle_internal_error(self, raw_origin: Optional[str]) -> None:
        LOGGER.error("unhandled request failure:\n%s", traceback.format_exc())
        try:
            self._send_error_json(500, "internal_error", raw_origin)
        except (BrokenPipeError, ConnectionResetError):
            pass


class VisitsHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    address_family = socket.AF_INET


def create_server(config: Config, store: VisitsStore) -> VisitsHTTPServer:
    """Create (but do not start) the HTTP server."""

    server_class: Any = VisitsHTTPServer
    if ":" in config.bind:
        class IPv6VisitsHTTPServer(VisitsHTTPServer):
            address_family = socket.AF_INET6

        server_class = IPv6VisitsHTTPServer

    server = server_class((config.bind, config.port), VisitsHandler)
    server.config = config
    server.store = store
    return server


def _configure_logging() -> None:
    level_name = os.environ.get("VISITS_LOG_LEVEL", DEFAULT_LOG_LEVEL).upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Dependency-free visitor counter API."
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="validate configuration and exit without starting the server",
    )
    args = parser.parse_args(argv)

    _configure_logging()

    try:
        config = load_config()
    except ConfigError as exc:
        print("configuration error: {}".format(exc), file=sys.stderr)
        return 2

    if args.check_config:
        print(describe_config(config))
        return 0

    try:
        salt = load_or_create_salt(config.salt_file)
        store = VisitsStore(
            config.data_dir,
            salt,
            retention_days=config.retention_days,
            max_unique_hashes=config.max_unique_hashes,
        )
    except (ConfigError, StoreError, OSError) as exc:
        print("startup error: {}".format(exc), file=sys.stderr)
        return 1

    try:
        server = create_server(config, store)
    except OSError as exc:
        store.close()
        print("startup error: cannot bind: {}".format(exc), file=sys.stderr)
        return 1

    def stop(signum: int, _frame: Any) -> None:
        LOGGER.info("received signal %s; shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    LOGGER.info(
        "visitor counter listening on http://%s:%s (origins: %s)",
        config.bind,
        config.port,
        ", ".join(sorted(config.allowed_origins)),
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
