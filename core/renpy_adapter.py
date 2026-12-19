import glob
import os
import re
import shutil
import time
import zlib

try:
    from .config import default_font_path
except Exception:  # 允许作为独立模块导入
    def default_font_path():
        return ""

# Ren'Py 的 strings 块只对：对白、_() 包裹的字符串、菜单选项生效。
# screen 中裸写的 text/textbutton/label 字符串不会被翻译，必须先包上 _()。
SAY_LINE = re.compile(
    r'^\s*(?:[A-Za-z_][\w\[\]\.]*\s+)?(["\'])((?:(?!\1).){2,500})\1'
    r'(?:\s+(?:id|if|from|with|at|behind|as)\b.*)?$'
)
UNDERSCORE_STRING = re.compile(r'(?<![\w])_\(\s*(["\'])((?:(?!\1).){2,500})\1\s*\)')
MENU_LINE = re.compile(r'^\s*(["\'])((?:(?!\1).){1,200})\1\s*:\s*(?:#.*)?$')
UI_LINE = re.compile(r'^\s*(text|textbutton|label|button)\s+(["\'])((?:(?!\2).){1,200})\2')
CHARACTER_NAME = re.compile(r'\bCharacter\(\s*(["\'])((?:(?!\1).){1,200})\1')
# 已被工具/脚本包裹过的角色名 Character(_("Name"), ...)：
# 若不单独识别，会被 UNDERSCORE_STRING 当成普通 _() 字符串，导致“不翻译角色名”失效。
CHARACTER_WRAPPED_NAME = re.compile(
    r'\bCharacter\(\s*_\(\s*(["\'])((?:(?!\1).){1,200})\1\s*\)')
TOKEN = re.compile(r'\[[^\[\]]+\]|\{[^{}]+\}|\\n|%[a-zA-Z]')
FONT_NAME = re.compile(r'(["\'])([^"\']+\.(?:ttf|otf|ttc))(?:\1)', re.IGNORECASE)
DEFAULT_FONTS = ["DejaVuSans.ttf", "DejaVuSans-Bold.ttf"]

# 这些是 Ren'Py 语句/屏幕属性关键字，不是角色名。
# 否则 `scrollbars "vertical"` 会被误判成「角色 scrollbars 说的对白 vertical」。
RENPY_KEYWORDS = set("""
scene show hide with play stop queue music sound voice movie image
label menu if elif else while for pass return jump call screen transform
init define default style camera window layer onlayer zorder tag hide
scrollbars action style hovered unhovered selected sensitive focus key
alternate tooltip arguments area align anchor offset
xalign yalign xpos ypos xanchor yanchor xoffset yoffset xsize ysize
size spacing padding margins color background bar_vertical bar_horizontal
thumb base_bar first_layer last_layer
""".split())

_PREFIX = re.compile(r'^\s*([A-Za-z_][\w\[\]\.]*)\s+')

KIND_LABEL = {
    "say": "对白",
    "string": "_() 字符串",
    "menu": "菜单选项",
    "ui": "界面文本(需包裹)",
    "character": "角色名(需包裹)",
}


def detect(path):
    if not path or not os.path.isdir(path):
        return {"ok": False, "error": "目录不存在"}
    game = os.path.join(path, "game")
    rpy = glob.glob(os.path.join(game, "**", "*.rpy"), recursive=True)
    rpa = glob.glob(os.path.join(game, "**", "*.rpa"), recursive=True)
    if rpy or os.path.isdir(os.path.join(path, "lib")) or rpa:
        return {
            "ok": True, "engine": "renpy",
            "rpy_count": len(rpy), "rpa_count": len(rpa),
            "note": "RPA 归档不会直接解析；若脚本在 .rpa 里，请先用 rpatool 解包到 game 目录。"
        }
    return {"ok": False, "error": "未发现 Ren'Py 特征（game 目录 / .rpy / lib）"}


def _valid_text(text):
    if len(text) < 2 or len(text) > 400:
        return False
    if re.search(r"[\w\u3040-\u30ff\u4e00-\u9fff]", text) is None:
        return False
    lowered = text.lower()
    bad = ("://", ".png", ".jpg", ".ogg", ".wav", ".rpy", ".rpa", ".ttf", ".otf", ".ttc")
    return not any(x in lowered for x in bad)


def _rpy_files(path):
    game_dir = os.path.join(path, "game")
    if not os.path.isdir(game_dir):
        game_dir = path
    return [
        f for f in glob.glob(os.path.join(game_dir, "**", "*.rpy"), recursive=True)
        if (os.path.sep + "tl" + os.path.sep) not in f
        and not os.path.basename(f).startswith("mtool_local_")
    ]


def _readable_text(text):
    """文本可读性：控制字符过多、或缺少自然语言特征 => 判为字节码垃圾。"""
    if not text:
        return False
    bad = sum(1 for c in text if (ord(c) < 32 and c not in "\n\r\t") or 0x7F <= ord(c) < 0xA0)
    if bad > max(1, len(text) * 0.02):
        return False
    # 至少要有一定比例的自然字符（字母/数字/CJK/假名/常见标点）
    natural = sum(1 for c in text if c.isalnum() or c in " .,!?'\"-—…:;()[]{}[]/\\%#=+*_~")
    return natural >= len(text) * 0.85


def _rpyc_files(path):
    game_dir = os.path.join(path, "game")
    if not os.path.isdir(game_dir):
        game_dir = path
    return [
        f for f in glob.glob(os.path.join(game_dir, "**", "*.rpyc"), recursive=True)
        if (os.path.sep + "tl" + os.path.sep) not in f
        and not os.path.basename(f).startswith("mtool_local_")
    ]


def _find_zlib_stream(data, limit=512):
    """在文件头部附近找到可解压的 zlib 流（跳过 RPC2 固定头）。"""
    for i in range(min(len(data) - 2, limit)):
        if data[i] == 0x78 and data[i + 1] in (0x01, 0x5E, 0x9C, 0xDA):
            try:
                candidate = zlib.decompress(data[i:])
                if len(candidate) > 64:
                    return candidate
            except Exception:
                continue
    return None


def _rpyc_unicode_strings(file):
    """
    从编译态 .rpyc 里直接挖出 UTF-8 字符串，无需运行游戏。

    通用性要点：
    - 魔数 RENPY RPC2（Ren'Py 7/8），头部后是 zlib 压缩的 pickle。
    - pickle 协议随 Ren'Py 版本不同（实测 2 和 5 都存在），字符串 opcode 也不同：
      SHORT_BINUNICODE(0x8c,1字节长度) / BINUNICODE(0x58,4字节) /
      BINUNICODE8(0x8d,8字节) / BINSTRING(0x54) / SHORT_BINSTRING(0x55)。
      必须全部识别，否则某些游戏只能挖到个位数字符串。
    - 不做 AST 反序列化，只做字节级 opcode 扫描，零第三方依赖。
    """
    try:
        data = open(file, "rb").read()
    except Exception:
        return []
    if data[:10] != b"RENPY RPC2":
        return []
    raw = _find_zlib_stream(data)
    if raw is None:
        return []
    out = []
    i = 0
    n = len(raw)

    def add(buf, enc="utf-8"):
        # latin1 永远不会解码失败，需主动判断是否为可读文本：
        # 控制字符（除 \n\r\t）密度高 => 多半是 pickle 字节码碎片，丢弃。
        if enc == "latin1":
            bad = sum(1 for b in buf if b < 32 and b not in (9, 10, 13))
            if bad > max(1, len(buf) * 0.02):
                return
        try:
            out.append(buf.decode(enc))
        except Exception:
            pass

    while i < n:
        op = raw[i]
        # SHORT_BINUNICODE: 0x8c <1字节长度> <utf8>
        if op == 0x8C and i + 2 <= n:
            ln = raw[i + 1]
            if i + 2 + ln <= n:
                add(raw[i + 2:i + 2 + ln])
                i += 2 + ln
                continue
        # BINUNICODE: 0x58 <4字节小端长度> <utf8>
        elif op == 0x58 and i + 5 <= n:
            ln = int.from_bytes(raw[i + 1:i + 5], "little")
            if 0 < ln < 200000 and i + 5 + ln <= n:
                add(raw[i + 5:i + 5 + ln])
                i += 5 + ln
                continue
        # BINUNICODE8: 0x8d <8字节小端长度> <utf8>
        elif op == 0x8D and i + 9 <= n:
            ln = int.from_bytes(raw[i + 1:i + 9], "little")
            if 0 < ln < 200000 and i + 9 + ln <= n:
                add(raw[i + 9:i + 9 + ln])
                i += 9 + ln
                continue
        # SHORT_BINSTRING/BINSTRING (协议 2 字节串)，按 latin1 尝试
        elif op == 0x55 and i + 2 <= n:  # SHORT_BINSTRING
            ln = raw[i + 1]
            if i + 2 + ln <= n:
                add(raw[i + 2:i + 2 + ln], "latin1")
                i += 2 + ln
                continue
        elif op == 0x54 and i + 5 <= n:  # BINSTRING
            ln = int.from_bytes(raw[i + 1:i + 5], "little")
            if 0 < ln < 200000 and i + 5 + ln <= n:
                add(raw[i + 5:i + 5 + ln], "latin1")
                i += 5 + ln
                continue
        i += 1
    return out


# rpyc 里混有大量代码字符串（标签名、表达式、控制语句），必须严格过滤。
_RPYC_CODE_STARTS = re.compile(
    r'^(play |stop |scene |show |hide |with |queue |window |camera |layer |'
    r'transform |screen |label |menu |if |elif |else |while |for |return |jump |call |'
    r'init |define |default |style |set |python |pass |pause |\$|#)', re.IGNORECASE)
_RPYC_CODE_MARK = re.compile(
    r'(Dissolve\(|Fade\(|SetVariable\(|Function\(|Jump\(|random\.|renpy\.|'
    r'persistent\.|store\.|config\.| == |screen |/[a-z]+\.webp|\.(png|jpg|ogg|wav|mp3))',
    re.IGNORECASE)
_RPYC_LABEL = re.compile(r'^[\w\-]+$')  # 纯标识符（标签/变量名），无空格无标点
_RPYC_NUMBER = re.compile(r'^[\s\d\.,\(\)\-]+$')  # 纯数值 / 坐标元组，如 0.5 / (0.5, 0.5)


def extract_rpyc(path):
    """
    从 .rpyc 编译脚本静态提取对白 —— 解决「只有编译态脚本、无明文」且
    「不想把游戏过一遍」的场景。返回与 extract() 相同的 item 结构。
    """
    result = []
    seen = set()
    for file in _rpyc_files(path):
        rel = os.path.relpath(file, path)
        for text in _rpyc_unicode_strings(file):
            text = text.replace('\\"', '"').replace("\\'", "'")
            if not _valid_text(text) or not _readable_text(text):
                continue
            # 用更严格的规则过滤代码字符串
            stripped = text.strip()
            if _RPYC_CODE_STARTS.match(stripped) or _RPYC_CODE_MARK.search(stripped):
                continue
            if _RPYC_LABEL.match(stripped) or _RPYC_NUMBER.match(stripped):
                continue
            # 对话通常含空格/标点/变量占位符；单个孤词多为标识符，跳过
            if " " not in text and "[" not in text and not re.search(r"[,.:!?…]", text):
                continue
            sig = text if "{#" not in text else ("tag", rel, text)
            if sig in seen:
                continue
            seen.add(sig)
            result.append({
                "file": rel, "line": 0, "text": text, "kind": "say",
                "kind_label": "对白(编译脚本)", "needs_wrap": False,
                "source": "rpyc", "key": "rpyc:%s" % rel
            })
    return result


def extract(path, include_rpyc=False):
    """
    抽取 Ren'Py 中可翻译的文本：对白 / _() / 菜单 / 界面文本 / 角色名。
    include_rpyc=True 时额外从 .rpyc 编译脚本补充提取（无需运行游戏）。
    """
    result = []
    seen_in_file = set()  # 全局按原文去重：strings 块的 old 必须全局唯一
    files = _rpy_files(path)

    # 预扫描所有角色名（含已包裹的 Character(_("Name"))）。
    # 这样即使某条 _("Name") 出现在 define 之前，也能正确归为“角色名”。
    char_texts = set()
    for file in files:
        try:
            with open(file, "r", encoding="utf-8-sig", errors="replace") as f:
                raw = f.read()
        except Exception:
            continue
        for m in CHARACTER_NAME.finditer(raw):
            char_texts.add(m.group(2).replace('\\"', '"').replace("\\'", "'"))
        for m in CHARACTER_WRAPPED_NAME.finditer(raw):
            char_texts.add(m.group(2).replace('\\"', '"').replace("\\'", "'"))

    for file in files:
        try:
            with open(file, "r", encoding="utf-8-sig", errors="replace") as f:
                lines = f.readlines()
        except Exception:
            continue
        rel = os.path.relpath(file, path)
        for idx, line in enumerate(lines, 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue

            picked = []  # (text, kind, needs_wrap)

            # 已包裹的角色名 Character(_("...")) —— 已进 strings 块，仍归角色名
            for m in CHARACTER_WRAPPED_NAME.finditer(line):
                picked.append((m.group(2), "character", False))

            # 角色名 Character("...") —— 需包裹 _() 才能进 strings 块
            for m in CHARACTER_NAME.finditer(line):
                picked.append((m.group(2), "character", True))

            # 已用 _() 包裹的字符串 —— 直接生效
            for m in UNDERSCORE_STRING.finditer(line):
                picked.append((m.group(2), "string", False))

            # 菜单选项 "Go West": —— Ren'Py 自动扫描，直接生效
            m = MENU_LINE.match(line)
            if m:
                picked.append((m.group(2), "menu", False))

            # screen 里的裸界面文本 —— 需包裹 _()
            m = UI_LINE.match(line)
            if m:
                picked.append((m.group(3), "ui", True))

            # 对白 —— 直接生效
            if not picked:
                m = SAY_LINE.match(line)
                if m:
                    # 排除 `scrollbars "vertical"` 这类语句属性被误判为对白
                    pm = _PREFIX.match(line)
                    if not (pm and pm.group(1) in RENPY_KEYWORDS):
                        picked.append((m.group(2), "say", False))

            for text, kind, needs_wrap in picked:
                text = text.replace('\\"', '"').replace("\\'", "'")
                if not _valid_text(text):
                    continue
                # 与任意角色定义同名的文本统一归为“角色名”，避免同名被当成普通字符串翻译
                if text in char_texts:
                    kind = "character"
                # Ren'Py strings 块要求 old 全局唯一；同一原文只保留首次出现。
                # 注意带 {#...} 区分符的文本视为不同条目，不去重。
                sig = text if "{#" not in text else ("tag", rel, text)
                if sig in seen_in_file:
                    continue
                seen_in_file.add(sig)
                result.append({
                    "file": rel, "line": idx, "text": text, "kind": kind,
                    "kind_label": KIND_LABEL.get(kind, kind),
                    "needs_wrap": needs_wrap,
                    "key": "%s:%d" % (rel, idx)
                })

    # 从编译态 .rpyc 补充（默认关闭；用于只有编译脚本的游戏）
    if include_rpyc:
        have = {i["text"] for i in result}
        for item in extract_rpyc(path):
            if item["text"] not in have:
                have.add(item["text"])
                result.append(item)
    return result


def _wrap_ui_strings(path, items):
    """把裸界面字符串包上 _()，让 strings 块生效。幂等，写前备份。"""
    by_file = {}
    for item in items:
        if not isinstance(item, dict) or not item.get("needs_wrap"):
            continue
        by_file.setdefault(item.get("file", ""), []).append(item.get("text", ""))

    changed_files = []
    changed_count = 0
    for rel, texts in by_file.items():
        full = os.path.join(path, rel.replace("/", os.sep))
        if not os.path.isfile(full):
            continue
        try:
            with open(full, "r", encoding="utf-8-sig", errors="replace") as f:
                content = f.read()
        except Exception:
            continue
        original = content
        for text in texts:
            if not text:
                continue
            escaped = text.replace('"', '\\"').replace("'", "\\'")
            for quote in ('"', "'"):
                candidate = quote + escaped + quote
                if "_(%s)" % candidate in content:
                    continue
                if candidate in content:
                    content = content.replace(candidate, "_(%s)" % candidate, 1)
                    changed_count += 1
                    break
        if content != original:
            shutil.copy2(full, full + ".bak." + str(int(time.time())))
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)
            changed_files.append(rel)
    return {"files": changed_files, "count": changed_count}


def tags_of(text):
    return sorted(TOKEN.findall(text or ""))


def has_translatable_text(text):
    """去掉控制符后是否还有需要翻译的自然语言。

    纯占位符（[name]、[page]、[config.version!t]、{i}! ）、纯符号/数字、或只剩单个字母
    （如 {#auto_page}A、{#file_time}%A, %B %d %Y, %H:%M 里的 strftime 格式）不需要翻译：
    机器翻译/大模型会对它们乱改（如把 [name] 翻成 [姓名]），直接原样返回最安全。
    """
    plain = TOKEN.sub("", text or "")
    if re.search(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", plain):
        return True
    return len(re.findall(r"[^\W\d_]", plain, re.UNICODE)) >= 2


def validate_translation(source, translated):
    """拒绝丢失或改动 Ren'Py 控制符/变量的译文。"""
    if not translated:
        return False
    return tags_of(source) == tags_of(translated)


def _escape(value):
    return (value.replace("\\", "\\\\").replace('"', '\\"')
            .replace("\n", "\\n").replace("\r", ""))


_FONT_REF = re.compile(r"[A-Za-z0-9_\-./ ]+\.(?:ttf|otf|ttc)", re.IGNORECASE)


def _font_key_variants(name):
    """生成 font_replacement_map 的候选键。

    Ren'Py 的 get_font 用「样式里写的字面量」做精确键 (fn, bold, italics)，
    既不自动补路径也不忽略大小写；而很多游戏只发布 .rpyc，字体名藏在编译态
    字符串里，磁盘文件名大小写还可能和脚本不同。因此每个字体都登记：
    字面量/相对路径、basename、扩展名大小写变体。
    """
    name = (name or "").strip().replace("\\", "/")
    low = name.lower()
    if not name or "emoji" in low or "mtool_cjk" in low:
        return set()
    out = set()
    for candidate in (name, os.path.basename(name)):
        stem, ext = os.path.splitext(candidate)
        out.add(candidate)
        out.add(stem + ext.lower())
        out.add(stem + ext.upper())
    return out


def _find_fonts(path):
    """收集游戏里所有可能被样式引用的字体名（明文脚本 + 编译脚本 + 磁盘文件）。"""
    game_dir = os.path.join(path, "game")
    if not os.path.isdir(game_dir):
        game_dir = path
    names = set(DEFAULT_FONTS)
    # 1) 明文 .rpy 里引号中的字体名
    for file in _rpy_files(path):
        try:
            text = open(file, "r", encoding="utf-8-sig", errors="replace").read()
        except Exception:
            continue
        for m in FONT_NAME.finditer(text):
            names.update(_font_key_variants(m.group(2)))
    # 2) 编译态 .rpyc 的字符串常量（很多游戏只发布 rpyc，没有 .rpy）
    for file in _rpyc_files(path):
        for s in _rpyc_unicode_strings(file):
            if len(s) > 300:
                continue
            for m in _FONT_REF.finditer(s):
                names.update(_font_key_variants(m.group(0)))
    # 3) 游戏目录实际存在的字体文件：相对路径 + basename + 大小写变体
    for file in glob.glob(os.path.join(game_dir, "**", "*"), recursive=True):
        if not file.lower().endswith((".ttf", ".otf", ".ttc")):
            continue
        rel = os.path.relpath(file, game_dir).replace("\\", "/")
        names.update(_font_key_variants(rel))
        names.update(_font_key_variants(os.path.basename(rel)))
    return sorted(n for n in names if n and not n.lower().startswith("fonts/mtool_cjk"))


def normalize_toggle_key(key):
    """把常用按键写法规范成 Ren'Py 可识别的 keysym。

    Ren'Py 的 config.keymap / screen key 需要 pygame 风格键名（K_F8、K_SPACE
    或单字符）；写成 "F8" 不会匹配任何按键事件。输入 f8 / F8 / K_F8 均得到 K_F8。
    """
    raw = str(key or "F8").strip()
    low = raw.lower()
    m = re.fullmatch(r"(?:k_)?f([1-9]|1[0-2])", low)
    if m:
        return "K_F" + m.group(1)
    aliases = {
        "enter": "K_RETURN", "return": "K_RETURN", "esc": "K_ESCAPE",
        "escape": "K_ESCAPE", "space": "K_SPACE", "spacebar": "K_SPACE",
        "tab": "K_TAB", "backspace": "K_BACKSPACE", "delete": "K_DELETE",
        "del": "K_DELETE", "insert": "K_INSERT", "home": "K_HOME",
        "end": "K_END", "pageup": "K_PAGEUP", "pagedown": "K_PAGEDOWN",
        "up": "K_UP", "down": "K_DOWN", "left": "K_LEFT", "right": "K_RIGHT",
    }
    if low in aliases:
        return aliases[low]
    if low.startswith("k_"):
        return "K_" + raw[2:]
    if "_" in raw:            # 已带修饰符的完整写法（如 shift_K_a）原样保留
        return raw
    if len(raw) == 1:         # 单字符按键
        return raw
    if re.fullmatch(r"[A-Za-z0-9]+", raw):
        return "K_" + raw.upper()
    return raw or "K_F8"


def _build_lang_rpy(lang, lang_toggle, toggle_key):
    """生成游戏内语言文件。lang_toggle 开启时附带一键切换快捷键与记忆逻辑。"""
    header = ("# Generated by MToolLocal. Delete this file to restore the original language.\n"
              "# 若要彻底还原：删除本文件、game/tl/%s 目录，以及 fonts/mtool_cjk.* 字体。\n" % lang)
    if not lang_toggle:
        return header + (
            "init 200 python:\n"
            '    config.language = "%s"\n' % lang
        )
    key = normalize_toggle_key(toggle_key)
    return header + (
        "init python:\n"
        '    _MTOOL_LANG = "%s"\n' % lang +
        '    _MTOOL_TOGGLE_KEY = "%s"\n\n' % key +
        "    def mtool_toggle_language():\n"
        "        # 用 persistent 标记作为唯一状态源，避免依赖 config.language 的读取时机\n"
        '        if getattr(persistent, "mtool_lang_original", False):\n'
        '            persistent.mtool_lang_original = False\n'
        "            renpy.change_language(_MTOOL_LANG)\n"
        '            renpy.notify("中文补丁")\n'
        "        else:\n"
        '            persistent.mtool_lang_original = True\n'
        "            renpy.change_language(None)\n"
        '            renpy.notify("原语言")\n\n'
        '    config.keymap["mtool_toggle_lang"] = [_MTOOL_TOGGLE_KEY]\n\n'
        "init 200 python:\n"
        "    # 尊重玩家上次按快捷键做出的选择，重启后依然保持\n"
        '    if getattr(persistent, "mtool_lang_original", False):\n'
        "        config.language = None\n"
        "    else:\n"
        "        config.language = _MTOOL_LANG\n\n"
        "# 常驻覆盖层：捕获快捷键，不影响任何界面\n"
        "screen mtool_lang_toggle():\n"
        '    key "mtool_toggle_lang" action Function(mtool_toggle_language)\n\n'
        "init 999 python:\n"
        '    if "mtool_lang_toggle" not in config.overlay_screens:\n'
        '        config.overlay_screens.append("mtool_lang_toggle")\n'
    )


def _build_fonts_lines(path, lang, rel_font, font_size, font_size_offset,
                       choice_font_size):
    """生成 fonts.rpy 内容：字体替换映射 + 中文字号。"""
    flines = [
        "# Generated by MToolLocal. Font override for the patched language.",
        "translate %s python:" % lang,
        '    gui.text_font = "%s"' % rel_font,
        '    gui.name_text_font = "%s"' % rel_font,
        '    gui.interface_text_font = "%s"' % rel_font,
        '    gui.button_text_font = "%s"' % rel_font,
        '    gui.glyph_font = "%s"' % rel_font,
    ]
    # 所有可能被样式引用的字体都映射到中文字体，覆盖 .rpy / .rpyc / 磁盘字体文件，
    # 并按 (名称, bold, italic) 精确枚举 —— Ren'Py 的 get_font 不做模糊匹配。
    for name in _find_fonts(path):
        for bold in (True, False):
            for italic in (True, False):
                flines.append(
                    '    config.font_replacement_map[(%r, %s, %s)] = '
                    '("%s", %s, %s)' %
                    (name, bold, italic, rel_font, bold, italic)
                )
    # 中文字号：绝对值覆盖正文/界面/按钮/输入/标题等文本。
    # 注意不含 name_text_size —— 角色名保留游戏原始默认字号，不要动。
    size_vars = [
        "text_size", "interface_text_size",
        "button_text_size", "input_text_size", "label_text_size"
    ]
    if font_size:
        for var in size_vars:
            flines.extend([
                "    try:",
                "        gui.%s = %d" % (var, int(font_size)),
                "    except Exception:",
                "        pass"
            ])
        flines.extend([
            "    try:",
            "        style.default.size = %d" % int(font_size),
            "    except Exception:",
            "        pass"
        ])
    # 对话选择框（菜单选项按钮）：独立字号，单独可调
    if choice_font_size:
        flines.extend([
            "    try:",
            "        gui.choice_button_text_size = %d" % int(choice_font_size),
            "    except Exception:",
            "        pass"
        ])
    # 相对偏移：在绝对字号基础上再做微调（可正可负）；同样不动角色名与选择框
    if font_size_offset:
        for var in size_vars:
            flines.extend([
                "    try:",
                "        gui.%s = gui.%s + %d" % (var, var, int(font_size_offset)),
                "    except Exception:",
                "        pass"
            ])
        flines.extend([
            "    try:",
            "        style.default.size = style.default.size + %d" % int(font_size_offset),
            "    except Exception:",
            "        pass"
        ])
    return flines


def write_fonts_rpy(path, lang="schinese", font_path=None,
                    font_size=28, font_size_offset=0, choice_font_size=28):
    """只重建 game/tl/<lang>/fonts.rpy（分发字体 + 字体映射 + 字号），不触碰译文。

    单独抽出来是为了在工具升级字体识别逻辑后，能只刷新字体补丁而不重写
    strings.rpy。写前备份旧 fonts.rpy，并删除同名 .rpyc 强制 Ren'Py 重新编译。
    """
    if not os.path.isdir(path):
        raise ValueError("游戏目录不存在")
    game_dir = os.path.join(path, "game")
    if not os.path.isdir(game_dir):
        game_dir = path
    src_font = font_path or default_font_path()
    if not src_font or not os.path.isfile(src_font):
        return None
    ext = os.path.splitext(src_font)[1].lower() or ".ttf"
    font_name = "mtool_cjk" + ext
    fonts_dir = os.path.join(game_dir, "fonts")
    os.makedirs(fonts_dir, exist_ok=True)
    target_font = os.path.join(fonts_dir, font_name)
    if os.path.abspath(src_font) != os.path.abspath(target_font):
        shutil.copy2(src_font, target_font)
    rel_font = "fonts/" + font_name
    tl_dir = os.path.join(game_dir, "tl", lang)
    os.makedirs(tl_dir, exist_ok=True)
    font_file = os.path.join(tl_dir, "fonts.rpy")
    if os.path.exists(font_file):
        shutil.copy2(font_file, font_file + ".bak." + str(int(time.time())))
    lines = _build_fonts_lines(path, lang, rel_font, font_size,
                               font_size_offset, choice_font_size)
    with open(font_file, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    rpyc = font_file + "c"
    if os.path.exists(rpyc):
        os.remove(rpyc)
    return font_file


def apply_patch(path, items, lang="schinese", font_path=None,
                font_size=28, font_size_offset=0, choice_font_size=28,
                force_language=True, wrap_ui_strings=True,
                lang_toggle=False, lang_toggle_key="F8",
                translate_names=True):
    """写入 Ren'Py 译文补丁 + 语言切换 + 字体映射；可选自动包裹界面字符串。
    font_size 为中文字号绝对值（默认 28），覆盖正文/界面/按钮等文本；
    font_size_offset 在此基础上再做相对微调。
    choice_font_size 为对话选择框（菜单选项按钮）的独立字号。
    角色名（gui.name_text_size）保持游戏原始默认字号，不写入、不随偏移改动。
    lang_toggle 开启时，在语言文件里加入一键切换快捷键（游戏内使用，完全离线）。
    translate_names=False 时角色名保留 _() 包裹，但不写进 strings.rpy（显示原文）。"""
    if not os.path.isdir(path):
        raise ValueError("游戏目录不存在")
    game_dir = os.path.join(path, "game")
    if not os.path.isdir(game_dir):
        game_dir = path
    tl_dir = os.path.join(game_dir, "tl", lang)
    os.makedirs(tl_dir, exist_ok=True)

    written = []
    wrap_result = {"files": [], "count": 0}

    # 0) 先把裸界面字符串包上 _()，否则 strings 块对它们无效
    if wrap_ui_strings:
        wrap_result = _wrap_ui_strings(path, items)

    # 1) 字符串翻译：对白、_()、菜单、界面文本都走这个块
    strings_file = os.path.join(tl_dir, "strings.rpy")
    if os.path.exists(strings_file):
        shutil.copy2(strings_file, strings_file + ".bak." + str(int(time.time())))
    lines = [
        "# Generated by MToolLocal. Delete this file to restore original text.",
        "translate %s strings:" % lang
    ]
    count = 0
    skipped = 0
    names_skipped = 0
    emitted = set()  # 兜底：strings 块里同一 old 只能出现一次，否则 Ren'Py 启动报错
    duplicate = 0
    for item in items:
        src = item.get("text", "") if isinstance(item, dict) else str(item)
        dst = item.get("translation", "") if isinstance(item, dict) else ""
        if not src or not dst:
            continue
        # 不翻译角色名：保留 _() 包裹（上面 wrap 步骤照做），但不写 old/new，
        # Ren'Py 找不到对应译文就会回退显示原文。
        if (not translate_names and isinstance(item, dict)
                and item.get("kind") == "character"):
            names_skipped += 1
            continue
        if not validate_translation(src, dst):
            skipped += 1
            continue
        if src in emitted:
            duplicate += 1
            continue
        emitted.add(src)
        lines.append('    old "%s"' % _escape(src))
        lines.append('    new "%s"' % _escape(dst))
        count += 1
    if count == 0:
        lines.append("    # 没有有效译文")
    with open(strings_file, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    written.append(strings_file)

    # 2) 语言切换
    lang_file = os.path.join(game_dir, "mtool_local_lang.rpy")
    if force_language:
        if os.path.exists(lang_file):
            shutil.copy2(lang_file, lang_file + ".bak." + str(int(time.time())))
        with open(lang_file, "w", encoding="utf-8") as f:
            f.write(_build_lang_rpy(lang, lang_toggle, lang_toggle_key))
        written.append(lang_file)
    elif os.path.exists(lang_file):
        os.remove(lang_file)

    # 3) 字体：固定使用系统微软雅黑（默认），保留原扩展名
    font_file = write_fonts_rpy(path, lang, font_path=font_path,
                                font_size=font_size, font_size_offset=font_size_offset,
                                choice_font_size=choice_font_size)
    if font_file:
        written.append(font_file)

    return {
        "ok": True, "files": written, "count": count,
        "skipped": skipped, "duplicate": duplicate,
        "names_skipped": names_skipped,
        "wrapped": wrap_result
    }
