# ui/main_view.py — tkinter view for the main window.
#
# This module is imported lazily (only when the window is first opened) so that
# tkinter / Tcl are not loaded for users who just live in the tray.  It owns
# no state of its own: it renders the Tk-free WindowState held by MainWindow
# (ui/window.py) and runs in a dedicated UI thread that exits when the window
# is closed, releasing all widgets.

import gc
import logging
import os
import queue
import threading
import tkinter as tk
from tkinter import ttk

import config
from audio_capture import CheckResult
from ui.settings_window import SettingsWindow
from ui.window import MAX_HISTORY_LINES, WindowState

logger = logging.getLogger(__name__)


# Colour palette
BG = "#1e1e2e"
BG_CARD = "#2a2a3e"
ACCENT = "#cba6f7"  # soft purple
TEXT_MAIN = "#cdd6f4"
TEXT_DIM = "#6c7086"
TEXT_GREEN = "#a6e3a1"
TEXT_RED = "#f38ba8"
TEXT_GOLD = "#f9e2af"

METER_H = 10  # canvas height in pixels

_LEVEL_COLOURS = {
    "success": TEXT_GREEN,
    "warn": TEXT_GOLD,
    "error": TEXT_RED,
}


class MainView:
    """Tk rendering of WindowState. Everything here runs in the UI thread."""

    def __init__(
        self,
        state: WindowState,
        lock: threading.RLock,
        commands: queue.Queue,
        on_quit,
        on_fingerprint_now=None,
        on_install_update=None,
        current_version: str = "",
    ):
        self._state = state
        self._lock = lock
        self._commands = commands
        self.on_quit = on_quit
        self.on_fingerprint_now = on_fingerprint_now
        self.on_install_update = on_install_update
        self._current_version = current_version
        self._root: tk.Tk | None = None
        self._visible = False
        self._closed = False
        self._destroyed = False  # set once the Tk root has been destroyed
        self._poll_failures = 0
        self._last_metrics: CheckResult | None = None
        self._settings_window: SettingsWindow | None = None
        # What has been rendered so far (so _sync only touches what changed)
        self._rendered_version = -1
        self._rendered_history = 0
        self._shown_gated = False
        self._shown_update = None

    # ── Main loop (runs in the UI thread) ──────────────────────────────────

    def run(self, first_command: str):
        try:
            self._root = tk.Tk()
            # Tk swallows exceptions in callbacks and prints to stderr (None in a windowed
            # build); route them to the log instead.
            self._root.report_callback_exception = self._log_callback_exception
            self._root.withdraw()  # hidden until a "show" command arrives
            self._build_ui()
            self._settings_window = SettingsWindow(self._root, on_saved=self._on_settings_saved)
            self._root.protocol("WM_DELETE_WINDOW", self._on_close)
            self._handle_command(first_command)
            if not self._closed:
                self._poll()
            self._root.mainloop()
        finally:
            self._destroy_root_quietly()
            self._release()

    @staticmethod
    def _log_callback_exception(exc, val, tb):
        logger.error("Tk callback failed", exc_info=(exc, val, tb))

    def _destroy_root_quietly(self):
        """Best-effort cleanup if startup or the main loop failed part-way."""
        root = self._root
        if root is None or self._destroyed:
            return  # normal path: _teardown already destroyed it
        try:
            if root.winfo_exists():
                root.destroy()
        except tk.TclError:
            pass  # destroyed by other means — nothing left to do
        except Exception:
            logger.debug("Unexpected error destroying the Tk root during cleanup", exc_info=True)

    def _teardown(self):
        """Destroy the UI. Settings is disposed first so Tcl drops its references to us."""
        if self._closed:
            return
        self._closed = True
        try:
            self._settings_window.dispose()
            self._root.destroy()
            self._destroyed = True
        except Exception:
            # Never leave mainloop running with a half-torn-down UI nobody can reopen.
            logger.exception("Tk teardown failed")
            try:
                self._root.quit()
            except Exception:
                logger.debug("Tk quit failed", exc_info=True)

    def _release(self):
        """Drop every reference to Tk objects and collect them here, in the thread that
        created the interpreter (freeing a Tcl interpreter from another thread aborts)."""
        self._settings_window = None
        self._root = None
        for name, value in vars(self).copy().items():
            if hasattr(value, "winfo_exists"):  # any tkinter widget
                setattr(self, name, None)
        gc.collect()

    def _poll(self):
        """Apply queued commands and render state changes on every tkinter tick."""
        try:
            try:
                while True:
                    self._handle_command(self._commands.get_nowait())
            except queue.Empty:
                pass
            if self._closed:
                return
            self._sync()
            if self._close_if_idle():
                return
            self._poll_failures = 0
        except Exception:
            # Keep ticking: a render error must not freeze the window permanently.
            self._poll_failures += 1
            log = logger.exception if self._poll_failures <= 3 else logger.debug
            log("Main window update failed (%d in a row)", self._poll_failures)
        if not self._closed:
            self._root.after(100, self._poll)

    def _handle_command(self, command: str):
        if self._closed:
            return
        if command == "show":
            self._show()
        elif command == "hide":
            self._hide()
        elif command == "open_settings":
            self._settings_window.show()

    def _close_if_idle(self) -> bool:
        """Tear the UI down once neither the main window nor Settings is open."""
        if self._visible or self._settings_window.is_open():
            return False
        self._teardown()
        return True

    # ── Rendering ──────────────────────────────────────────────────────────

    def _sync(self):
        """Bring the widgets up to date with WindowState."""
        with self._lock:
            s = self._state
            if s.version == self._rendered_version:
                return
            self._rendered_version = s.version
            new_count = min(len(s.history), s.history_total - self._rendered_history)
            new_entries = list(s.history)[-new_count:] if new_count > 0 else []
            self._rendered_history = s.history_total
            title, artist, album, source = s.title, s.artist, s.album, s.source
            status = (s.status_text, s.status_level)
            delivery = (s.delivery_text, s.delivery_level)
            gated, update_info, metrics = s.gated, s.update_info, s.metrics

        self._lbl_title.config(text=title)
        self._lbl_artist.config(text=artist)
        self._lbl_album.config(text=album)
        self._lbl_source.config(text=source)
        self._lbl_status.config(text=status[0], fg=_LEVEL_COLOURS.get(status[1], TEXT_DIM))
        self._lbl_delivery.config(
            text=f"Webhook: {delivery[0]}", fg=_LEVEL_COLOURS.get(delivery[1], TEXT_DIM)
        )

        if gated != self._shown_gated:
            self._shown_gated = gated
            if gated:
                self._lbl_streaming_gate.pack(anchor="w", pady=(4, 0))
            else:
                self._lbl_streaming_gate.pack_forget()

        if update_info is not self._shown_update:
            self._shown_update = update_info
            self._render_update_button(update_info)

        if metrics is None:
            self._last_metrics = None
            self._meters_frame.pack_forget()
        elif metrics is not self._last_metrics:
            self._update_meters(metrics)

        for ts, message, tag in new_entries:
            self._append_history_entry(ts, message, tag)

    def _render_update_button(self, update_info):
        """Show the update button only when an update exists and can be installed."""
        if update_info and self.on_install_update:
            self._btn_update.config(state="normal")
            self._btn_update.pack(side="left", padx=(4, 12))
        else:
            self._btn_update.config(state="disabled")
            self._btn_update.pack_forget()

    def _append_history_entry(self, ts: str, message: str, tag: str):
        box = self._history_box
        box.config(state="normal")
        if box.index("end-1c") != "1.0":
            box.insert("end", "\n")
        box.insert("end", f"{ts}  ", "dim")
        box.insert("end", message, tag)
        # Keep the widget bounded, mirroring WindowState.history
        excess = int(box.index("end-1c").split(".")[0]) - MAX_HISTORY_LINES
        if excess > 0:
            box.delete("1.0", f"{excess + 1}.0")
        box.see("end")
        box.config(state="disabled")

    # ── UI construction ────────────────────────────────────────────────────

    def _build_ui(self):
        root = self._root
        root.title("Euterpium")
        root.configure(bg=BG)
        root.geometry("520x480")

        icon_path = os.path.normpath(
            os.path.join(os.path.dirname(__file__), "..", "icons", "app_icon.png")
        )
        if os.path.exists(icon_path):
            try:
                icon_img = tk.PhotoImage(file=icon_path)
                root.iconphoto(True, icon_img)
            except Exception:
                logger.debug("Could not load the window icon", exc_info=True)
        root.resizable(True, True)
        root.minsize(400, 360)

        # ── Now playing card ──────────────────────────────────────────────
        card = tk.Frame(root, bg=BG_CARD, padx=20, pady=16)
        card.pack(fill="x", padx=16, pady=(16, 8))

        tk.Label(
            card, text="NOW PLAYING", font=("Segoe UI", 8, "bold"), bg=BG_CARD, fg=TEXT_DIM
        ).pack(anchor="w")

        self._lbl_title = tk.Label(
            card,
            text="—",
            font=("Segoe UI", 18, "bold"),
            bg=BG_CARD,
            fg=TEXT_MAIN,
            wraplength=460,
            justify="left",
        )
        self._lbl_title.pack(anchor="w", pady=(4, 0))

        self._lbl_artist = tk.Label(card, text="", font=("Segoe UI", 12), bg=BG_CARD, fg=ACCENT)
        self._lbl_artist.pack(anchor="w")

        self._lbl_album = tk.Label(card, text="", font=("Segoe UI", 10), bg=BG_CARD, fg=TEXT_DIM)
        self._lbl_album.pack(anchor="w")

        self._lbl_source = tk.Label(card, text="", font=("Segoe UI", 9), bg=BG_CARD, fg=TEXT_DIM)
        self._lbl_source.pack(anchor="w", pady=(6, 0))

        self._lbl_delivery = tk.Label(
            card, text="Webhook: —", font=("Segoe UI", 9), bg=BG_CARD, fg=TEXT_DIM
        )
        self._lbl_delivery.pack(anchor="w", pady=(4, 0))

        self._lbl_streaming_gate = tk.Label(
            card,
            text="⏸ Not streaming — ACRCloud fingerprinting paused",
            font=("Segoe UI", 9),
            bg=BG_CARD,
            fg=TEXT_GOLD,
        )
        # Hidden until the tracker reports it's skipping fingerprints

        self._build_meters()

        # ── Bottom rows (status + controls) ───────────────────────────────
        bottom_bar = tk.Frame(root, bg=BG_CARD)
        bottom_bar.pack(fill="x", side="bottom")

        status_row = tk.Frame(bottom_bar, bg=BG_CARD, pady=4)
        status_row.pack(fill="x")

        controls_row = tk.Frame(bottom_bar, bg=BG_CARD, pady=6)
        controls_row.pack(fill="x")

        # ── Recent tracks ─────────────────────────────────────────────────
        self._recent_tracks_label = tk.Label(
            root, text="RECENT TRACKS", font=("Segoe UI", 8, "bold"), bg=BG, fg=TEXT_DIM
        )
        self._recent_tracks_label.pack(anchor="w", padx=16, pady=(4, 2))

        list_frame = tk.Frame(root, bg=BG)
        list_frame.pack(fill="both", expand=True, padx=16, pady=(0, 8))

        scrollbar = ttk.Scrollbar(list_frame)
        scrollbar.pack(side="right", fill="y")

        self._history_box = tk.Text(
            list_frame,
            bg=BG_CARD,
            fg=TEXT_MAIN,
            font=("Segoe UI", 10),
            relief="flat",
            bd=0,
            state="disabled",
            yscrollcommand=scrollbar.set,
            cursor="arrow",
            wrap="word",
        )
        self._history_box.pack(fill="both", expand=True)
        scrollbar.config(command=self._history_box.yview)

        # Tag colours for log levels
        self._history_box.tag_config("track", foreground=TEXT_MAIN)
        self._history_box.tag_config("game", foreground=TEXT_GOLD)
        self._history_box.tag_config("info", foreground=TEXT_DIM)
        self._history_box.tag_config("error", foreground=TEXT_RED)
        self._history_box.tag_config("dim", foreground=TEXT_DIM)

        self._lbl_status = tk.Label(
            status_row, text="Running", font=("Segoe UI", 9), bg=BG_CARD, fg=TEXT_GREEN
        )
        self._lbl_status.pack(side="left", padx=12)

        if self._current_version:
            self._lbl_version = tk.Label(
                controls_row,
                text=f"{self._current_version}",
                font=("Segoe UI", 9),
                bg=BG_CARD,
                fg=TEXT_DIM,
            )
            self._lbl_version.pack(side="left", padx=12)

        # Update button (initially hidden)
        self._btn_update = tk.Button(
            controls_row,
            text="Install Update",
            font=("Segoe UI", 9),
            bg=ACCENT,
            fg=BG,
            relief="flat",
            bd=0,
            cursor="hand2",
            activebackground=ACCENT,
            activeforeground=BG,
            command=self._install_update,
        )
        self._btn_update.pack_forget()  # Initially hidden

        tk.Button(
            controls_row,
            text="Quit",
            font=("Segoe UI", 9),
            bg=BG_CARD,
            fg=TEXT_DIM,
            relief="flat",
            bd=0,
            cursor="hand2",
            activebackground=BG_CARD,
            activeforeground=TEXT_RED,
            command=self._do_quit,
        ).pack(side="right", padx=12)

        tk.Button(
            controls_row,
            text="Settings",
            font=("Segoe UI", 9),
            bg=BG_CARD,
            fg=TEXT_DIM,
            relief="flat",
            bd=0,
            cursor="hand2",
            activebackground=BG_CARD,
            activeforeground=ACCENT,
            command=self._open_settings,
        ).pack(side="right", padx=4)

        tk.Button(
            controls_row,
            text="Fingerprint Now",
            font=("Segoe UI", 9),
            bg=BG_CARD,
            fg=TEXT_DIM,
            relief="flat",
            bd=0,
            cursor="hand2",
            activebackground=BG_CARD,
            activeforeground=TEXT_GOLD,
            command=self._trigger_fingerprint,
        ).pack(side="right", padx=4)

    def _build_meters(self):
        """Build the spectral metrics strip (flatness + hamming distance gauges)."""
        self._meters_frame = tk.Frame(self._root, bg=BG_CARD, padx=20, pady=6)

        tk.Label(
            self._meters_frame,
            text="AUDIO ANALYSIS",
            font=("Segoe UI", 7, "bold"),
            bg=BG_CARD,
            fg=TEXT_DIM,
        ).pack(anchor="w")

        flat_row = tk.Frame(self._meters_frame, bg=BG_CARD)
        flat_row.pack(fill="x", pady=(3, 0))
        tk.Label(
            flat_row,
            text="Music",
            font=("Segoe UI", 8),
            bg=BG_CARD,
            fg=TEXT_DIM,
            width=5,
            anchor="e",
        ).pack(side="left")
        self._flatness_canvas = tk.Canvas(flat_row, height=METER_H, bg=BG, highlightthickness=0)
        self._flatness_canvas.pack(side="left", fill="x", expand=True, padx=(4, 4))
        tk.Label(
            flat_row,
            text="Noise",
            font=("Segoe UI", 8),
            bg=BG_CARD,
            fg=TEXT_DIM,
            width=5,
            anchor="w",
        ).pack(side="left")

        change_row = tk.Frame(self._meters_frame, bg=BG_CARD)
        change_row.pack(fill="x", pady=(3, 0))
        tk.Label(
            change_row,
            text="Same",
            font=("Segoe UI", 8),
            bg=BG_CARD,
            fg=TEXT_DIM,
            width=5,
            anchor="e",
        ).pack(side="left")
        self._hamming_canvas = tk.Canvas(change_row, height=METER_H, bg=BG, highlightthickness=0)
        self._hamming_canvas.pack(side="left", fill="x", expand=True, padx=(4, 4))
        tk.Label(
            change_row,
            text="Diff",
            font=("Segoe UI", 8),
            bg=BG_CARD,
            fg=TEXT_DIM,
            width=5,
            anchor="w",
        ).pack(side="left")

        self._flatness_canvas.bind("<Configure>", lambda e: self._redraw_meters())
        self._hamming_canvas.bind("<Configure>", lambda e: self._redraw_meters())

        self._last_metrics: CheckResult | None = None
        # Hidden until metrics arrive (i.e. a game is running)

    def _update_meters(self, result: CheckResult):
        self._last_metrics = result
        if not self._meters_frame.winfo_ismapped():
            self._meters_frame.pack(
                fill="x", padx=16, pady=(0, 4), before=self._recent_tracks_label
            )
        self._redraw_meters()

    def _redraw_meters(self):
        if self._last_metrics is None:
            return
        result = self._last_metrics
        flatness_threshold = config.get_spectral_flatness_threshold()
        change_threshold = config.get_fingerprint_change_threshold()

        for canvas in (self._flatness_canvas, self._hamming_canvas):
            canvas.delete("all")

        w_flat = self._flatness_canvas.winfo_width()
        w_ham = self._hamming_canvas.winfo_width()
        h = METER_H

        if w_flat <= 1:
            return

        # ── Flatness bar ───────────────────────────────────────────────────
        if result.flatness is None:
            self._flatness_canvas.create_rectangle(0, 0, w_flat, h, fill=TEXT_DIM, outline="")
        else:
            fill_w = max(1, int(w_flat * result.flatness))
            color = TEXT_GREEN if result.flatness <= flatness_threshold else TEXT_RED
            self._flatness_canvas.create_rectangle(0, 0, fill_w, h, fill=color, outline="")
            tick_x = int(w_flat * flatness_threshold)
            self._flatness_canvas.create_line(tick_x, 0, tick_x, h, fill=TEXT_MAIN, width=1)

        # ── Hamming / change bar ───────────────────────────────────────────
        if w_ham <= 1:
            return

        if result.hamming_ratio is None:
            self._hamming_canvas.create_rectangle(0, 0, w_ham, h, fill=TEXT_DIM, outline="")
        else:
            fill_w = max(1, int(w_ham * result.hamming_ratio))
            color = TEXT_GREEN if result.hamming_ratio <= change_threshold else TEXT_RED
            self._hamming_canvas.create_rectangle(0, 0, fill_w, h, fill=color, outline="")
            tick_x = int(w_ham * change_threshold)
            self._hamming_canvas.create_line(tick_x, 0, tick_x, h, fill=TEXT_MAIN, width=1)

    # ── Actions ────────────────────────────────────────────────────────────

    def _install_update(self):
        """Handle update button click."""
        if self.on_install_update:
            self.on_install_update()

    def _show(self):
        self._root.deiconify()
        self._root.lift()
        self._root.focus_force()
        self._visible = True

    def _hide(self):
        self._root.withdraw()
        self._visible = False

    def _on_close(self):
        """Close to tray: hides the window, then releases it if nothing else is open."""
        self._hide()
        self._close_if_idle()

    def _on_settings_saved(self):
        with self._lock:
            self._state.settings_saved(config.is_configured())

    def _open_settings(self):
        self._settings_window.show()

    def _trigger_fingerprint(self):
        if self.on_fingerprint_now:
            self.on_fingerprint_now()

    def _do_quit(self):
        self._teardown()
        self.on_quit()
