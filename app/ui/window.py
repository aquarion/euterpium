# ui/window.py — main window controller (no tkinter here)
#
# MainWindow holds everything the window displays in a plain-Python
# WindowState and creates the tkinter UI (ui/main_view.py) only when the user
# first opens the window or Settings.  When the window is closed the UI thread
# exits and every widget is released; the next open re-renders from the state.
# Keeping tkinter out of this module means users who run from the tray never
# pay for loading it.
#
# All public methods are thread-safe and may be called whether or not the UI
# currently exists.

from __future__ import annotations

import logging
import queue
import threading
from collections import deque
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from audio_capture import CheckResult
    from updater import AvailableUpdate

logger = logging.getLogger(__name__)

# Upper bound on retained history lines (both here and in the Tk text widget).
MAX_HISTORY_LINES = 500


class WindowState:
    """What the window shows, independent of whether a window exists.

    Not thread-safe by itself: MainWindow serialises access with its lock.
    `version` increments on every change and `history_total` counts every
    history entry ever added, so a view can render only what is new.
    """

    def __init__(self, max_history: int = MAX_HISTORY_LINES):
        self.history: deque[tuple[str, str, str]] = deque(maxlen=max_history)  # (ts, text, tag)
        self.history_total = 0
        self.version = 0
        self.title = "—"
        self.artist = ""
        self.album = ""
        self.source = ""
        self.status_text = "Running"
        self.status_level = "success"
        self.delivery_text = "—"
        self.delivery_level = "info"
        self.gated = False
        self.update_info: AvailableUpdate | None = None
        self.metrics: CheckResult | None = None

    def add_history(self, message: str, tag: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self.history.append((ts, message, tag))
        self.history_total += 1

    def apply(self, msg: tuple):
        """Apply a message of the kind MainWindow's public methods post."""
        kind = msg[0]
        try:
            if kind == "track":
                self._set_track(msg[1], msg[2])
            elif kind == "status":
                self._log(msg[1], msg[2])
            elif kind == "delivery":
                self.delivery_text, self.delivery_level = msg[1], msg[2]
            elif kind == "update_state":
                self.update_info = msg[1]
            elif kind == "metrics":
                self.metrics = msg[1]
            elif kind == "game_stopped":
                self.metrics = None
                self.gated = False
            elif kind == "streaming_gate":
                self.gated = msg[1]
        finally:
            # Bump even if a handler raised part-way, so the view repaints what did change.
            self.version += 1

    def settings_saved(self, configured: bool):
        if configured:
            self._log("Credentials saved — tracker is running.", "info")
            self.status_text, self.status_level = "Running", "success"
        else:
            self._log("Settings saved.", "info")
        self.version += 1

    def _log(self, message: str, level: str):
        self.add_history(message, "error" if level == "error" else "dim")
        self.status_text, self.status_level = message, level

    def _set_track(self, track: dict, game: dict | None):
        if not game:
            self.metrics = None
        title = track.get("title", "") or "Unknown title"
        artist = track.get("artist", "") or ""
        album = track.get("album", "") or ""
        source = track.get("source", "")

        source_parts = []
        if game:
            source_parts.append(f"🎮 {game['display_name']}")
        if source == "smtc":
            source_name = track.get("source_app_name") or track.get("source_app")
            if source_name:
                source_parts.append(f"via Windows Media Session ({source_name})")
            else:
                source_parts.append("via Windows Media Session")
        elif source == "acrcloud":
            source_parts.append("via ACRCloud")
        elif source == "game_only":
            title = "Unrecognised track"
            source_parts.append("not on streaming platforms")

        self.title, self.artist, self.album = title, artist, album
        self.source = "  ·  ".join(source_parts)

        if source == "game_only":
            entry = f"{game['display_name']} — unrecognised" if game else "Unrecognised track"
        else:
            entry = f"{artist} — {title}" if artist else title
        self.add_history(entry, "game" if game else "track")


class MainWindow:
    """
    Main window controller. Thread-safe: call update_track(), log_status(),
    set_delivery_status() etc. from any thread, at any time.
    """

    def __init__(
        self,
        on_quit,
        on_fingerprint_now=None,
        on_install_update=None,
        current_version: str = "",
    ):
        self.on_quit = on_quit
        self.on_fingerprint_now = on_fingerprint_now
        self.on_install_update = on_install_update
        self._current_version = current_version
        self._state = WindowState()
        self._lock = threading.RLock()
        self._commands: queue.Queue = queue.Queue()
        self._ui_thread: threading.Thread | None = None

    # ── Public API (thread-safe) ───────────────────────────────────────────

    def update_track(self, track: dict, game: dict | None):
        self._post(("track", track, game))

    def log_status(self, message: str, level: str = "info"):
        self._post(("status", message, level))

    def set_delivery_status(self, message: str, level: str = "info"):
        self._post(("delivery", message, level))

    def set_available_update(self, update_info: AvailableUpdate | None):
        self._post(("update_state", update_info))

    def update_metrics(self, result: CheckResult):
        self._post(("metrics", result))

    def hide_meters(self):
        self._post(("game_stopped",))

    def set_streaming_gate(self, gated: bool):
        self._post(("streaming_gate", gated))

    def show(self):
        """Open the window (creating the UI if needed) and bring it to front."""
        self._command("show")

    def open_settings(self):
        """Open the Settings dialog (creating the UI if needed)."""
        self._command("open_settings")

    def hide(self):
        """Hide the window. A no-op if the UI isn't running."""
        self._command("hide", start=False)

    @property
    def ui_running(self) -> bool:
        with self._lock:
            return self._ui_thread is not None

    # ── Internals ──────────────────────────────────────────────────────────

    def _post(self, msg: tuple):
        with self._lock:
            self._state.apply(msg)

    def _command(self, name: str, start: bool = True):
        with self._lock:
            if self._ui_thread is not None:
                self._commands.put(name)
                return
            if not start:
                return
            thread = threading.Thread(
                target=self._run_ui, args=(name,), daemon=True, name="main-window"
            )
            try:
                thread.start()
            except RuntimeError:
                # Leave _ui_thread unset so a later request can try again.
                logger.exception("Could not start the main window thread")
                return
            self._ui_thread = thread

    def _run_ui(self, first_command: str):
        """UI thread body: build the view, block until it closes, then clean up."""
        try:
            # Imported here so tkinter is only loaded once a window is wanted.
            from ui.main_view import MainView

            MainView(
                self._state,
                self._lock,
                self._commands,
                on_quit=self.on_quit,
                on_fingerprint_now=self.on_fingerprint_now,
                on_install_update=self.on_install_update,
                current_version=self._current_version,
            ).run(first_command)
        except Exception:
            logger.exception("Main window UI failed")
            self.log_status("The window could not be opened — see the log for details", "error")
        finally:
            leftover = []
            with self._lock:
                self._ui_thread = None
                while True:
                    try:
                        leftover.append(self._commands.get_nowait())
                    except queue.Empty:
                        break
            # A show/settings request that raced with teardown must not be lost.
            for name in leftover:
                if name in ("show", "open_settings"):
                    try:
                        self._command(name)
                    except Exception:
                        logger.exception("Could not re-issue %r after the window closed", name)
