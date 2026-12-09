"""
mcwfix_net.py —— 传输层

只用 urllib 走纯 HTTP：一条 keep-alive 连接复用，代理自动探测、连不上自动降级直连。
不驱动浏览器、不依赖第三方库。

站点若整个域名挂在 Cloudflare 的 JS 挑战后面，这套客户端过不去——那是浏览器才能过的
东西，本工具不做，也不假装能做。遇到挑战会明确报错，而不是偷偷起个浏览器。
"""
from __future__ import annotations

import gzip
import http.client
import http.cookiejar
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


class NetError(RuntimeError):
    """网络/协议层错误。"""


class CloudflareBlocked(NetError):
    """被 Cloudflare 的挑战页拦住了（站点认为我们是机器人）。"""


class ApiError(RuntimeError):
    """MediaWiki API 返回 error 对象。"""

    def __init__(self, code, info, raw=None):
        self.code = code
        self.info = info
        self.raw = raw
        super().__init__("%s: %s" % (code, info))


# --------------------------------------------------------------------------- #
# 通用风控参数合并
# --------------------------------------------------------------------------- #
def api_params(params, post=False):
    p = dict(params)
    p.setdefault("format", "json")
    p.setdefault("formatversion", "2")
    if not post:
        p.setdefault("maxlag", "5")
    return p


def parse_api_json(text, where=""):
    """把 API 返回的文本解析为 dict；遇到挑战页/非 JSON 时给出可读错误。"""
    s = text.lstrip()
    if s.startswith("<"):
        low = s[:4000].lower()
        if "cf-chl" in low or "please wait" in low or "just a moment" in low or "challenge" in low:
            raise CloudflareBlocked(
                "%s 被 Cloudflare 的 JS 挑战页拦截。本工具只走纯 HTTP，绕不过挑战；"
                "可试试 --cookie-file 带上浏览器导出的 cookies.txt。" % (where or "请求"))
        raise NetError("%s 返回了 HTML 而不是 JSON：%s" % (where or "请求", s[:200]))
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise NetError("%s 返回的不是 JSON（%s）：%s" % (where or "请求", exc, s[:200]))


def check_api_error(data, where=""):
    if isinstance(data, dict) and "error" in data:
        err = data["error"]
        raise ApiError(err.get("code", "unknown"), err.get("info", ""), data)


# --------------------------------------------------------------------------- #
# 传输方式一：纯 HTTP
# --------------------------------------------------------------------------- #
def load_netscape_cookies(jar, path, api_url):
    """读浏览器导出的 Netscape cookies.txt（含 cf_clearance 等）。"""
    host = urllib.parse.urlsplit(api_url).hostname or ""
    n = 0
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("#") or not line.strip():
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 7:
                continue
            domain, _flag, cpath, secure, expires, name, value = parts[:7]
            dom = domain.lstrip("#HttpOnly_").lstrip(".")
            if host and not (host == dom or host.endswith("." + dom)):
                continue
            c = http.cookiejar.Cookie(
                version=0, name=name, value=value, port=None, port_specified=False,
                domain=domain, domain_specified=domain.startswith("."), domain_initial_dot=False,
                path=cpath, path_specified=True, secure=(secure == "TRUE"),
                expires=int(expires) if expires.isdigit() and int(expires) > 0 else None,
                discard=False, comment=None, comment_url=None, rest={}, rfc2109=False,
            )
            jar.set_cookie(c)
            n += 1
    return n


class HttpTransport:
    """纯 HTTP 通道，复用一条 keep-alive 连接（顺带支持环境变量里的代理）。

    实测：每次新建连接约 750ms，复用连接约 370ms —— 批量编辑时这点差距很可观。
    """

    name = "http"

    def __init__(self, api_url, user_agent, jar_path=None, cookie_file=None, timeout=90,
                 proxy="auto"):
        self.api = api_url
        u = urllib.parse.urlsplit(api_url)
        self.scheme = u.scheme or "https"
        self.host = u.hostname
        self.port = u.port or (443 if self.scheme == "https" else 80)
        self.path = u.path or "/api.php"
        self.ua = user_agent.encode("latin-1", "replace").decode("latin-1")
        self.timeout = timeout
        if jar_path:
            self.jar = http.cookiejar.MozillaCookieJar(jar_path)
            if os.path.exists(jar_path):
                try:
                    self.jar.load(ignore_discard=True, ignore_expires=True)
                except Exception:
                    pass
        else:
            self.jar = http.cookiejar.CookieJar()
        self.jar_path = jar_path
        if cookie_file:
            load_netscape_cookies(self.jar, cookie_file, api_url)
        self.proxy_mode = (proxy or "auto").strip()
        self.proxy = self._detect_proxy()
        self._proxy_fallback = False
        self._conn = None

    # -- 连接管理 ---------------------------------------------------------- #
    def _detect_proxy(self):
        mode = self.proxy_mode
        if mode.lower() in ("none", "off", "direct", "no"):
            return None
        if mode.lower() != "auto":
            raw = mode if "://" in mode else "http://" + mode
            pu = urllib.parse.urlsplit(raw)
            if (pu.scheme or "").lower().startswith("socks"):
                raise NetError("不支持 SOCKS 代理（只支持 http/https 代理）：%s" % mode)
            if not pu.hostname:
                raise NetError("代理地址看不懂：%s" % mode)
            return (pu.hostname, pu.port or 80)
        try:
            proxies = urllib.request.getproxies()
        except Exception:
            return None
        raw = proxies.get(self.scheme) or proxies.get("all")
        if not raw:
            return None
        for item in (proxies.get("no") or "").split(","):
            item = item.strip().lstrip(".")
            if item and (self.host == item or self.host.endswith("." + item)):
                return None
        if "://" not in raw:
            raw = "http://" + raw
        pu = urllib.parse.urlsplit(raw)
        return (pu.hostname, pu.port or 80) if pu.hostname else None

    def _new_conn(self):
        if self.scheme == "https":
            ctx = ssl.create_default_context()
            if self.proxy:
                c = http.client.HTTPSConnection(self.proxy[0], self.proxy[1],
                                                timeout=self.timeout, context=ctx)
                c.set_tunnel(self.host, self.port)
            else:
                c = http.client.HTTPSConnection(self.host, self.port,
                                                timeout=self.timeout, context=ctx)
        else:
            if self.proxy:
                c = http.client.HTTPConnection(self.proxy[0], self.proxy[1], timeout=self.timeout)
                c.set_tunnel(self.host, self.port)
            else:
                c = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        return c

    def _drop_conn(self):
        try:
            if self._conn:
                self._conn.close()
        except Exception:
            pass
        self._conn = None

    def save_cookies(self):
        if self.jar_path:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(self.jar_path)), exist_ok=True)
                self.jar.save(ignore_discard=True, ignore_expires=True)
            except Exception:
                pass

    # -- 请求 -------------------------------------------------------------- #
    def _once(self, url_path, data=None):
        if self._conn is None:
            self._conn = self._new_conn()
        headers = {"User-Agent": self.ua, "Accept": "application/json",
                   "Accept-Encoding": "gzip"}
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            headers["Content-Length"] = str(len(data))
        req = urllib.request.Request(self.api + url_path, data=data, headers=headers)
        self.jar.add_cookie_header(req)
        if req.get_header("Cookie"):
            headers["Cookie"] = req.get_header("Cookie")
        method = "POST" if data is not None else "GET"
        self._conn.request(method, url_path, body=data, headers=headers)
        resp = self._conn.getresponse()
        raw = resp.read()
        try:
            self.jar.extract_cookies(resp, req)
        except Exception:
            pass
        if resp.headers.get("Content-Encoding") == "gzip":
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
        if resp.will_close:
            self._drop_conn()
        return resp.status, resp.headers, raw.decode("utf-8", "replace")

    def request(self, params, post=None):
        query = urllib.parse.urlencode(params)
        data = urllib.parse.urlencode(post).encode("utf-8") if post is not None else None
        url_path = self.path + "?" + query
        first_exc = None
        for attempt in range(3):
            try:
                status, headers, text = self._once(url_path, data)
                break
            except CloudflareBlocked:
                raise
            except (http.client.HTTPException, OSError, ssl.SSLError) as exc:
                self._drop_conn()
                if first_exc is None:
                    first_exc = exc
                # 走代理失败 → 关掉代理、改直连再试（很多环境根本不需要代理）
                if self.proxy and not self._proxy_fallback:
                    print("· 代理 %s:%d 连不上（%s），改为直连重试。"
                          % (self.proxy[0], self.proxy[1], exc), file=sys.stderr, flush=True)
                    self.proxy = None
                    self._proxy_fallback = True
                    continue
                if attempt < 2:  # 直连偶发断连：重连一次
                    continue
                extra = "（此前代理也失败：%s）" % first_exc if self._proxy_fallback else ""
                raise NetError("连不上 %s：%s%s" % (self.api, exc, extra))
        else:  # pragma: no cover
            raise NetError("连不上 %s：%s" % (self.api, first_exc))

        if status >= 400:
            low = text[:4000].lower()
            if status in (403, 429, 503) and (
                    "cf-chl" in low or "please wait" in low or "just a moment" in low
                    or (headers.get("Cf-Mitigated") or "").lower() == "challenge"):
                raise CloudflareBlocked("HTTP %d Cloudflare 挑战（%s）" % (status, self.api))
            raise NetError("HTTP %d：%s" % (status, text[:300]))
        return parse_api_json(text, self.api)

    def close(self):
        self.save_cookies()
        self._drop_conn()


class ApiClient:
    """把「传输方式 + MediaWiki 语义」粘在一起。"""

    def __init__(self, api_url, user_agent, cookie_jar=None, cookie_file=None,
                 verbose=False, trace=False, proxy="auto"):
        self.api_url = api_url
        self.ua = user_agent
        self.verbose = verbose
        self.cookie_jar = cookie_jar
        self.cookie_file = cookie_file
        self.trace = trace
        self.calls = 0
        self.transport = HttpTransport(api_url, user_agent, jar_path=cookie_jar,
                                       cookie_file=cookie_file, proxy=proxy)

    def call(self, params, post=None, retries=3):
        """调 API，返回 dict；自动处理 maxlag / 429 / 瞬时网络错误。"""
        p = api_params(params, post is not None)
        delay = 2.0
        t0 = time.time()
        label = (post or params).get("action", "?")
        for attempt in range(retries + 1):
            try:
                data = self.transport.request(p, post)
                check_api_error(data, self.api_url)
                self.calls += 1
                if self.trace:
                    print("  [req] %s %s  %.0fms" % (
                        "POST" if post is not None else "GET", label, (time.time() - t0) * 1000))
                if isinstance(data, dict) and data.get("error", {}).get("code") == "maxlag":
                    raise ApiError("maxlag", "服务器繁忙")
                return data
            except CloudflareBlocked:
                raise  # 挑战页不会因为重试而消失，直接报错
            except ApiError as exc:
                if exc.code in ("maxlag", "ratelimited", "readonly") and attempt < retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise
            except NetError as exc:
                if attempt >= retries:
                    raise
                time.sleep(delay)
                delay *= 2
        raise NetError("请求失败")

    def close(self):
        try:
            self.transport.close()
        except Exception:
            pass
