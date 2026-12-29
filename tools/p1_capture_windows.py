"""Local Windows P1 acceptance probe. Run with --help for usage."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time
import uuid

from reliability_windows import AcceptanceFailure, InstalledCli, require

BASELINE = "bff221ad7a22184a4b68564ead4294d0f6684b50"
WORD = C.c_size_t
LRESULT = C.c_ssize_t
PM_V2 = C.c_void_p(-4)
INSET = 40
PATCH = 14
TOLERANCE = 1
VK_F8 = 0x77
LEFT_DOWN, LEFT_UP = 0x0201, 0x0202
KEY_DOWN, KEY_UP = 0x0100, 0x0101
COLORS = ((224, 48, 64), (48, 188, 80), (48, 96, 224), (232, 176, 48))


def utc():
    return datetime.now(timezone.utc).isoformat()


def rectangle(row):
    return tuple(row[key] for key in ("x", "y", "width", "height"))


def corners(width, height):
    right, bottom = width - 1 - INSET, height - 1 - INSET
    return ((INSET, INSET), (right, INSET), (INSET, bottom), (right, bottom))


def desktop_point(frame_point, rect):
    x, y = frame_point
    left, top, width, height = rect
    require(0 <= x < width and 0 <= y < height, "Frame point outside the selected display.")
    return left + x, top + y


def absolute_axis(pixel, origin, extent):
    require(0 <= pixel - origin < extent <= 65536, "Unsupported desktop extent or point.")
    # Aim at the middle of the Win32 normalized bin for this desktop pixel.
    return ((2 * (pixel - origin) + 1) * 65536) // (2 * extent)


def signed_word(value):
    return C.c_int16(value & 0xFFFF).value


def within(actual, expected):
    return all(abs(a - e) <= TOLERANCE for a, e in zip(actual, expected))


def pixel_rgb(pixels, width, point):
    x, y = point
    offset = (y * width + x) * 4
    blue, green, red = pixels[offset:offset + 3]
    return red, green, blue


def marker_colors(stage):
    return tuple(COLORS[(index + stage) % len(COLORS)] for index in range(len(COLORS)))


def close_color(actual, expected):
    return all(abs(a - e) <= 12 for a, e in zip(actual, expected))


def select_targets(displays, managed, physical, virtual_name):
    physical_rows = [row for row in displays if row["device"].casefold() == physical.casefold()]
    virtual_rows = [row for row in managed if row.get("name") == virtual_name]
    require(len(physical_rows) == 1, "Select one active physical GDI display from --list.")
    require(len(virtual_rows) == 1, "Select one Virtumon-managed display by name.")
    owned = virtual_rows[0]
    require(owned.get("status") == "active" and owned.get("backend") == "sudovda"
            and owned.get("id") and owned.get("device"), "The managed SudoVDA display is not active.")
    require(not any(row.get("device") == physical_rows[0]["device"] for row in managed),
            "The physical selection refers to a managed virtual display.")
    active_virtual = [row for row in displays if row["device"] == owned["device"]]
    require(len(active_virtual) == 1 and rectangle(active_virtual[0]) == rectangle(owned),
            "The managed SudoVDA binding disagrees with live display discovery.")
    px, py, pw, ph = rectangle(physical_rows[0])
    vx, vy, vw, vh = rectangle(active_virtual[0])
    require(px + pw <= vx or vx + vw <= px or py + ph <= vy or vy + vh <= py,
            "The physical and virtual displays must be extended, with distinct rectangles.")
    return (("physical", physical_rows[0], None), ("sudo_vda", active_virtual[0], owned))


class Paint(C.Structure):
    _fields_ = [("dc", W.HDC), ("erase", W.BOOL), ("rect", W.RECT),
                ("restore", W.BOOL), ("update", W.BOOL), ("reserved", C.c_byte * 32)]


class BitmapHeader(C.Structure):
    _fields_ = [("size", W.DWORD), ("width", W.LONG), ("height", W.LONG),
                ("planes", W.WORD), ("bits", W.WORD), ("compression", W.DWORD),
                ("image_size", W.DWORD), ("x_ppm", W.LONG), ("y_ppm", W.LONG),
                ("used", W.DWORD), ("important", W.DWORD)]


class DisplayDevice(C.Structure):
    _fields_ = [("size", W.DWORD), ("name", W.WCHAR * 32), ("description", W.WCHAR * 128),
                ("flags", W.DWORD), ("id", W.WCHAR * 128), ("key", W.WCHAR * 128)]


class Mouse(C.Structure):
    _fields_ = [("x", W.LONG), ("y", W.LONG), ("data", W.DWORD),
                ("flags", W.DWORD), ("time", W.DWORD), ("tag", WORD)]


class Keyboard(C.Structure):
    _fields_ = [("key", W.WORD), ("scan", W.WORD), ("flags", W.DWORD),
                ("time", W.DWORD), ("tag", WORD)]


class InputData(C.Union):
    _fields_ = [("mouse", Mouse), ("keyboard", Keyboard)]


class Input(C.Structure):
    _fields_ = [("kind", W.DWORD), ("data", InputData)]


def bind(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


def checked(result, operation):
    if not result:
        raise AcceptanceFailure(f"{operation} failed (Win32 error {C.get_last_error()}).")
    return result


class Windows:
    def __init__(self):
        user, gdi, kernel = (C.WinDLL(name, use_last_error=True)
                             for name in ("user32", "gdi32", "kernel32"))
        self.proc_type = C.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)

        class WindowClass(C.Structure):
            _fields_ = [("style", W.UINT), ("proc", self.proc_type),
                        ("class_extra", C.c_int), ("window_extra", C.c_int),
                        ("instance", W.HINSTANCE), ("icon", W.HICON),
                        ("cursor", W.HANDLE), ("background", W.HBRUSH),
                        ("menu", W.LPCWSTR), ("name", W.LPCWSTR)]

        self.window_class = WindowClass
        self.instance = bind(kernel, "GetModuleHandleW", W.HINSTANCE, W.LPCWSTR)(None)
        self.set_dpi = bind(user, "SetProcessDpiAwarenessContext", W.BOOL, W.HANDLE)
        self.get_dpi = bind(user, "GetDpiForWindow", W.UINT, W.HWND)
        self.register = bind(user, "RegisterClassW", W.ATOM, C.POINTER(WindowClass))
        self.unregister = bind(user, "UnregisterClassW", W.BOOL, W.LPCWSTR, W.HINSTANCE)
        self.create = bind(user, "CreateWindowExW", W.HWND, W.DWORD, W.LPCWSTR, W.LPCWSTR,
                           W.DWORD, C.c_int, C.c_int, C.c_int, C.c_int,
                           W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID)
        self.destroy = bind(user, "DestroyWindow", W.BOOL, W.HWND)
        self.show = bind(user, "ShowWindow", W.BOOL, W.HWND, C.c_int)
        self.place = bind(user, "SetWindowPos", W.BOOL, W.HWND, W.HWND, C.c_int,
                          C.c_int, C.c_int, C.c_int, W.UINT)
        self.default_proc = bind(user, "DefWindowProcW", LRESULT, W.HWND, W.UINT,
                                 W.WPARAM, W.LPARAM)
        self.peek = bind(user, "PeekMessageW", W.BOOL, C.POINTER(W.MSG), W.HWND,
                         W.UINT, W.UINT, W.UINT)
        self.translate = bind(user, "TranslateMessage", W.BOOL, C.POINTER(W.MSG))
        self.dispatch = bind(user, "DispatchMessageW", LRESULT, C.POINTER(W.MSG))
        self.begin = bind(user, "BeginPaint", W.HDC, W.HWND, C.POINTER(Paint))
        self.end = bind(user, "EndPaint", W.BOOL, W.HWND, C.POINTER(Paint))
        self.fill = bind(user, "FillRect", C.c_int, W.HDC, C.POINTER(W.RECT), W.HBRUSH)
        self.draw_text = bind(user, "DrawTextW", C.c_int, W.HDC, W.LPCWSTR, C.c_int,
                              C.POINTER(W.RECT), W.UINT)
        self.invalidate = bind(user, "InvalidateRect", W.BOOL, W.HWND, C.POINTER(W.RECT), W.BOOL)
        self.update = bind(user, "UpdateWindow", W.BOOL, W.HWND)
        self.brush = bind(gdi, "CreateSolidBrush", W.HBRUSH, W.DWORD)
        self.delete = bind(gdi, "DeleteObject", W.BOOL, W.HANDLE)
        self.foreground = bind(user, "GetForegroundWindow", W.HWND)
        self.focus = bind(user, "GetFocus", W.HWND)
        self.at_point = bind(user, "WindowFromPoint", W.HWND, W.POINT)
        self.get_cursor = bind(user, "GetCursorPos", W.BOOL, C.POINTER(W.POINT))
        self.get_client = bind(user, "GetClientRect", W.BOOL, W.HWND, C.POINTER(W.RECT))
        self.client_to_screen = bind(user, "ClientToScreen", W.BOOL, W.HWND, C.POINTER(W.POINT))
        self.metrics = bind(user, "GetSystemMetrics", C.c_int, C.c_int)
        self.async_key = bind(user, "GetAsyncKeyState", W.SHORT, C.c_int)
        self.extra = bind(user, "GetMessageExtraInfo", LRESULT)
        self.send = bind(user, "SendInput", W.UINT, W.UINT, C.POINTER(Input), C.c_int)
        self.devices = bind(user, "EnumDisplayDevicesW", W.BOOL, W.LPCWSTR, W.DWORD,
                            C.POINTER(DisplayDevice), W.DWORD)
        self.get_dc = bind(user, "GetDC", W.HDC, W.HWND)
        self.release_dc = bind(user, "ReleaseDC", C.c_int, W.HWND, W.HDC)
        self.memory_dc = bind(gdi, "CreateCompatibleDC", W.HDC, W.HDC)
        self.delete_dc = bind(gdi, "DeleteDC", W.BOOL, W.HDC)
        self.dib = bind(gdi, "CreateDIBSection", W.HBITMAP, W.HDC, C.POINTER(BitmapHeader),
                        W.UINT, C.POINTER(W.LPVOID), W.HANDLE, W.DWORD)
        self.select = bind(gdi, "SelectObject", W.HANDLE, W.HDC, W.HANDLE)
        self.blit = bind(gdi, "BitBlt", W.BOOL, W.HDC, C.c_int, C.c_int, C.c_int, C.c_int,
                         W.HDC, C.c_int, C.c_int, W.DWORD)
        self.flush = bind(gdi, "GdiFlush", W.BOOL)

    def pump(self):
        message = W.MSG()
        while self.peek(C.byref(message), None, 0, 0, 1):
            if message.message == 0x0012:  # WM_QUIT
                raise AcceptanceFailure("The test app exited.")
            self.translate(C.byref(message))
            self.dispatch(C.byref(message))

    def identity(self, device):
        found = {}
        for parent, index in ((None, "adapter"), (device, "monitor")):
            rows = []
            number = 0
            while True:
                data = DisplayDevice()
                data.size = C.sizeof(data)
                if not self.devices(parent, number, C.byref(data), 1):
                    break
                if parent is not None or data.name.casefold() == device.casefold():
                    rows.append({"name": data.name, "description": data.description,
                                 "id": data.id, "flags": data.flags})
                number += 1
            found[index] = rows
        require(len(found["adapter"]) == 1 and found["monitor"],
                f"Cannot identify the adapter and monitor for {device}.")
        return found

    def desktop(self):
        return tuple(self.metrics(metric) for metric in (76, 77, 78, 79))

    def cursor(self):
        position = W.POINT()
        checked(self.get_cursor(C.byref(position)), "GetCursorPos")
        return position.x, position.y

    def client_rect(self, hwnd):
        bounds, origin = W.RECT(), W.POINT()
        checked(self.get_client(hwnd, C.byref(bounds)), "GetClientRect")
        checked(self.client_to_screen(hwnd, C.byref(origin)), "ClientToScreen")
        return origin.x, origin.y, bounds.right, bounds.bottom

    def inject(self, *items):
        buffer = (Input * len(items))(*items)
        count = self.send(len(items), buffer, C.sizeof(Input))
        error = C.get_last_error()
        if len(items) == 2 and count == 1:
            # Only the down event was accepted. Immediately release that same input.
            released = self.send(1, C.byref(items[1]), C.sizeof(Input))
            require(released == 1, "SendInput accepted only down and the release retry failed.")
        require(count == len(items), f"SendInput accepted {count}/{len(items)} events (error {error}).")

    def capture(self, rect):
        x, y, width, height = rect
        bitmap = BitmapHeader(size=C.sizeof(BitmapHeader), width=width, height=-height,
                              planes=1, bits=32)
        pixels = W.LPVOID()
        with ExitStack() as stack:
            screen = checked(self.get_dc(None), "GetDC(desktop)")
            stack.callback(self.release_dc, None, screen)
            memory = checked(self.memory_dc(screen), "CreateCompatibleDC")
            stack.callback(self.delete_dc, memory)
            image = checked(self.dib(screen, C.byref(bitmap), 0, C.byref(pixels), None, 0),
                            "CreateDIBSection")
            stack.callback(self.delete, image)
            previous = checked(self.select(memory, image), "SelectObject")
            stack.callback(self.select, memory, previous)
            checked(self.blit(memory, 0, 0, width, height, screen, x, y, 0x40CC0020), "BitBlt")
            checked(self.flush(), "GdiFlush")
            return C.string_at(pixels, width * height * 4)


class TestApp:
    def __init__(self, win, rect, label):
        self.win, self.rect, self.label = win, rect, label
        self.stage, self.armed, self.aborted, self.error = 0, False, False, None
        self.points = corners(*rect[2:])
        self.events = []
        self.tag = (uuid.uuid4().int & 0x3FFFFFFF) | 0x40000000
        self.class_name = f"VirtumonP1-{uuid.uuid4()}"
        self.proc = win.proc_type(self.handle)

    def __enter__(self):
        win = self.win
        cursor = bind(C.WinDLL("user32", use_last_error=True), "LoadCursorW",
                      W.HANDLE, W.HINSTANCE, W.HANDLE)(None, 32512)
        checked(win.register(C.byref(win.window_class(proc=self.proc, instance=win.instance,
                                                       cursor=cursor, name=self.class_name))),
                "RegisterClassW")
        try:
            # WS_POPUP gives the app a borderless client area, in physical desktop pixels.
            self.hwnd = checked(win.create(0, self.class_name, "Virtumon P1 test app", 0x80000000,
                                           *self.rect, None, None, win.instance, None),
                                "CreateWindowExW")
        except BaseException:
            win.unregister(self.class_name, win.instance)
            raise
        win.show(self.hwnd, 5)
        return self

    def __exit__(self, *_):
        self.win.destroy(self.hwnd)
        self.win.unregister(self.class_name, self.win.instance)

    def handle(self, hwnd, message, key, param):
        try:
            if message == 0x000F:  # WM_PAINT
                self.paint(hwnd)
                return 0
            if message in (0x0010, 0x007E, 0x02E0) or (message == KEY_DOWN and key == 0x1B):
                # Close, display change, DPI change, or Escape.
                self.aborted = True
                return 0
            if message in (LEFT_DOWN, LEFT_UP, KEY_DOWN, KEY_UP):
                position = (signed_word(param), signed_word(param >> 16))
                if self.win.extra() == self.tag:
                    value = position if message in (LEFT_DOWN, LEFT_UP) else key
                    self.events.append((message, value))
                elif self.armed:
                    self.aborted = True
                elif message == LEFT_UP:
                    width, height = self.rect[2:]
                    if abs(position[0] - width // 2) < 130 and abs(position[1] - height // 2) < 48:
                        self.armed = True
                return 0
        except Exception as exc:
            # ctypes cannot propagate an exception through the Win32 callback.
            self.error = exc
            return 0
        return self.win.default_proc(hwnd, message, key, param)

    def paint(self, hwnd):
        win = self.win
        painting = Paint()
        dc = checked(win.begin(hwnd, C.byref(painting)), "BeginPaint")
        width, height = self.rect[2:]
        try:
            self.fill(dc, W.RECT(0, 0, width, height), (28, 31, 37))
            for (x, y), color in zip(self.points, marker_colors(self.stage)):
                self.fill(dc, W.RECT(x - PATCH, y - PATCH, x + PATCH, y + PATCH), color)
            box = W.RECT(width // 2 - 130, height // 2 - 48, width // 2 + 130, height // 2 + 48)
            self.fill(dc, box, (245, 245, 245))
            text = (f"Virtumon P1 · {self.label}\nClick here to arm this display"
                    if self.stage == 0 else f"Virtumon P1 · {self.label}\nChecking input")
            win.draw_text(dc, text, -1, C.byref(box), 0x0001 | 0x0010)
        finally:
            win.end(hwnd, C.byref(painting))

    def fill(self, dc, rect, rgb):
        red, green, blue = rgb
        brush = checked(self.win.brush(red | green << 8 | blue << 16), "CreateSolidBrush")
        try:
            checked(self.win.fill(dc, C.byref(rect), brush), "FillRect")
        finally:
            self.win.delete(brush)

    def poll(self):
        self.win.pump()
        require(not self.aborted, "Test cancelled, manual input detected, or display changed.")
        if self.error is not None:
            raise self.error

    def wait(self, condition, seconds, error):
        deadline = time.monotonic() + seconds
        while True:
            self.poll()
            if condition():
                return
            require(time.monotonic() < deadline, error)
            time.sleep(0.015)

    def guard(self, point=None):
        self.poll()
        win = self.win
        require(win.foreground() == self.hwnd and win.focus() == self.hwnd,
                "The test app lost foreground or keyboard focus.")
        require(win.client_rect(self.hwnd) == self.rect, "The test app client geometry moved.")
        if point is not None:
            require(win.at_point(W.POINT(*point)) == self.hwnd,
                    "The test app does not own the pointer target.")


def mouse(flags, tag, x=0, y=0):
    return Input(kind=0, data=InputData(mouse=Mouse(x=x, y=y, flags=flags, tag=tag)))


def key_f8(flags, tag):
    return Input(kind=1, data=InputData(keyboard=Keyboard(key=VK_F8, flags=flags, tag=tag)))


def require_idle(win):
    # Both buttons, modifiers and the test key must be released.
    require(not any(win.async_key(key) & 0x8000 for key in (1, 2, 4, 0x10, 0x11, 0x12,
                                                          0x5B, 0x5C, VK_F8)),
            "Release mouse buttons and modifiers and keep hands off during the test.")


def frame_receipt(app):
    win = app.win
    _, _, width, height = app.rect
    expected = marker_colors(app.stage)
    observed = {}

    def capture_current_markers():
        app.guard()
        require(all(win.at_point(W.POINT(*desktop_point(point, app.rect))) == app.hwnd
                    for point in app.points), "A capture marker is covered by another window.")
        pixels = win.capture(app.rect)
        app.guard()
        samples = tuple(pixel_rgb(pixels, width, point) for point in app.points)
        observed.update(size=[width, height], stage=app.stage, expected_rgb=expected,
                        observed_rgb=samples, bgra_sha256=sha256(pixels).hexdigest())
        return all(close_color(a, e) for a, e in zip(samples, expected))

    try:
        app.wait(capture_current_markers, 2, "Captured frame did not show the current marker colors.")
    except AcceptanceFailure as exc:
        raise AcceptanceFailure(f"{exc} Last frame observation: {observed}") from exc
    return observed


def click_corner(app, frame_point, desktop, check):
    win = app.win
    target = desktop_point(frame_point, app.rect)
    normalized = (absolute_axis(target[0], desktop[0], desktop[2]),
                  absolute_axis(target[1], desktop[1], desktop[3]))
    check.update(frame_pixel=frame_point, expected_desktop_pixel=target, normalized=normalized)
    require(win.desktop() == desktop, "Virtual desktop geometry changed.")
    require_idle(win)
    app.guard(target)
    # ABSOLUTE | VIRTUALDESK | MOVE
    win.inject(mouse(0xC001, app.tag, *normalized))
    app.wait(lambda: within(win.cursor(), target), 0.5, "Cursor missed the mapped desktop pixel.")
    actual = win.cursor()
    check["cursor_desktop_pixel"] = actual
    start = len(app.events)
    require_idle(win)
    app.guard(actual)
    require(within(actual, target) and win.cursor() == actual,
            "Cursor moved before click injection.")
    win.inject(mouse(0x0002, app.tag), mouse(0x0004, app.tag))
    app.wait(lambda: len(app.events) >= start + 2, 1,
             "Test app did not receive both tagged mouse events.")
    observed = app.events[start:]
    check["app_events"] = observed
    require([event[0] for event in observed] == [LEFT_DOWN, LEFT_UP]
            and all(within(event[1], frame_point) for event in observed),
            "Test app click coordinates missed the frame point.")
    app.guard(actual)
    check["outcome"] = "pass"


def exercise(win, row, role, result):
    rect = rectangle(row)
    require(2 * (INSET + PATCH) < min(rect[2:]) and rect[2] >= 300 and rect[3] >= 160,
            "Selected display is too small for the P1 test app.")
    desktop = win.desktop()
    result.update(virtual_desktop_rect=desktop, frames=[], corners=[])
    print(f"{role}: click the center of the Virtumon P1 test app on {row['device']}.", flush=True)
    with TestApp(win, rect, role) as app:
        app.wait(lambda: app.armed, 30, "Timed out waiting for an explicit click to arm this display.")
        app.guard()
        # Keep the armed app above the taskbar without moving it or stealing focus.
        checked(win.place(app.hwnd, C.c_void_p(-1), 0, 0, 0, 0, 0x0013), "SetWindowPos")
        app.guard()
        result.update(app_client_rect=win.client_rect(app.hwnd),
                      app_dpi=checked(win.get_dpi(app.hwnd), "GetDpiForWindow"))
        result["frames"].append(frame_receipt(app))
        for name, point in zip(("top_left", "top_right", "bottom_left", "bottom_right"), app.points):
            check = {"corner": name, "outcome": "incomplete"}
            result["corners"].append(check)
            click_corner(app, point, desktop, check)

        start = len(app.events)
        keyboard = {"virtual_key": VK_F8, "outcome": "incomplete"}
        result["keyboard"] = keyboard
        require_idle(win)
        require(win.desktop() == desktop, "Virtual desktop geometry changed.")
        app.guard()
        win.inject(key_f8(0, app.tag), key_f8(0x0002, app.tag))
        app.wait(lambda: len(app.events) >= start + 2, 1,
                 "Test app did not receive both tagged F8 events.")
        keyboard["app_events"] = app.events[start:]
        require(app.events[start:] == [(KEY_DOWN, VK_F8), (KEY_UP, VK_F8)],
                "Test app received unexpected keyboard events.")
        app.guard()
        keyboard["outcome"] = "pass"

        app.stage = 1
        checked(win.invalidate(app.hwnd, None, False), "InvalidateRect")
        checked(win.update(app.hwnd), "UpdateWindow")
        result["frames"].append(frame_receipt(app))
        require(result["frames"][0]["bgra_sha256"] != result["frames"][1]["bgra_sha256"],
                "Capture returned the same frame before and after input.")
        require(win.desktop() == desktop, "Virtual desktop geometry changed.")
        app.guard()


def cli_snapshot(cli):
    return (cli.call("list", "--json", shape=list),
            cli.call("list", "--managed", "--json", shape=list))


def target_identity(win, row, role):
    identity = win.identity(row["device"])
    adapter = identity["adapter"][0]
    adapter_name = f"{adapter['description']} {adapter['id']}".casefold()
    if role == "physical":
        require(not any(label in adapter_name for label in
                        ("sudovda", "sudomaker", "sudo maker", "virtual", "indirect", "remote")),
                "The physical selection has a virtual or remote adapter description.")
    return identity


def probe_build(cli):
    root = Path(__file__).resolve().parents[1]

    def git(*args):
        try:
            return subprocess.run(["git", "-C", str(root), *args], timeout=10,
                                  capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None

    # Use the same interpreter and import rules as InstalledCli, including a clean PYTHONPATH.
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    package = subprocess.run(
        [cli.interpreter, "-c",
         "import hashlib,json,pathlib,virtumon;"
         "root=pathlib.Path(virtumon.__file__).resolve().parent;"
         "print(json.dumps(dict(version=virtumon.__version__, path=str(root),"
         " python_sources={p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()"
         " for p in sorted(root.rglob('*.py'))})))"],
        cwd=tempfile.gettempdir(), env=env, check=True, capture_output=True, text=True,
        encoding="utf-8", timeout=20,
    )
    return {"cloud_review_base": BASELINE, "checkout_head": git("rev-parse", "HEAD"),
            "checkout_status": git("status", "--porcelain"), "python": sys.version,
            "interpreter": cli.interpreter, "windows": platform.version(),
            "host": platform.node(), "machine": platform.machine(),
            "package": json.loads(package.stdout),
            "scripts_sha256": {path.name: sha256(path.read_bytes()).hexdigest()
                               for path in (Path(__file__), Path(__file__).with_name(
                                   "reliability_windows.py"))}}


def run(win, cli, args, receipt):
    receipt["build"] = probe_build(cli)
    receipt["driver_doctor"] = cli.call("doctor")
    receipt["active_displays"], receipt["managed_displays"] = cli_snapshot(cli)
    targets = select_targets(receipt["active_displays"], receipt["managed_displays"],
                             args.physical, args.virtual)
    for role, row, owned in targets:
        identity = target_identity(win, row, role)
        result = {"role": role, "display": row, "native_identity": identity, "owned": owned,
                  "outcome": "incomplete"}
        receipt["results"].append(result)
        exercise(win, row, role, result)
        current = select_targets(*cli_snapshot(cli), args.physical, args.virtual)
        require(current == targets and target_identity(win, row, role) == identity,
                "The selected display binding or geometry changed during the test.")
        result["outcome"] = "pass"
        print(f"{role}: two capture frames, four corner clicks, and F8 passed.", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--list", action="store_true", help="list active and managed display identities")
    modes.add_argument("--exercise", action="store_true", help="enable the armed local input exercise")
    parser.add_argument("--physical", help=r"operator-confirmed physical GDI name, e.g. \\.\DISPLAY1")
    parser.add_argument("--virtual", default="chat", help="name of an active Virtumon-owned display")
    parser.add_argument("--receipt", type=Path, help="new JSON output file for the exercise")
    args = parser.parse_args(argv)
    if args.exercise and (not args.physical or args.receipt is None):
        parser.error("--exercise requires --physical and --receipt")
    if sys.platform != "win32" or C.sizeof(C.c_void_p) != 8:
        print("P1 requires a native 64-bit Windows desktop. Capture and input are unverified.",
              file=sys.stderr)
        return 2

    cli = InstalledCli(sys.executable)
    try:
        if args.list:
            displays, managed = cli_snapshot(cli)
            win = Windows()
            print(json.dumps({"active": [{**row, "native_identity": win.identity(row["device"])}
                                        for row in displays], "managed": managed}, indent=2))
            return 0
        with args.receipt.open("x", encoding="utf-8") as output:
            receipt = {"schema": "virtumon.p1.v1", "started_utc": utc(), "outcome": "fail",
                       "capture_backend": "GDI screen BitBlt to top-down 32-bit DIB",
                       "input_backend": "Win32 SendInput", "results": []}
            try:
                win = Windows()
                require(not win.metrics(0x1000), "Use the local Windows console for this probe.")
                checked(win.set_dpi(PM_V2), "SetProcessDpiAwarenessContext(PMv2)")
                run(win, cli, args, receipt)
                receipt["outcome"] = "pass"
            except (Exception, KeyboardInterrupt) as exc:
                receipt["error"] = f"{type(exc).__name__}: {exc}"
                print(receipt["error"], file=sys.stderr)
            finally:
                receipt["finished_utc"] = utc()
                json.dump(receipt, output, indent=2)
                output.write("\n")
        print(f"{receipt['outcome'].upper()} · {args.receipt}")
        return 0 if receipt["outcome"] == "pass" else 1
    except (AcceptanceFailure, OSError) as exc:
        print(f"P1: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
