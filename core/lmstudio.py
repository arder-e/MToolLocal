import json
import re
import time
import urllib.error
import urllib.request

from . import freemt
from .config import DEFAULT_PROMPT_TEMPLATE
from .errors import TranslationCancelled  # noqa: F401  (兼容旧的 from core.lmstudio import TranslationCancelled)
from .freemt import normalize_provider
from .renpy_adapter import TOKEN, has_translatable_text, is_prompt_leak, tags_of, validate_translation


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


_PLACEHOLDER_RE = re.compile(r"<<(\d+)>>")
# 掩码范围 = Ren'Py 控制符（TOKEN）+ 美元金额（如 $15、$20+、$9.99）。
# 实测本地小模型遇到 "($15)" / "($20+)" 会在 "$" 处直接停止输出（输出「而最高档位（$」），
# 句子后半截被静默丢掉；金额本来就应原样保留，替换成占位标记后模型能完整翻译并还原。
_MASK_TOKEN = re.compile(r'\[[^\[\]]+\]|\{[^{}]+\}|\\n|%[a-zA-Z]|\$\d[\d,]*(?:\.\d+)?\+?')


def _mask_tokens(text):
    """把控制符/美元金额替换成中性占位标记 <<0>> <<1>> …，返回 (替换后文本, 原始列表)。

    小模型常把 [Sigh] / [oc] 这类像英文单词的方括号控制符当正文翻译或直接删掉，
    换成不带语义的编号标记后绝大多数模型都会原样保留。
    """
    tokens = []
    out = []
    last = 0
    for m in _MASK_TOKEN.finditer(text):
        out.append(text[last:m.start()])
        tokens.append(m.group(0))
        out.append("<<%d>>" % (len(tokens) - 1))
        last = m.end()
    out.append(text[last:])
    return "".join(out), tokens


def _unmask_tokens(text, tokens):
    """把 <<n>> 还原成原始控制符。若标记缺失、重复、越界或残留未知标记，返回 None。"""
    used = [False] * len(tokens)
    bad = []

    def rep(m):
        idx = int(m.group(1))
        if idx >= len(tokens) or used[idx]:
            bad.append(m.group(0))
            return m.group(0)
        used[idx] = True
        return tokens[idx]

    out = _PLACEHOLDER_RE.sub(rep, text)
    if bad or not all(used) or _PLACEHOLDER_RE.search(out):
        return None
    return out


class LMStudioClient:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        # 重试/兜底统计（批量结束日志汇总用）：重试后通过、多余标记清洗、分段翻译兜底
        self.stats = {"retry_ok": 0, "cleaned_tags": 0, "segment_fallback": 0}

    def _bump(self, name):
        self.stats[name] = self.stats.get(name, 0) + 1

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
        if provider in ("google", "microsoft"):
            try:
                return self._translate_free(text, cfg, provider, cancel)
            except TranslationCancelled:
                raise
            except Exception:
                # 整句反复无法通过控制符校验（如 [Sigh] 被改写/丢弃）时，拆成普通片段逐段翻译再按原位拼回
                if tags_of(text) and has_translatable_text(text):
                    return self._translate_segments(
                        text, lambda chunk: self._translate_free(chunk, cfg, provider, cancel),
                        cancel)
                raise

        glossary = cfg.get("glossary", [])
        url = cfg["lmstudio_url"].rstrip("/") + "/chat/completions"
        system_msg = {
            "role": "system",
            "content": build_prompt(cfg.get("source_lang", "auto"),
                                    cfg.get("target_lang", "zh-CN"),
                                    glossary, context,
                                    cfg.get("prompt_template")),
        }
        last_error = None
        last_bad = ""
        # 最后一次仅因「输入里没有的控制符被模型擅自加进来」而失败的译文（用于最终清洗兜底）
        extra_tag_bad = ""
        # 发送给模型前先把 [Sigh] / [oc] / {i} 等控制符替换成 <<0>> 形式的编号占位标记，
        # 完成后校验标记齐全再还原。这样模型既不会把 [Sigh] 当英文单词翻译，也不会动结构。
        masked_text, tokens = _mask_tokens(text)
        for attempt in range(3):
            if cancel is not None and cancel.is_set():
                raise TranslationCancelled("已停止翻译")
            messages = [system_msg, {"role": "user", "content": masked_text if tokens else text}]
            if attempt > 0:
                # 纠错信息必须放在原始用户文本之后，并附带上一版坏译文：
                # 早期版本把纠错指令插在原文前面，小模型会直接把纠错指令当正文翻译，
                # 且译文里恰好带着 [var] 控制符，绕过了校验被写入游戏。
                messages.append({"role": "assistant",
                                 "content": last_bad[:1200] if last_bad else ""})
                if tokens:
                    tokens_hint = ", ".join("<<%d>>" % i for i in range(len(tokens)))
                    correction = (
                        "Your previous translation altered, dropped or invalidly replaced "
                        "placeholder markers. Translate the ORIGINAL user text again — do NOT "
                        "translate this instruction. Reproduce these placeholder markers EXACTLY "
                        "where they belong: " + tokens_hint + ". Do not translate, change, "
                        "duplicate, reorder or remove them, and do not add any other brackets, "
                        "braces or markers. Output ONLY the translation of the original text."
                    )
                else:
                    correction = (
                        "Your previous translation added brackets, braces, tags or markers that "
                        "are NOT in the input text. Translate the ORIGINAL user text again — do "
                        "NOT translate this instruction. The original text has NO control tokens "
                        "or placeholders, so do not output any [...], {...}, <<...>> or other "
                        "markers. Output ONLY the translation of the original text."
                    )
                messages.append({"role": "user", "content": correction})
            payload = {
                "model": cfg.get("model") or "local-model",
                "messages": messages,
                "temperature": cfg.get("temperature", 0.2),
                "max_tokens": cfg.get("max_tokens", 512),
                "stream": False
            }
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                req = urllib.request.Request(
                    url, data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=cfg.get("timeout", 30)) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                choices = data.get("choices") or []
                if not choices:
                    raise RuntimeError("empty choices from LM Studio")
                result = str(choices[0].get("message", {}).get("content", "")).strip()
            except TranslationCancelled:
                raise
            except Exception as exc:
                last_error = exc
                if attempt == 0:
                    self.log("LM Studio 请求失败（第 1/3 次尝试），准备重试: %s" % exc, "warn")
                continue

            if not result:
                last_bad = ""
                extra_tag_bad = ""
                last_error = RuntimeError("模型返回空译文")
                self.log("模型返回空译文（第 %d/3 次尝试）%s: %s" % (
                    attempt + 1, "，准备重试" if attempt < 2 else "，已无重试次数",
                    text[:30].replace("\n", " ")), "warn")
                continue
            if is_prompt_leak(text, result):
                last_bad = result
                extra_tag_bad = ""
                self.log("模型把提示词/纠错指令当成译文返回（第 %d/3 次尝试），已丢弃%s: %s"
                         % (attempt + 1, "并重试" if attempt < 2 else "",
                            text[:30].replace("\n", " ")), "warn")
                last_error = RuntimeError("模型返回了提示词/纠错指令本身，已丢弃译文")
                continue
            if tokens:
                final = _unmask_tokens(result, tokens)
                if final is None or tags_of(final) != tags_of(text):
                    last_bad = result
                    extra_tag_bad = ""
                    self.log("译文占位标记不完整（第 %d/3 次尝试），%s: %s"
                             % (attempt + 1, "已丢弃并重试" if attempt < 2 else "已无重试次数，改用分段拼接尝试",
                                text[:30].replace("\n", " ")), "warn")
                    last_error = RuntimeError("模型输出破坏了控制符/变量占位符，已丢弃译文")
                    continue
                if attempt > 0:
                    self._bump("retry_ok")
                    self.log("重试后占位标记已齐全（第 %d/3 次尝试通过）: %s"
                             % (attempt + 1, text[:30].replace("\n", " ")))
                return final
            if tags_of(result) != tags_of(text):
                last_bad = result
                extra_tag_bad = result
                self.log("译文出现输入中没有的控制符（第 %d/3 次尝试），%s: %s"
                         % (attempt + 1, "已丢弃并重试" if attempt < 2 else "已无重试次数",
                            text[:30].replace("\n", " ")), "warn")
                last_error = RuntimeError("模型输出破坏了控制符/变量占位符，已丢弃译文")
                continue
            if attempt > 0:
                self._bump("retry_ok")
                self.log("重试后译文校验通过（第 %d/3 次尝试）: %s"
                         % (attempt + 1, text[:30].replace("\n", " ")))
            return result
        # 原文本身没有任何控制符，模型却硬塞进 [age] / {i} 之类不存在的标记：
        # 重试后仍如此则直接移除这些多出来的标记（原文无控制符，移除不会丢信息），避免整条失败。
        if not tokens and extra_tag_bad:
            cleaned = TOKEN.sub("", extra_tag_bad).strip()
            if cleaned and validate_translation(text, cleaned) and not is_prompt_leak(text, cleaned):
                self._bump("cleaned_tags")
                self.log("模型在译文中添加了输入里没有的控制符，已移除: %s"
                         % text[:40].replace("\n", " "), "warn")
                return cleaned
        # 整句重试 3 次仍失败：把控制符/变量原样留在原位，只把中间的普通文本逐段送翻再拼回。
        # 典型场景：[Sigh] / [i] 等占位符被小模型删掉或翻译，整句校验永远不通过，对白一直不翻。
        if tags_of(text) and has_translatable_text(text):
            self.log("整句重试 3 次仍未通过校验（%s），改用分段翻译: %s" % (
                last_error, text[:40].replace("\n", " ")), "warn")
            try:
                result = self._translate_segments(
                    text, lambda chunk: self.translate(chunk, cfg, context, cancel), cancel)
                self._bump("segment_fallback")
                return result
            except TranslationCancelled:
                raise
            except Exception as exc:
                self.log("分段翻译仍失败: %s · 原文: %s" % (
                    exc, text[:40].replace("\n", " ")), "error")
        if isinstance(last_error, RuntimeError) and (
                "已丢弃译文" in str(last_error) or "空译文" in str(last_error)):
            raise last_error
        raise RuntimeError("LM Studio 翻译失败: %s" % last_error)

    def _translate_segments(self, text, translate_chunk, cancel=None):
        """按控制符切分：token 原位保留，其余文本片段逐段翻译后拼回。"""
        parts = []
        last = 0
        for m in TOKEN.finditer(text):
            if m.start() > last:
                parts.append(("text", text[last:m.start()]))
            parts.append(("token", m.group(0)))
            last = m.end()
        if last < len(text):
            parts.append(("text", text[last:]))
        out = []
        seg_total = 0
        seg_done = 0
        try:
            for kind, piece in parts:
                if kind == "token":
                    out.append(piece)
                    continue
                if not has_translatable_text(piece):
                    out.append(piece)
                    continue
                seg_total += 1
                if cancel is not None and cancel.is_set():
                    raise TranslationCancelled("已停止翻译")
                # 保留片段首尾空白/换行，只翻中间正文
                core = piece.strip()
                lead = piece[:len(piece) - len(piece.lstrip())]
                trail = piece[len(piece.rstrip()):]
                translated = translate_chunk(core)
                if not translated or is_prompt_leak(core, translated):
                    raise RuntimeError("分段译文无效，已丢弃")
                out.append(lead + translated.strip() + trail)
                seg_done += 1
        except Exception as exc:
            if "分段译文无效" in str(exc) or "有效" in str(exc):
                self.log("分段翻译失败（已译 %d/%d 段）: %s" % (
                    seg_done, seg_total, text[:40].replace("\n", " ")), "warn")
            raise
        result = "".join(out)
        if not validate_translation(text, result):
            raise RuntimeError("分段拼回的译文仍破坏控制符/变量占位符，已丢弃")
        self.log("整句校验失败，已用分段翻译完成（%d 段全部译出并拼回）: %s"
                 % (seg_total, text[:40].replace("\n", " ")), "warn")
        return result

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
