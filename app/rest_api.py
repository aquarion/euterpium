# rest_api.py — Local REST API server for Euterpium
#
# By default, listens on http://127.0.0.1:43174/api
# The port is configurable via [rest_api] port in euterpium.ini.
# A machine-readable description is served at /api/swagger.json; /api/ renders
# it with Swagger UI loaded in the browser from a pinned, SRI-checked CDN URL
# (static summary fallback).
#
# Built on the standard library (http.server) rather than Flask/flask-restx:
# the API is five tiny endpoints, and the web framework stack cost far more
# memory than the endpoints needed.

import hmac
import html
import json
import logging
import os
import re
import socket
import sys
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import game_detector

logger = logging.getLogger(__name__)

HOST = "127.0.0.1"
API_PREFIX = "/api"
MAX_BODY_BYTES = 64 * 1024
REQUEST_TIMEOUT_SECONDS = 10
# Bind retries: 5 attempts, waiting 0.25, 0.5, 1, 2 s between them (3.75 s worst case)
BIND_ATTEMPTS = 5
BIND_RETRY_BASE_DELAY = 0.25

# Swagger UI is loaded by the browser from a CDN at the exact version recorded in
# swagger_ui_assets.json, with Subresource Integrity hashes (written by
# tools/pin_swagger_ui.py and bundled at release). Nothing is loaded in this process.
SWAGGER_ASSETS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "swagger_ui_assets.json"
)

# ── Request schemas ───────────────────────────────────────────────────────────
#
# Constraints live here, not in handler code (see AGENTS.md "Validation
# principle"). `required` only enforces key presence, so string fields that
# must be non-empty also carry `pattern=r"\S+"` (at least one non-whitespace
# character). The same table drives validation and the swagger.json output.

# Reachable without a token so users can discover how to authenticate (exact paths only).
_PUBLIC_PATHS = frozenset({API_PREFIX, API_PREFIX + "/", f"{API_PREFIX}/swagger.json"})

# Types validate_payload understands; a schema using any other type would be skipped silently.
SUPPORTED_TYPES = frozenset({"string", "integer"})

GAME_START_SCHEMA: dict[str, dict] = {
    "process": {
        "type": "string",
        "required": True,
        "pattern": r"\S+",
        "description": "Executable filename (e.g. witcher3.exe)",
        "example": "witcher3.exe",
    },
    "name": {
        "type": "string",
        "required": True,
        "pattern": r"\S+",
        "description": "Human-readable game name",
        "example": "The Witcher 3",
    },
    "pid": {
        "type": "integer",
        "required": False,
        "nullable": True,  # the Playnite plugin sends "pid": null when it can't resolve one
        "description": "Process ID for stale-entry detection (optional)",
        "example": 1234,
    },
}


def validate_payload(payload, schema: Mapping[str, Mapping]) -> list[str]:
    """Return a list of human-readable problems with `payload` (empty if valid)."""
    if not isinstance(payload, dict):
        return ["payload must be a JSON object"]
    errors = []
    for field, spec in schema.items():
        if field not in payload:
            if spec.get("required"):
                errors.append(f"'{field}' is a required property")
            continue
        value = payload[field]
        if value is None and spec.get("nullable"):
            continue
        kind = spec["type"]
        if kind == "string":
            if not isinstance(value, str):
                errors.append(f"'{field}' must be a string")
            elif "pattern" in spec and not re.search(spec["pattern"], value):
                errors.append(f"'{field}' does not match pattern {spec['pattern']!r}")
        elif kind == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append(f"'{field}' must be an integer")
    return errors


def _build_now_playing_payload(tracker) -> dict | None:
    """Build the payload dict that would be sent to the external API."""
    with tracker._last_track_lock:
        last = tracker.last_track
    if not last:
        return None
    payload = {k: v for k, v in last.items() if not k.startswith("_")}
    game = last.get("_game")
    if game:
        payload["game"] = game
    return payload


def _swagger_property(spec: Mapping) -> dict:
    """The public (documented) subset of a schema field; Swagger 2.0 spells nullable x-nullable."""
    prop = {k: v for k, v in spec.items() if k in ("type", "pattern", "description", "example")}
    if spec.get("nullable"):
        prop["x-nullable"] = True
    return prop


def _swagger_spec(auth_required: bool) -> dict:
    """OpenAPI 2.0 description generated from the schemas above."""
    message = {"type": "object", "properties": {"message": {"type": "string"}}}
    spec = {
        "swagger": "2.0",
        "info": {
            "title": "Euterpium API",
            "version": "1.0",
            "description": "Local REST interface for Euterpium music fingerprinting.",
        },
        "basePath": API_PREFIX,
        "consumes": ["application/json"],
        "produces": ["application/json"],
        "paths": {
            "/status": {
                "get": {
                    "summary": "Return current tracker status and last detected track.",
                    "responses": {"200": {"description": "Success"}},
                }
            },
            "/now-playing": {
                "get": {
                    "summary": "Return the payload that would be posted to the external API.",
                    "responses": {"200": {"description": "Success"}},
                }
            },
            "/fingerprint/now": {
                "post": {
                    "summary": "Execute an immediate fingerprint "
                    "(like the 'Fingerprint Now' button).",
                    "responses": {"202": {"description": "Accepted", "schema": message}},
                }
            },
            "/game/start": {
                "post": {
                    "summary": "Notify Euterpium that a game has started. "
                    "Begins game-audio fingerprinting.",
                    "parameters": [
                        {
                            "in": "body",
                            "name": "payload",
                            "required": True,
                            "schema": {
                                "type": "object",
                                "required": [
                                    k for k, v in GAME_START_SCHEMA.items() if v["required"]
                                ],
                                "properties": {
                                    k: _swagger_property(v) for k, v in GAME_START_SCHEMA.items()
                                },
                            },
                        }
                    ],
                    "responses": {
                        "200": {"description": "Success", "schema": message},
                        "400": {"description": "Input payload validation failed"},
                    },
                }
            },
            "/game/stop": {
                "post": {
                    "summary": "Notify Euterpium that the current game has stopped.",
                    "responses": {"200": {"description": "Success", "schema": message}},
                }
            },
        },
    }
    if auth_required:
        spec["securityDefinitions"] = {
            "Bearer": {
                "type": "apiKey",
                "in": "header",
                "name": "Authorization",
                "description": "Enter: Bearer <token> — token is the key value in "
                "[rest_api] in euterpium.ini",
            }
        }
        spec["security"] = [{"Bearer": []}]
    return spec


_SRI_RE = re.compile(r"sha256-[A-Za-z0-9+/]{43}=")


def _load_swagger_assets() -> dict | None:
    """Return the pinned Swagger UI assets, or None if they are missing or incomplete.

    Without integrity hashes the page never loads third-party script.
    """
    try:
        with open(SWAGGER_ASSETS_PATH, encoding="utf-8") as f:
            assets = json.load(f)
        files = assets["files"]
        if not (
            re.fullmatch(r"\d+\.\d+\.\d+", assets["version"])
            and assets["base"]
            == f"https://cdn.jsdelivr.net/npm/swagger-ui@{assets['version']}/dist/"
            and all(_SRI_RE.fullmatch(files[n]) for n in ("swagger-ui.css", "swagger-ui-bundle.js"))
        ):
            raise ValueError("unexpected swagger_ui_assets.json contents")
        return assets
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        logger.warning("Swagger UI assets unavailable (%s) — serving the static docs page", e)
        return None


def _docs_page(auth_required: bool) -> str:
    spec = _swagger_spec(auth_required)
    rows = []
    for path, methods in spec["paths"].items():
        for method, op in methods.items():
            rows.append(
                f"<tr><td><code>{method.upper()}</code></td>"
                f"<td><code>{html.escape(API_PREFIX + path)}</code></td>"
                f"<td>{html.escape(op['summary'])}</td></tr>"
            )
    auth_note = (
        "<p>Send <code>Authorization: Bearer &lt;token&gt;</code> — the token is the "
        "<code>key</code> value in <code>[rest_api]</code> in euterpium.ini.</p>"
        if auth_required
        else ""
    )
    assets = _load_swagger_assets()
    css_tag = script_tag = ""
    if assets:
        base = html.escape(assets["base"], quote=True)
        files = {k: html.escape(v, quote=True) for k, v in assets["files"].items()}
        css_tag = (
            f"<link rel='stylesheet' href='{base}swagger-ui.css' "
            f"integrity='{files['swagger-ui.css']}' crossorigin='anonymous'>"
        )
        # Swagger UI runs in the user's browser, not in this process. If the CDN is
        # unreachable (or the hash does not match) the static summary stays on screen.
        script_tag = (
            f"<script src='{base}swagger-ui-bundle.js' "
            f"integrity='{files['swagger-ui-bundle.js']}' crossorigin='anonymous'></script>"
            "<script>if (window.SwaggerUIBundle) "
            f"SwaggerUIBundle({{url: '{API_PREFIX}/swagger.json', dom_id: '#swagger-ui'}});"
            "</script>"
        )
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>Euterpium API</title>{css_tag}"
        "</head><body><div id='swagger-ui'>"
        "<h1>Euterpium API</h1>"
        "<p>Local REST interface for Euterpium music fingerprinting. "
        f"Machine-readable spec: <a href='{API_PREFIX}/swagger.json'>swagger.json</a>.</p>"
        f"{auth_note}<table border='1' cellpadding='6'>" + "".join(rows) + "</table></div>"
        f"{script_tag}</body></html>"
    )


class RestApp:
    """Transport-independent request handling for the Euterpium REST API."""

    def __init__(self, tracker):
        self.tracker = tracker
        self.api_key = config.get_rest_api_key()

    @staticmethod
    def _is_public(path: str) -> bool:
        return path in _PUBLIC_PATHS

    def _authorised(self, path: str, headers: Mapping[str, str]) -> bool:
        if not self.api_key or self._is_public(path):
            return True
        supplied = headers.get("Authorization", "")
        return hmac.compare_digest(supplied.encode(), f"Bearer {self.api_key}".encode())

    def handle(self, method: str, path: str, headers: Mapping[str, str], body: bytes = b""):
        """Return (status, content_type, body_bytes)."""
        path = path.split("?", 1)[0]
        if not self._authorised(path, headers):
            return self._json(401, {"message": "Unauthorized"})

        if method == "GET" and path in (API_PREFIX, API_PREFIX + "/"):
            return 200, "text/html; charset=utf-8", _docs_page(bool(self.api_key)).encode()
        if method == "GET" and path == f"{API_PREFIX}/swagger.json":
            return self._json(200, _swagger_spec(bool(self.api_key)))

        routes = {
            ("GET", "/status"): self._status,
            ("GET", "/now-playing"): self._now_playing,
            ("POST", "/fingerprint/now"): self._fingerprint_now,
            ("POST", "/game/start"): lambda: self._game_start(body),
            ("POST", "/game/stop"): self._game_stop,
        }
        if not path.startswith(API_PREFIX + "/"):
            return self._json(404, {"message": "Not found"})
        route = path[len(API_PREFIX) :]
        route_handler = routes.get((method, route))
        if route_handler is not None:
            return route_handler()
        if any(r == route for _, r in routes):
            return self._json(405, {"message": "Method not allowed"})
        return self._json(404, {"message": "Not found"})

    # ── Endpoints ─────────────────────────────────────────────────────────

    def _status(self):
        return self._json(
            200,
            {
                "listening": self.tracker.is_running,
                "last_track": _build_now_playing_payload(self.tracker),
            },
        )

    def _now_playing(self):
        return self._json(200, {"payload": _build_now_playing_payload(self.tracker)})

    def _fingerprint_now(self):
        self.tracker.force_fingerprint()
        return self._json(202, {"message": "Fingerprint triggered"})

    def _game_start(self, body: bytes):
        try:
            data = json.loads(body or b"null")
        except (ValueError, RecursionError):  # bad JSON/UTF-8, or absurdly nested JSON
            return self._json(
                400, {"message": "Input payload validation failed", "errors": ["invalid JSON"]}
            )
        errors = validate_payload(data, GAME_START_SCHEMA)
        if errors:
            return self._json(400, {"message": "Input payload validation failed", "errors": errors})
        pid = data.get("pid")
        if pid is not None and pid < 1:
            pid = None
        game_detector.set_current_game(process=data["process"], name=data["name"], pid=pid)
        return self._json(200, {"message": f"Game started: {data['name']}"})

    def _game_stop(self):
        game_detector.clear_current_game()
        return self._json(200, {"message": "Game stopped"})

    @staticmethod
    def _json(status: int, payload) -> tuple[int, str, bytes]:
        return status, "application/json", json.dumps(payload).encode()


def create_app(tracker) -> RestApp:
    """Create the request handler for the REST API (reads the API key from config now)."""
    return RestApp(tracker)


def _make_handler(app: RestApp):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Euterpium"
        timeout = REQUEST_TIMEOUT_SECONDS  # a stalled client must not pin a thread forever

        def _read_request(self) -> tuple[int, str, bytes]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0:
                    raise ValueError("negative Content-Length")
            except ValueError:
                return RestApp._json(400, {"message": "Invalid Content-Length"})
            if length > MAX_BODY_BYTES:
                return RestApp._json(413, {"message": "Payload too large"})
            try:
                data = self.rfile.read(length) if length > 0 else b""
            except TimeoutError:
                return RestApp._json(408, {"message": "Request timed out"})
            if len(data) < length:
                return RestApp._json(400, {"message": "Request body truncated"})
            return app.handle(self.command, self.path, self.headers, data)

        def _dispatch(self):
            try:
                status, ctype, body = self._read_request()
            except Exception:
                logger.exception("REST API: %s %s failed", self.command, self.path)
                status, ctype, body = RestApp._json(500, {"message": "Internal error"})
            try:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                logger.debug("REST API: client went away before the response was sent")

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _dispatch

        def log_message(self, fmt, *args):
            logger.debug("REST API: " + fmt, *args)

    return Handler


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    # http.server defaults to SO_REUSEADDR, which on Windows lets a second process bind a
    # port that is already being listened on — it "starts" fine while another instance
    # (e.g. the installed app) keeps receiving the traffic. Windows needs the opposite:
    # an exclusive bind, so a taken port fails loudly. POSIX keeps SO_REUSEADDR (quick
    # restarts), where it does not allow two listeners.
    # Must stay False on Windows: setting both options makes the second setsockopt fail
    # (WSAEINVAL). A property, not a class attribute, so it is evaluated at bind time.
    @property
    def allow_reuse_address(self) -> bool:
        return sys.platform != "win32"

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _serve(server: ThreadingHTTPServer) -> None:
    try:
        server.serve_forever()
    except Exception:
        logger.exception("REST API server stopped unexpectedly")
    finally:
        server.server_close()


def _bind_with_retry(
    port: int,
    handler,
    attempts: int = BIND_ATTEMPTS,
    base_delay: float = BIND_RETRY_BASE_DELAY,
    sleep=None,
) -> "_Server":
    """Bind the server, retrying briefly with exponential backoff.

    An exclusive bind (Windows) can be refused for a short while after a quick
    restart, while the previous instance's connections are still closing. Retrying
    covers that; a port genuinely held by another process still fails, after about
    `base_delay * (2 ** (attempts - 1) - 1)` seconds in total. Raises the last OSError.
    """
    sleep = sleep or time.sleep  # resolved at call time so tests can patch time.sleep
    for attempt in range(1, attempts + 1):
        try:
            return _Server((HOST, port), handler)
        except OSError as e:
            if attempt == attempts:
                raise
            delay = base_delay * 2 ** (attempt - 1)
            logger.warning(
                "REST API could not bind port %d (%s); retrying in %.2fs (%d/%d)",
                port,
                e,
                delay,
                attempt,
                attempts - 1,
            )
            sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def start_server(tracker) -> threading.Thread | None:
    """Start the REST API server in a background daemon thread.

    Reads enabled/port from config at call time. Returns None if it is disabled or
    could not bind its port (the failure is logged), so callers can tell the user.
    """
    if not config.get_rest_api_enabled():
        logger.info("REST API is disabled in config — not starting")
        return None
    port = config.get_rest_api_port()
    try:
        # Bind here, not in the thread, so a port clash is reported to the caller.
        server = _bind_with_retry(port, _make_handler(create_app(tracker)))
    except OSError as e:
        logger.error("REST API failed to start on port %d: %s", port, e)
        return None
    t = threading.Thread(target=_serve, args=(server,), daemon=True, name="rest-api")
    t.start()
    logger.info("REST API listening on http://%s:%d/api/", HOST, port)
    return t
