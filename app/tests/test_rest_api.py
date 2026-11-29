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
