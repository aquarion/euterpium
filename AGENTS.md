# Euterpium — agent context

This file is written for AI coding agents. It captures project conventions,
gotchas, and design decisions discovered during earlier sessions, so you don't
have to rediscover them.

---

## What Euterpium is

A Windows desktop app that detects music playing through a running game and
posts "now playing" events to an external webhook API. It also reads Windows
SMTC (System Media Transport Controls) for non-game playback. The UI lives in
the system tray; a small Playnite plugin reports game lifecycle events over a
local REST API.

---

## Repo layout

```text
app/                Python application source + tests
  main.py           Entry point — wires Tracker, TrayIcon, MainWindow, REST server
  tracker.py        Detection loop (background daemon thread)
  game_detector.py  Game detection (API state > Playnite file > process scan)
  rest_api.py       stdlib http.server REST API on http://127.0.0.1:43174/api/
  api_client.py     Posts now-playing payload to external webhook
  config.py         Reads/writes euterpium.ini from platform config dir
  smtc.py           Windows SMTC detection (pywinrt, Windows-only)
  version.py        Version constants
  ui/               TrayIcon, MainWindow (Tk-free controller), MainView (lazy Tk view),
                    settings window, notifications
  tests/            pytest test suite (one file per module)
playnite-plugin/    C# Playnite extension (posts game start/stop to REST API)
docs/               Developer docs
icons/              Bundled PNG icons (referenced in euterpium.spec)
euterpium.spec      PyInstaller build spec
euterpium.iss       Inno Setup installer script
```

---

## How to run tests and lint

All commands run from `app/` via Poetry:

```bash
unset VIRTUAL_ENV   # VS Code injects VIRTUAL_ENV pointing at a wrong interpreter;
                    # unset it first or Poetry will use it instead of its own venv.
poetry run pytest tests/ -q                        # run all tests
poetry run pytest tests/test_rest_api.py -v        # single file
poetry run ruff check .                            # lint
poetry run ruff format .                           # auto-format
```

Python floor is **3.12** (`python = ">=3.12,<4.0"` in `app/pyproject.toml`,
ruff `target-version = "py312"`). CI (`test.yml` via the shared workflow, and
`release.yml`) also runs 3.12. PyInstaller is a dev dep with a `python = "<3.16"`
marker: PyInstaller caps its supported Python, and Poetry refuses to lock if a
dependency's range doesn't cover the project's `<4.0`. Raise the marker when
PyInstaller adds a new Python. Keep these in sync when changing the Python version.

Tests use `pytest` ≥ 8.0 and `unittest.mock` (stdlib). There is no `pytest-mock`
dependency; all mocking uses `unittest.mock.patch` / `MagicMock` directly.
`conftest.py` in `tests/` handles shared fixtures.

Non-Windows: `winrt-Windows.Media` / `winrt-Windows.Media.Control` / `win11toast` are
platform-conditional deps. SMTC tests are
skipped on non-Windows via `pytestmark = pytest.mark.skipif(...)`. Windows-only
modules that need to be tested cross-platform (e.g. `startup.py`) use the lazy
import pattern — `import winreg` inside the function body — so tests can inject a
mock via `patch.dict(sys.modules, {"winreg": mock})`.

### Test conventions (`tests/conftest.py`)

- `conftest.py` inserts `app/` onto `sys.path` at collection time, so test
  files can do bare `import config`, `import tracker`, etc. without any
  package installation.
- The `tmp_config` fixture redirects `_CONFIG_PATH` and `_CONFIG_DIR` to a
  fresh `tmp_path` via `monkeypatch`, so tests never touch the real user config
  file. Use it in any test that reads or writes config.

---

## Config (`config.py`)

- Config file location:
  - Windows: `%LOCALAPPDATA%\euterpium\euterpium.ini`
  - Linux/macOS: `~/.config/euterpium/euterpium.ini`
- On import, `config.py` seeds the user config from the bundled `euterpium.ini`
  (next to the source file) if no user config exists yet.
- **Module-level constants** (`KNOWN_GAMES`, `SAMPLE_RATE`, etc.) are evaluated
  once at import time. Use the `get_*()` functions if you need live values after
  a settings save.
- All `get_*()` functions call `_cfg()` which loads fresh from disk every time,
  so changes to the config file are reflected without restarting the app.
- `config.api_is_configured()` returns False for empty URL and for the
  placeholder URL `https://your-api.com/now-playing`.

---

## Game detection (`game_detector.py`)

Detection priority (highest → lowest):

1. **In-memory API state** — set via `POST /api/game/start`, cleared via
   `POST /api/game/stop`. Protected by `_api_game_lock`.
2. **Playnite file** — `euterpium_current_game.json` (legacy file-based
   transport, still supported for backward compat). Path from
   `config.get_playnite_current_game_path()`.
3. **Process scan** — iterates running processes against the `[games]` section
   in `euterpium.ini`.

For both (1) and (2), if a `pid` is recorded, `psutil.pid_exists(pid)` is
checked on every read to detect stale entries.

---

## REST API (`rest_api.py`)

- Port **43174**, bound to `127.0.0.1` only (loopback).
- Standard library only (`http.server.ThreadingHTTPServer`) — no Flask/flask-restx.
  `RestApp.handle(method, path, headers, body)` is the transport-independent
  core (tests call it directly); `/api/swagger.json` is generated from the same
  schema table that drives validation. `/api/` loads Swagger UI in the browser
  from jsDelivr at the exact version in `app/swagger_ui_assets.json`, with SRI
  hashes (classic `dist/` files, not `+esm`, since only those have published
  hashes). Re-pin with `python tools/pin_swagger_ui.py [version]` (also run by
  the release workflow). Without valid hashes the page serves no third-party
  script, only a static summary.
- Endpoints: `GET /api/status`, `GET /api/now-playing`,
  `POST /api/fingerprint/now`, `POST /api/game/start`, `POST /api/game/stop`.
- `POST /api/game/start` payload: `{"process": "game.exe", "name": "My Game", "pid": 1234}`.
  - `process` and `name` are `required` with `pattern=r"\S+"` in
    `GAME_START_SCHEMA` (validated by `validate_payload`, not by hand in the
    handler).
- Started in `main.py` as a daemon thread just before `tray.run()`.

### Main window (`ui/window.py`, `ui/main_view.py`)

- `MainWindow` holds all displayed state in a plain `WindowState` and imports no
  tkinter. Public methods (`update_track`, `log_status`, `show`, `open_settings`, ...)
  are thread-safe and work whether or not a UI exists.
- The tkinter UI (`MainView`) is created lazily in its own thread on the first
  `show()` / `open_settings()`, renders from `WindowState`, and tears itself
  down (widgets released) once neither the window nor Settings is open.
- Keep tkinter imports out of `ui/window.py` and anything it imports at module
  level; `ui/main_view.py` and `ui/settings_window.py` are only imported from the UI thread.
- History is capped at `MAX_HISTORY_LINES` in both the state and the Text widget.

---

## Tracker (`tracker.py`)

- `Tracker.start()` spawns a daemon thread running `_run()`.
- `Tracker.stop()` sets `_stop_event` and emits a status event but **does not
  join** the thread. If you need a clean shutdown you must join `_thread`
  separately.
- `Tracker.is_running` is `thread.is_alive() and not _stop_event.is_set()`.
- `last_track` is protected by `_last_track_lock`. It stores the full track
  dict plus an optional `_game` key (stripped before sending to the external
  API or the REST `/api/now-playing` endpoint).

---

## api_client (`api_client.py`)

- `post_now_playing()` returns `False` immediately (skips the HTTP request) if
  `config.api_is_configured()` is False.
- `get_streaming_status()` calls `GET {api_url}/streaming-status` and returns
  `True`/`False`, or `None` if the check couldn't be made (not configured, or
  the request failed). `tracker._post_now_playing_with_status()` skips the
  webhook when this returns `False`, but proceeds (fail-open) when it returns
  `None` — an unreachable status endpoint shouldn't silently drop now-playing
  data.
- Reads config live on every call, so credential changes take effect without a
  restart.

---

## SMTC (`smtc.py`)

- Tries `from winrt.windows.media import ...` at module level (pywinrt, the
  successor to the deprecated `winsdk` package).
- On failure (non-Windows, pywinrt not installed) sets `PYWINRT_AVAILABLE = False`
  and does **not** define `MediaManager` / `MediaPlaybackStatus` names. Code
  that references those names must be gated on `PYWINRT_AVAILABLE`.

---

## Versioning (`version.py`)

- `__version__` must remain a quoted string literal (`__version__ = "x.y.z"`).
  The release workflow patches it with a `sed`/regex replace.
- `DEV_VERSION = "0.1.0"` is the sentinel; if `__version__ == DEV_VERSION` at
  runtime, `__display_version__` shows the current git branch name (or "dev").
- `__display_version__` is used by the UI and tray; `__version__` is used for
  logging and update checks.

---

## Release workflow

`.github/workflows/release.yml`:

1. Patches `version.py` `__version__` from the tag / workflow input.
2. Runs PyInstaller (`euterpium.spec`) to produce the `dist/` bundle.
3. Runs Inno Setup (`euterpium.iss`) to produce the installer.
4. Uploads zip + installer + `.sha256` checksum to the GitHub Release.

---

## Validation principle

**Express constraints in the schema/model, not in handler code.**

A `required=True` model field only enforces key *presence*; an empty string
`""` or whitespace-only `"   "` satisfies it. Use `pattern=r'\S+'` (at least
one non-whitespace character) on string fields that must be non-empty. That way:

- The constraint is declared where it belongs (the schema).
- It appears correctly in the Swagger UI.
- The handler code stays clean.

This applies to any request schema, e.g. `GAME_START_SCHEMA` in `rest_api.py`.

---

## Playnite plugin (`playnite-plugin/`)

- C#, targets .NET Framework 4.6.2 (Playnite's runtime).
- On `OnGameStarted` / `OnGameStopped` posts to the Euterpium REST API.
- `HttpClient` is a singleton field; do not create per-request.
- Async `PostAsync` is called via `Task.Run(() => ...).GetAwaiter().GetResult()`
  to avoid STA-thread deadlocks on .NET Framework (`GetAwaiter().GetResult()`
  directly on `PostAsync` can deadlock when there is an ambient
  `SynchronizationContext`).
