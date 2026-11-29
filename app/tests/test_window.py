# tests/test_window.py — Tk-free window state and lazy UI lifecycle

import sys
import threading
import types
from unittest.mock import patch

from ui.window import MAX_HISTORY_LINES, MainWindow, WindowState

GAME = {"process": "g.exe", "display_name": "My Game"}


def test_importing_window_does_not_load_tkinter():
    import subprocess

    app_dir = __import__("os").path.dirname(sys.modules["ui.window"].__file__) + "/.."
    code = "import ui.window, sys; sys.exit(1 if 'tkinter' in sys.modules else 0)"
    result = subprocess.run([sys.executable, "-c", code], cwd=app_dir, capture_output=True)
    assert result.returncode == 0, result.stderr.decode()


# ── WindowState ───────────────────────────────────────────────────────────────


def test_track_updates_labels_and_history():
    s = WindowState()
    s.apply(("track", {"title": "Freebird", "artist": "Lynyrd", "source": "acrcloud"}, None))
    assert (s.title, s.artist) == ("Freebird", "Lynyrd")
    assert s.source == "via ACRCloud"
    assert s.history[-1][1:] == ("Lynyrd — Freebird", "track")


def test_game_only_track_is_unrecognised():
    s = WindowState()
    s.apply(("track", {"title": "x", "source": "game_only"}, GAME))
    assert s.title == "Unrecognised track"
    assert s.history[-1][1:] == ("My Game — unrecognised", "game")
    assert "🎮 My Game" in s.source


def test_game_only_track_without_game_does_not_crash():
    s = WindowState()
    s.apply(("track", {"title": "x", "source": "game_only"}, None))
    assert s.history[-1][1:] == ("Unrecognised track", "track")


def test_song_titled_unrecognised_track_without_game_does_not_crash():
    s = WindowState()
    s.apply(("track", {"title": "Unrecognised track", "artist": "A", "source": "smtc"}, None))
    assert s.history[-1][1:] == ("A — Unrecognised track", "track")


def test_empty_title_and_smtc_source_labels():
    s = WindowState()
    s.apply(
        ("track", {"title": "", "artist": None, "source": "smtc", "source_app": "spotify"}, None)
    )
    assert s.title == "Unknown title"
    assert s.source == "via Windows Media Session (spotify)"


def test_track_without_game_clears_metrics_and_game_stop_clears_gate():
    s = WindowState()
    s.apply(("metrics", object()))
    s.apply(("streaming_gate", True))
    s.apply(("track", {"title": "t", "source": "smtc"}, None))
    assert s.metrics is None
    s.apply(("metrics", object()))
    s.apply(("game_stopped",))
    assert s.metrics is None and s.gated is False


def test_status_logging_and_levels():
    s = WindowState()
    s.apply(("status", "boom", "error"))
    assert s.history[-1][1:] == ("boom", "error")
    assert (s.status_text, s.status_level) == ("boom", "error")
    s.apply(("status", "fine", "info"))
    assert s.history[-1][2] == "dim"


def test_settings_saved_restores_running_status():
    s = WindowState()
    s.apply(("status", "boom", "error"))
    s.settings_saved(True)
    assert (s.status_text, s.status_level) == ("Running", "success")
    s.settings_saved(False)
    assert s.status_text == "Settings saved."


def test_history_is_bounded_but_total_keeps_counting():
    s = WindowState()
    for i in range(MAX_HISTORY_LINES + 25):
        s.apply(("status", f"m{i}", "info"))
    assert len(s.history) == MAX_HISTORY_LINES
    assert s.history_total == MAX_HISTORY_LINES + 25
    assert s.history[0][1] == "m25"


def test_version_still_bumps_when_a_handler_raises():
    s = WindowState()
    before = s.version
    try:
        s.apply(("track", {"title": "t", "source": "game_only"}, {"process": "g.exe"}))
    except KeyError:
        pass  # game dict without display_name
    assert s.version == before + 1


def test_version_increments_on_every_change():
    s = WindowState()
    before = s.version
    s.apply(("delivery", "ok", "success"))
    assert s.version == before + 1
    assert (s.delivery_text, s.delivery_level) == ("ok", "success")


# ── MainWindow lazy lifecycle ─────────────────────────────────────────────────


def _fake_view_module(events, release):
    """A stand-in for ui.main_view whose run() blocks until `release` is set."""

    class FakeView:
        def __init__(self, state, lock, commands, **kwargs):
            self.commands = commands

        def run(self, first):
            events.append(("run", first))
            started.set()
            release.wait(timeout=5)

    started = threading.Event()
    mod = types.ModuleType("ui.main_view")
    mod.MainView = FakeView
    return mod, started


def test_updates_before_any_window_do_not_start_ui():
    w = MainWindow(on_quit=lambda: None)
    w.log_status("hello")
    w.update_track({"title": "t"}, None)
    assert not w.ui_running
    assert w._state.history_total == 2


def test_show_starts_ui_once_and_later_commands_are_queued():
    events, release = [], threading.Event()
    mod, started = _fake_view_module(events, release)
    with patch.dict(sys.modules, {"ui.main_view": mod}):
        w = MainWindow(on_quit=lambda: None)
        w.show()
        assert started.wait(timeout=5)
        w.open_settings()
        assert events == [("run", "show")]
        assert w._commands.get_nowait() == "open_settings"
        thread = w._ui_thread
        release.set()
        thread.join(timeout=5)
    assert not w.ui_running


def test_hide_is_noop_without_ui():
    w = MainWindow(on_quit=lambda: None)
    w.hide()
    assert not w.ui_running


def test_show_after_close_starts_a_fresh_ui():
    events, release = [], threading.Event()
    release.set()
    mod, _ = _fake_view_module(events, release)
    with patch.dict(sys.modules, {"ui.main_view": mod}):
        w = MainWindow(on_quit=lambda: None)
        w.show()
        w._ui_thread.join(timeout=5)
        w.show()
        w._ui_thread.join(timeout=5)
    assert events == [("run", "show"), ("run", "show")]


def test_view_failure_is_contained_and_allows_retry():
    mod = types.ModuleType("ui.main_view")

    class Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("no display")

    mod.MainView = Boom
    with patch.dict(sys.modules, {"ui.main_view": mod}):
        w = MainWindow(on_quit=lambda: None)
        w.show()
        w._ui_thread.join(timeout=5) if w._ui_thread else None
    assert not w.ui_running


def test_public_wrappers_reach_state():
    w = MainWindow(on_quit=lambda: None)
    metrics = object()
    w.update_metrics(metrics)
    w.set_streaming_gate(True)
    w.set_available_update("u")
    w.set_delivery_status("sent", "success")
    assert (w._state.metrics, w._state.gated, w._state.update_info) == (metrics, True, "u")
    w.hide_meters()
    assert w._state.metrics is None and w._state.gated is False
    assert (w._state.delivery_text, w._state.delivery_level) == ("sent", "success")


def test_command_raced_with_teardown_is_replayed_to_a_new_ui():
    events = []
    release = threading.Event()
    release.set()
    runs = 0

    class RacyView:
        def __init__(self, state, lock, commands, **kwargs):
            self.commands = commands

        def run(self, first):
            nonlocal runs
            runs += 1
            events.append(first)
            if runs == 1:  # arrives just as the first UI is closing
                self.commands.put("hide")
                self.commands.put("open_settings")

    mod = types.ModuleType("ui.main_view")
    mod.MainView = RacyView
    with patch.dict(sys.modules, {"ui.main_view": mod}):
        w = MainWindow(on_quit=lambda: None)
        w.show()
        deadline = __import__("time").time() + 5
        while (runs < 2 or w.ui_running) and __import__("time").time() < deadline:
            __import__("time").sleep(0.01)
    assert events == ["show", "open_settings"]  # "hide" dropped, "open_settings" replayed


def test_concurrent_updates_are_all_recorded():
    w = MainWindow(on_quit=lambda: None)

    def spam():
        for i in range(200):
            w.log_status(f"m{i}")

    threads = [threading.Thread(target=spam) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert w._state.history_total == 1600
