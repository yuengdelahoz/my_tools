#!/usr/bin/env python3
"""Fullscreen multi-monitor lock screen that authenticates via unix_chkpwd."""

import fcntl
import getpass
import os
import subprocess
import sys
import threading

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
        timeout=10,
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
        self.initial_dpms_scheduled = False
        self.inactivity_timer_id: int | None = None
        self.fade_timer_id: int | None = None
        self.grab_timer_id: int | None = None
        self.grab_window: Gtk.Window | None = None
        self.last_fade_rgb: tuple[int, int, int] | None = None
        self.verifying = False
        self.primary_button_handler: int | None = None
        _, px, py = self.display.get_default_seat().get_pointer().get_position()
        self.last_pointer_pos = (int(px), int(py))
        self.grabbed = False
        self.window_geometries: dict[Gtk.Window, Gdk.Rectangle] = {}
        self.startup_window_handlers: dict[Gtk.Window, list[int]] = {}
        self.clock_handlers: dict[Gtk.Window, tuple[object, int]] = {}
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
            geo = self.display.get_monitor(i).get_geometry()
            win = self._create_window(i, geo, is_primary=(i == primary_idx))
            self.windows.append(win)

        self.screen.connect("monitors-changed", self._on_monitors_changed)
        self._set_fade_level(self.fade_level)
        for win in self.windows:
            win.show_all()

    def _create_window(
        self, monitor_idx: int, geo: Gdk.Rectangle, is_primary: bool
    ) -> Gtk.Window:
        win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        win.set_decorated(False)
        win.set_keep_above(True)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        win.connect("delete-event", lambda *_: True)

        self.window_geometries[win] = geo
        win.move(geo.x, geo.y)
        win.fullscreen_on_monitor(self.screen, monitor_idx)

        win.add_events(
            Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.SCROLL_MASK
            | Gdk.EventMask.KEY_PRESS_MASK
            | Gdk.EventMask.KEY_RELEASE_MASK
            | Gdk.EventMask.FOCUS_CHANGE_MASK
        )
        win.connect("motion-notify-event", self._on_motion)
        win.connect("button-press-event", self._on_user_activity)
        win.connect("button-release-event", self._on_release_activity)
        win.connect("scroll-event", self._on_user_activity)
        win.connect("key-press-event", self._on_user_activity)
        win.connect("key-release-event", self._on_release_activity)
        win.connect("grab-broken-event", self._on_grab_broken)
        win.connect("focus-in-event", self._on_focus_in)
        win.connect("focus-out-event", self._on_focus_out)
        win.connect("map-event", self._on_window_map)
        if self.ready_file and not self.ready_signaled:
            self.startup_window_handlers[win] = [
                win.connect("configure-event", self._on_window_configure),
                win.connect_after("draw", self._on_window_draw),
            ]

        if is_primary:
            self.primary_window = win
            self.primary_button_handler = win.connect(
                "button-press-event", self._on_button_press
            )
            if self.prompt_box is not None:
                win.add(self.prompt_box)
            else:
                self._build_prompt(win)

        return win

    def _build_prompt(self, win: Gtk.Window) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_opacity(self.fade_level)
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
        self.entry.connect("button-release-event", self._on_release_activity)
        self.entry.connect("scroll-event", self._on_user_activity)
        self.entry.connect("key-press-event", self._on_user_activity)
        self.entry.connect("key-release-event", self._on_release_activity)
        self.entry.connect("changed", self._on_user_activity)
        self.entry.connect("focus-out-event", self._on_entry_focus_out)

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
        rgb = (round(11 * level), round(13 * level), round(16 * level))
        if rgb != self.last_fade_rgb:
            self.last_fade_rgb = rgb
            r, g, b = rgb
            self.fade_css.load_from_data(
                f"window {{ background-color: #{r:02x}{g:02x}{b:02x}; }}".encode("ascii")
            )

    def _refresh_pointer_pos(self) -> None:
        _, px, py = self.display.get_default_seat().get_pointer().get_position()
        self.last_pointer_pos = (int(px), int(py))

    def _restore_focus(self) -> None:
        if self.primary_window is not None:
            self.primary_window.present()
        if self.entry is not None:
            self.entry.grab_focus()

    def _schedule_grab(self, delay_ms: int = 100) -> None:
        if self.grab_timer_id is not None:
            return
        self.grab_timer_id = GLib.timeout_add(delay_ms, self._try_grab)

    def _disconnect_window_startup_handlers(self, win: Gtk.Window) -> None:
        for handler_id in self.startup_window_handlers.pop(win, ()):
            win.disconnect(handler_id)
        clock_entry = self.clock_handlers.pop(win, None)
        if clock_entry is not None:
            frame_clock, handler_id = clock_entry
            frame_clock.disconnect(handler_id)
        self.drawn_windows.discard(win)
        self.ready_windows.discard(win)

    def _disconnect_startup_handlers(self) -> None:
        for win in list(self.startup_window_handlers):
            self._disconnect_window_startup_handlers(win)
        for win in list(self.clock_handlers):
            self._disconnect_window_startup_handlers(win)
        self.drawn_windows.clear()
        self.ready_windows.clear()

    def _cancel_timers(self) -> None:
        for attr in (
            "initial_dpms_timer_id",
            "inactivity_timer_id",
            "fade_timer_id",
            "grab_timer_id",
        ):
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

    def _on_monitors_changed(self, *_args) -> None:
        n_monitors = self.display.get_n_monitors()
        if n_monitors <= 0:
            return
        primary_idx = 0
        for i in range(n_monitors):
            if self.display.get_monitor(i).is_primary():
                primary_idx = i
                break

        old_primary = self.primary_window
        keep_count = min(len(self.windows), n_monitors)
        for i in range(keep_count):
            win = self.windows[i]
            geo = self.display.get_monitor(i).get_geometry()
            self.window_geometries[win] = geo
            win.move(geo.x, geo.y)
            win.fullscreen_on_monitor(self.screen, i)
            if self.ready_file and not self.ready_signaled and not self._covers_monitor(win):
                self.drawn_windows.discard(win)
                self.ready_windows.discard(win)
            win.queue_draw()

        new_primary = self.windows[primary_idx] if primary_idx < keep_count else None
        if new_primary is not old_primary and old_primary is not None:
            self.grabbed = False
            self.grab_window = None
            if self.primary_button_handler is not None:
                old_primary.disconnect(self.primary_button_handler)
                self.primary_button_handler = None
            if self.prompt_box is not None and self.prompt_box.get_parent() is old_primary:
                old_primary.remove(self.prompt_box)
            self.corner_clicks = 0

        for i in range(keep_count, n_monitors):
            geo = self.display.get_monitor(i).get_geometry()
            win = self._create_window(i, geo, is_primary=(i == primary_idx))
            self.windows.append(win)
            win.show_all()

        if new_primary is not None and new_primary is not old_primary:
            self.primary_window = new_primary
            self.primary_button_handler = new_primary.connect(
                "button-press-event", self._on_button_press
            )
            if self.prompt_box is not None:
                new_primary.add(self.prompt_box)
                self.prompt_box.show_all()
            else:
                self._build_prompt(new_primary)

        while len(self.windows) > n_monitors:
            extra = self.windows.pop()
            self._disconnect_window_startup_handlers(extra)
            self.window_geometries.pop(extra, None)
            if extra is self.grab_window:
                self.grabbed = False
                self.grab_window = None
            extra.destroy()

        self._refresh_pointer_pos()
        if self.grabbed and self.grab_window is not self.primary_window:
            self.grabbed = False
            self.grab_window = None
            self._schedule_grab(100)
        elif not self.grabbed:
            self._schedule_grab(100)
        else:
            self._restore_focus()

    def _on_window_map(self, win: Gtk.Window, *_args) -> bool:
        if self.ready_file and not self.ready_signaled:
            gdk_win = win.get_window()
            if gdk_win is not None and win not in self.clock_handlers:
                frame_clock = gdk_win.get_frame_clock()
                if frame_clock is not None:
                    handler_id = frame_clock.connect(
                        "after-paint", self._on_after_paint, win
                    )
                    self.clock_handlers[win] = (frame_clock, handler_id)
        win.queue_draw()
        if win is self.primary_window and not self.grabbed:
            self._schedule_grab(100)
        return False

    def _on_grab_broken(self, win: Gtk.Window, *_args) -> bool:
        if (
            self.grab_window is None
            or win is self.grab_window
            or win is self.primary_window
        ):
            self.grabbed = False
            self.grab_window = None
            self._schedule_grab(100)
        return False

    def _on_focus_in(self, win: Gtk.Window, *_args) -> bool:
        if win is not self.primary_window:
            self._restore_focus()
        return False

    def _on_focus_out(self, win: Gtk.Window, *_args) -> bool:
        if win is self.primary_window:
            if self.grabbed:
                self._restore_focus()
            else:
                self._schedule_grab(100)
        return False

    def _on_entry_focus_out(self, *_args) -> bool:
        if self.grabbed and self.entry is not None and self.entry.get_mapped():
            self.entry.grab_focus()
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
        self._disconnect_startup_handlers()
        if self.inactivity_timer_id is None and self.initial_dpms_timer_id is None:
            self.initial_dpms_timer_id = GLib.timeout_add(500, self._turn_off_screens)

    def _on_motion(self, _win: Gtk.Window, event: Gdk.EventMotion) -> bool:
        pos = (int(event.x_root), int(event.y_root))
        dx = pos[0] - self.last_pointer_pos[0]
        dy = pos[1] - self.last_pointer_pos[1]
        if dx * dx + dy * dy <= 16:
            return False
        self.last_pointer_pos = pos
        return self._on_user_activity()

    def _on_release_activity(self, *_args) -> bool:
        if (
            not self.grabbed
            or self.initial_dpms_timer_id is not None
            or (self.ready_file is not None and not self.ready_signaled)
        ):
            return False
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
                self.display.get_default_seat().ungrab()
                Gtk.main_quit()
        else:
            self.corner_clicks = 0
        return False

    def _turn_off_screens(self) -> bool:
        self.initial_dpms_timer_id = None
        if self.fade_timer_id is not None:
            GLib.source_remove(self.fade_timer_id)
            self.fade_timer_id = None
        self._set_fade_level(0.0)
        try:
            subprocess.run(
                ["xset", "+dpms", "dpms", "force", "off"],
                check=False,
                timeout=2,
            )
        except (subprocess.SubprocessError, OSError):
            pass
        self._refresh_pointer_pos()
        return False

    def _try_grab(self) -> bool:
        if (
            self.primary_window is None
            or not self.primary_window.get_mapped()
            or self.primary_window.get_window() is None
        ):
            self.grabbed = False
            self.grab_window = None
            self.grab_timer_id = None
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
            self.grab_window = self.primary_window
            self.grab_timer_id = None
            self._refresh_pointer_pos()
            self._restore_focus()
            self._maybe_signal_ready()
            if not self.initial_dpms_scheduled:
                self.initial_dpms_scheduled = True
                if (
                    self.ready_file is None
                    and self.inactivity_timer_id is None
                    and self.fade_timer_id is None
                ):
                    self.initial_dpms_timer_id = GLib.timeout_add(
                        500, self._turn_off_screens
                    )
            return False
        return True

    def _on_submit(self, entry: Gtk.Entry) -> None:
        if self.verifying:
            return
        password = entry.get_text()
        self.verifying = True
        threading.Thread(
            target=self._verify_password_worker,
            args=(password,),
            daemon=True,
        ).start()

    def _verify_password_worker(self, password: str) -> None:
        ok = False
        try:
            ok = verify_password(password)
        finally:
            GLib.idle_add(self._on_verify_done, ok)

    def _on_verify_done(self, ok: bool) -> bool:
        self.verifying = False
        if ok:
            self._cancel_timers()
            self.display.get_default_seat().ungrab()
            Gtk.main_quit()
        elif self.entry is not None:
            self.entry.set_text("")
            if self.status:
                self.status.set_text("Contraseña incorrecta")
            self.entry.grab_focus()
        return False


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
