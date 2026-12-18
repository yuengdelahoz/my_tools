#!/usr/bin/env python3
"""X11 idle monitor that launches custom-lock.py after 5 minutes of inactivity."""

import ctypes
import fcntl
import os
import subprocess
import sys
import time

IDLE_THRESHOLD_MS = 300_000
LOCK_CMD = [
    "/usr/bin/systemd-inhibit",
    "--what=sleep:idle",
    "--who=Custom Lock",
    "--why=Bloqueo sin suspension",
    "--mode=block",
    "/home/yuengdelahoz/.local/bin/custom-lock.py",
]


class XScreenSaverInfo(ctypes.Structure):
    _fields_ = [
        ("window", ctypes.c_ulong),
        ("state", ctypes.c_int),
        ("kind", ctypes.c_int),
        ("til_or_since", ctypes.c_ulong),
        ("idle", ctypes.c_ulong),
        ("eventMask", ctypes.c_ulong),
    ]


def main() -> int:
    x11 = ctypes.CDLL("libX11.so.6")
    xss = ctypes.CDLL("libXss.so.1")

    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.restype = ctypes.c_int
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XFree.argtypes = [ctypes.c_void_p]
    x11.XFree.restype = ctypes.c_int

    xss.XScreenSaverAllocInfo.argtypes = []
    xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(XScreenSaverInfo)
    xss.XScreenSaverQueryInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(XScreenSaverInfo),
    ]
    xss.XScreenSaverQueryInfo.restype = ctypes.c_int

    display = x11.XOpenDisplay(None)
    if not display:
        print("Error: XOpenDisplay(None) failed", file=sys.stderr)
        return 1

    info = None
    try:
        info = xss.XScreenSaverAllocInfo()
        if not info:
            print("Error: XScreenSaverAllocInfo() failed", file=sys.stderr)
            return 1

        root = x11.XDefaultRootWindow(display)
        while True:
            if not xss.XScreenSaverQueryInfo(display, root, info):
                print("Error: XScreenSaverQueryInfo() failed", file=sys.stderr)
                return 1

            idle_ms = info.contents.idle
            if idle_ms < IDLE_THRESHOLD_MS:
                time.sleep(max(1.0, min(30.0, (IDLE_THRESHOLD_MS - idle_ms) / 1000.0)))
                continue

            try:
                inhibit_check = subprocess.run(
                    [
                        "gdbus",
                        "call",
                        "--session",
                        "--dest",
                        "org.gnome.SessionManager",
                        "--object-path",
                        "/org/gnome/SessionManager",
                        "--method",
                        "org.gnome.SessionManager.IsInhibited",
                        "8",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                if (
                    inhibit_check.returncode == 0
                    and inhibit_check.stdout.strip() == "(true,)"
                ):
                    time.sleep(30)
                    continue
            except (subprocess.SubprocessError, OSError):
                pass

            if not xss.XScreenSaverQueryInfo(display, root, info):
                print("Error: XScreenSaverQueryInfo() failed", file=sys.stderr)
                return 1
            if info.contents.idle < IDLE_THRESHOLD_MS:
                continue

            lock_path = f"/run/user/{os.getuid()}/custom-lock.lock"
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    fcntl.flock(fd, fcntl.LOCK_SH)
                    continue
            finally:
                os.close(fd)

            subprocess.run(LOCK_CMD, check=False)
            time.sleep(5)
    finally:
        if info:
            x11.XFree(info)
        x11.XCloseDisplay(display)


if __name__ == "__main__":
    sys.exit(main())
