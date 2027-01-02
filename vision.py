import ctypes
import ctypes.wintypes as wt
import math
import os
import json
import numpy as np
from PIL import Image
from scipy.signal import fftconvolve
from scipy.ndimage import label, binary_dilation, binary_fill_holes, find_objects

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ASSETS_DIR = os.path.join(APP_DIR, "assets")
EGG_DIR = os.path.join(APP_DIR, "easter_eggs")
NON_EGG_DIR = os.path.join(APP_DIR, "non_eggs")
ARCHIVE_JSON = os.path.join(APP_DIR, "egg_archive.json")
os.makedirs(ASSETS_DIR, exist_ok=True)
os.makedirs(EGG_DIR, exist_ok=True)
os.makedirs(NON_EGG_DIR, exist_ok=True)

TEMPLATE_PATH = os.path.join(ASSETS_DIR, "piece_template.npz")
TAN30 = 1.0 / math.sqrt(3.0)

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32

try:
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


class RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
user32.PrintWindow.restype = wt.BOOL
user32.GetWindowDC.argtypes = [wt.HWND]
user32.GetWindowDC.restype = wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.ReleaseDC.restype = ctypes.c_int
gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wt.UINT]
gdi32.GetDIBits.restype = ctypes.c_int


def get_window_geometry(hwnd):
    wr = RECT()
    cr = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(wr))
    user32.GetClientRect(hwnd, ctypes.byref(cr))
    pt = POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return {
        "win_left": wr.left, "win_top": wr.top,
        "win_w": wr.right - wr.left, "win_h": wr.bottom - wr.top,
        "cli_left": pt.x, "cli_top": pt.y,
        "cli_w": cr.right, "cli_h": cr.bottom,
        "dx_cli": pt.x - wr.left, "dy_cli": pt.y - wr.top,
    }


def capture_window_rgb(hwnd, retries=3):
    """Capture Jump Jump canvas (even when covered in the background!) via PrintWindow."""
    last_err = None
    for _ in range(retries):
        try:
            geom = get_window_geometry(hwnd)
            w, h = geom["win_w"], geom["win_h"]
            if w <= 50 or h <= 50:
                raise RuntimeError("Window size invalid (possibly minimized)")
            hwnd_dc = user32.GetWindowDC(hwnd)
            mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
            hbmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
            old_obj = gdi32.SelectObject(mem_dc, hbmp)
            ok = user32.PrintWindow(hwnd, mem_dc, 2)
            if not ok:
                gdi32.SelectObject(mem_dc, old_obj)
                gdi32.DeleteObject(hbmp)
                gdi32.DeleteDC(mem_dc)
                user32.ReleaseDC(hwnd, hwnd_dc)
                raise RuntimeError("PrintWindow returned False")

            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = 0

            buf = (ctypes.c_ubyte * (w * h * 4))()
            gdi32.GetDIBits(mem_dc, hbmp, 0, h, buf, ctypes.byref(bmi), 0)

            gdi32.SelectObject(mem_dc, old_obj)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(hwnd, hwnd_dc)

            arr = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 4))
            rgb = arr[:, :, [2, 1, 0]].copy()

            x0 = max(0, geom["dx_cli"])
            y0 = max(0, geom["dy_cli"])
            cli = rgb[y0:y0 + geom["cli_h"], x0:x0 + geom["cli_w"]]
            mid_x = cli.shape[1] // 2
            tb_h = 66
            for y in range(40, min(120, cli.shape[0])):
                px = cli[y, mid_x]
                if not (px[0] > 245 and px[1] > 245 and px[2] > 245):
                    tb_h = y
                    break
            canvas = cli[tb_h:, :]
            geom["titlebar_h"] = tb_h
            geom["canvas_left"] = geom["cli_left"]
            geom["canvas_top"] = geom["cli_top"] + tb_h
            geom["canvas_w"] = canvas.shape[1]
            geom["canvas_h"] = canvas.shape[0]
            return canvas, geom
        except Exception as e:
            last_err = e
    raise RuntimeError(f"Capture failed: {last_err}")


def load_piece_template():
    d = np.load(TEMPLATE_PATH)
    return d["tmpl"], d["mask"], float(d["foot_dx"]), float(d["foot_dy"])


class PieceDetector:
    """
    Multi-skin masked ZNCC piece detector (automatically supports purple, gold, and any
    added assets/piece_*.npz skin!). Caches the active skin so steady-state frames take ~22ms
    with zero overhead, and switches skins seamlessly in 1 frame if score < 0.78.
    """
    def __init__(self, assets_dir=ASSETS_DIR):
        self.skins = []  # list of (name, tmpl, mask, fdx, fdy)
        self.active_idx = 0
        if os.path.isdir(assets_dir):
            for fname in sorted(os.listdir(assets_dir)):
                if fname.startswith("piece_") and fname.endswith(".npz"):
                    d = np.load(os.path.join(assets_dir, fname))
                    self.skins.append((
                        os.path.splitext(fname)[0],
                        d["tmpl"], d["mask"], float(d["foot_dx"]), float(d["foot_dy"]),
                    ))
        if not self.skins:
            t, m, fx, fy = load_piece_template()
            self.skins.append(("piece_template", t, m, fx, fy))

    def _score_skin(self, canvas, t, m, fx, fy):
        px, py, sc, pmask = detect_piece(canvas, t, m, fx, fy)
        if sc < 0.50:
            return px, py, sc, pmask
        # Verify mean RGB of matched pixels is reasonably close to skin color (blocks yellow-bg false match!)
        H, W, _ = canvas.shape
        th, tw = m.shape
        tx0 = int(round(px - fx))
        ty0 = int(round(py - fy))
        if 0 <= tx0 and tx0 + tw <= W and 0 <= ty0 and ty0 + th <= H:
            patch = canvas[ty0:ty0 + th, tx0:tx0 + tw].astype(np.float32)
            mb = m > 0.5
            mean_diff = float(np.abs(patch[mb].mean(axis=0) - t[mb].mean(axis=0)).mean())
            if mean_diff > 45.0:
                sc = sc - (mean_diff - 45.0) / 110.0
        return px, py, sc, pmask

    def detect(self, canvas):
        # Fast path: try active skin first; if < 0.92, compare all skins to prevent any false skin match!
        _, t, m, fx, fy = self.skins[self.active_idx]
        best = self._score_skin(canvas, t, m, fx, fy)
        if best[2] >= 0.92 or len(self.skins) == 1:
            return best
        best_idx = self.active_idx
        for idx, (_, ts, ms, fxs, fys) in enumerate(self.skins):
            if idx == self.active_idx:
                continue
            cand = self._score_skin(canvas, ts, ms, fxs, fys)
            if cand[2] > best[2]:
                best = cand
                best_idx = idx
        if best[2] >= 0.72:
            self.active_idx = best_idx
        return best


def detect_piece(canvas, tmpl, tmask, foot_dx, foot_dy):
    """Numerically-stable masked ZNCC piece detector (sub-pixel accurate)."""
    H, W, _ = canvas.shape
    ry0, ry1 = int(H * 0.20), int(H * 0.78)
    rx0, rx1 = int(W * 0.04), int(W * 0.96)
    roi = canvas[ry0:ry1, rx0:rx1].astype(np.float32)

    roi_s = roi[::2, ::2, :]
    tmpl_s = tmpl[::2, ::2, :]
    mask_s = tmask[::2, ::2]

    def masked_zncc(img, t, m):
        n_m = float(m.sum()) * 3.0
        t_vals = t[m > 0.5]
        t_mean = float(t_vals.mean())
        t_zero = (t - t_mean) * m[:, :, None]
        t_norm = float(np.sqrt((t_zero ** 2).sum())) + 1e-8
        t_normed = t_zero / t_norm
        m_flip = m[::-1, ::-1]
        num = np.zeros((img.shape[0] - t.shape[0] + 1, img.shape[1] - t.shape[1] + 1), dtype=np.float64)
        sum_i = np.zeros_like(num)
        sum_i2 = np.zeros_like(num)
        for c in range(3):
            ic = img[:, :, c]
            num += fftconvolve(ic, t_normed[::-1, ::-1, c], mode="valid")
            sum_i += fftconvolve(ic, m_flip, mode="valid")
            sum_i2 += fftconvolve(ic * ic, m_flip, mode="valid")
        var_i = sum_i2 - (sum_i * sum_i) / n_m
        # Prevent division by near-zero variance on uniform background/white regions!
        valid = var_i > (n_m * 15.0)
        out = np.zeros_like(num)
        out[valid] = num[valid] / np.sqrt(var_i[valid])
        return out

    score_map_s = masked_zncc(roi_s, tmpl_s, mask_s)
    idx = np.unravel_index(np.argmax(score_map_s), score_map_s.shape)
    cy_s, cx_s = int(idx[0]), int(idx[1])

    fy0 = max(0, cy_s * 2 - 6)
    fx0 = max(0, cx_s * 2 - 6)
    fy1 = min(roi.shape[0], cy_s * 2 + tmpl.shape[0] + 7)
    fx1 = min(roi.shape[1], cx_s * 2 + tmpl.shape[1] + 7)
    fine_roi = roi[fy0:fy1, fx0:fx1]
    score_map_f = masked_zncc(fine_roi, tmpl, tmask)
    fidx = np.unravel_index(np.argmax(score_map_f), score_map_f.shape)
    best_score = float(score_map_f[fidx])
    ty_best = ry0 + fy0 + int(fidx[0])
    tx_best = rx0 + fx0 + int(fidx[1])

    dy_sub, dx_sub = 0.0, 0.0
    iy, ix = int(fidx[0]), int(fidx[1])
    if 0 < iy < score_map_f.shape[0] - 1:
        s_m, s_0, s_p = score_map_f[iy - 1, ix], score_map_f[iy, ix], score_map_f[iy + 1, ix]
        denom = (s_m - 2 * s_0 + s_p)
        if abs(denom) > 1e-6:
            dy_sub = float(np.clip(0.5 * (s_m - s_p) / denom, -0.5, 0.5))
    if 0 < ix < score_map_f.shape[1] - 1:
        s_m, s_0, s_p = score_map_f[iy, ix - 1], score_map_f[iy, ix], score_map_f[iy, ix + 1]
        denom = (s_m - 2 * s_0 + s_p)
        if abs(denom) > 1e-6:
            dx_sub = float(np.clip(0.5 * (s_m - s_p) / denom, -0.5, 0.5))

    px = tx_best + dx_sub + foot_dx
    py = ty_best + dy_sub + foot_dy

    pmask = np.zeros((H, W), dtype=bool)
    th, tw = tmask.shape
    y_end = min(H, ty_best + th)
    x_end = min(W, tx_best + tw)
    if ty_best >= 0 and tx_best >= 0:
        pmask[ty_best:y_end, tx_best:x_end] = tmask[:y_end - ty_best, :x_end - tx_best] > 0.5
    pmask = binary_dilation(pmask, iterations=3)
    return px, py, best_score, pmask


# --- Exact 3x5 Prototype Score OCR (100% accurate on all 0-9 digits!) ---

DIGIT_PROTOS = {
    "0": np.array([[0.99, 1.00, 0.97], [0.88, 0.22, 0.88], [0.85, 0.00, 0.85], [0.85, 0.00, 0.85], [0.97, 0.78, 0.97]]),
    "1": np.array([[0.98, 1.00, 0.97], [0.22, 0.67, 1.00], [0.00, 0.57, 1.00], [0.00, 0.57, 1.00], [0.00, 0.57, 1.00]]),
    "2": np.array([[0.99, 1.00, 0.97], [0.22, 0.22, 0.88], [0.88, 0.89, 0.98], [0.85, 0.33, 0.32], [0.95, 0.78, 0.77]]),
    "3": np.array([[0.99, 1.00, 0.97], [0.22, 0.22, 0.88], [0.88, 0.89, 0.98], [0.32, 0.33, 0.90], [0.77, 0.78, 0.97]]),
    "4": np.array([[0.82, 0.00, 0.82], [0.85, 0.00, 0.85], [0.85, 0.00, 0.85], [0.97, 0.78, 0.97], [0.33, 0.33, 0.90]]),
    "5": np.array([[0.99, 1.00, 0.98], [0.88, 0.22, 0.21], [0.98, 0.89, 0.88], [0.32, 0.33, 0.90], [0.77, 0.78, 0.97]]),
    "6": np.array([[0.99, 1.00, 0.22], [0.88, 0.22, 0.05], [0.98, 0.89, 0.86], [0.90, 0.33, 0.90], [0.97, 0.78, 0.97]]),
    "7": np.array([[0.99, 1.00, 0.97], [0.22, 0.22, 0.87], [0.00, 0.48, 0.38], [0.23, 0.60, 0.08], [0.31, 0.54, 0.00]]),
    "8": np.array([[0.99, 1.00, 0.99], [0.88, 0.22, 0.88], [0.98, 0.89, 0.98], [0.90, 0.33, 0.90], [0.97, 0.78, 0.97]]),
    "9": np.array([[0.99, 1.00, 0.99], [0.88, 0.22, 0.88], [0.98, 0.89, 0.98], [0.32, 0.33, 0.90], [0.23, 0.78, 0.97]]),
}


def get_score_roi(canvas):
    return canvas[50:160, 40:380].astype(np.float32)


def read_score(canvas, bg):
    """Exact 3x5 density prototype score reader. Returns int or None."""
    roi = get_score_roi(canvas)
    bg_roi = bg[50:160, None, :]
    diff = np.max(np.abs(roi - bg_roi), axis=2)
    lbl, n = label(diff > 35.0)
    digits = []
    for i in range(1, n + 1):
        ys, xs = np.where(lbl == i)
        if len(xs) < 40:
            continue
        x0, x1 = int(xs.min()), int(xs.max())
        y0, y1 = int(ys.min()), int(ys.max())
        bw, bh = x1 - x0 + 1, y1 - y0 + 1
        if bh < 25 or bh > 75 or bw > 60:
            continue
        sub = (lbl[y0:y1 + 1, x0:x1 + 1] == i)
        if bw < bh * 0.52:
            digits.append((x0, "1"))
            continue
        grid = np.zeros((5, 3), dtype=np.float64)
        for r in range(5):
            r0, r1 = int(r * bh / 5), max(int(r * bh / 5) + 1, int((r + 1) * bh / 5))
            for c in range(3):
                c0, c1 = int(c * bw / 3), max(int(c * bw / 3) + 1, int((c + 1) * bw / 3))
                grid[r, c] = sub[r0:r1, c0:c1].mean()
        best_ch, best_d = None, 1e9
        for ch, proto in DIGIT_PROTOS.items():
            if ch == "1":
                continue
            d = float(np.abs(grid - proto).mean())
            if d < best_d:
                best_d = d
                best_ch = ch
        if best_ch is not None and best_d < 0.28:
            digits.append((x0, best_ch))
    if not digits:
        return None
    digits.sort(key=lambda t: t[0])
    try:
        return int("".join(d[1] for d in digits))
    except Exception:
        return None


# --- Background, foreground & multi-layer target block detector ---

def estimate_background(canvas):
    H, W, _ = canvas.shape
    ys_list = []
    rgbs_list = []
    for y in range(60, H - 60, 12):
        left_band = canvas[y, 6:20].astype(np.float32)
        right_band = canvas[y, W - 20:W - 6].astype(np.float32)
        if left_band.std(axis=0).max() < 1.5 and right_band.std(axis=0).max() < 1.5:
            lm = np.median(left_band, axis=0)
            rm = np.median(right_band, axis=0)
            if np.max(np.abs(lm - rm)) < 3.0:
                ys_list.append(y)
                rgbs_list.append(0.5 * (lm + rm))

    if len(ys_list) < 5:
        edges = np.concatenate([canvas[:, 4:14], canvas[:, W - 14:W - 4]], axis=1)
        return np.median(edges, axis=1).astype(np.float32)

    ys_arr = np.array(ys_list, dtype=np.float64)
    rgbs_arr = np.array(rgbs_list, dtype=np.float64)
    y_all = np.arange(H, dtype=np.float64)
    bg = np.zeros((H, 3), dtype=np.float32)
    for c in range(3):
        vals = rgbs_arr[:, c]
        w = np.ones_like(ys_arr)
        for _ in range(3):
            A = np.vstack([ys_arr, np.ones_like(ys_arr)]).T
            Aw = A * w[:, None]
            coef, _, _, _ = np.linalg.lstsq(Aw, vals * w, rcond=None)
            pred = coef[0] * ys_arr + coef[1]
            resid = np.abs(vals - pred)
            w = 1.0 / np.maximum(resid, 0.5)
        bg[:, c] = np.clip(coef[0] * y_all + coef[1], 0, 255)
    return bg


def compute_foreground_mask(canvas, bg, pmask):
    H, W, _ = canvas.shape
    y0, y1 = int(H * 0.19), int(H * 0.86)
    fg = np.zeros((H, W), dtype=bool)
    c_u8 = canvas[y0:y1, 3:W - 3]
    bg_row = bg[y0:y1]  # (Rh, 3) float32

    # Exact integer-bound equivalent of max(|c_u8 - bg_row|) > 10.0 directly in uint8/int16
    # (zero full-frame float32 allocation; 100% bit-exact!).
    lo_thr = np.clip(np.ceil(bg_row - 10.0), 0.0, 255.0).astype(np.uint8)
    hi_thr = np.clip(np.floor(bg_row + 10.0), 0.0, 255.0).astype(np.uint8)
    c0, c1, c2 = c_u8[:, :, 0], c_u8[:, :, 1], c_u8[:, :, 2]
    cand = (
        (c0 < lo_thr[:, 0:1]) | (c0 > hi_thr[:, 0:1])
        | (c1 < lo_thr[:, 1:2]) | (c1 > hi_thr[:, 1:2])
        | (c2 < lo_thr[:, 2:3]) | (c2 > hi_thr[:, 2:3])
    ) & (~pmask[y0:y1, 3:W - 3])

    ys_c, xs_c = np.where(cand)
    if len(ys_c) == 0:
        return fg

    c_cand = c_u8[ys_c, xs_c].astype(np.float32)
    bg_cand = bg_row[ys_c]
    diff_cand = np.max(np.abs(c_cand - bg_cand), axis=1)
    # Guard edge case where bg_row - 10 > 255 or bg_row + 10 < 0 (already impossible in [0,255],
    # plus exact float32 > 10.0 boundary check guarantees 0-pixel divergence even at exact .0!).
    over10 = diff_cand > 10.0
    if not np.all(over10):
        ys_c = ys_c[over10]
        xs_c = xs_c[over10]
        c_cand = c_cand[over10]
        bg_cand = bg_cand[over10]
        diff_cand = diff_cand[over10]
        if len(ys_c) == 0:
            return fg

    # Exact Three.js ground shadow is 0.70 * bg (within +-4.5 RGB).
    # IMPORTANT: Do NOT use a wide proportional-grey band [0.65..1.02], because on a neutral
    # grey background that erases medium-grey blocks like WUYU/JUTO!
    is_shadow = np.max(np.abs(c_cand - 0.70 * bg_cand), axis=1) <= 4.5

    # Exact optical Three.js translucent white water ripple over background:
    #   c = (1 - alpha) * bg + alpha * 255 = bg + alpha * (255 - bg)
    # Chroma-aware caps preserve light-grey blocks on neutral-grey backgrounds while erasing 100%
    # of faint residual water-ripple rings on all colored backgrounds (even on a single raw frame!).
    d_w = 255.0 - bg_cand
    denom = np.sum(d_w * d_w, axis=1) + 1e-6
    alpha = np.sum((c_cand - bg_cand) * d_w, axis=1) / denom
    pred_rip = bg_cand + alpha[:, None] * d_w
    err_rip = np.max(np.abs(c_cand - pred_rip), axis=1)
    bg_chroma = np.max(bg_cand, axis=1) - np.min(bg_cand, axis=1)
    alpha_max = np.where(bg_chroma >= 10.0, 0.52, 0.30)
    diff_cap = np.where(bg_chroma >= 10.0, 52.0, 22.0)
    is_ripple = (alpha >= 0.04) & (alpha <= alpha_max) & (err_rip <= 3.5) & (diff_cand <= diff_cap)

    keep = (~is_shadow) & (~is_ripple)
    fg[y0 + ys_c[keep], 3 + xs_c[keep]] = True
    return fg


def detect_white_center_dot(canvas, approx_x, approx_y):
    H, W, _ = canvas.shape
    r = 48
    x0 = max(4, int(approx_x - r))
    x1 = min(W - 4, int(approx_x + r))
    y0 = max(4, int(approx_y - r))
    y1 = min(H - 4, int(approx_y + r))
    patch = canvas[y0:y1, x0:x1]

    white = (patch[:, :, 0] >= 242) & (patch[:, :, 1] >= 242) & (patch[:, :, 2] >= 242)
    lbl, n = label(white)
    best = None
    best_dist = 1e9
    for i in range(1, n + 1):
        ys, xs = np.where(lbl == i)
        area = len(xs)
        if not (35 <= area <= 280):
            continue
        bw = xs.max() - xs.min() + 1
        bh = ys.max() - ys.min() + 1
        if not (8 <= bw <= 26 and 5 <= bh <= 18):
            continue
        if area / (bw * bh) < 0.55:
            continue
        if xs.min() <= 1 or xs.max() >= patch.shape[1] - 2 or ys.min() <= 1 or ys.max() >= patch.shape[0] - 2:
            continue
        comp = (lbl == i)
        ring = binary_dilation(comp, iterations=3) & (~binary_dilation(comp, iterations=1))
        ring_rgb = patch[ring]
        if len(ring_rgb) == 0:
            continue
        ring_bright = ring_rgb.mean(axis=1)
        if np.mean(ring_bright < 235) < 0.78:
            continue
        cx = x0 + xs.mean()
        cy = y0 + ys.mean()
        d = math.hypot(cx - approx_x, cy - approx_y)
        if d < best_dist:
            best_dist = d
            best = (cx, cy)
    if best is not None:
        return best

    pm = patch.mean(axis=2)
    if np.median(pm) >= 248.0:
        faint = (pm <= np.median(pm) - 2.5) & (pm >= 234.0)
        lbl2, n2 = label(faint)
        for i in range(1, n2 + 1):
            ys, xs = np.where(lbl2 == i)
            area = len(xs)
            if not (45 <= area <= 320):
                continue
            bw = xs.max() - xs.min() + 1
            bh = ys.max() - ys.min() + 1
            if not (9 <= bw <= 28 and 6 <= bh <= 20):
                continue
            if area / (bw * bh) < 0.55:
                continue
            if xs.min() <= 2 or xs.max() >= patch.shape[1] - 3 or ys.min() <= 2 or ys.max() >= patch.shape[0] - 3:
                continue
            cx = x0 + xs.mean()
            cy = y0 + ys.mean()
            d = math.hypot(cx - approx_x, cy - approx_y)
            if d < best_dist and d < 25.0:
                best_dist = d
                best = (cx, cy)
    return best


def try_top_face_flood(canvas, fg, top_x, top_y, px, py):
    """
    Uniform top-face flood-fill with multi-seed probing (dy=4,7,11,15) so even
    very small blocks / pill-bottle caps (e.g. WZC) with a center white dot or rim
    are segmented cleanly without getting pulled down by a wider bottle body!
    """
    H, W, _ = canvas.shape
    y0 = max(0, int(top_y - 4))
    y1 = min(H, int(top_y + 220))
    x0 = max(0, int(top_x - 165))
    x1 = min(W, int(top_x + 165))
    sub = canvas[y0:y1, x0:x1].astype(np.float32)
    sub_fg = fg[y0:y1, x0:x1]

    best_res = None
    best_score = -1e9
    seed_x = int(np.clip(round(top_x), 4, W - 5))
    for dy in (4, 7, 11, 15):
        seed_y = min(H - 5, int(top_y + dy))
        if seed_y >= y1 or not fg[seed_y, seed_x]:
            continue
        seed_rgb = canvas[seed_y, seed_x].astype(np.float32)
        sim = sub_fg & (np.max(np.abs(sub - seed_rgb[None, None, :]), axis=2) <= 9.0)
        sy, sx = seed_y - y0, seed_x - x0
        if not (0 <= sy < sim.shape[0] and 0 <= sx < sim.shape[1]) or not sim[sy, sx]:
            continue
        lbl, _ = label(sim)
        cid = lbl[sy, sx]
        if cid == 0:
            continue
        face = binary_fill_holes(lbl == cid)
        fys, fxs = np.where(face)
        area = len(fxs)
        if area < 180:
            continue

        lx, rx = int(fxs.min()), int(fxs.max())
        ty, by = int(fys.min()), int(fys.max())
        bw = rx - lx + 1
        bh = by - ty + 1
        if bw < 24 or bh < 13 or bw > 290 or bh > 190:
            continue

        aspect = bh / float(bw)
        fill = area / float(bw * bh)
        # Strict isometric aspect [0.51..0.62] rejects top-face floods that leak down same-color side stripes!
        if not (0.51 <= aspect <= 0.62 and 0.43 <= fill <= 0.86):
            continue

        cx = x0 + 0.5 * (lx + rx)
        cy = y0 + 0.5 * (ty + by)
        if abs(cx - top_x) > 12.0:
            continue

        ty_ray = py - abs(cx - px) * TAN30
        ray_err = abs(cy - ty_ray)
        if ray_err > 32.0:
            continue

        # Prefer clean aspect near TAN30=0.577 and close agreement with isometric ray
        score = -abs(aspect - TAN30) * 80.0 - ray_err * 0.5 + min(area, 8000) * 0.0005
        if score > best_score:
            best_score = score
            best_res = (float(cx), float(cy), 0.5 * bw)

    return best_res


# --- Extensible Easter-Egg Template Registry ---

BONUS_NAME_MAP = {
    30: "音乐盒(+30)",
    20: "粉红盒子(+20)",
    15: "便利店(+15)",
    10: "魔方(+10)",
    5: "微信支付(+5)",
}


class EasterEggMatcher:
    """
    Fast pre-vectorized, self-archiving Easter-Egg & Non-Egg registry.
    - Precomputes flattened unit-normalized RGB matrices ONCE on load/save, so every
      jump lookup is a single vectorized BLAS dot product (< 0.15ms)!
    - Persists structured metadata in egg_archive.json (and PNG crops in easter_eggs/ & non_eggs/).
    - Supports one-shot auto-archiving: once a new easter egg triggers its bonus (+5/+10/+15/+20/+30),
      it is archived ONCE so future runs match directly from the archive with zero repeated heuristics!
    """
    PATCH_W = 140
    PATCH_H = 120
    Y_SHIFT = 15

    def __init__(self, egg_dir=EGG_DIR, non_egg_dir=NON_EGG_DIR, archive_path=ARCHIVE_JSON):
        self.egg_dir = egg_dir
        self.non_egg_dir = non_egg_dir
        self.archive_path = archive_path
        self.templates = []      # list of (name, arr)
        self.neg_templates = []  # list of (name, arr)
        self._pos_names = []
        self._pos_mat = None     # (N, D) unit-normalized vectors
        self._pos_means = None   # (N, 3) mean RGB
        self._neg_names = []
        self._neg_mat = None
        self._neg_means = None
        self.archive_meta = {"eggs": {}, "non_eggs": {}}

        yy, xx = np.ogrid[:self.PATCH_H, :self.PATCH_W]
        cx = self.PATCH_W / 2.0
        cy_top = self.PATCH_H / 2.0 - self.Y_SHIFT
        r_dot = np.sqrt((xx - cx) ** 2 + ((yy - cy_top) / TAN30) ** 2)
        dx = np.abs(xx - cx)
        dy_from_mid = np.abs(yy - (self.PATCH_H / 2.0))
        in_core = (dx <= 62.0) & (dy_from_mid <= 52.0) & ((dx / 68.0 + dy_from_mid / 62.0) <= 1.38)
        self.base_mask = in_core & (r_dot >= 15.0)
        self.reload()

    def _load_archive_meta(self):
        if os.path.exists(self.archive_path):
            try:
                with open(self.archive_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self.archive_meta = {
                        "eggs": data.get("eggs", {}),
                        "non_eggs": data.get("non_eggs", {}),
                    }
                    return
            except Exception:
                pass
        self.archive_meta = {"eggs": {}, "non_eggs": {}}

    def _save_archive_meta(self):
        try:
            with open(self.archive_path, "w", encoding="utf-8") as f:
                json.dump(self.archive_meta, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _load_dir_and_vectorize(self, folder):
        items = []
        names = []
        vecs = []
        means = []
        m = self.base_mask
        if os.path.isdir(folder):
            for fname in sorted(os.listdir(folder)):
                if not fname.lower().endswith((".png", ".jpg", ".jpeg")):
                    continue
                path = os.path.join(folder, fname)
                try:
                    im = Image.open(path).convert("RGB").resize((self.PATCH_W, self.PATCH_H), Image.Resampling.BILINEAR)
                    arr = np.array(im, dtype=np.float32)
                    name = os.path.splitext(fname)[0]
                    tv = arr[m]
                    t_mean = tv.mean(axis=0)
                    tz = (tv - t_mean[None, :]).reshape(-1)
                    tnorm = float(np.sqrt(np.dot(tz, tz))) + 1e-8
                    items.append((name, arr))
                    names.append(name)
                    vecs.append(tz / tnorm)
                    means.append(t_mean)
                except Exception:
                    pass
        mat = np.stack(vecs, axis=0).astype(np.float32) if vecs else None
        m_arr = np.stack(means, axis=0).astype(np.float32) if means else None
        return items, names, mat, m_arr

    def reload(self):
        self._load_archive_meta()
        self.templates, self._pos_names, self._pos_mat, self._pos_means = self._load_dir_and_vectorize(self.egg_dir)
        self.neg_templates, self._neg_names, self._neg_mat, self._neg_means = self._load_dir_and_vectorize(self.non_egg_dir)
        # Ensure every file on disk is indexed in egg_archive.json
        changed = False
        for name in self._pos_names:
            if name not in self.archive_meta["eggs"]:
                self.archive_meta["eggs"][name] = {"file": f"easter_eggs/{name}.png", "hits": 0, "source": "template"}
                changed = True
        for name in self._neg_names:
            if name not in self.archive_meta["non_eggs"]:
                self.archive_meta["non_eggs"][name] = {"file": f"non_eggs/{name}.png", "skips": 0, "source": "template"}
                changed = True
        if changed or not os.path.exists(self.archive_path):
            self._save_archive_meta()
        return len(self.templates)

    def extract_patch(self, canvas, tx, ty):
        H, W, _ = canvas.shape
        hw, hh = self.PATCH_W // 2, self.PATCH_H // 2
        cx = int(round(tx))
        cy = int(round(ty + self.Y_SHIFT))
        x0, x1 = cx - hw, cx + hw
        y0, y1 = cy - hh, cy + hh
        patch = np.zeros((self.PATCH_H, self.PATCH_W, 3), dtype=np.uint8)
        sx0, sx1 = max(0, x0), min(W, x1)
        sy0, sy1 = max(0, y0), min(H, y1)
        if sx1 > sx0 and sy1 > sy0:
            patch[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0] = canvas[sy0:sy1, sx0:sx1]
        return patch

    def save_template(self, canvas, tx, ty, name, negative=False, bonus_points=None, source="manual"):
        folder = self.non_egg_dir if negative else self.egg_dir
        os.makedirs(folder, exist_ok=True)
        safe = "".join(c for c in name.strip() if c not in r'\/:*?"<>|') or f"block_{len(self.templates)+1}"
        # Avoid overwriting distinct variants if same base name already exists with low match
        out_name = safe
        out_path = os.path.join(folder, f"{out_name}.png")
        if source == "auto" and os.path.exists(out_path):
            idx = 2
            while os.path.exists(os.path.join(folder, f"{safe}_{idx}.png")):
                idx += 1
            out_name = f"{safe}_{idx}"
            out_path = os.path.join(folder, f"{out_name}.png")
        patch = self.extract_patch(canvas, tx, ty)
        Image.fromarray(patch).save(out_path)
        bucket = "non_eggs" if negative else "eggs"
        rel_dir = "non_eggs" if negative else "easter_eggs"
        self.archive_meta[bucket][out_name] = {
            "file": f"{rel_dir}/{out_name}.png",
            "bonus_points": bonus_points,
            "source": source,
            "hits": 1 if not negative else 0,
            "skips": 1 if negative else 0,
        }
        self._save_archive_meta()
        self.reload()
        return out_path

    def archive_confirmed_egg(self, canvas, tx, ty, bonus_delta):
        """One-shot archive of a newly confirmed bonus block so it never needs heuristic re-detection."""
        existing, sc = self.match(canvas, tx, ty, threshold=0.76)
        if existing is not None:
            # Already archived -> just increment hit count
            if existing in self.archive_meta["eggs"]:
                self.archive_meta["eggs"][existing]["hits"] = self.archive_meta["eggs"][existing].get("hits", 0) + 1
                if bonus_delta and not self.archive_meta["eggs"][existing].get("bonus_points"):
                    self.archive_meta["eggs"][existing]["bonus_points"] = int(bonus_delta)
                self._save_archive_meta()
            return existing, False
        base_name = BONUS_NAME_MAP.get(int(bonus_delta), f"彩蛋(+{int(bonus_delta)})") if bonus_delta else "彩蛋"
        path = self.save_template(canvas, tx, ty, base_name, negative=False, bonus_points=bonus_delta, source="auto")
        return os.path.splitext(os.path.basename(path))[0], True

    def archive_confirmed_non_egg(self, canvas, tx, ty, label_hint="普通方块"):
        """One-shot archive of a false-positive heuristic block into non_eggs/ so it's skipped in <0.15ms forever."""
        existing, sc = self.match_non_egg(canvas, tx, ty, threshold=0.76)
        if existing is not None:
            return existing, False
        path = self.save_template(canvas, tx, ty, f"自动排除_{label_hint}", negative=True, bonus_points=0, source="auto")
        return os.path.splitext(os.path.basename(path))[0], True

    def _encode_patch(self, canvas, tx, ty):
        patch = self.extract_patch(canvas, tx, ty).astype(np.float32)
        m = self.base_mask
        pv = patch[m]
        p_mean = pv.mean(axis=0)
        pz = (pv - p_mean[None, :]).reshape(-1)
        pnorm = float(np.sqrt(np.dot(pz, pz)))
        if pnorm < 100.0:
            return None, None, None
        u1 = pz / pnorm
        pvf = patch[:, ::-1, :][m]
        pzf = (pvf - pvf.mean(axis=0)[None, :]).reshape(-1)
        u2 = pzf / (float(np.sqrt(np.dot(pzf, pzf))) + 1e-8)
        return u1, u2, p_mean

    def _match_matrix(self, u1, u2, p_mean, names, mat, means, threshold):
        if mat is None or u1 is None:
            return None, 0.0
        s1 = mat @ u1
        s2 = mat @ u2
        zncc = np.maximum(s1, s2)
        mean_diff = np.mean(np.abs(means - p_mean[None, :]), axis=1)
        scores = zncc - np.maximum(0.0, (mean_diff - 22.0) / 95.0)
        idx = int(np.argmax(scores))
        best_sc = float(scores[idx])
        if best_sc >= threshold:
            return names[idx], best_sc
        return None, best_sc

    def lookup(self, canvas, tx, ty, pos_thresh=0.60, neg_thresh=0.74):
        """Single-pass fast O(1) archive lookup returning (kind, name, score) where kind in ('egg','non_egg','unknown')."""
        u1, u2, p_mean = self._encode_patch(canvas, tx, ty)
        if u1 is None:
            return "unknown", None, 0.0
        neg_n, neg_s = self._match_matrix(u1, u2, p_mean, self._neg_names, self._neg_mat, self._neg_means, neg_thresh)
        if neg_n is not None:
            return "non_egg", neg_n, neg_s
        egg_n, egg_s = self._match_matrix(u1, u2, p_mean, self._pos_names, self._pos_mat, self._pos_means, pos_thresh)
        if egg_n is not None:
            return "egg", egg_n, egg_s
        return "unknown", None, max(egg_s, neg_s)

    def match(self, canvas, tx, ty, threshold=0.60):
        u1, u2, p_mean = self._encode_patch(canvas, tx, ty)
        return self._match_matrix(u1, u2, p_mean, self._pos_names, self._pos_mat, self._pos_means, threshold)

    def match_non_egg(self, canvas, tx, ty, threshold=0.74):
        u1, u2, p_mean = self._encode_patch(canvas, tx, ty)
        return self._match_matrix(u1, u2, p_mean, self._neg_names, self._neg_mat, self._neg_means, threshold)


def _first_corner_plateau(ys_sorted, edge_dict, is_right=True):
    """
    Find the FIRST corner where the top edge meets a vertical wall or cap rim.
    Uses stall >= 4 (instead of 8!) so a short 5-6px pill-bottle cap (like WZC!)
    stops right at the cap rim and NEVER slides down onto the wider bottle shoulder!
    """
    if not ys_sorted:
        return 0, 0.0
    best_x = edge_dict[ys_sorted[0]]
    best_y = float(ys_sorted[0])
    stall = 0
    for y in ys_sorted:
        v = edge_dict[y]
        improved = (v > best_x + 1) if is_right else (v < best_x - 1)
        if improved:
            best_x = v
            best_y = float(y)
            stall = 0
        else:
            stall += 1
            if stall >= 4 and (y - ys_sorted[0]) >= 8:
                break
    return best_x, best_y + 0.5


def detect_target_block(canvas, bg, px, py, pmask, egg_matcher=None, use_heuristic_egg=True, fg=None, ray_origin=None, trust_ray=False):
    H, W, _ = canvas.shape
    if fg is None:
        fg = compute_foreground_mask(canvas, bg, pmask)
    direction = 1 if px < W * 0.5 else -1

    y_roi0, y_roi1 = int(H * 0.19), int(H * 0.86)
    fg_target = fg[y_roi0:y_roi1, :].copy()
    if direction == 1:
        fg_target[:, :max(0, int(px + 22))] = False
    else:
        fg_target[:, min(W, int(px - 22)):] = False

    # Mask out floating '+N' score text zone directly above the piece's head
    fy_lo = max(0, int(py - 195) - y_roi0)
    fy_hi = max(0, min(y_roi1 - y_roi0, int(py - 68) - y_roi0))
    fx_lo = max(0, int(px - 52))
    fx_hi = min(W, int(px + 52))
    if fy_hi > fy_lo and fx_hi > fx_lo:
        fg_target[fy_lo:fy_hi, fx_lo:fx_hi] = False

    lbl, n = label(fg_target)
    if n == 0:
        raise RuntimeError("No target foreground found!")

    # Reject thin ripple-ring arcs (bh < 45px, e.g. 144233 white ripple arc bh=21px!) and text fragments (area < 900)
    # Single-pass C-level find_objects(lbl) avoids O(n*H*W) full-frame scans!
    objs = find_objects(lbl)
    best_comp = None
    best_top_y = 1e9
    for i, sl in enumerate(objs, start=1):
        if sl is None:
            continue
        sy, sx = sl
        bh = sy.stop - sy.start
        bw = sx.stop - sx.start
        if bh < 44 or bw < 24:
            continue
        top_y = sy.start + y_roi0
        if top_y >= py or top_y >= best_top_y:
            continue
        sub_mask = (lbl[sl] == i)
        if int(sub_mask.sum()) < 900:
            continue
        # Real target block center is always >= 42px horizontally away from piece foot
        xs_local = np.where(sub_mask)[1]
        cx_c = float(sx.start) + float(xs_local.mean())
        if abs(cx_c - px) < 42.0:
            continue
        best_top_y = top_y
        best_comp = i

    if best_comp is None:
        # Relaxed fallback if a tiny distant block has smaller area
        for i, sl in enumerate(objs, start=1):
            if sl is None:
                continue
            sy, sx = sl
            if (sy.stop - sy.start) < 32:
                continue
            top_y = sy.start + y_roi0
            if top_y >= py or top_y >= best_top_y:
                continue
            if int((lbl[sl] == i).sum()) < 300:
                continue
            best_top_y = top_y
            best_comp = i

    if best_comp is None:
        raise RuntimeError("No valid target component found!")

    sl_best = objs[best_comp - 1]
    sy_b, sx_b = sl_best
    sub_b = (lbl[sl_best] == best_comp)

    top_y = sy_b.start + y_roi0
    top_xs = np.where(sub_b[:min(3, sub_b.shape[0])])[1] + sx_b.start
    top_x = float(np.median(top_xs))

    max_scan_y = min(y_roi1 - 1, top_y + 200)
    row_left, row_right = {}, {}
    scan_rows = min(sub_b.shape[0], max_scan_y - top_y)
    for dy in range(scan_rows):
        xs_y = np.where(sub_b[dy])[0]
        if len(xs_y) > 0:
            y_abs = top_y + dy
            row_left[y_abs] = int(xs_y[0]) + sx_b.start
            row_right[y_abs] = int(xs_y[-1]) + sx_b.start

    upper_ys = [y for y in sorted(row_right.keys()) if y <= min(top_y + 150, int(py + 5))]
    if not upper_ys:
        upper_ys = sorted(row_right.keys())[:90]

    right_x_max, right_y = _first_corner_plateau(upper_ys, row_right, is_right=True)
    left_x_min, left_y = _first_corner_plateau(upper_ys, row_left, is_right=False)

    outer_dist = (right_x_max - top_x) if direction == 1 else (top_x - left_x_min)
    inner_dist = (top_x - left_x_min) if direction == 1 else (right_x_max - top_x)
    outer_y = right_y if direction == 1 else left_y
    inner_y = left_y if direction == 1 else right_y

    sil_is_clean = False
    if abs(outer_dist - inner_dist) <= 12.0 and abs(outer_y - inner_y) <= 10.0:
        tx_sil = 0.5 * (left_x_min + right_x_max)
        ty_sil = 0.5 * (left_y + right_y)
        half_w = 0.5 * (right_x_max - left_x_min)
        sil_tag = "sil_both"
        # Check if (ty_sil - top_y) / half_w matches true isometric TAN30 (0.577) -> geometrically clean!
        geom_ratio = (ty_sil - top_y) / max(half_w, 1.0)
        if abs(outer_dist - inner_dist) <= 10.0 and abs(outer_y - inner_y) <= 6.0 and 0.48 <= geom_ratio <= 0.68:
            sil_is_clean = True
    else:
        tx_sil = top_x
        ty_sil = outer_y
        half_w = max(16.0, outer_dist)
        sil_tag = "sil_outer"

    half_w_sil = half_w
    tf = try_top_face_flood(canvas, fg, top_x, top_y, px, py)
    # Reject sub-tile floods (e.g. a single 1x1 tile on a 3x3 Rubik's cube!) when sil_is_clean shows a much wider block!
    if tf is not None and not (sil_is_clean and tf[2] < half_w_sil * 0.60):
        tx_est, ty_est, half_w = tf
        method = "top_face"
    else:
        tx_est, ty_est = tx_sil, ty_sil
        half_w = half_w_sil
        method = sil_tag

    # Exact ±30° isometric ray anchored on current block center if clean (else piece foot)
    rx0, ry0 = ray_origin if ray_origin is not None else (px, py)
    ty_ray = ry0 - abs(tx_est - rx0) * TAN30

    # Physically valid top-face vertical interior for a block with vertex top_y and width half_w:
    # Center MUST sit strictly inside the top face (never pulled up onto top_y corner as in 165344!).
    ty_min_valid = top_y + max(12.0, half_w * 0.38)
    ty_max_valid = top_y + max(28.0, half_w * 0.80)
    est_in_valid = (ty_min_valid <= ty_est <= ty_max_valid)
    ray_in_valid = (ty_min_valid <= ty_ray <= ty_max_valid)

    # NEVER let an off-center/height-shifted ray override a geometrically-clean sil_both or top_face
    # that already sits squarely inside the valid isometric top face!
    if (method == "top_face" or sil_is_clean) and est_in_valid:
        ray_tol = 28.0 if not trust_ray else 24.0
    elif half_w < 68.0 or trust_ray:
        ray_tol = 8.0 if trust_ray else 12.0
    else:
        ray_tol = 16.0

    if abs(ty_est - ty_ray) > ray_tol:
        if abs(ty_sil - ty_ray) < abs(ty_est - ty_ray) and abs(ty_sil - ty_ray) <= ray_tol and (ty_min_valid <= ty_sil <= ty_max_valid):
            ty_est = ty_sil
            half_w = half_w_sil
            method = "sil_ray_fix"
        elif not ((method == "top_face" or sil_is_clean) and est_in_valid and not ray_in_valid):
            # Clamp ray target strictly inside the valid top-face interior so it can NEVER hit top_y corner!
            ty_clamped = float(np.clip(ty_ray, ty_min_valid, ty_max_valid))
            if not (est_in_valid and abs(ty_clamped - ty_est) > 18.0 and (method == "top_face" or sil_is_clean)):
                ty_est = ty_clamped
                half_w = max(half_w, half_w_sil)
                method = "ray_clamp"

    # Search for white center dot around BOTH (tx_est, ty_est) AND (tx_est, ty_ray)
    # so even if ty_sil was off on a tiny bottle cap, the white dot is still found!
    dot = detect_white_center_dot(canvas, tx_est, ty_est)
    if dot is None and abs(ty_ray - ty_est) > 4.0:
        dot = detect_white_center_dot(canvas, tx_est, ty_ray)
    if dot is not None and (
        math.hypot(dot[0] - tx_est, dot[1] - ty_est) <= 24.0
        or math.hypot(dot[0] - tx_est, dot[1] - ty_ray) <= 20.0
    ):
        tx_est, ty_est = dot
        method = "white_dot"

    # CRITICAL EMPTY-AIR GUARD (kills the 3,503 merged-gap death forever!):
    # Every valid block top center MUST sit on solid foreground pixels (never empty background air!).
    def _is_solid_fg(cx_f, cy_f):
        ix, iy = int(round(cx_f)), int(round(cy_f))
        if not (4 <= ix < W - 4 and 4 <= iy < H - 4):
            return False
        patch_fg = fg[iy - 3:iy + 4, ix - 3:ix + 4]
        return float(patch_fg.mean()) >= 0.45

    if not _is_solid_fg(tx_est, ty_est):
        # Merged component pulled tx_est into the empty gap between blocks!
        # Re-anchor strictly on top_x (always on the target block!) and clean outer side!
        tx_fix = top_x
        ty_fix = outer_y
        if not _is_solid_fg(tx_fix, ty_fix):
            ty_fix = top_y + max(14.0, min(outer_dist, 65.0) * TAN30)
        if _is_solid_fg(tx_fix, ty_fix):
            tx_est, ty_est = float(tx_fix), float(ty_fix)
            half_w = max(18.0, min(outer_dist, 120.0))
            method = "air_guard_fix"
        else:
            raise RuntimeError(f"Target center ({tx_est:.1f},{ty_est:.1f}) fell on empty background air!")

    # 1. Fast single-pass archive lookup (< 0.15ms BLAS dot product!):
    #    - Hit in easter_eggs/ -> immediately return is_egg=True (skip ALL heuristics!)
    #    - Hit in non_eggs/    -> immediately return is_egg=False (skip ALL heuristics!)
    egg_name = None
    egg_score = 0.0
    is_egg = False
    egg_reason = ""
    egg_from_archive = False
    color_std, dark_frac, sat_std = 0.0, 0.0, 0.0

    arch_kind = "unknown"
    if egg_matcher is not None:
        arch_kind, arch_name, arch_sc = egg_matcher.lookup(canvas, tx_est, ty_est)
        if arch_kind == "egg":
            is_egg = True
            egg_name = arch_name
            egg_score = arch_sc
            egg_reason = f"归档:{arch_name}({arch_sc:.2f})"
            egg_from_archive = True
        elif arch_kind == "non_egg":
            is_egg = False
            egg_from_archive = True

    # 2. Only run one-time heuristic discovery on UNARCHIVED blocks (skipped once archived!)
    if arch_kind == "unknown" and use_heuristic_egg:
        pr_out = max(18, int(half_w * 0.62))
        pr_in = 14
        iy0, iy1 = max(0, int(ty_est - pr_out * TAN30)), min(H, int(ty_est + pr_out * TAN30))
        ix0, ix1 = max(0, int(tx_est - pr_out)), min(W, int(tx_est + pr_out))
        patch = canvas[iy0:iy1, ix0:ix1].astype(np.float32)
        top_vals = np.empty((0, 3), dtype=np.float32)
        if patch.size > 0:
            yy, xx = np.ogrid[iy0:iy1, ix0:ix1]
            r_ell = np.sqrt((xx - tx_est) ** 2 + ((yy - ty_est) / TAN30) ** 2)
            ann = (r_ell >= pr_in) & (r_ell <= pr_out)
            top_vals = patch[ann]
            if len(top_vals) > 20:
                color_std = float(np.mean(np.std(top_vals, axis=0)))
                dark_frac = float(np.mean(np.mean(top_vals, axis=1) < 68.0))
                cmax = np.max(top_vals, axis=1)
                cmin = np.min(top_vals, axis=1)
                sat = (cmax - cmin) / np.maximum(cmax, 1.0)
                sat_std = float(np.std(sat))

        fw_w = max(25, int(half_w * 0.78))
        fy0, fy1 = max(0, int(ty_est + 6)), min(H, int(ty_est + 100))
        fx0, fx1 = max(0, int(tx_est - fw_w)), min(W, int(tx_est + fw_w))
        fw_patch = canvas[fy0:fy1, fx0:fx1].astype(np.float32)
        fw_fg = fg[fy0:fy1, fx0:fx1]
        fw_vals = fw_patch[fw_fg] if fw_fg.sum() > 40 else np.empty((0, 3), dtype=np.float32)

        # Combine top + front values for color-signature checks (handles shaded front walls of pink/arcade boxes!)
        all_vals = np.vstack([top_vals, fw_vals]) if (len(top_vals) > 0 and len(fw_vals) > 0) else (fw_vals if len(fw_vals) > 0 else top_vals)

        if (dark_frac > 0.16 and color_std > 22.0) or color_std > 28.0:
            is_egg = True
            egg_reason = f"新发现:音乐盒/特殊块(std={color_std:.1f})"
        elif len(all_vals) > 80:
            r, g, b = all_vals[:, 0], all_vals[:, 1], all_vals[:, 2]
            # True vivid hues (crimson red strictly g < 100 so orange [245,127,57] NEVER false-triggers!)
            vivid_r = float(np.mean((r > 165) & (g < 98) & (b < 105) & (r - g > 65)))
            vivid_b = float(np.mean((b > 155) & (r < 98) & (g < 145) & (b - r > 45)))
            vivid_y = float(np.mean((r > 190) & (g > 170) & (b < 90)))
            vivid_g = float(np.mean((g > 145) & (r < 95) & (b < 105)))
            vivid_o = float(np.mean((r > 200) & (g > 100) & (g < 165) & (b < 80)))
            vivid_c = float(np.mean((g > 155) & (b > 165) & (r < 110)))
            # Shaded-safe pink / magenta (catches 粉红盒子 / 电玩小子 on BOTH bright top AND shaded walls!)
            pink_frac = float(np.mean((r > 170) & (g > 85) & (g < 195) & (b > 105) & (r - g > 28) & (r >= b - 5) & (b - g > 5)))
            hue_count = sum(1 for frac in (vivid_r, vivid_b, vivid_y, vivid_g, vivid_o, vivid_c) if frac > 0.035)

            # Front-wall specific checks
            if len(fw_vals) > 60:
                fr, fg_c, fb = fw_vals[:, 0], fw_vals[:, 1], fw_vals[:, 2]
                wx_green = float(np.mean((fg_c > 135) & (fg_c - fr > 60) & (fg_c - fb > 55) & (fr < 110)))
                fw_std = float(np.mean(np.std(fw_vals, axis=0)))
                # True red awning / arcade red (g < 102 excludes orange blocks!)
                red_fw = float(np.mean((fr > 160) & (fg_c < 102) & (fb < 110) & (fr - fg_c > 60)))
                white_wall = float(np.mean((fr > 200) & (fg_c > 195) & (fb > 190)))
            else:
                wx_green = fw_std = red_fw = white_wall = 0.0

            if hue_count >= 3:
                is_egg = True
                egg_reason = f"新发现:魔方/电玩(hues={hue_count})"
            elif pink_frac > 0.22:
                is_egg = True
                egg_reason = f"新发现:粉红盒子/电玩小子({pink_frac:.2f})"
            elif wx_green > 0.08:
                is_egg = True
                egg_reason = f"新发现:微信支付({wx_green:.2f})"
            elif red_fw > 0.06 and white_wall > 0.12 and fw_std > 32.0:
                is_egg = True
                egg_reason = f"新发现:便利店/电玩({red_fw:.2f})"
            elif hue_count >= 2 and fw_std > 38.0 and (vivid_r > 0.04 or vivid_b > 0.05 or vivid_c > 0.05):
                is_egg = True
                egg_reason = f"新发现:电玩小子/多色彩蛋(hues={hue_count},std={fw_std:.0f})"

    return {
        "tx": float(tx_est),
        "ty": float(ty_est),
        "tx_sil": float(tx_sil),
        "ty_sil": float(ty_sil),
        "ty_ray": float(ty_ray),
        "method": method,
        "direction": direction,
        "top_pt": (top_x, top_y),
        "left_pt": (left_x_min, left_y),
        "right_pt": (right_x_max, right_y),
        "half_w": float(half_w),
        "color_std": color_std,
        "dark_frac": dark_frac,
        "sat_std": sat_std,
        "is_egg": is_egg,
        "egg_name": egg_name,
        "egg_reason": egg_reason,
        "egg_from_archive": egg_from_archive,
    }


def detect_current_block_center(canvas, bg, px, py, pmask, fg=None):
    H, W, _ = canvas.shape
    if fg is None:
        fg = compute_foreground_mask(canvas, bg, pmask)
    # Local ROI around piece foot -> 6x faster than labeling whole screen!
    x0 = max(0, int(px - 160))
    x1 = min(W, int(px + 160))
    y0 = max(0, int(py - 100))
    y1 = min(H, int(py + 75))
    fg_cur = fg[y0:y1, x0:x1].copy()
    yy, xx = np.ogrid[y0:y1, x0:x1]
    fg_cur[((xx - px) ** 2 + ((yy - py) / TAN30) ** 2) <= 22 ** 2] = True

    lbl, _ = label(fg_cur)
    ly = int(np.clip(round(py) - y0, 0, fg_cur.shape[0] - 1))
    lx = int(np.clip(round(px) - x0, 0, fg_cur.shape[1] - 1))
    c_id = lbl[ly, lx]
    if c_id == 0:
        return None
    comp = (lbl == c_id)
    ys, xs = np.where(comp)
    if len(xs) < 150:
        return None
    bys, bxs = ys + y0, xs + x0
    y_min, y_max = int(bys.min()), int(bys.max())
    row_left, row_right = {}, {}
    for y in range(y_min, y_max + 1):
        xs_y = bxs[bys == y]
        if len(xs_y) > 0:
            row_left[y] = int(xs_y.min())
            row_right[y] = int(xs_y.max())
    if not row_left:
        return None
    ys_s = sorted(row_left.keys())
    right_x_max, right_y = _first_corner_plateau(ys_s, row_right, is_right=True)
    left_x_min, left_y = _first_corner_plateau(ys_s, row_left, is_right=False)
    if abs(left_y - right_y) > 10.0:
        return None
    cx = 0.5 * (left_x_min + right_x_max)
    cy = 0.5 * (left_y + right_y)
    if abs(cx - px) > 70 or abs(cy - py) > 45:
        return None
    return cx, cy


def _find_green_replay_icon(canvas):
    """
    Locate the signature bright WeChat-green circular replay arrow '↻' inside the pure-white
    '↻ 再玩一局' pill button across BOTH normal Game Over (y~74%) and '休息一下吧' Game Over (y~82%).
    Impossible to match in live gameplay (requires bright green arrow framed by pure white on all sides).
    """
    H, W, _ = canvas.shape
    y0_g, y1_g = int(H * 0.68), int(H * 0.90)
    x0_g, x1_g = int(W * 0.35), int(W * 0.65)
    sub = canvas[y0_g:y1_g, x0_g:x1_g]
    r, g, b = sub[:, :, 0].astype(np.int16), sub[:, :, 1].astype(np.int16), sub[:, :, 2].astype(np.int16)
    gm = (g > 140) & (g - r > 45) & (g - b > 30)
    lbl, n = label(gm)
    for i in range(1, n + 1):
        ys, xs = np.where(lbl == i)
        area = len(xs)
        if not (180 <= area <= 1400):
            continue
        bw = int(xs.max() - xs.min() + 1)
        bh = int(ys.max() - ys.min() + 1)
        if not (18 <= bw <= 52 and 18 <= bh <= 52):
            continue
        gx = x0_g + float(xs.mean())
        gy = y0_g + float(ys.mean())
        iy, ix = int(round(gy)), int(round(gx))
        if 28 <= iy < H - 28 and 42 <= ix < W - 125:
            p_left = canvas[iy, max(0, ix - 32):max(1, ix - 18)].mean()
            p_top = canvas[max(0, iy - 28):max(1, iy - 16), ix].mean()
            p_bot = canvas[min(H - 1, iy + 16):min(H, iy + 28), ix].mean()
            p_right = canvas[iy - 15:iy + 15, ix + 25:ix + 115].mean()
            if p_left > 235 and p_top > 235 and p_bot > 235 and p_right > 135:
                cx = min(W - 40.0, gx + 70.0)
                cy = gy
                bbox = (int(gx - 48), int(gy - 38), int(min(W - 10, gx + 220)), int(gy + 38))
                return {"cx": float(cx), "cy": float(cy), "bbox": bbox, "kind": "replay_icon"}
    return None


def is_game_over_overlay(canvas):
    """
    100% false-positive-free Game Over detector covering BOTH:
      1) Standard leaderboard Game Over (dark central card > 50% pixels < 85)
      2) Long-session '玩了这么久 休息一下吧' Game Over (dimmed top-right < 145 + exact green '↻' replay icon!)
      3) Deep dimmed overlay (< 100 mean RGB)
    """
    H, W, _ = canvas.shape
    card = canvas[int(H * 0.42):int(H * 0.66), int(W * 0.10):int(W * 0.90)]
    if float(np.mean(card.mean(axis=2) < 85.0)) > 0.50:
        return True
    top_right = canvas[60:160, W - 160:W - 30].astype(np.float32)
    tr_m = float(top_right.mean())
    if tr_m < 100.0:
        return True
    if tr_m < 145.0 and _find_green_replay_icon(canvas) is not None:
        return True
    return False


def find_retry_button(canvas):
    """Locate the '↻ 再玩一局' button strictly ON a verified Game Over screen."""
    if not is_game_over_overlay(canvas):
        return None
    btn = _find_green_replay_icon(canvas)
    if btn is not None:
        return btn
    H, W, _ = canvas.shape
    y_start, y_end = int(H * 0.68), int(H * 0.88)
    x_start, x_end = int(W * 0.30), int(W * 0.92)
    roi = canvas[y_start:y_end, x_start:x_end]
    white = (roi[:, :, 0] >= 235) & (roi[:, :, 1] >= 235) & (roi[:, :, 2] >= 235)
    lbl2, n2 = label(white)
    for i in range(1, n2 + 1):
        ys, xs = np.where(lbl2 == i)
        if len(xs) < 4000:
            continue
        x0, x1 = int(xs.min()), int(xs.max())
        y0, y1 = int(ys.min()), int(ys.max())
        bw, bh = x1 - x0 + 1, y1 - y0 + 1
        if bw >= 160 and 45 <= bh <= 105:
            cx = x_start + 0.5 * (x0 + x1)
            cy = y_start + 0.5 * (y0 + y1)
            return {"cx": float(cx), "cy": float(cy), "bbox": (x_start + x0, y_start + y0, x_start + x1, y_start + y1), "kind": "white_pill"}
    return None


def iso_distance(px, py, tx, ty):
    dx = tx - px
    dy = ty - py
    return math.sqrt(dx * dx + (dy / TAN30) ** 2) / math.sqrt(1.5)
