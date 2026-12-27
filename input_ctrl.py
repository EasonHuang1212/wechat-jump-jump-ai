import ctypes
import ctypes.wintypes as wt
import time
import random
import threading

user32 = ctypes.windll.user32
winmm = ctypes.windll.winmm

try:
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001

INPUT_MOUSE = 0
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
SW_RESTORE = 9
HWND_TOPMOST = ctypes.c_void_p(-1)
HWND_NOTOPMOST = ctypes.c_void_p(-2)
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_void_p),
    ]


class INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("union", INPUT_UNION)]


user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wt.UINT
user32.SetWindowPos.argtypes = [wt.HWND, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
user32.SetWindowPos.restype = wt.BOOL
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.PostMessageW.restype = wt.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wt.HWND
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.SetForegroundWindow.restype = wt.BOOL
user32.LockSetForegroundWindow.argtypes = [wt.UINT]
user32.LockSetForegroundWindow.restype = wt.BOOL
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
user32.AttachThreadInput.restype = wt.BOOL
user32.IsWindow.argtypes = [wt.HWND]
user32.IsWindow.restype = wt.BOOL
user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t

_NOACTIVATE_ORIG = {}  # hwnd -> original WS_EX_NOACTIVATE bit (bool)
_NOACTIVATE_LOCK = threading.Lock()


def set_window_no_activate(main_hwnd, enable=True):
    """
    Toggle Windows WS_EX_NOACTIVATE on the Jump Jump top-level window so Chromium/WeChatAppEx
    cannot steal foreground focus, raise itself over WeChat, or grab the user's typing caret
    when receiving background PostMessageW clicks. Always flushed via SWP_FRAMECHANGED and
    cleanly restored on pause/stop/exit.
    """
    if not main_hwnd or not user32.IsWindow(main_hwnd):
        return False
    with _NOACTIVATE_LOCK:
        ex = int(user32.GetWindowLongPtrW(main_hwnd, GWL_EXSTYLE))
        has_flag = bool(ex & WS_EX_NOACTIVATE)
        if enable:
            if main_hwnd not in _NOACTIVATE_ORIG:
                _NOACTIVATE_ORIG[main_hwnd] = has_flag
            if not has_flag:
                user32.SetWindowLongPtrW(main_hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE)
                user32.SetWindowPos(
                    main_hwnd, 0, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                )
            return True
        else:
            orig_had = _NOACTIVATE_ORIG.pop(main_hwnd, False)
            if has_flag and not orig_had:
                user32.SetWindowLongPtrW(main_hwnd, GWL_EXSTYLE, ex & ~WS_EX_NOACTIVATE)
                user32.SetWindowPos(
                    main_hwnd, 0, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                )
            return True


def restore_all_no_activate():
    """Restore original WS_EX_NOACTIVATE style on all windows touched by the bot."""
    with _NOACTIVATE_LOCK:
        hwnds = list(_NOACTIVATE_ORIG.keys())
    for h in hwnds:
        try:
            set_window_no_activate(h, False)
        except Exception:
            pass


def find_jump_window():
    found = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(hwnd, lparam):
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if buf.value == "跳一跳":
                    found.append(hwnd)
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    return found[0] if found else None


def find_render_child(main_hwnd):
    """Find Chromium's Chrome_RenderWidgetHostHWND child for background mouse messages."""
    found = []
    EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def ccb(ch, lp):
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(ch, cls, 256)
        if cls.value == "Chrome_RenderWidgetHostHWND":
            found.append(ch)
        return True

    user32.EnumChildWindows(main_hwnd, EnumProc(ccb), 0)
    return found[0] if found else main_hwnd


def is_window_minimized(hwnd):
    return bool(user32.IsIconic(hwnd))


def precise_hold_wait(hold_ms, stop_event=None):
    """Sub-millisecond hold timer that also checks stop_event during sleep."""
    t0 = time.perf_counter()
    target = t0 + hold_ms / 1000.0
    while True:
        now = time.perf_counter()
        rem = target - now
        if rem <= 0:
            break
        if stop_event is not None and stop_event.is_set():
            break
        if rem > 0.025:
            time.sleep(min(0.020, rem - 0.018))
        else:
            while time.perf_counter() < target:
                if stop_event is not None and stop_event.is_set():
                    break
            break
    return (time.perf_counter() - t0) * 1000.0


def _canvas_to_child_xy(main_hwnd, geom, cx, cy):
    """Map canvas (x, y) precisely into Chrome_RenderWidgetHostHWND client (x, y)."""
    ch = find_render_child(main_hwnd)
    pt = wt.POINT(0, 0)
    user32.ClientToScreen(ch, ctypes.byref(pt))
    screen_x = geom["canvas_left"] + int(round(cx))
    screen_y = geom["canvas_top"] + int(round(cy))
    return ch, screen_x - pt.x, screen_y - pt.y


LSFW_LOCK = 1
LSFW_UNLOCK = 2


def _restore_foreground_if_stolen(main_hwnd, fg_before):
    """
    Post-release fallback ONLY (never called mid-hold!): if WeChatAppEx still bypassed
    WS_EX_NOACTIVATE when WeChat was foreground, restore the user's window and tuck
    Jump Jump neatly behind it without affecting jump timing.
    """
    if not fg_before or fg_before == main_hwnd or not user32.IsWindow(fg_before):
        return
    if user32.GetForegroundWindow() != main_hwnd:
        return
    try:
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        jump_tid = user32.GetWindowThreadProcessId(main_hwnd, None)
        fg_tid = user32.GetWindowThreadProcessId(fg_before, None)
        if jump_tid and jump_tid != cur_tid:
            user32.AttachThreadInput(cur_tid, jump_tid, True)
        if fg_tid and fg_tid != cur_tid:
            user32.AttachThreadInput(cur_tid, fg_tid, True)
        user32.SetForegroundWindow(fg_before)
        user32.SetWindowPos(
            main_hwnd, fg_before, 0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
        )
        if fg_tid and fg_tid != cur_tid:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
        if jump_tid and jump_tid != cur_tid:
            user32.AttachThreadInput(cur_tid, jump_tid, False)
    except Exception:
        pass


def background_click_canvas_point(main_hwnd, geom, cx, cy):
    """Click a specific canvas coordinate (e.g. '再玩一局') in the background without stealing cursor OR typing focus."""
    set_window_no_activate(main_hwnd, True)
    ch, x, y = _canvas_to_child_xy(main_hwnd, geom, cx, cy)
    lparam = ((y & 0xFFFF) << 16) | (x & 0xFFFF)
    fg_before = user32.GetForegroundWindow()
    user32.LockSetForegroundWindow(LSFW_LOCK)
    try:
        user32.PostMessageW(ch, WM_LBUTTONDOWN, MK_LBUTTON, lparam)
        time.sleep(0.045)
        user32.PostMessageW(ch, WM_LBUTTONUP, 0, lparam)
        time.sleep(0.010)
        _restore_foreground_if_stolen(main_hwnd, fg_before)
    finally:
        user32.LockSetForegroundWindow(LSFW_UNLOCK)
    return (x, y)


def foreground_click_canvas_point(main_hwnd, geom, cx, cy):
    """Fallback foreground click on a canvas coordinate, restoring previous cursor position."""
    set_window_no_activate(main_hwnd, False)
    old_pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(old_pt))
    if user32.GetForegroundWindow() != main_hwnd:
        if user32.IsIconic(main_hwnd):
            user32.ShowWindow(main_hwnd, SW_RESTORE)
            time.sleep(0.1)
        user32.SetWindowPos(main_hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetWindowPos(main_hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetForegroundWindow(main_hwnd)
        time.sleep(0.04)
    sx = geom["canvas_left"] + int(round(cx))
    sy = geom["canvas_top"] + int(round(cy))
    user32.SetCursorPos(sx, sy)
    time.sleep(0.015)
    inp_down = INPUT(type=INPUT_MOUSE, union=INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN)))
    inp_up = INPUT(type=INPUT_MOUSE, union=INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP)))
    user32.SendInput(1, ctypes.byref(inp_down), ctypes.sizeof(INPUT))
    time.sleep(0.045)
    user32.SendInput(1, ctypes.byref(inp_up), ctypes.sizeof(INPUT))
    user32.SetCursorPos(old_pt.x, old_pt.y)
    return (sx, sy)


def background_press_and_hold(main_hwnd, hold_ms, stop_event=None):
    """
    Send mouse press-hold-release directly to Chrome_RenderWidgetHostHWND via PostMessageW.
    Uses WS_EX_NOACTIVATE to stop WeChatAppEx from activating/popping over WeChat or stealing
    typing focus, and keeps the LBUTTONDOWN -> LBUTTONUP hold loop 100% pure (zero mid-hold
    SetForegroundWindow / AttachThreadInput calls!) so hold timing stays <0.2ms accurate and
    the game NEVER receives a mid-charge WM_KILLFOCUS / WM_CAPTURECHANGED interruption!
    """
    set_window_no_activate(main_hwnd, True)
    ch = find_render_child(main_hwnd)
    cr = wt.RECT()
    user32.GetClientRect(ch, ctypes.byref(cr))
    w, h = max(100, cr.right), max(100, cr.bottom)

    # Safe randomized point in upper-middle empty sky (below titlebar, above all blocks & buttons)
    x = int(w * random.uniform(0.45, 0.78))
    y = int(h * random.uniform(0.20, 0.30))
    lparam = ((y & 0xFFFF) << 16) | (x & 0xFFFF)

    fg_before = user32.GetForegroundWindow()
    winmm.timeBeginPeriod(1)
    user32.LockSetForegroundWindow(LSFW_LOCK)
    try:
        user32.PostMessageW(ch, WM_LBUTTONDOWN, MK_LBUTTON, lparam)
        t0 = time.perf_counter()
        target = t0 + hold_ms / 1000.0
        while True:
            now = time.perf_counter()
            rem = target - now
            if rem <= 0:
                break
            if stop_event is not None and stop_event.is_set():
                break
            if rem > 0.025:
                time.sleep(min(0.015, rem - 0.018))
            else:
                while time.perf_counter() < target:
                    if stop_event is not None and stop_event.is_set():
                        break
                break
        user32.PostMessageW(ch, WM_LBUTTONUP, 0, lparam)
        actual_ms = (time.perf_counter() - t0) * 1000.0
        # Only check/restore focus AFTER WM_LBUTTONUP so mid-charge timing & focus are NEVER disturbed!
        _restore_foreground_if_stolen(main_hwnd, fg_before)
    finally:
        user32.LockSetForegroundWindow(LSFW_UNLOCK)
        winmm.timeEndPeriod(1)
    return actual_ms, (x, y)


def foreground_press_and_hold(main_hwnd, geom, hold_ms, stop_event=None):
    """Fallback SendInput mode: briefly focuses game, presses, and restores user cursor."""
    set_window_no_activate(main_hwnd, False)
    old_pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(old_pt))
    old_fg = user32.GetForegroundWindow()

    if old_fg != main_hwnd:
        if user32.IsIconic(main_hwnd):
            user32.ShowWindow(main_hwnd, SW_RESTORE)
            time.sleep(0.1)
        user32.SetWindowPos(main_hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetWindowPos(main_hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        user32.SetForegroundWindow(main_hwnd)
        time.sleep(0.04)

    cx = geom["canvas_left"] + int(geom["canvas_w"] * random.uniform(0.72, 0.86))
    cy = geom["canvas_top"] + int(geom["canvas_h"] * random.uniform(0.74, 0.86))
    user32.SetCursorPos(cx, cy)
    time.sleep(0.01)

    inp_down = INPUT(type=INPUT_MOUSE, union=INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN)))
    inp_up = INPUT(type=INPUT_MOUSE, union=INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP)))

    winmm.timeBeginPeriod(1)
    try:
        user32.SendInput(1, ctypes.byref(inp_down), ctypes.sizeof(INPUT))
        actual_ms = precise_hold_wait(hold_ms, stop_event=stop_event)
        user32.SendInput(1, ctypes.byref(inp_up), ctypes.sizeof(INPUT))
    finally:
        winmm.timeEndPeriod(1)

    # Restore previous cursor position
    user32.SetCursorPos(old_pt.x, old_pt.y)
    return actual_ms, (cx, cy)
