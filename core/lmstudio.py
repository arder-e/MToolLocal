import json
import time
import urllib.error
import urllib.request

from . import freemt
from .config import DEFAULT_PROMPT_TEMPLATE
from .errors import TranslationCancelled  # noqa: F401  (兼容旧的 from core.lmstudio import TranslationCancelled)
from .freemt import normalize_provider
from .renpy_adapter import has_translatable_text, tags_of


def build_prompt(src, tgt, glossary, context=None, template=None):
    """游戏本地化翻译的 system prompt。

    模板来自配置（可在控制台编辑保存），占位符用字符串替换，避免与提示词里的
    {i} / [name] 等控制符冲突。若模板不含占位符，则把术语表/上下文自动追加到末尾。
    """
    src_label = "the source language" if not src or src == "auto" else src
    tpl = template or DEFAULT_PROMPT_TEMPLATE

    glossary_block = ""
    if glossary:
        pairs = "; ".join(
            "%s => %s" % (g.get("src", ""), g.get("dst", ""))
            for g in glossary if g.get("src") and g.get("dst")
        )
        if pairs:
            glossary_block = "\n\nGlossary (use these exact translations): " + pairs
    context_block = ""
    if context:
        context_block = "\n\nContext of this line (do NOT translate this part): " + str(context)[:600]

    if "{{" in tpl:
        return (tpl
                .replace("{{SRC_LABEL}}", src_label)
                .replace("{{TGT}}", str(tgt))
                .replace("{{GLOSSARY}}", glossary_block)
                .replace("{{CONTEXT}}", context_block))
    return tpl + glossary_block + context_block


class LMStudioClient:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log

    def models(self):
        cfg = self.cfg.get()
        if cfg.get("mock"):
            return {"mock": True, "models": ["mock-local-model"]}
        provider = normalize_provider(cfg.get("provider"))
        if provider != "lmstudio":
            label = freemt.PROVIDER_NAME.get(provider, provider)
            try:
                sample = freemt.translate_text("Hello", cfg, provider)
            except Exception as exc:
                self.log("%s 连接测试失败: %s" % (label, exc), "error")
                return {"ok": False, "error": str(exc)}
            return {"ok": True, "models": ["%s 免费接口可用（无需 API Key）" % label],
                    "sample": sample, "provider": provider}
        url = cfg["lmstudio_url"].rstrip("/") + "/models"
        try:
            req = urllib.request.Request(url, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=cfg.get("timeout", 30)) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            models = [m.get("id", "") for m in data.get("data", [])]
            return {"ok": True, "models": models}
        except Exception as exc:
            self.log("LM Studio 模型列表获取失败: %s" % exc, "error")
            return {"ok": False, "error": str(exc)}

    def translate(self, text, cfg, context=None, cancel=None):
        if not text or not text.strip():
            return text
        if not has_translatable_text(text):
            # 纯占位符/纯符号/单字母：没有可翻译的自然语言，原样返回，避免模型改写 [name] 等内容
            return text
        if cfg.get("mock"):
            # 模拟模式留一点处理时间，方便观察实时进度与停止按钮
            time.sleep(0.08)
            if cancel is not None and cancel.is_set():
                raise TranslationCancelled("已停止翻译")
            return "【模拟译文】" + text
        provider = normalize_provider(cfg.get("provider"))
        if provider == "google":
            return self._translate_free(text, cfg, provider, cancel)
        if provider == "microsoft":
            return self._translate_free(text, cfg, provider, cancel)

        glossary = cfg.get("glossary", [])
        url = cfg["lmstudio_url"].rstrip("/") + "/chat/completions"
        payload = {
            "model": cfg.get("model") or "local-model",
            "messages": [
                {"role": "system",
                 "content": build_prompt(cfg.get("source_lang", "auto"),
                                         cfg.get("target_lang", "zh-CN"),
                                         glossary, context,
                                         cfg.get("prompt_template"))},
                {"role": "user", "content": text}
            ],
            "temperature": cfg.get("temperature", 0.2),
            "max_tokens": cfg.get("max_tokens", 512),
            "stream": False
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_error = None
        for attempt in range(3):
            if cancel is not None and cancel.is_set():
                raise TranslationCancelled("已停止翻译")
            try:
                current_body = body
                if attempt > 0:
                    patched = json.loads(body.decode("utf-8"))
                    tokens = ", ".join(tags_of(text)) or "(none)"
                    patched["messages"].insert(1, {
                        "role": "user",
                        "content": ("Your previous translation altered or dropped control "
                                    "tokens. Translate the original text AGAIN and reproduce "
                                    "these tokens EXACTLY where they belong: " + tokens + ". "
                                    "Do not change, translate or reorder them.")
                    })
                    current_body = json.dumps(patched, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(
                    url, data=current_body,
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=cfg.get("timeout", 30)) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                choices = data.get("choices") or []
                if not choices:
                    raise RuntimeError("empty choices from LM Studio")
                result = str(choices[0].get("message", {}).get("content", "")).strip()
                if tags_of(result) != tags_of(text):
                    if attempt < 2:
                        self.log("译文控制符不一致，重试: %s" % text[:30], "warn")
                        continue
                    raise RuntimeError("模型输出破坏了控制符/变量占位符，已丢弃译文")
                return result
            except TranslationCancelled:
                raise
            except Exception as exc:
                last_error = exc
                if attempt == 0:
                    self.log("LM Studio 请求失败，重试一次: %s" % exc, "warn")
        raise RuntimeError("LM Studio 翻译失败: %s" % last_error)

    def _translate_free(self, text, cfg, provider, cancel=None):
        """谷歌 / 微软免费接口：最多 5 次尝试（免费通道常偶发断连/限流），退避期间也响应停止。"""
        label = freemt.PROVIDER_NAME.get(provider, provider)
        last_error = None
        attempts = 5
        for attempt in range(attempts):
            if cancel is not None and cancel.is_set():
                raise TranslationCancelled("已停止翻译")
            try:
                return freemt.translate_text(text, cfg, provider, cancel=cancel)
            except TranslationCancelled:
                raise
            except Exception as exc:
                last_error = exc
                if attempt < attempts - 1:
                    self.log("%s 请求失败，重试（%d/%d）: %s" % (
                        label, attempt + 1, attempts - 1, exc), "warn")
                    for _ in range(5 * (attempt + 1)):
                        if cancel is not None and cancel.is_set():
                            raise TranslationCancelled("已停止翻译")
                        time.sleep(0.1)
        raise RuntimeError("%s 翻译失败: %s" % (label, last_error))
