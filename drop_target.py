#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Windows 原生文件拖放支持（纯 ctypes，零第三方依赖）。

把资源管理器里的文件/文件夹拖进 Tk 主窗口时，Windows 会向窗口发送
WM_DROPFILES 消息。这里通过子类化窗口过程（SubclassWindow）拦截该消息，
取出拖入的路径，再交给调用方处理。

设计要点（踩坑记录）：
- 不依赖 tkinterdnd2 / windnd，打包 EXE 无需额外文件；
- 窗口过程回调运行在 Tk 消息泵内部，此时 GIL 状态特殊——回调里**绝不能**
  调用任何 tkinter API（含 root.after），否则触发 PyEval_RestoreThread 崩溃。
  因此回调只做纯 Python：把路径放进 queue，由主线程定时轮询取出；
- 回调对象必须长期持有引用，否则被 GC 后 Windows 仍持有野指针导致崩溃；
- 任何异常都被吞掉并回退到原窗口过程，绝不让拖放把 GUI 弄崩；
- 非 Windows 平台返回空操作，不影响其它系统运行。
"""
import os
import queue
import sys


DROP_HINT_DEFAULT = "提示：可直接把游戏文件夹（或 game 目录 / 游戏 exe）拖入本窗口"


def detect_engine(root):
    """粗判游戏根目录的引擎类型，返回 'renpy' / 'unity' / None。"""
    if not root or not os.path.isdir(root):
        return None
    game_dir = os.path.join(root, "game")
    if os.path.isdir(game_dir):
        try:
            if any(n.lower().endswith((".rpy", ".rpyc")) for n in os.listdir(game_dir)):
                return "renpy"
        except OSError:
            pass
    try:
        names = os.listdir(root)
        if any(n.endswith("_Data") for n in names) or "UnityPlayer.dll" in names:
            return "unity"
    except OSError:
        pass
    return None


def resolve_dropped_game(paths):
    """从拖入的路径列表里找出游戏根目录，返回 (目录, 引擎类型) 或 (None, None)。

    兼容三种拖法：
      1. 直接拖游戏根目录（含 game/ 或 *_Data/）；
      2. 拖 game 子目录本身（自动回退到它的上一级）；
      3. 拖游戏 exe（取它所在的目录）。
    """
    for raw in paths:
        try:
            p = os.path.normpath(str(raw).strip().strip('"'))
        except Exception:
            continue
        if not p:
            continue
        if os.path.isfile(p):
            p = os.path.dirname(p)
        if not os.path.isdir(p):
            continue
        base = os.path.basename(p.rstrip("\\/"))
        if base.lower() == "game":
            parent = os.path.dirname(p)
            # 只有父目录确实具备游戏特征时才回退，避免把恰好叫 "Game"
            # 的游戏根目录误判成 Ren'Py 的 game 子目录
            if parent and os.path.isdir(parent) and detect_engine(parent) is not None:
                p = parent
        return p, detect_engine(p)
    return None, None


def install_drop_target(root, on_paths, poll_ms=150):
    """让 Tk 主窗口接受拖入的文件/文件夹。on_paths(list[str]) 在 Tk 主线程调用。

    返回 cleanup 函数；在非 Windows 或任何初始化失败时返回空操作函数。
    """
    noop = lambda: None
    if sys.platform != "win32":
        return noop
    try:
        import ctypes
        from ctypes import wintypes

        WM_DROPFILES = 0x0233
        GWLP_WNDPROC = -4
        is64 = ctypes.sizeof(ctypes.c_void_p) == 8
        LRESULT = ctypes.c_ssize_t if is64 else ctypes.c_long
        WPARAM = ctypes.c_size_t if is64 else ctypes.c_uint
        LPARAM = ctypes.c_ssize_t if is64 else ctypes.c_long
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)

        user32.CallWindowProcW.restype = LRESULT
        user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND,
                                           wintypes.UINT, WPARAM, LPARAM]
        shell32.DragQueryFileW.restype = wintypes.UINT
        shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT,
                                           wintypes.LPWSTR, wintypes.UINT]
        shell32.DragFinish.argtypes = [wintypes.HANDLE]
        shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]

        if is64:
            get_ptr = user32.GetWindowLongPtrW
            set_ptr = user32.SetWindowLongPtrW
        else:
            get_ptr = user32.GetWindowLongW
            set_ptr = user32.SetWindowLongW
        get_ptr.restype = ctypes.c_void_p
        get_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
        set_ptr.restype = ctypes.c_void_p
        set_ptr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]

        hwnd = wintypes.HWND(int(root.winfo_id()))
        old_proc = get_ptr(hwnd, GWLP_WNDPROC)
        inbox = queue.Queue()

        def wndproc(h, msg, wp, lp):
            # 注意：此处运行在 Tk 消息泵内部，禁止调用任何 tkinter API。
            try:
                if msg == WM_DROPFILES:
                    try:
                        hdrop = wintypes.HANDLE(wp)
                        count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                        paths = []
                        for i in range(count):
                            n = shell32.DragQueryFileW(hdrop, i, None, 0)
                            buf = ctypes.create_unicode_buffer(n + 1)
                            shell32.DragQueryFileW(hdrop, i, buf, n + 1)
                            paths.append(buf.value)
                        shell32.DragFinish(hdrop)
                        if paths:
                            inbox.put(paths)
                        return 0
                    except Exception:
                        try:
                            shell32.DragFinish(wintypes.HANDLE(wp))
                        except Exception:
                            pass
            except Exception:
                pass
            try:
                return user32.CallWindowProcW(ctypes.c_void_p(old_proc), h, msg, wp, lp)
            except Exception:
                return 0

        cb = WNDPROC(wndproc)
        # 关键：长期持有回调引用，防止被 GC 后窗口过程变成野指针。
        root._drop_wndproc_ref = cb
        set_ptr(hwnd, GWLP_WNDPROC, ctypes.cast(cb, ctypes.c_void_p))
        shell32.DragAcceptFiles(hwnd, True)

        state = {"stopped": False, "job": None}

        def pump():
            if state["stopped"]:
                return
            while True:
                try:
                    paths = inbox.get_nowait()
                except queue.Empty:
                    break
                try:
                    on_paths(paths)
                except Exception:
                    pass
            state["job"] = root.after(poll_ms, pump)

        state["job"] = root.after(poll_ms, pump)

        def cleanup():
            state["stopped"] = True
            try:
                if state["job"] is not None:
                    root.after_cancel(state["job"])
            except Exception:
                pass
            try:
                shell32.DragAcceptFiles(hwnd, False)
                set_ptr(hwnd, GWLP_WNDPROC, ctypes.c_void_p(old_proc))
            except Exception:
                pass
            try:
                del root._drop_wndproc_ref
            except Exception:
                pass

        return cleanup
    except Exception:
        return noop
