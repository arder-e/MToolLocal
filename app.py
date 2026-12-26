import json
import os
import re
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from core.config import DEFAULT_PROMPT_TEMPLATE, Config
from core.renpy_adapter import (apply_patch as renpy_apply, detect as renpy_detect,
                               existing_translations as renpy_existing, extract as renpy_extract)
from core.store import Store
from core.translator import Translator

if getattr(sys, "frozen", False):
    # PyInstaller 打包后的 EXE：资源在临时解压目录 _MEIPASS，数据放在 exe 同目录的 data/（不可写时退回 LOCALAPPDATA）
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RES_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    RES_DIR = BASE_DIR
WEB_DIR = os.path.join(RES_DIR, "web")


def _default_data_dir():
    env = os.environ.get("MTOOLLOCAL_DATA_DIR")
    if env:
        return env
    if getattr(sys, "frozen", False):
        cand = os.path.join(BASE_DIR, "data")
        try:
            os.makedirs(cand, exist_ok=True)
            probe = os.path.join(cand, ".write_test")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("1")
            os.remove(probe)
            return cand
        except Exception:
            local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
            return os.path.join(local, "MToolLocal", "data")
    return os.path.join(BASE_DIR, "data")


# 允许用环境变量指定数据目录（桌面 GUI 测试/多实例时可隔离配置与缓存）
DATA_DIR = _default_data_dir()
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
DB_PATH = os.path.join(DATA_DIR, "translations.db")
PORT = int(os.environ.get("MTOOLLOCAL_PORT", "8766"))

logs = deque(maxlen=300)
logs_lock = threading.RLock()
log_seq = 0  # 日志写入计数，GUI 用它判断是否需要刷新日志面板


def log(message, level="info"):
    global log_seq
    with logs_lock:
        log_seq += 1
        logs.appendleft({
            "time": time.strftime("%H:%M:%S"),
            "level": level,
            "message": str(message)
        })
    print("[%s] %s" % (level.upper(), message), flush=True)


config = Config(CONFIG_PATH)
store = Store(DB_PATH)
translator = Translator(config, store, log)
log("MToolLocal 后端已初始化")


# ---------- 译文缓存：按游戏名分文件保存 ----------
# 每个游戏一个独立的 SQLite 文件：data/cache/<游戏名>.db；
# 未指定游戏路径 / 路径无法取名时仍用 data/translations.db（旧版全局缓存，同时作为首次迁移来源）。
CACHE_DIR = os.path.join(DATA_DIR, "cache")
_INVALID_FS_CHARS = '<>:"/\\|?*'
_WIN_RESERVED = ({"CON", "PRN", "AUX", "NUL"}
                 | {"COM%d" % i for i in range(1, 10)}
                 | {"LPT%d" % i for i in range(1, 10)})


def game_cache_name(game_path):
    """由游戏根目录路径得到缓存名（默认取目录名，清洗成合法文件名）。取不到则返回空串。"""
    raw = str(game_path or "").strip().strip('"').strip("'").strip()
    if not raw:
        return ""
    p = os.path.normpath(raw)
    name = os.path.basename(p)
    # 用户选的是游戏根目录下的 game 子目录时，用上一级目录名（若 p 自己还有 game 子目录则不替换）
    if name.lower() == "game" and not os.path.isdir(os.path.join(p, "game")):
        parent_dir = os.path.dirname(p)
        parent = os.path.basename(parent_dir)
        if parent and parent_dir != os.path.dirname(parent_dir):
            name = parent
    name = "".join("_" if (c in _INVALID_FS_CHARS or ord(c) < 32) else c for c in name)
    name = name.strip(" .")
    if len(name) > 60:
        name = name[:60].rstrip(" .")
    if not name:
        return ""
    if name.upper() in _WIN_RESERVED:
        name += "_"
    return name


def cache_path_for(game_path):
    name = game_cache_name(game_path)
    if not name:
        return DB_PATH, ""
    return os.path.join(CACHE_DIR, name + ".db"), name


def use_game_cache(game_path):
    """按游戏名切换译文缓存文件；批量翻译进行中不切换（避免把译文写进别的游戏的库）。

    返回当前缓存对应的游戏名（默认库返回空串）。
    """
    target, name = cache_path_for(game_path)
    if translator.active_batch_summary() is not None:
        return store.name
    changed = store.switch(target, name)
    if changed:
        log("已切换译文缓存: %s（当前 %d 条）" % (
            os.path.basename(target), store.stats().get("total", 0)))
    return store.name


def migrate_legacy_cache(texts):
    """首次给某个游戏建独立缓存时，把旧版全局 translations.db 里与该游戏文本匹配的条目迁入。

    每个库只迁一次（meta.legacy_migrated），清空缓存后不会再次从旧库拉回。
    """
    if os.path.abspath(store.path) == os.path.abspath(DB_PATH):
        return 0
    if not os.path.isfile(DB_PATH):
        return 0
    try:
        if store.get_meta("legacy_migrated"):
            return 0
        cfg = config.get()
        glossary = cfg.get("glossary", [])
        keys = [store.make_key(t, cfg, glossary) for t in dict.fromkeys(texts) if t]
        added = store.import_keys(DB_PATH, keys)
        store.set_meta("legacy_migrated", "1")
    except Exception as exc:
        log("迁移旧版译文缓存失败: %s" % exc, "warn")
        return 0
    if added:
        log("已为「%s」建立独立缓存并迁入 %d 条旧版匹配译文" % (
            store.name or os.path.basename(store.path), added))
    return added


def clear_all_caches():
    """清空所有游戏的译文缓存（当前库 + cache 目录下其它游戏库 + 旧版全局库）。"""
    paths = {os.path.abspath(DB_PATH)}
    try:
        store.clear()
    except Exception:
        pass
    if os.path.isdir(CACHE_DIR):
        for fn in os.listdir(CACHE_DIR):
            if fn.lower().endswith(".db"):
                paths.add(os.path.abspath(os.path.join(CACHE_DIR, fn)))
    store.clear_all(paths)


use_game_cache(config.get().get("game_path", ""))


def read_json(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if not length:
        return {}
    raw = handler.rfile.read(length).decode("utf-8", "replace")
    return json.loads(raw)


class Handler(BaseHTTPRequestHandler):
    server_version = "MToolLocal/0.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, content_type="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def send_error_text(self, message, code=500):
        log(message, "error")
        self.send_json({"ok": False, "error": str(message)}, code)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def static_file(self, name):
        safe = os.path.basename(name)
        path = os.path.join(WEB_DIR, safe)
        if not os.path.isfile(path):
            self._send(404, b"Not found", "text/plain; charset=utf-8")
            return
        ext = os.path.splitext(path)[1].lower()
        mime = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8"
        }.get(ext, "application/octet-stream")
        with open(path, "rb") as f:
            self._send(200, f.read(), mime)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                return self.static_file("index.html")
            if path in ("/app.js", "/style.css"):
                return self.static_file(path.lstrip("/"))

            if path == "/api/status":
                return self.send_json({
                    "ok": True,
                    "config": config.get(),
                    "cache": store.stats(),
                    "pending": sum(1 for j in translator.jobs.values()
                                   if j.get("status") == "queued"),
                    "active_batch": translator.active_batch_summary(),
                    "logs": list(logs)[:80]
                })
            if path == "/api/logs":
                return self.send_json({"ok": True, "logs": list(logs)[:200]})
            if path == "/api/config":
                return self.send_json({"ok": True, "config": config.get()})
            if path == "/api/prompt":
                return self.send_json({
                    "ok": True,
                    "template": config.get().get("prompt_template") or "",
                    "default": DEFAULT_PROMPT_TEMPLATE
                })
            if path == "/api/renpy/translate/progress":
                task_id = query.get("task_id", [""])[0]
                return self.send_json(translator.batch_progress(task_id))
            if path == "/api/renpy/translate/result":
                task_id = query.get("task_id", [""])[0]
                return self.send_json(translator.batch_result(task_id))
            if path == "/api/cache/stats":
                return self.send_json({"ok": True, "stats": store.stats()})
            if path == "/api/unity/result":
                key = query.get("key", [""])[0]
                return self.send_json({"ok": True, **translator.result(key)})
            if path == "/api/unity/pending":
                return self.send_json({
                    "ok": True,
                    "pending": sum(1 for j in translator.jobs.values()
                                   if j.get("status") == "queued")
                })
            if path == "/api/unity/jobs":
                with translator.jobs_lock:
                    jobs = [{"key": k, **dict(v)} for k, v in translator.jobs.items()]
                jobs = jobs[-60:]
                pending = sum(1 for j in jobs if j.get("status") == "queued")
                return self.send_json({"ok": True, "jobs": jobs, "pending": pending})
            return self.send_json({"ok": False, "error": "unknown route"}, 404)
        except Exception as exc:
            return self.send_error_text(exc)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            body = read_json(self)

            if path == "/api/config":
                return self.send_json({"ok": True, "config": config.update(body)})
            if path == "/api/config/test":
                return self.send_json(translator.client.models())
            if path == "/api/cache/clear":
                store.clear()
                log("已清空当前游戏缓存「%s」" % (store.name or os.path.basename(store.path)), "warn")
                return self.send_json({"ok": True})

            if path == "/api/cache/clear_all":
                clear_all_caches()
                log("已清空全部游戏的译文缓存", "warn")
                return self.send_json({"ok": True})

            if path == "/api/glossary/add":
                current = config.get()
                items = list(current.get("glossary", []))
                items.append({
                    "id": str(int(time.time() * 1000)),
                    "src": str(body.get("src", "")),
                    "dst": str(body.get("dst", ""))
                })
                config.update({"glossary": items})
                return self.send_json({"ok": True, "glossary": items})
            if path == "/api/glossary/delete":
                current = config.get()
                items = [g for g in current.get("glossary", [])
                         if str(g.get("id")) != str(body.get("id", ""))]
                config.update({"glossary": items})
                return self.send_json({"ok": True, "glossary": items})

            if path == "/api/translate":
                text = str(body.get("text", ""))
                use_game_cache(body.get("path") or config.get().get("game_path", ""))
                result = translator.submit(text, body.get("context"))
                return self.send_json({"ok": True, **result})
            if path == "/api/prompt/save":
                template = str(body.get("template", ""))
                if not template.strip():
                    raise ValueError("提示词不能为空")
                old = config.get().get("prompt_template", "")
                cfg = config.update({"prompt_template": template})
                if template != old:
                    # 缓存永不自动删除：修改提示词只记日志，旧译文保留，由用户自行清空
                    log("提示词已修改（缓存未自动清空，旧缓存仍会命中；如需重译请手动清空）")
                return self.send_json({"ok": True, "template": cfg.get("prompt_template")})
            if path == "/api/prompt/reset":
                cfg = config.update({"prompt_template": DEFAULT_PROMPT_TEMPLATE})
                log("提示词已恢复默认（缓存未自动清空，旧缓存仍会命中；如需重译请手动清空）")
                return self.send_json({"ok": True, "template": cfg.get("prompt_template")})
            if path == "/api/renpy/translate/stop":
                return self.send_json(translator.stop_batch(body.get("task_id")))
            if path in ("/api/translate/batch", "/api/renpy/translate/batch"):
                items = body.get("items", [])
                if not isinstance(items, list):
                    raise ValueError("items must be a list")
                # 不翻译角色名：批量任务里直接剔除角色名条目（服务端兜底，防前端漏过滤）
                if path == "/api/renpy/translate/batch":
                    translate_names = body.get(
                        "translate_names", config.get().get("translate_names", True))
                    if not translate_names:
                        items = [it for it in items if not (
                            isinstance(it, dict) and it.get("kind") == "character")]
                use_game_cache(body.get("path") or config.get().get("game_path", ""))
                if path == "/api/renpy/translate/batch" and body.get("async"):
                    return self.send_json({"ok": True, **translator.start_batch(
                        items, body.get("context"))})
                results = translator.translate_many(items, body.get("context"))
                return self.send_json({"ok": True, "results": results})

            if path == "/api/game/scan":
                game_path = str(body.get("path", "")).strip().strip('"')
                use_game_cache(game_path)
                engine = str(body.get("engine", "renpy"))
                if engine == "renpy":
                    return self.send_json(renpy_detect(game_path))
                data_dirs = [d for d in os.listdir(game_path)
                             if d.endswith("_Data")] if os.path.isdir(game_path) else []
                ok = bool(data_dirs or os.path.isfile(os.path.join(game_path, "UnityPlayer.dll")))
                return self.send_json({
                    "ok": ok, "engine": "unity",
                    "data_dirs": data_dirs,
                    "error": "" if ok else "未发现 Unity 特征（*_Data 目录 / UnityPlayer.dll）"
                })

            if path == "/api/renpy/extract":
                game_path = str(body.get("path", "")).strip().strip('"')
                include_rpyc = bool(body.get("include_rpyc", False))
                translate_names = body.get(
                    "translate_names", config.get().get("translate_names", True))
                use_game_cache(game_path)
                items = renpy_extract(game_path, include_rpyc=include_rpyc)
                migrate_legacy_cache([it.get("text", "") for it in items])
                # 已写进补丁的译文回显到表格，重扫后不会丢失显示
                try:
                    lang_ex = str(body.get("lang") or config.get().get("target_lang") or "schinese")
                    existing = renpy_existing(game_path, lang_ex)
                    for it in items:
                        if not it.get("translation"):
                            it["translation"] = existing.get(it.get("text", ""), "")
                except Exception:
                    pass
                if not translate_names:
                    # 角色名保留在列表里展示，但标记为不翻译（前端禁用勾选）
                    for it in items:
                        if it.get("kind") == "character":
                            it["skip"] = True
                            it["kind_label"] = "角色名(不翻译)"
                return self.send_json({"ok": True, "items": items,
                                       "translate_names": bool(translate_names)})
            if path == "/api/renpy/apply":
                game_path = str(body.get("path", "")).strip().strip('"')
                use_game_cache(game_path)
                lang = str(body.get("lang") or "schinese")
                cfg = config.get()
                lang_toggle = body.get("lang_toggle", cfg.get("lang_toggle", False))
                lang_toggle_key = body.get("lang_toggle_key",
                                           cfg.get("lang_toggle_key", "F8"))
                translate_names = body.get(
                    "translate_names", cfg.get("translate_names", True))
                result = renpy_apply(
                    game_path, body.get("items", []), lang,
                    font_path=body.get("font_path") or cfg.get("font_path"),
                    font_size=body.get("font_size", cfg.get("font_size", 28)),
                    font_size_offset=body.get("font_size_offset",
                                             cfg.get("font_size_offset", 0)),
                    choice_font_size=body.get("choice_font_size",
                                              cfg.get("choice_font_size", 28)),
                    outline_size=body.get("outline_size",
                                          cfg.get("outline_size", 2)),
                    outline_color=body.get("outline_color",
                                           cfg.get("outline_color", "dark")),
                    force_language=body.get("force_language",
                                            cfg.get("force_language", True)),
                    wrap_ui_strings=body.get("wrap_ui_strings",
                                             cfg.get("wrap_ui_strings", True)),
                    lang_toggle=lang_toggle,
                    lang_toggle_key=lang_toggle_key,
                    translate_names=translate_names
                )
                wrap = result.get("wrapped", {})
                if wrap.get("count"):
                    log("已为 %d 处界面文本加 _() 包裹: %s" %
                        (wrap["count"], ", ".join(wrap.get("files", []))))
                log("已生成 Ren'Py 译文补丁: %s%s%s" % (
                    ", ".join(result["files"]),
                    " · 游戏内按 %s 切换语言" % lang_toggle_key if lang_toggle else "",
                    " · 角色名不翻译（跳过 %d 条，保留 _()）" % result["names_skipped"]
                    if not translate_names and result.get("names_skipped") else ""
                ))
                return self.send_json({"ok": True, **result})

            if path == "/api/unity/capture":
                text = str(body.get("text", ""))
                if not text.strip():
                    return self.send_json({"ok": True, "key": "", "status": "skipped", "text": ""})
                use_game_cache(config.get().get("game_path", ""))
                result = translator.submit(text, body.get("context"))
                return self.send_json({"ok": True, **result})

            return self.send_json({"ok": False, "error": "unknown route"}, 404)
        except Exception as exc:
            return self.send_error_text(exc)


def main():
    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    log("控制台已启动: http://127.0.0.1:%d" % PORT)
    if os.environ.get("MTOOLLOCAL_NO_BROWSER") != "1":
        threading.Timer(0.8, lambda: webbrowser.open("http://127.0.0.1:%d" % PORT)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("服务已停止")


if __name__ == "__main__":
    main()
