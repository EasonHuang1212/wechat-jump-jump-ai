import ctypes
import os
import queue
import subprocess
import sys
import tkinter as tk
from tkinter import simpledialog, messagebox
from PIL import Image, ImageTk

import vision as vis
from bot_engine import JumpBotEngine

VK_F8 = 0x77
VK_F9 = 0x78


class JumpBotGUI:
    PREVIEW_W = 415
    PREVIEW_H = 738
    LEFT_W = 429
    RIGHT_W = 508
    PANEL_H = 786

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("跳一跳 AI 助手 · 后台不抢鼠标 & 彩蛋监测版")
        self.root.configure(bg="#111622")
        self.root.resizable(False, False)

        self.ui_queue = queue.Queue()
        self.engine = JumpBotEngine(self.ui_queue)
        self._photo_ref = None
        self._placeholder_text_id = None
        self._f8_prev = False
        self._f9_prev = False
        self._u32 = ctypes.windll.user32

        # Dirty-check caches so unchanged labels/vars NEVER trigger redundant Tk redraws
        self._last_state_key = None
        self._last_preview_info = ""
        self._last_stats = {}

        self._build_ui()
        self._lock_window_geometry()

        self.root.bind("<Unmap>", self._on_visibility_change)
        self.root.bind("<Map>", self._on_visibility_change)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._tick()

    def _lock_window_geometry(self):
        """Measure true DPI-scaled sizes once, then freeze every container + root geometry permanently."""
        self.root.update_idletasks()
        left_w = max(self.LEFT_W, self.PREVIEW_W + 14)
        panel_h = max(self.PANEL_H, self._left_panel.winfo_reqheight())
        right_w = max(520, max(c.winfo_reqwidth() for c in self._top_cards) + 6)

        self._left_panel.configure(width=left_w, height=panel_h)
        self._left_panel.pack_propagate(False)
        self._right_panel.configure(width=right_w, height=panel_h)
        self._right_panel.pack_propagate(False)
        self._log_card.pack_propagate(False)
        self._log_frame.pack_propagate(False)

        self.root.update_idletasks()
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        self.root.geometry(f"{w}x{h}")
        self.root.minsize(w, h)
        self.root.maxsize(w, h)

        self._append_logs([
            ("系统就绪：后台 PostMessage 点击模式已启用（不会抢占鼠标）。", "ok"),
            ("提示：按 F8 开始/暂停，按 F9 随时立即停止；保持跳一跳窗口非最小化即可（可放后台被遮挡）。", "info"),
        ])

    def _on_visibility_change(self, _event=None):
        try:
            visible = (self.root.state() != "iconic")
            self.engine.gui_visible = visible
            if visible:
                self.engine.request_preview_refresh()
        except Exception:
            pass

    def _build_ui(self):
        bg_main = "#111622"
        bg_card = "#1a2234"
        fg_main = "#eaf0ff"
        fg_dim = "#8e9db8"

        container = tk.Frame(self.root, bg=bg_main, padx=14, pady=12)
        container.pack(fill="both", expand=True)

        # --- LEFT: Fixed-Size Live Vision Monitor (Canvas + in-place PhotoImage.paste) ---
        left = tk.Frame(
            container, bg=bg_card,
            bd=0, highlightthickness=1, highlightbackground="#2a3650"
        )
        left.grid(row=0, column=0, sticky="ns", padx=(0, 14))

        hdr_l = tk.Frame(left, bg="#151c2c", height=34, padx=10)
        hdr_l.pack(fill="x")
        hdr_l.pack_propagate(False)
        tk.Label(
            hdr_l, text="实时视觉监控", font=("Microsoft YaHei UI", 10, "bold"),
            fg="#5eead4", bg="#151c2c"
        ).pack(side="left", pady=6)
        self.lbl_preview_info = tk.Label(
            hdr_l, text="连接窗口中...", font=("Microsoft YaHei UI", 8),
            fg=fg_dim, bg="#151c2c", anchor="e", width=36
        )
        self.lbl_preview_info.pack(side="right", pady=6)

        placeholder = Image.new("RGB", (self.PREVIEW_W, self.PREVIEW_H), (11, 15, 24))
        self._photo_ref = ImageTk.PhotoImage(placeholder)
        self.preview_canvas = tk.Canvas(
            left, width=self.PREVIEW_W, height=self.PREVIEW_H,
            bg="#0b0f18", highlightthickness=0, bd=0
        )
        self.preview_canvas.pack(padx=6, pady=6)
        self.preview_canvas.create_image(0, 0, anchor="nw", image=self._photo_ref)
        self._placeholder_text_id = self.preview_canvas.create_text(
            self.PREVIEW_W // 2, self.PREVIEW_H // 2,
            text="等待捕捉「跳一跳」窗口...", fill=fg_dim,
            font=("Microsoft YaHei UI", 10)
        )

        # --- RIGHT: DPI-Measured Then Permanently Locked Dashboard, Controls & Log ---
        right = tk.Frame(container, bg=bg_main)
        right.grid(row=0, column=1, sticky="nsew")

        # 1. Status & Metrics Card
        stat_card = tk.Frame(right, bg=bg_card, padx=14, pady=10, highlightthickness=1, highlightbackground="#2a3650")
        stat_card.pack(fill="x", pady=(0, 10))

        top_row = tk.Frame(stat_card, bg=bg_card, height=24)
        top_row.pack(fill="x", pady=(0, 8))
        top_row.pack_propagate(False)
        self.lbl_status_dot = tk.Label(
            top_row, text="● 待机", font=("Microsoft YaHei UI", 11, "bold"),
            fg="#94a3b8", bg=bg_card, anchor="w", width=10
        )
        self.lbl_status_dot.pack(side="left")
        self.lbl_status_detail = tk.Label(
            top_row, text="快捷键: F8 开始/暂停  |  F9 立即停止",
            font=("Microsoft YaHei UI", 8), fg=fg_dim, bg=bg_card, anchor="e"
        )
        self.lbl_status_detail.pack(side="right")

        metrics = tk.Frame(stat_card, bg=bg_card)
        metrics.pack(fill="x")
        self.var_score = tk.StringVar(value="--")
        self.var_jumps = tk.StringVar(value="0")
        self.var_streak = tk.StringVar(value="0")
        self.var_eggs = tk.StringVar(value="0")

        for idx, (title, var, col) in enumerate([
            ("当前分数", self.var_score, "#34d399"),
            ("累计跳数", self.var_jumps, "#38bdf8"),
            ("中心连击", self.var_streak, "#fbbf24"),
            ("彩蛋激活", self.var_eggs, "#f472b6"),
        ]):
            box = tk.Frame(metrics, bg="#131927", padx=8, pady=6, highlightthickness=1, highlightbackground="#253047")
            box.grid(row=0, column=idx, sticky="ew", padx=(0 if idx == 0 else 6, 0))
            metrics.grid_columnconfigure(idx, weight=1, uniform="kpi")
            tk.Label(box, text=title, font=("Microsoft YaHei UI", 8), fg=fg_dim, bg="#131927").pack()
            tk.Label(
                box, textvariable=var, font=("Consolas", 16, "bold"),
                fg=col, bg="#131927", width=6, anchor="center"
            ).pack()

        # 2. Control Buttons Card
        ctrl_card = tk.Frame(right, bg=bg_card, padx=12, pady=10, highlightthickness=1, highlightbackground="#2a3650")
        ctrl_card.pack(fill="x", pady=(0, 10))

        btn_row1 = tk.Frame(ctrl_card, bg=bg_card)
        btn_row1.pack(fill="x", pady=(0, 6))
        self.btn_start = tk.Button(
            btn_row1, text="▶ 开始运行 (F8)", command=self._on_start,
            bg="#10b981", fg="#ffffff", activebackground="#059669", activeforeground="#ffffff",
            font=("Microsoft YaHei UI", 10, "bold"), relief="flat", pady=7, cursor="hand2"
        )
        self.btn_start.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_pause = tk.Button(
            btn_row1, text="⏸ 暂停 / 继续", command=self._on_pause,
            bg="#f59e0b", fg="#111622", activebackground="#d97706", activeforeground="#111622",
            font=("Microsoft YaHei UI", 10, "bold"), relief="flat", pady=7, cursor="hand2"
        )
        self.btn_pause.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_stop = tk.Button(
            btn_row1, text="⏹ 立即停止 (F9)", command=self._on_stop,
            bg="#ef4444", fg="#ffffff", activebackground="#dc2626", activeforeground="#ffffff",
            font=("Microsoft YaHei UI", 10, "bold"), relief="flat", pady=7, cursor="hand2"
        )
        self.btn_stop.pack(side="left", fill="x", expand=True)

        btn_row2 = tk.Frame(ctrl_card, bg=bg_card)
        btn_row2.pack(fill="x")
        tk.Button(
            btn_row2, text="⏭ 单跳测试", command=self._on_step,
            bg="#2563eb", fg="#ffffff", font=("Microsoft YaHei UI", 9), relief="flat", pady=5, cursor="hand2"
        ).pack(side="left", fill="x", expand=True, padx=(0, 6))

        tk.Button(
            btn_row2, text="📷 存为彩蛋", command=self._on_save_egg,
            bg="#7c3aed", fg="#ffffff", font=("Microsoft YaHei UI", 9), relief="flat", pady=5, cursor="hand2"
        ).pack(side="left", fill="x", expand=True, padx=(0, 6))

        tk.Button(
            btn_row2, text="🚫 标为非彩蛋", command=self._on_save_non_egg,
            bg="#475569", fg="#f8fafc", font=("Microsoft YaHei UI", 9), relief="flat", pady=5, cursor="hand2"
        ).pack(side="left", fill="x", expand=True, padx=(0, 6))

        tk.Button(
            btn_row2, text="📂 模板", command=self._on_open_egg_dir,
            bg="#334155", fg="#e2e8f0", font=("Microsoft YaHei UI", 9), relief="flat", pady=5, cursor="hand2"
        ).pack(side="left", padx=(0, 4))

        tk.Button(
            btn_row2, text="🔄", command=self._on_reload_eggs,
            bg="#334155", fg="#e2e8f0", font=("Microsoft YaHei UI", 9), relief="flat", pady=5, cursor="hand2"
        ).pack(side="left")

        # 3. Settings Card
        cfg_card = tk.Frame(right, bg=bg_card, padx=12, pady=10, highlightthickness=1, highlightbackground="#2a3650")
        cfg_card.pack(fill="x", pady=(0, 10))

        self.var_bg_click = tk.BooleanVar(value=True)
        self.var_auto_cal = tk.BooleanVar(value=False)
        self.var_auto_retry = tk.BooleanVar(value=True)
        self.var_auto_archive = tk.BooleanVar(value=True)
        self.var_heur_egg = tk.BooleanVar(value=True)
        self.var_normal_wait = tk.StringVar(value="0.05")
        self.var_egg_delay = tk.StringVar(value="0.30")
        self.var_egg_timeout = tk.StringVar(value="5.2")
        self.var_k = tk.StringVar(value="2.428")
        self.var_b = tk.StringVar(value="0.0")
        self.var_normal_wait.trace_add("write", lambda *_: self._sync_cfg(refresh_preview=False))
        self.var_egg_delay.trace_add("write", lambda *_: self._sync_cfg(refresh_preview=False))
        self.var_egg_timeout.trace_add("write", lambda *_: self._sync_cfg(refresh_preview=False))
        self.var_egg_count = tk.StringVar(
            value=f"彩蛋模板: {len(self.engine.egg_matcher.templates)} | 排除: {len(self.engine.egg_matcher.neg_templates)}"
        )

        r0 = tk.Frame(cfg_card, bg=bg_card)
        r0.pack(fill="x", pady=(0, 5))
        tk.Checkbutton(
            r0, text="后台不抢鼠标", variable=self.var_bg_click, command=self._sync_cfg,
            bg=bg_card, fg="#5eead4", selectcolor="#0f172a", activebackground=bg_card, activeforeground="#5eead4",
            font=("Microsoft YaHei UI", 9, "bold")
        ).pack(side="left", padx=(0, 8))
        tk.Checkbutton(
            r0, text="失败自动点「再玩一局」", variable=self.var_auto_retry, command=self._sync_cfg,
            bg=bg_card, fg="#fbbf24", selectcolor="#0f172a", activebackground=bg_card, activeforeground="#fbbf24",
            font=("Microsoft YaHei UI", 9, "bold")
        ).pack(side="left")
        tk.Label(
            r0, textvariable=self.var_egg_count, font=("Microsoft YaHei UI", 8),
            fg="#c084fc", bg=bg_card, anchor="e"
        ).pack(side="right")

        r1 = tk.Frame(cfg_card, bg=bg_card)
        r1.pack(fill="x", pady=(0, 5))
        tk.Checkbutton(
            r1, text="自动发现未知彩蛋", variable=self.var_heur_egg, command=self._sync_cfg,
            bg=bg_card, fg=fg_main, selectcolor="#0f172a", activebackground=bg_card, activeforeground=fg_main,
            font=("Microsoft YaHei UI", 9)
        ).pack(side="left", padx=(0, 8))
        tk.Checkbutton(
            r1, text="自动归档(免重复识别)", variable=self.var_auto_archive, command=self._sync_cfg,
            bg=bg_card, fg="#c084fc", selectcolor="#0f172a", activebackground=bg_card, activeforeground="#c084fc",
            font=("Microsoft YaHei UI", 9)
        ).pack(side="left", padx=(0, 8))
        tk.Checkbutton(
            r1, text="校准k", variable=self.var_auto_cal, command=self._sync_cfg,
            bg=bg_card, fg=fg_main, selectcolor="#0f172a", activebackground=bg_card, activeforeground=fg_main,
            font=("Microsoft YaHei UI", 9)
        ).pack(side="left")

        r2 = tk.Frame(cfg_card, bg=bg_card)
        r2.pack(fill="x")
        self.ent_k = None
        self.ent_b = None
        for lbl, var, width in [
            ("普通等(s):", self.var_normal_wait, 4),
            ("彩蛋起(s):", self.var_egg_delay, 4),
            ("上限(s):", self.var_egg_timeout, 4),
            ("k:", self.var_k, 5),
            ("b(ms):", self.var_b, 4),
        ]:
            tk.Label(r2, text=lbl, font=("Microsoft YaHei UI", 8), fg=fg_dim, bg=bg_card).pack(side="left")
            ent = tk.Entry(
                r2, textvariable=var, width=width, bg="#0f172a", fg="#f8fafc",
                insertbackground="#38bdf8", relief="flat", font=("Consolas", 9), justify="center"
            )
            ent.pack(side="left", padx=(2, 6))
            ent.bind("<Return>", lambda e: self._sync_cfg())
            ent.bind("<FocusOut>", lambda e: self._sync_cfg())
            if var is self.var_k:
                self.ent_k = ent
            elif var is self.var_b:
                self.ent_b = ent

        # 4. Event Log Card (pack_propagate(False) + unified native font -> ZERO window twitching!)
        log_card = tk.Frame(right, bg=bg_card, padx=10, pady=8, highlightthickness=1, highlightbackground="#2a3650")
        log_card.pack(fill="both", expand=True)
        log_card.pack_propagate(False)
        tk.Label(log_card, text="运行日志", font=("Microsoft YaHei UI", 9, "bold"), fg=fg_dim, bg=bg_card).pack(anchor="w", pady=(0, 4))

        log_frame = tk.Frame(log_card, bg="#0b0f18")
        log_frame.pack(fill="both", expand=True)
        log_frame.pack_propagate(False)
        self.txt_log = tk.Text(
            log_frame, bg="#0b0f18", fg="#cbd5e1",
            font=("Microsoft YaHei UI", 9), relief="flat",
            state="disabled", wrap="char", spacing1=1, spacing3=1, undo=False
        )
        sb = tk.Scrollbar(log_frame, command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=sb.set)
        self.txt_log.pack(side="left", fill="both", expand=True, padx=4, pady=4)
        sb.pack(side="right", fill="y")

        self.txt_log.tag_config("ok", foreground="#34d399")
        self.txt_log.tag_config("egg", foreground="#fbbf24")
        self.txt_log.tag_config("warn", foreground="#fb923c")
        self.txt_log.tag_config("err", foreground="#f87171")
        self.txt_log.tag_config("info", foreground="#cbd5e1")

        self._left_panel = left
        self._right_panel = right
        self._top_cards = (stat_card, ctrl_card, cfg_card)
        self._log_card = log_card
        self._log_frame = log_frame

    def _sync_cfg(self, refresh_preview=True):
        self.engine.cfg.use_background_click = self.var_bg_click.get()
        self.engine.cfg.auto_calibrate = self.var_auto_cal.get()
        self.engine.cfg.auto_retry = self.var_auto_retry.get()
        self.engine.cfg.auto_archive_eggs = self.var_auto_archive.get()
        self.engine.cfg.use_heuristic_egg = self.var_heur_egg.get()
        try:
            self.engine.cfg.normal_wait_s = max(0.0, min(3.0, float(self.var_normal_wait.get())))
        except Exception:
            pass
        try:
            self.engine.cfg.egg_monitor_delay_s = max(0.1, min(2.0, float(self.var_egg_delay.get())))
        except Exception:
            pass
        try:
            self.engine.cfg.egg_timeout_s = max(1.5, min(10.0, float(self.var_egg_timeout.get())))
        except Exception:
            pass
        try:
            self.engine.cfg.k = max(1.8, min(3.5, float(self.var_k.get())))
        except Exception:
            pass
        try:
            self.engine.cfg.b = max(-50.0, min(120.0, float(self.var_b.get())))
        except Exception:
            pass
        if refresh_preview:
            self.engine.request_preview_refresh()

    def _on_start(self):
        self._sync_cfg()
        self.engine.start(single_step=False)

    def _on_pause(self):
        self._sync_cfg()
        self.engine.pause_or_resume()

    def _on_stop(self):
        self.engine.stop()

    def _on_step(self):
        self._sync_cfg()
        self.engine.start(single_step=True)

    def _on_save_egg(self):
        name = simpledialog.askstring("保存彩蛋模板", "请输入彩蛋名称（音乐盒 / 便利店 / 魔方 / 微信支付 / 粉红盒子）：", parent=self.root)
        if not name:
            return
        path = self.engine.save_current_target_as_egg(name, negative=False)
        if path is None:
            messagebox.showwarning("提示", "当前画面尚未识别到目标方块，请先确保跳一跳处于游戏中。", parent=self.root)
        else:
            self._update_egg_count_label(len(self.engine.egg_matcher.templates))

    def _on_save_non_egg(self):
        name = simpledialog.askstring("标为非彩蛋（排除）", "请输入该普通方块名称（用于防止误等）：", parent=self.root)
        if not name:
            return
        path = self.engine.save_current_target_as_egg(name, negative=True)
        if path is None:
            messagebox.showwarning("提示", "当前画面尚未识别到目标方块。", parent=self.root)
        else:
            self._update_egg_count_label(len(self.engine.egg_matcher.templates))

    def _on_reload_eggs(self):
        n = self.engine.egg_matcher.reload()
        nn = len(self.engine.egg_matcher.neg_templates)
        self._update_egg_count_label(n)
        self._append_logs([(f"🔄 已重载模板库：彩蛋 {n} 个，排除 {nn} 个。", "ok")])
        self.engine.request_preview_refresh()

    def _on_open_egg_dir(self):
        try:
            os.startfile(vis.EGG_DIR)
        except Exception:
            subprocess.Popen(["explorer", vis.EGG_DIR])

    def _update_egg_count_label(self, egg_n):
        nn = len(self.engine.egg_matcher.neg_templates)
        txt = f"彩蛋模板: {egg_n} | 排除: {nn}"
        if self._last_stats.get("egg_txt") != txt:
            self._last_stats["egg_txt"] = txt
            self.var_egg_count.set(txt)

    def _append_logs(self, items):
        """Batch-insert all pending log lines in ONE Tk transaction (zero flicker/jitter)."""
        if not items:
            return
        at_bottom = self.txt_log.yview()[1] >= 0.96
        self.txt_log.configure(state="normal")
        for text, level in items:
            self.txt_log.insert("end", text + "\n", level)
        # Smooth incremental trim (keep newest 260 lines without sudden 100-line scrollbar jump)
        line_count = int(self.txt_log.index("end-1c").split(".")[0])
        if line_count > 300:
            self.txt_log.delete("1.0", f"{line_count - 260}.0")
        if at_bottom:
            self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _update_preview_image(self, pil_img: Image.Image):
        """In-place PhotoImage.paste on Canvas: zero object alloc/GC and zero layout reflow!"""
        if pil_img.size != (self.PREVIEW_W, self.PREVIEW_H):
            pil_img = pil_img.resize((self.PREVIEW_W, self.PREVIEW_H), Image.Resampling.BILINEAR)
        if self._placeholder_text_id is not None:
            self.preview_canvas.delete(self._placeholder_text_id)
            self._placeholder_text_id = None
        self._photo_ref.paste(pil_img)

    def _set_preview_info(self, text):
        short = text[:36]
        if short != self._last_preview_info:
            self._last_preview_info = short
            self.lbl_preview_info.configure(text=short)

    def _tick(self):
        """Single merged 60ms event loop handling both UI queue and global F8/F9 hotkeys."""
        # 1. Global Windows hotkeys (work even while user is working in other apps!)
        f8_now = bool(self._u32.GetAsyncKeyState(VK_F8) & 0x8000)
        f9_now = bool(self._u32.GetAsyncKeyState(VK_F9) & 0x8000)
        if f8_now and not self._f8_prev:
            self._on_pause()
        if f9_now and not self._f9_prev:
            self._on_stop()
        self._f8_prev = f8_now
        self._f9_prev = f9_now

        # 2. Drain UI queue in one batch (coalescing frames, stats, and logs!)
        latest_frame = None
        latest_stats = None
        latest_state = None
        latest_preview_status = None
        pending_logs = []

        try:
            for _ in range(64):
                kind, payload = self.ui_queue.get_nowait()
                if kind == "frame":
                    latest_frame = payload["image"]
                elif kind == "preview_status":
                    latest_preview_status = payload["text"]
                elif kind == "log":
                    pending_logs.append((payload["text"], payload.get("level", "info")))
                elif kind == "state":
                    latest_state = (payload["state"], payload.get("detail", ""))
                elif kind == "stats":
                    latest_stats = payload
        except queue.Empty:
            pass

        if latest_state is not None:
            st, det = latest_state
            if st != self._last_state_key:
                self._last_state_key = st
                if st == "running":
                    self.lbl_status_dot.configure(text="● 运行中", fg="#34d399")
                elif st == "paused":
                    self.lbl_status_dot.configure(text="● 已暂停", fg="#fbbf24")
                else:
                    self.lbl_status_dot.configure(text="● 待机", fg="#94a3b8")
            if det:
                self._set_preview_info(det)
        elif latest_preview_status is not None:
            self._set_preview_info(latest_preview_status)

        if latest_stats is not None:
            sc = latest_stats["score"]
            if sc is not None:
                sc_s = str(sc)
                if self._last_stats.get("score") != sc_s:
                    self._last_stats["score"] = sc_s
                    self.var_score.set(sc_s)
            for key, var in (
                ("jumps", self.var_jumps),
                ("streak", self.var_streak),
                ("eggs", self.var_eggs),
            ):
                val_s = str(latest_stats[key])
                if self._last_stats.get(key) != val_s:
                    self._last_stats[key] = val_s
                    var.set(val_s)
            self._update_egg_count_label(latest_stats["egg_count"])

            k_s = f"{latest_stats['k']:.3f}"
            if self._last_stats.get("k") != k_s and self.root.focus_get() != self.ent_k:
                self._last_stats["k"] = k_s
                self.var_k.set(k_s)
            b_s = f"{latest_stats.get('b', 0.0):.1f}"
            if self._last_stats.get("b") != b_s and self.root.focus_get() != self.ent_b:
                self._last_stats["b"] = b_s
                self.var_b.set(b_s)

        if pending_logs:
            self._append_logs(pending_logs)

        if latest_frame is not None and self.engine.gui_visible:
            self._update_preview_image(latest_frame)

        self.root.after(60, self._tick)

    def _on_close(self):
        self.engine.shutdown()
        self.root.after(120, self.root.destroy)


def main():
    autostart = ("--autostart" in sys.argv)
    root = tk.Tk()
    app = JumpBotGUI(root)
    if autostart:
        root.after(450, app._on_start)
    root.mainloop()


if __name__ == "__main__":
    main()
