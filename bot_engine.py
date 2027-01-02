import os
import time
import math
import queue
import threading
import numpy as np
from PIL import Image, ImageDraw, ImageFont

import vision as vis
import input_ctrl as ic

try:
    _OVERLAY_FONT = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 18)
except Exception:
    _OVERLAY_FONT = None


def render_overlay(canvas, px, py, cur_c, target, status_text="", score=None, k_val=2.44, out_size=(415, 738)):
    """Render annotated PIL Image (pre-resized on worker thread so GUI thread never lags!)."""
    im = Image.fromarray(canvas)
    draw = ImageDraw.Draw(im)

    if px is not None and py is not None:
        draw.ellipse([px - 7, py - 7, px + 7, py + 7], outline=(0, 235, 255), width=3)
        draw.line([px - 12, py, px + 12, py], fill=(0, 235, 255), width=2)
        draw.line([px, py - 12, px, py + 12], fill=(0, 235, 255), width=2)

    if cur_c is not None:
        draw.ellipse([cur_c[0] - 5, cur_c[1] - 5, cur_c[0] + 5, cur_c[1] + 5], outline=(255, 220, 0), width=2)

    if target is not None:
        tx, ty = target["tx"], target["ty"]
        color = (255, 180, 0) if target["is_egg"] else (255, 60, 80)
        draw.ellipse([tx - 9, ty - 9, tx + 9, ty + 9], outline=color, width=3)
        draw.line([tx - 18, ty, tx + 18, ty], fill=color, width=2)
        draw.line([tx, ty - 18, tx, ty + 18], fill=color, width=2)
        for pt in [target["top_pt"], target["left_pt"], target["right_pt"]]:
            draw.ellipse([pt[0] - 4, pt[1] - 4, pt[0] + 4, pt[1] + 4], outline=(50, 240, 120), width=2)
        if px is not None and py is not None:
            draw.line([px, py, tx, ty], fill=(255, 140, 40), width=3)
        if target["is_egg"]:
            hw = max(30, int(target["half_w"]))
            hh = int(hw * vis.TAN30)
            draw.rectangle([tx - hw, ty - hh, tx + hw, ty + hh], outline=(255, 200, 0), width=3)

    H, W, _ = canvas.shape
    draw.rectangle([0, 0, W, 38], fill=(16, 20, 30))
    sc_str = f"分:{score}" if score is not None else "分:--"
    banner = f"{sc_str} | k={k_val:.4f} | {status_text}"
    draw.text((10, 7), banner, fill=(235, 245, 255), font=_OVERLAY_FONT)
    if out_size is not None:
        im = im.resize(out_size, Image.Resampling.BILINEAR)
    return im


DEBUG_TRICKY_DIR = os.path.join(vis.APP_DIR, "debug_tricky")
os.makedirs(DEBUG_TRICKY_DIR, exist_ok=True)


class BotConfig:
    def __init__(self):
        # Exact physical constant for 608x1083 canvas (auto-scales with 608 / canvas_w):
        self.k = 2.428
        self.b = 0.0
        self.auto_calibrate = False
        self.auto_retry = True          # Auto-click '再玩一局' after game over!
        self.auto_archive_eggs = True   # One-shot auto-archive newly confirmed eggs & false positives!
        self.normal_wait_s = 0.00       # Extra wait AFTER settle (0.00 = jump immediately after CV; non-zero absorbs CV time!)
        self.egg_monitor_delay_s = 0.30 # Wait after settle before polling score for egg bonus
        self.egg_timeout_s = 5.20       # Max time to monitor score on egg block
        self.use_background_click = True
        self.use_heuristic_egg = True


class JumpBotEngine:
    def __init__(self, ui_queue: queue.Queue):
        self.ui_queue = ui_queue
        self.cfg = BotConfig()
        self.piece_det = vis.PieceDetector()
        self.egg_matcher = vis.EasterEggMatcher()

        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.app_closed_event = threading.Event()
        self.preview_dirty_event = threading.Event()
        self.preview_dirty_event.set()
        self.worker_thread = None
        self.lock = threading.Lock()

        # Latest raw capture & detection (for 1-click "Save current target as Easter Egg")
        self.last_raw_canvas = None
        self.last_target = None
        self.last_score = None
        self.best_score = 0
        self.rounds = 1
        self._last_preview_thumb = None
        self._cal_samples = []  # sliding window of clean (d_actual, actual_ms) for ridge (k, b) fit

        # Session telemetry
        self.jumps = 0
        self.streak = 0
        self.eggs_triggered = 0
        self.state = "idle"  # idle / running / paused
        self.gui_visible = True  # False when GUI is minimized -> skip overlay rendering for ~0% GUI CPU!

        # Dedicated background thread for idle preview (NEVER blocks Tkinter main thread!)
        self.preview_thread = threading.Thread(target=self._preview_loop, daemon=True)
        self.preview_thread.start()

    def request_preview_refresh(self):
        self.preview_dirty_event.set()

    def shutdown(self):
        self.stop_event.set()
        self.app_closed_event.set()
        self.preview_dirty_event.set()
        ic.restore_all_no_activate()

    def _preview_loop(self):
        while not self.app_closed_event.is_set():
            if self.state == "running" or not self.gui_visible:
                self._last_preview_thumb = None
                self.preview_dirty_event.wait(0.35)
                self.preview_dirty_event.clear()
                continue
            try:
                hwnd = ic.find_jump_window()
                if hwnd is None:
                    self._last_preview_thumb = None
                    self.emit("preview_status", text="未检测到「跳一跳」窗口")
                    self.preview_dirty_event.wait(0.65)
                    self.preview_dirty_event.clear()
                    continue
                if ic.is_window_minimized(hwnd):
                    self._last_preview_thumb = None
                    self.emit("preview_status", text="窗口已最小化，请还原")
                    self.preview_dirty_event.wait(0.65)
                    self.preview_dirty_event.clear()
                    continue

                canvas, geom = vis.capture_window_rgb(hwnd)
                thumb = canvas[::16, ::16].astype(np.int16)
                force = self.preview_dirty_event.is_set()
                if (not force) and (self._last_preview_thumb is not None) and (thumb.shape == self._last_preview_thumb.shape):
                    if float(np.mean(np.abs(thumb - self._last_preview_thumb))) < 0.8:
                        # Screen unchanged -> skip heavy CV and UI redraw completely!
                        self.preview_dirty_event.wait(0.55)
                        continue
                self.preview_dirty_event.clear()
                self._last_preview_thumb = thumb

                im, status = self._analyze_preview_frame(canvas)
                if im is not None:
                    self.emit("frame", image=im)
                self.emit("preview_status", text=status)
            except Exception as e:
                self.emit("preview_status", text=f"预览等待: {e}")
            self.preview_dirty_event.wait(0.55)

    def _analyze_preview_frame(self, canvas):
        px, py, pscore, pmask = self.piece_det.detect(canvas)
        bg = vis.estimate_background(canvas)
        score = vis.read_score(canvas, bg)
        if score is not None:
            self.last_score = score

        if pscore < 0.72:
            btn = vis.find_retry_button(canvas)
            msg = f"结算界面(已识别再玩按钮:{btn['kind']})" if btn else "未检测到棋子(可能在结算/开始界面)"
            im = render_overlay(canvas, None, None, None, None, msg, score, self.cfg.k)
            self._push_stats()
            return im, f"待机预览 ({msg})"

        fg = vis.compute_foreground_mask(canvas, bg, pmask)
        cur_c = vis.detect_current_block_center(canvas, bg, px, py, pmask, fg=fg)
        ray_orig = cur_c if (cur_c is not None and math.hypot(cur_c[0] - px, cur_c[1] - py) < 18.0) else (px, py)
        try:
            target = vis.detect_target_block(
                canvas, bg, px, py, pmask,
                egg_matcher=self.egg_matcher,
                use_heuristic_egg=self.cfg.use_heuristic_egg,
                fg=fg,
                ray_origin=ray_orig,
            )
            with self.lock:
                self.last_raw_canvas = canvas.copy()
                self.last_target = target
            d_iso = vis.iso_distance(px, py, target["tx"], target["ty"])
            hold_ms = self._compute_hold_ms(d_iso, canvas.shape[1])
            egg_tag = f" 🥚{target['egg_reason']}" if target["is_egg"] else ""
            status = f"预览 d={d_iso:.1f} t={hold_ms:.0f}ms ({target['method']}){egg_tag}"
        except Exception:
            target = None
            status = "预览 (未识别目标)"

        im = render_overlay(canvas, px, py, cur_c, target, status, score, self.cfg.k)
        self._push_stats()
        return im, status

    def emit(self, kind, **payload):
        try:
            self.ui_queue.put_nowait((kind, payload))
        except Exception:
            pass

    def log(self, msg, level="info"):
        ts = time.strftime("%H:%M:%S")
        self.emit("log", text=f"[{ts}] {msg}", level=level)

    def set_state(self, state, detail=""):
        self.state = state
        self.emit("state", state=state, detail=detail)

    def is_running(self):
        return self.worker_thread is not None and self.worker_thread.is_alive()

    def start(self, single_step=False):
        if self.is_running():
            if self.pause_event.is_set():
                self.pause_event.clear()
                self.set_state("running", "恢复运行")
                self.log("▶ 恢复运行", "ok")
            return
        self.stop_event.clear()
        self.pause_event.clear()
        self.worker_thread = threading.Thread(
            target=self._run_loop, args=(single_step,), daemon=True
        )
        self.worker_thread.start()

    def pause_or_resume(self):
        if not self.is_running():
            self.start(single_step=False)
            return
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.set_state("running", "已恢复")
            self.log("▶ 已恢复运行 (F8)", "ok")
        else:
            self.pause_event.set()
            ic.restore_all_no_activate()
            self.set_state("paused", "已暂停")
            self.log("⏸ 已暂停 (再按 F8 恢复)", "warn")

    def stop(self):
        self.stop_event.set()
        self.pause_event.clear()
        ic.restore_all_no_activate()
        self.set_state("idle", "已停止")
        self.log("⏹ 已发送停止信号", "warn")

    def reset_stats(self):
        self.jumps = 0
        self.streak = 0
        self.eggs_triggered = 0
        self._push_stats()

    def _push_stats(self):
        self.emit(
            "stats",
            score=self.last_score,
            best_score=self.best_score,
            rounds=self.rounds,
            jumps=self.jumps,
            streak=self.streak,
            eggs=self.eggs_triggered,
            k=self.cfg.k,
            b=self.cfg.b,
            egg_count=len(self.egg_matcher.templates),
        )

    def _update_physics_calibration(self, d_actual, actual_ms, is_bullseye):
        """Only gently adjust k when a jump actually missed center, clamped strictly to [2.40, 2.45]."""
        if is_bullseye:
            return
        k_obs = (actual_ms - self.cfg.b) / max(d_actual, 20.0)
        if 2.36 <= k_obs <= 2.49:
            self.cfg.k = float(np.clip(0.90 * self.cfg.k + 0.10 * k_obs, 2.40, 2.45))

    def _try_auto_retry(self, hwnd):
        """
        Wait for Game Over modal to settle, detect '再玩一局' button, click it in the
        background without stealing cursor, and verify the new game has started!
        Returns True if new round started cleanly, False if stopped or unable to restart.
        """
        self.set_state("running", "🔄 识别「再玩一局」中...")
        if not self.interruptible_sleep(0.95):
            return False

        for attempt in range(1, 5):
            if self.stop_event.is_set():
                return False
            try:
                canvas, geom = vis.capture_window_rgb(hwnd)
            except Exception:
                if not self.interruptible_sleep(0.4):
                    return False
                continue

            # Double-check it's truly Game Over before clicking! (Never click during live gameplay!)
            if not vis.is_game_over_overlay(canvas):
                px, py, pscore, _ = self.piece_det.detect(canvas)
                if pscore >= 0.70:
                    self.log("ℹ️ 检测到棋子仍在游戏中，取消重开继续游玩！", "ok")
                    return True
                if not self.interruptible_sleep(0.5):
                    return False
                continue

            btn = vis.find_retry_button(canvas)
            if btn is None:
                self.log(f"⚠️ 第 {attempt} 次未识别到「再玩一局」按钮，等待重试...", "warn")
                if attempt == 2:
                    self._save_tricky_debug(canvas, render_overlay(canvas, None, None, None, None, "未识别再玩按钮", self.last_score, self.cfg.k), "gameover_nobtn")
                if not self.interruptible_sleep(0.8):
                    return False
                continue

            # Draw detected button bbox and save debug preview
            im_btn = render_overlay(canvas, None, None, None, None, f"点击再玩一局({btn['kind']})", self.last_score, self.cfg.k, out_size=None)
            d = ImageDraw.Draw(im_btn)
            d.rectangle(btn["bbox"], outline=(0, 255, 120), width=4)
            self._save_tricky_debug(canvas, im_btn.resize((415, 738), Image.Resampling.BILINEAR), f"retry_r{self.rounds}")
            self.emit("frame", image=im_btn.resize((415, 738), Image.Resampling.BILINEAR))

            self.log(f"🔄 识别到「再玩一局」({btn['kind']}) @ ({btn['cx']:.0f},{btn['cy']:.0f})，自动点击开始下一把！", "ok")
            if self.cfg.use_background_click:
                ic.background_click_canvas_point(hwnd, geom, btn["cx"], btn["cy"])
            else:
                ic.foreground_click_canvas_point(hwnd, geom, btn["cx"], btn["cy"])

            # Wait for piece to drop onto Block 0 of the new round
            if not self.interruptible_sleep(1.25):
                return False

            # Verify restart succeeded
            for _ in range(6):
                if self.stop_event.is_set():
                    return False
                c2, _ = vis.capture_window_rgb(hwnd)
                px2, py2, psc2, _ = self.piece_det.detect(c2)
                if psc2 >= 0.72 and not vis.is_game_over_overlay(c2):
                    self.rounds += 1
                    self.streak = 0
                    self.last_score = 0
                    self.log(f"🎮 第 {self.rounds} 局自动开启成功！（历史最高分: {self.best_score}）", "ok")
                    self._push_stats()
                    return True
                if not self.interruptible_sleep(0.25):
                    return False

        self.log("❌ 自动重开尝试 4 次未成功，已停止（截图已存入 debug_tricky）", "err")
        return False

    def interruptible_sleep(self, sec):
        t_end = time.perf_counter() + max(0.0, sec)
        while time.perf_counter() < t_end:
            if self.stop_event.is_set():
                return False
            time.sleep(min(0.04, max(0.0, t_end - time.perf_counter())))
        return True

    def inspect_once_for_preview(self):
        """Lightweight single-frame capture & analysis when idle/paused."""
        hwnd = ic.find_jump_window()
        if hwnd is None:
            return None, "未检测到「跳一跳」窗口"
        if ic.is_window_minimized(hwnd):
            return None, "「跳一跳」已最小化，请还原窗口（可放后台被遮挡）"
        try:
            canvas, geom = vis.capture_window_rgb(hwnd)
        except Exception as e:
            return None, f"抓图失败: {e}"

        px, py, pscore, pmask = self.piece_det.detect(canvas)
        bg = vis.estimate_background(canvas)
        score = vis.read_score(canvas, bg)
        if score is not None:
            self.last_score = score

        if pscore < 0.72:
            im = render_overlay(canvas, None, None, None, None, "未检测到棋子(可能在结算/开始界面)", score, self.cfg.k)
            return im, "待机预览 (未检测到棋子)"

        fg = vis.compute_foreground_mask(canvas, bg, pmask)
        cur_c = vis.detect_current_block_center(canvas, bg, px, py, pmask, fg=fg)
        ray_orig = cur_c if (cur_c is not None and math.hypot(cur_c[0] - px, cur_c[1] - py) < 18.0) else (px, py)
        try:
            target = vis.detect_target_block(
                canvas, bg, px, py, pmask,
                egg_matcher=self.egg_matcher,
                use_heuristic_egg=self.cfg.use_heuristic_egg,
                fg=fg,
                ray_origin=ray_orig,
            )
            with self.lock:
                self.last_raw_canvas = canvas.copy()
                self.last_target = target
            d_iso = vis.iso_distance(px, py, target["tx"], target["ty"])
            hold_ms = self._compute_hold_ms(d_iso, canvas.shape[1])
            egg_tag = f" 🥚{target['egg_reason']}" if target["is_egg"] else ""
            status = f"预览 d={d_iso:.1f} t={hold_ms:.0f}ms ({target['method']}){egg_tag}"
        except Exception:
            target = None
            status = "预览 (未识别目标)"

        im = render_overlay(canvas, px, py, cur_c, target, status, score, self.cfg.k)
        self._push_stats()
        return im, status

    def save_current_target_as_egg(self, name, negative=False):
        with self.lock:
            if self.last_raw_canvas is None or self.last_target is None:
                return None
            canvas = self.last_raw_canvas.copy()
            tx, ty = self.last_target["tx"], self.last_target["ty"]
        path = self.egg_matcher.save_template(canvas, tx, ty, name, negative=negative)
        tag = "非彩蛋排除模板" if negative else "彩蛋模板"
        self.log(f"📷 已保存{tag}「{name}」-> {os.path.basename(path)}", "ok")
        self.request_preview_refresh()
        self._push_stats()
        return path

    def _save_tricky_debug(self, raw_canvas, annotated_im, tag):
        try:
            files = sorted(os.listdir(DEBUG_TRICKY_DIR))
            while len(files) >= 40:
                os.remove(os.path.join(DEBUG_TRICKY_DIR, files.pop(0)))
            ts = time.strftime("%H%M%S")
            Image.fromarray(raw_canvas).save(os.path.join(DEBUG_TRICKY_DIR, f"{ts}_{tag}_raw.png"))
            annotated_im.save(os.path.join(DEBUG_TRICKY_DIR, f"{ts}_{tag}_ann.jpg"), quality=88)
        except Exception:
            pass

    def _compute_hold_ms(self, d_iso, canvas_w):
        """
        Exact parabolic-inverse physics for WeChat Jump Jump:
          D(t) = alpha * t + beta * t^2  (because both vx and vy grow with hold time t!)
        Anchored to user's k (default 2.428 at d_ref=260px, W_ref=608px), with curvature
        q = beta/alpha = 0.068/s so:
          - d = 100..300px: matches 2.428*d within +-3ms (99%+ bullseye!)
          - d = 395..440px: automatically trims -18..-27ms, fixing all 8 ultra-long overshoots!
        """
        w_scale = 608.0 / max(200.0, float(canvas_w))
        d_norm = d_iso * w_scale  # normalized to 608px reference width
        # At d_ref=260, t_ref = 0.260 * 2.428 = 0.63128s -> alpha*(1 + q*t_ref) = 260/t_ref
        q = 0.068
        t_ref = 260.0 * (self.cfg.k / 1000.0)
        alpha = (260.0 / t_ref) / (1.0 + q * t_ref)
        beta = q * alpha
        t_sec = (-alpha + math.sqrt(alpha * alpha + 4.0 * beta * d_norm)) / (2.0 * beta)
        return max(95.0, t_sec * 1000.0 + self.cfg.b)

    def _capture_ripple_free_canvas(self, hwnd, f1, geom, p1x, p1y, p1sc=0.90, p1mask=None, t_f1=None):
        """
        100% MATHEMATICAL WATER RIPPLE ERASURE (4-frame min4 Temporal Filter):
          - Deadline-paced at 95ms intervals (0, 95, 190, 285ms from actual f1 capture time t_f1)
            so capture & detection overhead is absorbed into the interval instead of serially added.
          - Overlaps estimate_background(f1) into the first inter-frame gap (free ~4ms) and reuses it.
          - Uses a tight piece head/torso pixel-lock patch (<0.2ms) with automatic fallback to full
            piece_det.detect(fi) on any movement or interference.
          - Strict static early-exit: since static PrintWindow frames have 0 RGB noise, if the entire
            game field (y in [200, H-60]) has < 12 pixels changing by > 4 RGB across 95ms (zero
            ripples AND zero '+N' animation), exits early after f2/f3!
        Returns (clean_canvas, latest_f, latest_geom, px, py, pscore, pmask, bg_est).
        """
        frames = [f1]
        latest = f1
        latest_geom = geom
        px, py, psc, pmask = p1x, p1y, p1sc, p1mask
        t_base = t_f1 if t_f1 is not None else time.perf_counter()
        step_s = 0.095

        def _extract_torso(frame, cx, cy):
            h, w = frame.shape[:2]
            y0 = max(0, int(round(cy)) - 74)
            y1 = min(h, int(round(cy)) - 18)
            x0 = max(0, int(round(cx)) - 22)
            x1 = min(w, int(round(cx)) + 22)
            if y1 - y0 >= 20 and x1 - x0 >= 16:
                return (y0, y1, x0, x1), frame[y0:y1, x0:x1].astype(np.int16)
            return None, None

        torso_box, ref_torso = _extract_torso(f1, p1x, p1y)
        # Overlap background estimation into the f1 -> f2 wait gap (free!)
        bg_est = vis.estimate_background(f1)
        bg_i16 = bg_est.astype(np.int16)

        for _ in range(7):
            if len(frames) >= 4:
                break
            next_t = t_base + len(frames) * step_s
            rem = next_t - time.perf_counter()
            if rem > 0.002:
                if not self.interruptible_sleep(rem):
                    break
            t_cap_i = time.perf_counter()
            try:
                fi, gi = vis.capture_window_rgb(hwnd)
            except Exception:
                break
            if vis.is_game_over_overlay(fi):
                return fi, fi, gi, 0.0, 0.0, 0.0, None, None
            latest, latest_geom = fi, gi

            fast_locked = False
            if (
                torso_box is not None
                and fi.shape == frames[0].shape
                and psc >= 0.72
                and pmask is not None
            ):
                y0, y1, x0, x1 = torso_box
                cur_torso = fi[y0:y1, x0:x1].astype(np.int16)
                if float(np.mean(np.abs(cur_torso - ref_torso))) < 1.2:
                    fast_locked = True

            if fast_locked:
                frames.append(fi)
            else:
                px_i, py_i, psc_i, pm_i = self.piece_det.detect(fi)
                if psc_i >= 0.70:
                    # Require exact pixel-lock (< 0.8px shift) so min4 never blurs edges!
                    if math.hypot(px_i - p1x, py_i - p1y) < 0.8:
                        frames.append(fi)
                        px, py, psc, pmask = px_i, py_i, psc_i, pm_i
                    else:
                        # Camera still creeping -> reset baseline and keep collecting until 4 static frames
                        frames = [fi]
                        p1x, p1y = px_i, py_i
                        px, py, psc, pmask = px_i, py_i, psc_i, pm_i
                        t_base = t_cap_i
                        torso_box, ref_torso = _extract_torso(fi, p1x, p1y)
                        bg_est = vis.estimate_background(fi)
                        bg_i16 = bg_est.astype(np.int16)
                else:
                    px, py, psc, pmask = px_i, py_i, psc_i, pm_i
                    continue

            # Strict static early-exit: check entire game field y in [200, H-60] (including '+N' zone
            # so '+N' dark ghosts are NEVER left behind on 2-frame exit!).
            if len(frames) >= 2 and frames[-1].shape == frames[-2].shape:
                fh = frames[-1].shape[0]
                y_end = max(201, fh - 60)
                d_field = np.max(
                    np.abs(frames[-1][200:y_end].astype(np.int16) - frames[-2][200:y_end].astype(np.int16)),
                    axis=2,
                )
                if int(np.count_nonzero(d_field > 4)) < 12:
                    break

        if len(frames) >= 3:
            # Fast sparse background-aware bidirectional temporal filter (~4ms):
            #  - Compute fast pixel-wise min & max (~2ms) -> only sort the ~3% pixels that actually moved!
            #  - Bright white water ripples (I > clean) -> pixel-wise min (s0) erases 100%!
            #  - Dark moving shadows / '+32' over bg (2+ frames == bg, min < bg) -> snap cleanly to s2 (bg)!
            same_shape = [fk for fk in frames if fk.shape == frames[0].shape]
            if len(same_shape) >= 3:
                f_min = same_shape[0]
                f_max = same_shape[0]
                for fk in same_shape[1:]:
                    f_min = np.minimum(f_min, fk)
                    f_max = np.maximum(f_max, fk)
                clean = f_min.copy()
                changed = np.max(f_max - f_min, axis=2) > 9
                changed[:200, :] = False  # top score header always comes from latest frame
                ys_c, xs_c = np.where(changed)
                if len(ys_c) > 0:
                    vals = np.stack([fk[ys_c, xs_c] for fk in same_shape], axis=0)  # (N, K, 3)
                    lum = (0.3 * vals[:, :, 0] + 0.6 * vals[:, :, 1] + 0.1 * vals[:, :, 2])
                    order = np.argsort(lum, axis=0)  # (N, K)
                    k_idx = np.arange(len(ys_c))
                    v0 = vals[order[0], k_idx]
                    v1 = vals[order[1], k_idx]
                    v2 = vals[order[-2], k_idx]
                    v3 = vals[order[-1], k_idx]

                    # Strictly background-gated dark-transient removal ONLY!
                    # NEVER replace f_min with a brighter non-background pixel (which would re-inject
                    # 3-frame slow white water ripples back onto blocks, as happened at x=px+-95 in j297!).
                    # Because a white ripple is ALWAYS strictly brighter than bg, requiring two frames
                    # to match exact bg(y) (+-8 RGB) while v0 < bg(y) - 9 makes ripple re-injection
                    # mathematically IMPOSSIBLE, while erasing 100% of dark '+32' & shadow ghosts over bg!
                    if bg_i16.shape[0] != clean.shape[0]:
                        bg_est = vis.estimate_background(latest)
                        bg_i16 = bg_est.astype(np.int16)
                    bg_k = bg_i16[ys_c]  # (K, 3)
                    v1_is_bg = np.max(np.abs(v1.astype(np.int16) - bg_k), axis=1) <= 8
                    v2_is_bg = np.max(np.abs(v2.astype(np.int16) - bg_k), axis=1) <= 8
                    v3_is_bg = np.max(np.abs(v3.astype(np.int16) - bg_k), axis=1) <= 8
                    v0_dark_bg = np.max(bg_k - v0.astype(np.int16), axis=1) > 9
                    rep_bg = ((v1_is_bg & v2_is_bg) | (v2_is_bg & v3_is_bg)) & v0_dark_bg
                    if np.any(rep_bg):
                        clean[ys_c[rep_bg], xs_c[rep_bg]] = v2[rep_bg]
            else:
                clean = frames[0]
                for fk in frames[1:]:
                    if fk.shape == clean.shape:
                        clean = np.minimum(clean, fk)
        elif len(frames) == 2 and frames[1].shape == frames[0].shape:
            clean = np.minimum(frames[0], frames[1])
        else:
            clean = latest
        # Keep top score header from latest single frame so changing dark digits never double-expose
        if clean is not latest and clean.shape == latest.shape:
            clean = clean.copy()
            clean[:200, :] = latest[:200, :]
        if pmask is None:
            px, py, psc, pmask = self.piece_det.detect(latest)
        if bg_est is None or bg_est.shape[0] != clean.shape[0]:
            bg_est = vis.estimate_background(clean)
        return clean, latest, latest_geom, px, py, psc, pmask, bg_est

    def _wait_for_landing_settle(self, hwnd, pre_score=None):
        """
        Snappy landing settle + deadline-paced min4 ripple erasure:
          - Sleeps 0.71s through piece flight & main camera pan (saving ~4 wasted early FFTs).
          - Captures prev_pos and aligns precisely onto the 0.78s settle gate (eliminating ~30ms
            poll overshoot), then runs 95ms deadline-paced min4 with static early-exit.
        Returns (clean_canvas, geom, px, py, pscore, pmask, is_game_over, settle_ms, bg_est) or None.
        """
        t_rel = time.perf_counter()
        if not self.interruptible_sleep(0.71):
            return None

        prev_pos = None
        best_seen = None
        cur = geom = None
        px = py = pscore = 0.0
        pmask = None

        while True:
            if self.stop_event.is_set():
                return None

            t_cap_abs = time.perf_counter()
            cur, geom = vis.capture_window_rgb(hwnd)
            if vis.is_game_over_overlay(cur):
                return cur, geom, 0.0, 0.0, 0.0, None, True, (time.perf_counter() - t_rel) * 1000.0, None

            px, py, pscore, pmask = self.piece_det.detect(cur)
            t_cap_elapsed = t_cap_abs - t_rel
            elapsed = time.perf_counter() - t_rel

            if pscore >= 0.72:
                best_seen = (cur, geom, px, py, pscore, pmask)
                if prev_pos is not None:
                    move = math.hypot(px - prev_pos[0], py - prev_pos[1])
                    if t_cap_elapsed >= 0.778 and pscore >= 0.74 and move < 0.8:
                        # Camera pixel-locked at >=0.78s -> run deadline-paced min4 ripple erasure!
                        clean, latest, latest_geom, p3x, p3y, p3sc, p3m, bg_est = self._capture_ripple_free_canvas(
                            hwnd, cur, geom, px, py, p1sc=pscore, p1mask=pmask, t_f1=t_cap_abs
                        )
                        if p3sc < 0.65 or vis.is_game_over_overlay(latest):
                            return latest, latest_geom, 0.0, 0.0, 0.0, None, True, (time.perf_counter() - t_rel) * 1000.0, None
                        return clean, latest_geom, p3x, p3y, p3sc, p3m, False, (time.perf_counter() - t_rel) * 1000.0, bg_est
                prev_pos = (px, py)

            if elapsed >= 2.10:
                break
            # Align right onto the 0.78s capture gate when approaching it (zero cadence overshoot!)
            if elapsed < 0.78 and prev_pos is not None:
                sleep_s = max(0.010, 0.780 - elapsed)
            else:
                sleep_s = 0.028
            if not self.interruptible_sleep(sleep_s):
                return None

        elapsed_ms = (time.perf_counter() - t_rel) * 1000.0
        if best_seen is not None and not vis.is_game_over_overlay(cur):
            px, py, pscore, pmask = self.piece_det.detect(cur)
            if pscore >= 0.78:
                # Confirm piece is genuinely stationary upright (not mid-fall or yellow-block false match!)
                if self.interruptible_sleep(0.08):
                    c_chk, g_chk = vis.capture_window_rgb(hwnd)
                    if not vis.is_game_over_overlay(c_chk):
                        px2, py2, psc2, pm2 = self.piece_det.detect(c_chk)
                        if psc2 >= 0.78 and math.hypot(px2 - px, py2 - py) < 1.5:
                            return c_chk, g_chk, px2, py2, psc2, pm2, False, (time.perf_counter() - t_rel) * 1000.0, None
        return cur, geom, px, py, pscore, pmask, True, elapsed_ms, None

    def _post_landing_wait_and_monitor(self, hwnd, landed_frame, landed_geom, px, py, is_egg, egg_reason):
        """
        Post-landing flow:
          - Normal block: exact interruptible sleep of cfg.normal_wait_s (preserves min4 ripple-free
            frame by taking min with any extra capture if normal_wait_s >= 0.08s!).
          - Egg block: wait cfg.egg_monitor_delay_s (0.30s), snapshot score, continuously monitor
            until score increases (bonus activated!) -> immediately jump!
        """
        t_land = time.perf_counter()
        cur = landed_frame
        geom = landed_geom

        if not is_egg:
            wait_s = max(0.0, float(self.cfg.normal_wait_s))
            if wait_s >= 0.01:
                self.set_state("running", f"等待 {wait_s:.2f}s")
                if not self.interruptible_sleep(wait_s):
                    return cur, geom, False, 0, 0.0
                if wait_s >= 0.08:
                    cur_new, geom = vis.capture_window_rgb(hwnd)
                    if cur_new.shape == cur.shape:
                        merged = np.minimum(cur, cur_new)
                        merged[:200, :] = cur_new[:200, :]
                        cur = merged
                    else:
                        cur = cur_new
            return cur, geom, False, 0, (time.perf_counter() - t_land) * 1000.0

        delay_s = max(0.15, float(self.cfg.egg_monitor_delay_s))
        self.set_state("running", f"🥚 彩蛋({egg_reason}) · {delay_s:.1f}s后监测分数")
        if not self.interruptible_sleep(delay_s):
            return cur, geom, False, 0, 0.0
        cur, geom = vis.capture_window_rgb(hwnd)

        bg_base = vis.estimate_background(cur)
        base_score = vis.read_score(cur, bg_base)
        base_roi = vis.get_score_roi(cur)
        self.set_state("running", f"🥚 监测彩蛋加分 (基准分:{base_score})...")

        t_mon_start = time.perf_counter()
        max_mon = max(1.5, float(self.cfg.egg_timeout_s))
        roi_change_streak = 0
        last_ui_frame_ts = 0.0

        while (time.perf_counter() - t_mon_start) < max_mon:
            if self.stop_event.is_set():
                return cur, geom, False, 0, (time.perf_counter() - t_land) * 1000.0
            if not self.interruptible_sleep(0.10):
                return cur, geom, False, 0, (time.perf_counter() - t_land) * 1000.0

            cur, geom = vis.capture_window_rgb(hwnd)
            bg_now = vis.estimate_background(cur)
            now_score = vis.read_score(cur, bg_now)
            roi_diff = float(np.mean(np.abs(vis.get_score_roi(cur) - base_roi)))

            if now_score is not None and base_score is not None and now_score > base_score:
                bonus_delta = now_score - base_score
                self.eggs_triggered += 1
                self.last_score = now_score
                elapsed = time.perf_counter() - t_land
                self.log(
                    f"🎉 彩蛋激活！[{egg_reason}] 分数 {base_score} → {now_score} (+{bonus_delta})，耗时 {elapsed:.2f}s",
                    "egg",
                )
                self.interruptible_sleep(0.12)
                cur, geom = vis.capture_window_rgb(hwnd)
                return cur, geom, True, bonus_delta, (time.perf_counter() - t_land) * 1000.0

            if base_score is None and roi_diff > 2.5:
                roi_change_streak += 1
                if roi_change_streak >= 2:
                    self.eggs_triggered += 1
                    elapsed = time.perf_counter() - t_land
                    self.log(f"🎉 彩蛋分数区变化(diff={roi_diff:.1f})，耗时 {elapsed:.2f}s", "egg")
                    self.interruptible_sleep(0.12)
                    cur, geom = vis.capture_window_rgb(hwnd)
                    return cur, geom, True, 0, (time.perf_counter() - t_land) * 1000.0
            else:
                roi_change_streak = 0

            now_ts = time.perf_counter()
            if self.gui_visible and (now_ts - last_ui_frame_ts) >= 0.45:
                last_ui_frame_ts = now_ts
                im = render_overlay(
                    cur, px, py, None, None,
                    f"🥚 等待彩蛋激活 {now_ts-t_land:.1f}s/{max_mon:.1f}s (分:{base_score})",
                    base_score, self.cfg.k,
                )
                self.emit("frame", image=im)

        elapsed = time.perf_counter() - t_land
        self.log(f"⏱ 彩蛋监测 {elapsed:.1f}s 未检测到额外加分 [{egg_reason}]，继续下一步", "warn")
        return cur, geom, False, 0, (time.perf_counter() - t_land) * 1000.0

    def _run_loop(self, single_step=False):
        mode_str = "后台不抢鼠标(PostMessage)" if self.cfg.use_background_click else "前台兼容(SendInput)"
        self.set_state("running", "启动中...")
        self.log(f"▶ 开始运行 [{mode_str}] | t={self.cfg.k:.3f}*d+{self.cfg.b:.1f}ms | 自动重开={'开' if self.cfg.auto_retry else '关'}", "ok")

        # Carry over already-analyzed post-landing state to eliminate ALL duplicate CV between jumps!
        carry = None  # dict(canvas, geom, px, py, pscore, pmask, bg, fg, cur_c, score)

        try:
            self._run_loop_body(single_step, carry)
        finally:
            ic.restore_all_no_activate()
            self.set_state("idle", "待机")
            self._push_stats()

    def _run_loop_body(self, single_step, carry):
        close_recheck_done = False
        while not self.stop_event.is_set():
            if self.pause_event.is_set():
                ic.restore_all_no_activate()
            while self.pause_event.is_set() and not self.stop_event.is_set():
                carry = None
                time.sleep(0.08)
            if self.stop_event.is_set():
                break

            hwnd = ic.find_jump_window()
            if hwnd is None:
                self.log("❌ 未找到「跳一跳」窗口，已停止", "err")
                break
            if ic.is_window_minimized(hwnd):
                self.log("⚠️ 窗口处于最小化状态，暂停等待还原...", "warn")
                self.set_state("paused", "窗口最小化")
                carry = None
                self.interruptible_sleep(0.6)
                continue
            ic.set_window_no_activate(hwnd, bool(self.cfg.use_background_click))

            t_cv0 = time.perf_counter()
            t_settled = None
            if carry is not None:
                canvas = carry["canvas"]
                geom = carry["geom"]
                px, py, pscore, pmask = carry["px"], carry["py"], carry["pscore"], carry["pmask"]
                bg = carry["bg"]
                fg = carry["fg"]
                cur_c = carry["cur_c"]
                cur_score = carry["score"]
                t_settled = carry.get("t_settled")
                carry = None
            else:
                px = py = pscore = pmask = None
                canvas = geom = None
                for _ in range(10):
                    if self.stop_event.is_set():
                        break
                    try:
                        canvas, geom = vis.capture_window_rgb(hwnd)
                    except Exception as e:
                        self.log(f"⚠️ 抓图重试: {e}", "warn")
                        self.interruptible_sleep(0.12)
                        continue
                    if vis.is_game_over_overlay(canvas):
                        pscore = 0.0
                        break
                    px, py, pscore, pmask = self.piece_det.detect(canvas)
                    if pscore >= 0.74:
                        break
                    self.interruptible_sleep(0.08)

                if self.stop_event.is_set() or canvas is None:
                    break

                bg = vis.estimate_background(canvas)
                cur_score = vis.read_score(canvas, bg)
                if pscore is None or pscore < 0.74:
                    im = render_overlay(canvas, None, None, None, None, "结算界面 / 未检测到棋子", self.last_score, self.cfg.k)
                    self.emit("frame", image=im)
                    if self.cfg.auto_retry and not single_step:
                        if self._try_auto_retry(hwnd):
                            carry = None
                            continue
                    self.log(f"🏁 判定游戏结束 (pscore={0.0 if pscore is None else pscore:.2f})，最终分数: {self.last_score}", "err")
                    break
                fg = vis.compute_foreground_mask(canvas, bg, pmask)
                cur_c = vis.detect_current_block_center(canvas, bg, px, py, pmask, fg=fg)

            if cur_score is not None:
                self.last_score = cur_score
                if cur_score > self.best_score:
                    self.best_score = cur_score

            # If on a bullseye streak (streak >= 1), piece foot IS at current block center -> trust ray!
            trust_ray = (self.streak >= 1) or (cur_c is not None and math.hypot(cur_c[0] - px, cur_c[1] - py) < 12.0)
            ray_orig = cur_c if (cur_c is not None and math.hypot(cur_c[0] - px, cur_c[1] - py) < 16.0) else (px, py)
            try:
                target = vis.detect_target_block(
                    canvas, bg, px, py, pmask,
                    egg_matcher=self.egg_matcher,
                    use_heuristic_egg=self.cfg.use_heuristic_egg,
                    fg=fg,
                    ray_origin=ray_orig,
                    trust_ray=trust_ray,
                )
            except Exception as e:
                self.log(f"⚠️ 目标检测重试: {e}", "warn")
                self.interruptible_sleep(0.12)
                continue

            cv_ms = (time.perf_counter() - t_cv0) * 1000.0
            with self.lock:
                self.last_raw_canvas = canvas.copy()
                self.last_target = target

            d_iso = vis.iso_distance(px, py, target["tx"], target["ty"])
            if not (42.0 <= d_iso <= 620.0):
                self.log(f"⚠️ 异常距离 d={d_iso:.1f}（可能受特效干扰），跳过本帧重检", "warn")
                self.interruptible_sleep(0.15)
                continue

            # Extra safety guard: if target is ultra-close (d < 78px) AND only low-confidence
            # (not white_dot / top_face / sil_both), wait 0.38s for any fading ripple to vanish & recheck ONCE!
            if d_iso < 78.0 and target["method"] not in ("white_dot", "top_face", "sil_both") and not close_recheck_done:
                close_recheck_done = True
                self.log(f"🔎 超近低置信目标 d={d_iso:.1f} [{target['method']}]，等待 0.38s 重检防波纹干扰", "warn")
                self.interruptible_sleep(0.38)
                carry = None
                continue
            close_recheck_done = False

            # Compute exact parabolic-inverse hold duration (fixes ultra-long d > 395px overshoots!)
            hold_ms = self._compute_hold_ms(d_iso, canvas.shape[1])

            egg_tag = f" 🥚{target['egg_reason']}" if target["is_egg"] else ""
            status_txt = f"R{self.rounds} #{self.jumps + 1} 蓄力 {hold_ms:.0f}ms d={d_iso:.1f} ({target['method']}){egg_tag}"
            im = None
            if self.gui_visible:
                im = render_overlay(canvas, px, py, cur_c, target, status_txt, self.last_score, self.cfg.k)
                self.emit("frame", image=im)
            self.set_state("running", status_txt)

            # Compute-first delay absorption:
            # Default normal_wait_s = 0.00 -> 0ms sleep (jumps the instant CV finishes!).
            # If user manually configures normal_wait_s > 0, deduct elapsed CV time so
            # computation latency is NEVER stacked on top of the configured wait.
            pre_wait_ms = 0.0
            wait_cfg = max(0.0, float(self.cfg.normal_wait_s))
            if t_settled is not None and wait_cfg >= 0.005:
                rem_wait = wait_cfg - (time.perf_counter() - t_settled)
                if rem_wait >= 0.005:
                    t_pw0 = time.perf_counter()
                    self.set_state("running", f"补等 {rem_wait:.2f}s")
                    if not self.interruptible_sleep(rem_wait):
                        break
                    pre_wait_ms = (time.perf_counter() - t_pw0) * 1000.0
                    self.set_state("running", status_txt)

            # Execute jump!
            pre_score = self.last_score
            pre_canvas_ref = canvas
            pre_im_args = (canvas, px, py, cur_c, target, status_txt, self.last_score, self.cfg.k)
            pre_im_ref = im
            if self.cfg.use_background_click:
                actual_ms, _ = ic.background_press_and_hold(hwnd, hold_ms, stop_event=self.stop_event)
            else:
                actual_ms, _ = ic.foreground_press_and_hold(hwnd, geom, hold_ms, stop_event=self.stop_event)

            if self.stop_event.is_set():
                break

            self.jumps += 1

            # Wait for touchdown & new block drop-in settle (zero theme-fade stall!)
            res = self._wait_for_landing_settle(hwnd, pre_score=pre_score)
            if res is None:
                break
            land_canvas, land_geom, p2x, p2y, p2score, p2mask, is_over, settle_ms, land_bg = res
            if is_over:
                if pre_im_ref is None:
                    pre_im_ref = render_overlay(*pre_im_args)
                self._save_tricky_debug(pre_canvas_ref, pre_im_ref, f"FAIL_r{self.rounds}_j{self.jumps}")
                if self.gui_visible:
                    im_over = render_overlay(land_canvas, None, None, None, None, "掉落 / 准备重开", self.last_score, self.cfg.k)
                    self.emit("frame", image=im_over)
                self.log(
                    f"💥 第 {self.rounds} 局第 #{self.jumps} 跳掉落 (d={d_iso:.1f}, t={actual_ms:.0f}ms)，本局得分: {self.last_score} (最高: {self.best_score})",
                    "err",
                )
                if self.cfg.auto_retry and not single_step:
                    if self._try_auto_retry(hwnd):
                        carry = None
                        continue
                break

            # Post-landing flow:
            #   - Normal block: skip wait here and compute immediately (0ms delay on default normal_wait_s=0.00;
            #     any manually set normal_wait_s > 0 absorbs CV compute time right before the next jump!).
            #   - Egg block: run real-time OCR score monitor until bonus triggers -> jump immediately!
            if target["is_egg"]:
                final_canvas, final_geom, bonus_ok, bonus_delta, wait_ms = self._post_landing_wait_and_monitor(
                    hwnd, land_canvas, land_geom, p2x, p2y, True, target["egg_reason"]
                )
                next_t_settled = None
            else:
                final_canvas, final_geom = land_canvas, land_geom
                bonus_ok, bonus_delta, wait_ms = False, 0, 0.0
                next_t_settled = time.perf_counter()

            # Guard: if piece fell/tipped off during post-landing wait and Game Over appeared,
            # handle it IMMEDIATELY here (never carry a Game Over frame into the next jump!).
            if vis.is_game_over_overlay(final_canvas):
                if pre_im_ref is None:
                    pre_im_ref = render_overlay(*pre_im_args)
                self._save_tricky_debug(pre_canvas_ref, pre_im_ref, f"FAIL_r{self.rounds}_j{self.jumps}")
                if self.gui_visible:
                    im_over = render_overlay(final_canvas, None, None, None, None, "掉落 / 准备重开", self.last_score, self.cfg.k)
                    self.emit("frame", image=im_over)
                self.log(
                    f"💥 第 {self.rounds} 局第 #{self.jumps} 跳落稳后倾倒掉落 (d={d_iso:.1f}, t={actual_ms:.0f}ms)，本局得分: {self.last_score} (最高: {self.best_score})",
                    "err",
                )
                if self.cfg.auto_retry and not single_step:
                    if self._try_auto_retry(hwnd):
                        carry = None
                        continue
                break

            # One-shot auto-archiving: archive newly confirmed egg (or auto-exclude false heuristic) ONCE!
            # Guard: only auto-archive if the jump actually succeeded (not dead on game-over screen!)
            if self.cfg.auto_archive_eggs and target["is_egg"]:
                if not target.get("egg_from_archive", False):
                    if bonus_ok and bonus_delta > 0:
                        arch_name, is_new = self.egg_matcher.archive_confirmed_egg(
                            pre_canvas_ref, target["tx"], target["ty"], bonus_delta
                        )
                        if is_new:
                            self.log(f"📦 已永久归档新彩蛋「{arch_name}」，后续直接秒调归档不再重复识别！", "egg")
                    elif not bonus_ok and p2score >= 0.72:
                        hint = target["egg_reason"].split("(")[0].replace("新发现:", "")
                        ex_name, is_new = self.egg_matcher.archive_confirmed_non_egg(
                            pre_canvas_ref, target["tx"], target["ty"], label_hint=hint
                        )
                        if is_new:
                            self.log(f"🗂 已归档为非彩蛋排除「{ex_name}」，下次直接快速跳过！", "warn")
                elif bonus_ok:
                    self.egg_matcher.archive_confirmed_egg(pre_canvas_ref, target["tx"], target["ty"], bonus_delta)

            # Run post-landing CV EXACTLY ONCE (reusing land_bg when available) and carry directly into next jump!
            t_post = time.perf_counter()
            if final_canvas is not land_canvas:
                p2x, p2y, p2score, p2mask = self.piece_det.detect(final_canvas)
                final_bg = vis.estimate_background(final_canvas)
            else:
                final_bg = land_bg if land_bg is not None else vis.estimate_background(final_canvas)
            final_score = vis.read_score(final_canvas, final_bg)
            final_fg = vis.compute_foreground_mask(final_canvas, final_bg, p2mask) if p2mask is not None else None
            post_cur_c = vis.detect_current_block_center(final_canvas, final_bg, p2x, p2y, p2mask, fg=final_fg) if final_fg is not None else None

            delta_total = (final_score - pre_score) if (final_score is not None and pre_score is not None) else None
            delta_jump = (delta_total - bonus_delta) if (delta_total is not None and bonus_ok) else delta_total
            is_bullseye = (delta_jump is not None and delta_jump >= 2)
            if is_bullseye:
                self.streak += 1
            elif delta_jump == 1:
                self.streak = 0
                if pre_im_ref is None:
                    pre_im_ref = render_overlay(*pre_im_args)
                self._save_tricky_debug(pre_canvas_ref, pre_im_ref, f"edge_j{self.jumps}_hw{int(target['half_w'])}")
            elif target["half_w"] < 55.0:
                if pre_im_ref is None:
                    pre_im_ref = render_overlay(*pre_im_args)
                self._save_tricky_debug(pre_canvas_ref, pre_im_ref, f"small_j{self.jumps}_hw{int(target['half_w'])}")

            if final_score is not None:
                self.last_score = final_score
                if final_score > self.best_score:
                    self.best_score = final_score

            err_str = ""
            if target["method"] in ("white_dot", "top_face") and target["half_w"] >= 50.0 and post_cur_c is not None:
                vx = target["tx"] - px
                vy = (target["ty"] - py) / vis.TAN30
                vnorm = math.hypot(vx, vy) + 1e-8
                ex = p2x - post_cur_c[0]
                ey = (p2y - post_cur_c[1]) / vis.TAN30
                err_along = (ex * vx + ey * vy) / (vnorm * math.sqrt(1.5))
                err_perp = abs(ex * (-vy) + ey * vx) / (vnorm * math.sqrt(1.5))
                if abs(err_along) < 35.0 and err_perp < 6.0 and d_iso > 120.0:
                    err_str = f" err={err_along:+.1f}px"
                    if self.cfg.auto_calibrate:
                        d_actual = d_iso + err_along
                        self._update_physics_calibration(d_actual, actual_ms, is_bullseye)

            post_cv_ms = (time.perf_counter() - t_post) * 1000.0
            if p2score >= 0.76 and final_fg is not None and not vis.is_game_over_overlay(final_canvas):
                carry = {
                    "canvas": final_canvas, "geom": final_geom,
                    "px": p2x, "py": p2y, "pscore": p2score, "pmask": p2mask,
                    "bg": final_bg, "fg": final_fg, "cur_c": post_cur_c, "score": final_score,
                    "t_settled": next_t_settled,
                }

            d_str = f"+{delta_total}" if (delta_total is not None and delta_total >= 0) else str(delta_total)
            egg_done = f" 🥚+{bonus_delta}" if bonus_ok else ""
            total_wait_ms = wait_ms + pre_wait_ms
            self.log(
                f"R{self.rounds} #{self.jumps:03d} {pre_score}→{self.last_score}({d_str}) "
                f"d={d_iso:5.1f} t={actual_ms:4.0f}ms [{target['method']}] "
                f"(落稳{settle_ms:.0f}+等{total_wait_ms:.0f}+算{cv_ms+post_cv_ms:.0f}ms){err_str}{egg_done}",
                "ok" if is_bullseye else "info",
            )
            self._push_stats()

            if single_step:
                self.log("⏭ 单步测试完成", "info")
                break
