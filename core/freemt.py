"""谷歌 / 微软 免费在线翻译接口（无需 API Key）。

- 谷歌：translate.googleapis.com/translate_a/single?client=gtx（非官方免费端点）
- 微软：edge.microsoft.com/translate/translatetext（Edge 浏览器翻译的免鉴权端点，
  微软已于 2026-07 关停旧的 edge.microsoft.com/translate/auth 令牌接口）

两者都只需要普通 HTTP 请求，不申请 Key；但属于免费公共通道，可能限流或变更。
Ren'Py 控制符（[var] / {tag} / \\n / %s）会先整体翻译校验，若被机器翻译破坏，
则改为只翻译普通片段再把控制符按原位置拼回，保证写进补丁的译文不会丢控制符。

网络层只用标准库：直连 / HTTP 代理（CONNECT 隧道）/ SOCKS5 代理（含用户名密码认证）。
「网络代理」留空时跟随 Windows 系统代理（读取注册表 Internet Settings，并自动探测
该端口是 HTTP 还是 SOCKS5 代理——v2rayN 等软件的系统代理端口常见为 SOCKS5）。
"""
import base64
import http.client
import json
import os
import re
import socket
import ssl
import struct
import time
import urllib.parse

from .errors import TranslationCancelled
from .renpy_adapter import TOKEN, has_translatable_text, is_prompt_leak, tags_of

GOOGLE_URL = "https://translate.googleapis.com/translate_a/single"
MS_URL = "https://edge.microsoft.com/translate/translatetext"

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0")

PROVIDER_NAME = {"google": "谷歌翻译", "microsoft": "微软翻译"}

_PROXY_CACHE = {}
_PROXY_TTL = 60.0
# 线路健康记忆：某条线路（直连/代理）刚失败过，短时间内优先走另一条，避免每条都白等超时
_ROUTE_FAIL = {}
_ROUTE_COOLDOWN = {"direct": 60.0, "proxy": 20.0}


def _route_key(provider, route):
    if route is None:
        return (provider, "direct")
    return (provider, "proxy:%s:%s:%s" % (route.get("kind"), route.get("host"), route.get("port")))


class ProviderError(RuntimeError):
    def __init__(self, message, retry=True):
        super().__init__(message)
        self.retry = bool(retry)


def normalize_provider(value):
    p = str(value or "lmstudio").strip().lower()
    return p if p in ("lmstudio", "google", "microsoft") else "lmstudio"


# ---------- 语言代码 ----------
_MS_LANG = {
    "zh": "zh-Hans", "zh-cn": "zh-Hans", "zh-hans": "zh-Hans", "zh-sg": "zh-Hans",
    "zh-tw": "zh-Hant", "zh-hant": "zh-Hant", "zh-hk": "zh-Hant", "zh-mo": "zh-Hant",
    "ja": "ja", "jp": "ja", "ko": "ko", "kr": "ko", "en": "en", "en-us": "en",
    "en-gb": "en", "auto": "",
}


def _ms_lang(code, auto_empty=True):
    raw = str(code or "").strip()
    low = raw.lower()
    if low in ("", "auto"):
        return "" if auto_empty else "zh-Hans"
    return _MS_LANG.get(low, raw)


# ---------- 代理解析 ----------
def _probe_kind(host, port, timeout=1.5):
    """向本地代理端口发 SOCKS5 免认证握手，判断它是 SOCKS5 还是 HTTP 代理。"""
    s = None
    try:
        s = socket.create_connection((host, port), timeout=timeout)
        s.settimeout(timeout)
        s.sendall(b"\x05\x01\x00")
        data = s.recv(2)
        if data == b"\x05\x00":
            return "socks5"
    except Exception:
        pass
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
    return "http"


def _parse_proxy(raw, probe_bare=False):
    raw = str(raw or "").strip()
    if not raw:
        return None
    has_scheme = "://" in raw
    if not has_scheme:
        raw = "http://" + raw
    try:
        u = urllib.parse.urlsplit(raw)
        host = u.hostname
        if not host:
            return None
        port = int(u.port or (1080 if (u.scheme or "").lower().startswith("socks") else 8080))
    except Exception:
        return None
    scheme = (u.scheme or "http").lower()
    kind = "socks5" if scheme.startswith("socks") else "http"
    if probe_bare and not has_scheme:
        kind = _probe_kind(host, port)
    return {
        "kind": kind, "host": host, "port": port,
        "user": urllib.parse.unquote(u.username) if u.username else "",
        "pwd": urllib.parse.unquote(u.password) if u.password else "",
    }


def _system_proxy():
    """读取系统代理：Windows 用注册表 Internet Settings；其它系统读环境变量。"""
    if os.name == "nt":
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
            try:
                enabled = winreg.QueryValueEx(key, "ProxyEnable")[0]
                server = winreg.QueryValueEx(key, "ProxyServer")[0] if enabled else ""
            finally:
                winreg.CloseKey(key)
        except Exception:
            return ""
        text = str(server or "").strip()
        if not enabled or not text:
            return ""
        if "=" in text:
            mapping = {}
            for part in text.split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    mapping[k.strip().lower()] = v.strip()
            https_v = mapping.get("https")
            http_v = mapping.get("http")
            socks_v = mapping.get("socks")
            if https_v or http_v:
                return "http://" + (https_v or http_v)
            if socks_v:
                return "socks5://" + socks_v
            return ""
        return text  # 裸 host:port，解析时探测类型
    try:
        import urllib.request as _ur
        proxies = _ur.getproxies()
    except Exception:
        proxies = {}
    raw = proxies.get("https") or proxies.get("http") or ""
    if raw and "://" not in raw:
        raw = "http://" + raw
    return raw


def _resolve_proxy(cfg):
    """返回本次请求要使用的代理 dict，或 None（直连）。显式配置优先于系统代理。"""
    explicit = str(cfg.get("http_proxy") or "").strip()
    if explicit:
        return _parse_proxy(explicit, probe_bare=True)
    raw = _system_proxy()
    if not raw:
        return None
    now = time.time()
    cached = _PROXY_CACHE.get(raw)
    if cached and cached[0] > now:
        return cached[1]
    proxy = _parse_proxy(raw, probe_bare=True)
    _PROXY_CACHE[raw] = (now + _PROXY_TTL, proxy)
    return proxy


# ---------- 传输 ----------
def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("SOCKS5 代理意外断开连接")
        buf += chunk
    return buf


def _socks5_socket(proxy, host, port, timeout):
    s = socket.create_connection((proxy["host"], proxy["port"]), timeout=timeout)
    try:
        s.settimeout(timeout)
        if proxy.get("user"):
            s.sendall(b"\x05\x02\x00\x02")
            resp = _recv_exact(s, 2)
            if resp[1] != 0x02:
                raise OSError("SOCKS5 代理要求用户名密码认证")
            u = proxy["user"].encode("utf-8")
            p = (proxy.get("pwd") or "").encode("utf-8")
            s.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(p)]) + p)
            if _recv_exact(s, 2)[1] != 0x00:
                raise OSError("SOCKS5 用户名密码认证失败")
        else:
            s.sendall(b"\x05\x01\x00")
            resp = _recv_exact(s, 2)
            if resp[0] != 0x05:
                raise OSError("该端口不是 SOCKS5 代理")
            if resp[1] != 0x00:
                raise OSError("SOCKS5 代理不接受免认证连接")
        hb = host.encode("idna")
        if len(hb) > 255:
            raise OSError("主机名过长")
        s.sendall(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + struct.pack(">H", int(port)))
        rep = _recv_exact(s, 4)
        if rep[1] != 0:
            raise OSError("SOCKS5 代理连接目标失败（code=%d）" % rep[1])
        if rep[3] == 1:
            _recv_exact(s, 4 + 2)
        elif rep[3] == 3:
            ln = _recv_exact(s, 1)[0]
            _recv_exact(s, ln + 2)
        elif rep[3] == 4:
            _recv_exact(s, 16 + 2)
        return s
    except Exception:
        try:
            s.close()
        except Exception:
            pass
        raise


def _open_conn(route, host, port, timeout):
    """建立到目标 https 主机的 HTTPConnection（可能经 HTTP 或 SOCKS5 代理）。"""
    ctx = ssl.create_default_context()
    if route is None:
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    if route["kind"] == "socks5":
        raw = _socks5_socket(route, host, port, timeout)
        try:
            tls = ctx.wrap_socket(raw, server_hostname=host)
        except Exception:
            try:
                raw.close()
            except Exception:
                pass
            raise
        tls.settimeout(timeout)
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
        conn.sock = tls
        return conn
    conn = http.client.HTTPSConnection(route["host"], route["port"], timeout=timeout, context=ctx)
    tunnel_headers = None
    if route.get("user"):
        token = base64.b64encode(
            ("%s:%s" % (route["user"], route["pwd"] or "")).encode("utf-8")).decode("ascii")
        tunnel_headers = {"Proxy-Authorization": "Basic " + token}
    conn.set_tunnel(host, port, headers=tunnel_headers)
    return conn


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise TranslationCancelled("已停止翻译")


def _timeout(cfg):
    try:
        t = float(cfg.get("timeout", 30) or 30)
    except Exception:
        t = 30.0
    return max(3.0, min(120.0, t))


def _http_error(status, detail, label, hint=""):
    detail = str(detail or "")[:160].replace("\n", " ").strip()
    if status in (429, 403):
        return ProviderError(
            "%s 限流或被拒绝访问（HTTP %s）。免费接口请求过快时会这样，请降低并发数或稍后重试。%s"
            % (label, status, hint), retry=True)
    if status == 407:
        return ProviderError("%s 代理认证失败（HTTP 407），请检查「网络代理」的账号密码。" % label,
                             retry=False)
    return ProviderError("%s 请求失败（HTTP %s）%s" % (
        label, status, ("：" + detail) if detail else ""), retry=True)


def _http_call(cfg, provider, method, url, headers=None, body=None, cancel=None):
    """发起 HTTPS 请求并返回响应文本；失败抛 ProviderError。

    路由策略：
    - 显式配置了代理：只走该代理；
    - 跟随系统代理：谷歌优先代理（国内直连通常不通）、微软优先直连、失败再换另一条路；
    - 没有代理：直连。
    """
    _check_cancel(cancel)
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    label = PROVIDER_NAME.get(provider, provider)
    if provider == "google":
        hint = ("中国大陆通常无法直连谷歌，请在「翻译设置 → 网络代理」填写代理"
                "（支持 http:// 与 socks5://），或改用微软免费接口。")
    else:
        hint = "若处于需要代理的网络环境，可在「翻译设置 → 网络代理」填写代理。"

    proxy = _resolve_proxy(cfg)
    explicit = bool(str(cfg.get("http_proxy") or "").strip())
    if proxy is None:
        routes = [None]
    elif explicit:
        routes = [proxy]
    elif provider == "google":
        routes = [proxy, None]
    else:
        routes = [None, proxy]

    timeout = _timeout(cfg)
    now = time.time()
    alive = [r for r in routes if _ROUTE_FAIL.get(_route_key(provider, r), 0.0) <= now]
    if alive:
        routes = alive
    last_exc = None
    for route in routes:
        _check_cancel(cancel)
        conn = None
        try:
            conn = _open_conn(route, host, port, timeout)
            hdrs = {"User-Agent": _UA, "Connection": "close"}
            if headers:
                hdrs.update(headers)
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            if status >= 400:
                raise _http_error(status, raw.decode("utf-8", "replace")[:300], label, hint)
            return raw.decode("utf-8", "replace")
        except ProviderError:
            raise
        except TranslationCancelled:
            raise
        except (ssl.SSLError, socket.timeout, TimeoutError, OSError,
                http.client.HTTPException) as exc:
            last_exc = exc
            cooldown = _ROUTE_COOLDOWN["direct" if route is None else "proxy"]
            _ROUTE_FAIL[_route_key(provider, route)] = time.time() + cooldown
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    via = "（已尝试代理与直连）" if len(routes) > 1 else (
        "（经代理）" if routes and routes[0] is not None else "")
    raise ProviderError("%s 连接失败%s：%s。无法访问 %s。%s" % (
        label, via, last_exc, host, hint), retry=True)


# ---------- 谷歌 ----------
def _google_call(text, cfg, cancel=None):
    _check_cancel(cancel)
    sl = str(cfg.get("source_lang") or "auto").strip() or "auto"
    tl = str(cfg.get("target_lang") or "zh-CN").strip() or "zh-CN"
    query = urllib.parse.urlencode({
        "client": "gtx", "sl": sl, "tl": tl, "dt": "t", "q": text,
    })
    raw = _http_call(cfg, "google", "GET", GOOGLE_URL + "?" + query,
                     headers={"Accept": "application/json,text/plain,*/*"}, cancel=cancel)
    try:
        data = json.loads(raw)
    except Exception:
        raise ProviderError("谷歌翻译返回无法解析（可能被限流或返回了验证页面）", retry=True)
    try:
        segments = data[0] or []
        out = "".join(str(seg[0]) for seg in segments if seg and seg[0])
    except Exception:
        raise ProviderError("谷歌翻译返回格式异常", retry=True)
    if not str(out).strip():
        raise ProviderError("谷歌翻译返回空结果", retry=True)
    return out


def _google_many(texts, cfg, cancel=None):
    return [_google_call(t, cfg, cancel) for t in texts]


# ---------- 微软 ----------
def _ms_many(texts, cfg, cancel=None):
    _check_cancel(cancel)
    src = _ms_lang(cfg.get("source_lang"))
    tgt = _ms_lang(cfg.get("target_lang"), auto_empty=False) or "zh-Hans"
    query = urllib.parse.urlencode({
        "from": src, "to": tgt, "isEnterpriseClient": "false",
    })
    body = json.dumps(list(texts), ensure_ascii=False).encode("utf-8")
    raw = _http_call(cfg, "microsoft", "POST", MS_URL + "?" + query,
                     headers={"Content-Type": "application/json", "Accept": "application/json"},
                     body=body, cancel=cancel)
    try:
        data = json.loads(raw)
    except Exception:
        raise ProviderError("微软翻译返回无法解析（接口可能已变更或被限流）", retry=True)
    if not isinstance(data, list) or len(data) != len(texts):
        raise ProviderError("微软翻译返回格式异常", retry=True)
    out = []
    for item in data:
        trans = (item or {}).get("translations") or []
        out.append(str((trans[0] or {}).get("text") or "") if trans else "")
    if not any(s.strip() for s in out):
        raise ProviderError("微软翻译返回空结果", retry=True)
    return out


# ---------- 控制符保护 ----------
# 用带捕获组的 split 保留控制符：re.split("(pattern)", text) 结果里控制符与普通片段交替出现
_TOKEN_PARTS = re.compile("(" + TOKEN.pattern + ")")


def _preserve_tokens(text, call_many, cfg, cancel=None):
    """先整句翻译并校验控制符；若机器翻译挪动/改写了 [var]{tag}，改为只翻普通片段。

    纯占位符/纯符号/单字母文本（如 [name]、[page]、{#auto_page}A）不送翻译，原样返回，
    否则机器翻译会把 [name] 翻成 [姓名] 导致控制符校验永远失败、批量出现大量报错。
    """
    if not has_translatable_text(text):
        return text
    first = call_many([text], cfg, cancel)[0]
    if (first.strip() and tags_of(first) == tags_of(text)
            and not is_prompt_leak(text, first)):
        return first.strip()
    parts = _TOKEN_PARTS.split(text)
    idxs = [i for i, p in enumerate(parts)
            if p and not TOKEN.fullmatch(p) and p.strip() and has_translatable_text(p)]
    if not idxs:
        return text
    vals = call_many([parts[i] for i in idxs], cfg, cancel)
    out_parts = list(parts)
    for i, v in zip(idxs, vals):
        out_parts[i] = str(v).strip()
    result = "".join(out_parts).strip()
    if tags_of(result) != tags_of(text):
        raise ProviderError("译文破坏了控制符/变量占位符，已丢弃", retry=True)
    if is_prompt_leak(text, result):
        raise ProviderError("翻译接口返回了异常提示文本，已丢弃", retry=True)
    return result


def translate_text(text, cfg, provider=None, cancel=None):
    """按指定/配置的免费接口翻译单条文本，返回带控制符校验的译文。"""
    if not text or not text.strip():
        return text
    p = normalize_provider(provider or cfg.get("provider"))
    if p == "google":
        return _preserve_tokens(text, _google_many, cfg, cancel)
    if p == "microsoft":
        return _preserve_tokens(text, _ms_many, cfg, cancel)
    raise ProviderError("未知的翻译接口: %s" % p)
