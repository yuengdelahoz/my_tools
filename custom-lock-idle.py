#!/usr/bin/env python3
"""X11 idle monitor that launches custom-lock.py after 5 minutes of inactivity."""

import ctypes
import fcntl
import glob
import os
import signal
import subprocess
import sys
import time

IDLE_THRESHOLD_MS = 300_000
GRACE_SECONDS = 20.0
GRACE_STEP_SECONDS = 0.1
INHIBIT_CHECK_SECONDS = 2.0
READY_TIMEOUT_SECONDS = 5.0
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


class XRRScreenResources(ctypes.Structure):
    _fields_ = [
        ("timestamp", ctypes.c_ulong),
        ("configTimestamp", ctypes.c_ulong),
        ("ncrtc", ctypes.c_int),
        ("crtcs", ctypes.POINTER(ctypes.c_ulong)),
        ("noutput", ctypes.c_int),
        ("outputs", ctypes.POINTER(ctypes.c_ulong)),
        ("nmode", ctypes.c_int),
        ("modes", ctypes.c_void_p),
    ]


class XRRCrtcInfo(ctypes.Structure):
    _fields_ = [
        ("timestamp", ctypes.c_ulong),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_uint),
        ("height", ctypes.c_uint),
        ("mode", ctypes.c_ulong),
        ("rotation", ctypes.c_ushort),
        ("noutput", ctypes.c_int),
        ("outputs", ctypes.POINTER(ctypes.c_ulong)),
        ("rotations", ctypes.c_ushort),
        ("npossible", ctypes.c_int),
        ("possible", ctypes.POINTER(ctypes.c_ulong)),
    ]


class XRRCrtcGamma(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_int),
        ("red", ctypes.POINTER(ctypes.c_ushort)),
        ("green", ctypes.POINTER(ctypes.c_ushort)),
        ("blue", ctypes.POINTER(ctypes.c_ushort)),
    ]


def is_camera_active() -> bool:
    devices = glob.glob("/dev/video*")
    if not devices:
        return False
    try:
        result = subprocess.run(
            ["fuser", "-s", *devices],
            capture_output=True,
            timeout=2,
            check=False,
        )
        return result.returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


def is_microphone_active() -> bool:
    try:
        result = subprocess.run(
            ["pactl", "list", "sources", "short"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if result.returncode != 0:
            return False
        for line in result.stdout.splitlines():
            cols = line.split("\t")
            if len(cols) >= 5 and not cols[1].endswith(".monitor") and cols[4] == "RUNNING":
                return True
        return False
    except (subprocess.SubprocessError, OSError):
        return False


def is_inhibited() -> bool:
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
            return True
    except (subprocess.SubprocessError, OSError):
        pass
    return is_microphone_active() or is_camera_active()


def wait_if_locked(lock_path: str, on_locked=None) -> bool:
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            if on_locked is not None:
                on_locked()
            fcntl.flock(fd, fcntl.LOCK_SH)
            return True
    finally:
        os.close(fd)


def capture_crtc_gammas(
    xrr, display, root
) -> dict[int, tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]]:
    saved: dict[int, tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]] = {}
    resources = xrr.XRRGetScreenResourcesCurrent(display, root)
    if not resources:
        return saved
    try:
        res = resources.contents
        for i in range(res.ncrtc):
            crtc = int(res.crtcs[i])
            crtc_info = xrr.XRRGetCrtcInfo(display, resources, crtc)
            if not crtc_info:
                continue
            try:
                if crtc_info.contents.mode == 0 or crtc_info.contents.noutput <= 0:
                    continue
            finally:
                xrr.XRRFreeCrtcInfo(crtc_info)

            gamma = xrr.XRRGetCrtcGamma(display, crtc)
            if not gamma:
                continue
            try:
                size = gamma.contents.size
                if size <= 0:
                    continue
                red = tuple(int(gamma.contents.red[j]) for j in range(size))
                green = tuple(int(gamma.contents.green[j]) for j in range(size))
                blue = tuple(int(gamma.contents.blue[j]) for j in range(size))
                saved[crtc] = (red, green, blue)
            finally:
                xrr.XRRFreeGamma(gamma)
    finally:
        xrr.XRRFreeScreenResources(resources)
    return saved


def apply_crtc_gammas(
    x11,
    xrr,
    display,
    saved_gammas: dict[int, tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]],
    scale: float,
) -> None:
    if not saved_gammas:
        return
    scale = max(0.0, min(1.0, scale))
    for crtc, (red, green, blue) in saved_gammas.items():
        size = len(red)
        gamma = xrr.XRRAllocGamma(size)
        if not gamma:
            continue
        try:
            if scale == 1.0:
                for j in range(size):
                    gamma.contents.red[j] = red[j]
                    gamma.contents.green[j] = green[j]
                    gamma.contents.blue[j] = blue[j]
            else:
                for j in range(size):
                    gamma.contents.red[j] = int(round(red[j] * scale))
                    gamma.contents.green[j] = int(round(green[j] * scale))
                    gamma.contents.blue[j] = int(round(blue[j] * scale))
            xrr.XRRSetCrtcGamma(display, crtc, gamma)
        finally:
            xrr.XRRFreeGamma(gamma)
    x11.XSync(display, 0)


def _unlink_quiet(path: str | None) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _handle_exit_signal(_signum, _frame) -> None:
    raise SystemExit(0)


def _ignore_x11_error(_display, _event) -> int:
    return 0


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_exit_signal)
    signal.signal(signal.SIGINT, _handle_exit_signal)

    x11 = ctypes.CDLL("libX11.so.6")
    xss = ctypes.CDLL("libXss.so.1")
    xrr = ctypes.CDLL("libXrandr.so.2")

    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.restype = ctypes.c_int
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XFree.argtypes = [ctypes.c_void_p]
    x11.XFree.restype = ctypes.c_int
    x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XSync.restype = ctypes.c_int
    x_error_handler_type = ctypes.CFUNCTYPE(
        ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p
    )
    x11.XSetErrorHandler.argtypes = [x_error_handler_type]
    x11.XSetErrorHandler.restype = ctypes.c_void_p

    xss.XScreenSaverAllocInfo.argtypes = []
    xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(XScreenSaverInfo)
    xss.XScreenSaverQueryInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(XScreenSaverInfo),
    ]
    xss.XScreenSaverQueryInfo.restype = ctypes.c_int

    xrr.XRRGetScreenResourcesCurrent.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    xrr.XRRGetScreenResourcesCurrent.restype = ctypes.POINTER(XRRScreenResources)
    xrr.XRRFreeScreenResources.argtypes = [ctypes.POINTER(XRRScreenResources)]
    xrr.XRRFreeScreenResources.restype = None
    xrr.XRRGetCrtcInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(XRRScreenResources),
        ctypes.c_ulong,
    ]
    xrr.XRRGetCrtcInfo.restype = ctypes.POINTER(XRRCrtcInfo)
    xrr.XRRFreeCrtcInfo.argtypes = [ctypes.POINTER(XRRCrtcInfo)]
    xrr.XRRFreeCrtcInfo.restype = None
    xrr.XRRGetCrtcGamma.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    xrr.XRRGetCrtcGamma.restype = ctypes.POINTER(XRRCrtcGamma)
    xrr.XRRSetCrtcGamma.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(XRRCrtcGamma),
    ]
    xrr.XRRSetCrtcGamma.restype = None
    xrr.XRRAllocGamma.argtypes = [ctypes.c_int]
    xrr.XRRAllocGamma.restype = ctypes.POINTER(XRRCrtcGamma)
    xrr.XRRFreeGamma.argtypes = [ctypes.POINTER(XRRCrtcGamma)]
    xrr.XRRFreeGamma.restype = None

    display = x11.XOpenDisplay(None)
    if not display:
        print("Error: XOpenDisplay(None) failed", file=sys.stderr)
        return 1

    # Keep a strong reference so ctypes does not GC the callback while libX11 holds it.
    x_error_handler = x_error_handler_type(_ignore_x11_error)
    x11.XSetErrorHandler(x_error_handler)

    info = None
    saved_gammas: (
        dict[int, tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]] | None
    ) = None
    ready_path: str | None = None

    def restore_gamma() -> None:
        nonlocal saved_gammas
        if saved_gammas is not None:
            apply_crtc_gammas(x11, xrr, display, saved_gammas, 1.0)
            saved_gammas = None

    try:
        info = xss.XScreenSaverAllocInfo()
        if not info:
            print("Error: XScreenSaverAllocInfo() failed", file=sys.stderr)
            return 1

        root = x11.XDefaultRootWindow(display)
        lock_path = f"/run/user/{os.getuid()}/custom-lock.lock"

        while True:
            if not xss.XScreenSaverQueryInfo(display, root, info):
                print("Error: XScreenSaverQueryInfo() failed", file=sys.stderr)
                return 1

            idle_ms = info.contents.idle
            if idle_ms < IDLE_THRESHOLD_MS:
                time.sleep(max(1.0, min(30.0, (IDLE_THRESHOLD_MS - idle_ms) / 1000.0)))
                continue

            if is_inhibited():
                time.sleep(30)
                continue

            if wait_if_locked(lock_path):
                continue

            saved_gammas = capture_crtc_gammas(xrr, display, root)
            prev_idle_ms = idle_ms
            grace_start = time.monotonic()
            next_inhibit_check = grace_start + INHIBIT_CHECK_SECONDS
            cancelled = False

            while True:
                if not xss.XScreenSaverQueryInfo(display, root, info):
                    print("Error: XScreenSaverQueryInfo() failed", file=sys.stderr)
                    return 1
                cur_idle_ms = info.contents.idle
                if cur_idle_ms < IDLE_THRESHOLD_MS or cur_idle_ms < prev_idle_ms:
                    restore_gamma()
                    cancelled = True
                    break
                prev_idle_ms = cur_idle_ms

                if time.monotonic() >= next_inhibit_check:
                    if is_inhibited():
                        restore_gamma()
                        cancelled = True
                        break
                    next_inhibit_check = time.monotonic() + INHIBIT_CHECK_SECONDS

                elapsed = time.monotonic() - grace_start
                scale = max(0.0, 1.0 - elapsed / GRACE_SECONDS)
                apply_crtc_gammas(x11, xrr, display, saved_gammas, scale)
                if elapsed >= GRACE_SECONDS:
                    break
                time.sleep(min(GRACE_STEP_SECONDS, GRACE_SECONDS - elapsed))

            if cancelled:
                continue

            if is_inhibited():
                restore_gamma()
                time.sleep(30)
                continue

            if not xss.XScreenSaverQueryInfo(display, root, info):
                print("Error: XScreenSaverQueryInfo() failed", file=sys.stderr)
                return 1
            cur_idle_ms = info.contents.idle
            if cur_idle_ms < IDLE_THRESHOLD_MS or cur_idle_ms < prev_idle_ms:
                restore_gamma()
                continue

            if wait_if_locked(lock_path, on_locked=restore_gamma):
                continue

            ready_path = f"/run/user/{os.getuid()}/custom-lock.ready"
            _unlink_quiet(ready_path)
            env = {**os.environ, "CUSTOM_LOCK_READY_FILE": ready_path}
            try:
                proc = subprocess.Popen(LOCK_CMD, env=env, start_new_session=True)
            except OSError:
                restore_gamma()
                _unlink_quiet(ready_path)
                ready_path = None
                continue

            deadline = time.monotonic() + READY_TIMEOUT_SECONDS
            while proc.poll() is None and not os.path.exists(ready_path):
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)

            if not os.path.exists(ready_path) and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()

            _unlink_quiet(ready_path)
            ready_path = None
            restore_gamma()
            if proc.poll() is None:
                proc.wait()
            time.sleep(5)
    finally:
        restore_gamma()
        _unlink_quiet(ready_path)
        ready_path = None
        if info:
            x11.XFree(info)
        x11.XCloseDisplay(display)


if __name__ == "__main__":
    sys.exit(main())
