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
        self.entry: Gtk.Entry | None = None
        self.status: Gtk.Label | None = None
        self.corner_clicks = 0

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
            win.move(geo.x, geo.y)
            win.fullscreen_on_monitor(self.screen, i)

            if i == primary_idx:
                self.primary_window = win
                win.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
                win.connect("button-press-event", self._on_button_press)
                self._build_prompt(win)
                win.connect("map-event", self._on_map)

            win.show_all()
            self.windows.append(win)

    def _build_prompt(self, win: Gtk.Window) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)

        title = Gtk.Label(label=f"Pantalla bloqueada ({getpass.getuser()})")
        title.get_style_context().add_class("title")

        self.entry = Gtk.Entry()
        self.entry.set_visibility(False)
        self.entry.set_placeholder_text("Contraseña")
        self.entry.set_width_chars(24)
        self.entry.connect("activate", self._on_submit)

        self.status = Gtk.Label(label="")
        self.status.get_style_context().add_class("error")

        box.pack_start(title, False, False, 0)
        box.pack_start(self.entry, False, False, 0)
        box.pack_start(self.status, False, False, 0)
        win.add(box)

    def _on_map(self, *_args) -> bool:
        GLib.timeout_add(100, self._try_grab)
        return False

    def _on_button_press(self, win: Gtk.Window, event: Gdk.EventButton) -> bool:
        if event.button != 1:
            return False
        width = win.get_allocated_width()
        if event.x >= width - 120 and event.y <= 120:
            self.corner_clicks += 1
            if self.corner_clicks >= 10:
                self.display.get_default_seat().ungrab()
                Gtk.main_quit()
        else:
            self.corner_clicks = 0
        return False

    def _turn_off_screens(self) -> bool:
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
            self.primary_window.present()
            if self.entry:
                self.entry.grab_focus()
            GLib.timeout_add(500, self._turn_off_screens)
            return False
        return True

    def _on_submit(self, entry: Gtk.Entry) -> None:
        password = entry.get_text()
        if verify_password(password):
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
