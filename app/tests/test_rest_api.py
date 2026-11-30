# tests/test_rest_api.py — REST API endpoint tests

import json as _json
import threading
from unittest.mock import MagicMock, patch

import pytest

import config
import game_detector
from rest_api import create_app

_TEST_KEY = "not-a-real-key"  # noqa: S105 — not a secret, just a test fixture value


@pytest.fixture(autouse=True)
def reset_api_game():
    """Ensure the in-memory game state is cleared between tests."""
    game_detector.clear_current_game()
    yield
    game_detector.clear_current_game()


@pytest.fixture(autouse=True)
def no_auth(monkeypatch):
    """Disable bearer-token auth for all tests that don't specifically test it."""
    monkeypatch.setattr(config, "get_rest_api_key", lambda: "")


def _make_tracker(is_running=True, last_track=None):
    tracker = MagicMock()
    tracker.is_running = is_running
    tracker.last_track = last_track
    # Use a real Lock so the context manager in _build_now_playing_payload behaves
    # correctly — MagicMock.__exit__ is truthy and would suppress exceptions.
    tracker._last_track_lock = threading.Lock()
    return tracker


class _Client:
    """Minimal test client over RestApp.handle(), mimicking the Flask client's shape."""

    def __init__(self, app):
        self._app = app

    def _call(self, method, path, json=None, headers=None, data=None):
        body = b"" if json is None and data is None else (data or _json.dumps(json).encode())
        status, ctype, payload = self._app.handle(method, path, headers or {}, body)
        return _Response(status, ctype, payload)

    def get(self, path, headers=None):
        return self._call("GET", path, headers=headers)

    def post(self, path, json=None, headers=None, data=None):
        return self._call("POST", path, json=json, headers=headers, data=data)


class _Response:
    def __init__(self, status_code, content_type, data):
        self.status_code = status_code
        self.content_type = content_type
        self.data = data

    def get_json(self):
        return _json.loads(self.data)


def _client_for(tracker):
    return _Client(create_app(tracker))


@pytest.fixture
def client(request):
    """Return a test client.  Accepts an optional tracker via indirect."""
    return _client_for(getattr(request, "param", None) or _make_tracker())


# ── GET /api/status ───────────────────────────────────────────────────────────


def test_status_running_no_track(client):
    resp = client.get("/api/status")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["listening"] is True
    assert data["last_track"] is None


@pytest.fixture
def client_with_track():
    tracker = _make_tracker(
        is_running=True,
        last_track={
            "source": "acrcloud",
            "title": "Freebird",
            "artist": "Lynyrd Skynyrd",
            "_game": {"process": "game.exe", "display_name": "My Game"},
        },
    )
    return _client_for(tracker)


def test_status_includes_last_track(client_with_track):
    resp = client_with_track.get("/api/status")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["listening"] is True
    track = data["last_track"]
    assert track["title"] == "Freebird"
    assert track["artist"] == "Lynyrd Skynyrd"
    assert track["game"] == {"process": "game.exe", "display_name": "My Game"}
    assert "_game" not in track


def test_status_not_running():
    tracker = _make_tracker(is_running=False)
    c = _client_for(tracker)
    resp = c.get("/api/status")
    assert resp.status_code == 200
    assert resp.get_json()["listening"] is False


# ── GET /api/now-playing ──────────────────────────────────────────────────────


def test_now_playing_nothing_playing(client):
    resp = client.get("/api/now-playing")
    assert resp.status_code == 200
    assert resp.get_json()["payload"] is None


def test_now_playing_returns_payload(client_with_track):
    resp = client_with_track.get("/api/now-playing")
    assert resp.status_code == 200
    payload = resp.get_json()["payload"]
    assert payload["title"] == "Freebird"
    assert payload["game"]["display_name"] == "My Game"
    assert "_game" not in payload


def test_now_playing_no_game_in_payload():
    tracker = _make_tracker(
        last_track={"source": "smtc", "title": "Changes", "artist": "David Bowie"}
    )
    c = _client_for(tracker)
    resp = c.get("/api/now-playing")
    assert resp.status_code == 200
    payload = resp.get_json()["payload"]
    assert payload["title"] == "Changes"
    assert "game" not in payload


# ── POST /api/fingerprint/now ─────────────────────────────────────────────────


def test_fingerprint_now_triggers_force_fingerprint(client):
    resp = client.post("/api/fingerprint/now")
    assert resp.status_code == 202


def test_fingerprint_now_calls_tracker(client):
    tracker = _make_tracker()
    c = _client_for(tracker)
    c.post("/api/fingerprint/now")
    tracker.force_fingerprint.assert_called_once()


def test_fingerprint_now_returns_message(client):
    data = client.post("/api/fingerprint/now").get_json()
    assert "message" in data


# ── POST /api/game/start ──────────────────────────────────────────────────────


def test_game_start_sets_current_game(client):
    resp = client.post(
        "/api/game/start",
        json={"process": "witcher3.exe", "name": "The Witcher 3"},
    )
    assert resp.status_code == 200
    game = game_detector.get_running_game()
    assert game is not None
    assert game["process"] == "witcher3.exe"
    assert game["display_name"] == "The Witcher 3"


def test_game_start_accepts_pid(client):
    with patch("psutil.pid_exists", return_value=True):
        resp = client.post(
            "/api/game/start",
            json={"process": "bg3.exe", "name": "Baldur's Gate 3", "pid": 9999},
        )
        assert resp.status_code == 200
        game = game_detector.get_running_game()
    assert game["process"] == "bg3.exe"


def test_game_start_normalises_process_name(client):
    client.post(
        "/api/game/start",
        json={"process": "  GameEXE.EXE  ", "name": "Game"},
    )
    game = game_detector.get_running_game()
    assert game["process"] == "gameexe.exe"


def test_game_start_missing_process_returns_400(client):
    resp = client.post("/api/game/start", json={"name": "The Witcher 3"})
    assert resp.status_code == 400


def test_game_start_missing_name_returns_400(client):
    resp = client.post("/api/game/start", json={"process": "witcher3.exe"})
    assert resp.status_code == 400


def test_game_start_empty_process_returns_400(client):
    resp = client.post("/api/game/start", json={"process": "", "name": "Game"})
    assert resp.status_code == 400


def test_game_start_whitespace_only_process_returns_400(client):
    resp = client.post("/api/game/start", json={"process": "   ", "name": "Game"})
    assert resp.status_code == 400


def test_game_start_whitespace_only_name_returns_400(client):
    resp = client.post("/api/game/start", json={"process": "game.exe", "name": "   "})
    assert resp.status_code == 400


# ── POST /api/game/stop ───────────────────────────────────────────────────────


def test_game_stop_clears_current_game(client):
    game_detector.set_current_game("witcher3.exe", "The Witcher 3")
    resp = client.post("/api/game/stop")
    assert resp.status_code == 200
    assert game_detector.get_running_game() is None


def test_game_stop_when_no_game_is_ok(client):
    resp = client.post("/api/game/stop")
    assert resp.status_code == 200


def test_game_stop_returns_message(client):
    data = client.post("/api/game/stop").get_json()
    assert "message" in data


# ── Docs ────────────────────────────────────────────────────────────


def test_docs_page_available(client):
    resp = client.get("/api/")
    assert resp.status_code == 200
    assert b"swagger.json" in resp.data
    assert b"swagger-ui-bundle.js" in resp.data
    assert b"integrity='sha256-" in resp.data


def test_swagger_json_available(client):
    resp = client.get("/api/swagger.json")
    assert resp.status_code == 200
    spec = resp.get_json()
    assert spec["info"]["title"] == "Euterpium API"
    # All key paths must appear in the spec
    paths = spec.get("paths", {})
    assert any("/status" in p for p in paths)
    assert any("/now-playing" in p for p in paths)
    assert any("fingerprint" in p for p in paths)
    assert any("/game/start" in p for p in paths)
    assert any("/game/stop" in p for p in paths)


# ── Bearer auth ───────────────────────────────────────────────────────────────


@pytest.fixture
def authed_client(monkeypatch):
    """Test client with bearer auth enabled, returns (client, key)."""
    monkeypatch.setattr(config, "get_rest_api_key", lambda: _TEST_KEY)
    return _client_for(_make_tracker()), _TEST_KEY


def test_auth_missing_header_returns_401(authed_client):
    client, _ = authed_client
    assert client.get("/api/status").status_code == 401


def test_auth_wrong_token_returns_401(authed_client):
    client, _ = authed_client
    resp = client.get("/api/status", headers={"Authorization": "Bearer wrong-token"})
    assert resp.status_code == 401


def test_auth_correct_token_grants_access(authed_client):
    client, key = authed_client
    resp = client.get("/api/status", headers={"Authorization": f"Bearer {key}"})
    assert resp.status_code == 200


def test_auth_docs_page_exempt(authed_client):
    """Docs page must be reachable without auth so users can discover the token."""
    client, _ = authed_client
    assert client.get("/api/").status_code == 200


def test_auth_swagger_json_exempt(authed_client):
    client, _ = authed_client
    assert client.get("/api/swagger.json").status_code == 200


def test_auth_post_endpoint_requires_token(authed_client):
    client, key = authed_client
    assert client.post("/api/fingerprint/now").status_code == 401
    resp = client.post("/api/fingerprint/now", headers={"Authorization": f"Bearer {key}"})
    assert resp.status_code == 202


# ── Validation / routing edge cases ───────────────────────────────────────────


def test_game_start_invalid_json_returns_400(client):
    assert client.post("/api/game/start", data=b"{not json").status_code == 400


def test_game_start_non_object_returns_400(client):
    assert client.post("/api/game/start", json=["game.exe"]).status_code == 400


def test_game_start_wrong_type_returns_400(client):
    resp = client.post("/api/game/start", json={"process": 5, "name": "Game"})
    assert resp.status_code == 400
    resp = client.post("/api/game/start", json={"process": "g.exe", "name": "G", "pid": "12"})
    assert resp.status_code == 400
    resp = client.post("/api/game/start", json={"process": "g.exe", "name": "G", "pid": True})
    assert resp.status_code == 400


def test_game_start_non_positive_pid_is_ignored(client):
    resp = client.post("/api/game/start", json={"process": "g.exe", "name": "G", "pid": 0})
    assert resp.status_code == 200
    assert game_detector.get_running_game()["process"] == "g.exe"


def test_unknown_path_returns_404(client):
    assert client.get("/api/nope").status_code == 404
    assert client.get("/elsewhere").status_code == 404


def test_wrong_method_returns_405(client):
    assert client.post("/api/status").status_code == 405
    assert client.get("/api/game/stop").status_code == 405


def test_query_string_is_ignored(client):
    assert client.get("/api/status?x=1").status_code == 200


# ── Real HTTP transport ───────────────────────────────────────────────────────


def test_http_server_round_trip():
    import urllib.request

    from rest_api import _make_handler, _Server

    server = _Server(("127.0.0.1", 0), _make_handler(create_app(_make_tracker())))
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status") as r:
            assert r.status == 200
            assert _json.loads(r.read())["listening"] is True
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/game/start",
            data=b'{"process": "g.exe", "name": "G"}',
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as r:
            assert r.status == 200
    finally:
        server.shutdown()
        server.server_close()


# ── Swagger UI pinning / SRI ──────────────────────────────────────────────────


def test_docs_page_pins_exact_version_with_sri_for_every_asset(client):
    import re

    page = client.get("/api/").data.decode()
    srcs = re.findall(r"(?:href|src)='(https://[^']+)'", page)
    assert srcs, "expected CDN assets on the docs page"
    for url in srcs:
        assert re.search(r"swagger-ui@\d+\.\d+\.\d+/", url), url  # exact version
    # every external tag carries an integrity hash and crossorigin
    assert page.count("integrity='sha256-") == len(srcs)
    assert page.count("crossorigin='anonymous'") == len(srcs)


def test_docs_page_has_no_third_party_script_without_assets(client, monkeypatch, tmp_path):
    import rest_api

    monkeypatch.setattr(rest_api, "SWAGGER_ASSETS_PATH", str(tmp_path / "missing.json"))
    page = client.get("/api/").data.decode()
    assert "https://" not in page
    assert "<script" not in page


def test_docs_page_rejects_assets_without_hashes(client, monkeypatch, tmp_path):
    import rest_api

    bad = tmp_path / "assets.json"
    bad.write_text(
        _json.dumps(
            {
                "version": "5.36.0",
                "base": "https://cdn.jsdelivr.net/npm/swagger-ui@5.36.0/dist/",
                "files": {},
            }
        )
    )
    monkeypatch.setattr(rest_api, "SWAGGER_ASSETS_PATH", str(bad))
    assert "<script" not in client.get("/api/").data.decode()


def test_bundled_assets_file_is_complete():
    import rest_api

    assets = rest_api._load_swagger_assets()
    assert assets is not None
    assert set(assets["files"]) == {"swagger-ui.css", "swagger-ui-bundle.js"}


# ── Hardening ─────────────────────────────────────────────────────────────────


def test_auth_public_paths_are_exact(authed_client):
    client, _ = authed_client
    assert client.get("/api/swagger.json").status_code == 200
    assert client.get("/api/swagger-internal").status_code == 401
    assert client.get("/api/swaggerx/anything").status_code == 401


def test_schema_only_uses_supported_types():
    import rest_api

    used = {spec["type"] for spec in rest_api.GAME_START_SCHEMA.values()}
    assert used <= rest_api.SUPPORTED_TYPES


def _raw_request(port, request: bytes) -> bytes:
    import socket

    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(request)
        s.shutdown(socket.SHUT_WR)
        chunks = []
        while chunk := s.recv(4096):
            chunks.append(chunk)
    return b"".join(chunks)


def test_http_server_rejects_bad_content_length_and_oversize():
    from rest_api import _make_handler, _Server

    server = _Server(("127.0.0.1", 0), _make_handler(create_app(_make_tracker())))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for header, expected in (
            (b"Content-Length: abc", b" 400 "),
            (b"Content-Length: -5", b" 400 "),
            (b"Content-Length: 999999999", b" 413 "),
        ):
            resp = _raw_request(
                port, b"POST /api/game/stop HTTP/1.1\r\nHost: x\r\n" + header + b"\r\n\r\n"
            )
            assert expected in resp.split(b"\r\n", 1)[0] + b" ", (header, resp[:60])
    finally:
        server.shutdown()
        server.server_close()


def test_game_start_accepts_null_pid(client):
    """The Playnite plugin sends "pid": null when it cannot resolve a process id."""
    resp = client.post("/api/game/start", json={"process": "g.exe", "name": "G", "pid": None})
    assert resp.status_code == 200
    assert game_detector.get_running_game()["process"] == "g.exe"


def test_game_start_null_required_field_is_rejected(client):
    assert client.post("/api/game/start", json={"process": None, "name": "G"}).status_code == 400
    assert (
        client.post("/api/game/start", json={"process": "g.exe", "name": None}).status_code == 400
    )


def test_game_start_deeply_nested_json_returns_400(client):
    assert client.post("/api/game/start", data=b"[" * 60000).status_code == 400


def test_swagger_documents_nullable_pid_and_required_fields(client):
    schema = client.get("/api/swagger.json").get_json()["paths"]["/game/start"]["post"][
        "parameters"
    ][0]["schema"]
    assert sorted(schema["required"]) == ["name", "process"]
    assert schema["properties"]["pid"]["x-nullable"] is True
    assert schema["properties"]["process"]["pattern"] == r"\S+"


@pytest.mark.parametrize(
    "assets",
    [
        {"version": "latest", "base": "https://cdn.jsdelivr.net/npm/swagger-ui@5.36.0/dist/"},
        {"version": "5.36.0", "base": "https://evil.example/npm/swagger-ui@5.36.0/dist/"},
        {"version": "5.36.0", "base": "https://cdn.jsdelivr.net/npm/x' onload='y/"},
    ],
)
def test_docs_page_rejects_untrusted_asset_records(client, monkeypatch, tmp_path, assets):
    import rest_api

    good = "sha256-" + "A" * 43 + "="
    record = {**assets, "files": {"swagger-ui.css": good, "swagger-ui-bundle.js": good}}
    path = tmp_path / "assets.json"
    path.write_text(_json.dumps(record))
    monkeypatch.setattr(rest_api, "SWAGGER_ASSETS_PATH", str(path))
    page = client.get("/api/").data.decode()
    assert "<script" not in page and "https://" not in page


@pytest.mark.parametrize(
    "bad_hash", ["sha256-short=", "md5-" + "A" * 43 + "=", "sha256-" + "A" * 43]
)
def test_docs_page_rejects_malformed_sri_hash(client, monkeypatch, tmp_path, bad_hash):
    import rest_api

    record = {
        "version": "5.36.0",
        "base": "https://cdn.jsdelivr.net/npm/swagger-ui@5.36.0/dist/",
        "files": {"swagger-ui.css": bad_hash, "swagger-ui-bundle.js": bad_hash},
    }
    path = tmp_path / "assets.json"
    path.write_text(_json.dumps(record))
    monkeypatch.setattr(rest_api, "SWAGGER_ASSETS_PATH", str(path))
    assert "<script" not in client.get("/api/").data.decode()


def test_http_auth_header_is_case_insensitive_over_real_transport(monkeypatch):
    import urllib.error
    import urllib.request

    from rest_api import _make_handler, _Server

    monkeypatch.setattr(config, "get_rest_api_key", lambda: _TEST_KEY)
    server = _Server(("127.0.0.1", 0), _make_handler(create_app(_make_tracker())))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/api/status"
    try:
        ok = urllib.request.Request(url, headers={"authorization": f"Bearer {_TEST_KEY}"})
        with urllib.request.urlopen(ok) as r:
            assert r.status == 200
        for header in (f"Basic {_TEST_KEY}", f"bearer {_TEST_KEY}", f"Bearer {_TEST_KEY}x"):
            bad = urllib.request.Request(url, headers={"Authorization": header})
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(bad)
            assert exc.value.code == 401
    finally:
        server.shutdown()
        server.server_close()


def test_http_server_survives_handler_exception_with_500():
    import urllib.error
    import urllib.request

    from rest_api import _make_handler, _Server

    tracker = _make_tracker()
    tracker.force_fingerprint.side_effect = RuntimeError("boom")
    server = _Server(("127.0.0.1", 0), _make_handler(create_app(tracker)))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/fingerprint/now", method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 500
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status") as r:
            assert r.status == 200  # server still answering
    finally:
        server.shutdown()
        server.server_close()


def test_start_server_reports_port_in_use(monkeypatch):
    import socket

    import rest_api

    monkeypatch.setattr(rest_api.time, "sleep", lambda s: None)  # skip the retry backoff

    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        port = blocker.getsockname()[1]
        with (
            patch.object(config, "get_rest_api_enabled", return_value=True),
            patch.object(config, "get_rest_api_port", return_value=port),
        ):
            assert rest_api.start_server(_make_tracker()) is None


# ── Port ownership ────────────────────────────────────────────────────────────


def test_second_server_on_a_taken_port_fails_to_bind():
    """A second instance must not be able to share the port with a running one."""
    from rest_api import _make_handler, _Server

    first = _Server(("127.0.0.1", 0), _make_handler(create_app(_make_tracker())))
    try:
        port = first.server_address[1]
        with pytest.raises(OSError):
            _Server(("127.0.0.1", port), _make_handler(create_app(_make_tracker())))
    finally:
        first.server_close()


def _bind_with_mock_socket(monkeypatch, platform):
    """Run the real TCPServer/HTTPServer bind path against a mock socket; return the mock."""
    import socket

    import rest_api

    monkeypatch.setattr(rest_api.sys, "platform", platform)
    monkeypatch.setattr(socket, "SO_EXCLUSIVEADDRUSE", -5, raising=False)
    monkeypatch.setattr(socket, "getfqdn", lambda host="": host)  # no DNS lookup in tests
    server = object.__new__(rest_api._Server)
    server.server_address = ("127.0.0.1", 0)
    server.socket = MagicMock()
    server.socket.getsockname.return_value = ("127.0.0.1", 4321)
    rest_api._Server.server_bind(server)
    return server.socket


def test_windows_bind_is_exclusive_and_does_not_set_reuseaddr(monkeypatch):
    """Windows: SO_EXCLUSIVEADDRUSE only. SO_REUSEADDR would let a second process share the
    port, and setting both options fails with WSAEINVAL."""
    import socket

    sock = _bind_with_mock_socket(monkeypatch, "win32")
    options = [call.args[1] for call in sock.setsockopt.call_args_list]
    assert options == [-5]  # SO_EXCLUSIVEADDRUSE only
    assert socket.SO_REUSEADDR not in options
    sock.bind.assert_called_once()


def test_posix_bind_keeps_reuseaddr(monkeypatch):
    import socket

    sock = _bind_with_mock_socket(monkeypatch, "linux")
    options = [call.args[1] for call in sock.setsockopt.call_args_list]
    assert options == [socket.SO_REUSEADDR]


# ── Bind retry ────────────────────────────────────────────────────────────────


def test_bind_retry_succeeds_after_transient_failures(monkeypatch):
    import rest_api

    calls, sleeps = [], []
    sentinel = object()

    def flaky(address, handler):
        calls.append(address)
        if len(calls) < 3:
            raise OSError("address already in use")
        return sentinel

    monkeypatch.setattr(rest_api, "_Server", flaky)
    assert rest_api._bind_with_retry(1234, object(), sleep=sleeps.append) is sentinel
    assert len(calls) == 3
    assert sleeps == [0.25, 0.5]  # exponential backoff between attempts


def test_bind_retry_no_sleep_when_first_attempt_succeeds(monkeypatch):
    import rest_api

    sleeps = []
    monkeypatch.setattr(rest_api, "_Server", lambda address, handler: "server")
    assert rest_api._bind_with_retry(1, object(), sleep=sleeps.append) == "server"
    assert sleeps == []


def test_bind_retry_gives_up_and_raises_last_error(monkeypatch):
    import rest_api

    sleeps = []

    def always_fails(address, handler):
        raise OSError("in use")

    monkeypatch.setattr(rest_api, "_Server", always_fails)
    with pytest.raises(OSError, match="in use"):
        rest_api._bind_with_retry(1, object(), attempts=4, base_delay=1.0, sleep=sleeps.append)
    assert sleeps == [1.0, 2.0, 4.0]  # one fewer sleep than attempts


def test_start_server_reports_failure_only_after_retries(monkeypatch):
    import rest_api

    attempts = []

    def always_fails(address, handler):
        attempts.append(address)
        raise OSError("in use")

    monkeypatch.setattr(rest_api, "_Server", always_fails)
    monkeypatch.setattr(rest_api.time, "sleep", lambda s: None)  # don't actually wait
    with (
        patch.object(config, "get_rest_api_enabled", return_value=True),
        patch.object(config, "get_rest_api_port", return_value=43174),
    ):
        assert rest_api.start_server(_make_tracker()) is None
    assert len(attempts) == rest_api.BIND_ATTEMPTS
