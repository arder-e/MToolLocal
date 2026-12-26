import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .lmstudio import LMStudioClient, TranslationCancelled
from .renpy_adapter import has_translatable_text, validate_translation
from .store import Store


class Translator:
    def __init__(self, cfg, store, log):
        if not isinstance(store, Store):
            raise TypeError("store must be a Store instance")
        self.cfg = cfg
        self.store = store
        self.log = log
        self.client = LMStudioClient(cfg, log)
        self.jobs = {}
        self.jobs_lock = threading.RLock()
        self.queue = queue.Queue()

        # 批量翻译任务：task_id -> 任务状态
        self.batches = {}
        self.batch_seq = 0
        self._start_workers()

    # ---------- 单句/Unity 实时队列 ----------
    def _start_workers(self):
        count = max(1, int(self.cfg.get().get("concurrency", 2)))
        for i in range(count):
            t = threading.Thread(target=self._worker, name="trs-worker-%d" % i, daemon=True)
            t.start()
        self.log("翻译后台线程已启动: %d" % count)

    def _worker(self):
        while True:
            key, text, context, cfg = self.queue.get()
            try:
                if has_translatable_text(text):
                    result = self.client.translate(text, cfg, context)
                    if not validate_translation(text, result):
                        raise RuntimeError("译文破坏了控制符/变量占位符或返回了异常提示文本，已丢弃")
                else:
                    # 纯占位符/纯符号/单字母：原样保留，不送翻译（也不复用旧缓存）
                    result = text
                self.store.set(key, text, result, cfg)
                with self.jobs_lock:
                    self.jobs[key] = {"status": "done", "text": result, "source": text}
                self.log("翻译完成: %s" % text[:40].replace("\n", " "))
            except Exception as exc:
                with self.jobs_lock:
                    self.jobs[key] = {"status": "error", "error": str(exc), "source": text}
                self.log("翻译失败: %s" % exc, "error")
            finally:
                self.queue.task_done()

    def submit(self, text, context=None):
        cfg = self.cfg.get()
        key = self.store.make_key(text, cfg, cfg.get("glossary", []))
        if text and text.strip() and not has_translatable_text(text):
            # 没有可翻译的自然语言（[name] / [page] / {#auto_page}A 等）：原样返回并刷新缓存，
            # 避免旧版本（或旧缓存）把 [name] 翻成 [姓名] 之类的坏译文再次被使用
            self.store.set(key, text, text, cfg)
            with self.jobs_lock:
                self.jobs[key] = {"status": "done", "text": text, "source": text}
            return {"key": key, "status": "done", "text": text, "cached": True}
        cached = self.store.get(key)
        if cached is not None and validate_translation(text, cached):
            with self.jobs_lock:
                self.jobs[key] = {"status": "done", "text": cached, "source": text}
            return {"key": key, "status": "done", "text": cached, "cached": True}

        with self.jobs_lock:
            if key in self.jobs and self.jobs[key].get("status") == "queued":
                return {"key": key, "status": "queued", "text": None, "cached": False}
            self.jobs[key] = {"status": "queued", "text": None, "source": text}

        self.queue.put((key, text, context, cfg))
        self.log("已排队: %s" % text[:40].replace("\n", " "))
        return {"key": key, "status": "queued", "text": None, "cached": False}

    def result(self, key):
        cfg = self.cfg.get()
        with self.jobs_lock:
            job = self.jobs.get(key)
        if job and job.get("status") == "done":
            return {"key": key, "status": "done", "text": job.get("text", "")}
        if job and job.get("status") == "error":
            return {"key": key, "status": "error", "error": job.get("error", "")}
        cached = self.store.get(key)
        if cached is not None and validate_translation(job.get("source", "") if job else "", cached):
            return {"key": key, "status": "done", "text": cached}
        return {"key": key, "status": "queued", "text": None}

    # ---------- 批量任务（可查进度 / 可停止） ----------
    def start_batch(self, items, context=None):
        """立即返回一个 task_id，翻译在后台线程里执行。"""
        cfg = self.cfg.get()
        glossary = cfg.get("glossary", [])
        normalized = []
        for item in items:
            if isinstance(item, str):
                normalized.append({"text": item, "context": context})
            else:
                ctx = item.get("context") or context
                normalized.append({"text": item.get("text", ""), "context": ctx})

        with self.batch_lock():
            self.batch_seq += 1
            task_id = "batch-%d-%d" % (int(time.time() * 1000), self.batch_seq)
            task = {
                "id": task_id,
                "total": len(normalized),
                "done": 0,
                "failed": 0,
                "cached": 0,
                "status": "running",
                "cancel": threading.Event(),
                "results": [None] * len(normalized),
                "items": normalized,
                "started": time.time(),
                "finished": None,
            }
            self.batches[task_id] = task
            # 只保留最近 50 个任务，避免长时间运行内存堆积
            old = [k for k, v in self.batches.items()
                   if v["status"] in ("finished", "stopped", "error")]
            for k in old[:-50]:
                self.batches.pop(k, None)

        threading.Thread(
            target=self._batch_worker,
            args=(task_id, cfg, glossary),
            name="trs-batch-%s" % task_id,
            daemon=True
        ).start()
        self.log("批量翻译已启动: %d 条 · task=%s" % (len(normalized), task_id))
        return {"task_id": task_id, "total": len(normalized)}

    def batch_lock(self):
        # 复用 jobs_lock，避免引入第二把锁带来的顺序问题
        return self.jobs_lock

    def _batch_worker(self, task_id, cfg, glossary):
        task = self.batches.get(task_id)
        if not task:
            return
        # 记录批量开始时的重试/兜底计数，结束日志里给出本批汇总
        stats0 = dict(getattr(self.client, "stats", {}) or {})
        work = queue.Queue()
        for i, item in enumerate(task["items"]):
            work.put((i, item))

        def loop():
            while not task["cancel"].is_set():
                try:
                    i, item = work.get_nowait()
                except queue.Empty:
                    return
                text = item["text"]
                key = ""
                try:
                    key = self.store.make_key(text, cfg, glossary)
                    if not has_translatable_text(text):
                        # 纯占位符/纯符号/单字母：不查询缓存、不请求接口，原样返回并覆盖旧缓存
                        self.store.set(key, text, text, cfg)
                        task["results"][i] = {
                            "key": key, "source": text, "text": text, "cached": False
                        }
                    else:
                        cached = self.store.get(key)
                        if cached is not None and not validate_translation(text, cached):
                            cached = None  # 旧版本留下的坏缓存（如把提示词当译文）：忽略并重译
                        if cached is not None:
                            task["results"][i] = {
                                "key": key, "source": text, "text": cached, "cached": True
                            }
                            with self.batch_lock():
                                task["cached"] += 1
                        else:
                            result = self.client.translate(text, cfg, item["context"],
                                                           cancel=task["cancel"])
                            if task["cancel"].is_set():
                                return
                            if not validate_translation(text, result):
                                raise RuntimeError("译文破坏了控制符/变量占位符或返回了异常提示文本，已丢弃")
                            self.store.set(key, text, result, cfg)
                            task["results"][i] = {
                                "key": key, "source": text, "text": result, "cached": False
                            }
                except TranslationCancelled:
                    return
                except Exception as exc:
                    task["results"][i] = {
                        "key": key, "source": text, "text": "",
                        "error": str(exc), "cached": False
                    }
                    with self.batch_lock():
                        task["failed"] += 1
                    self.log("批量翻译失败: %s · 原文: %s" % (
                        exc, text[:40].replace("\n", " ")), "error")
                finally:
                    with self.batch_lock():
                        task["done"] += 1
                    work.task_done()

        workers = max(1, min(8, int(cfg.get("concurrency", 2))))
        threads = []
        for _ in range(workers):
            t = threading.Thread(target=loop, name="trs-batch-worker", daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join()

        with self.batch_lock():
            task["status"] = "stopped" if task["cancel"].is_set() else "finished"
            task["finished"] = time.time()
        stats1 = dict(getattr(self.client, "stats", {}) or {})
        retry_ok = stats1.get("retry_ok", 0) - stats0.get("retry_ok", 0)
        cleaned = stats1.get("cleaned_tags", 0) - stats0.get("cleaned_tags", 0)
        seg = stats1.get("segment_fallback", 0) - stats0.get("segment_fallback", 0)
        elapsed = max(0.0, task["finished"] - task["started"])
        self.log("批量翻译%s: %d/%d 条（缓存命中 %d，重试后通过 %d，分段翻译兜底 %d，"
                 "清洗多余标记 %d，失败 %d，用时 %.1fs）· task=%s" % (
            "已停止" if task["status"] == "stopped" else "完成",
            task["done"], task["total"], task["cached"], retry_ok, seg, cleaned,
            task["failed"], elapsed, task_id
        ))

    def batch_progress(self, task_id):
        with self.batch_lock():
            task = self.batches.get(task_id)
            if not task:
                return {"ok": False, "error": "未知任务", "status": "unknown"}
            total = task["total"] or 1
            return {
                "ok": True,
                "task_id": task_id,
                "status": task["status"],
                "total": task["total"],
                "done": task["done"],
                "failed": task["failed"],
                "cached": task["cached"],
                "percent": min(100, round(task["done"] * 100.0 / total, 1)),
                "elapsed": round((task["finished"] or time.time()) - task["started"], 1),
            }

    def batch_result(self, task_id):
        with self.batch_lock():
            task = self.batches.get(task_id)
            if not task:
                return {"ok": False, "error": "未知任务"}
            return {
                "ok": True,
                "task_id": task_id,
                "status": task["status"],
                "results": list(task["results"]),
            }

    def stop_batch(self, task_id=None):
        with self.batch_lock():
            if task_id:
                tasks = [self.batches.get(task_id)]
            else:
                tasks = list(self.batches.values())
            count = 0
            for task in tasks:
                if task and task["status"] == "running" and not task["cancel"].is_set():
                    task["cancel"].set()
                    count += 1
        self.log("已请求停止批量翻译: %d 个任务" % count, "warn")
        return {"ok": True, "stopped": count}

    def active_batch_summary(self):
        with self.batch_lock():
            for task in self.batches.values():
                if task["status"] == "running":
                    return {
                        "task_id": task["id"],
                        "done": task["done"],
                        "total": task["total"],
                        "percent": min(100, round(task["done"] * 100.0 / (task["total"] or 1), 1)),
                    }
        return None

    # 保留同步接口，供其他调用方使用（无进度需求时）
    def translate_many(self, texts, context=None):
        cfg = self.cfg.get()
        glossary = cfg.get("glossary", [])
        task = self.start_batch(texts, context)
        while True:
            progress = self.batch_progress(task["task_id"])
            if progress["status"] in ("finished", "stopped", "error"):
                break
            time.sleep(0.05)
        return self.batch_result(task["task_id"])["results"]
