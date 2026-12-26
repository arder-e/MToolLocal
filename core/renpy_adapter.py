import ast
import glob
import io
import json
import os
import pickletools
import re
import shutil
import time
import warnings
import zlib

try:
    from .config import default_font_path
except Exception:  # 允许作为独立模块导入
    def default_font_path():
        return ""

# Ren'Py 的 strings 块只对：对白、_() 包裹的字符串、菜单选项生效。
# screen 中裸写的 text/textbutton/label 字符串不会被翻译，必须先包上 _()。
# 所有字符串字面量都按「反斜杠转义」规则匹配：\\. 先把 \" \' \\ 等转义对整体吃掉，
# 否则含转义引号的文本（如 "considered \"non-canon\""、"\"Cheats\" section"）会被截断。
# 对白行：「说话人 "文本"」。有些游戏脚本省略说话人与引号之间的空格（如 mc"It's okay..."），
# 所以说话人后的空白可有可无；尾部允许 (multiple=2) 之类的参数、with/if/id 等修饰和注释。
SAY_LINE = re.compile(
    r'^\s*(?:[A-Za-z_][\w\[\]\.]*\s*)?(["\'])((?:\\.|(?!\1)[^\\\n]){2,500})\1'
    r'(?:\s*\([^()]*\))?'
    r'(?:\s+(?:id|if|from|with|at|behind|as|nointeract)\b.*)?'
    r'\s*(?:#.*)?$'
)
UNDERSCORE_STRING = re.compile(r'(?<![\w])_{1,2}\(\s*(["\'])((?:\\.|(?!\1)[^\\\n]){2,500})\1\s*\)')
# 菜单选项："caption": 或带参数形式 "caption"(wt="补全提示"):（参数里 wt 的文本需另外包裹）
MENU_LINE = re.compile(
    r'^\s*(["\'])((?:\\.|(?!\1)[^\\\n]){1,400})\1\s*(?:\((.*)\))?\s*:\s*(?:#.*)?$')
MENU_WT = re.compile(r'\bwt\s*=\s*(["\'])((?:\\.|(?!\1)[^\\\n]){1,400})\1')
UI_LINE = re.compile(r'^\s*(text|textbutton|label|button)\s+(["\'])((?:\\.|(?!\2)[^\\\n]){1,400})\2')
# 括号包裹的界面文本：textbutton ("Restore Default") action ...
PAREN_UI_LINE = re.compile(
    r'^\s*(text|textbutton|label|button)\s+\(\s*(["\'])((?:\\.|(?!\2)[^\\\n]){1,400})\2\s*\)')
# screen 的 tooltip 属性：可以独占一行，也可以接在 textbutton 行尾（如 ... tooltip "说明文本"）
TOOLTIP_LITERAL = re.compile(r'\btooltip\s+(["\'])((?:\\.|(?!\1)[^\\\n]){1,400})\1')
# show text "字幕文字"（Text 显示对象，Ren'Py 不会自动翻译）
SHOW_TEXT_LINE = re.compile(r'^\s*show\s+text\s+(["\'])((?:\\.|(?!\1)[^\\\n]){1,400})\1')
# 菜单悬停提示：default tt = Tooltip("...") / hovered tt.Action("..." + If(..., "提示", ""))
TIP_CALL = re.compile(r'\b(?:Tooltip|tt\.Action)\s*\(')
# 输入框提示：$ name = renpy.input("...")；call_screen(..., prompt="...")
INPUT_CALL = re.compile(r'\brenpy\.input\(\s*(["\'])((?:\\.|(?!\1)[^\\\n]){1,400})\1')
PROMPT_KWARG = re.compile(r'\bprompt\s*=\s*(["\'])((?:\\.|(?!\1)[^\\\n]){1,400})\1')
CONFIRM_CALL = re.compile(r'\bConfirm\(\s*(["\'])((?:\\.|(?!\1)[^\\\n]){1,400})\1')
# 任务/POI 名称等数据文本（之后由任务界面按变量名插值显示，需要赋值时就翻译好）
TASK_DATA_CALL = re.compile(
    r'^\s*\$\s*(?:task_addnew|task_addfuturetask|task_addpoi)\(\s*'
    r'(["\'])((?:\\.|(?!\1)[^\\\n]){2,400})\1(?=\s*[,)])')
VSTAT_ASSIGN = re.compile(
    r'^\s*\$\s*v_stats_(?:task|poi|future_tasks)_\d+\s*=\s*'
    r'(["\'])((?:\\.|(?!\1)[^\\\n]){2,400})\1\s*(?:#.*)?$')
_STR_LITERAL = re.compile(r'(["\'])((?:\\.|(?!\1)[^\\\n]){1,400})\1')
# 函数调用里的可见提示：renpy.notify("...") / renpy.notify(_("..."))
NOTIFY_CALL = re.compile(
    r"""\brenpy\.notify\(\s*(?:_\(\s*)?(["'])((?:\\.|(?!\1)[^\\\n]){1,300})\1""")
CHARACTER_NAME = re.compile(r'\bCharacter\(\s*(["\'])((?:\\.|(?!\1)[^\\\n]){1,400})\1')
# 已被工具/脚本包裹过的角色名 Character(_("Name"), ...)：
# 若不单独识别，会被 UNDERSCORE_STRING 当成普通 _() 字符串，导致“不翻译角色名”失效。
CHARACTER_WRAPPED_NAME = re.compile(
    r'\bCharacter\(\s*_\(\s*(["\'])((?:\\.|(?!\1)[^\\\n]){1,400})\1\s*\)')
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

_PREFIX = re.compile(r'^\s*([A-Za-z_][\w\[\]\.]*)')

KIND_LABEL = {
    "say": "对白",
    "string": "_() 字符串",
    "menu": "菜单选项",
    "ui": "界面文本(需包裹)",
    "menu_tip": "选项提示(需包裹)",
    "tip": "提示框/悬停(需包裹)",
    "input": "输入框提示(需包裹)",
    "data": "任务/数据文本(需包裹)",
    "data_field": "数据文本(面板/字典)",
    "character": "角色名(需包裹)",
    "notify": "通知/提示(运行时)",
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
    从编译态 .rpyc 里安全提取字符串常量，无需运行游戏。

    Ren'Py 7/8 的 .rpyc 是 RENPY RPC2 头 + zlib 压缩的 pickle。这里不再按字节猜
    opcode（遇到长度/整数里的 0x8c 会错位，产生截断的代码碎片），而是用标准库
    pickletools.genops 按 pickle 协议逐条解析 opcode —— 只取值不执行，兼容协议 2~5。
    提取内容包括对白字符串、Python 块源码（用于发现 renpy.notify("...")）等。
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
    seen = set()
    try:
        for _op, arg, _pos in pickletools.genops(io.BytesIO(raw)):
            if isinstance(arg, str):
                text = arg
            elif isinstance(arg, (bytes, bytearray)):
                try:
                    text = bytes(arg).decode("utf-8")
                except Exception:
                    continue
            else:
                continue
            if not text or text in seen:
                continue
            seen.add(text)
            out.append(text)
    except Exception:
        # pickle 尾部损坏时尽量保留已解析出的字符串
        pass
    return out


# ---------- .rpyc 编译脚本的「可见文本」判定 ----------
# rpyc 里混着两类字符串：脚本/界面里显示给玩家的文本（对白、选项、界面文字、任务名……）
# 和 Python 源码/参数等代码字符串。旧版靠「语句关键字开头」「以括号引号开头」「单个词」等
# 规则做排除，结果误杀了很多真实文本：
#   - "If ..." / "With ..." / "For ..." / "While ..." / "Show ..." / "Stop ..." / "Call ..." /
#     "From ..." / "Play ..." / "Hide ..." 开头的对白和选项（被当成 Ren'Py 语句关键字）
#   - "[Mom()]! ..." 这类占位符开头、"{size=-6}*Whispering* ..." 这类标签开头、
#     "(As Dylan) ..." 这类括号开头的选项、'"..."' / "'Cause ..." 这类引号开头的对白
#   - "*Sigh*" / "*MOAN*" 这类拟声单字、单字选项 "Yes/No/Continue/Admit/Stay/Stop"、
#     含换行的多行对白（"xx\n{nar}She said...{/nar}"）、超过 400 字的长段落
# 这些都会导致游戏里残留英文。现在改为「只排除明显是代码的形态，其余一律保留」：
# 多提取几条代码常量至多是 strings 块多几条永远用不到的条目，无显示影响；漏提取则必定残留英文。
_RPYC_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".ogg", ".wav", ".mp3", ".webm", ".avi",
              ".ttf", ".otf", ".ttc", ".rpy", ".rpyc", ".rpa", ".rpym", ".rpt")
# 小写开头的语句关键字才过滤（区分大小写）：对白 "If ..." "Show ..." "Stop ..." 首字母大写，
# 不能被当成语句；真正编译进 rpyc 的语句片段（"stop bgs fadeout 1.0"）是小写开头。
_RPYC_STMT = re.compile(
    r'^(?:play|stop|queue|scene|show|hide|with|window|camera|layer|transform|screen|label|menu|'
    r'if|elif|else|while|for|return|jump|call|init|define|default|style|set|python|pass|pause|'
    r'class|def|import|from|try|except|finally|raise|assert|del|global|nonlocal|yield|async|await|'
    r'exec|print)\b')
# 代码痕迹（函数调用/属性访问/等号比较/资源路径）——出现在句子里也几乎不可能是对白
_RPYC_CODE_MARK = re.compile(
    r'(?:Dissolve|Fade|SetVariable|SetScreenVariable|SetField|SetDict|ToggleSetMembership|Function|'
    r'Jump|Call|Show|Hide|ShowMenu|SelectedIf|RemoveFromDict|AddToSet|GenerateFsFile|FileAction|'
    r'FileScreenshot|FileTime|FilePageNameInputValue|Preference|FieldValue|ColorPicker|'
    r'DynamicDisplayable|IncrementVariable|AlphaMask|Frame|Transform|TintMatrix|Borders|Pixellate|'
    r'ModPref|ModNav|ModHelp|At|Text|Image|Fixed|Vpgrid|Viewport|Window|Button|ConditionSwitch|'
    r'SnowBlossom|AlphaDissolve|ImageDissolve)\('
    r'|random\.|renpy\.|persistent\.|store\.|config\.|gui\.| == | != |/[a-z_]+\.(?:webp|png|jpg|jpeg|ogg|mp3|wav)'
    r'|(?i:/.(?:png|jpg|jpeg|webp|ogg|wav|mp3|webm|ttf|otf|ttc|rpy|rpyc|rpa)/b)'
    r'|\.[A-Za-z_]\w*\(')
_RPYC_CODE_CALL = re.compile(r'^[A-Za-z_][\w\.]*\([^\n]*\)$')   # SetScreenVariable("x", "y") / Frame(...)
_RPYC_ASSIGN = re.compile(r'^[A-Za-z_][\w\.\[\]\'"]*\s*(?:[+\-*/]?=)(?!=)')
_RPYC_NUMBER = re.compile(r'^[\s\d\.,\(\)\-]+$')                 # 纯数值 / 坐标元组 (0.5, 0.5)
_RPYC_CODE_LINE = re.compile(                                     # 多行块里任意一行像代码就判为代码
    r'^\s*(?:def |class |import |from |for |while |if |elif |else\s*:|try\s*:|except|finally|'
    r'return\b|raise |assert |@|\$|[A-Za-z_][\w\.]*\s*(?:[+\-*/]?=)(?!=)|[A-Za-z_][\w\.]*\()')
_RPYC_TAG_STRIP = re.compile(r"\[[^\[\]]*\]|\{[^{}]*\}")
_RPYC_CJK = re.compile(r"[\u3000-\u9fff\uac00-\ud7af]")
# 撇号/所有格（Don't / it's / girls' / ]'s），不算引号
_RPYC_APOSTROPHE = re.compile(
    r"(?<=[A-Za-z])'(?=[A-Za-z])|\]'s\b|'s\b|(?<=[A-Za-z])'(?=\s|$|[.,!?;:])|'(?=[A-Za-z])")
# 编译元数据/类名等被 pickle 记成字符串的代码词（纯大写单词另按长度限制）
_RPYC_CODE_WORDS = set("""
ArgumentInfo Button Default Define DismissBehavior EarlyPython False Grid If Image Init Input Jump Label Menu
MultiBox NearRect None Null OnEvent Parameter Pass PyCode PyExpr Python RawBlock RawMultipurpose RawOn RawRepeat
Return RevertableDict SLBlock SLDefault SLDisplayable SLFor SLIf SLPython SLScreen SLTransclude SLUse Say Scene
Screen Signature Style Text Timer Transform True UserStatement While Window With RevertableList RevertableSet
Object Store Action Displayable Container Viewport Vbox Hbox Fixed Frame Bar Slider TextButton ImageButton
MouseTooltip Drag DragGroup Character DynamicCharacter ADVCharacter NVLCharacter
Show Hide Call Down
""".split())


def _rpyc_words(s):
    # 允许单字母词（I / a），否则 "I know." "May I?" 这种短对白会被当成「只有 1 个词」误杀
    return re.findall(r"[^\W\d_]+", _RPYC_TAG_STRIP.sub(" ", s))


def _rpyc_forbidden(clean, digits_ok=False):
    """clean 里是否带代码痕迹：数字、下划线标识符、空白包夹的算术/比较符、函数调用、属性访问、残留引号。
    digits_ok=True 用于占位符/括号/引号开头的对白与选项：正文里的数字（Part 2、24/7）是正常文本，
    不应当成代码，否则 "[game_title_short] Part 2 needs ..." 这类整句会被误丢。"""
    pat = r'\w+\(|\s[*/+\-<>=]\s|==|!=|<=|>=|\.[A-Za-z_]'
    if not digits_ok:
        pat = r'\d|_|' + pat
    else:
        pat = r'_|' + pat
    if re.search(pat, clean):
        return True
    if re.search(r'"\s*:\s*["\'{\[]|"\s*[,)}\]]|"\s+"', clean):
        return True                      # 字典/列表式引号结构
    return "'" in _RPYC_APOSTROPHE.sub("", clean)


def _rpyc_token_visible(t):
    """无空格单 token：拟声（*Sigh*）、占位符单句（[Mom()]!）、首字母大写的单词选项/按钮（Yes/Stay/Continue）。"""
    if re.match(r'^[A-Za-z_]\w*\.[A-Za-z_]', t):
        return False                     # 属性链/对象访问：awammp.awam1
    if any(ch in t for ch in "[]{}"):
        if re.match(r"^[A-Za-z]?['\"]", t):
            return False                 # f"..." / u'...' 这类带前缀的字面量
        if '"' in t or "'" in t:
            return False
        if _RPYC_CODE_MARK.search(t) or _RPYC_CODE_CALL.match(t):
            return False
        return bool(re.search(r"[^\W\d_]{2,}", t))
    if "_" in t or any(ch.isdigit() for ch in t):
        return False
    alpha = "".join(re.findall(r"[^\W\d_]", t))
    if not alpha:
        return False
    if len(alpha) == 1:
        # "I..." / "I?" / "A..." 这类单字母 + 省略号/问号的犹豫对白
        return t[0] in "IA" and len(t) >= 2 and bool(re.fullmatch(r"[IA][?!.…]+", t))
    # 纯单词（可带撇号/连字符/句末标点）：Yes / Stay / *Sigh* / Touché. / Mmm-hmm.
    if re.fullmatch(r"[*~]?[^\W\d_]+(?:['\-][^\W\d_]+)*(?:[*!?.…~]+)?", t):
        if t[0] in "*~":
            return True
        if alpha.isupper():
            # 全大写：带感叹/省略号的是喊叫（SICK! / YES! / OK...），否则仅接受 2~3 字母（OK/TV/LOL），
            # 排除 DADSET / H / S / V 这类标识符和按键名
            has_punct = bool(re.search(r"[*!?.…~]+\s*$", t))
            return has_punct or 2 <= len(alpha) <= 3
        return t[0].isupper() and t not in _RPYC_CODE_WORDS
    # 词内带标点的口语（H...hello? / Wha—uh... / D... Deal! / I-I...）：至少两个字母段
    if re.fullmatch(r"[^\W\d_]+(?:[.…,!?'\-—]+[^\W\d_]*)+", t):
        segs = re.findall(r"[^\W\d_]+", t)
        if len(segs) >= 2:
            if segs[0] == "I":
                return True
            if segs[0][0].isupper() and segs[0] not in _RPYC_CODE_WORDS:
                return True
    return False


def _rpyc_multiline_visible(t):
    lines = [ln for ln in t.replace("\r", "").split("\n") if ln.strip()]
    if not lines:
        return False
    for ln in lines:
        if _RPYC_CODE_LINE.match(ln) or _RPYC_CODE_MARK.search(ln):
            return False
    return len(_rpyc_words(t)) >= 2


def _rpyc_paren_visible(t):
    """'(' 开头：只接受选项前缀 "(As Dylan) ..." / 内心独白 "(It's not safe ...)"，排除元组/表达式。"""
    body = t[1:].strip()
    if not body or body[0] in "([{\"'0123456789.-+":
        return False
    clean = _RPYC_TAG_STRIP.sub(" ", t)
    if _rpyc_forbidden(clean, digits_ok=True):
        return False
    if re.search(r"\b(?:gui|persistent|renpy|config|store|style)\b", clean):
        return False
    return len(_rpyc_words(clean)) >= 2


def _rpyc_bracket_visible(t):
    """'[' 开头：占位符开头的对白（"[Mom()]! What the..."）；排除列表字面量。"""
    if re.match(r"^\[\s*[\"'\d\[]", t):
        return False                     # ["a", "b"] / [1, 2] / [[...]] 列表字面量
    clean = _RPYC_TAG_STRIP.sub(" ", t)
    if _rpyc_forbidden(clean, digits_ok=True):
        return False
    if len(_rpyc_words(clean)) >= 2:
        return True
    if bool(re.match(r"^\[[A-Za-z_]\w*(?:\([^\[\]\"]*\))?\].\S", t)) and bool(re.search(r"[^\W\d_]{2,}", t)):
        return True
    return False


def _rpyc_brace_visible(t):
    """'{' 开头：只接受 Ren'Py 文本标签（{i} / {size=-6} / {color=...} / {#NC} / {/i}），排除字典字面量。"""
    if re.match(r"^\{\s*[\"'\d]", t) or re.match(r"^\{\s*\w+\s*:", t):
        return False
    if not re.match(r"^\{(?:/|#|[a-z]+(?:=|}))", t):
        return False
    clean = _RPYC_TAG_STRIP.sub(" ", t)
    if _RPYC_CODE_MARK.search(clean):
        return False
    return len(_rpyc_words(clean)) >= 1


def _rpyc_quoted_visible(t):
    """'"' / "'" 开头：引号开头的对白或带引号的选项名；排除代码字面量。"""
    q = t[0]
    body = t
    if len(t) >= 2 and t[-1] == q:
        body = t[1:-1]
    elif q == '"':
        body = t[1:]
    if not body.strip():
        return False
    if _RPYC_CODE_MARK.search(body):
        return False
    # 引号没在末尾闭合、且引号后紧跟 in/and/or/not 的，是 Python 成员判断（"all" in tmp["men"]），不是对白
    if re.search(r'"\s+(?:in|not\s+in|and|or)\b', body):
        return False
    if " " not in body:
        if any(ch in body for ch in "_[]{}!()"):
            return False
        return _rpyc_token_visible(body.strip())
    clean = _RPYC_TAG_STRIP.sub(" ", body)
    if _rpyc_forbidden(clean, digits_ok=True):
        return False
    return len(_rpyc_words(clean)) >= 2


def _rpyc_visible_text(s):
    """判断 rpyc 里的一个字符串常量是否可能是玩家可见文本（对白/选项/界面文案）。"""
    if not isinstance(s, str):
        return False
    if len(s) < 2 or len(s) > 1500:
        return False
    t = s.strip()
    if not t:
        return False
    low = t.lower()
    if "://" in low or any(ext in low for ext in _RPYC_EXTS):
        return False
    if not _readable_text(s):
        return False
    if t[0] == "{" and re.match(r"^\{\s*[\"']", t):
        return False                     # 多行字典字面量
    if "\n" in t or "\r" in t:
        return _rpyc_multiline_visible(t)
    if _RPYC_STMT.match(t):
        return False
    # Character(_("Dylan"), ...) / DynamicCharacter(...) 这类角色定义表达式本身不是可见文本；
    # 角色名由 _rpyc_character_names 单独收集，整行表达式提取出来只会变成 "角色(...)" 之类的垃圾条目
    if re.match(r"^(?:Character|DynamicCharacter|ADVCharacter|NVLCharacter)\s*_?\s*\(", t):
        return False
    if _RPYC_CODE_MARK.search(t):
        return False
    if _RPYC_CODE_CALL.match(t) or _RPYC_ASSIGN.match(t):
        return False
    if re.match(r"^(?:not|and|or)\b", t):
        return False
    if re.search(r"\b(?:is|is not)\s+(?:True|False|None)\b", t):
        return False
    if _RPYC_NUMBER.match(t):
        return False
    c = t[0]
    if c == "(":
        return _rpyc_paren_visible(t)
    if c == "[":
        return _rpyc_bracket_visible(t)
    if c == "{":
        return _rpyc_brace_visible(t)
    if c in "\"'":
        return _rpyc_quoted_visible(t)
    if " " not in t and "\t" not in t:
        return _rpyc_token_visible(t)
    if _RPYC_CJK.search(t):
        return True
    n = len(_rpyc_words(t))
    if n >= 2:
        return True
    # 只有一个多字母词 + 句末标点也算对白（如 "Your [father()]..." 去掉占位符后只剩一个词）
    return n >= 1 and bool(re.search(r"[.?!…。！？]", t))


def _rpyc_character_names(path):
    """从编译脚本里收集 Character(_("Name")|"Name", ...) 定义的角色名，供「不翻译角色名」识别。"""
    names = set()
    pat = re.compile(r"""\bCharacter\s*\(\s*(?:_\(\s*)?(["'])((?:\\.|(?!\1)[^\\\n]){1,80})\1""")
    for file in _rpyc_files(path):
        for chunk in _rpyc_unicode_strings(file):
            if "Character" not in chunk:
                continue
            for m in pat.finditer(chunk):
                names.add(m.group(2).replace('\\"', '"').replace("\\'", "'"))
    return names


# 游戏源码里作者用 _("...") / _('...') 明确标记为可翻译的字符串。
# 编译进 .rpyc 后它们可能整段就是 `_("Start")`，也可能嵌在更大的表达式里
# （如 Scene(..., name=_("Sauna with Ellie")) / FileTime(format=_("...")) / ModPref(_("Interface"), ...)），
# 必须从任意 rpyc 字符串块里把所有 _("...") 字面量抠出来，否则主菜单、设置、画廊等界面会残留英文。
_RPYC_MARKED = re.compile(
    r'(?<![\w])_\(\s*(["\'])((?:\\.|(?!\1)[^\\])*?)\1\s*\)', re.S)


def _rpyc_marked_ok(text):
    """作者用 _() 显式标记的字符串：基本都保留，只跳过空串、路径、不可读/超长内容。"""
    if not text:
        return False
    t = text.strip()
    if not t or len(t) > 1500:
        return False
    low = t.lower()
    if "://" in low or any(ext in low for ext in _RPYC_EXTS):
        return False
    if not _readable_text(text):
        return False
    return bool(re.search(r"[^\W\d_]", t))


def extract_rpyc(path):
    """
    从 .rpyc 编译脚本静态提取对白/选项/界面文本 —— 解决「只有编译态脚本、无明文」且
    「不想把游戏过一遍」的场景。返回与 extract() 相同的 item 结构。
    """
    result = []
    seen = set()
    names = _rpyc_character_names(path)

    def add(text, rel):
        if not text:
            return
        sig = text if "{#" not in text else ("tag", rel, text)
        if sig in seen:
            return
        seen.add(sig)
        kind = "character" if text in names else "say"
        result.append({
            "file": rel, "line": 0, "text": text, "kind": kind,
            "kind_label": KIND_LABEL.get(kind, kind), "needs_wrap": False,
            "source": "rpyc", "key": "rpyc:%s" % rel
        })

    for file in _rpyc_files(path):
        if os.path.exists(file[:-1]):
            continue  # 有同名明文 .rpy，已被 extract() 按行精确扫描，不再从编译态重复推断
        rel = os.path.relpath(file, path)
        for raw in _rpyc_unicode_strings(file):
            marked = list(_RPYC_MARKED.finditer(raw))
            if marked:
                # 块里带有 _("...")：它是 PyExpr/代码源码，只取标记过的字面量（其余是代码）
                for m in marked:
                    txt = _unescape_literal(m.group(2))
                    if _rpyc_marked_ok(txt):
                        add(txt, rel)
                continue
            text = raw.replace('\\"', '"').replace("\\'", "'")
            if _rpyc_visible_text(text):
                add(text, rel)
    return result


def _unescape_literal(raw):
    """把脚本里的字符串字面量转成真实文本；失败时退回手工去转义。"""
    raw = raw or ""
    for quote in ('"', "'"):
        try:
            # 游戏脚本里可能有 \/ 等非标准转义，literal_eval 会打印 SyntaxWarning，
            # 静默处理即可（失败时下面的手工去转义兜底）。
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                warnings.simplefilter("ignore", DeprecationWarning)
                value = ast.literal_eval(quote + raw + quote)
            if isinstance(value, str):
                return value
        except Exception:
            pass
    return raw.replace('\\"', '"').replace("\\'", "'").replace("\\n", "\n")


def _notify_from_text(content):
    """从脚本源码文本里找 renpy.notify("...") 的字面量参数。

    返回 [(text, is_prefix)]：当字面量后面紧跟 "+"（如 renpy.notify("Task added: "+name)）
    时 is_prefix=True —— 运行时消息 = 前缀译文 + 变量内容，需要在运行时按前缀匹配替换。
    """
    out = []
    src = content or ""
    for m in NOTIFY_CALL.finditer(src):
        text = _unescape_literal(m.group(2))
        if _valid_text(text):
            rest = src[m.end():].lstrip()
            out.append((text, rest.startswith("+")))
    return out


def _collect_notify_items(path):
    """收集 renpy.notify("...") 提示文本（明文脚本 + .rpyc 里的 Python 块）。

    这类字符串不是对白、也不一定被 _() 包裹，写进 strings 块不会生效；
    在 apply_patch 里会生成运行时映射（mtool_local_notify.rpy）在调用处替换。
    """
    items = []
    seen = set()
    seen_files = set()

    def add(text, is_prefix, rel, source):
        if text in seen:
            return
        seen.add(text)
        it = {
            "file": rel, "line": 0, "text": text, "kind": "notify",
            "kind_label": KIND_LABEL["notify"], "needs_wrap": False,
            "source": source, "key": "notify:%s:%s" % (rel, text[:40])
        }
        if is_prefix:
            it["prefix"] = True   # 运行时按前缀匹配：译文前缀 + 剩余文本
        items.append(it)

    # 1) 明文 .rpy
    for file in _rpy_files(path):
        seen_files.add(os.path.abspath(file))
        try:
            content = open(file, "r", encoding="utf-8-sig", errors="replace").read()
        except Exception:
            continue
        rel = os.path.relpath(file, path)
        for text, is_prefix in _notify_from_text(content):
            add(text, is_prefix, rel, "rpy")
    # 2) .rpyc（只有编译脚本的游戏，如 engine/battle/char_story.rpyc）
    for file in _rpyc_files(path):
        if os.path.abspath(file) in seen_files:
            continue  # 同名 .rpy 已扫描过，避免重复
        rel = os.path.relpath(file, path)
        for chunk in _rpyc_unicode_strings(file):
            if "renpy.notify(" not in chunk:
                continue
            for text, is_prefix in _notify_from_text(chunk):
                add(text, is_prefix, rel, "rpyc")
    return items


def _split_comment(line):
    """拆成 (代码部分, # 注释部分)：忽略引号内的 #，正确处理反斜杠转义。"""
    i = 0
    n = len(line)
    quote = None
    while i < n:
        c = line[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        else:
            if c in "\"'":
                quote = c
            elif c == "#":
                return line[:i], line[i:]
        i += 1
    return line, ""


def _call_args_span(text, open_idx):
    """从 '(' 位置开始找配对的 ')'，返回括号内部文本；不配对则返回 None。"""
    depth = 0
    quote = None
    i = open_idx
    n = len(text)
    while i < n:
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        else:
            if c in "\"'":
                quote = c
            elif c in "([{":
                depth += 1
            elif c in ")]}":
                depth -= 1
                if depth == 0:
                    return text[open_idx + 1:i]
        i += 1
    return None


def _split_top_level_args(s):
    """按顶层逗号拆分调用参数（忽略引号/括号内的逗号）。"""
    out = []
    depth = 0
    quote = None
    last = 0
    i = 0
    while i < len(s):
        c = s[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        else:
            if c in "\"'":
                quote = c
            elif c in "([{":
                depth += 1
            elif c in ")]}":
                depth = max(0, depth - 1)
            elif c == "," and depth == 0:
                out.append(s[last:i])
                last = i + 1
        i += 1
    out.append(s[last:])
    return out


# 任务/POI 名称经常写成字符串拼接：
#   $ task_addnew("Go and see " + a_name + " at her place of work", 3)
#   $ v_stats_task_3 = "Help " + b_name + " steal supplies from the Art School"
# 这类字面量片段同样是玩家可见文本，需要逐段包 _() 才能翻译。
_TASK_CALL_HEAD = re.compile(
    r'^\s*\$\s*(?:task_addnew|task_addfuturetask|task_addpoi)\s*\(')
_VSTAT_HEAD = re.compile(r'^\s*\$\s*v_stats_(?:task|poi|future_tasks)_\d+\s*=\s*')


def _concat_literal_matches(s, is_vstat=False, require_concat=False):
    """找出 s 中属于 '+' 拼接链的字符串字面量（排除比较/条件里的字符串）。

    require_concat=True 时只认真正参与拼接的片段，避免把字符串内部的 '+' 当成表达式。
    """
    allowed_before = "+(,=" if is_vstat else "+(,"
    out = []
    for sm in _STR_LITERAL.finditer(s):
        before = s[:sm.start()].rstrip()
        after = s[sm.end():].lstrip()
        if before and before[-1] not in allowed_before:
            continue
        if after and after[0] not in "+,)":
            continue
        if before.rstrip().endswith("_("):
            continue  # 已包裹
        is_concat = before.endswith("+") or after.startswith("+")
        if require_concat:
            if not is_concat:
                continue
        elif not (is_concat or (not before or not after)):
            continue
        out.append(sm)
    return out


# ---- Python 数据字典/列表里的可见文案（手机/人物面板/Milfgram/自定义 UI 等）----
# 这类游戏把面板文本写在 init python 的 dict/list 或消息函数参数里，既不是对白也不是 _()，
# 原先整批漏提。它们最终由 screen 的 `text ...` 或 Text()/substitute 显示，
# 写进 strings.rpy 即可在运行时翻译，无需改写原脚本（也避免 init 阶段 __() 取不到语言）。
_DATA_KV = re.compile(
    r'^\s*(?:\$\s*)?(["\'])([a-zA-Z_][\w-]*)\1\s*:\s*(["\'])'
    r'((?:\\.|(?!\3)[^\\\n]){1,1000})\3')
# 支持 `func(...)`（init python 块）与 `$ func(...)`（label 内的单行 Python 语句，
# 典型如 $ send_phone_message("Amanda", "聊天内容...", "amanda_dm", do_pause=False)）
_DATA_FUNC_HEAD = re.compile(r'^\s*(?:\$\s*)?(?:[A-Za-z_][\w.]*\.)?(\w+)\s*\(')
_DATA_FUNC_WORDS = re.compile(
    r'(?:message|chat|sms|comment|post|notice|toast|dialogue|caption)', re.I)
_DATA_SKIP_KEYS = frozenset("""
id key name handle account icon avatar image images background color colour
condition lust love sus friendship respect rivalry status_type age
chapter likes followers following orientation show_by_default
phone_theme auto_scroll sort_channels_by_latest show_sender_in_preview
do_pause pause_time pause_length play_sound_send play_sound_receive
no_sound_current_chat preview_max_length default_icon
""".split())
_DATA_SKIP_SUFFIX = re.compile(
    r'_(?:color|colour|image|icon|font|size|path|background|file|type|theme|length|time|speed)(?:$|_)')
_DATA_KEY_POSITIVE = re.compile(
    r'(?:^|_)(?:text|title|label|message|preview|caption|bio|desc|description|'
    r'summary|hint|comment|note|info|content|body|continuation|job|prefix|'
    r'added|joined|left)(?:$|_)', re.I)
_DATA_TEXT_KEYS = frozenset("""
text job bio caption description desc summary title message preview
label hint comment continuation content body subtitle notice notification
synopsis about quote tip tooltip alt summary_alt
""".split())


def _data_value_ok(raw, key=None):
    """Python 数据字面量是否像“会被显示给玩家的文本”，用于剔除路径/颜色/变量名等。"""
    text = _unescape_literal(raw)
    if not _valid_text(text) or not _readable_text(text):
        return False
    low = text.lower()
    if re.search(r'\.(?:png|jpg|jpeg|webp|gif|mp3|ogg|wav|mp4|webm|ttf|otf|ttc|rpy|rpyc|json)\b|://|[/\\]', low):
        return False
    if re.fullmatch(r'#(?:[0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})', low):
        return False
    # 单个标识符/变量名/属性链/账号 handle，不是界面文案；
    # 注意不要把 "Exactly." 这类带句末标点的短句误判成标识符。
    if re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*', text):
        return False
    k = (key or "").lower()
    if k in _DATA_SKIP_KEYS or _DATA_SKIP_SUFFIX.search(k):
        return False
    if k in _DATA_TEXT_KEYS or _DATA_KEY_POSITIVE.search(k):
        return True
    return len(_rpyc_words(text)) >= 2 or bool(re.search(r'[.!?,…。！？]', text))


def _collect_data_items(code):
    """从 Python 数据字典/列表及消息函数调用里收集可见文本字面量 [(quote, raw), ...]。"""
    stripped = code.strip()
    if not stripped or stripped.startswith(("#", "def ", "class ", "import ", "from ",
                                           "return ", "raise ", "assert ")):
        return []
    if re.match(r'^(?:renpy\.log|print|log)\s*\(', stripped):
        return []
    kv = _DATA_KV.match(code)
    if kv:
        return [(kv.group(3), kv.group(4))] if _data_value_ok(kv.group(4), kv.group(2)) else []
    head = _DATA_FUNC_HEAD.match(code)
    if head and _DATA_FUNC_WORDS.search(head.group(1)):
        span = _call_args_span(code, head.end() - 1)
        args = _split_top_level_args(span) if span else None
        if args is not None:
            # 只取位置参数：关键字参数常是 summary_alt="xxx Photo" 这类不显示的辅助文本，
            # 也可能是控制参数，一律跳过以免产生噪声。
            out = []
            for arg in args:
                a = arg.strip()
                if re.match(r'^[A-Za-z_]\w*\s*=', a):
                    continue
                sm = _STR_LITERAL.fullmatch(a)
                if sm and _data_value_ok(sm.group(2)):
                    out.append((sm.group(1), sm.group(2)))
            return out
        return [(sm.group(1), sm.group(2)) for sm in _STR_LITERAL.finditer(code)
                if _data_value_ok(sm.group(2))]
    # 列表里的 ("账号", "评论正文") / ["可见文本", ...]（含 `$ x = [...]`）
    body = re.sub(r'^\$\s*', '', stripped)
    if body.startswith(("(", "[")):
        return [(sm.group(1), sm.group(2)) for sm in _STR_LITERAL.finditer(body)
                if _data_value_ok(sm.group(2))]
    return []


def extract(path, include_rpyc=False):
    """
    抽取 Ren'Py 中可翻译的文本：对白 / _() / 菜单 / 界面文本 / 角色名 /
    提示与输入框 / 任务数据文本等。
    include_rpyc=True 时额外从 .rpyc 编译脚本补充提取（无需运行游戏）。
    """
    result = []
    seen_in_file = set()  # 全局按原文去重：strings 块的 old 必须全局唯一
    files = _rpy_files(path)
    # 有的游戏只发布了编译后的 .rpyc、没有任何明文 .rpy：此时自动改走 .rpyc 提取，
    # 否则扫描结果为空（之前玩家需要手动勾选「同时扫描 .rpyc」）。
    if not files and _rpyc_files(path):
        include_rpyc = True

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
            # 去掉行尾注释：注释里的引号文字不参与提取（引号内的 # 不受影响）
            code, _comment = _split_comment(line)

            picked = []  # (text, kind, needs_wrap)

            # 已包裹的角色名 Character(_("...")) —— 已进 strings 块，仍归角色名
            for m in CHARACTER_WRAPPED_NAME.finditer(code):
                picked.append((m.group(2), "character", False))

            # 角色名 Character("...") —— 需包裹 _() 才能进 strings 块
            for m in CHARACTER_NAME.finditer(code):
                picked.append((m.group(2), "character", True))

            # 已用 _() 包裹的字符串 —— 直接生效
            for m in UNDERSCORE_STRING.finditer(code):
                picked.append((m.group(2), "string", False))

            # _("前缀 " + 变量 + " 后缀")：_() 包住了整个表达式，运行时文本带动态值，
            # strings 块命中不了；把其中的可见字面量片段单独提出来，写补丁时改成
            # _("前缀 ") + 变量 + _("后缀") 才能翻译。
            for um in re.finditer(r'(?<![\w])_\(', code):
                span = _call_args_span(code, um.end() - 1)
                if span:
                    for sm in _concat_literal_matches(span, require_concat=True):
                        picked.append((sm.group(2), "string", True))

            # 菜单选项 "Go West": 或带参数形式 "Go West"(wt="补全提示"):
            # 标题是裸字符串（Ren'Py 自动扫描，直接生效）；wt 只走 kwargs，需包 _() 写进 strings
            m = MENU_LINE.match(code)
            if m:
                picked.append((m.group(2), "menu", False))
                for wm in MENU_WT.finditer(m.group(3) or ""):
                    picked.append((wm.group(2), "menu_tip", True))

            # screen 里的裸界面文本（行首 text/textbutton/label/button，含括号包裹形式）—— 需包裹 _()
            m = UI_LINE.match(code)
            if m:
                picked.append((m.group(3), "ui", True))
            m = PAREN_UI_LINE.match(code)
            if m:
                picked.append((m.group(3), "ui", True))

            # tooltip 属性（行首独占一行，或接在 textbutton 行尾）—— 需包裹 _()
            for tm in TOOLTIP_LITERAL.finditer(code):
                picked.append((tm.group(2), "ui", True))

            # show text "字幕" —— Text 显示对象，Ren'Py 不会自动翻译，需包裹 _()
            m = SHOW_TEXT_LINE.match(code)
            if m:
                picked.append((m.group(2), "ui", True))

            # 悬停提示：Tooltip("...") / tt.Action("..." + If(..., "提示", ""))
            for cm in TIP_CALL.finditer(code):
                span = _call_args_span(code, cm.end() - 1)
                if not span:
                    continue
                for sm in _STR_LITERAL.finditer(span):
                    picked.append((sm.group(2), "tip", True))

            # 输入框提示：renpy.input("...")、call_screen(..., prompt="...")
            for im in INPUT_CALL.finditer(code):
                picked.append((im.group(2), "input", True))
            if "call_screen(" in code:
                for pm in PROMPT_KWARG.finditer(code):
                    picked.append((pm.group(2), "input", True))

            # 确认对话框 Confirm("...")
            for cm in CONFIRM_CALL.finditer(code):
                picked.append((cm.group(2), "ui", True))

            # 任务 / POI 名称等数据文本（赋值/调用时翻译好，界面按变量名插值即为译文）
            # 支持纯字面量，也支持 "前缀 " + name + " 后缀" 这类拼接中的可见片段。
            hm = _TASK_CALL_HEAD.match(code)
            if hm:
                span = _call_args_span(code, hm.end() - 1)
                args = _split_top_level_args(span) if span else []
                expr = args[0] if args else ""
                pure = _STR_LITERAL.fullmatch(expr.strip())
                if pure:
                    picked.append((pure.group(2), "data", True))
                else:
                    for sm in _concat_literal_matches(expr):
                        picked.append((sm.group(2), "data", True))
            else:
                vm = _VSTAT_HEAD.match(code)
                if vm:
                    expr = code[vm.end():].strip()
                    pure = _STR_LITERAL.fullmatch(expr)
                    if pure:
                        picked.append((pure.group(2), "data", True))
                    else:
                        for sm in _concat_literal_matches(expr, is_vstat=True):
                            picked.append((sm.group(2), "data", True))

            # 对白 —— 直接生效（跳过已经按菜单/界面等处理过的行）
            if not picked:
                m = SAY_LINE.match(code)
                if m:
                    # 排除 `scrollbars "vertical"` 这类语句属性被误判为对白
                    pm = _PREFIX.match(code)
                    if not (pm and pm.group(1) in RENPY_KEYWORDS):
                        picked.append((m.group(2), "say", False))

            # Python 数据字典/列表/消息函数里的面板文案（手机、人物简介、帖子评论等）。
            # 这类文本由 screen 直接显示或经 substitute 翻译，写进 strings.rpy 即生效，
            # 不需要改写源脚本（needs_wrap=False）。跳过 tl/ 下的翻译补丁文件。
            if not picked and (os.path.sep + "tl" + os.path.sep) not in file:
                for _q, raw in _collect_data_items(code):
                    picked.append((raw, "data_field", False))

            for text, kind, needs_wrap in picked:
                # 按 Python/Ren'Py 转义规则还原成真实文本（\" -> "、\n -> 换行 等）：
                # strings 块的 old/new 是 Ren'Py 字符串字面量，必须与运行时文本一致才能命中
                text = _unescape_literal(text)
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

    # renpy.notify("...") 提示文本（含 .rpyc 里的 Python 块；始终收集，运行时翻译）
    result.extend(_collect_notify_items(path))
    return result


# 界面语句：text / textbutton / label / button / tooltip 后的第一个字面量
# 字符串体内必须允许反斜杠转义（\" \' \\ 等），否则 "considered \"non-canon\"..." 这类
# 含转义引号的字符串会在转义引号处被截断，_() 插进字符串中间导致脚本语法错误。
# 每个包裹正则都按「前置部分(1) + 引号(2) + 字符串体(3)」分组，便于统一替换为 前置 + _("...")。
_WRAP_STR_BODY = r'((?:\\.|(?!\2)[^\\\n]){1,500})'
_WRAP_UI_STMT = re.compile(
    r'^(\s*(?:text|textbutton|label|button|tooltip)\s+)(["\'])' + _WRAP_STR_BODY + r'\2')
# 括号包裹的界面文本：textbutton ("Restore Default") -> textbutton (_("Restore Default"))
_WRAP_PAREN_UI = re.compile(
    r'^(\s*(?:text|textbutton|label|button)\s+\(\s*)(["\'])' + _WRAP_STR_BODY + r'\2')
# 角色定义：Character("Name", ...)
_WRAP_CHAR_DEF = re.compile(
    r'(\bCharacter\(\s*)(["\'])' + _WRAP_STR_BODY + r'\2')
# 菜单选项参数：wt="补全提示" -> wt=_("补全提示")
_WRAP_WT = re.compile(r'(\bwt\s*=\s*)(["\'])' + _WRAP_STR_BODY + r'\2')
# tooltip 属性（行首独占一行，或接在 textbutton 行尾）：tooltip "说明" -> tooltip _("说明")
_WRAP_TOOLTIP = re.compile(r'(\btooltip\s+)(["\'])' + _WRAP_STR_BODY + r'\2')
# show text "字幕" -> show text _("字幕")
_WRAP_SHOW_TEXT = re.compile(r'^(\s*show\s+text\s+)(["\'])' + _WRAP_STR_BODY + r'\2')
# renpy.input("提示") -> renpy.input(_("提示")); call_screen(..., prompt="提示")
_WRAP_INPUT = re.compile(r'(\brenpy\.input\(\s*)(["\'])' + _WRAP_STR_BODY + r'\2')
_WRAP_PROMPT_KW = re.compile(r'(\bprompt\s*=\s*)(["\'])' + _WRAP_STR_BODY + r'\2')
# Confirm("...") -> Confirm(_("..."))
_WRAP_CONFIRM = re.compile(r'(\bConfirm\(\s*)(["\'])' + _WRAP_STR_BODY + r'\2')
# 任务 / POI 名称数据：$ task_addnew("...", n) / $ v_stats_poi_1 = "..."
_WRAP_TASK_CALL = re.compile(
    r'^(\s*\$\s*(?:task_addnew|task_addfuturetask|task_addpoi)\(\s*)(["\'])'
    + _WRAP_STR_BODY + r'\2(?=\s*[,)])')
_WRAP_VSTAT = re.compile(
    r'^(\s*\$\s*v_stats_(?:task|poi|future_tasks)_\d+\s*=\s*)(["\'])'
    + _WRAP_STR_BODY + r'\2(\s*)$')
# 自定义 choice screen 里把菜单标题/提示拼进动态字符串：
#   "%s {color=#33ff33}(%s){/color}" % (i.caption, i.kwargs["wt"])
# 整串不在 strings 块里，Ren'Py 不会翻译，导致带 wt 的菜单项标题和提示都是英文。
# 在 % 格式化前对两个变量分别包 _()，让它们各自走翻译查找。
_MENU_DISPLAY_FMT = re.compile(
    r'(%\s*\(\s*)(?<!_\()i\.caption(\s*,\s*)(?<!_\()i\.kwargs\s*\[\s*["\x27]wt["\x27]\s*\](\s*\))')
# 部分游戏用 `for _ in range(...)` 当丢弃循环变量。Ren'Py 的 screen 复用同一个
# scope，这会把翻译函数 `_` 覆写成整数；一旦本工具把界面文案包成 `_("...")`，
# 下一次 screen 刷新就会报 TypeError: 'int' object is not callable。
# 因此包裹界面文本时，把这种未使用的占位循环变量改名为安全名字。
_FOR_DISCARD_UNDERSCORE = re.compile(r'^(\s*)for\s+_\s+in\s+')
_LOOP_VAR_USE = re.compile(r'(?<![\w.])_(?![\w(])')


def _wrap_ui_strings(path, items):
    """把裸界面/提示/数据字符串包上 _()，让 strings 块生效。幂等，写前备份。

    只包裹明确安全的语法位置，绝不全局替换字面量：
    - 界面语句行首：text "..." / textbutton "..." / label "..." / button "..." / tooltip "..."，
      以及括号形式 textbutton ("...")；
    - tooltip 属性（行首独占或接在 textbutton 行尾）、show text "字幕"；
    - 角色定义 Character("Name", ...) 的第一个参数；
    - 菜单选项的 wt="补全提示" 参数（菜单标题本身必须是裸字符串，不包）；
    - Tooltip("...") / tt.Action("...")（含其中 If(..., "提示", "") 的字面量）；
    - renpy.input("提示")、call_screen(..., prompt="提示")、Confirm("...")；
    - 任务/POI 数据文本：$ task_addnew("...", n) 等纯字面量参数、$ v_stats_poi_1 = "..."；
    - 自定义 choice screen 的动态拼接：% (i.caption, i.kwargs["wt"]) 里的两个变量各自包 _()
      （这类修复不依赖 texts 集合，因为它们是变量引用而非字面量）。
    对白、菜单标题（裸字符串字面量）、逻辑比较字符串、图片/音频路径、字典键等绝不包裹。
    同时修复会污染翻译函数 `_` 的 `for _ in ...` 占位循环变量（见 _FOR_DISCARD_UNDERSCORE）。
    """
    texts = set()
    for item in items:
        if not isinstance(item, dict) or not item.get("needs_wrap"):
            continue
        text = item.get("text", "")
        if text:
            texts.add(text)

    changed_files = []
    changed_count = 0
    loop_fixes = 0

    def _loop_body_uses_underscore(idx, base_indent):
        """循环体内是否把 `_` 当普通变量引用（而非翻译函数调用 _(...)）。"""
        for j in range(idx + 1, len(lines)):
            nxt = lines[j]
            if not nxt.strip() or nxt.strip().startswith("#"):
                continue
            indent = len(nxt) - len(nxt.lstrip())
            if indent <= base_indent:
                break
            code_j, _ = _split_comment(nxt.rstrip("\r\n"))
            code_j = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', '""', code_j)
            if _LOOP_VAR_USE.search(code_j):
                return True
        return False

    def _sub_wrap(pattern, s, is_char=False, post_grp=None, fn="_"):
        def repl(m):
            nonlocal changed_count
            raw = m.group(3)
            text = _unescape_literal(raw)
            if text not in texts:
                return m.group(0)
            if is_char and ("[" in text or "{" in text):
                return m.group(0)  # 动态角色名（[persistent.y] 等）不包裹
            q = m.group(2)
            changed_count += 1
            # fn="_" 只打标记（编译期字面量，显示时由 substitute 查表，old 完全一致）；
            # fn="__" 立即查表（数据文本/动态拼接，显示时的 key 是占位符或带标签整段，
            # 对不上 strings 块的 old，必须用 renpy.translate_string 在赋值/拼接时取回译文）。
            out = m.group(1) + fn + "(" + q + raw + q + ")"
            if post_grp is not None:
                out += m.group(post_grp)
            return out
        return pattern.sub(repl, s, count=1)

    def _wrap_menu_display(s):
        """自定义 choice screen 里，% 格式化把菜单标题/提示拼成动态字符串。
        拼接串带 {size}/{color} 标签，显示时 substitute 用它整段查表，对不上 old；
        必须用 __() 在拼接前立即取回译文。幂等：已包 __( 的跳过，旧 _( 会升级。"""
        nonlocal changed_count
        if "i.caption" not in s:
            return s
        if "%" in s and re.search(r'(?<![\w])_\(', s):
            s = re.sub(r'(?<![\w])_\(', '__(', s)  # 幂等升级旧的 _(
            changed_count += 2

        def repl(m):
            nonlocal changed_count
            changed_count += 2
            return m.group(1) + "__(i.caption)" + m.group(2) + "__(i.kwargs[\"wt\"])" + m.group(3)

        s = _MENU_DISPLAY_FMT.sub(repl, s)
        return s

    def _wrap_tip_calls(s):
        """包裹 Tooltip(...) / tt.Action(...) 调用里所有命中的字符串字面量。"""
        nonlocal changed_count
        while True:
            changed = False
            for cm in TIP_CALL.finditer(s):
                open_idx = cm.end() - 1
                span = _call_args_span(s, open_idx)
                if span is None:
                    continue
                pieces = []
                last = 0
                for sm in _STR_LITERAL.finditer(span):
                    raw = sm.group(2)
                    text = _unescape_literal(raw)
                    if text not in texts:
                        continue
                    if span[:sm.start()].rstrip().endswith("_("):
                        continue  # 已包裹
                    q = sm.group(1)
                    pieces.append(span[last:sm.start()])
                    pieces.append("_(" + q + raw + q + ")")
                    last = sm.end()
                    changed_count += 1
                if pieces:
                    pieces.append(span[last:])
                    a = open_idx + 1
                    s = s[:a] + "".join(pieces) + s[a + len(span):]
                    changed = True
                    break
            if not changed:
                return s

    def _wrap_concat_data(s):
        """包裹任务/POI 拼接表达式里的可见字面量片段（幂等）。"""
        nonlocal changed_count
        vm = _VSTAT_HEAD.match(s)
        tm = _TASK_CALL_HEAD.match(s)
        if not vm and not tm:
            return s
        edits = []
        for sm in _concat_literal_matches(s, is_vstat=bool(vm)):
            raw = sm.group(2)
            if _unescape_literal(raw) not in texts:
                continue
            edits.append((sm.start(), sm.end(), sm.group(1), raw))
        for a, b, q, raw in reversed(edits):
            s = s[:a] + "__(" + q + raw + q + ")" + s[b:]
            changed_count += 1
        return s

    def _wrap_underscore_concat(s):
        """把 _(\"前缀 \" + var + \"后缀\") 改成 _(\"前缀 \") + var + _(\"后缀\")。"""
        nonlocal changed_count
        guard = 0
        while True:
            guard += 1
            if guard > 200:
                raise RuntimeError("wrap underscore concat loop: " + s[:300])
            changed = False
            for um in re.finditer(r'(?<![\w])_\(', s):
                start = um.start()
                open_idx = um.end() - 1
                span = _call_args_span(s, open_idx)
                if span is None:
                    continue
                edits = []
                for sm in _concat_literal_matches(span, require_concat=True):
                    raw = sm.group(2)
                    if _unescape_literal(raw) not in texts:
                        continue
                    edits.append((sm.start(), sm.end(), sm.group(1), raw))
                if not edits:
                    continue
                new_span = span
                for a, b, q, raw in reversed(edits):
                    new_span = new_span[:a] + "_(" + q + raw + q + ")" + new_span[b:]
                    changed_count += 1
                close_idx = open_idx + 1 + len(span)
                s = s[:start] + new_span + s[close_idx + 1:]
                changed = True
                break
            if not changed:
                return s

    files = _rpy_files(path)
    for full in files:
        try:
            with open(full, "rb") as f:
                raw_bytes = f.read()
            has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
            lines = raw_bytes.decode("utf-8-sig", "replace").splitlines(True)
        except Exception:
            continue
        original = list(lines)
        for i, raw_line in enumerate(lines):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            line = raw_line
            eol = ""
            if line.endswith("\r\n"):
                line, eol = line[:-2], "\r\n"
            elif line.endswith("\n") or line.endswith("\r"):
                line, eol = line[:-1], line[-1]
            code, comment = _split_comment(line)
            if not code.strip():
                continue
            new_code = code
            m_for = _FOR_DISCARD_UNDERSCORE.match(code)
            if m_for and not _loop_body_uses_underscore(i, len(m_for.group(1))):
                new_code = _FOR_DISCARD_UNDERSCORE.sub(r'\1for _mtool_loop in ', code)
                changed_count += 1
                loop_fixes += 1
            if MENU_LINE.match(new_code):
                # 菜单标题保持裸字符串；只包裹 wt 参数里的提示文本
                new_code = _sub_wrap(_WRAP_WT, new_code)
            else:
                new_code = _sub_wrap(_WRAP_UI_STMT, new_code)
                new_code = _sub_wrap(_WRAP_PAREN_UI, new_code)
                new_code = _sub_wrap(_WRAP_CHAR_DEF, new_code, is_char=True)
                new_code = _sub_wrap(_WRAP_TOOLTIP, new_code)
                new_code = _sub_wrap(_WRAP_SHOW_TEXT, new_code)
                new_code = _sub_wrap(_WRAP_INPUT, new_code)
                if "call_screen(" in new_code:
                    new_code = _sub_wrap(_WRAP_PROMPT_KW, new_code)
                new_code = _sub_wrap(_WRAP_CONFIRM, new_code)
                new_code = _sub_wrap(_WRAP_TASK_CALL, new_code, fn="__")
                new_code = _sub_wrap(_WRAP_VSTAT, new_code, post_grp=4, fn="__")
                new_code = _wrap_concat_data(new_code)
                new_code = _wrap_underscore_concat(new_code)
                new_code = _wrap_tip_calls(new_code)
                new_code = _wrap_menu_display(new_code)
                # 任务/POI 数据行：统一把 _( 标记升级为 __( 立即查表。
                # 这类文本被存进变量后以 [var] 占位符形式显示，substitute 在插值前
                # 查表，key 是占位符而非真实文本，_() 标记在此永远不生效。
                if _VSTAT_HEAD.match(new_code) or _TASK_CALL_HEAD.match(new_code):
                    upgraded = re.sub(r'(?<![\w])_\(', '__(', new_code)
                    if upgraded != new_code:
                        new_code = upgraded
                        changed_count += 1
            if new_code != code:
                lines[i] = new_code + comment + eol
        if lines != original:
            shutil.copy2(full, full + ".bak." + str(int(time.time())))
            with open(full, "wb") as f:
                data = "".join(lines).encode("utf-8")
                f.write((b"\xef\xbb\xbf" + data) if has_bom else data)
            changed_files.append(os.path.relpath(full, path))
            # 脚本改写后必须让同名 .rpyc 失效。否则 Ren'Py 认为编译态仍是最新，
            # 直接加载旧的 AST，新加的 _() 包裹不会进入运行态，界面/任务文本依旧英文。
            stale = full + "c"
            if os.path.isfile(stale):
                try:
                    os.remove(stale)
                except Exception:
                    pass
    return {"files": changed_files, "count": changed_count, "loop_fixes": loop_fixes}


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


# 模型/接口把“重试纠错指令”当成正文翻译并返回时的特征短语（源文本本身没有才判定为泄漏）
_LEAK_PHRASES_EN = (
    "previous translation", "control token", "control tokens", "reproduce these tokens",
    "do not change, translate or reorder", "translate the original text again",
    "do not output anything except the translation",
)
_LEAK_PHRASES_ZH = (
    "先前翻译", "上一次翻译", "控制令牌", "再次翻译原文", "复现它们", "重新排序它们",
    "不要更改、翻译", "保留了控制符", "破坏控制符", "变量占位符", "本次翻译必须先", "重试指令",
)


def is_prompt_leak(source, translated):
    """译文是否是把系统/重试提示词本身翻译回来了（LM Studio 小模型常见故障）。"""
    if not translated:
        return False
    src = str(source or "")
    dst = str(translated or "")
    low_dst = dst.lower()
    for phrase in _LEAK_PHRASES_EN:
        if phrase in low_dst and phrase not in src.lower():
            return True
    for phrase in _LEAK_PHRASES_ZH:
        if phrase in dst and phrase not in src:
            return True
    return False


def validate_translation(source, translated):
    """拒绝丢失/改动 Ren'Py 控制符/变量的译文，以及把提示词当译文返回的异常结果。"""
    if not translated:
        return False
    if is_prompt_leak(source, translated):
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


def _detect_original_language(path):
    """读取游戏自带的默认语言（如韩文原版游戏附带的 `define config.language = "english"`）。

    这类游戏没有设置界面的语言选项，F8 切回 None 会露出韩文原文；
    切回这里检测到的语言才能回到玩家最初看到的英文界面。
    """
    for file in _rpy_files(path):
        try:
            with open(file, "r", encoding="utf-8-sig", errors="replace") as f:
                raw = f.read()
        except Exception:
            continue
        m = re.search(r'^\s*(?:define\s+)?config\.language\s*=\s*(["\'])([A-Za-z0-9_-]+)\1',
                      raw, re.M)
        if m:
            return m.group(2)
    return None


def _build_lang_rpy(lang, lang_toggle, toggle_key, original_lang=None):
    """生成游戏内语言文件。lang_toggle 开启时附带一键切换快捷键与记忆逻辑。"""
    header = ("# Generated by MToolLocal. Delete this file to restore the original language.\n"
              "# 若要彻底还原：删除本文件、game/tl/%s 目录，以及 fonts/mtool_cjk.* 字体。\n" % lang)
    orig = repr(original_lang) if original_lang and original_lang != lang else "None"
    if not lang_toggle:
        return header + (
            "init 200 python:\n"
            '    config.language = "%s"\n' % lang
        )
    key = normalize_toggle_key(toggle_key)
    return header + (
        "init python:\n"
        '    _MTOOL_LANG = "%s"\n' % lang +
        '    _MTOOL_ORIG_LANG = %s\n' % orig +
        '    _MTOOL_TOGGLE_KEY = "%s"\n\n' % key +
        "    def mtool_toggle_language():\n"
        "        # 用 persistent 标记作为唯一状态源，避免依赖 config.language 的读取时机\n"
        '        if getattr(persistent, "mtool_lang_original", False):\n'
        '            persistent.mtool_lang_original = False\n'
        "            renpy.change_language(_MTOOL_LANG)\n"
        '            renpy.notify("中文补丁")\n'
        "        else:\n"
        '            persistent.mtool_lang_original = True\n'
        "            renpy.change_language(_MTOOL_ORIG_LANG)\n"
        '            renpy.notify("原语言")\n\n'
        '    config.keymap["mtool_toggle_lang"] = [_MTOOL_TOGGLE_KEY]\n\n'
        "init 200 python:\n"
        "    # 尊重玩家上次按快捷键做出的选择，重启后依然保持\n"
        '    if getattr(persistent, "mtool_lang_original", False):\n'
        "        config.language = _MTOOL_ORIG_LANG\n"
        "    else:\n"
        "        config.language = _MTOOL_LANG\n\n"
        "# 常驻覆盖层：捕获快捷键，不影响任何界面\n"
        "screen mtool_lang_toggle():\n"
        '    key "mtool_toggle_lang" action Function(mtool_toggle_language)\n\n'
        "init 999 python:\n"
        '    if "mtool_lang_toggle" not in config.overlay_screens:\n'
        '        config.overlay_screens.append("mtool_lang_toggle")\n'
    )


def _normalize_color(value, default="#000000"):
    """把描边颜色规范成 Ren'Py 可接受的 #rgb / #rrggbb / #rrggbbaa 写法。

    配置里只用两档：dark=深色（黑描边）/ light=浅色（白描边），也接受中文“深色/浅色”；
    旧配置或 API 直接传十六进制色值时照常兼容。
    """
    s = str(value or "").strip()
    low = s.lower()
    if low in ("dark", "black", "深色", "黑色", "黑", "黑边", "深"):
        return "#000000"
    if low in ("light", "white", "浅色", "白色", "白", "白边", "浅"):
        return "#ffffff"
    if not s:
        return default
    if not s.startswith("#"):
        s = "#" + s
    if re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})", s):
        return s
    return default


def _game_uses_text_outline(path):
    """游戏脚本（明文或编译态）里是否出现 text_outline 字段。

    有的游戏在 screen 里用 `outlines = [(persistent.text_outline, "#000")]` 直接指定描边
    （显式属性会覆盖样式），这种情况只能通过提升 persistent.text_outline 生效。
    只在游戏确实用到该字段时才注入对应代码，避免给其他游戏凭空塞 persistent 字段。
    """
    game_dir = os.path.join(path, "game")
    if not os.path.isdir(game_dir):
        game_dir = path
    for file in glob.glob(os.path.join(game_dir, "**", "*"), recursive=True):
        if not file.lower().endswith((".rpy", ".rpyc", ".rpym", ".rpymc")):
            continue
        if (os.path.sep + "tl" + os.path.sep) in file:
            continue
        try:
            with open(file, "rb") as f:
                data = f.read()
            if b"text_outline" in data:
                return True
            # 编译态 .rpyc 的 pickle 数据是 zlib 压缩的，需先解压再查
            if file.lower().endswith((".rpyc", ".rpymc")):
                raw = _find_zlib_stream(data)
                if raw and b"text_outline" in raw:
                    return True
        except Exception:
            continue
    return False


def _build_fonts_lines(path, lang, rel_font, font_size, font_size_offset,
                       choice_font_size, outline_size=0, outline_color="#000000"):
    """生成 fonts.rpy 内容：字体替换映射 + 中文字号 + 对话/选项文字描边。"""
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
    # 文字描边（对白 + 对话选择按钮）：解决背景和文字颜色接近、看不清的问题。
    #  1) 多数游戏（默认模板）的 say_dialogue / choice_button_text 样式由 gui.text_properties
    #     生成，设置 gui.dialogue_text_outlines / gui.choice_button_text_outlines 后，稍后应用的
    #     延迟样式（gui.init 把 config.defer_styles 置 True）会读取到新值；
    #  2) 再直接给常用文字样式设 outlines 兜底（老式 menu 等不走 gui 模板的样式）；
    #  3) 有的游戏（如自定义对话框）在 screen 里写死 outlines = [(persistent.text_outline, ...)]，
    #     显式属性会覆盖样式，所以若游戏脚本确实用到 text_outline，就把 persistent.text_outline
    #     提升到至少设定值（默认 0 相当于无描边）。
    # 全部包在 try/except 里：样式名不存在或版本不同也不会让游戏报错。
    _outline_size = 0
    try:
        _outline_size = max(0, min(8, int(outline_size or 0)))
    except Exception:
        _outline_size = 0
    if _outline_size:
        _outline_color = _normalize_color(outline_color)
        _ol = "[(%d, %r)]" % (_outline_size, _outline_color)
        flines.extend([
            "    try:",
            "        gui.dialogue_text_outlines = %s" % _ol,
            "        gui.choice_button_text_outlines = %s" % _ol,
            "    except Exception:",
            "        pass",
        ])
        for _style_name in ("say_dialogue", "say_thought", "choice_button_text",
                            "menu_choice", "menu_choice_text"):
            flines.extend([
                "    try:",
                "        getattr(style, %r).outlines = %s" % (_style_name, _ol),
                "    except Exception:",
                "        pass",
            ])
        if _game_uses_text_outline(path):
            flines.extend([
                "    try:",
                "        if (getattr(persistent, \"text_outline\", 0) or 0) < %d:" % _outline_size,
                "            persistent.text_outline = %d" % _outline_size,
                "    except Exception:",
                "        pass",
            ])
    return flines


def write_fonts_rpy(path, lang="schinese", font_path=None,
                    font_size=28, font_size_offset=0, choice_font_size=28,
                    outline_size=0, outline_color="#000000"):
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
        same = (os.path.isfile(target_font)
                and os.path.getsize(target_font) == os.path.getsize(src_font))
        if same:
            try:
                with open(src_font, "rb") as f1, open(target_font, "rb") as f2:
                    same = f1.read() == f2.read()
            except OSError:
                same = False
        if not same:
            try:
                shutil.copy2(src_font, target_font)
            except PermissionError:
                # 游戏运行中会锁定已加载的字体；目标字体已存在时不阻断补丁写入，
                # 关闭游戏后再写一次即可同步新字体。
                if not os.path.isfile(target_font):
                    raise
    rel_font = "fonts/" + font_name
    tl_dir = os.path.join(game_dir, "tl", lang)
    os.makedirs(tl_dir, exist_ok=True)
    font_file = os.path.join(tl_dir, "fonts.rpy")
    if os.path.exists(font_file):
        shutil.copy2(font_file, font_file + ".bak." + str(int(time.time())))
    lines = _build_fonts_lines(path, lang, rel_font, font_size,
                               font_size_offset, choice_font_size,
                               outline_size=outline_size, outline_color=outline_color)
    with open(font_file, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    rpyc = font_file + "c"
    if os.path.exists(rpyc):
        os.remove(rpyc)
    return font_file


_NOTIFY_SPEC = re.compile(r'%(?:\([^)]+\))?[sdifrxX]|%%')


def _notify_source_regex(src):
    """把 "All ... by %s!" 这样的格式模板转成匹配实际提示文本的正则（%s -> (.*?)）。"""
    parts = []
    last = 0
    groups = 0
    for m in _NOTIFY_SPEC.finditer(src):
        parts.append(re.escape(src[last:m.start()]))
        if m.group(0) == "%%":
            parts.append("%")
        else:
            parts.append("(.*?)")
            groups += 1
        last = m.end()
    parts.append(re.escape(src[last:]))
    return "^" + "".join(parts) + "$", groups


def write_notify_rpy(path, notify_pairs, lang="schinese", notify_prefix_pairs=None):
    """生成 game/mtool_local_notify.rpy：在运行时把 renpy.notify(...) 的消息换成译文。

    renpy.notify("...") 的裸字符串不会被 strings 块翻译（没经过 _()），而很多游戏只发布
    .rpyc、无法在源码里补 _()；这里在初始化后包装 renpy.notify，按原文精确/前缀/格式匹配替
    换。只在当前语言为补丁语言时生效，不影响 F8 切回原语言。
    前缀映射用于 renpy.notify("Task added: " + task_name) 这类拼接消息：消息以译文前缀开头时，
    返回「译文前缀 + 剩余文本」。
    与已有映射合并：只翻译/写入一部分条目时不会丢掉之前写好的通知译文。
    """
    game_dir = os.path.join(path, "game")
    if not os.path.isdir(game_dir):
        game_dir = path
    target = os.path.join(game_dir, "mtool_local_notify.rpy")
    old_exact, old_patterns, old_prefixes = _read_notify_file(path)
    exact = {}
    for src0, dst0 in old_exact.items():
        if validate_translation(src0, dst0):
            exact[src0] = dst0
    patterns = []
    for rx, dst, src in old_patterns:
        patterns.append((rx, dst, src))
    prefixes = []
    for src0, dst0 in old_prefixes:
        if validate_translation(src0, dst0):
            prefixes.append((src0, dst0))
    # 拼接前缀（"Task added: " + var）
    for src, dst in (notify_prefix_pairs or []):
        if not src or not dst:
            continue
        exact.pop(src, None)
        for i in range(len(patterns) - 1, -1, -1):
            if patterns[i][2] == src:
                patterns.pop(i)
        replaced = False
        for i, (ps, _pd) in enumerate(prefixes):
            if ps == src:
                prefixes[i] = (src, dst)
                replaced = True
                break
        if not replaced:
            prefixes.append((src, dst))
    for src, dst in notify_pairs:
        if not src or not dst:
            continue
        prefixes = [(ps, pd) for ps, pd in prefixes if ps != src]
        fmt_ok = False
        rx = ""
        if _NOTIFY_SPEC.search(src):
            rx, groups = _notify_source_regex(src)
            fmt_ok = bool(groups and len(_NOTIFY_SPEC.findall(dst)) == groups)
        if fmt_ok:
            replaced = False
            for i, (orx, _odst, osrc) in enumerate(patterns):
                if osrc == src:
                    patterns[i] = (rx, dst, src)
                    replaced = True
                    break
            if not replaced:
                patterns.append((rx, dst, src))
            exact.pop(src, None)
        else:
            for i, (orx, _odst, osrc) in enumerate(patterns):
                if osrc == src:
                    patterns.pop(i)
                    break
            exact[src] = dst
    if not exact and not patterns and not prefixes:
        for f in (target, target + "c"):
            if os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass
        return None
    if os.path.exists(target):
        shutil.copy2(target, target + ".bak." + str(int(time.time())))
    data_json = {"exact": exact,
                 "patterns": [[rx, dst, src] for rx, dst, src in patterns],
                 "prefixes": [[s, d] for s, d in prefixes]}
    lines = [
        "# Generated by MToolLocal. Runtime translation for renpy.notify(...) messages.",
        _NOTIFY_JSON_MARK + json.dumps(data_json, ensure_ascii=False),
        "init 999 python:",
        "    import re as _mtool_re",
        "    _MTOOL_NOTIFY_LANG = %r" % lang,
        "    _MTOOL_NOTIFY_EXACT = {",
    ]
    for src, dst in exact.items():
        lines.append("        %r: %r," % (src, dst))
    lines += [
        "    }",
        "    _MTOOL_NOTIFY_PREFIXES = [",
    ]
    for src, dst in prefixes:
        lines.append("        (%r, %r)," % (src, dst))
    lines += [
        "    ]",
        "    _MTOOL_NOTIFY_PATTERNS = [",
    ]
    for rx, dst, _src in patterns:
        if isinstance(rx, str):
            lines.append("        (_mtool_re.compile(%r, _mtool_re.S), %r)," % (rx, dst))
        else:
            lines.append("        (%r, %r)," % (rx, dst))
    lines += [
        "    ]",
        "    def _mtool_notify_fill(template, values):",
        "        it = iter(values)",
        "        def repl(_m):",
        "            try:",
        "                return str(next(it))",
        "            except StopIteration:",
        "                return _m.group(0)",
        "        return _mtool_re.sub(r'%[sdifrxX]', repl, template).replace('%%', '%')",
        "    def _mtool_notify_translate(message):",
        "        if not isinstance(message, str):",
        "            return message",
        "        active = (config.language == _MTOOL_NOTIFY_LANG) or (",
        "            isinstance(config.language, (list, tuple)) and _MTOOL_NOTIFY_LANG in config.language)",
        "        if not active:",
        "            return message",
        "        if message in _MTOOL_NOTIFY_EXACT:",
        "            return _MTOOL_NOTIFY_EXACT[message]",
        "        for _p, _d in _MTOOL_NOTIFY_PREFIXES:",
        "            if message.startswith(_p):",
        "                return _d + message[len(_p):]",
        "        for _rx, _fmt in _MTOOL_NOTIFY_PATTERNS:",
        "            _m = _rx.match(message)",
        "            if _m:",
        "                return _mtool_notify_fill(_fmt, _m.groups())",
        "        return message",
        "    if not getattr(renpy, '_mtool_notify_patched', False):",
        "        _mtool_orig_notify = renpy.notify",
        "        def _mtool_notify_compat(message=None, *args, **kwargs):",
        "            try:",
        "                message = _mtool_notify_translate(message)",
        "            except Exception:",
        "                pass",
        "            return _mtool_orig_notify(message, *args, **kwargs)",
        "        renpy.notify = _mtool_notify_compat",
        "        renpy._mtool_notify_patched = True",
    ]
    with open(target, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    rpyc = target + "c"
    if os.path.exists(rpyc):
        try:
            os.remove(rpyc)
        except Exception:
            pass
    return target


_STRINGS_PAIR_RE = re.compile(
    r'^\s*old "((?:\\.|[^"\\])*)"\s*\r?\n\s*new "((?:\\.|[^"\\])*)"', re.M)
_NOTIFY_JSON_MARK = "# MToolLocal-notify-json: "
_NOTIFY_PAIR_LINE = re.compile(r"^        ('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"): "
                               r"('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"),\s*$")


def _tl_dir(path, lang="schinese"):
    game_dir = os.path.join(path, "game")
    if not os.path.isdir(game_dir):
        game_dir = path
    return os.path.join(game_dir, "tl", lang)


def parse_strings_text(text):
    """解析已有的 strings.rpy 文本，返回 {old: new}。"""
    out = {}
    for m in _STRINGS_PAIR_RE.finditer(text or ""):
        src = _unescape_literal(m.group(1))
        dst = _unescape_literal(m.group(2))
        if src and dst and src not in out:
            out[src] = dst
    return out


def read_strings_rpy(path, lang="schinese"):
    """读取现有补丁 game/tl/<lang>/strings.rpy 的全部 old/new 对。"""
    f = os.path.join(_tl_dir(path, lang), "strings.rpy")
    if not os.path.isfile(f):
        return {}
    try:
        data = open(f, "rb").read()
    except Exception:
        return {}
    return parse_strings_text(data.decode("utf-8-sig", "replace"))


def _notify_file(path):
    game_dir = os.path.join(path, "game")
    if not os.path.isdir(game_dir):
        game_dir = path
    return os.path.join(game_dir, "mtool_local_notify.rpy")


_NOTIFY_PAT_LINE = re.compile(
    r"^        \(_mtool_re\.compile\((.+?), _mtool_re\.S\), (.+?)\),\s*$")


def _read_notify_file(path):
    """返回 (exact {src: dst}, patterns [(regex, dst, src)], prefixes [(src_prefix, dst_prefix)])。"""
    f = _notify_file(path)
    if not os.path.isfile(f):
        return {}, [], []
    try:
        text = open(f, "rb").read().decode("utf-8-sig", "replace")
    except Exception:
        return {}, [], []
    for line in text.splitlines():
        if line.startswith(_NOTIFY_JSON_MARK):
            try:
                data = json.loads(line[len(_NOTIFY_JSON_MARK):])
            except Exception:
                data = None
            if isinstance(data, dict) and "exact" in data:
                ex = {str(k): str(v) for k, v in (data.get("exact") or {}).items() if k and v}
                pats = []
                for p in data.get("patterns") or []:
                    if isinstance(p, (list, tuple)) and len(p) >= 2 and p[0] and p[1]:
                        pats.append((str(p[0]), str(p[1]), str(p[2]) if len(p) > 2 else ""))
                prefs = []
                for p in data.get("prefixes") or []:
                    if isinstance(p, (list, tuple)) and len(p) >= 2 and p[0] and p[1]:
                        prefs.append((str(p[0]), str(p[1])))
                return ex, pats, prefs
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if k and v}, [], []
            break
    exact = {}
    patterns = []
    for line in text.splitlines():
        m = _NOTIFY_PAIR_LINE.match(line)
        if m:
            try:
                k = ast.literal_eval(m.group(1))
                v = ast.literal_eval(m.group(2))
            except Exception:
                continue
            if isinstance(k, str) and isinstance(v, str) and k and v:
                exact[k] = v
            continue
        m = _NOTIFY_PAT_LINE.match(line)
        if m:
            try:
                rx = ast.literal_eval(m.group(1))
                dst = ast.literal_eval(m.group(2))
            except Exception:
                continue
            if isinstance(rx, str) and isinstance(dst, str) and rx and dst:
                patterns.append((rx, dst, ""))
    return exact, patterns, []


def read_notify_rpy(path):
    """读取已有运行时通知映射 {原文: 译文}（含前缀映射的原文前缀）。"""
    exact, patterns, prefixes = _read_notify_file(path)
    out = dict(exact)
    for src, dst in prefixes:
        out.setdefault(src, dst)
    for _rx, dst, src in patterns:
        if src and src not in out:
            out[src] = dst
    return out


def existing_translations(path, lang="schinese"):
    """现有补丁里已经写好的译文（strings 块 + 运行时通知），供扫描表格回显与合并。"""
    out = read_strings_rpy(path, lang)
    for k, v in read_notify_rpy(path).items():
        out.setdefault(k, v)
    return out


def apply_patch(path, items, lang="schinese", font_path=None,
                font_size=28, font_size_offset=0, choice_font_size=28,
                force_language=True, wrap_ui_strings=True,
                lang_toggle=False, lang_toggle_key="F8",
                translate_names=True, outline_size=0, outline_color="#000000",
                original_lang=None):
    """写入 Ren'Py 译文补丁 + 语言切换 + 字体映射；可选自动包裹界面字符串。
    font_size 为中文字号绝对值（默认 28），覆盖正文/界面/按钮等文本；
    font_size_offset 在此基础上再做相对微调。
    choice_font_size 为对话选择框（菜单选项按钮）的独立字号。
    outline_size 为对白/对话选择文字的描边粗细（0=关闭）；
    outline_color 为描边颜色："dark"=深色（#000000）/ "light"=浅色（#ffffff），
    也兼容直接传 #rgb/#rrggbb 十六进制色值。
    部分游戏用 persistent.text_outline 控制的，会同步提升其值。
    角色名（gui.name_text_size）保持游戏原始默认字号，不写入、不随偏移改动。
    lang_toggle 开启时，在语言文件里加入一键切换快捷键（游戏内使用，完全离线）；
    切回的原语言默认自动检测 options.rpy 里的 config.language（没有则回退 None）。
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

    # 1) 字符串翻译：对白、_()、菜单、界面文本都走这个块。
    #    关键：与现有 strings.rpy 合并（新译文覆盖同 old 的旧译文，其余旧条目原样保留），
    #    否则只翻译/写入一部分条目时会把之前写好的整份补丁清空，游戏里大量对白又变回英文。
    strings_file = os.path.join(tl_dir, "strings.rpy")
    existing = read_strings_rpy(path, lang)
    entries = {}
    for src0, dst0 in existing.items():
        if validate_translation(src0, dst0):
            entries[src0] = dst0  # 校验不通过的旧条目（提示词泄漏等）借机清掉
    if os.path.exists(strings_file):
        shutil.copy2(strings_file, strings_file + ".bak." + str(int(time.time())))
    skipped = 0
    names_skipped = 0
    incoming_seen = set()
    duplicate = 0
    added = 0
    updated = 0
    notify_pairs = []
    notify_prefix_pairs = []
    notify_skipped = 0
    for item in items:
        src = item.get("text", "") if isinstance(item, dict) else str(item)
        dst = item.get("translation", "") if isinstance(item, dict) else ""
        if not src or not dst:
            continue
        # renpy.notify 提示走运行时映射，不写 strings 块（没经过 _() 不会生效）
        if isinstance(item, dict) and item.get("kind") == "notify":
            if validate_translation(src, dst):
                if item.get("prefix"):
                    notify_prefix_pairs.append((src, dst))
                else:
                    notify_pairs.append((src, dst))
            else:
                notify_skipped += 1
            continue
        # 不翻译角色名：保留 _() 包裹（上面 wrap 步骤照做），并移除旧的角色名译文，
        # Ren'Py 找不到对应译文就会回退显示原文。
        if (not translate_names and isinstance(item, dict)
                and item.get("kind") == "character"):
            if entries.pop(src, None) is not None:
                names_skipped += 1
            else:
                names_skipped += 1
            continue
        if not validate_translation(src, dst):
            skipped += 1
            continue
        if src in incoming_seen:
            duplicate += 1
            continue
        incoming_seen.add(src)
        if src in entries:
            updated += 1
        else:
            added += 1
        entries[src] = dst

    lines = [
        "# Generated by MToolLocal. Delete this file to restore original text.",
        "translate %s strings:" % lang
    ]
    for src0, dst0 in entries.items():
        lines.append('    old "%s"' % _escape(src0))
        lines.append('    new "%s"' % _escape(dst0))
    count = len(entries)
    if count == 0:
        lines.append("    # 没有有效译文")
    with open(strings_file, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    written.append(strings_file)
    # 与 write_fonts_rpy / write_notify_rpy 一致：删掉同名编译态，强制 Ren'Py
    # 下次启动重新编译补丁。否则陈旧的 strings.rpyc 会让新写入/补翻的译文不生效，
    # 表现为「界面标题已是中文、动态拼接文本仍是英文」这类半生效状态。
    strings_rpyc = strings_file + "c"
    if os.path.exists(strings_rpyc):
        try:
            os.remove(strings_rpyc)
        except Exception:
            pass

    # 2) 语言切换
    lang_file = os.path.join(game_dir, "mtool_local_lang.rpy")
    if force_language:
        if os.path.exists(lang_file):
            shutil.copy2(lang_file, lang_file + ".bak." + str(int(time.time())))
        with open(lang_file, "w", encoding="utf-8") as f:
            f.write(_build_lang_rpy(lang, lang_toggle, lang_toggle_key,
                                    original_lang if original_lang is not None
                                    else _detect_original_language(path)))
        written.append(lang_file)
        # 同上：语言切换脚本改写后删除陈旧编译态，避免 init 200 的逻辑不生效。
        lang_rpyc = lang_file + "c"
        if os.path.isfile(lang_rpyc):
            try:
                os.remove(lang_rpyc)
            except Exception:
                pass
    elif os.path.exists(lang_file):
        os.remove(lang_file)
        lang_rpyc = lang_file + "c"
        if os.path.isfile(lang_rpyc):
            try:
                os.remove(lang_rpyc)
            except Exception:
                pass

    # 3) 字体：固定使用系统微软雅黑（默认），保留原扩展名
    font_file = write_fonts_rpy(path, lang, font_path=font_path,
                                font_size=font_size, font_size_offset=font_size_offset,
                                choice_font_size=choice_font_size,
                                outline_size=outline_size, outline_color=outline_color)
    if font_file:
        written.append(font_file)

    # 4) 通知/提示文本运行时翻译（renpy.notify）——同样与已有映射合并
    notify_file = write_notify_rpy(path, notify_pairs, lang, notify_prefix_pairs)
    if notify_file:
        written.append(notify_file)
    notify_total = len(read_notify_rpy(path))

    return {
        "ok": True, "files": written, "count": count + notify_total,
        "added": added, "updated": updated,
        "notify_count": notify_total, "notify_skipped": notify_skipped,
        "skipped": skipped, "duplicate": duplicate,
        "names_skipped": names_skipped,
        "wrapped": wrap_result
    }
