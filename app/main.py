# main.py — entry point: wires tracker, tray, and window together

import logging
import queue
import sys
import threading

import config
import smtc
from rest_api import start_server as start_rest_server
from tracker import Tracker
from ui.notifications import notify_track, notify_update_available
from ui.tray import TrayIcon
from ui.window import MainWindow
from updater import UpdateManager, cleanup_stale_update_dirs
from version import __display_version__, __version__

# Configure logging at module level. Note: local imports above may emit log
# messages before this runs; those use Python's last-resort stderr handler.
# Default to DEBUG when running from source; packaged builds use config.
_default_log_level = logging.INFO if getattr(sys, "frozen", False) else logging.DEBUG
_log_fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
logging.basicConfig(
    level=_default_log_level,
    format=_log_fmt,
    datefmt="%H:%M:%S",
)

# Dev runs also write to logs/euterpium.log so the file can be shared for debugging.
if not getattr(sys, "frozen", False):
    import os

    _log_dir = os.path.join(os.path.dirname(__file__), "logs")
    os.makedirs(_log_dir, exist_ok=True)
    _file_handler = logging.FileHandler(os.path.join(_log_dir, "euterpium.log"), encoding="utf-8")
    _file_handler.setFormatter(logging.Formatter(_log_fmt, datefmt="%H:%M:%S"))
    logging.getLogger().addHandler(_file_handler)
logger = logging.getLogger(__name__)


def main():
    # Packaged builds use config file for log level; dev runs default to DEBUG (set at module level).
    if getattr(sys, "frozen", False):
        logging.getLogger().setLevel(config.get_log_level())
    logger.info("Starting Euterpium %s", __version__)

    # Report pywinrt status now that logging is definitely active
    if smtc.PYWINRT_AVAILABLE:
        logger.info("SMTC: pywinrt loaded — media session detection enabled")
    else:
        logger.warning("SMTC: pywinrt not available — only game audio fingerprinting will work")

    event_queue: queue.Queue = queue.Queue()

    # ── Build components ──────────────────────────────────────────────────

    def on_quit():
        tracker.stop()
        tray.stop()

    def on_show_settings():
        window.open_settings()

    def on_fingerprint_now():
        # Trigger manual fingerprinting
        tracker.force_fingerprint()

    def on_check_for_updates():
        update_manager.check_for_updates(manual=True)

    def on_install_update():
        update_manager.install_available_update()

    window = MainWindow(
        on_quit=on_quit,
        on_fingerprint_now=on_fingerprint_now,
        on_install_update=on_install_update,
        current_version=__display_version__,
    )
    tray = TrayIcon(
        on_show_window=lambda: window.show(),
        on_show_settings=on_show_settings,
        on_quit=on_quit,
        on_check_for_updates=on_check_for_updates,
        on_install_update=on_install_update,
        current_version=__display_version__,
    )
    tracker = Tracker(event_queue=event_queue)
    update_manager = UpdateManager(event_queue=event_queue, current_version=__version__)

    removed_temp_dirs = cleanup_stale_update_dirs()
    if removed_temp_dirs:
        logger.info("Removed %s stale updater temp directories", removed_temp_dirs)

    # ── Event pump: moves tracker events → window + tray ─────────────────

    def pump_events():
        while True:
            try:
                msg = event_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            kind = msg[0]

            if kind == "track":
                _, track, game = msg
                tray.set_listening(False)
                window.update_track(track, game)
                tray.update_track(
                    title=track.get("title", ""),
                    artist=track.get("artist", ""),
                    game_name=game["display_name"] if game else None,
                )
                notify_track(track, game)

            elif kind == "status":
                _, message = msg
                tray.set_listening("fingerprinting" in message.lower())
                window.log_status(message, level="info")
                logger.info(message)

            elif kind == "delivery":
                _, message, level = msg
                window.log_status(message, level=level)
                window.set_delivery_status(message, level)
                if level == "error":
                    logger.error(message)
                elif level == "warn":
                    logger.warning(message)
                else:
                    logger.info(message)

            elif kind == "error":
                _, message = msg
                window.log_status(message, level="error")
                logger.error(message)

            elif kind == "metrics":
                _, result = msg
                window.update_metrics(result)

            elif kind == "game_stopped":
                window.hide_meters()

            elif kind == "streaming_gate":
                _, gated = msg
                window.set_streaming_gate(gated)

            elif kind == "update_checked":
                _, update = msg
                # Always sync tray state — clears stale "Install update" when update is None.
                tray.set_available_update(update)
                window.set_available_update(update)

            elif kind == "update_available":
                _, update = msg
                window.log_status(f"Update available: Euterpium {update.version}", level="info")
                logger.info("Update available: Euterpium %s", update.version)
                notify_update_available(update.version)

            elif kind == "update_installer_launched":
                _, update, installer_path = msg
                window.log_status(
                    f"Installer launched for Euterpium {update.version}; closing app...",
                    level="info",
                )
                logger.info("Installer launched from %s", installer_path)
                on_quit()

    # ── Start threads ─────────────────────────────────────────────────────

    # Event pump thread
    pump_thread = threading.Thread(target=pump_events, daemon=True)
    pump_thread.start()

    # Tracker thread (daemon, started inside Tracker.start())
    tracker.start()

    # The tkinter window is created lazily (in its own thread, since pystray
    # holds the main thread) the first time it is shown, so a minimised start
    # never loads tkinter at all.
    if not config.get_start_minimised():
        window.show()

    # On first launch (or if credentials were wiped), open Settings immediately
    if not config.is_configured():
        logger.info("Credentials not configured — opening Settings")
        window.log_status(
            "Welcome! Please enter your credentials in Settings to get started.", level="info"
        )
        on_show_settings()

    # Tray runs in main thread (required by pystray on Windows) — blocks here
    logger.info("Euterpium running — check your system tray")
    update_manager.check_for_updates(manual=False)
    if start_rest_server(tracker) is None and config.get_rest_api_enabled():
        window.log_status(
            "REST API could not start (is the port already in use?) — "
            "the Playnite integration will not work",
            level="error",
        )
    tray.run()


if __name__ == "__main__":
    main()
