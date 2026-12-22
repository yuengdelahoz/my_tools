#!/usr/bin/env python3
"""Fullscreen multi-monitor lock screen that authenticates via unix_chkpwd."""

import fcntl
import getpass
import os
import subprocess
import sys

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk


def verify_password(password: str) -> bool:
    result = subprocess.run(
        ["/usr/sbin/unix_chkpwd", getpass.getuser(), "nullok"],
        input=(password + "\0").encode("utf-8"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


class LockScreen:
    def __init__(self) -> None:
        self.display = Gdk.Display.get_default()
        self.screen = self.display.get_default_screen()
        self.windows: list[Gtk.Window] = []
        self.primary_window: Gtk.Window | None = None
        self.prompt_box: Gtk.Box | None = None
        self.entry: Gtk.Entry | None = None
        self.status: Gtk.Label | None = None
        self.corner_clicks = 0

        self.ready_file = os.environ.get("CUSTOM_LOCK_READY_FILE") or None
        self.fade_level = 0.0 if self.ready_file else 1.0
        self.initial_dpms_timer_id: int | None = None
        self.inactivity_timer_id: int | None = None
        self.fade_timer_id: int | None = None
        _, px, py = self.display.get_default_seat().get_pointer().get_position()
        self.last_pointer_pos = (int(px), int(py))
        self.grabbed = False
        self.window_geometries: dict[Gtk.Window, Gdk.Rectangle] = {}
        self.clock_connected: set[Gtk.Window] = set()
        self.drawn_windows: set[Gtk.Window] = set()
        self.ready_windows: set[Gtk.Window] = set()
        self.ready_signaled = False

        css = Gtk.CssProvider()
        css.load_from_data(
            b"""
            window { background-color: #0b0d10; }
            label { color: #e5e7eb; font-size: 16px; }
            label.title { font-size: 22px; font-weight: bold; }
            label.error { color: #f87171; font-size: 14px; }
            entry {
                background-color: #161b22;
                color: #f9fafb;
                border: 1px solid #30363d;
                border-radius: 6px;
                padding: 8px 12px;
                font-size: 16px;
            }
            """
        )
        Gtk.StyleContext.add_provider_for_screen(
            self.screen, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        self.fade_css = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_screen(
            self.screen, self.fade_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1
        )

        n_monitors = self.display.get_n_monitors()
        primary_idx = 0
        for i in range(n_monitors):
            if self.display.get_monitor(i).is_primary():
                primary_idx = i
                break

        for i in range(n_monitors):
            win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
            win.set_decorated(False)
            win.set_keep_above(True)
            win.set_skip_taskbar_hint(True)
            win.set_skip_pager_hint(True)
            win.connect("delete-event", lambda *_: True)

            geo = self.display.get_monitor(i).get_geometry()
            self.window_geometries[win] = geo
            win.move(geo.x, geo.y)
            win.fullscreen_on_monitor(self.screen, i)

            win.add_events(
                Gdk.EventMask.POINTER_MOTION_MASK
                | Gdk.EventMask.BUTTON_PRESS_MASK
                | Gdk.EventMask.SCROLL_MASK
                | Gdk.EventMask.KEY_PRESS_MASK
            )
            win.connect("motion-notify-event", self._on_motion)
            win.connect("button-press-event", self._on_user_activity)
            win.connect("scroll-event", self._on_user_activity)
            win.connect("key-press-event", self._on_user_activity)
            win.connect("map-event", self._on_window_map)
            win.connect("configure-event", self._on_window_configure)
            win.connect_after("draw", self._on_window_draw)

            if i == primary_idx:
                self.primary_window = win
                win.connect("button-press-event", self._on_button_press)
                self._build_prompt(win)

            self.windows.append(win)

        self._set_fade_level(self.fade_level)
        for win in self.windows:
            win.show_all()

    def _build_prompt(self, win: Gtk.Window) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)
        self.prompt_box = box

        title = Gtk.Label(label=f"Pantalla bloqueada ({getpass.getuser()})")
        title.get_style_context().add_class("title")

        self.entry = Gtk.Entry()
        self.entry.set_visibility(False)
        self.entry.set_placeholder_text("Contraseña")
        self.entry.set_width_chars(24)
        self.entry.connect("activate", self._on_submit)
        self.entry.connect("button-press-event", self._on_user_activity)
        self.entry.connect("scroll-event", self._on_user_activity)
        self.entry.connect("key-press-event", self._on_user_activity)
        self.entry.connect("changed", self._on_user_activity)

        self.status = Gtk.Label(label="")
        self.status.get_style_context().add_class("error")

        box.pack_start(title, False, False, 0)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(self.status, False, False, 0)
        win.add(box)

    def _set_fade_level(self, level: float) -> None:
        level = max(0.0, min(1.0, level))
        self.fade_level = level
        if self.prompt_box is not None:
            self.prompt_box.set_opacity(level)
        r = round(11 * level)
        g = round(13 * level)
        b = round(16 * level)
        self.fade_css.load_from_data(
            f"window {{ background-color: #{r:02x}{g:02x}{b:02x}; }}".encode("ascii")
        )

    def _cancel_timers(self) -> None:
        for attr in ("initial_dpms_timer_id", "inactivity_timer_id", "fade_timer_id"):
            timer_id = getattr(self, attr)
            if timer_id is not None:
                GLib.source_remove(timer_id)
                setattr(self, attr, None)

    def _covers_monitor(self, win: Gtk.Window) -> bool:
        geo = self.window_geometries.get(win)
        if geo is None or not win.get_mapped():
            return False
        gdk_win = win.get_window()
        if gdk_win is None:
            return False
        ok, wx, wy = gdk_win.get_origin()
        if not ok:
            return False
        _, _, ww, wh = gdk_win.get_geometry()
        return (
            wx <= geo.x
            and wy <= geo.y
            and wx + ww >= geo.x + geo.width
            and wy + wh >= geo.y + geo.height
            and win.get_allocated_width() >= geo.width
            and win.get_allocated_height() >= geo.height
        )

    def _on_window_map(self, win: Gtk.Window, *_args) -> bool:
        gdk_win = win.get_window()
        if gdk_win is not None and win not in self.clock_connected:
            frame_clock = gdk_win.get_frame_clock()
            if frame_clock is not None:
                frame_clock.connect("after-paint", self._on_after_paint, win)
                self.clock_connected.add(win)
        win.queue_draw()
        if win is self.primary_window:
            GLib.timeout_add(100, self._try_grab)
        return False

    def _on_window_configure(self, win: Gtk.Window, *_args) -> bool:
        if not self.ready_signaled and not self._covers_monitor(win):
            self.drawn_windows.discard(win)
            self.ready_windows.discard(win)
        win.queue_draw()
        return False

    def _on_window_draw(self, win: Gtk.Window, *_args) -> bool:
        if not self.ready_signaled and self._covers_monitor(win):
            self.drawn_windows.add(win)
        return False

    def _on_after_paint(self, _clock, win: Gtk.Window) -> None:
        if (
            not self.ready_signaled
            and win in self.drawn_windows
            and self._covers_monitor(win)
        ):
            self.ready_windows.add(win)
            self._maybe_signal_ready()

    def _maybe_signal_ready(self) -> None:
        if (
            not self.ready_file
            or self.ready_signaled
            or not self.grabbed
            or len(self.ready_windows) != len(self.windows)
        ):
            return
        self.display.sync()
        failed = False
        for win in self.windows:
            if not self._covers_monitor(win):
                self.drawn_windows.discard(win)
                self.ready_windows.discard(win)
                win.queue_draw()
                failed = True
        if failed:
            return
        os.close(os.open(self.ready_file, os.O_CREAT | os.O_WRONLY, 0o600))
        self.ready_signaled = True
        if self.inactivity_timer_id is None and self.initial_dpms_timer_id is None:
            self.initial_dpms_timer_id = GLib.timeout_add(500, self._turn_off_screens)

    def _on_motion(self, _win: Gtk.Window, event: Gdk.EventMotion) -> bool:
        pos = (int(event.x_root), int(event.y_root))
        if pos == self.last_pointer_pos:
            return False
        self.last_pointer_pos = pos
        return self._on_user_activity()

    def _on_user_activity(self, *_args) -> bool:
        if self.initial_dpms_timer_id is not None:
            GLib.source_remove(self.initial_dpms_timer_id)
            self.initial_dpms_timer_id = None
        if self.fade_timer_id is not None:
            GLib.source_remove(self.fade_timer_id)
            self.fade_timer_id = None
        if self.fade_level != 1.0:
            self._set_fade_level(1.0)
        if self.inactivity_timer_id is not None:
            GLib.source_remove(self.inactivity_timer_id)
        self.inactivity_timer_id = GLib.timeout_add_seconds(30, self._start_fade_out)
        return False

    def _start_fade_out(self) -> bool:
        self.inactivity_timer_id = None
        if self.fade_timer_id is not None:
            GLib.source_remove(self.fade_timer_id)
        self.fade_timer_id = GLib.timeout_add(50, self._step_fade_out)
        return False

    def _step_fade_out(self) -> bool:
        next_level = self.fade_level - 0.01
        if next_level <= 0.0:
            self._set_fade_level(0.0)
            self.fade_timer_id = None
            self._turn_off_screens()
            return False
        self._set_fade_level(next_level)
        return True

    def _on_button_press(self, win: Gtk.Window, event: Gdk.EventButton) -> bool:
        if event.button != 1:
            return False
        width = win.get_allocated_width()
        if event.x >= width - 120 and event.y <= 120:
            self.corner_clicks += 1
            if self.corner_clicks >= 10:
                self._cancel_timers()
                self._set_fade_level(1.0)
                self.display.get_default_seat().ungrab()
                Gtk.main_quit()
        else:
            self.corner_clicks = 0
        return False

    def _turn_off_screens(self) -> bool:
        self.initial_dpms_timer_id = None
        subprocess.run(["xset", "+dpms"], check=False)
        subprocess.run(["xset", "dpms", "force", "off"], check=False)
        return False

    def _try_grab(self) -> bool:
        if not self.primary_window or not self.primary_window.get_window():
            return False
        seat = self.display.get_default_seat()
        status = seat.grab(
            self.primary_window.get_window(),
            Gdk.SeatCapabilities.ALL,
            True,
            None,
            None,
            None,
        )
        if status == Gdk.GrabStatus.SUCCESS:
            self.grabbed = True
            _, px, py = seat.get_pointer().get_position()
            self.last_pointer_pos = (int(px), int(py))
            self.primary_window.present()
            if self.entry:
                self.entry.grab_focus()
            self._maybe_signal_ready()
            if (
                self.ready_file is None
                and self.inactivity_timer_id is None
                and self.initial_dpms_timer_id is None
            ):
                self.initial_dpms_timer_id = GLib.timeout_add(
                    500, self._turn_off_screens
                )
            return False
        return True

    def _on_submit(self, entry: Gtk.Entry) -> None:
        password = entry.get_text()
        if verify_password(password):
            self._cancel_timers()
            self._set_fade_level(1.0)
            self.display.get_default_seat().ungrab()
            Gtk.main_quit()
        else:
            entry.set_text("")
            if self.status:
                self.status.set_text("Contraseña incorrecta")
            entry.grab_focus()


def main() -> int:
    lock_path = f"/run/user/{os.getuid()}/custom-lock.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        LockScreen()
        Gtk.main()
        return 0
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main())
