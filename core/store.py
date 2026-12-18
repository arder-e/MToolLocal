import hashlib
import json
import os
import sqlite3
import threading
import time


class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS translations ("
            "key TEXT PRIMARY KEY, source TEXT, target TEXT, src TEXT, tgt TEXT, "
            "model TEXT, created INTEGER)"
        )
        self.conn.commit()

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

    def stats(self):
        with self.lock:
            total = self.conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0]
            recent = self.conn.execute(
                "SELECT source, target, created FROM translations "
                "ORDER BY created DESC LIMIT 8"
            ).fetchall()
        return {"total": total, "recent": [
            {"source": r[0], "target": r[1], "created": r[2]} for r in recent
        ]}
