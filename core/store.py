import hashlib
import json
import os
import sqlite3
import threading
import time


class Store:
    """SQLite 译文缓存。

    每个游戏一个独立的 .db 文件（由 app.use_game_cache 负责切换）：
    switch() 会把当前连接切到另一个库文件；name 是当前缓存对应的游戏名（显示用）。
    """

    def __init__(self, path, name=""):
        self.path = path
        self.name = name
        self.lock = threading.RLock()
        self.conn = None
        self._open(path)

    def _open(self, path):
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS translations ("
            "key TEXT PRIMARY KEY, source TEXT, target TEXT, src TEXT, tgt TEXT, "
            "model TEXT, created INTEGER)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)"
        )
        conn.commit()
        self.conn = conn
        self.path = path

    def switch(self, path, name=""):
        """把缓存切到另一个库文件（如另一个游戏的缓存）。路径相同则只更新显示名。"""
        with self.lock:
            name = name or ""
            if os.path.abspath(path) == os.path.abspath(self.path):
                self.name = name
                return False
            old = self.conn
            self._open(path)
            self.name = name
            try:
                old.close()
            except Exception:
                pass
            return True

    @staticmethod
    def make_key(text, cfg, glossary):
        glossary_sig = json.dumps(glossary, ensure_ascii=False, sort_keys=True)
        parts = [
            cfg.get("source_lang", ""),
            cfg.get("target_lang", ""),
            cfg.get("model", ""),
            hashlib.sha256(glossary_sig.encode("utf-8")).hexdigest(),
            text
        ]
        # 免费接口用独立命名空间；lmstudio 保持原来的拼接方式，旧缓存继续命中
        provider = str(cfg.get("provider") or "lmstudio").strip().lower() or "lmstudio"
        if provider != "lmstudio":
            parts.insert(0, provider)
        raw = "|".join(parts)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def get(self, key):
        with self.lock:
            row = self.conn.execute(
                "SELECT target FROM translations WHERE key=?", (key,)
            ).fetchone()
        return row[0] if row else None

    def set(self, key, source, target, cfg):
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO translations "
                "(key, source, target, src, tgt, model, created) VALUES (?,?,?,?,?,?,?)",
                (key, source, target, cfg.get("source_lang", ""),
                 cfg.get("target_lang", ""), cfg.get("model", ""), int(time.time()))
            )
            self.conn.commit()

    def clear(self):
        with self.lock:
            self.conn.execute("DELETE FROM translations")
            self.conn.commit()

    def clear_all(self, paths):
        """清空一组缓存库文件（当前库除外，当前库由 clear() 清空）。"""
        cur = os.path.abspath(self.path)
        with self.lock:
            for p in paths or ():
                if not p or os.path.abspath(p) == cur or not os.path.isfile(p):
                    continue
                try:
                    conn = sqlite3.connect(p)
                    conn.execute("DELETE FROM translations")
                    conn.commit()
                    conn.close()
                except Exception:
                    pass

    # ---------- meta：记录库级别的标记（如旧缓存是否已迁移） ----------
    def get_meta(self, k):
        with self.lock:
            row = self.conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row[0] if row else None

    def set_meta(self, k, v):
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (k, str(v)))
            self.conn.commit()

    def import_keys(self, other_path, keys):
        """从另一个缓存库（旧版全局 translations.db）按 key 复制命中条目到当前库。

        只补当前库还没的 key，不覆盖已有译文；返回新导入条数。
        """
        if not keys or not other_path or not os.path.isfile(other_path):
            return 0
        if os.path.abspath(other_path) == os.path.abspath(self.path):
            return 0
        keys = list(dict.fromkeys(k for k in keys if k))
        added = 0
        with self.lock:
            try:
                src = sqlite3.connect(other_path)
            except Exception:
                return 0
            try:
                existing = set(
                    r[0] for r in self.conn.execute("SELECT key FROM translations"))
                todo = [k for k in keys if k not in existing]
                for i in range(0, len(todo), 200):
                    chunk = todo[i:i + 200]
                    marks = ",".join("?" for _ in chunk)
                    rows = src.execute(
                        "SELECT key, source, target, src, tgt, model, created "
                        "FROM translations WHERE key IN (%s)" % marks, chunk
                    ).fetchall()
                    for row in rows:
                        cur = self.conn.execute(
                            "INSERT OR IGNORE INTO translations "
                            "(key, source, target, src, tgt, model, created) "
                            "VALUES (?,?,?,?,?,?,?)", row)
                        added += cur.rowcount if cur.rowcount > 0 else 0
                self.conn.commit()
            except Exception:
                return 0
            finally:
                try:
                    src.close()
                except Exception:
                    pass
        return added

    def stats(self):
        with self.lock:
            total = self.conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0]
            recent = self.conn.execute(
                "SELECT source, target, created FROM translations "
                "ORDER BY created DESC LIMIT 8"
            ).fetchall()
        return {"total": total, "name": self.name or "",
                "file": os.path.basename(self.path), "recent": [
            {"source": r[0], "target": r[1], "created": r[2]} for r in recent
        ]}
