#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""MToolLocal 桌面控制台（Tkinter 原生 GUI）。

不打开浏览器、不依赖外部前端：直接在主进程里调用 core（配置 / 缓存 / 翻译队列 /
Ren'Py 适配器），并可选地在后台线程启动本地 HTTP 桥接供 Unity BepInEx 插件调用。

用法：
    pythonw gui.py        （无控制台窗口，推荐）
    python  gui.py        （带控制台输出，便于排查）
"""
import os
import queue
import sys
import threading
import time

# pythonw 下没有控制台，sys.stdout/stderr 为 None；必须先兜底，再导入会 print 的后端。
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import tkinter as tk  # noqa: E402
from tkinter import filedialog, messagebox, ttk  # noqa: E402
from tkinter import font as tkfont  # noqa: E402

import app as backend  # noqa: E402
import drop_target  # noqa: E402  原生文件拖放（纯 ctypes，零依赖）
from core.config import DEFAULT_PROMPT_TEMPLATE  # noqa: E402
from core.renpy_adapter import (  # noqa: E402
    apply_patch as renpy_apply_fn,
    detect as renpy_detect,
    existing_translations as renpy_existing_fn,
    extract as renpy_extract_fn,
    normalize_toggle_key,
)

# ---------- 配色（与网页控制台一致的深色风格）----------
BG = "#0e1319"
PANEL = "#151c25"
PANEL2 = "#1b2430"
FIELD = "#0e151d"
BORDER = "#273241"
TEXT = "#e6edf3"
MUTED = "#8fa3b8"
FAINT = "#5d6c7d"
ACCENT = "#4c8dff"
ACCENT_HOVER = "#6aa1ff"
ACCENT_DARK = "#2f6fe0"
DANGER = "#8f2f2b"
DANGER_HOVER = "#b23a34"
GREEN = "#3fb950"
ORANGE = "#d29922"

ENGINE_LABELS = ("Ren'Py（译文补丁）", "Unity（实时桥接）")
SRC_LANGS = ("ja", "en", "ko", "zh-CN", "auto")
TGT_LANGS = ("zh-CN", "en", "ja", "ko")
OUTLINE_COLOR_LABELS = ("深色", "浅色")
OUTLINE_COLOR_VALUES = {"深色": "dark", "浅色": "light"}


def _outline_color_label(value):
    """配置值（dark/light/旧十六进制色值）→ 下拉框显示项。"""
    low = str(value or "").strip().lower()
    if low in ("light", "white", "浅色", "白色", "白", "白边"):
        return "浅色"
    if low.startswith("#"):
        hexv = low[1:]
        if len(hexv) in (6, 8):
            hexv = hexv[:6]
        elif len(hexv) == 3:
            hexv = "".join(c * 2 for c in hexv)
        try:
            r, g, b = (int(hexv[i:i + 2], 16) for i in (0, 2, 4))
            return "浅色" if (r * 299 + g * 587 + b * 114) / 1000 >= 128 else "深色"
        except Exception:
            pass
    return "深色"


def _outline_color_value(label):
    """下拉框显示项 → 配置值（dark/light）。"""
    return OUTLINE_COLOR_VALUES.get(str(label or "").strip(), "dark")
WINDOW_TITLE = "MToolLocal · 本地游戏翻译工作台（拖放版）"
SINGLETON_MUTEX = "Local\\MToolLocal.DnD.Singleton"
_singleton_handle = None  # 保持句柄存活到进程结束，防止重复打开多个 GUI 窗口

STATUS_LABEL = {"queued": "排队中", "done": "已完成", "error": "失败"}
PROGRESS_LABEL = {
    "running": "翻译中…", "finished": "翻译完成",
    "stopped": "已停止", "error": "出错",
}

PROVIDER_VALUES = ("lmstudio", "google", "microsoft")
PROVIDER_LABELS = (
    "LM Studio / OpenAI 兼容（本地大模型）",
    "谷歌翻译（免费接口，无需 API Key）",
    "微软翻译（免费接口，无需 API Key）",
)
PROVIDER_HINTS = {
    "lmstudio": "请求本机 LM Studio / OpenAI 兼容接口的 /chat/completions；需要先加载模型并开启本地服务器。"
                "支持自定义提示词与术语表。",
    "google": "使用谷歌网页翻译的免费端点 translate.googleapis.com（非官方，无需申请 Key，可能限流）。"
              "中国大陆通常无法直连，请在下方「网络代理」填写本机代理（如 http://127.0.0.1:7890）或改用微软接口。"
              "免费接口不支持自定义提示词/术语表；[变量]{标签} 控制符会自动保护，不会被翻坏。",
    "microsoft": "使用微软 Edge 浏览器翻译的免鉴权端点 edge.microsoft.com/translate/translatetext"
                 "（无需申请 Key，可能限流或变更；旧的 translate/auth 令牌接口已被微软关停）。一般可直接连接。"
                 "免费接口不支持自定义提示词/术语表；[变量]{标签} 控制符会自动保护，不会被翻坏。",
}


class CheckBox(tk.Frame):
    """自绘复选框（深色界面专用）。

    ttk 的 Checkbutton 在 clam 主题下指示框又小又和深色背景接近，几乎看不出是否勾选；
    这里改用 Canvas 画 20px 高对比方框：未选中浅灰描边 + 深色内底，选中强调蓝填充 + 白色对勾。
    """

    def __init__(self, parent, text, variable, bg=PANEL, fg=TEXT, font=None,
                 box=20, command=None):
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0)
        self.var = variable
        self.command = command
        self._enabled = True
        self._fg = fg
        self._box = box
        self.canvas = tk.Canvas(self, width=box, height=box, bg=bg,
                                highlightthickness=0, bd=0, cursor="hand2")
        self.canvas.pack(side="left")
        self.label = tk.Label(self, text=text, bg=bg, fg=fg, font=font, cursor="hand2")
        self.label.pack(side="left", padx=(8, 0))
        for w in (self.canvas, self.label):
            w.bind("<Button-1>", self._toggle)
            w.bind("<Enter>", self._hover_on)
            w.bind("<Leave>", self._hover_off)
        self._trace = self.var.trace_add("write", lambda *a: self._draw())
        self._draw()

    def _hover_on(self, _event=None):
        if self._enabled:
            self.label.config(fg="#ffffff")

    def _hover_off(self, _event=None):
        self.label.config(fg=self._fg if self._enabled else FAINT)

    def _toggle(self, _event=None):
        if not self._enabled:
            return
        self.var.set(not bool(self.var.get()))
        if self.command:
            self.command()

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        self.label.config(fg=self._fg if self._enabled else FAINT,
                          cursor="hand2" if self._enabled else "arrow")
        self.canvas.config(cursor="hand2" if self._enabled else "arrow")
        self._draw()

    def _draw(self):
        c = self.canvas
        c.delete("all")
        b = self._box
        checked = bool(self.var.get())
        if not self._enabled:
            fill = "#1b232e" if checked else "#121922"
            outline = "#3c4858"
            mark = MUTED
        elif checked:
            fill = ACCENT_DARK
            outline = ACCENT_HOVER
            mark = "#ffffff"
        else:
            fill = FIELD
            outline = "#8497ad"
            mark = ""
        c.create_rectangle(1, 1, b - 1, b - 1, fill=fill, outline=outline, width=2)
        if checked:
            c.create_line(b * 0.26, b * 0.52, b * 0.44, b * 0.72, b * 0.78, b * 0.30,
                          fill=mark, width=max(3, int(b * 0.15)),
                          capstyle="round", joinstyle="round")


def enable_dpi_awareness():
    """让高 DPI 屏幕上的文字清晰不发虚。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


class App:
    def __init__(self, root):
        self.root = root
        self.root.title(WINDOW_TITLE)
        self.root.configure(bg=BG)
        self.root.geometry("1500x940")
        self.root.minsize(1120, 720)

        self.items = []          # 扫描得到的文本条目（dict 列表，含 translation）
        self.picked = []         # 与 items 对齐的勾选状态
        self.active_task = None
        self.active_indices = []
        self._last_progress = None
        self._edit_entry = None
        self._logs_seq = -1
        self._unity_sig = None
        self._cache_total = 0
        self._cache_name = ""
        self._tick_n = 0
        self._closed = False
        self.httpd = None
        self.bridge_ok = False
        self.bridge_error = ""
        self._ui_queue = queue.Queue()  # 工作线程 -> 主线程 的界面回调队列（Tkinter 非线程安全）

        self._setup_theme()
        self._init_vars(backend.config.get())
        self._build_ui()
        self._load_cfg_to_vars(backend.config.get())
        self._start_bridge()
        self._refresh_glossary()
        self._load_prompt()
        self._refresh_logs(force=True)
        self._update_header_status()
        # 原生文件拖放：整个窗口都能接收拖入的游戏目录 / game 目录 / exe
        self._drop_cleanup = drop_target.install_drop_target(self.root, self._on_dropped_paths)
        self.root.after(250, self._tick)

    def _on_dropped_paths(self, paths):
        """资源管理器拖入路径后的处理：解析游戏根目录并自动识别引擎。"""
        game_root, engine_hint = drop_target.resolve_dropped_game(paths)
        if not game_root:
            self._flash_drop_hint("未识别到游戏目录，请拖入游戏根目录、game 文件夹或游戏 exe")
            backend.log("拖入的路径未识别为游戏目录：%s" % paths, "warn")
            return
        self.var_game_path.set(game_root)
        if engine_hint:
            label = ENGINE_LABELS[0] if engine_hint == "renpy" else ENGINE_LABELS[1]
            self.var_engine_label.set(label)
        backend.log("已拖入游戏目录：%s（引擎：%s）" %
                    (game_root, engine_hint or "未识别，按当前选择"), "info")
        self._flash_drop_hint("已载入：%s" % game_root)
        # 自动触发一次引擎识别，省去用户再点「识别引擎」
        try:
            self._do_scan()
        except Exception as exc:
            backend.log("拖入后自动识别引擎失败：%s" % exc, "warn")

    def _flash_drop_hint(self, text):
        """短暂显示拖放反馈，几秒后恢复默认提示。"""
        try:
            self.drop_hint_label.config(text=text, fg=ACCENT)
            if getattr(self, "_drop_hint_job", None):
                self.root.after_cancel(self._drop_hint_job)
            self._drop_hint_job = self.root.after(
                4500, lambda: self.drop_hint_label.config(
                    text=drop_target.DROP_HINT_DEFAULT, fg=MUTED))
        except Exception:
            pass

    def _post_ui(self, callback):
        """工作线程把回调放进队列，由主线程 _tick 取出执行（Tkinter 只能在主线程操作）。"""
        self._ui_queue.put(callback)

    def _drain_ui_queue(self):
        while True:
            try:
                cb = self._ui_queue.get_nowait()
            except queue.Empty:
                return
            try:
                cb()
            except Exception as exc:
                backend.log("GUI 回调异常: %s" % exc, "error")

    # ================= 主题与样式 =================
    def _setup_theme(self):
        fams = set(tkfont.families(self.root))
        self.font_family = next(
            (n for n in ("Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Segoe UI")
             if n in fams), "Segoe UI")
        F = self.font_family
        self.f_base = (F, 10)
        self.f_small = (F, 9)
        self.f_bold = (F, 10, "bold")
        self.f_title = (F, 18, "bold")
        self.f_mono = ("Consolas", 10)
        self.tk_small = (F, 9)

        st = ttk.Style(self.root)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=TEXT, font=self.f_base,
                     focuscolor=ACCENT, troughcolor=FIELD, bordercolor=BORDER,
                     lightcolor=PANEL, darkcolor=PANEL)
        st.configure("TFrame", background=BG)
        st.configure("TLabel", background=BG, foreground=TEXT)

        # 按钮
        st.configure("TButton", background="#243141", foreground=TEXT,
                     bordercolor=BORDER, lightcolor="#243141", darkcolor="#243141",
                     padding=(12, 5), relief="flat", font=self.f_small)
        st.map("TButton",
               background=[("disabled", "#19212b"), ("pressed", "#1f2b39"), ("active", "#2f3f52")],
               foreground=[("disabled", "#5a6a7b")],
               bordercolor=[("active", "#3b4d62")])
        st.configure("Primary.TButton", background=ACCENT, foreground="#ffffff",
                     bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT)
        st.map("Primary.TButton",
               background=[("disabled", "#213353"), ("pressed", ACCENT_DARK), ("active", ACCENT_HOVER)],
               foreground=[("disabled", "#7d90aa")],
               bordercolor=[("disabled", "#213353"), ("active", ACCENT_HOVER)])
        st.configure("Danger.TButton", background=DANGER, foreground="#ffe1de",
                     bordercolor=DANGER, lightcolor=DANGER, darkcolor=DANGER)
        st.map("Danger.TButton",
               background=[("disabled", "#33201f"), ("pressed", "#6f2420"), ("active", DANGER_HOVER)],
               foreground=[("disabled", "#7c5f5d")],
               bordercolor=[("disabled", "#33201f"), ("active", DANGER_HOVER)])

        # 输入框
        st.configure("TEntry", fieldbackground=FIELD, foreground=TEXT, insertcolor=TEXT,
                     bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, padding=5)
        st.map("TEntry",
               fieldbackground=[("readonly", "#111922"), ("disabled", "#111922")],
               foreground=[("readonly", MUTED), ("disabled", MUTED)],
               bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)],
               darkcolor=[("focus", ACCENT)])
        st.configure("TCombobox", fieldbackground=FIELD, background="#2c3b4f",
                     foreground=TEXT, arrowcolor="#d7e3f0", arrowsize=19,
                     bordercolor="#3a4a5e", lightcolor="#3a4a5e", darkcolor="#3a4a5e",
                     padding=(6, 4),
                     selectbackground=FIELD, selectforeground=TEXT)
        st.map("TCombobox",
               fieldbackground=[("readonly", FIELD), ("disabled", "#111922")],
               foreground=[("readonly", TEXT), ("disabled", MUTED)],
               arrowcolor=[("disabled", FAINT), ("active", "#ffffff")],
               background=[("disabled", "#1a232e"), ("active", "#3a4c64"), ("pressed", "#2f4055")],
               selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", TEXT)],
               bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)],
               darkcolor=[("focus", ACCENT)])
        st.configure("TSpinbox", fieldbackground=FIELD, foreground=TEXT, insertcolor=TEXT,
                     arrowcolor=MUTED, bordercolor=BORDER, lightcolor=BORDER,
                     darkcolor=BORDER, padding=5)
        st.map("TSpinbox",
               arrowcolor=[("active", TEXT)],
               bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)],
               darkcolor=[("focus", ACCENT)])
        self.root.option_add("*TCombobox*Listbox.background", PANEL2)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self.root.option_add("*TCombobox*Listbox.font", self.f_base)

        # 复选框（clam 主题的有效选项是 indicatorbackground / indicatorforeground 与上下边框色）
        st.configure("TCheckbutton", background=BG, foreground=TEXT, focuscolor=BG,
                     indicatorbackground=FIELD, indicatorforeground=ACCENT,
                     upperbordercolor=BORDER, lowerbordercolor=BORDER,
                     padding=(2, 3), font=self.f_small)
        st.map("TCheckbutton",
               background=[("active", BG)],
               foreground=[("disabled", MUTED)],
               indicatorbackground=[("selected", "#1d3558"), ("active", "#16212d"),
                                    ("disabled", "#10161d")],
               indicatorforeground=[("selected", "#8fb8ff"), ("disabled", FAINT),
                                    ("active", TEXT)],
               upperbordercolor=[("focus", ACCENT)],
               lowerbordercolor=[("focus", ACCENT)])
        st.configure("Card.TCheckbutton", background=PANEL, foreground=TEXT,
                     focuscolor=PANEL, indicatorbackground=FIELD, indicatorforeground=ACCENT,
                     upperbordercolor=BORDER, lowerbordercolor=BORDER,
                     padding=(2, 3), font=self.f_small)
        st.map("Card.TCheckbutton",
               background=[("active", PANEL)],
               foreground=[("disabled", MUTED)],
               indicatorbackground=[("selected", "#1d3558"), ("active", "#16212d"),
                                    ("disabled", "#10161d")],
               indicatorforeground=[("selected", "#8fb8ff"), ("disabled", FAINT),
                                    ("active", TEXT)],
               upperbordercolor=[("focus", ACCENT)],
               lowerbordercolor=[("focus", ACCENT)])

        # 选项卡
        st.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(0, 2, 0, 0))
        st.configure("TNotebook.Tab", background="#141c25", foreground=MUTED,
                     padding=(18, 8), borderwidth=0, font=self.f_small,
                     lightcolor="#141c25", darkcolor="#141c25", bordercolor="#141c25")
        st.map("TNotebook.Tab",
               background=[("selected", PANEL), ("active", "#1a2430")],
               foreground=[("selected", TEXT), ("active", TEXT)],
               lightcolor=[("selected", BORDER), ("active", "#1a2430")],
               darkcolor=[("selected", BORDER), ("active", "#1a2430")],
               bordercolor=[("selected", BORDER), ("active", "#1a2430")],
               padding=[("selected", (18, 8))])

        # 进度条
        st.configure("Horizontal.TProgressbar", troughcolor="#0d141c", background=ACCENT,
                     bordercolor="#0d141c", lightcolor=ACCENT, darkcolor=ACCENT,
                     thickness=14)
        st.map("Horizontal.TProgressbar",
               background=[("disabled", FAINT)])

        # 表格
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                     foreground=TEXT, rowheight=30, borderwidth=0, relief="flat",
                     font=self.f_small)
        st.map("Treeview",
               background=[("selected", "#24406b")],
               foreground=[("selected", "#ffffff")])
        st.configure("Treeview.Heading", background="#1c2632", foreground="#a8bccf",
                     relief="flat", padding=(8, 6), font=(F, 9, "bold"), borderwidth=0)
        st.map("Treeview.Heading",
               background=[("active", "#263445")], foreground=[("active", TEXT)])

        # 滚动条
        st.configure("Vertical.TScrollbar", background="#2b3a4b", troughcolor=PANEL,
                     bordercolor=PANEL, arrowcolor=MUTED, lightcolor="#2b3a4b",
                     darkcolor="#2b3a4b", gripcount=0)
        st.configure("Horizontal.TScrollbar", background="#2b3a4b", troughcolor=PANEL,
                     bordercolor=PANEL, arrowcolor=MUTED, lightcolor="#2b3a4b",
                     darkcolor="#2b3a4b", gripcount=0)
        st.map("Vertical.TScrollbar", background=[("active", "#3a4c61")])
        st.map("Horizontal.TScrollbar", background=[("active", "#3a4c61")])

    # ================= 变量与界面 =================
    def _init_vars(self, cfg):
        self.var_provider = tk.StringVar(value=PROVIDER_LABELS[0])
        self.var_http_proxy = tk.StringVar()
        self.var_choice_size = tk.StringVar()
        self.var_outline_size = tk.StringVar()
        self.var_outline_color = tk.StringVar(value=OUTLINE_COLOR_LABELS[0])
        self.var_lm_url = tk.StringVar()
        self.var_model = tk.StringVar()
        self.var_src_lang = tk.StringVar()
        self.var_tgt_lang = tk.StringVar()
        self.var_temp = tk.StringVar()
        self.var_conc = tk.StringVar()
        self.var_mock = tk.BooleanVar()
        self.var_game_path = tk.StringVar()
        self.var_engine_label = tk.StringVar()
        self.var_font_path = tk.StringVar()
        self.var_font_size = tk.StringVar()
        self.var_font_offset = tk.StringVar()
        self.var_force_lang = tk.BooleanVar()
        self.var_wrap_ui = tk.BooleanVar()
        self.var_lang_toggle = tk.BooleanVar()
        self.var_toggle_key = tk.StringVar()
        self.var_translate_names = tk.BooleanVar()
        self.var_include_rpyc = tk.BooleanVar(value=False)
        self.var_only_untranslated = tk.BooleanVar(value=False)
        self.var_tl_lang = tk.StringVar(value="schinese")
        self.var_gloss_src = tk.StringVar()
        self.var_gloss_dst = tk.StringVar()
        self.var_manual_text = tk.StringVar()
        self.var_unity_msg = tk.StringVar()
        self.var_prompt_msg = tk.StringVar()
        self.var_cfg_msg = tk.StringVar()
        self.var_lm_result = tk.StringVar()
        self.var_scan_label = tk.StringVar(
            value="尚未识别引擎 · 确认游戏目录后点击「识别引擎」")

        self.var_engine_label.trace_add("write", lambda *a: self._refresh_key_preview())
        self.var_toggle_key.trace_add("write", lambda *a: self._refresh_key_preview())
        self.var_translate_names.trace_add("write", lambda *a: self._on_names_toggle())
        self.var_provider.trace_add("write", lambda *a: self._refresh_provider_ui())

    def _card(self, parent, pady_top=0):
        f = tk.Frame(parent, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        f.pack(fill="x", pady=(pady_top, 0) if pady_top else 0)
        return f

    def _section_title(self, parent, text, pady=(10, 2)):
        lbl = tk.Label(parent, text=text, bg=PANEL, fg=TEXT, font=self.f_bold, anchor="w")
        lbl.pack(fill="x", padx=12, pady=pady)
        return lbl

    def _hint(self, parent, text, bg=PANEL, pady=(0, 8), padx=12):
        lbl = tk.Label(parent, text=text, bg=bg, fg=MUTED, font=self.f_small,
                       anchor="w", justify="left")
        lbl.pack(fill="x", padx=padx, pady=pady)
        return lbl

    @staticmethod
    def _autowrap(label, container, margin=56):
        def on_conf(event):
            try:
                label.configure(wraplength=max(240, event.width - margin))
            except Exception:
                pass
        container.bind("<Configure>", on_conf, add="+")

    def _build_ui(self):
        self._build_header()
        self._build_game_bar()
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=18, pady=(0, 10))
        self.tab_translate = self._build_tab_translate()
        self.tab_settings = self._build_tab_settings()
        self.tab_unity = self._build_tab_unity()
        self.tab_glossary = self._build_tab_glossary()
        self.tab_prompt = self._build_tab_prompt()
        self.tab_logs = self._build_tab_logs()
        self.logs_tab_index = self.notebook.index(self.tab_logs)
        self.unity_tab_index = self.notebook.index(self.tab_unity)
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

    def _build_header(self):
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=18, pady=(12, 8))
        left = tk.Frame(header, bg=BG)
        left.pack(side="left")
        tk.Label(left, text="MToolLocal", bg=BG, fg=TEXT, font=self.f_title).pack(anchor="w")
        tk.Label(left, text="本地游戏翻译工作台 · Ren'Py 译文补丁 / Unity 实时桥接 · LM Studio 本地大模型 / 谷歌 / 微软免费接口",
                 bg=BG, fg=MUTED, font=self.f_small).pack(anchor="w", pady=(2, 0))
        right = tk.Frame(header, bg=BG)
        right.pack(side="right")
        line1 = tk.Frame(right, bg=BG)
        line1.pack(anchor="e")
        self.dot_label = tk.Label(line1, text="●", bg=BG, fg=GREEN, font=(self.font_family, 12))
        self.dot_label.pack(side="left", padx=(0, 4))
        self.status_label = tk.Label(line1, text="就绪", bg=BG, fg=TEXT, font=self.f_small)
        self.status_label.pack(side="left")
        self.bridge_label = tk.Label(right, text="", bg=BG, fg=MUTED, font=self.f_small)
        self.bridge_label.pack(anchor="e", pady=(2, 0))

    def _build_game_bar(self):
        bar = tk.Frame(self.root, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        bar.pack(fill="x", padx=18, pady=(0, 10))
        row = tk.Frame(bar, bg=PANEL)
        row.pack(fill="x", padx=12, pady=(9, 4))
        tk.Label(row, text="引擎", bg=PANEL, fg=MUTED, font=self.f_small).pack(side="left", padx=(0, 6))
        self.engine_combo = ttk.Combobox(row, textvariable=self.var_engine_label,
                                         values=ENGINE_LABELS, state="readonly",
                                         width=20, font=self.f_small)
        self.engine_combo.pack(side="left", padx=(0, 14))
        tk.Label(row, text="游戏根目录", bg=PANEL, fg=MUTED, font=self.f_small).pack(side="left", padx=(0, 6))
        self.game_entry = ttk.Entry(row, textvariable=self.var_game_path, font=self.f_small)
        self.game_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(row, text="浏览…", command=self._browse_game).pack(side="left", padx=(0, 6))
        self.header_scan_btn = ttk.Button(row, text="识别引擎", command=self._do_scan)
        self.header_scan_btn.pack(side="left")
        self.scan_label = tk.Label(bar, textvariable=self.var_scan_label, bg=PANEL,
                                   fg=MUTED, font=self.f_small, anchor="w")
        self.scan_label.pack(fill="x", padx=12, pady=(0, 1))
        self.drop_hint_label = tk.Label(
            bar, text=drop_target.DROP_HINT_DEFAULT, bg=PANEL, fg=MUTED,
            font=self.f_small, anchor="w")
        self.drop_hint_label.pack(fill="x", padx=12, pady=(0, 7))

    # ---------- 标签页 1：翻译补丁 ----------
    def _build_tab_translate(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text="翻译补丁")
        inner = tk.Frame(tab, bg=BG)
        inner.pack(fill="both", expand=True, padx=12, pady=12)

        toolbar = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        toolbar.pack(fill="x")
        tin = tk.Frame(toolbar, bg=PANEL)
        tin.pack(fill="x", padx=10, pady=8)

        self.extract_btn = ttk.Button(tin, text="扫描脚本中的文本", command=self._do_extract)
        self.extract_btn.pack(side="left")
        self.translate_btn = ttk.Button(tin, text="批量翻译选中文本", style="Primary.TButton",
                                        command=self._do_translate)
        self.translate_btn.pack(side="left", padx=(6, 0))
        self.stop_btn = ttk.Button(tin, text="停止翻译", style="Danger.TButton",
                                   command=self._do_stop, state="disabled")
        self.stop_btn.pack(side="left", padx=(6, 0))
        self.apply_btn = ttk.Button(tin, text="写入 game/tl 补丁", command=self._do_apply)
        self.apply_btn.pack(side="left", padx=(6, 0))

        self.lang_entry = ttk.Entry(tin, textvariable=self.var_tl_lang, width=10, font=self.f_small)
        self.lang_entry.pack(side="right")
        tk.Label(tin, text="补丁语言", bg=PANEL, fg=MUTED, font=self.f_small).pack(
            side="right", padx=(0, 6))
        self.include_rpyc_chk = CheckBox(
            tin, "同时扫描 .rpyc（无需运行游戏）", self.var_include_rpyc,
            bg=PANEL, font=self.f_small)
        self.include_rpyc_chk.pack(side="right", padx=(0, 14))

        # 进度
        prog = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        prog.pack(fill="x", pady=(10, 0))
        prow = tk.Frame(prog, bg=PANEL)
        prow.pack(fill="x", padx=12, pady=(8, 4))
        self.progress_label = tk.Label(prow, text="翻译进度", bg=PANEL, fg=TEXT, font=self.f_bold)
        self.progress_label.pack(side="left")
        self.progress_pct = tk.Label(prow, text="0%", bg=PANEL, fg=ACCENT, font=self.f_bold)
        self.progress_pct.pack(side="right")
        self.progress_var = tk.DoubleVar(value=0.0)
        self.progress_bar = ttk.Progressbar(prog, variable=self.progress_var, maximum=100,
                                            style="Horizontal.TProgressbar")
        self.progress_bar.pack(fill="x", padx=12)
        self.progress_meta = tk.Label(prog, text="尚未开始翻译", bg=PANEL, fg=MUTED,
                                      font=self.f_small, anchor="w")
        self.progress_meta.pack(fill="x", padx=12, pady=(4, 8))

        # 表格
        card = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="both", expand=True, pady=(10, 0))
        head = tk.Frame(card, bg=PANEL)
        head.pack(fill="x", padx=10, pady=(8, 4))
        self.count_label = tk.Label(head, text="尚未扫描 · 点击「扫描脚本中的文本」开始",
                                    bg=PANEL, fg=MUTED, font=self.f_small, anchor="w")
        self.count_label.pack(side="left")
        ttk.Button(head, text="全不选", command=lambda: self._set_all(False)).pack(side="right")
        ttk.Button(head, text="全选", command=lambda: self._set_all(True)).pack(side="right", padx=(0, 6))
        self.untranslated_chk = CheckBox(
            head, "未翻译", self.var_only_untranslated, bg=PANEL,
            font=self.f_small, command=self._on_untranslated_toggle)
        self.untranslated_chk.pack(side="right", padx=(0, 10))

        twrap = tk.Frame(card, bg=PANEL)
        twrap.pack(fill="both", expand=True, padx=8)
        cols = ("pick", "kind", "loc", "src", "dst")
        self.tree = ttk.Treeview(twrap, columns=cols, show="headings", selectmode="browse")
        headings = {"pick": "选择", "kind": "类型", "loc": "位置", "src": "原文", "dst": "译文"}
        widths = {"pick": 54, "kind": 140, "loc": 170, "src": 520, "dst": 520}
        for c in cols:
            anchor = "center" if c in ("pick",) else "w"
            stretch = c in ("src", "dst")
            self.tree.heading(c, text=headings[c], anchor=anchor)
            self.tree.column(c, width=widths[c], minwidth=50 if c == "pick" else 110,
                             stretch=stretch, anchor=anchor)
        vsb = ttk.Scrollbar(twrap, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(twrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        twrap.rowconfigure(0, weight=1)
        twrap.columnconfigure(0, weight=1)
        self.tree.tag_configure("odd", background="#131a23")
        self.tree.tag_configure("even", background=PANEL)
        self.tree.tag_configure("skip", foreground=FAINT)
        # 表格交互：选择列单击切换勾选；译文列双击 / F2 内联编辑
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Double-1>", self._on_tree_dblclick)
        self.tree.bind("<F2>", self._on_tree_f2)
        self._hint(card, "点击「选择」列切换勾选；双击译文单元格（或选中行按 F2）即可直接编辑译文。"
                         "勾选「未翻译」会自动只选中尚无译文的条目，方便补翻漏翻内容。"
                         "「角色名(不翻译)」行置灰、不参与翻译与写入。", pady=(4, 8))
        return tab

    # ---------- 标签页 2：翻译设置 ----------
    def _build_tab_settings(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text="翻译设置")
        inner = tk.Frame(tab, bg=BG)
        inner.pack(fill="both", expand=True, padx=12, pady=12)

        # --- 翻译接口 ---
        card = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="x")
        self._section_title(card, "翻译接口（本地 LM Studio / 谷歌免费接口 / 微软免费接口）", pady=(10, 6))
        body = tk.Frame(card, bg=PANEL)
        body.pack(fill="x", padx=12, pady=(0, 10))
        body.columnconfigure(1, weight=1)
        body.columnconfigure(3, weight=1)

        def glabel(text, r, c, padx=(0, 8)):
            tk.Label(body, text=text, bg=PANEL, fg=MUTED, font=self.f_small).grid(
                row=r, column=c, sticky="w", padx=padx, pady=5)

        glabel("翻译接口", 0, 0)
        self.provider_combo = ttk.Combobox(
            body, textvariable=self.var_provider, values=PROVIDER_LABELS,
            state="readonly", width=36, font=self.f_small)
        self.provider_combo.grid(row=0, column=1, columnspan=3, sticky="w", pady=5)
        self.provider_combo.bind("<<ComboboxSelected>>", self._on_provider_change)
        self.provider_hint = tk.Label(body, text="", bg=PANEL, fg=MUTED, font=self.f_small,
                                      anchor="w", justify="left")
        self.provider_hint.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 4))
        self._autowrap(self.provider_hint, body, margin=34)

        glabel("LM Studio 地址", 2, 0)
        self.lm_url_entry = ttk.Entry(body, textvariable=self.var_lm_url, font=self.f_small)
        self.lm_url_entry.grid(row=2, column=1, columnspan=3, sticky="ew", pady=5)
        glabel("模型名", 3, 0)
        self.lm_model_entry = ttk.Entry(body, textvariable=self.var_model, font=self.f_small)
        self.lm_model_entry.grid(row=3, column=1, columnspan=3, sticky="ew", pady=5)
        glabel("源语言", 4, 0)
        ttk.Combobox(body, textvariable=self.var_src_lang, values=SRC_LANGS,
                     state="readonly", width=10, font=self.f_small).grid(
            row=4, column=1, sticky="w", pady=5)
        glabel("目标语言", 4, 2, padx=(16, 8))
        ttk.Combobox(body, textvariable=self.var_tgt_lang, values=TGT_LANGS,
                     state="readonly", width=10, font=self.f_small).grid(
            row=4, column=3, sticky="w", pady=5)
        glabel("温度（LM Studio）", 5, 0)
        self.lm_temp_spin = ttk.Spinbox(body, textvariable=self.var_temp, from_=0.0, to=1.0,
                                        increment=0.1, width=8, font=self.f_small)
        self.lm_temp_spin.grid(row=5, column=1, sticky="w", pady=5)
        glabel("并发数", 5, 2, padx=(16, 8))
        ttk.Spinbox(body, textvariable=self.var_conc, from_=1, to=8,
                    increment=1, width=8, font=self.f_small).grid(
            row=5, column=3, sticky="w", pady=5)
        glabel("网络代理", 6, 0)
        ttk.Entry(body, textvariable=self.var_http_proxy, font=self.f_small).grid(
            row=6, column=1, columnspan=3, sticky="ew", pady=5)
        proxy_hint = tk.Label(
            body, bg=PANEL, fg=MUTED, font=self.f_small, anchor="w", justify="left",
            text="可选，如 http://127.0.0.1:7890；留空 = 跟随 Windows 系统代理设置。"
                 "谷歌免费接口在中国大陆一般需要代理；微软免费接口一般可直接连接。")
        proxy_hint.grid(row=7, column=0, columnspan=4, sticky="ew", pady=(0, 2))
        self._autowrap(proxy_hint, body, margin=34)

        row4 = tk.Frame(body, bg=PANEL)
        row4.grid(row=8, column=0, columnspan=4, sticky="ew", pady=(8, 2))
        self.mock_chk = CheckBox(row4, "模拟模式（不请求接口，用「【模拟译文】+原文」测试整条链路）",
                                 self.var_mock, bg=PANEL, font=self.f_small)
        self.mock_chk.pack(side="left")
        ttk.Button(row4, text="测试连接", command=self._do_test_connection).pack(side="right")
        ttk.Button(row4, text="保存配置", style="Primary.TButton",
                   command=self._do_save_config).pack(side="right", padx=(0, 6))
        tk.Label(body, textvariable=self.var_lm_result, bg=PANEL, fg=MUTED,
                 font=self.f_small, anchor="w").grid(
            row=9, column=0, columnspan=4, sticky="ew", pady=(2, 0))

        # --- Ren'Py 字体与字号 ---
        card2 = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        card2.pack(fill="x", pady=(12, 0))
        self._section_title(card2, "Ren'Py 字体与字号选项", pady=(10, 6))
        fields = tk.Frame(card2, bg=PANEL)
        fields.pack(fill="x", padx=12, pady=(0, 4))

        def small_field(parent, label, var, width, spin_from=None, spin_to=None, increment=None):
            tk.Label(parent, text=label, bg=PANEL, fg=MUTED, font=self.f_small).pack(
                side="left", padx=(0, 6))
            if spin_from is not None:
                w = ttk.Spinbox(parent, textvariable=var, from_=spin_from, to=spin_to,
                                increment=increment, width=width, font=self.f_small)
            else:
                w = ttk.Entry(parent, textvariable=var, width=width, font=self.f_small)
            w.pack(side="left", padx=(0, 14))
            return w

        tk.Label(fields, text="中文字体", bg=PANEL, fg=MUTED, font=self.f_small).pack(
            side="left", padx=(0, 6))
        self.font_entry = ttk.Entry(fields, textvariable=self.var_font_path,
                                    state="readonly", font=self.f_small)
        self.font_entry.pack(side="left", fill="x", expand=True, padx=(0, 16))

        fields2 = tk.Frame(card2, bg=PANEL)
        fields2.pack(fill="x", padx=12, pady=(0, 6))
        small_field(fields2, "对白字号", self.var_font_size, 6, 8, 72, 1)
        small_field(fields2, "对话选择框字号", self.var_choice_size, 6, 8, 72, 1)
        small_field(fields2, "字号偏移", self.var_font_offset, 6, -30, 30, 1)
        small_field(fields2, "切换快捷键", self.var_toggle_key, 8)
        self.key_preview = tk.Label(fields2, text="→ K_F8", bg=PANEL, fg=ACCENT, font=self.f_small)
        self.key_preview.pack(side="left")

        fields3 = tk.Frame(card2, bg=PANEL)
        fields3.pack(fill="x", padx=12, pady=(0, 6))
        small_field(fields3, "文字描边（0=关闭）", self.var_outline_size, 4, 0, 8, 1)
        tk.Label(fields3, text="描边颜色", bg=PANEL, fg=MUTED, font=self.f_small).pack(
            side="left", padx=(0, 6))
        ttk.Combobox(fields3, textvariable=self.var_outline_color, values=OUTLINE_COLOR_LABELS,
                     state="readonly", width=5, font=self.f_small).pack(side="left", padx=(0, 14))
        tk.Label(fields3, text="深色=黑边，浅色=白边；对白与对话选择文字外描边，背景与文字颜色接近时更易阅读",
                 bg=PANEL, fg=MUTED, font=self.f_small).pack(side="left")

        checks = tk.Frame(card2, bg=PANEL)
        checks.pack(fill="x", padx=12, pady=(8, 2))
        CheckBox(checks, "强制切换到补丁语言", self.var_force_lang,
                 bg=PANEL, font=self.f_small).pack(side="left", padx=(0, 24))
        CheckBox(checks, "自动包裹界面文本（否则菜单外的界面不生效）", self.var_wrap_ui,
                 bg=PANEL, font=self.f_small).pack(side="left", padx=(0, 24))
        CheckBox(checks, "游戏内一键切换语言", self.var_lang_toggle,
                 bg=PANEL, font=self.f_small).pack(side="left", padx=(0, 24))
        self.names_chk = CheckBox(checks, "翻译角色名（默认不翻）", self.var_translate_names,
                                  bg=PANEL, font=self.f_small)
        self.names_chk.pack(side="left")

        hint = tk.Label(card2, bg=PANEL, fg=MUTED, font=self.f_small, anchor="w", justify="left",
                        text="「对白字号」作用于对白、界面、按钮、输入框、标题等文本（可再叠加字号偏移）；"
                             "「对话选择框字号」单独控制对话选项按钮的大小（gui.choice_button_text_size），不叠加偏移。\n"
                             "角色名保留游戏自身设置的默认字号，工具不改动（不再写入 gui.name_text_size）。\n"
                             "「文字描边」给对白和对话选择文字加外描边（0=关闭，默认 2px 深色），"
                             "适合背景与文字颜色接近、看不清的游戏；描边颜色只有「深色（黑边）/ 浅色（白边）」两档可选。\n"
                             "开启「一键切换语言」后，进游戏按快捷键即可在「中文补丁」和「游戏原语言」间即时切换，"
                             "重启后保持上次选择；逻辑写死在 game/mtool_local_lang.rpy，离线可用，删掉该文件即还原。"
                             "快捷键写 F8 / Space 即可，工具自动转成 Ren'Py 键名（K_F8 / K_SPACE），"
                             "注意避开游戏占用的键（Ren'Py 默认 F5 快存、F9 快读、F11 全屏）。"
                             "「翻译角色名」关闭时：角色名保留 Character(_(\"Name\")) 包裹但不写译文，中文模式下显示原文。")
        hint.pack(fill="x", padx=12, pady=(2, 10))
        self._autowrap(hint, card2, margin=32)

        # --- 使用流程提示 ---
        tips = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        tips.pack(fill="x", pady=(12, 0))
        tk.Label(tips, text="使用流程", bg=PANEL, fg=TEXT, font=self.f_bold,
                 anchor="w").pack(fill="x", padx=12, pady=(10, 2))
        th = tk.Label(
            tips, bg=PANEL, fg=MUTED, font=self.f_small, anchor="w", justify="left",
            text="① 确认上方游戏根目录并「识别引擎」 → ② 在「翻译补丁」页点「扫描脚本中的文本」 → "
                 "③ 勾选要翻译的条目（需要时双击译文单元格直接修改） → ④「批量翻译选中文本」（可随时停止） → "
                 "⑤「写入 game/tl 补丁」。\n"
                 "翻译接口三选一：本地 LM Studio（可改提示词/术语表）、谷歌免费接口、微软免费接口"
                 "（后两者无需申请 Key，但需联网且不支持提示词/术语表）；免费接口失败时可换接口或填代理后重试。\n"
                 "补丁写入后游戏可完全离线运行，不再需要翻译接口；游戏内按快捷键（默认 F8）在中文补丁和原语言间切换。\n"
                 "修改提示词/恢复默认不会自动清空译文缓存；修改本页设置后，点「保存配置」或直接扫描、翻译、写入都会自动保存。")
        th.pack(fill="x", padx=12, pady=(0, 10))
        self._autowrap(th, tips, margin=32)

        # 填充空白，保持顶部对齐
        filler = tk.Frame(inner, bg=BG)
        filler.pack(fill="both", expand=True)
        self._refresh_provider_ui()
        return tab

    # ---------- 标签页 3：Unity 桥接 ----------
    def _build_tab_unity(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text="Unity 实时桥接")
        inner = tk.Frame(tab, bg=BG)
        inner.pack(fill="both", expand=True, padx=12, pady=12)

        card = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="x")
        head = tk.Frame(card, bg=PANEL)
        head.pack(fill="x", padx=12, pady=(10, 4))
        self.bridge_status_label = tk.Label(head, text="HTTP 桥接检测中…", bg=PANEL,
                                            fg=TEXT, font=self.f_bold)
        self.bridge_status_label.pack(side="left")
        self.unity_count_label = tk.Label(head, text="任务 0 条", bg=PANEL, fg=MUTED,
                                          font=self.f_small)
        self.unity_count_label.pack(side="right")

        hint = tk.Label(card, bg=PANEL, fg=MUTED, font=self.f_small, anchor="w", justify="left",
                        text="Unity 端由 BepInEx 插件把游戏里显示的文本 POST 到 "
                             "http://127.0.0.1:8766/api/unity/capture，再从 /api/unity/result 拉取译文。"
                             "本窗口启动时会在后台开启该本地桥接端口（不占浏览器内存）；"
                             "若提示端口被占用，说明旧版 app.py 服务仍在运行，关闭它后重试即可（只影响 Unity，Ren'Py 不受影响）。")
        hint.pack(fill="x", padx=12, pady=(0, 8))
        self._autowrap(hint, card, margin=32)

        row = tk.Frame(card, bg=PANEL)
        row.pack(fill="x", padx=12, pady=(0, 4))
        ttk.Button(row, text="刷新捕获队列", command=lambda: self._refresh_unity(force=True)).pack(
            side="left", padx=(0, 8))
        self.manual_entry = ttk.Entry(row, textvariable=self.var_manual_text, font=self.f_small)
        self.manual_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.manual_entry.bind("<Return>", lambda e: self._do_manual_translate())
        ttk.Button(row, text="提交翻译", style="Primary.TButton",
                   command=self._do_manual_translate).pack(side="left")
        tk.Label(card, textvariable=self.var_unity_msg, bg=PANEL, fg=MUTED, font=self.f_small,
                 anchor="w").pack(fill="x", padx=12, pady=(2, 8))

        tcard = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        tcard.pack(fill="both", expand=True, pady=(10, 0))
        twrap = tk.Frame(tcard, bg=PANEL)
        twrap.pack(fill="both", expand=True, padx=8, pady=8)
        cols = ("status", "source", "result")
        self.unity_tree = ttk.Treeview(twrap, columns=cols, show="headings", selectmode="browse")
        for c, txt, w in (("status", "状态", 90), ("source", "原文", 480), ("result", "译文 / 错误", 520)):
            self.unity_tree.heading(c, text=txt, anchor="w")
            self.unity_tree.column(c, width=w, stretch=c in ("source", "result"),
                                   anchor="w", minwidth=80)
        vsb = ttk.Scrollbar(twrap, orient="vertical", command=self.unity_tree.yview)
        hsb = ttk.Scrollbar(twrap, orient="horizontal", command=self.unity_tree.xview)
        self.unity_tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.unity_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        twrap.rowconfigure(0, weight=1)
        twrap.columnconfigure(0, weight=1)
        self.unity_tree.tag_configure("odd", background="#131a23")
        self.unity_tree.tag_configure("even", background=PANEL)
        self.unity_tree.tag_configure("err", foreground="#e58a84")
        self.unity_tree.tag_configure("ok", foreground="#8fd6b4")
        return tab

    # ---------- 标签页 4：术语表 ----------
    def _build_tab_glossary(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text="术语表")
        inner = tk.Frame(tab, bg=BG)
        inner.pack(fill="both", expand=True, padx=12, pady=12)

        card = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="x")
        self._section_title(card, "新增术语（固定译法，翻译时随提示词下发给模型）", pady=(10, 6))
        row = tk.Frame(card, bg=PANEL)
        row.pack(fill="x", padx=12, pady=(0, 6))
        row.columnconfigure(1, weight=1)
        row.columnconfigure(3, weight=1)
        tk.Label(row, text="原文", bg=PANEL, fg=MUTED, font=self.f_small).grid(
            row=0, column=0, sticky="w", padx=(0, 6))
        e1 = ttk.Entry(row, textvariable=self.var_gloss_src, font=self.f_small)
        e1.grid(row=0, column=1, sticky="ew", padx=(0, 14))
        tk.Label(row, text="译文", bg=PANEL, fg=MUTED, font=self.f_small).grid(
            row=0, column=2, sticky="w", padx=(0, 6))
        e2 = ttk.Entry(row, textvariable=self.var_gloss_dst, font=self.f_small)
        e2.grid(row=0, column=3, sticky="ew", padx=(0, 14))
        ttk.Button(row, text="添加术语", style="Primary.TButton",
                   command=self._do_gloss_add).grid(row=0, column=4)
        self.gloss_src_entry = e1
        e1.bind("<Return>", lambda e: e2.focus_set())
        e2.bind("<Return>", lambda e: self._do_gloss_add())

        tcard = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        tcard.pack(fill="both", expand=True, pady=(10, 0))
        thead = tk.Frame(tcard, bg=PANEL)
        thead.pack(fill="x", padx=10, pady=(8, 4))
        self.gloss_count = tk.Label(thead, text="共 0 条术语", bg=PANEL, fg=MUTED,
                                    font=self.f_small)
        self.gloss_count.pack(side="left")
        ttk.Button(thead, text="删除选中", style="Danger.TButton",
                   command=self._do_gloss_delete).pack(side="right")

        twrap = tk.Frame(tcard, bg=PANEL)
        twrap.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.gloss_tree = ttk.Treeview(twrap, columns=("src", "dst"), show="headings",
                                       selectmode="extended")
        self.gloss_tree.heading("src", text="原文", anchor="w")
        self.gloss_tree.heading("dst", text="译文（固定译法）", anchor="w")
        self.gloss_tree.column("src", width=520, stretch=True, anchor="w", minwidth=120)
        self.gloss_tree.column("dst", width=520, stretch=True, anchor="w", minwidth=120)
        vsb = ttk.Scrollbar(twrap, orient="vertical", command=self.gloss_tree.yview)
        self.gloss_tree.configure(yscrollcommand=vsb.set)
        self.gloss_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        twrap.rowconfigure(0, weight=1)
        twrap.columnconfigure(0, weight=1)
        self.gloss_tree.tag_configure("odd", background="#131a23")
        self.gloss_tree.tag_configure("even", background=PANEL)
        return tab

    # ---------- 标签页 5：提示词 ----------
    def _build_tab_prompt(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text="翻译提示词")
        inner = tk.Frame(tab, bg=BG)
        inner.pack(fill="both", expand=True, padx=12, pady=12)

        card = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="both", expand=True)
        self._section_title(card, "发给本地大模型的 system 提示词（可修改并保存）", pady=(10, 2))
        hint = tk.Label(
            card, bg=PANEL, fg=MUTED, font=self.f_small, anchor="w", justify="left",
            text="可用占位符：{{SRC_LABEL}} 源语言、{{TGT}} 目标语言、{{GLOSSARY}} 术语表、"
                 "{{CONTEXT}} 上下文。保存后立即生效；不会自动清空译文缓存（旧缓存仍会命中，"
                 "如需重译请到「运行日志」页手动清空当前游戏缓存）。")
        hint.pack(fill="x", padx=12, pady=(0, 8))
        self._autowrap(hint, card, margin=32)

        ed = tk.Frame(card, bg=PANEL)
        ed.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        self.prompt_text = tk.Text(
            ed, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat",
            highlightthickness=1, highlightbackground=BORDER, highlightcolor=ACCENT,
            font=self.f_mono, wrap="word", padx=10, pady=8,
            selectbackground="#24406b", selectforeground="#ffffff", undo=True)
        vsb = ttk.Scrollbar(ed, orient="vertical", command=self.prompt_text.yview)
        self.prompt_text.configure(yscrollcommand=vsb.set)
        self.prompt_text.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        ed.rowconfigure(0, weight=1)
        ed.columnconfigure(0, weight=1)

        row = tk.Frame(card, bg=PANEL)
        row.pack(fill="x", padx=12, pady=(0, 10))
        ttk.Button(row, text="保存提示词", style="Primary.TButton",
                   command=self._do_prompt_save).pack(side="left")
        ttk.Button(row, text="恢复默认提示词",
                   command=self._do_prompt_reset).pack(side="left", padx=(8, 0))
        tk.Label(row, textvariable=self.var_prompt_msg, bg=PANEL, fg=MUTED,
                 font=self.f_small).pack(side="left", padx=(12, 0))
        return tab

    # ---------- 标签页 6：运行日志 ----------
    def _build_tab_logs(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text="运行日志")
        inner = tk.Frame(tab, bg=BG)
        inner.pack(fill="both", expand=True, padx=12, pady=12)

        top = tk.Frame(inner, bg=BG)
        top.pack(fill="x", pady=(0, 8))
        self.cache_label = tk.Label(top, text="缓存条目: 0", bg=BG, fg=MUTED, font=self.f_small)
        self.cache_label.pack(side="left")
        ttk.Button(top, text="清空译文缓存", command=self._do_clear_cache).pack(side="right")

        card = tk.Frame(inner, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="both", expand=True)
        self.log_text = tk.Text(card, bg="#0c1218", fg=TEXT, insertbackground=TEXT,
                                relief="flat", highlightthickness=0, font=self.f_small,
                                wrap="word", padx=10, pady=8, state="disabled")
        vsb = ttk.Scrollbar(card, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=vsb.set)
        self.log_text.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)
        vsb.pack(side="right", fill="y", padx=(0, 6), pady=6)
        self.log_text.tag_configure("time", foreground="#64778b")
        self.log_text.tag_configure("info", foreground="#b9c9d9")
        self.log_text.tag_configure("warn", foreground=ORANGE)
        self.log_text.tag_configure("error", foreground="#ef7a73")
        return tab

    # ================= 配置读写 =================
    def _load_cfg_to_vars(self, cfg):
        provider = str(cfg.get("provider", "lmstudio")).strip().lower()
        self.var_provider.set(PROVIDER_LABELS[PROVIDER_VALUES.index(provider)
                                              if provider in PROVIDER_VALUES else 0])
        self.var_http_proxy.set(cfg.get("http_proxy", "") or "")
        self.var_lm_url.set(cfg.get("lmstudio_url", ""))
        self.var_model.set(cfg.get("model", ""))
        self.var_src_lang.set(cfg.get("source_lang", "ja"))
        self.var_tgt_lang.set(cfg.get("target_lang", "zh-CN"))
        self.var_temp.set(str(cfg.get("temperature", 0.2)))
        self.var_conc.set(str(cfg.get("concurrency", 2)))
        self.var_mock.set(bool(cfg.get("mock")))
        self.var_game_path.set(cfg.get("game_path", ""))
        self.var_engine_label.set(ENGINE_LABELS[0] if cfg.get("engine", "renpy") == "renpy"
                                  else ENGINE_LABELS[1])
        self.var_font_path.set(cfg.get("font_path", ""))
        self.var_font_size.set(str(cfg.get("font_size", 28)))
        self.var_font_offset.set(str(cfg.get("font_size_offset", 0)))
        self.var_choice_size.set(str(cfg.get("choice_font_size", 28)))
        self.var_outline_size.set(str(cfg.get("outline_size", 2)))
        self.var_outline_color.set(_outline_color_label(cfg.get("outline_color", "dark")))
        self.var_force_lang.set(cfg.get("force_language", True) is not False)
        self.var_wrap_ui.set(cfg.get("wrap_ui_strings", True) is not False)
        self.var_lang_toggle.set(cfg.get("lang_toggle", True) is not False)
        self.var_translate_names.set(bool(cfg.get("translate_names", False)))
        self.var_toggle_key.set(cfg.get("lang_toggle_key", "F8"))
        self._refresh_key_preview()

    @staticmethod
    def _to_int(val, default, lo=None, hi=None):
        try:
            n = int(float(str(val).strip()))
        except Exception:
            n = default
        if lo is not None:
            n = max(lo, n)
        if hi is not None:
            n = min(hi, n)
        return n

    @staticmethod
    def _to_float(val, default):
        try:
            return float(str(val).strip())
        except Exception:
            return default

    def _engine_value(self):
        return "renpy" if self.var_engine_label.get() == ENGINE_LABELS[0] else "unity"

    def _provider_value(self):
        try:
            return PROVIDER_VALUES[PROVIDER_LABELS.index(self.var_provider.get())]
        except Exception:
            return "lmstudio"

    def _on_provider_change(self, _event=None):
        self._refresh_provider_ui()

    def _refresh_provider_ui(self):
        p = self._provider_value()
        if hasattr(self, "provider_hint"):
            try:
                self.provider_hint.config(text=PROVIDER_HINTS.get(p, ""))
            except Exception:
                pass
        state = "normal" if p == "lmstudio" else "disabled"
        for name in ("lm_url_entry", "lm_model_entry", "lm_temp_spin"):
            w = getattr(self, name, None)
            if w is not None:
                try:
                    w.config(state=state)
                except Exception:
                    pass

    def _sync_config(self):
        """把界面字段写回后端配置（Config.update 只接受已知字段，不会动术语表/提示词）。"""
        patch = {
            "provider": self._provider_value(),
            "http_proxy": self.var_http_proxy.get().strip(),
            "lmstudio_url": self.var_lm_url.get().strip(),
            "model": self.var_model.get().strip(),
            "source_lang": self.var_src_lang.get() or "ja",
            "target_lang": self.var_tgt_lang.get() or "zh-CN",
            "temperature": self._to_float(self.var_temp.get(), 0.2),
            "concurrency": self._to_int(self.var_conc.get(), 2, 1, 8),
            "mock": bool(self.var_mock.get()),
            "game_path": self.var_game_path.get().strip().strip('"'),
            "engine": self._engine_value(),
            "font_path": self.var_font_path.get().strip(),
            "font_size": self._to_int(self.var_font_size.get(), 28, 8, 72),
            "font_size_offset": self._to_int(self.var_font_offset.get(), 0, -30, 30),
            "choice_font_size": self._to_int(self.var_choice_size.get(), 28, 8, 72),
            "outline_size": self._to_int(self.var_outline_size.get(), 2, 0, 8),
            "outline_color": _outline_color_value(self.var_outline_color.get()),
            "force_language": bool(self.var_force_lang.get()),
            "wrap_ui_strings": bool(self.var_wrap_ui.get()),
            "translate_names": bool(self.var_translate_names.get()),
            "lang_toggle": bool(self.var_lang_toggle.get()),
            "lang_toggle_key": self.var_toggle_key.get().strip() or "F8",
        }
        return backend.config.update(patch)

    def _refresh_key_preview(self):
        try:
            key = normalize_toggle_key(self.var_toggle_key.get().strip() or "F8")
            self.key_preview.config(text="→ " + key)
        except Exception:
            pass

    # ================= 头部：目录选择 / 扫描引擎 =================
    def _browse_game(self):
        cur = self.var_game_path.get().strip()
        initial = cur if os.path.isdir(cur) else os.path.expanduser("~")
        path = filedialog.askdirectory(parent=self.root, title="选择游戏根目录", initialdir=initial)
        if path:
            self.var_game_path.set(os.path.normpath(path))

    def _do_scan(self):
        cfg = self._sync_config()
        path = cfg.get("game_path", "")
        if not path:
            messagebox.showwarning("提示", "请先填写或选择游戏根目录。", parent=self.root)
            return
        engine = cfg.get("engine", "renpy")
        self.var_scan_label.set("正在识别引擎…")
        self.header_scan_btn.config(state="disabled")

        def work():
            try:
                backend.use_game_cache(path)
                if engine == "renpy":
                    r = renpy_detect(path)
                else:
                    data_dirs = []
                    if os.path.isdir(path):
                        try:
                            data_dirs = [d for d in os.listdir(path) if d.endswith("_Data")]
                        except Exception:
                            data_dirs = []
                    ok = bool(data_dirs or os.path.isfile(os.path.join(path, "UnityPlayer.dll")))
                    r = {
                        "ok": ok, "engine": "unity", "data_dirs": data_dirs,
                        "error": "" if ok else "未发现 Unity 特征（*_Data 目录 / UnityPlayer.dll）"
                    }
            except Exception as exc:
                r = {"ok": False, "error": str(exc)}
            self._post_ui(lambda res=r: self._scan_done(res))

        threading.Thread(target=work, name="gui-scan", daemon=True).start()

    def _scan_done(self, r):
        self.header_scan_btn.config(state="normal")
        if r.get("ok"):
            if r.get("engine") == "unity":
                dirs = r.get("data_dirs") or []
                text = "识别成功：unity · Data 目录: %s" % (", ".join(dirs) or "未发现")
            else:
                text = "识别成功：renpy · .rpy %d 个 · .rpa %d 个" % (
                    r.get("rpy_count", 0), r.get("rpa_count", 0))
                if r.get("note"):
                    text += " · " + r["note"]
            backend.log("引擎识别: " + text)
        else:
            text = "识别失败: " + (r.get("error") or "未知原因")
            backend.log(text, "warn")
        self.var_scan_label.set(text)

    # ================= 翻译补丁流程 =================
    @staticmethod
    def _cell(text):
        return str(text or "").replace("\r", "").replace("\n", "\\n")

    @staticmethod
    def _row_label(it, allow_names):
        if it.get("kind") == "character":
            return (it.get("kind_label") or "角色名") if allow_names else "角色名(不翻译)"
        return it.get("kind_label") or it.get("kind") or "其他"

    @staticmethod
    def _is_untranslated(it):
        return not str(it.get("translation") or "").strip()

    def _row_should_pick(self, it):
        if it.get("kind") == "character" and not self.var_translate_names.get():
            return False
        if self.var_only_untranslated.get():
            return self._is_untranslated(it)
        return True

    def _apply_pick_rule(self):
        """按当前「未翻译」勾选状态重算每行勾选，并同步到表格与计数。"""
        if not self.items:
            self._refresh_count()
            return 0
        self.picked = [self._row_should_pick(it) for it in self.items]
        for i, val in enumerate(self.picked):
            iid = str(i)
            if self.tree.exists(iid):
                self.tree.set(iid, "pick", "☑" if val else "☐")
        self._refresh_count()
        return sum(1 for p in self.picked if p)

    def _on_untranslated_toggle(self):
        checked = bool(self.var_only_untranslated.get())
        if not self.items:
            self._refresh_count()
            return
        if self._edit_entry is not None:
            self._finish_edit(self._edit_entry)
        picked = self._apply_pick_rule()
        if checked:
            msg = "已勾选「未翻译」：自动选中 %d 条尚无译文的文本" % picked
        else:
            msg = "已取消「未翻译」：恢复全选（已选 %d 条）" % picked
        self.progress_meta.config(text=msg)
        backend.log(msg)

    def _on_names_toggle(self):
        allow = bool(self.var_translate_names.get())
        if not allow:
            for it in self.items:
                if it.get("kind") == "character":
                    it["translation"] = ""
        if self.items:
            self.render_table()

    def _refresh_count(self):
        if not self.items:
            self.count_label.config(text="尚未扫描 · 点击「扫描脚本中的文本」开始")
            return
        allow = bool(self.var_translate_names.get())
        counts = {}
        for it in self.items:
            label = self._row_label(it, allow)
            counts[label] = counts.get(label, 0) + 1
        parts = " / ".join("%s %d" % (k, v) for k, v in counts.items())
        picked = sum(1 for p in self.picked if p)
        self.count_label.config(text="共 %d 条（已选 %d） · %s" % (len(self.items), picked, parts))

    def render_table(self):
        tree = self.tree
        if self._edit_entry is not None:
            self._finish_edit(self._edit_entry)
        tree.delete(*tree.get_children())
        if self.var_only_untranslated.get():
            self.picked = [self._row_should_pick(it) for it in self.items]
        allow = bool(self.var_translate_names.get())
        for i, it in enumerate(self.items):
            skip = it.get("kind") == "character" and not allow
            if skip:
                self.picked[i] = False
            it["_skip"] = skip
            tag_list = ["odd" if i % 2 else "even"]
            if skip:
                tag_list.append("skip")
            tree.insert("", "end", iid=str(i), values=(
                "☑" if self.picked[i] else "☐",
                self._row_label(it, allow),
                "%s:%s" % (it.get("file", ""), it.get("line", "")),
                self._cell(it.get("text", "")),
                self._cell(it.get("translation", "")),
            ), tags=tuple(tag_list))
        self._refresh_count()

    def _update_rows(self, indices):
        allow = bool(self.var_translate_names.get())
        for idx in indices:
            iid = str(idx)
            if not self.tree.exists(iid):
                continue
            it = self.items[idx]
            self.tree.set(iid, "kind", self._row_label(it, allow))
            self.tree.set(iid, "dst", self._cell(it.get("translation", "")))

    def _set_all(self, value):
        if not self.items:
            return
        if self.var_only_untranslated.get():
            self.var_only_untranslated.set(False)
        allow = bool(self.var_translate_names.get())
        for i, it in enumerate(self.items):
            if it.get("kind") == "character" and not allow:
                continue
            self.picked[i] = value
            iid = str(i)
            if self.tree.exists(iid):
                self.tree.set(iid, "pick", "☑" if value else "☐")
        self._refresh_count()

    def _on_tree_click(self, event):
        if self.tree.identify_column(event.x) != "#1":
            return None
        row = self.tree.identify_row(event.y)
        if not row:
            return "break"
        idx = int(row)
        it = self.items[idx]
        if it.get("kind") == "character" and not self.var_translate_names.get():
            return "break"
        if self.var_only_untranslated.get():
            # 手动改勾选后退出「未翻译」模式，避免勾选状态与实际选择不一致
            self.var_only_untranslated.set(False)
        self.picked[idx] = not self.picked[idx]
        self.tree.set(row, "pick", "☑" if self.picked[idx] else "☐")
        self._refresh_count()
        return "break"

    def _on_tree_dblclick(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return "break"
        col = self.tree.identify_column(event.x)
        if col == "#1":
            return "break"
        if col == "#5":
            self._begin_edit(row)
            return "break"
        return None

    def _on_tree_f2(self, event=None):
        row = self.tree.focus()
        if row:
            self._begin_edit(row)
        return "break"

    def _begin_edit(self, row):
        if not row or not row.isdigit():
            return
        idx = int(row)
        if idx < 0 or idx >= len(self.items):
            return
        if self._edit_entry is not None:
            self._finish_edit(self._edit_entry)
        bbox = self.tree.bbox(row, "#5")
        if not bbox:
            return
        x, y, w, h = bbox
        ent = tk.Entry(self.tree, bg="#12202e", fg=TEXT, insertbackground=TEXT,
                       relief="flat", highlightthickness=2, highlightbackground=ACCENT,
                       highlightcolor=ACCENT, font=self.f_small)
        ent._item_index = idx
        ent._done = False
        ent.place(x=x, y=y, width=w, height=h)
        ent.insert(0, self.items[idx].get("translation", ""))
        ent.focus_set()
        ent.select_range(0, "end")
        ent.icursor("end")

        def commit(_event=None):
            self._finish_edit(ent)
            return "break"

        def cancel(_event=None):
            self._finish_edit(ent, cancel=True)
            return "break"

        ent.bind("<Return>", commit)
        ent.bind("<KP_Enter>", commit)
        ent.bind("<Escape>", cancel)
        ent.bind("<FocusOut>", lambda e: self._finish_edit(ent))
        self._edit_entry = ent

    def _finish_edit(self, ent, cancel=False):
        if ent is None or getattr(ent, "_done", False):
            return
        ent._done = True
        idx = getattr(ent, "_item_index", None)
        value = "" if cancel else ent.get()
        try:
            ent.destroy()
        except Exception:
            pass
        if self._edit_entry is ent:
            self._edit_entry = None
        if idx is not None and not cancel and 0 <= idx < len(self.items):
            self.items[idx]["translation"] = value
            iid = str(idx)
            if self.tree.exists(iid):
                self.tree.set(iid, "dst", self._cell(value))
            if self.var_only_untranslated.get():
                self._apply_pick_rule()

    def _do_extract(self):
        cfg = self._sync_config()
        path = cfg.get("game_path", "")
        if not path:
            messagebox.showwarning("提示", "请先填写或选择游戏根目录。", parent=self.root)
            return
        if self.active_task:
            messagebox.showinfo("提示", "翻译进行中，请先等待完成或点击停止。", parent=self.root)
            return
        include_rpyc = bool(self.var_include_rpyc.get())
        self.extract_btn.config(state="disabled")
        self.progress_label.config(text="扫描脚本中…")
        self.progress_meta.config(text="正在解析 %s" % path)

        def work():
            try:
                backend.use_game_cache(path)
                items = renpy_extract_fn(path, include_rpyc=include_rpyc)
                backend.migrate_legacy_cache([it.get("text", "") for it in items])
                lang = self.var_tl_lang.get().strip() or "schinese"
                existing = renpy_existing_fn(path, lang)
                err = None
            except Exception as exc:
                items = None
                existing = {}
                err = str(exc)
            self._post_ui(lambda res=items, e=err, ex=existing: self._extract_done(res, e, ex))

        threading.Thread(target=work, name="gui-extract", daemon=True).start()

    def _extract_done(self, items, err, existing=None):
        self.extract_btn.config(state="normal")
        if err is not None:
            self.progress_label.config(text="扫描失败")
            self.progress_meta.config(text="扫描出错：%s" % err)
            backend.log("扫描脚本失败: %s" % err, "error")
            messagebox.showerror("扫描失败", err, parent=self.root)
            return
        existing = existing or {}
        # 已写进补丁/通知映射的译文直接回显，避免重扫后表格一片空白、再次写入时丢译文
        self.items = [dict(it, translation=(it.get("translation", "")
                                            or existing.get(it.get("text", ""), "") or ""))
                      for it in items]
        filled = sum(1 for it in self.items if it.get("translation"))
        self.picked = [self._row_should_pick(it) for it in self.items]
        self.render_table()
        self.progress_label.config(text="已扫描")
        if filled:
            self.progress_meta.config(text="共提取 %d 条文本，其中 %d 条已有译文" % (len(self.items), filled))
        else:
            self.progress_meta.config(text="共提取 %d 条文本，等待翻译" % len(self.items))
        backend.log("扫描完成: 共提取 %d 条文本，%d 条已有译文" % (len(self.items), filled))

    def _set_translating(self, on):
        self.translate_btn.config(state="disabled" if on else "normal",
                                  text="翻译中…" if on else "批量翻译选中文本")
        self.stop_btn.config(state="normal" if on else "disabled")
        self.apply_btn.config(state="disabled" if on else "normal")
        self.extract_btn.config(state="disabled" if on else "normal")

    def _show_progress(self, p):
        self._last_progress = dict(p) if p else None
        if not p:
            return
        percent = float(p.get("percent") or 0)
        self.progress_var.set(percent)
        self.progress_pct.config(text="%g%%" % percent)
        status = p.get("status")
        self.progress_label.config(text=PROGRESS_LABEL.get(status, str(status or "翻译进度")))
        meta = "已处理 %s / %s 条 · 缓存 %s · 失败 %s" % (
            p.get("done", 0), p.get("total", 0), p.get("cached", 0), p.get("failed", 0))
        if p.get("elapsed"):
            meta += " · 用时 %ss" % p["elapsed"]
        self.progress_meta.config(text=meta)

    def _do_translate(self):
        if self.active_task:
            return
        allow = bool(self.var_translate_names.get())
        if not self.items:
            messagebox.showinfo("提示", "请先点击「扫描脚本中的文本」。", parent=self.root)
            return
        picked_idx = [
            i for i in range(len(self.items))
            if self.picked[i] and (allow or self.items[i].get("kind") != "character")
        ]
        if not picked_idx:
            messagebox.showinfo("提示", "没有可翻译的选中文本（角色名当前设为不翻译）。",
                                parent=self.root)
            return
        self._sync_config()
        payload = [{"text": self.items[i].get("text", ""), "kind": self.items[i].get("kind", "")}
                   for i in picked_idx]
        try:
            backend.use_game_cache(self.var_game_path.get().strip().strip('"'))
            res = backend.translator.start_batch(payload)
        except Exception as exc:
            messagebox.showerror("启动翻译失败", str(exc), parent=self.root)
            return
        self.active_task = res["task_id"]
        self.active_indices = picked_idx
        self._show_progress({"status": "running", "percent": 0, "done": 0,
                             "total": len(picked_idx), "cached": 0, "failed": 0,
                             "elapsed": 0})
        self._set_translating(True)
        self._update_header_status()

    def _do_stop(self):
        if not self.active_task:
            return
        self.stop_btn.config(state="disabled")
        self.progress_label.config(text="正在停止…")
        try:
            backend.translator.stop_batch(self.active_task)
        except Exception as exc:
            backend.log("停止翻译失败: %s" % exc, "error")

    def _finish_batch(self, progress):
        self._last_progress = dict(progress) if progress else None
        self.active_task = None
        self.active_indices = []
        self._set_translating(False)
        self._update_header_status()

    def _poll_batch(self):
        if not self.active_task:
            return
        task_id = self.active_task
        try:
            p = backend.translator.batch_progress(task_id)
        except Exception as exc:
            p = {"status": "error", "ok": False, "error": str(exc),
                 "percent": 0, "done": 0, "total": 0}
        self._show_progress(p)
        if p.get("status") in ("finished", "stopped", "error", "unknown"):
            indices = list(self.active_indices)
            try:
                r = backend.translator.batch_result(task_id)
                results = r.get("results") or []
            except Exception:
                results = []
            for idx, res in zip(indices, results):
                if isinstance(res, dict) and res.get("text"):
                    self.items[idx]["translation"] = res["text"]
            self._update_rows(indices)
            if self.var_only_untranslated.get():
                # 翻译完成后仍停留在「未翻译」模式：已译的取消勾选，失败/未译的保持勾选
                self._apply_pick_rule()
            self._finish_batch(p)

    def _do_apply(self):
        if self.active_task:
            return
        cfg = self._sync_config()
        path = cfg.get("game_path", "")
        if not path:
            messagebox.showwarning("提示", "请先填写或选择游戏根目录。", parent=self.root)
            return
        allow_names = bool(cfg.get("translate_names", False))
        items = [
            dict(it) for it in self.items
            if it.get("translation") or (it.get("kind") == "character" and it.get("needs_wrap"))
        ]
        if not any(it.get("translation") for it in items):
            messagebox.showinfo("提示", "还没有译文，请先翻译。", parent=self.root)
            return
        lang = self.var_tl_lang.get().strip() or "schinese"
        self.apply_btn.config(state="disabled")
        self.progress_label.config(text="写入补丁中…")
        self.progress_meta.config(text="正在生成 Ren'Py 译文补丁与字体映射")

        def work():
            try:
                r = renpy_apply_fn(
                    path, items, lang,
                    font_path=cfg.get("font_path"),
                    font_size=cfg.get("font_size", 28),
                    font_size_offset=cfg.get("font_size_offset", 0),
                    choice_font_size=cfg.get("choice_font_size", 28),
                    outline_size=cfg.get("outline_size", 2),
                    outline_color=cfg.get("outline_color", "dark"),
                    force_language=cfg.get("force_language", True),
                    wrap_ui_strings=cfg.get("wrap_ui_strings", True),
                    lang_toggle=cfg.get("lang_toggle", True),
                    lang_toggle_key=cfg.get("lang_toggle_key", "F8"),
                    translate_names=allow_names,
                )
                err = None
            except Exception as exc:
                r = None
                err = str(exc)
            self._post_ui(lambda res=r, e=err: self._apply_done(res, e, cfg, lang))

        threading.Thread(target=work, name="gui-apply", daemon=True).start()

    def _apply_done(self, r, err, cfg, lang):
        self.apply_btn.config(state="normal")
        if err is not None:
            self.progress_label.config(text="写入失败")
            self.progress_meta.config(text="写入出错：%s" % err)
            backend.log("写入补丁失败: %s" % err, "error")
            messagebox.showerror("写入失败", err, parent=self.root)
            return
        wrap = r.get("wrapped", {})
        if wrap.get("count"):
            backend.log("已为 %d 处界面文本加 _() 包裹: %s" %
                        (wrap["count"], ", ".join(wrap.get("files", []))))
        backend.log("已生成 Ren'Py 译文补丁: %s%s%s%s" % (
            ", ".join(r.get("files", [])),
            " · 游戏内按 %s 切换语言" % cfg.get("lang_toggle_key") if cfg.get("lang_toggle") else "",
            " · 角色名不翻译（跳过 %d 条，保留 _()）" % r.get("names_skipped", 0)
            if not cfg.get("translate_names") and r.get("names_skipped") else "",
            " · 通知提示 %d 条（运行时）" % r.get("notify_count", 0)
            if r.get("notify_count") else ""))
        if cfg.get("translate_names"):
            names_msg = "照常翻译"
        else:
            names_msg = "不翻译（跳过 %s 条，保留 _() 包裹）" % r.get("names_skipped", 0)
        self.progress_label.config(text="补丁已写入")
        self.progress_meta.config(text="补丁共 %s 条译文（本次新增 %s、更新 %s）" % (
            r.get("count", 0), r.get("added", 0), r.get("updated", 0)))
        self._update_cache_info(force=True)
        msg = (
            "补丁共 %s 条译文（本次新增 %s、更新 %s；已保留未改动的旧译文；跳过 %s 条控制符校验失败；其中通知/提示 %s 条走运行时翻译）。\n"
            "对白字号：%s（偏移 %s）· 对话选择框字号：%s · 文字描边：%s（%s）· 角色名：保留游戏原始字号未改动\n"
            "切换语言：%s\n角色名翻译：%s\n"
            "界面文本包裹：%s 处（原脚本已备份）\n文件：\n%s"
        ) % (
            r.get("count", 0), r.get("added", 0), r.get("updated", 0),
            r.get("skipped", 0) + r.get("notify_skipped", 0),
            r.get("notify_count", 0),
            cfg.get("font_size"), cfg.get("font_size_offset"), cfg.get("choice_font_size"),
            ("%dpx" % int(cfg.get("outline_size", 2) or 0)) if int(cfg.get("outline_size", 2) or 0) > 0 else "关闭",
            ("深色（黑边）" if str(cfg.get("outline_color", "dark")).strip().lower()
             not in ("light", "white", "浅色", "白色", "白", "白边") else "浅色（白边）"),
            "按 %s 切换中文/原语言" % cfg.get("lang_toggle_key") if cfg.get("lang_toggle") else "未开启",
            names_msg,
            wrap.get("count", 0), "\n".join(r.get("files", [])),
        )
        messagebox.showinfo("写入完成", msg, parent=self.root)

    # ================= 设置动作 =================
    def _do_save_config(self):
        try:
            self._sync_config()
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc), parent=self.root)
            return
        self.var_cfg_msg.set("配置已保存 · %s" % time.strftime("%H:%M:%S"))
        self.var_lm_result.set("配置已保存。")
        backend.log("配置已保存")

    def _do_test_connection(self):
        try:
            self._sync_config()
        except Exception:
            pass
        self.var_lm_result.set("正在测试翻译接口连接…")

        def work():
            try:
                r = backend.translator.client.models()
            except Exception as exc:
                r = {"ok": False, "error": str(exc)}
            self._post_ui(lambda res=r: self._test_done(res))

        threading.Thread(target=work, name="gui-test", daemon=True).start()

    def _test_done(self, r):
        if r.get("mock"):
            text = "模拟模式：不请求任何接口（当前译文为「【模拟译文】+原文」）。"
        elif r.get("ok"):
            models = [m for m in (r.get("models") or []) if m]
            text = "连接成功 · " + (", ".join(models) if models
                                   else "未列出（LM Studio 通常接受任意模型名）")
            if r.get("sample") is not None:
                text += " · 测试 Hello → %s" % r.get("sample")
        else:
            text = "连接失败: " + (r.get("error") or "未知错误")
        self.var_lm_result.set(text)
        backend.log("连接测试: " + text, "info" if (r.get("ok") or r.get("mock")) else "warn")

    # ================= 术语表 =================
    def _refresh_glossary(self):
        if not hasattr(self, "gloss_tree"):
            return
        items = backend.config.get().get("glossary", []) or []
        tree = self.gloss_tree
        tree.delete(*tree.get_children())
        for i, g in enumerate(items):
            tree.insert("", "end", iid=str(i), values=(g.get("src", ""), g.get("dst", "")),
                        tags=("odd" if i % 2 else "even",))
        self.gloss_count.config(text="共 %d 条术语" % len(items))

    def _do_gloss_add(self):
        src = self.var_gloss_src.get().strip()
        dst = self.var_gloss_dst.get().strip()
        if not src or not dst:
            messagebox.showinfo("提示", "请填写原文和译文。", parent=self.root)
            return
        items = list(backend.config.get().get("glossary", []) or [])
        items.append({"id": str(int(time.time() * 1000)), "src": src, "dst": dst})
        backend.config.update({"glossary": items})
        backend.log("已添加术语: %s => %s" % (src, dst))
        self.var_gloss_src.set("")
        self.var_gloss_dst.set("")
        self._refresh_glossary()
        self.gloss_src_entry.focus_set()

    def _do_gloss_delete(self):
        sel = self.gloss_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选中要删除的术语。", parent=self.root)
            return
        items = list(backend.config.get().get("glossary", []) or [])
        drop = {int(i) for i in sel if i.isdigit()}
        kept = [g for i, g in enumerate(items) if i not in drop]
        backend.config.update({"glossary": kept})
        backend.log("已删除 %d 条术语" % (len(items) - len(kept)))
        self._refresh_glossary()

    # ================= 提示词 =================
    def _load_prompt(self):
        tpl = backend.config.get().get("prompt_template") or DEFAULT_PROMPT_TEMPLATE
        self.prompt_text.delete("1.0", "end")
        self.prompt_text.insert("1.0", tpl)
        self.var_prompt_msg.set("")

    def _do_prompt_save(self):
        template = self.prompt_text.get("1.0", "end-1c")
        if not template.strip():
            messagebox.showwarning("提示", "提示词不能为空。", parent=self.root)
            return
        old = backend.config.get().get("prompt_template", "")
        backend.config.update({"prompt_template": template})
        if template != old:
            # 缓存永不自动删除：只提示，由用户自己决定何时手动清空
            backend.log("提示词已修改（缓存未自动清空，旧缓存仍会命中；如需重译请手动清空）")
            self.var_prompt_msg.set("已保存；缓存不会被自动清空，旧缓存仍会命中，如需重译请手动清空当前游戏缓存。")
        else:
            self.var_prompt_msg.set("已保存（内容未变化）。")
        self._update_cache_info(force=True)

    def _do_prompt_reset(self):
        if not messagebox.askyesno("恢复默认提示词", "确定恢复为默认提示词？当前编辑的内容会被覆盖。",
                                   parent=self.root):
            return
        backend.config.update({"prompt_template": DEFAULT_PROMPT_TEMPLATE})
        backend.log("提示词已恢复默认（缓存未自动清空，旧缓存仍会命中；如需重译请手动清空）")
        self._load_prompt()
        self.var_prompt_msg.set("已恢复默认提示词；缓存不会被自动清空，旧缓存仍会命中，如需重译请手动清空当前游戏缓存。")
        self._update_cache_info(force=True)

    # ================= 日志 / 缓存 =================
    def _refresh_logs(self, force=False):
        seq = backend.log_seq
        if not force and seq == self._logs_seq:
            return
        self._logs_seq = seq
        entries = list(reversed(list(backend.logs)))  # 旧 -> 新
        txt = self.log_text
        txt.configure(state="normal")
        txt.delete("1.0", "end")
        for e in entries:
            level = e.get("level", "info")
            txt.insert("end", e.get("time", "") + "  ", ("time",))
            txt.insert("end", e.get("message", "") + "\n",
                       (level if level in ("warn", "error") else "info",))
        txt.configure(state="disabled")
        txt.see("end")

    def _update_cache_info(self, force=False):
        try:
            st = backend.store.stats()
            total = st.get("total", 0)
            name = st.get("name", "") or ""
        except Exception:
            total = self._cache_total
            name = getattr(self, "_cache_name", "")
        self._cache_total = total
        self._cache_name = name
        try:
            self.cache_label.config(text="缓存条目: %d（当前游戏: %s）" % (total, name or "默认"))
        except Exception:
            pass

    def _do_clear_cache(self):
        cur = getattr(backend.store, "name", "") or "默认"
        if not messagebox.askyesno("清空译文缓存",
                                   "确定清空当前游戏「%s」的译文缓存？其它游戏的缓存不受影响；之后翻译会重新请求模型。" % cur,
                                   parent=self.root):
            return
        backend.store.clear()
        backend.log("已清空当前游戏缓存「%s」" % cur, "warn")
        self._update_cache_info(force=True)

    # ================= 页眉状态 / Unity =================
    def _update_header_status(self):
        if self.active_task and self._last_progress:
            p = self._last_progress
            text = "翻译中 %s/%s · 缓存 %s 条" % (
                p.get("done", 0), p.get("total", 0), self._cache_total)
            dot = ACCENT
        else:
            text = "就绪 · 缓存 %s 条（%s）" % (self._cache_total, self._cache_name or "默认")
            dot = GREEN
        self.dot_label.config(fg=dot)
        self.status_label.config(text=text)

    def _start_bridge(self):
        port = backend.PORT
        try:
            from http.server import ThreadingHTTPServer
            httpd = ThreadingHTTPServer(("127.0.0.1", port), backend.Handler)
        except Exception as exc:
            self.bridge_ok = False
            self.bridge_error = str(exc)
            backend.log("本地 HTTP 桥接未启动（端口 %d 被占用或被拦截: %s）。"
                        "Unity 实时桥接不可用；Ren'Py 功能不受影响。" % (port, exc), "warn")
            self._refresh_bridge_status()
            return
        self.httpd = httpd
        self.bridge_ok = True
        threading.Thread(target=httpd.serve_forever, name="mtool-http", daemon=True).start()
        backend.log("本地 HTTP 桥接已启动: http://127.0.0.1:%d（Unity 插件 / 旧版网页控制台可用）" % port)
        self._refresh_bridge_status()

    def _refresh_bridge_status(self):
        port = backend.PORT
        if self.bridge_ok:
            self.bridge_label.config(
                text="本地桥接 127.0.0.1:%d 运行中 · Unity 可用" % port, fg=GREEN)
            self.bridge_status_label.config(
                text="HTTP 桥接运行中：http://127.0.0.1:%d" % port, fg=GREEN)
        else:
            self.bridge_label.config(
                text="桥接端口 %d 被占用（只影响 Unity 实时桥接）" % port, fg=ORANGE)
            self.bridge_status_label.config(
                text="HTTP 桥接未启动：端口 %d 被占用（可能旧版服务仍在运行）" % port, fg=ORANGE)

    def _refresh_unity(self, force=False):
        with backend.translator.jobs_lock:
            raw = list(backend.translator.jobs.items())[-80:]
            jobs = [{"key": k, **dict(v)} for k, v in raw]
        sig = tuple((j.get("key"), j.get("status"), j.get("source", ""),
                     j.get("text") or j.get("error") or "") for j in jobs)
        if not force and sig == self._unity_sig:
            return
        self._unity_sig = sig
        tree = self.unity_tree
        tree.delete(*tree.get_children())
        for i, j in enumerate(jobs):
            status = j.get("status", "")
            result = j.get("text") if status == "done" else (j.get("error") or "")
            tags = ["odd" if i % 2 else "even"]
            if status == "error":
                tags.append("err")
            elif status == "done":
                tags.append("ok")
            tree.insert("", "end", iid=str(i), tags=tuple(tags), values=(
                STATUS_LABEL.get(status, status),
                self._cell(j.get("source", "")),
                self._cell(result or ("—" if status == "queued" else "")),
            ))
        pending = sum(1 for j in jobs if j.get("status") == "queued")
        self.unity_count_label.config(text="任务 %d 条 · 排队 %d 条" % (len(jobs), pending))

    def _do_manual_translate(self):
        text = self.var_manual_text.get().strip()
        if not text:
            return
        try:
            self._sync_config()
            backend.use_game_cache(self.var_game_path.get().strip().strip('"'))
            res = backend.translator.submit(text)
        except Exception as exc:
            messagebox.showerror("提交失败", str(exc), parent=self.root)
            return
        if res.get("status") == "done":
            self.var_unity_msg.set("译文: " + (res.get("text") or ""))
        else:
            self.var_unity_msg.set("已排队（key=%s），完成后在上方列表查看。" % res.get("key", ""))
        self.var_manual_text.set("")
        self._refresh_unity(force=True)

    # ================= 定时刷新 =================
    def _on_tab_changed(self, _event=None):
        try:
            idx = self.notebook.index(self.notebook.select())
        except Exception:
            return
        if idx == self.logs_tab_index:
            self._refresh_logs(force=True)
        elif idx == self.unity_tab_index:
            self._refresh_unity(force=True)

    def _tick(self):
        if self._closed:
            return
        self._tick_n += 1
        try:
            self._drain_ui_queue()
            if self.active_task:
                self._poll_batch()
            if self._tick_n % 4 == 0:  # ~1s
                self._update_cache_info()
                self._update_header_status()
            try:
                idx = self.notebook.index(self.notebook.select())
            except Exception:
                idx = -1
            if idx == self.logs_tab_index and backend.log_seq != self._logs_seq:
                self._refresh_logs()
            if idx == self.unity_tab_index:
                self._refresh_unity()
            elif self.active_task and self._tick_n % 4 == 0:
                # 翻译中即使不在 Unity 页，也把本地单句队列结果记进状态
                self._update_header_status()
        except Exception as exc:  # 防止一次异常把定时刷新打死
            backend.log("GUI 刷新异常: %s" % exc, "error")
        finally:
            if not self._closed:
                self.root.after(250, self._tick)

    def on_close(self):
        if self.active_task:
            if not messagebox.askyesno("退出", "翻译仍在进行中，确定停止并退出？", parent=self.root):
                return
            try:
                backend.translator.stop_batch(self.active_task)
            except Exception:
                pass
        self._closed = True
        try:
            if getattr(self, "_drop_cleanup", None):
                self._drop_cleanup()
        except Exception:
            pass
        if self.httpd is not None:
            try:
                threading.Thread(target=self.httpd.shutdown, daemon=True).start()
            except Exception:
                pass
        self.root.destroy()


def _acquire_single_instance():
    """用 Windows 命名互斥体保证只开一个 GUI；已有实例时返回 False。"""
    global _singleton_handle
    if os.environ.get("MTOOLLOCAL_ALLOW_MULTI") == "1":
        return True  # 仅用于测试/并行运行多个实例
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = k32.CreateMutexW(None, False, SINGLETON_MUTEX)
        err = ctypes.get_last_error()
        if not handle:
            return True  # 拿不到互斥体时不拦用户，照常启动
        if err == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return False
        _singleton_handle = handle  # 进程存活期间一直持有
        return True
    except Exception:
        return True


def _focus_existing_window():
    """把已经在运行的 MToolLocal 窗口恢复到前台。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        hwnd = u32.FindWindowW(None, WINDOW_TITLE)
        if not hwnd:
            return False
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, 9)   # SW_RESTORE
        else:
            u32.ShowWindow(hwnd, 5)   # SW_SHOW
        u32.BringWindowToTop(hwnd)
        u32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _apply_window_icon(root):
    """窗口/任务栏图标（icon.ico 在源码目录或 PyInstaller 的 _MEIPASS 里）。"""
    for base in (getattr(sys, "_MEIPASS", None), os.path.dirname(os.path.abspath(__file__))):
        if not base:
            continue
        path = os.path.join(base, "icon.ico")
        if os.path.isfile(path):
            try:
                root.iconbitmap(default=path)
                return
            except Exception:
                pass


def main():
    enable_dpi_awareness()
    if not _acquire_single_instance():
        # 已有窗口在前台就直接切过去；窗口还没建好时给个提示
        if not _focus_existing_window():
            tmp = tk.Tk()
            tmp.withdraw()
            try:
                tmp.attributes("-topmost", True)
            except Exception:
                pass
            messagebox.showinfo(
                "MToolLocal", "MToolLocal 已在运行，请切换到已打开的窗口。", parent=tmp)
            tmp.destroy()
        return
    root = tk.Tk()
    _apply_window_icon(root)
    try:
        dpi = root.winfo_fpixels("1i")
        if dpi and abs(dpi - 96.0) > 6:
            root.tk.call("tk", "scaling", dpi / 72.0)
    except Exception:
        pass
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    try:
        root.state("zoomed")  # Windows：窗口最大化，表格能显示更多原文/译文
    except Exception:
        pass
    root.mainloop()


if __name__ == "__main__":
    main()
