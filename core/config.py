import json
import os
import threading


def default_font_path():
    """系统自带中文字体，固定默认，无需每次手动设置。"""
    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyh.ttf",
        "/System/Library/Fonts/PingFang.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return ""


# 默认提示词：可在控制台里编辑并保存。
# 占位符（用普通字符串替换，不会与提示词里的 {i} / [name] 冲突）：
#   {{SRC_LABEL}} 源语言   {{TGT}} 目标语言
#   {{GLOSSARY}} 术语表段  {{CONTEXT}} 上下文段
DEFAULT_PROMPT_TEMPLATE = """You are a professional game localization translator.
Translate the user's text from {{SRC_LABEL}} to {{TGT}}.

STRICT RULES:
1. Preserve every control token and placeholder exactly as it appears in the input. Placeholders like <<0>>, <<1>> must be copied unchanged, in the same place. Square-bracket [x] and curly-brace {x} tokens may also appear: copy them exactly as they are. Never translate, reformat, add, remove or replace any token. Do NOT add any brackets, braces, tags or markers that are not already in the input text.
2. Keep proper nouns (character names, places, items) consistent throughout. Apply the glossary below verbatim.
3. Game dialogue must read naturally and spoken: concise, matching the speaker's tone. Avoid stiff or bookish wording.
4. Translate faithfully, including crude, vulgar or adult content. Do NOT censor, soften, omit or moralize. Preserve the original meaning exactly.
5. Output ONLY the translated text. No explanation, no surrounding quotes, no notes, no markdown, no alternative versions.
6. Translate ALL visible text, including parenthetical notes or annotations such as "(choice order not essential)" or "(recommended/more content)": translate them into the target language too. Never leave English sentences or parenthetical notes untranslated (proper nouns, brand names and control tokens excepted).
{{GLOSSARY}}{{CONTEXT}}"""

# 旧版默认提示词：老用户配置里保存的是这些版本时自动替换为新默认，但用户自己改过的提示词保持不动。
# v1.0.2–v1.0.5 的默认提示词（规则 1 里列了大量 {i}/{color}/{size} 示例，小模型容易照抄这些示例标签
# 把占位符 <<0>> 改写成 {i}/{color=#eae679} 之类，所以去掉了这些具体标签示例）。
_LEGACY_PROMPT_V102 = """You are a professional game localization translator.
Translate the user's text from {{SRC_LABEL}} to {{TGT}}.

STRICT RULES:
1. Preserve every control token byte-for-byte. Never translate, reformat, add or remove them. In Ren'Py, square brackets are variables and curly braces are style tags. These must stay EXACTLY as-is: [player_name], {i}, {color=#eae679}, {/i}, \\n, %s, {size=50}.
   Tokens can appear mid-sentence (e.g. "Hello, [name]!" -> keep [name] in place).
2. Keep proper nouns (character names, places, items) consistent throughout. Apply the glossary below verbatim.
3. Game dialogue must read naturally and spoken: concise, matching the speaker's tone. Avoid stiff or bookish wording.
4. Translate faithfully, including crude, vulgar or adult content. Do NOT censor, soften, omit or moralize. Preserve the original meaning exactly.
5. Output ONLY the translated text. No explanation, no surrounding quotes, no notes, no markdown, no alternative versions.
6. Translate ALL visible text, including parenthetical notes or annotations such as "(choice order not essential)" or "(recommended/more content)": translate them into the target language too. Never leave English sentences or parenthetical notes untranslated (proper nouns, brand names and control tokens excepted).
{{GLOSSARY}}{{CONTEXT}}"""

LEGACY_PROMPT_TEMPLATES = (
    _LEGACY_PROMPT_V102,
    # v1.0.0/v1.0.1 的默认提示词
    """You are a professional game localization translator.
Translate the user's text from {{SRC_LABEL}} to {{TGT}}.

STRICT RULES:
1. Preserve every control token byte-for-byte. Never translate, reformat, add or remove them. In Ren'Py, square brackets are variables and curly braces are style tags. These must stay EXACTLY as-is: [player_name], {i}, {color=#eae679}, {/i}, \\n, %s, {size=50}.
   Tokens can appear mid-sentence (e.g. "Hello, [name]!" -> keep [name] in place).
2. Keep proper nouns (character names, places, items) consistent throughout. Apply the glossary below verbatim.
3. Game dialogue must read naturally and spoken: concise, matching the speaker's tone. Avoid stiff or bookish wording.
4. Translate faithfully, including crude, vulgar or adult content. Do NOT censor, soften, omit or moralize. Preserve the original meaning exactly.
5. Output ONLY the translated text. No explanation, no surrounding quotes, no notes, no markdown, no alternative versions.
{{GLOSSARY}}{{CONTEXT}}""",
)


DEFAULT_CONFIG = {
    # 翻译接口：lmstudio（本地大模型）/ google（谷歌免费接口）/ microsoft（微软免费接口）
    "provider": "lmstudio",
    "http_proxy": "",
    "lmstudio_url": "http://127.0.0.1:1234/v1",
    "model": "local-model",
    "source_lang": "ja",
    "target_lang": "zh-CN",
    "temperature": 0.2,
    "max_tokens": 512,
    "timeout": 30,
    "mock": False,
    "concurrency": 2,
    "game_path": "",
    "engine": "renpy",
    "font_path": default_font_path(),
    "font_size": 28,
    "font_size_offset": 0,
    # 对话选择框（菜单选项按钮）字号，独立可调；角色名保持游戏原始字号不改
    "choice_font_size": 28,
    "force_language": True,
    "wrap_ui_strings": True,
    # 角色名默认不翻译：源文件保留 Character(_("Name")) 包裹，但不写入译文，
    # 中文模式下角色名回退显示原文（strings.rpy 里没有对应 old/new）。
    "translate_names": False,
    "lang_toggle": True,
    "lang_toggle_key": "F8",
    "prompt_template": DEFAULT_PROMPT_TEMPLATE,
    "glossary": []
}


class Config:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = dict(DEFAULT_CONFIG)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self.data.update(loaded)
                if self.data.get("prompt_template") in LEGACY_PROMPT_TEMPLATES:
                    self.data["prompt_template"] = DEFAULT_PROMPT_TEMPLATE
                    self.save()
            except Exception:
                pass

    def get(self):
        with self.lock:
            return dict(self.data)

    def update(self, patch):
        if not isinstance(patch, dict):
            raise ValueError("config patch must be an object")
        with self.lock:
            allowed = set(DEFAULT_CONFIG.keys())
            for key, value in patch.items():
                if key in allowed:
                    self.data[key] = value
            self.save()
            return dict(self.data)

    def save(self):
        parent = os.path.dirname(self.path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
