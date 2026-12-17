#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mcwfix.py —— 中文 Minecraft Wiki「开发版标记」批量处理工具

工作流
------
1. 正式版发布前：
     python mcwfix.py fetch --name 26.4 --cat "Category:Java版即将到来/26.4" --cat "..." 
   → 把相关页面源码拉到 batches/<name>/pages/，并生成标记清单报告。
   → 你直接在本地改这些 .txt 文件。

2. 随便什么时候想确认「有没有被别人抢先编辑」：
     python mcwfix.py check --name 26.4
   → 逐页比对抓取时的修订号与当前修订号，列出被改过的页面（可直接 --rebase-clean 刷新未被你改的页）。

3. 正式版发布后：
     python mcwfix.py diff  --name 26.4        # 先看你改了哪些
     python mcwfix.py sandbox --name 26.4 --page 某页 --site live   # 可选：先试一次写入
     python mcwfix.py apply --name 26.4 --site live --yes           # 真正上站

读写分离：读命令默认登录（`--anon` 可完全匿名）；写命令（apply / sandbox）必须登录，
且 --site 必填。所有写入都会带 baserevid：如果这页在你抓取之后被别人编辑过，
服务器直接拒绝，工具只记录并跳过，绝不会覆盖别人的修改。

依赖：Python 3.9+，只用标准库；只走纯 HTTP，不驱动浏览器。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import difflib
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mcwfix_net import ApiClient, ApiError, CloudflareBlocked, NetError  # noqa: E402
import mcwfix_review as MR  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "config.json")

DEFAULT_TEMPLATES = [
    "In update", "In dev", "Upcoming", "InUpcoming", "INUpcoming",
    "Added in development", "In development", "Snapshot", "Until", "InUntil",
    "INUntil", "Removed in development", "Removed in snapshot", "Experimental",
    "In exp", "Experimental in development",
]

# 会写 wiki 的命令：必须登录。其余命令一律匿名读取，不读账号、不落 cookie。
WRITE_CMDS = ("apply", "sandbox", "login")

DEFAULT_CATEGORIES = [
    "Category:Java版即将到来/26.4",
    "Category:基岩版即将到来/26.70",
    "Category:Java版即将移除/26.4",
    "Category:基岩版即将移除/26.70",
    "Category:实验性内容/2026 年第 4 次更新",
]

BUILTIN_CONFIG = {
    "live_api": "https://zh.minecraft.wiki/api.php",
    "user_agent": "MCW-ReleaseFixup/1.0 (Minecraft Wiki zh maintenance; contact: your-wiki-username) python-urllib",
    "templates": DEFAULT_TEMPLATES,
    "categories": DEFAULT_CATEGORIES,
    "namespaces": [0],
    "edit_summary": "正式版已发布：同步开发版标记内容（mcwfix）",
    "sandbox_target": "User:{user}/沙盒",
    "batch_size": 20,
    "delay": 0.3,
    "maxlag": 5,
    "accounts": {
        "live": {"user": "", "password": ""},
    },
    "auto_login": True,
    "proxy": "auto",
}

# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def now():
    return _dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S%z")


def today():
    return _dt.date.today().isoformat()


def p(*a, **kw):
    kw.setdefault("flush", True)
    print(*a, **kw)


def sha1_text(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def norm_text(text):
    """统一换行、去掉 BOM，保证本地编辑器改行尾不会产生假 diff。"""
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n")


def read_text(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return norm_text(raw.decode(enc))
        except UnicodeDecodeError:
            continue
    raise SystemExit("读不了 %s：既不是 UTF-8 也不是 GB18030，请另存为 UTF-8。" % path)


def write_text(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def safe_filename(title, pageid):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", title).strip(" .")
    s = re.sub(r"\s+", " ", s)[:70]
    return "%d-%s.txt" % (pageid, s)


ERROR_HINTS = {
    "acct_creation_throttle_hit":
        "匿名编辑要现建临时账号，而这个 IP 10 分钟内已经建过一个。请先 login，或等 10 分钟。",
    "protectedpage": "页面被保护，当前账号无权编辑。",
    "titleblacklist": "标题被标题黑名单禁止。",
    "blocked": "账号/IP 被封禁。",
    "missingtitle": "页面上不存在（需要 --allow-create 才能创建）。",
    "badtoken": "编辑令牌失效（通常是登录状态变了），重跑一次即可。",
    "noedit": "没有编辑权限。",
    "abusefilter-disallowed": "被防滥用过滤器拒绝。",
    "readonly": "站点正处于只读维护。",
}


def hint_for(exc):
    return ERROR_HINTS.get(getattr(exc, "code", ""), "")


def load_config(path):
    cfg = dict(BUILTIN_CONFIG)
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as fh:
            user = json.load(fh)
        if isinstance(user, dict):
            cfg.update(user)
    return cfg


# --------------------------------------------------------------------------- #
# 模板名解析与扫描
# --------------------------------------------------------------------------- #
def norm_tpl_name(name):
    """MediaWiki 规则：首字母不区分大小写，其余区分。"""
    name = name.strip()
    if not name:
        return ""
    left = name.split(":", 1)
    if len(left) == 2 and left[0].strip().lower() == "template":
        name = left[1].strip()
    if not name:
        return ""
    return name[0].lower() + name[1:]


NOISE_PATTERNS = [re.compile(pat, re.S | re.I) for pat in (
    r"<!--.*?-->",
    r"<nowiki\b[^>]*>.*?</nowiki\s*>",
    r"<pre\b[^>]*>.*?</pre\s*>",
    r"<syntaxhighlight\b[^>]*>.*?</syntaxhighlight\s*>",
    r"<source\b[^>]*>.*?</source\s*>",
    r"<math\b[^>]*>.*?</math\s*>",
)]

PREFIX_RE = re.compile(r"^(?:(?:subst|safesubst|msg|msgnw|template)\s*:\s*)+", re.I)
HEADING_RE = re.compile(r"^(={2,6})\s*(.+?)\s*\1\s*$", re.M)
VERSION_RE = re.compile(r"\b(?:je|be)\s*\d+(?:\.\d+)*|\bdrop\s+\d+\s+\d{4}\b|\b\d+d\d+\b|\b\d+(?:\.\d+){1,3}\b", re.I)


VERSION_TOKEN_RE = re.compile(
    r"^(?:(je|be)\s*)?(\d+(?:\.\d+)+|\d+d\d+|drop\s+\d+\s+\d{4})$", re.I)


def split_params(call):
    """把 {{模板|参数…}} 按顶层 | 拆开（照顾嵌套的 {{}} 和 [[]]）。"""
    inner = call[2:-2] if call.startswith("{{") and call.endswith("}}") else call
    parts, cur, depth, i = [], "", 0, 0
    while i < len(inner):
        two = inner[i:i + 2]
        if two in ("{{", "[["):
            depth += 1
            cur += two
            i += 2
            continue
        if two in ("}}", "]]"):
            depth -= 1
            cur += two
            i += 2
            continue
        if inner[i] == "|" and depth == 0:
            parts.append(cur)
            cur = ""
            i += 1
            continue
        cur += inner[i]
        i += 1
    parts.append(cur)
    return parts


def versions_in(call):
    """只看「整个参数值就是一个版本号」的参数，避免把正文里的数字算进来。"""
    out = {}
    for param in split_params(call)[1:]:
        value = param.split("=", 1)[1] if "=" in param else param
        value = re.sub(r"\s+", " ", value.strip())
        m = VERSION_TOKEN_RE.match(value)
        if not m:
            continue
        lab = (m.group(1) or "").lower()
        raw = m.group(2)
        num = re.sub(r"(\d+)d(\d+)", r"\1.\2", raw).lower()
        out[(lab, num)] = {"label": lab, "num": num, "text": (lab + " " + num).strip()}
    return list(out.values())


def version_match(num, target):
    num, target = num.strip(), target.strip()
    if not num or not target:
        return False
    if num == target or num.startswith(target + "."):
        return True
    try:
        return float(num) == float(target)
    except ValueError:
        return False


def mask_noise(text):
    chars = list(text)
    for pat in NOISE_PATTERNS:
        for m in pat.finditer(text):
            for i in range(m.start(), m.end()):
                if chars[i] != "\n":
                    chars[i] = " "
    return "".join(chars)


def _read_name(text, pos):
    """从 {{ 之后读出模板名。"""
    n = len(text)
    while pos < n and text[pos] in " \t\r\n":
        pos += 1
    m = PREFIX_RE.match(text[pos:pos + 120])
    if m:
        pos += m.end()
    start = pos
    while pos < n and text[pos] not in "|}<>\n\r":
        pos += 1
    return text[start:pos].strip(), start


def _extract_call(text, start, limit=400):
    depth = 0
    i = start
    n = min(len(text), start + limit * 4)
    while i < n - 1:
        if text[i] == "{" and text[i + 1] == "{":
            depth += 1
            i += 2
            continue
        if text[i] == "}" and text[i + 1] == "}":
            depth -= 1
            i += 2
            if depth <= 0:
                return text[start:i]
            continue
        i += 1
    return text[start:start + limit]


def scan_markers(text, alias_map):
    """返回页面里所有命中「开发版标记模板」的位置。"""
    masked = mask_noise(text)
    headings = [(m.start(), m.group(2).strip()) for m in HEADING_RE.finditer(masked)]
    hits = []
    for m in re.finditer(r"\{\{", masked):
        name, _pos = _read_name(masked, m.end())
        if not name or len(name) > 80:
            continue
        key = norm_tpl_name(name)
        canonical = alias_map.get(key)
        if not canonical:
            continue
        call = _extract_call(masked, m.start())
        line = masked.count("\n", 0, m.start()) + 1
        section = ""
        for off, title in headings:
            if off < m.start():
                section = title
            else:
                break
        hits.append({
            "template": canonical,
            "as_written": name,
            "line": line,
            "section": section,
            "call": re.sub(r"\s+", " ", call)[:220],
            "versions": versions_in(call),
        })
    return hits


# --------------------------------------------------------------------------- #
# 语法检查：括号 / 标签是否配对
# --------------------------------------------------------------------------- #
LINT_TAGS = ("ref", "gallery", "nowiki", "syntaxhighlight", "source", "math",
             "pre", "poem", "blockquote", "div", "span", "table", "code")


def _line_of(text, pos):
    return text.count("\n", 0, max(0, pos)) + 1


def _context(text, pos, width=60):
    a = max(0, text.rfind("\n", 0, pos) + 1)
    b = text.find("\n", pos)
    if b < 0:
        b = len(text)
    line = text[a:b].strip()
    if len(line) > width:
        line = line[:width] + "…"
    return line


def _mask_span(text, pattern):
    """把匹配到的片段替换成等长空格（保留换行），避免里面的符号干扰括号检查。"""
    def repl(m):
        return re.sub(r"[^\n]", " ", m.group(0))
    return re.sub(pattern, repl, text, flags=re.S | re.I)


def mask_balanced(masked, op, cl):
    """把成对的 {{...}} 整段遮成空格；没配对的留着，好让后面的检查抓到。"""
    out = list(masked)
    stack, i = [], 0
    while i < len(masked):
        if masked[i:i + 2] == op:
            stack.append(i)
            i += 2
            continue
        if masked[i:i + 2] == cl and stack:
            start = stack.pop()
            for j in range(start, i + 2):
                if out[j] != "\n":
                    out[j] = " "
            i += 2
            continue
        i += 1
    return "".join(out)


def _token_balance(masked, op, cl, label, src, issues):
    """只看成对符号的配对与嵌套；单个符号不参与判断（三花括号等写法太容易误报）。"""
    depth = i = 0
    n_open = n_close = 0
    first_neg = None
    while i < len(masked):
        pair = masked[i:i + 2]
        if pair == op:
            depth += 1
            n_open += 1
            i += 2
            continue
        if pair == cl:
            depth -= 1
            n_close += 1
            if depth < 0 and first_neg is None:
                first_neg = i
            i += 2
            continue
        i += 1
    if n_open == n_close and depth == 0 and first_neg is None:
        return
    pos = first_neg if first_neg is not None else len(masked)
    issues.append({
        "kind": label,
        "line": _line_of(src, pos),
        "msg": "%s括号不配对：%s %d 个 / %s %d 个" % (label, op, n_open, cl, n_close),
        "context": _context(src, pos),
    })


def lint_text(text):
    """检查 {{}}、[[]]、表格 {| |}、常用标签是否成对。返回问题列表。"""
    masked = mask_noise(text)
    # <code> 里常出现 [ -A, A) 这类写法，不参与括号检查
    masked = _mask_span(masked, r"<code\b[^>]*>.*?</code\s*>")
    issues = []

    # 表格：{| 与 |} 成对。先遮掉成对模板，避免 {{pipe escape|{|…}} 这类字面量误报；
    # 模板参数里嵌的表格不再单独检查（代价可接受）。
    tmasked = mask_balanced(masked, "{{", "}}")
    t_open = len(re.findall(r"(?<!\{)\{\|", tmasked))
    t_close = len(re.findall(r"\|}(?!\})", tmasked))
    if t_open != t_close:
        pos = 0
        for m in re.finditer(r"(?<!\{)\{\|", tmasked):
            pos = m.start()
        issues.append({
            "kind": "表格",
            "line": _line_of(text, pos),
            "msg": "表格不配对：{| %d 个 / |} %d 个" % (t_open, t_close),
            "context": _context(text, pos),
        })

    # 去掉表格标记后，再查花括号（否则 {| 的两个 { 会干扰）
    brace_text = re.sub(r"(?<!\{)\{\|", "   ", masked)
    brace_text = re.sub(r"\|}(?!\})", "  ", brace_text)
    # {{{参数}}} 先整体遮掉，它的三连括号会让普通配对扫描误判
    brace_text = mask_balanced(brace_text, "{{{", "}}}")
    _token_balance(brace_text, "{{", "}}", "模板", text, issues)
    # 链接检查放在「成对模板被整体遮掉」之后：
    # 模板参数里常有 stick[a{{=}}b] 这类方括号，按 wiki 链接去数会全部误报。
    _token_balance(mask_balanced(masked, "{{", "}}"), "[[", "]]", "链接", text, issues)

    low = masked.lower()
    for tag in LINT_TAGS:
        opens = len(re.findall(r"<" + tag + r"\b", low))
        self_closed = len(re.findall(r"<" + tag + r"\b[^>]*?/>", low))
        closes = len(re.findall(r"</" + tag + r"\s*>", low))
        if opens - self_closed != closes:
            pos = low.find("<" + tag)
            issues.append({
                "kind": "标签",
                "line": _line_of(text, max(0, pos)),
                "msg": "标签 <%s> 不配对：<%d 个 / </%d 个" % (tag, opens - self_closed, closes),
                "context": _context(text, max(0, pos)),
            })
    return issues


# --------------------------------------------------------------------------- #
# API 封装
# --------------------------------------------------------------------------- #
class Wiki:
    def __init__(self, api_url, cfg, args, auto_login=True, persist_cookies=True,
                 require_login=False):
        self.cfg = cfg
        self.api_url = api_url
        self.site_key = "live"
        jar = args.jar or ((os.path.join(HERE, "session.cookies.txt")
                            if persist_cookies else None))
        self.client = ApiClient(
            api_url, cfg["user_agent"], cookie_jar=jar, cookie_file=args.cookie_file,
            verbose=args.verbose, trace=getattr(args, "trace", False),
            proxy=getattr(args, "proxy", None) or cfg.get("proxy", "auto"),
        )
        self._csrf = None
        self._userinfo = None
        self.logged_in = None
        self.article_path = "/wiki/"
        self.login_note = ""
        # 写操作不受 auto_login 配置影响：始终走登录，失败即退出。
        if require_login or (auto_login and cfg.get("auto_login", True)):
            if require_login and not any(self.account()) \
                    and not (jar and os.path.exists(jar)):
                raise SystemExit(self._need_login_msg())
            self.try_login(require_login)

    def _need_login_msg(self):
        return ("写操作必须登录，当前是匿名。任选一种方式提供账号密码：\n"
                "  1. config.json 的 accounts.live 填 user / password"
                "（机器人密码写成 用户名@机器人名）\n"
                "  2. 环境变量 MCW_USER / MCW_PASS\n"
                "  3. 先跑一次 mcwfix login")

    def close(self):
        self.client.close()

    # -- 基础 -------------------------------------------------------------- #
    def call(self, params, post=None, retries=3):
        return self.client.call(params, post=post, retries=retries)

    def siteinfo(self):
        d = self.call({"action": "query", "meta": "siteinfo", "siprop": "general"})
        g = d["query"]["general"]
        self.article_path = g.get("articlepath", "/wiki/")
        return g

    def whoami(self, force=False):
        if not force and self._userinfo:
            return self._userinfo
        d = self.call({"action": "query", "meta": "userinfo", "uiprop": "rights"})
        ui = d["query"]["userinfo"]
        self._userinfo = ui
        self.logged_in = not ui.get("anon")
        return ui

    def account(self):
        """从 config 里取该站点的账号（live / test 各自一份）。"""
        acct = (self.cfg.get("accounts") or {}).get(self.site_key) or {}
        user = acct.get("user") or ""
        pwd = acct.get("password") or ""
        if not user:
            user = os.environ.get("MCW_USER_" + self.site_key.upper()) or \
                os.environ.get("MCW_USER") or ""
        if not pwd:
            pwd = os.environ.get("MCW_PASS_" + self.site_key.upper()) or \
                os.environ.get("MCW_PASS") or ""
        return user, pwd

    def try_login(self, require_login=False):
        """登录。require_login=True（写操作）时，最终不是登录态就直接退出。

        先查现有 cookie：已经登录就不再登一次——MediaWiki 对 bot 密码会话拒绝重复登录
        （loginfailed: Cannot log in when using BotPasswordSessionProvider sessions）。
        """
        try:
            ui = self.whoami()
        except Exception:
            ui = None
        if ui is not None and not ui.get("anon"):
            self.login_note = "已登录（复用 cookie）：%s" % ui.get("name")
            return

        user, pwd = self.account()
        if not user or not pwd:
            if require_login:
                raise SystemExit(self._need_login_msg() if ui is not None
                                 else "连不上站点，取不到登录状态；先跑一次 probe 看看网络。")
            self.login_note = "匿名" if ui is not None else ""
            return
        try:
            ui = self.login(user, pwd)
            self.login_note = "已登录：%s" % ui.get("name")
            if self.can("edit") is False:
                self.login_note += "（警告：无 edit 权限）"
        except Exception as exc:
            if require_login:
                raise SystemExit("登录失败：%s" % exc)
            self.login_note = "自动登录失败（%s），按匿名继续" % exc
            p("· %s" % self.login_note)

    def can(self, right):
        """查当前账号是否有某权限；查不到就返回 None。"""
        try:
            return right in (self.whoami().get("rights") or [])
        except Exception:
            return None

    def login(self, user, password):
        tok = self.call({"action": "query", "meta": "tokens", "type": "login"})
        token = tok["query"]["tokens"]["logintoken"]
        d = self.call({}, post={"action": "login", "lgname": user,
                                "lgpassword": password, "lgtoken": token})
        self._userinfo = None
        res = d.get("login", {})
        if res.get("result") != "Success":
            raise ApiError("loginfailed", res.get("reason") or res.get("result", "登录失败"))
        self._csrf = None
        return self.whoami()

    def csrf(self, force=False):
        if force or not self._csrf:
            d = self.call({"action": "query", "meta": "tokens", "type": "csrf"})
            self._csrf = d["query"]["tokens"]["csrftoken"]
        return self._csrf

    # -- 读 ---------------------------------------------------------------- #
    def category_members(self, cat, ns_list, limit=500):
        out, cont = [], {}
        while True:
            params = {"action": "query", "list": "categorymembers", "cmtitle": cat,
                      "cmlimit": str(limit)}
            if ns_list:
                params["cmnamespace"] = "|".join(str(n) for n in ns_list)
            params.update(cont)
            d = self.call(params)
            out.extend(d["query"].get("categorymembers", []))
            if "continue" in d:
                cont = d["continue"]
                time.sleep(self.cfg["delay"])
            else:
                break
        return out

    def page_contents(self, titles):
        """批量取源码：[{'title','pageid','revid','timestamp','user','comment','content'}]"""
        res = []
        size = int(self.cfg["batch_size"])
        for i in range(0, len(titles), size):
            chunk = titles[i:i + size]
            d = self.call({
                "action": "query", "prop": "revisions",
                "rvprop": "content|ids|timestamp|user|comment", "rvslots": "main",
                "titles": "|".join(chunk), "redirects": "0",
            })
            pages = d["query"].get("pages", [])
            by_title = {}
            for pg in pages:
                if pg.get("missing") or pg.get("invalid"):
                    continue
                rev = (pg.get("revisions") or [None])[0]
                if not rev:
                    continue
                by_title[pg["title"]] = {
                    "title": pg["title"], "pageid": pg["pageid"], "ns": pg["ns"],
                    "revid": rev["revid"], "timestamp": rev.get("timestamp", ""),
                    "user": rev.get("user", ""), "comment": rev.get("comment", ""),
                    "content": (rev.get("slots", {}).get("main", {}) or {}).get("content", ""),
                }
            for t in chunk:
                if t in by_title:
                    res.append(by_title[t])
            time.sleep(self.cfg["delay"])
        return res

    def contents_by_revids(self, revids):
        """一次取多个修订的内容：{revid: text}，用于批量回读校验。"""
        out = {}
        ids = [str(r) for r in revids]
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            d = self.call({"action": "query", "prop": "revisions", "rvprop": "content|ids",
                           "rvslots": "main", "revids": "|".join(chunk)})
            for pg in d["query"].get("pages", []):
                for rev in pg.get("revisions", []) or []:
                    out[rev["revid"]] = (rev.get("slots", {}).get("main", {}) or {}).get("content")
        return out

    def revision_content(self, revid):
        d = self.call({"action": "query", "prop": "revisions", "rvprop": "content",
                       "rvslots": "main", "revids": str(revid)})
        pages = d["query"].get("pages", [])
        if not pages or pages[0].get("missing"):
            return None
        revs = pages[0].get("revisions") or []
        if not revs:
            return None
        return (revs[0].get("slots", {}).get("main", {}) or {}).get("content")

    def current_revs(self, pageids):
        """批量取当前修订信息：{pageid: {...}}；已删除的页面 missing=True。"""
        info = {}
        size = 50
        ids = [str(i) for i in pageids]
        for i in range(0, len(ids), size):
            chunk = ids[i:i + size]
            d = self.call({
                "action": "query", "prop": "revisions",
                "rvprop": "ids|timestamp|user|comment", "rvslots": "main",
                "pageids": "|".join(chunk),
            })
            for pg in d["query"].get("pages", []):
                if pg.get("missing") or pg.get("invalid"):
                    info[pg.get("pageid", -1)] = {"missing": True, "title": pg.get("title", "")}
                    continue
                rev = (pg.get("revisions") or [None])[0]
                info[pg["pageid"]] = {
                    "missing": False, "title": pg["title"],
                    "revid": rev["revid"] if rev else 0,
                    "timestamp": rev.get("timestamp", "") if rev else "",
                    "user": rev.get("user", "") if rev else "",
                    "comment": rev.get("comment", "") if rev else "",
                }
            time.sleep(self.cfg["delay"])
        return info

    def current_contents(self, pageids):
        """批量取当前修订的完整内容：{pageid: {title,revid,...,content}}（50 页/次）。"""
        info = {}
        ids = [str(i) for i in pageids]
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            d = self.call({
                "action": "query", "prop": "revisions",
                "rvprop": "ids|timestamp|user|comment|content|size",
                "rvslots": "main", "pageids": "|".join(chunk),
                "format": "json", "formatversion": "2",
            })
            for pg in d.get("query", {}).get("pages", []):
                if pg.get("missing") or pg.get("invalid"):
                    info[pg.get("pageid")] = {"missing": True, "title": pg.get("title", "")}
                    continue
                rev = (pg.get("revisions") or [{}])[0] or {}
                info[pg["pageid"]] = {
                    "missing": False, "title": pg.get("title"),
                    "revid": rev.get("revid"), "timestamp": rev.get("timestamp", ""),
                    "user": rev.get("user", ""), "comment": rev.get("comment", ""),
                    "size": rev.get("size"),
                    "content": ((rev.get("slots") or {}).get("main") or {}).get("content", ""),
                }
            time.sleep(self.cfg["delay"])
        return info

    def resolve_templates(self, names):
        """把模板名解析到「最终目标模板」，再收集指向它的全部重定向当别名。

        例：Snapshot / In development / Preview / Added in development
        其实是同一个模板，统一归到 Added in development。
        """
        titles = ["Template:" + n for n in names]
        alias_map, canonical_of = {}, {}

        d = self.call({"action": "query", "prop": "info", "redirects": "1",
                       "titles": "|".join(titles)})
        hop = {}
        for r in d["query"].get("redirects", []):
            hop[r["from"]] = r["to"]
        final_of = {}
        for t in titles:
            cur, seen = t, set()
            while cur in hop and cur not in seen:
                seen.add(cur)
                cur = hop[cur]
            final_of[t] = cur

        finals = sorted(set(final_of.values()))
        d2 = self.call({"action": "query", "prop": "redirects", "rdlimit": "max",
                        "titles": "|".join(finals)})
        for pg in d2["query"].get("pages", []):
            canonical = pg["title"].split(":", 1)[1]
            alias_map[norm_tpl_name(canonical)] = canonical
            for rd in pg.get("redirects", []):
                alias_map[norm_tpl_name(rd["title"].split(":", 1)[1])] = canonical

        for name in names:
            canonical = final_of.get("Template:" + name, "Template:" + name).split(":", 1)[1]
            alias_map[norm_tpl_name(name)] = canonical
            canonical_of[name] = canonical
        return alias_map, canonical_of

    # -- 写 ---------------------------------------------------------------- #
    def edit(self, title, text, summary, base_revid, nocreate=True, bot=False,
             watch="nochange", minor=False):
        post = {
            "action": "edit", "title": title, "text": text,
            "token": self.csrf(), "watchlist": watch, "maxlag": str(self.cfg["maxlag"]),
        }
        if base_revid is not None:
            post["baserevid"] = str(base_revid)
        if summary:
            post["summary"] = summary
        if nocreate:
            post["nocreate"] = "1"
        if bot:
            post["bot"] = "1"
        if minor:
            post["minor"] = "1"
        if self.logged_in:
            post["assert"] = "user"
        try:
            return self.call({}, post=post, retries=1)
        except ApiError as exc:
            if exc.code == "badtoken":
                self.csrf(force=True)
                post["token"] = self._csrf
                return self.call({}, post=post, retries=1)
            raise


# --------------------------------------------------------------------------- #
# 三方合并（本地改动 vs 线上新版本）
# --------------------------------------------------------------------------- #
def _edit_ops(base_lines, other_lines):
    sm = difflib.SequenceMatcher(a=base_lines, b=other_lines, autojunk=False)
    return [(i1, i2, other_lines[j1:j2])
            for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal"]


def _overlap(a1, a2, b1, b2):
    """判断两个「基线区间」上的改动是否互相冲突（插入点相同也算冲突）。"""
    if a1 == a2 and b1 == b2:
        return a1 == b1
    if a1 == a2:
        return b1 < a1 < b2
    if b1 == b2:
        return a1 < b1 < a2
    return max(a1, b1) < min(a2, b2)


def _slice_with_ops(base, ops, s, e):
    if s == e:  # 纯插入点：把双方在这个位置的插入内容取出来
        out = []
        for i1, i2, lines in ops:
            if i1 == i2 == s:
                out.extend(lines)
        return out
    out, pos = [], s
    for i1, i2, lines in ops:
        if i2 <= s:
            continue
        if i1 >= e:
            break
        a, b = max(i1, s), min(i2, e)
        out.extend(base[pos:a])
        out.extend(lines)
        pos = b
    out.extend(base[pos:e])
    return out


def merge3(base_text, ours_text, theirs_text, ours_label="本地", theirs_label="线上"):
    """三方合并；返回 (是否无冲突, 文本)。有冲突时用 git 风格标记包住冲突段。"""
    if ours_text == base_text:
        return True, theirs_text
    if theirs_text == base_text:
        return True, ours_text

    bl = base_text.split("\n")
    ol = ours_text.split("\n")
    tl = theirs_text.split("\n")
    oops = _edit_ops(bl, ol)
    tops = _edit_ops(bl, tl)
    pairs = [(o, t) for o in oops for t in tops if _overlap(o[0], o[1], t[0], t[1])]

    if not pairs:
        items = [(i1, i2, lines) for i1, i2, lines in oops] + \
                [(i1, i2, lines) for i1, i2, lines in tops]
        items.sort(key=lambda x: (x[0], x[1]))
        out, pos = [], 0
        for i1, i2, lines in items:
            out.extend(bl[pos:i1])
            out.extend(lines)
            pos = i2
        out.extend(bl[pos:])
        return True, "\n".join(out)

    spans = sorted((min(o[0], t[0]), max(o[1], t[1])) for o, t in pairs)
    clusters = []
    for s0, e0 in spans:
        if clusters and s0 <= clusters[-1][1]:
            clusters[-1] = (clusters[-1][0], max(clusters[-1][1], e0))
        else:
            clusters.append((s0, e0))

    def in_cluster(i1, i2):
        return any(_overlap(i1, i2, s0, e0) for s0, e0 in clusters)

    clean = [(i1, i2, lines) for i1, i2, lines in oops + tops if not in_cluster(i1, i2)]
    items = [(s0, e0, None) for s0, e0 in clusters] + clean
    items.sort(key=lambda x: (x[0], x[1]))

    out, pos = [], 0
    conflicted = False
    for i1, i2, lines in items:
        if i1 < pos:
            continue
        out.extend(bl[pos:i1])
        if lines is None:
            ours_part = _slice_with_ops(bl, oops, i1, i2)
            theirs_part = _slice_with_ops(bl, tops, i1, i2)
            if ours_part == theirs_part:
                # 双方改成了同样的内容（很常见：都删了同一个标记），直接采用
                out.extend(ours_part)
            else:
                conflicted = True
                out.append("<<<<<<< " + ours_label)
                out.extend(ours_part)
                out.append("=======")
                out.extend(theirs_part)
                out.append(">>>>>>> " + theirs_label)
        else:
            out.extend(lines)
        pos = i2
    out.extend(bl[pos:])
    return not conflicted, "\n".join(out)


# --------------------------------------------------------------------------- #
# 批次存储
# --------------------------------------------------------------------------- #
class Batch:
    def __init__(self, name, cfg, create=False):
        self.name = name
        self.dir = os.path.join(HERE, "batches", name)
        self.manifest_path = os.path.join(self.dir, "manifest.json")
        self.state_path = os.path.join(self.dir, "state.json")
        self.cfg = cfg
        self.manifest = None
        self.state = {"pages": {}}
        if create:
            os.makedirs(os.path.join(self.dir, "pages"), exist_ok=True)
            os.makedirs(os.path.join(self.dir, "base"), exist_ok=True)
        if os.path.exists(self.manifest_path):
            with open(self.manifest_path, "r", encoding="utf-8-sig") as fh:
                self.manifest = json.load(fh)
            if os.path.exists(self.state_path):
                with open(self.state_path, "r", encoding="utf-8-sig") as fh:
                    self.state = json.load(fh)

    @property
    def exists(self):
        return self.manifest is not None

    def save_manifest(self):
        write_text(self.manifest_path, json.dumps(self.manifest, ensure_ascii=False, indent=1))

    def save_state(self):
        write_text(self.state_path, json.dumps(self.state, ensure_ascii=False, indent=1))

    def pages(self):
        return self.manifest["pages"] if self.manifest else {}

    def page_file(self, page):
        return os.path.join(self.dir, page["file"])

    def base_file(self, page):
        return os.path.join(self.dir, page.get("base_file") or page["file"].replace("pages", "base", 1))

    def base_text(self, page):
        path = self.base_file(page)
        return read_text(path) if os.path.exists(path) else None

    def local_text(self, page):
        path = self.page_file(page)
        if not os.path.exists(path):
            return None
        return read_text(path)

    def local_modified(self, page):
        text = self.local_text(page)
        return text is not None and sha1_text(text) != page["base_sha1"]

    def state_of(self, page, site="live"):
        ent = self.state["pages"].get(str(page["pageid"]), {})
        return ent.get(site, {}) if isinstance(ent, dict) else {}

    def mark_done(self, page, result, revid=None, site="live"):
        pid = str(page["pageid"])
        ent = self.state["pages"].get(pid)
        if not isinstance(ent, dict):
            ent = {}
        ent[site] = {"result": result, "revid": revid, "at": now()}
        self.state["pages"][pid] = ent


def require_batch(name, cfg):
    b = Batch(name, cfg)
    if not b.exists:
        raise SystemExit("批次 %r 不存在，先运行 fetch。" % name)
    return b


def open_wiki(api, cfg, args, write=False):
    """读操作默认登录（可用 --anon 完全匿名）；写操作必须登录且要求登录成功。

    登录读的好处：请求按账号计限流，不和代理 IP 上的匿名请求抢同一个桶；登录坏了
    在 fetch 阶段就能发现，而不是等到第一次编辑。
    --anon 时既不读账号也不碰 cookie 文件，cookie 只留在内存。
    """
    if write:
        return Wiki(api, cfg, args, auto_login=True, persist_cookies=True,
                    require_login=True)
    anon = bool(getattr(args, "anon", False))
    return Wiki(api, cfg, args, auto_login=not anon, persist_cookies=not anon,
                require_login=False)


# --------------------------------------------------------------------------- #
# 命令：probe
# --------------------------------------------------------------------------- #
def cmd_probe(args, cfg):
    api = cfg["live_api"]
    p("== %s" % api)
    try:
        w = open_wiki(api, cfg, args)
    except NetError as exc:
        raise SystemExit("失败：%s" % exc)
    try:
        g = w.siteinfo()
        ui = w.whoami()
        who = ui.get("name") if ui.get("anon") else "%s（已登录，id=%s）" % (ui.get("name"), ui.get("id"))
        p("  站点：%s（MediaWiki %s）" % (g.get("sitename"), g.get("generator")))
        p("  身份：%s" % who)
        tr = w.client.transport
        p("  通道：%s，代理：%s" % (tr.name, ("%s:%d" % tr.proxy) if tr.proxy else "无（直连）"))
        try:
            tok = w.csrf()
            p("  CSRF：可用（%s）" % ("登录令牌" if not ui.get("anon") else "匿名令牌 %r" % tok))
        except Exception as exc:
            p("  CSRF：不可用 — %s" % exc)
        if ui.get("anon"):
            p("  提示：当前是匿名，只能读。apply / sandbox 一律要求登录，"
              "在 config.json 的 accounts 里填账号密码，或先跑 login。")
    except Exception as exc:
        p("  失败：%s" % exc)
    finally:
        w.close()


# --------------------------------------------------------------------------- #
# 命令：fetch
# --------------------------------------------------------------------------- #
def cmd_fetch(args, cfg):
    name = args.name or _dt.datetime.now().strftime("%Y%m%d-%H%M")
    batch = Batch(name, cfg, create=True)
    if batch.exists and not args.force:
        raise SystemExit("批次 %s 已存在；加 --force 覆盖，或换 --name。" % name)
    if batch.exists and args.force:
        dirty = [pg["title"] for pg in batch.pages().values() if batch.local_modified(pg)]
        if dirty:
            p("注意：批次里有 %d 页本地已修改，重抓会丢弃这些改动：%s" % (len(dirty), "、".join(dirty[:5])))
            if not args.force_discard_edits:
                raise SystemExit("确认要丢弃本地改动就再加 --force-discard-edits。")

    api = cfg["live_api"]
    w = open_wiki(api, cfg, args)
    g = w.siteinfo()
    ui = w.whoami()
    p("== 抓取批次 %s ==" % name)
    p("站点：%s（%s）" % (g.get("sitename"), api))
    p("身份：%s" % (ui.get("name") if ui.get("anon") else "%s（已登录）" % ui.get("name")))
    p("通道：%s" % w.client.transport.name)

    templates = args.template or cfg["templates"]
    alias_map, canonical_of = w.resolve_templates(templates)
    p("模板：%d 个主名 → %d 个可用写法" % (len(set(canonical_of.values())), len(alias_map)))

    cats = args.cat or cfg["categories"]
    ns_list = [int(x) for x in str(args.ns).replace(" ", "").split(",") if x != ""]

    members = {}
    title_cats = {}
    for cat in cats:
        try:
            items = w.category_members(cat, ns_list)
        except ApiError as exc:
            p("  [跳过] %s：%s" % (cat, exc))
            continue
        p("  %-40s %4d 页" % (cat, len(items)))
        for it in items:
            members.setdefault(it["title"], {"title": it["title"], "ns": it["ns"]})
            title_cats.setdefault(it["title"], []).append(cat)

    for extra in (args.extra or []):
        t = extra.strip()
        if t:
            members.setdefault(t, {"title": t, "ns": None})
            title_cats.setdefault(t, []).append("(手动补充)")

    titles = list(members)
    if args.limit:
        titles = titles[:args.limit]
        p("  --limit 生效：只处理前 %d 页" % len(titles))

    p("去重后 %d 页，开始抓源码……" % len(titles))
    fetched = w.page_contents(titles)
    p("  成功取到 %d 页源码" % len(fetched))

    pages, with_marker, total_marks, no_marker = {}, 0, 0, []
    for item in fetched:
        pid = item["pageid"]
        cats_of = title_cats.get(item["title"], [])
        text = norm_text(item["content"])
        hits = scan_markers(text, alias_map)
        if not hits:
            # 只是被模板「传递」进了分类，源码里没有标记 —— 默认不落盘
            no_marker.append(item["title"])
            if not args.keep_all:
                continue
        else:
            with_marker += 1
            total_marks += len(hits)
        fname = safe_filename(item["title"], pid)
        rel = "pages/" + fname
        write_text(os.path.join(batch.dir, rel), text)
        write_text(os.path.join(batch.dir, "base", fname), text)
        pages[str(pid)] = {
            "pageid": pid, "ns": item["ns"], "title": item["title"], "file": rel,
            "base_file": "base/" + fname,
            "base_revid": item["revid"], "base_timestamp": item["timestamp"],
            "base_user": item["user"], "base_comment": item["comment"],
            "base_sha1": sha1_text(text), "bytes": len(text.encode("utf-8")),
            "categories": cats_of, "markers": hits,
        }

    batch.manifest = {
        "batch": name,
        "created_at": now(),
        "site_key": "live",
        "api": api,
        "sitename": g.get("sitename"),
        "article_path": w.article_path,
        "namespaces": ns_list,
        "categories": cats,
        "templates_requested": templates,
        "templates_canonical": canonical_of,
        "alias_map": alias_map,
        "aliases": sorted(set(alias_map.values())),
        "pages": pages,
        "stats": {
            "category_members": len(members),
            "fetched": len(fetched),
            "with_marker": with_marker,
            "markers": total_marks,
            "no_marker": len(no_marker),
            "kept_all": bool(args.keep_all),
        },
        "no_marker_pages": no_marker,
    }
    batch.save_manifest()
    batch.state = {"pages": {}}
    batch.save_state()
    pruned = prune_batch_files(batch)
    if pruned:
        p("  已清理 %d 个本次不再引用的旧文件。" % pruned)
    w.close()

    p("")
    if args.keep_all:
        p("完成：%d 页有标记（共 %d 处）；另 %d 页在分类里但源码无标记，也已保存。"
          % (with_marker, total_marks, len(no_marker)))
    else:
        p("完成：%d 页有标记（共 %d 处），已保存这些页；另有 %d 页只是在分类里但源码无标记，已跳过。"
          % (with_marker, total_marks, len(no_marker)))
        p("（名单在 manifest.json 的 no_marker_pages 里，需要时用 --keep-all 重抓即可连它们一起存。）")
    write_report(batch)
    p("报告：%s" % os.path.join(batch.dir, "report.md"))
    p("批次目录：%s" % batch.dir)


def prune_batch_files(batch):
    """删掉 pages/ 与 base/ 里不再被 manifest 引用的文件（重抓后残留）。"""
    keep = set()
    for pg in batch.pages().values():
        keep.add(pg["file"].replace("\\", "/"))
        keep.add(pg.get("base_file", "").replace("\\", "/"))
    n = 0
    for sub in ("pages", "base"):
        d = os.path.join(batch.dir, sub)
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            rel = sub + "/" + fn
            if rel not in keep:
                try:
                    os.remove(os.path.join(d, fn))
                    n += 1
                except OSError:
                    pass
    return n


def page_url(manifest, title):
    base = manifest["api"].rsplit("/api.php", 1)[0]
    path = manifest.get("article_path") or "/wiki/$1"
    if "$1" not in path:
        path = path.rstrip("/") + "/$1"
    return base + path.replace("$1", urllib.parse.quote(title.replace(" ", "_")))


def plain_section(s):
    """章节标题里常嵌模板/链接，出报告时抹掉，读着清爽些。"""
    for _ in range(2):
        s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    s = re.sub(r"\[\[([^|\]]*\|)?([^\]]*)\]\]", r"\2", s)
    return re.sub(r"\s+", " ", s).strip(" :|")


def filter_markers(pg, only_template=None, only_version=None):
    hs = pg["markers"]
    if only_template:
        key = norm_tpl_name(only_template)
        hs = [h for h in hs if norm_tpl_name(h["template"]) == key]
    if only_version:
        hs = [h for h in hs
              if any(version_match(v["num"], only_version) for v in (h.get("versions") or []))]
    return hs


def write_report(batch, only_template=None, only_version=None, sort="pageid"):
    pages = batch.pages()
    rows = []
    for pg in pages.values():
        hs = filter_markers(pg, only_template, only_version)
        if hs:
            rows.append((pg, hs))
    if sort == "title":
        rows.sort(key=lambda r: r[0]["title"])
    elif sort == "markers":
        rows.sort(key=lambda r: (-len(r[1]), r[0]["pageid"]))
    else:  # 默认按页面 ID，和 pages/ 里的文件名顺序一致
        rows.sort(key=lambda r: r[0]["pageid"])

    by_tpl = {}
    ver_count = {}
    for pg, hs in rows:
        for h in hs:
            by_tpl.setdefault(h["template"], []).append(pg)
            for v in (h.get("versions") or []):
                ver_count[v["num"]] = ver_count.get(v["num"], 0) + 1

    filt = []
    if only_template:
        filt.append("模板 `{{%s}}`" % only_template)
    if only_version:
        filt.append("版本含 `%s`" % only_version)

    lines = []
    lines.append("# 批次 %s 的开发版标记清单" % batch.manifest["batch"])
    lines.append("")
    lines.append("- 生成时间：%s" % now())
    lines.append("- 站点：%s（`%s`）" % (batch.manifest.get("sitename"), batch.manifest["api"]))
    lines.append("- 分类：%s" % "、".join("`%s`" % c for c in batch.manifest["categories"]))
    if filt:
        lines.append("- 筛选：%s" % "、".join(filt))
    lines.append("- 命中页面：**%d**，标记处数：**%d**"
                 % (len(rows), sum(len(hs) for _pg, hs in rows)))
    if ver_count:
        top = sorted(ver_count.items(), key=lambda kv: -kv[1])[:10]
        lines.append("- 标记里出现的版本号（前 10）：%s"
                     % "、".join("`%s`×%d" % (k, v) for k, v in top))
    lines.append("")
    lines.append("## 按模板汇总")
    lines.append("")
    lines.append("| 模板 | 处数 | 页面数 |")
    lines.append("| --- | ---: | ---: |")
    for tpl, plist in sorted(by_tpl.items(), key=lambda kv: -len(kv[1])):
        uniq = len({pg["pageid"] for pg in plist})
        lines.append("| `{{%s}}` | %d | %d |" % (tpl, len(plist), uniq))
    lines.append("")
    lines.append("## 按页面明细")
    lines.append("")
    for pg, hs in rows:
        lines.append("### %s" % pg["title"])
        lines.append("")
        lines.append("- 页面：%s" % page_url(batch.manifest, pg["title"]))
        lines.append("- 文件：`%s`" % pg["file"].replace("\\", "/"))
        lines.append("- 基线修订：%d（%s，%s）" % (pg["base_revid"], pg["base_timestamp"], pg["base_user"]))
        if pg["categories"]:
            lines.append("- 分类：%s" % "、".join(pg["categories"]))
        lines.append("")
        for h in hs:
            secname = plain_section(h["section"])
            sec = "（%s 节）" % secname if secname else ""
            ver = h.get("versions") or []
            vertag = "〔%s〕" % "、".join(v["text"] for v in ver) if ver else ""
            lines.append("- 第 %d 行%s `{{%s}}`%s%s" % (
                h["line"], sec, h["as_written"], vertag,
                ("　`%s`" % h["call"]) if h["call"] and h["call"] != "{{%s}}" % h["as_written"] else ""))
        lines.append("")

    slug = ""
    if only_template:
        slug += "-" + re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "_", only_template)
    if only_version:
        slug += "-v" + re.sub(r"[^0-9A-Za-z.]+", "_", only_version)
    md_path = os.path.join(batch.dir, "report%s.md" % slug)
    write_text(md_path, "\n".join(lines) + "\n")

    tsv = ["title\tpageid\tbase_revid\ttimestamp\tuser\tmarkers\ttemplates\tversions\tfile"]
    for pg, hs in rows:
        vers = sorted({v["num"] for h in hs for v in (h.get("versions") or [])})
        tsv.append("\t".join([
            pg["title"], str(pg["pageid"]), str(pg["base_revid"]), pg["base_timestamp"],
            pg["base_user"], str(len(hs)),
            ",".join(sorted({h["template"] for h in hs})), ",".join(vers),
            pg["file"].replace("\\", "/"),
        ]))
    write_text(os.path.join(batch.dir, "report%s.tsv" % slug), "\n".join(tsv) + "\n")
    return len(rows), sum(len(hs) for _pg, hs in rows), ver_count, md_path


# --------------------------------------------------------------------------- #
# 命令：report / list
# --------------------------------------------------------------------------- #
def cmd_report(args, cfg):
    b = require_batch(args.name, cfg)
    n_pages, n_marks, vers, md_path = write_report(b, args.template, args.version, args.sort)
    p("批次 %s：%d 个页面，%d 处标记%s" % (
        args.name, n_pages, n_marks,
        ("（筛选：%s）" % "、".join(x for x in [
            "模板 %s" % args.template if args.template else "",
            "版本 %s" % args.version if args.version else ""] if x)) if (args.template or args.version) else ""))
    if vers:
        p("  版本分布：" + "，".join("%s×%d" % (k, v) for k, v in
                                sorted(vers.items(), key=lambda kv: -kv[1])[:8]))
    rows = []
    for pg in b.pages().values():
        hs = filter_markers(pg, args.template, args.version)
        if hs:
            rows.append((pg, hs))
    if args.sort == "title":
        rows.sort(key=lambda r: r[0]["title"])
    elif args.sort == "markers":
        rows.sort(key=lambda r: (-len(r[1]), r[0]["pageid"]))
    else:
        rows.sort(key=lambda r: r[0]["pageid"])
    for pg, hs in rows[: args.limit or len(rows)]:
        p("  %-40s %2d 处  %s" % (pg["title"], len(hs),
                                 ", ".join(sorted({h["template"] for h in hs}))))
    if args.limit and len(rows) > args.limit:
        p("  …… 还有 %d 页" % (len(rows) - args.limit))
    p("")
    p("明细报告：%s" % md_path)


# --------------------------------------------------------------------------- #
# 命令：rescan（只重扫本地源码，不联网）
# --------------------------------------------------------------------------- #
def cmd_rescan(args, cfg):
    b = require_batch(args.name, cfg)
    alias_map = b.manifest.get("alias_map") or defaultdict_alias(b.manifest)
    if args.template:
        w = open_wiki(b.manifest["api"], cfg, args)
        alias_map, canonical_of = w.resolve_templates(args.template)
        b.manifest["templates_requested"] = args.template
        b.manifest["templates_canonical"] = canonical_of
        b.manifest["alias_map"] = alias_map
        b.manifest["aliases"] = sorted(set(alias_map.values()))
        w.close()
    n_marks = n_pages = 0
    for pg in b.pages().values():
        text = b.local_text(pg)
        if text is None:
            continue
        pg["markers"] = scan_markers(text, alias_map)
        if pg["markers"]:
            n_pages += 1
            n_marks += len(pg["markers"])
    b.save_manifest()
    n, m, vers, _md = write_report(b)
    p("重扫完成：%d 页有标记，%d 处标记" % (n_pages, n_marks))
    if vers:
        p("版本分布：" + "，".join("%s×%d" % (k, v) for k, v in
                              sorted(vers.items(), key=lambda kv: -kv[1])[:10]))


# --------------------------------------------------------------------------- #
# 命令：lint（语法自检）
# --------------------------------------------------------------------------- #
def cmd_lint(args, cfg):
    b = require_batch(args.name, cfg)
    pages = list(b.pages().values())
    if args.only:
        want = {t.strip() for t in args.only}
        pages = [pg for pg in pages if pg["title"] in want]
    if args.changed:
        pages = [pg for pg in pages if b.local_modified(pg)]
    pages = _sort_pages(pages, args.sort)

    bad, checked = [], 0
    for pg in pages:
        text = b.local_text(pg)
        if text is None:
            continue
        checked += 1
        issues = lint_text(text)
        if issues:
            bad.append((pg, issues))

    p("== 语法检查：%d 页 ==" % checked)
    for pg, issues in bad:
        p("  [问题] %s（%d）  %s" % (pg["title"], pg["pageid"], pg["file"].replace("\\", "/")))
        for it in issues[:6]:
            p("      第 %-5d 行  %s" % (it["line"], it["msg"]))
            if it["context"]:
                p("                  %s" % it["context"])
        if len(issues) > 6:
            p("      …… 另有 %d 条" % (len(issues) - 6))
    p("")
    if not bad:
        p("全部通过：%d 页括号与标签都成对。" % checked)
        return
    p("有 %d 页存在问题（共 %d 条）。" % (len(bad), sum(len(i) for _pg, i in bad)))

    lines = ["# 批次 %s 语法检查" % args.name, "", "- 时间：%s" % now(),
             "- 检查 %d 页，问题 %d 页" % (checked, len(bad)), ""]
    for pg, issues in bad:
        lines.append("## %s（%d）" % (pg["title"], pg["pageid"]))
        lines.append("")
        lines.append("- 文件：`%s`" % pg["file"].replace("\\", "/"))
        for it in issues:
            lines.append("- 第 %d 行：%s" % (it["line"], it["msg"]))
            if it["context"]:
                lines.append("  ```")
                lines.append("  " + it["context"])
                lines.append("  ```")
        lines.append("")
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    write_text(os.path.join(b.dir, "lint-%s.md" % stamp), "\n".join(lines) + "\n")
    p("报告：%s" % os.path.join(b.dir, "lint-%s.md" % stamp))
    if args.fail_on_issue:
        raise SystemExit(3)


# --------------------------------------------------------------------------- #
# 命令：check
# --------------------------------------------------------------------------- #
def cmd_check(args, cfg):
    b = require_batch(args.name, cfg)
    api = cfg["live_api"]
    w = open_wiki(api, cfg, args)
    pages = list(b.pages().values())
    if args.only:
        want = {t.strip() for t in args.only}
        pages = [pg for pg in pages if pg["title"] in want]
    p("== 检查 %d 页在当前站点上的状态（%s）==" % (len(pages), api))
    curr = w.current_revs([pg["pageid"] for pg in pages])

    rows, n_conf, n_local, n_missing = [], 0, 0, 0
    for pg in pages:
        cur = curr.get(pg["pageid"], {"missing": True})
        local = b.local_modified(pg)
        if local:
            n_local += 1
        if cur.get("missing"):
            n_missing += 1
            status = "页面已不存在"
            n_conf += 1
        elif cur["revid"] != pg["base_revid"]:
            n_conf += 1
            status = "被他人编辑"
        elif cur.get("title") and cur["title"] != pg["title"]:
            status = "标题已更改"
        else:
            status = "未变动"
        rows.append({
            "title": pg["title"], "pageid": pg["pageid"], "file": pg["file"],
            "status": status, "local": local,
            "base_revid": pg["base_revid"], "cur_revid": cur.get("revid"),
            "cur_user": cur.get("user", ""), "cur_time": cur.get("timestamp", ""),
            "cur_comment": cur.get("comment", ""),
            "markers": len(pg["markers"]),
        })

    order = {"被他人编辑": 0, "页面已不存在": 1, "标题已更改": 2, "未变动": 3}
    rows.sort(key=lambda r: (order.get(r["status"], 9), -r["markers"], r["title"]))

    shown = 0
    max_print = args.max_print
    for r in rows:
        if r["status"] == "未变动" and len(rows) > max_print:
            continue
        tag = {"被他人编辑": "[他人编辑]", "页面已不存在": "[已消失] ",
               "标题已更改": "[已移动] ", "未变动": "[未变动] "}[r["status"]]
        extra = ""
        if r["local"] and r["status"] in ("被他人编辑", "页面已不存在"):
            extra = "  ← 本地也改过，可用 rebase 合并"
        elif r["local"]:
            extra = "  ← 本地也改过"
        if r["status"] in ("未变动", "标题已更改"):
            p("  %s %s  (r%d)  标记 %d 处%s" % (tag, r["title"], r["base_revid"], r["markers"], extra))
        else:
            p("  %s %s  (r%s → r%s, %s, %s)%s" % (
                tag, r["title"], r["base_revid"], r["cur_revid"], r["cur_user"], r["cur_time"], extra))
        shown += 1
    if shown < len(rows):
        p("  …… 其余 %d 页无变动（用 --max-print 控制显示条数）" % (len(rows) - shown))
    w.close()

    p("")
    p("合计 %d 页：未变动 %d，被他人编辑/消失 %d，本地已修改 %d"
      % (len(rows), len(rows) - n_conf, n_conf, n_local))

    md = ["# 批次 %s 状态检查" % args.name, "",
          "- 检查时间：%s" % now(), "- 站点：`%s`" % api,
          "- 未变动 %d / 被他人编辑或消失 %d / 本地已修改 %d"
          % (len(rows) - n_conf, n_conf, n_local), "",
          "| 状态 | 页面 | 基线 | 当前 | 当前编辑者 | 时间 | 本地已改 | 标记 |",
          "| --- | --- | ---: | ---: | --- | --- | --- | ---: |"]
    for r in rows:
        md.append("| %s | %s | %s | %s | %s | %s | %s | %d |" % (
            r["status"], r["title"], r["base_revid"], r["cur_revid"] or "-",
            r["cur_user"] or "-", r["cur_time"] or "-", "是" if r["local"] else "", r["markers"]))
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    write_text(os.path.join(b.dir, "check-%s.md" % stamp), "\n".join(md) + "\n")
    write_text(os.path.join(b.dir, "check-%s.json" % stamp),
               json.dumps(rows, ensure_ascii=False, indent=1))
    p("报告：%s" % os.path.join(b.dir, "check-%s.md" % stamp))

    if args.rebase_clean:
        rebase_clean(b, w, curr, args)
    w.close()
    if args.fail_on_conflict and n_conf:
        raise SystemExit(3)


def rebase_clean(b, w, curr, args):
    """把「本地没改、但别人改过」的页面刷新到最新基线。"""
    todo = [pg for pg in b.pages().values()
            if not b.local_modified(pg) and not curr.get(pg["pageid"], {}).get("missing")
            and curr.get(pg["pageid"], {}).get("revid") != pg["base_revid"]]
    if not todo:
        p("--rebase-clean：没有需要刷新的页面。")
        return
    p("--rebase-clean：刷新 %d 页基线（这些页本地未修改）……" % len(todo))
    fetched = w.page_contents([pg["title"] for pg in todo])
    by_title = {x["title"]: x for x in fetched}
    alias_map = b.manifest.get("alias_map") or defaultdict_alias(b.manifest)
    n = 0
    for pg in todo:
        item = by_title.get(pg["title"])
        if not item:
            continue
        text = norm_text(item["content"])
        write_text(b.page_file(pg), text)
        write_text(b.base_file(pg), text)
        pg.update({
            "base_revid": item["revid"], "base_timestamp": item["timestamp"],
            "base_user": item["user"], "base_comment": item["comment"],
            "base_sha1": sha1_text(text), "bytes": len(text.encode("utf-8")),
            "markers": scan_markers(text, alias_map),
        })
        n += 1
    b.save_manifest()
    write_report(b)
    p("  已刷新 %d 页，报告已重新生成。" % n)


def defaultdict_alias(manifest):
    """兼容老批次：从 templates_canonical 反推 alias 表。"""
    m = {}
    for name, canonical in manifest.get("templates_canonical", {}).items():
        m[norm_tpl_name(name)] = canonical
    return m


# --------------------------------------------------------------------------- #
# 命令：diff
# --------------------------------------------------------------------------- #
def _sort_pages(pages, mode):
    if mode == "title":
        return sorted(pages, key=lambda x: x["title"])
    if mode == "markers":
        return sorted(pages, key=lambda x: (-len(x.get("markers") or []), x["pageid"]))
    return sorted(pages, key=lambda x: x["pageid"])  # 默认：和文件名顺序一致


def cmd_diff(args, cfg):
    b = require_batch(args.name, cfg)
    pages = list(b.pages().values())
    if args.only:
        want = {t.strip() for t in args.only}
        pages = [pg for pg in pages if pg["title"] in want]
    changed = _sort_pages([pg for pg in pages if b.local_modified(pg)], args.sort)
    p("== 本地改动：%d / %d 页 ==" % (len(changed), len(pages)))
    if not changed:
        p("（还没有任何本地改动；直接编辑 batches/%s/pages/*.txt 即可）" % args.name)
        return
    if args.limit:
        changed = changed[:args.limit]

    blocks = []
    for pg in changed:
        base = b.base_text(pg) or ""
        new = b.local_text(pg) or ""
        d = list(difflib.unified_diff(
            base.splitlines(), new.splitlines(),
            fromfile="%s（基线 r%d）" % (pg["title"], pg["base_revid"]),
            tofile="%s（本地）" % pg["title"], lineterm="", n=2))
        blocks.append((pg, d))

    max_lines = args.max_lines or 200

    def show(idx):
        pg, d = blocks[idx]
        changes = sum(1 for x in d if x.startswith(("+", "-")) and not x.startswith(("+++", "---")))
        p("")
        p("─── [%d/%d] %s（%d）  %d 行差异，%d 处标记 ───"
          % (idx + 1, len(blocks), pg["title"], pg["pageid"], changes, len(pg["markers"])))
        p("\n".join(d[:max_lines]))
        if len(d) > max_lines:
            p("…… 还有 %d 行（用 --max-lines 调整）" % (len(d) - max_lines))

    if args.page:
        idx = args.page - 1
        if not 0 <= idx < len(blocks):
            raise SystemExit("--page %d 超出范围（共 %d 页）" % (args.page, len(blocks)))
        show(idx)
        return

    if args.no_pager or not sys.stdout.isatty():
        for i in range(len(blocks)):
            show(i)
        return

    per = max(1, args.per_page)
    screens = [list(range(i, min(i + per, len(blocks)))) for i in range(0, len(blocks), per)]
    p("共 %d 页、%d 屏（每屏 %d 页）。q 退出，b 上一屏。" % (len(blocks), len(screens), per))
    i = 0
    while 0 <= i < len(screens):
        for k in screens[i]:
            show(k)
        if i >= len(screens) - 1:
            ans = _ask("已到最后一屏：回车回到第一屏 / q 退出 > ")
            if ans.startswith("q"):
                break
            i = 0
            continue
        ans = _ask("第 %d/%d 屏：回车下一屏 / b 上一屏 / q 退出 > " % (i + 1, len(screens)))
        if ans.startswith("q"):
            break
        i = i - 1 if ans.startswith("b") else i + 1


# --------------------------------------------------------------------------- #
# 逐页确认（apply --confirm）
# --------------------------------------------------------------------------- #
def _diff_lines(base, new):
    return [l for l in difflib.unified_diff(base.splitlines(), new.splitlines(), lineterm="", n=0)
            if l[:1] in ("+", "-") and not l.startswith(("+++", "---"))]


def _ask(prompt):
    try:
        return input(prompt).strip().lower()
    except EOFError:
        return "q"


def site_link(api_url, article_path, title, diffid=None):
    base = api_url.rsplit("/api.php", 1)[0]
    path = article_path or "/wiki/$1"
    if "$1" not in path:
        path = path.rstrip("/") + "/$1"
    url = base + path.replace("$1", urllib.parse.quote(title.replace(" ", "_")))
    return url + ("?diff=%s" % diffid if diffid else "")


def review_page(batch, page, idx, total, api_url, article_path):
    """打印这一页的改动摘要，问 yes / skip / diff / auto / quit。"""
    base = batch.base_text(page) or ""
    new = batch.local_text(page) or ""
    lines = _diff_lines(base, new)
    adds = sum(1 for l in lines if l.startswith("+"))
    dels = sum(1 for l in lines if l.startswith("-"))
    marks = page.get("markers") or []
    p("")
    p("─" * 72)
    p("[%d/%d] %s   r%s   标记 %d 处" % (idx, total, page["title"], page["base_revid"], len(marks)))
    if marks:
        for h in marks[:3]:
            p("        第 %d 行 %s" % (h["line"], h["call"][:90]))
        if len(marks) > 3:
            p("        …… 另有 %d 处标记" % (len(marks) - 3))
    for l in lines[:6]:
        p("     " + l[:150])
    if len(lines) > 6:
        p("     …… 还有 %d 行改动" % (len(lines) - 6))
    p("     合计 +%d / -%d 行" % (adds, dels))
    while True:
        ans = _ask("提交？[y] 提交 / [n] 跳过 / [d] 看完整 diff / [a] 之后全自动 / [q] 退出 > ")
        if ans in ("", "y", "yes"):
            return "yes"
        if ans in ("n", "no"):
            return "skip"
        if ans in ("a", "auto"):
            return "auto"
        if ans in ("q", "quit"):
            return "quit"
        if ans in ("d", "diff"):
            d = list(difflib.unified_diff(base.splitlines(), new.splitlines(),
                                          fromfile="wiki（基线 r%s）" % page["base_revid"],
                                          tofile="本地", lineterm="", n=2))
            p("")
            p("\n".join(d[:200]))
            if len(d) > 200:
                p("…… 还有 %d 行" % (len(d) - 200))
            p("")


def flush_verify(w, batch, pending, site):
    """把攒下来的「保存后回读」一次性做完，发现被三方合并就标出来。"""
    if not pending:
        return
    got = {}
    try:
        got = w.contents_by_revids([rev for _pg, rev, _t, _e in pending])
    except Exception as exc:
        p("  [核对] 回读失败（%s），这批内容未校验。" % exc)
        pending.clear()
        return
    for pg, rev, text, entry in pending:
        back = got.get(rev)
        if back is None or norm_text(back).rstrip() != norm_text(text).rstrip():
            entry["merged"] = True
            entry["result"] = "已保存，但内容被三方合并（需人工核对）"
            batch.mark_done(pg, "saved-merged", rev, site)
            p("  [核对] %s r%s：服务器存下来的内容与本地不同，可能发生了自动合并" % (pg["title"], rev))
    pending.clear()


# --------------------------------------------------------------------------- #
# 命令：rebase（把线上新版本合进本地）
# --------------------------------------------------------------------------- #
def cmd_rebase(args, cfg):
    b = require_batch(args.name, cfg)
    site = "live"
    api = cfg["live_api"]
    w = open_wiki(api, cfg, args)

    pages = list(b.pages().values())
    if args.only:
        want = {t.strip() for t in args.only}
        pages = [pg for pg in pages if pg["title"] in want]
    pages = _sort_pages(pages, "pageid")

    if args.resolved:
        return rebase_resolve(b, w, pages, args)

    p("== 与线上对齐（%s）==" % api)
    curr = w.current_revs([pg["pageid"] for pg in pages])
    targets = []
    for pg in pages:
        c = curr.get(pg["pageid"], {"missing": True})
        if c.get("missing"):
            p("  [跳过] %s：页面上已不存在" % pg["title"])
            continue
        if c["revid"] == pg["base_revid"]:
            continue
        targets.append((pg, c))
    if not targets:
        p("没有需要对齐的页面（这些页的基线都还是最新版本）。")
        return

    fetched = w.page_contents([c["title"] for _pg, c in targets])
    by_title = {x["title"]: x for x in fetched}

    plan = []
    for pg, c in targets:
        item = by_title.get(c["title"])
        if not item:
            p("  [跳过] %s：取不到线上内容" % pg["title"])
            continue
        theirs = norm_text(item["content"])
        entry = {"page": pg, "cur": c, "remote": item, "theirs": theirs}
        if not b.local_modified(pg):
            entry["kind"] = "refresh"
        else:
            base = b.base_text(pg) or ""
            ours = b.local_text(pg) or ""
            ok, merged = merge3(base, ours, theirs,
                                "本地（基于 r%d）" % pg["base_revid"],
                                "线上 r%d" % c["revid"])
            entry["kind"] = "merge" if ok else "conflict"
            entry["merged"] = merged
            entry["delta"] = (len(merged.splitlines()) - len(ours.splitlines()))
        plan.append(entry)

    p("")
    for e in plan:
        pg, c = e["page"], e["cur"]
        if e["kind"] == "refresh":
            p("  [刷新] %-22s r%d → r%d（%s）" % (pg["title"], pg["base_revid"], c["revid"], c.get("user", "")))
        elif e["kind"] == "merge":
            p("  [自动合并] %-18s r%d → r%d（%s）本地改动不冲突" % (pg["title"], pg["base_revid"], c["revid"], c.get("user", "")))
        else:
            p("  [需手工] %-20s r%d → r%d（%s）双方改了同一处，已写入冲突标记"
              % (pg["title"], pg["base_revid"], c["revid"], c.get("user", ""))) 

    n_ref = sum(1 for e in plan if e["kind"] == "refresh")
    n_mrg = sum(1 for e in plan if e["kind"] == "merge")
    n_cft = sum(1 for e in plan if e["kind"] == "conflict")
    p("")
    p("合计 %d 页：直接刷新 %d，自动合并 %d，需手工合并 %d。" % (len(plan), n_ref, n_mrg, n_cft))

    if not args.yes:
        p("")
        p("这是 dry-run（未写入本地文件）。确认后加 --yes 执行。")
        return

    alias_map = b.manifest.get("alias_map") or defaultdict_alias(b.manifest)
    merge_dir = os.path.join(b.dir, "merge")
    for e in plan:
        pg, c = e["page"], e["cur"]
        title_now = c["title"]
        if title_now != pg["title"]:
            p("  [注意] %s 已改名为 %s，按新标题记录" % (pg["title"], title_now))
            pg["title"] = title_now
        theirs = e["theirs"]
        if e["kind"] in ("refresh", "merge"):
            text = theirs if e["kind"] == "refresh" else e["merged"]
            write_text(b.page_file(pg), text)
            write_text(b.base_file(pg), theirs)
            pg.update({
                "base_revid": c["revid"], "base_timestamp": c.get("timestamp", ""),
                "base_user": c.get("user", ""), "base_comment": c.get("comment", ""),
                "base_sha1": sha1_text(theirs), "bytes": len(theirs.encode("utf-8")),
                "markers": scan_markers(text, alias_map),
            })
            pg.pop("pending", None)
        else:  # conflict
            write_text(b.page_file(pg), e["merged"])
            os.makedirs(merge_dir, exist_ok=True)
            write_text(os.path.join(merge_dir, os.path.basename(pg["file"])), theirs)
            pg["pending"] = {
                "revid": c["revid"], "timestamp": c.get("timestamp", ""),
                "user": c.get("user", ""), "comment": c.get("comment", ""),
            }
            pg["markers"] = scan_markers(e["merged"], alias_map)
    b.save_manifest()
    write_report(b)
    w.close()
    p("")
    p("本地文件已更新。%d 页需要手工解决冲突：%s"
      % (n_cft, "、".join(e["page"]["title"] for e in plan if e["kind"] == "conflict") or "无"))
    if n_cft:
        p("  1) 打开 pages 里这些文件，找到 <<<<<<< / ======= / >>>>>>> 三段，保留要的内容、删掉标记")
        p("  2) 改完先 `lint` 检查，再 `rebase --resolved --only <页面>` 把基线推进到线上版本")
        p("  3) 之后 `check` 应显示「未变动」，`apply` 就不会再跳过它们")


def rebase_resolve(b, w, pages, args):
    targets = [pg for pg in pages if pg.get("pending")]
    if not targets:
        p("没有待确认的合并（没有带冲突标记的页面）。")
        return
    curr = w.current_revs([pg["pageid"] for pg in targets])
    alias_map = b.manifest.get("alias_map") or defaultdict_alias(b.manifest)
    done, bad = 0, 0
    for pg in targets:
        c = curr.get(pg["pageid"], {"missing": True})
        pend = pg["pending"]
        if c.get("missing"):
            p("  [跳过] %s：页面上已不存在" % pg["title"])
            bad += 1
            continue
        if c["revid"] != pend["revid"]:
            p("  [跳过] %s：你解决冲突期间又有人编辑（r%d → r%d），请重新跑一次 rebase"
              % (pg["title"], pend["revid"], c["revid"]))
            bad += 1
            continue
        text = b.local_text(pg) or ""
        if "<<<<<<<" in text or ">>>>>>>" in text:
            p("  [跳过] %s：文件里还有冲突标记，先手工解决干净" % pg["title"])
            bad += 1
            continue
        src = os.path.join(b.dir, "merge", os.path.basename(pg["file"]))
        if not os.path.exists(src):
            p("  [跳过] %s：找不到 merge/ 里的线上副本，请重跑 rebase" % pg["title"])
            bad += 1
            continue
        theirs = read_text(src)
        if not args.yes:
            p("  [待确认] %s：把基线推进到 r%d" % (pg["title"], pend["revid"]))
            continue
        write_text(b.base_file(pg), theirs)
        pg.update({
            "base_revid": pend["revid"], "base_timestamp": pend.get("timestamp", ""),
            "base_user": pend.get("user", ""), "base_comment": pend.get("comment", ""),
            "base_sha1": sha1_text(theirs), "bytes": len(theirs.encode("utf-8")),
            "markers": scan_markers(text, alias_map),
        })
        pg.pop("pending", None)
        try:
            os.remove(src)
        except OSError:
            pass
        p("  [已更新] %s：基线 r%d，本地内容保持不变" % (pg["title"], pend["revid"]))
        done += 1
    b.save_manifest()
    if done:
        write_report(b)
    w.close()
    p("")
    if not args.yes:
        p("这是 dry-run。确认后加 --yes 执行。")
    else:
        p("完成：%d 页基线已更新，%d 页仍待处理。" % (done, bad))


# --------------------------------------------------------------------------- #
# 命令：apply
# --------------------------------------------------------------------------- #
DEFAULT_RANDOM_SEED = "mcwfix"   # random 排序的固定默认种子（同批次同种子 → 同顺序）
ORDER_MODES = ("default", "unicode", "pageid", "random", "markers")


def order_pages(pages, mode="default", reverse=False, seed=None):
    """按 mode 重排待提交页面；返回新列表，不改动传入列表。

    default  : 保持传入顺序（即 manifest 的插入顺序 = fetch 抓取顺序）
    unicode  : 全批按标题 Unicode 码点升序（跨分类，不再分块）
    pageid   : 按 pageid 升序
    markers  : 按标记数从多到少，数量相同按 pageid 升序
    random   : 按 sha1(seed:pageid) 升序，种子默认固定值；用哈希键而不是 shuffle，
               保证断点续跑、--limit 截取子集时剩余页面的相对顺序不变
    reverse  : True 时把上述结果整体倒序
    """
    if mode == "unicode":
        out = sorted(pages, key=lambda p: p["title"])
    elif mode == "pageid":
        out = sorted(pages, key=lambda p: int(p["pageid"]))
    elif mode == "markers":
        out = sorted(pages, key=lambda p: (-len(p.get("markers") or []), int(p["pageid"])))
    elif mode == "random":
        sec = DEFAULT_RANDOM_SEED if seed is None else str(seed)
        out = sorted(pages, key=lambda p: (
            hashlib.sha1(("%s:%s" % (sec, p["pageid"])).encode("utf-8")).hexdigest(),
            int(p["pageid"])))
    else:
        out = list(pages)
    return list(reversed(out)) if reverse else out


def cmd_apply(args, cfg):
    b = require_batch(args.name, cfg)
    site = args.site          # argparse 里是 required=True
    api = cfg["live_api"]
    w = open_wiki(api, cfg, args, write=True)
    ui = w.whoami()

    pages = [pg for pg in b.pages().values() if b.local_modified(pg)]
    if args.only:
        want = {t.strip() for t in args.only}
        pages = [pg for pg in pages if pg["title"] in want]
    pending = [pg for pg in pages if not b.state_of(pg, site).get("revid")]
    sort_mode = getattr(args, "sort", None) or "default"
    use_reverse = bool(getattr(args, "reverse", False))
    seed = getattr(args, "seed", None)
    # 排序在 --limit 之前：--limit N 取的是排序后的前 N 页
    pending = order_pages(pending, sort_mode, reverse=use_reverse, seed=seed)
    if args.limit:
        pending = pending[:args.limit]

    p("== 提交到 %s（%s）==" % (site, api))
    order_note = sort_mode + ("（反向）" if use_reverse else "")
    if sort_mode == "random":
        order_note += "，seed=%s" % (DEFAULT_RANDOM_SEED if seed is None else seed)
    p("提交顺序：%s" % order_note)
    p("身份：%s　本地有改动的页面：%d 个（其中待提交 %d 个）"
      % (ui.get("name") + ("（匿名）" if ui.get("anon") else "（已登录）"),
         len(pages), len(pending)))
    if not pending:
        p("没有要提交的内容。先编辑 batches/%s/pages/*.txt。" % args.name)
        return

    curr = w.current_revs([pg["pageid"] for pg in pending])
    todo, skipped, titles, bases = [], [], {}, {}
    for pg in pending:
        cur = curr.get(pg["pageid"], {"missing": True})
        if cur.get("missing"):
            skipped.append((pg, "页面上已不存在"))
        elif cur["revid"] != pg["base_revid"]:
            skipped.append((pg, "抓取后被他人编辑（r%d → r%d，%s）"
                            % (pg["base_revid"], cur["revid"], cur.get("user", ""))))
        else:
            titles[pg["pageid"]] = cur.get("title") or pg["title"]
            if titles[pg["pageid"]] != pg["title"]:
                p("  [注意] %s 已被移动到 %s，将按新标题提交" % (pg["title"], titles[pg["pageid"]]))
            bases[pg["pageid"]] = pg["base_revid"]
            todo.append(pg)

    p("可提交 %d 页；跳过 %d 页。" % (len(todo), len(skipped)))
    for pg, why in skipped:
        p("  [跳过] %s：%s" % (pg["title"], why))
    p("")
    for pg in todo:
        p("  [待提交] %-40s r%d  %d 处标记" % (pg["title"], pg["base_revid"], len(pg["markers"])))

    summary = (args.summary if args.summary is not None else cfg.get("edit_summary", "") or "")
    summary = summary.replace("{batch}", args.name)
    if not args.yes:
        p("")
        p("这是 dry-run（未写入）。确认无误后加 --yes 真正提交。")
        if args.confirm:
            p("（--confirm 需要和 --yes 一起用才会逐页问你；现在只是 dry-run。）")
        p("提交摘要：%s" % (summary if summary else "（空，不带摘要）"))
        return

    p("")
    if args.confirm:
        if not sys.stdin.isatty():
            p("提示：标准输入不是终端，读不到确认输入会直接退出；交互确认请在真实终端里跑。")
        p("逐页确认模式：每页先看 diff，y 提交 / n 跳过 / d 看完整 diff / a 之后全自动 / q 退出。")
        p("提交后会给出版面链接，你去看完再按回车继续。")
    p("开始提交……")
    ok = err = nochg = nskip = 0
    log = []
    pending_verify = []
    auto = not args.confirm
    stopped = False
    for i, pg in enumerate(todo, 1):
        text = b.local_text(pg)
        target = titles.get(pg["pageid"], pg["title"])
        base_revid = bases.get(pg["pageid"], pg["base_revid"])

        if not getattr(args, "no_lint", False):
            issues = lint_text(text)
            if issues:
                err += 1
                b.mark_done(pg, "lint-failed", site=site)
                p("  [%d/%d] 语法检查未通过，跳过  %s" % (i, len(todo), pg["title"]))
                for it in issues[:3]:
                    p("        第 %d 行 %s" % (it["line"], it["msg"]))
                log.append({"title": pg["title"], "result": "语法检查未通过（跳过）"})
                continue

        if args.confirm and not auto:
            choice = review_page(b, pg, i, len(todo), api, w.article_path)
            if choice == "quit":
                log.append({"title": pg["title"], "result": "未处理（用户退出）"})
                stopped = True
                break
            if choice == "skip":
                nskip += 1
                log.append({"title": pg["title"], "result": "手动跳过"})
                continue
            if choice == "auto":
                auto = True
                p("  → 之后全部自动提交，不再逐页确认。")
        try:
            res = w.edit(target, text, summary.replace("{title}", target),
                         base_revid, nocreate=not args.allow_create, bot=args.bot)
            result = res.get("edit", {}).get("result", "?")
            newrev = res.get("edit", {}).get("newrevid")
            if result in ("Success", "nochange"):
                entry = {"title": pg["title"], "result": "成功", "revid": newrev, "merged": False}
                log.append(entry)
                b.mark_done(pg, result if result == "nochange" else "saved", newrev, site)
                if result == "nochange":
                    nochg += 1
                    entry["result"] = "内容已一致，未产生新修订"
                    p("  [%d/%d] 无改动  %s（服务器判定内容已一致）" % (i, len(todo), pg["title"]))
                else:
                    ok += 1
                    p("  [%d/%d] 成功  %s → r%s" % (i, len(todo), pg["title"], newrev))
                # 基线推进到新版本，本地文件就是新内容
                pg["base_revid"] = newrev or pg["base_revid"]
                pg["base_sha1"] = sha1_text(norm_text(text))
                pg["base_timestamp"] = now()
                pg["markers"] = []
                write_text(b.base_file(pg), text)
                # 保存后回读：攒 50 页一起查，省掉「每页一个 GET」
                if newrev and not getattr(args, "no_verify", False):
                    pending_verify.append((pg, newrev, text, entry))
                    if len(pending_verify) >= 50:
                        flush_verify(w, b, pending_verify, site)
                if args.confirm and not auto:
                    p("     对比：%s" % site_link(api, w.article_path, target, newrev))
                    if _ask("     看完按回车继续（q 退出）> ").startswith("q"):
                        stopped = True
                        break
            else:
                err += 1
                b.mark_done(pg, result, site=site)
                p("  [%d/%d] 失败  %s（返回 %s）" % (i, len(todo), pg["title"], result))
                log.append({"title": pg["title"], "result": result})
        except ApiError as exc:
            if exc.code == "editconflict":
                err += 1
                b.mark_done(pg, "editconflict", site=site)
                p("  [%d/%d] 冲突  %s：服务器判定基线已过期，跳过" % (i, len(todo), pg["title"]))
                log.append({"title": pg["title"], "result": "editconflict（跳过）"})
            else:
                err += 1
                b.mark_done(pg, "error:%s" % exc.code, site=site)
                h = hint_for(exc)
                p("  [%d/%d] 失败  %s：%s%s" % (i, len(todo), pg["title"], exc, ("　→ " + h) if h else ""))
                log.append({"title": pg["title"], "result": "失败 %s" % exc.code})
        except NetError as exc:
            err += 1
            b.mark_done(pg, "neterror", site=site)
            p("  [%d/%d] 网络错误 %s：%s（已停止后续提交）" % (i, len(todo), pg["title"], exc))
            log.append({"title": pg["title"], "result": "网络错误"})
            break
        time.sleep(args.interval)

    flush_verify(w, b, pending_verify, site)
    b.save_manifest()
    b.save_state()
    w.close()
    write_report(b)

    md = ["# 批次 %s 提交结果" % args.name, "", "- 时间：%s" % now(),
          "- 站点：`%s`" % api, "- 提交顺序：%s" % order_note,
          "- 成功 %d / 失败或跳过 %d" % (ok, err), "",
          "| 页面 | 结果 | 修订 |", "| --- | --- | --- |"]
    for e in log:
        md.append("| %s | %s | %s |" % (e["title"], e["result"],
                                        ("r%s" % e["revid"]) if e.get("revid") else ""))
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    write_text(os.path.join(b.dir, "apply-%s.md" % stamp), "\n".join(md) + "\n")
    p("")
    if stopped:
        remain = len(todo) - (ok + nochg + err + nskip)
        if remain > 0:
            p("已按你的选择提前结束，还有 %d 页没有动。" % remain)
    p("完成：成功 %d，内容已一致 %d，手动跳过 %d，失败/跳过 %d。日志：%s"
      % (ok, nochg, nskip, err, os.path.join(b.dir, "apply-%s.md" % stamp)))


# --------------------------------------------------------------------------- #
# 命令：sandbox
# --------------------------------------------------------------------------- #
def cmd_sandbox(args, cfg):
    """把批次里某页的本地内容写到主站上的一个试验页，验证整条写入链路。

    目标页由 config.json 的 sandbox_target 决定（默认 User:{user}/沙盒），
    {user} 换成当前登录账号名；`--target` 可临时覆盖。
    """
    b = require_batch(args.name, cfg)
    page = None
    for pg in b.pages().values():
        if pg["title"] == args.page:
            page = pg
            break
    if page is None:
        raise SystemExit("批次里没有页面 %r" % args.page)

    api = cfg["live_api"]
    w = open_wiki(api, cfg, args, write=True)
    ui = w.whoami()
    title = args.target or sandbox_title(cfg, ui)
    d = w.call({"action": "query", "prop": "revisions", "rvprop": "content|ids|timestamp|user",
                "rvslots": "main", "titles": title})
    pg = d["query"]["pages"][0]
    if pg.get("missing"):
        current, revid, rev_user = "", None, ""
    else:
        rev = pg["revisions"][0]
        revid, rev_user = rev["revid"], rev["user"]
        current = norm_text(rev["slots"]["main"]["content"])

    body = args.text if args.text is not None else (b.local_text(page) or "")
    header = preserve_header(current)
    if args.mode == "replace":
        text = (header + "\n\n" + body) if header else body
    else:
        prefix = current.rstrip("\n")
        text = (prefix + "\n\n" if prefix else "") + \
            "== mcwfix 试验：%s ==\n\n%s\n" % (page["title"], body)

    p("== 沙盒试验（主站）==")
    p("目标：%s（%s）" % (title, ("当前 r%d，%s" % (revid, rev_user)) if revid else "新建"))
    p("身份：%s" % ui.get("name"))
    p("写入 %d 字节%s" % (len(text.encode("utf-8")),
                     "" if not header else "；顶部的沙盒说明模板原样保留"))
    if not args.yes:
        p("")
        p("dry-run：未写入。加 --yes 提交。")
        return
    try:
        res = w.edit(title, text, args.summary or "mcwfix 沙盒试验：%s" % page["title"],
                     revid, nocreate=False)
        p("结果：%s（%s → r%s）" % (res.get("edit", {}).get("result"),
                                 ("r%d" % revid) if revid else "新页面",
                                 res.get("edit", {}).get("newrevid")))
    except ApiError as exc:
        p("失败：%s" % exc)
        h = hint_for(exc)
        if h:
            p("提示：%s" % h)
        raise SystemExit(1)
    finally:
        w.close()


def sandbox_title(cfg, ui):
    """解析 sandbox_target：{user} 换成登录账号名（机器人密码登录时取 @ 前的部分）。"""
    tpl = (cfg.get("sandbox_target") or "").strip() or "User:{user}/沙盒"
    name = (ui.get("name") or "").split("@", 1)[0].strip()
    if not name:
        raise SystemExit("拿不到当前账号名，无法解析 sandbox_target；用 --target 直接指定目标页。")
    return tpl.replace("{user}", name)


def preserve_header(text):
    """保留沙盒顶部的 {{Sandbox heading}} 与其后的说明注释。"""
    lines = text.split("\n")
    keep = 0
    for i, line in enumerate(lines[:6]):
        if re.match(r"\s*\{\{\s*[Ss]andbox heading", line):
            keep = i + 1
            for j in range(keep, min(keep + 3, len(lines))):
                if lines[j].strip().startswith("<!--"):
                    keep = j + 1
                else:
                    break
            break
    return "\n".join(lines[:keep])


# --------------------------------------------------------------------------- #
# 命令：login
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# 命令：review（发布后改动检查，保守初筛）
# --------------------------------------------------------------------------- #
SEV_LABEL = {"hard": "硬报", "soft": "软提示", "manual": "人工复核", "suppressed": "已豁免"}


def _review_parse_since(text):
    s = str(text).strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        d = _dt.datetime.fromisoformat(s)
    except ValueError:
        raise SystemExit("看不懂的 --since 时间：%r（请用 ISO 8601，如 2026-12-08T16:00:00Z）" % text)
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.timezone.utc)
        p("· --since 没带时区，按 UTC 处理：%s" % d.isoformat())
    return d


def _review_pick_check_before(batch, cutoff):
    """在批次目录里挑文件名时间 ≤ cutoff 的最近 check-*.json（文件名为本地时间）。"""
    local_tz = _dt.datetime.now().astimezone().tzinfo
    cands = []
    try:
        names = os.listdir(batch.dir)
    except OSError:
        return None
    for fn in names:
        if not (fn.startswith("check-") and fn.endswith(".json")):
            continue
        try:
            t = _dt.datetime.strptime(fn[len("check-"):-len(".json")], "%Y%m%d-%H%M%S")
        except ValueError:
            continue
        if t.replace(tzinfo=local_tz) <= cutoff:
            cands.append((t, fn))
    if not cands:
        return None
    return max(cands)[1]


def _review_revids_from_check(path):
    """从 check-*.json 取每页 revid：cur_revid or base_revid。{str(pageid): int}"""
    with open(path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        data = data.get("pages") or data.get("items") or []
    out = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        pid = item.get("pageid")
        rid = item.get("cur_revid") or item.get("base_revid")
        if pid is not None and rid:
            try:
                out[str(pid)] = int(rid)
            except (TypeError, ValueError):
                pass
    return out


def _review_say(args, msg):
    if getattr(args, "json", False):
        print(msg, file=sys.stderr, flush=True)
    else:
        p(msg)


def _review_fetch_contents(w, b, ids, log):
    """按 revid 批量取内容（50 个/次），带本地缓存。返回 ({revid:int: text}, cached)"""
    ids = sorted({int(x) for x in ids if x})
    if not ids:
        return {}, True
    h = hashlib.sha1((",".join(str(x) for x in ids)).encode("ascii")).hexdigest()[:12]
    cpath = os.path.join(b.dir, "baseline", "revids-%s.json" % h)
    data = None
    if os.path.exists(cpath):
        try:
            with open(cpath, "r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except Exception:
            data = None
    if isinstance(data, dict) and all(str(x) in data for x in ids):
        log("  基线内容：命中缓存 %s（%d 个修订）" % (os.path.relpath(cpath, b.dir), len(ids)))
        return {int(k): v for k, v in data.items()}, True
    log("  基线内容：按 revid 批量拉取 %d 个修订（每批 50 个）……" % len(ids))
    got = w.contents_by_revids(ids)
    out = {}
    for rid in ids:
        txt = got.get(rid)
        if txt is not None:
            out[rid] = txt
    write_text(cpath, json.dumps({str(k): v for k, v in out.items()}, ensure_ascii=False))
    return out, False


def _review_revids_at_time(w, pageids, cutoff):
    """逐页取 cutoff 时刻之前的最后修订 revid（单页查询限制，仅兜底用）。"""
    iso = cutoff.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = {}
    for n, pid in enumerate(pageids):
        try:
            d = w.call({
                "action": "query", "prop": "revisions", "rvprop": "ids|timestamp",
                "rvslots": "main", "pageids": str(pid), "rvstart": iso, "rvdir": "older",
                "rvlimit": "1", "format": "json", "formatversion": "2",
            })
            pgs = d.get("query", {}).get("pages", [])
            rev = ((pgs[0].get("revisions") if pgs else None) or [{}])[0] or {}
            if rev.get("revid"):
                out[str(pid)] = int(rev["revid"])
        except Exception as exc:
            p("  [警告] 回取 %s 的基线修订失败：%s" % (pid, exc))
        if (n + 1) % 50 == 0:
            p("  ……回取基线 revid %d/%d" % (n + 1, len(pageids)))
        time.sleep(0.05)
    return out


def cmd_review(args, cfg):
    b = require_batch(args.name, cfg)
    manifest = b.manifest
    alias_map = manifest.get("alias_map") or {}
    if not alias_map:
        alias_map = {norm_tpl_name(x): x for x in DEFAULT_TEMPLATES}
    try:
        rel = MR.build_release_ctx(cfg, getattr(args, "released", None))
    except ValueError as exc:
        raise SystemExit(str(exc))
    pages = list(b.pages().items())
    if getattr(args, "only", None):
        want = set(args.only)
        pages = [(pid, pg) for pid, pg in pages if pg["title"] in want]
    if getattr(args, "limit", None):
        pages = pages[:args.limit]
    if not pages:
        raise SystemExit("没有符合条件的页面。")

    old_map, new_map, meta = {}, {}, {}
    if args.local:
        for pid, pg in pages:
            old_map[pid] = b.base_text(pg)
            new_map[pid] = b.local_text(pg)
            meta[pid] = {}
        mode_desc = "本地 base/ → pages/"
        baseline_desc = "batches/%s/base/（本地；已 apply 的页 base 已被推进）" % args.name
    else:
        api = cfg["live_api"]
        w = open_wiki(api, cfg, args, write=False)
        try:
            _review_say(args, "== 拉取 wiki 当前最新修订（%d 页，每批 50 页）…… ==" % len(pages))
            newinfo = w.current_contents([int(pid) for pid, _pg in pages])
            for pid, pg in pages:
                info = newinfo.get(int(pid))
                if info and not info.get("missing"):
                    new_map[pid] = info.get("content", "")
                    meta[pid] = {
                        "revid": info.get("revid"), "user": info.get("user", ""),
                        "comment": info.get("comment", ""), "timestamp": info.get("timestamp", ""),
                        "title": info.get("title") or pg["title"],
                    }
                else:
                    meta[pid] = {"missing": True, "title": pg["title"]}

            revids = {}
            cutoff = None
            check_file = None
            if getattr(args, "baseline_from_check", None):
                cf = args.baseline_from_check
                cands = [cf, os.path.join(b.dir, cf), os.path.join(b.dir, os.path.basename(cf))]
                check_file = next((x for x in cands if os.path.exists(x)), None)
                if not check_file:
                    raise SystemExit("找不到基线快照文件：%s" % cf)
                revids = {str(k): int(v) for k, v in _review_revids_from_check(check_file).items()}
                baseline_desc = "check 快照 %s（revid 批量取内容）" % os.path.basename(check_file)
            elif getattr(args, "since", None):
                cutoff = _review_parse_since(args.since)
                auto = _review_pick_check_before(b, cutoff)
                if auto:
                    check_file = os.path.join(b.dir, auto)
                    revids = {str(k): int(v) for k, v in _review_revids_from_check(check_file).items()}
                    baseline_desc = "check 快照 %s（自动选用 ≤ %s 的最近快照，revid 批量取内容）" % (
                        auto, cutoff.isoformat())
                else:
                    baseline_desc = "按时间点 %s 逐页回取最后修订" % cutoff.isoformat()

            if check_file and revids:
                _review_say(args, "  基线来源：%s" % baseline_desc)
                ids = {revids.get(str(pid)) for pid, _pg in pages if revids.get(str(pid))}
                got, _cached = _review_fetch_contents(w, b, ids, lambda m: _review_say(args, m))
                for pid, pg in pages:
                    rid = revids.get(str(pid))
                    if rid and rid in got:
                        old_map[pid] = got[rid]
                    else:
                        old_map[pid] = b.base_text(pg)
            elif cutoff:
                _review_say(args, "== 逐页回取 %s 之前的最后修订（%d 页，较慢）…… ==" % (args.since, len(pages)))
                revids = _review_revids_at_time(w, [int(pid) for pid, _pg in pages], cutoff)
                ids = {int(v) for v in revids.values() if v}
                got, _cached = _review_fetch_contents(w, b, ids, lambda m: _review_say(args, m))
                for pid, pg in pages:
                    rid = revids.get(str(pid))
                    old_map[pid] = got.get(rid) if rid and rid in got else b.base_text(pg)
            else:
                for pid, pg in pages:
                    old_map[pid] = b.base_text(pg)
                baseline_desc = "本地 base/（未指定 --since / --baseline-from-check；可能已被 apply 推进）"
                _review_say(args, "提示：未指定基线来源，使用本地 base/ 作为旧文本；如需发布时点基线请加 --since 或 --baseline-from-check。")
        finally:
            w.close()
        mode_desc = "wiki 最新修订 vs 发布前基线"

    inspected = changed_n = 0
    skipped = []
    results = []
    hard = soft = manual = suppressed_n = 0
    threshold = getattr(args, "content_threshold", 0.65)
    if threshold is None:
        threshold = 0.65
    for pid, pg in pages:
        title = (meta.get(pid) or {}).get("title") or pg["title"]
        old = old_map.get(pid)
        new = new_map.get(pid)
        if old is None or new is None:
            skipped.append((title, "缺少旧文本" if old is None else "页面已不存在或取不到新文本"))
            continue
        inspected += 1
        if old != new:
            changed_n += 1
        issues, sups = MR.review_page(title, old, new, rel, alias_map, threshold)
        for it in issues:
            sev = it.get("severity")
            if sev == "hard":
                hard += 1
            elif sev == "manual":
                manual += 1
            else:
                soft += 1
        suppressed_n += len(sups)
        if issues or (getattr(args, "show_suppressed", False) and sups):
            rec = {"pageid": int(pid), "title": title,
                   "revid": (meta.get(pid) or {}).get("revid"),
                   "user": (meta.get(pid) or {}).get("user", ""),
                   "comment": (meta.get(pid) or {}).get("comment", ""),
                   "issues": issues}
            if getattr(args, "show_suppressed", False) and sups:
                rec["suppressed"] = sups
            results.append(rec)

    stats = {"pages": inspected, "changed": changed_n, "skipped": len(skipped),
             "hard": hard, "soft": soft, "manual": manual, "suppressed": suppressed_n}
    report = {
        "batch": args.name, "time": now(), "mode": "local" if args.local else "online",
        "baseline": baseline_desc, "mode_desc": mode_desc,
        "released": {"je": sorted(rel["released"]["je"]), "be": sorted(rel["released"]["be"]),
                     "drops": sorted(rel["released_drops"])},
        "stats": stats, "pages": results,
    }
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    md_path = os.path.join(b.dir, "review-%s.md" % stamp)
    js_path = os.path.join(b.dir, "review-%s.json" % stamp)

    md = ["# review %s（发布后改动检查）" % args.name, "",
          "- 时间：%s" % report["time"],
          "- 模式：%s" % mode_desc,
          "- 基线：%s" % baseline_desc,
          "- 已发布：JE %s；BE %s" % ("、".join(sorted(rel["released"]["je"])) or "—",
                                   "、".join(sorted(rel["released"]["be"])) or "—"),
          "- 检查 %d 页（有改动 %d 页，跳过 %d 页）：硬报 %d / 软提示 %d / 人工复核 %d / 已豁免 %d"
          % (inspected, changed_n, len(skipped), hard, soft, manual, suppressed_n), ""]
    for rec in results:
        if not rec.get("issues") and not rec.get("suppressed"):
            continue
        rev = (" r%s %s" % (rec.get("revid"), rec.get("user") or "")).rstrip() if rec.get("revid") else ""
        md.append("## %s%s" % (rec["title"], rev))
        md.append("")
        for it in rec.get("issues", []):
            md.append("- **[%s %s]** %s" % (it["rule"], SEV_LABEL.get(it["severity"], it["severity"]), it["message"]))
            if it.get("detail"):
                md.append("  - %s" % re.sub(r"\s+", " ", it["detail"]))
        for it in rec.get("suppressed", []):
            md.append("- [%s 已豁免] %s" % (it["rule"], it["message"]))
            if it.get("detail"):
                md.append("  - %s" % re.sub(r"\s+", " ", it["detail"]))
        md.append("")
    for title, why in skipped:
        md.append("- （跳过）%s：%s" % (title, why))
    write_text(md_path, "\n".join(md) + "\n")
    write_text(js_path, json.dumps(report, ensure_ascii=False, indent=1))

    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        p("")
        p("== review %s ==" % args.name)
        p("模式：%s" % mode_desc)
        p("基线：%s" % baseline_desc)
        p("已发布版本：JE %s；BE %s" % ("、".join(sorted(rel["released"]["je"])) or "—",
                                   "、".join(sorted(rel["released"]["be"])) or "—"))
        p("检查 %d 页（有改动 %d 页，跳过 %d 页）：硬报 %d / 软提示 %d / 人工复核 %d / 已豁免 %d"
          % (inspected, changed_n, len(skipped), hard, soft, manual, suppressed_n))
        shown = 0
        max_print = getattr(args, "max_print", 200)
        for rec in results:
            if shown >= max_print:
                p("……（还有更多条目，见报告文件）")
                break
            shown += 1
            rev = ("  r%s %s" % (rec.get("revid"), rec.get("user") or "")).rstrip() if rec.get("revid") else ""
            p("")
            p("── %s%s" % (rec["title"], rev))
            for it in rec.get("issues", []):
                p("  [%s %s] %s" % (it["rule"], SEV_LABEL.get(it["severity"], it["severity"]), it["message"]))
                if it.get("detail"):
                    p("      " + re.sub(r"\s+", " ", it["detail"])[:400])
            if getattr(args, "show_suppressed", False):
                for it in rec.get("suppressed", []):
                    p("  [%s 已豁免] %s" % (it["rule"], it.get("detail", "")[:240]))
        for title, why in skipped:
            p("  （跳过）%s：%s" % (title, why))
        p("")
        p("报告：%s" % os.path.relpath(md_path, HERE))
        p("      %s" % os.path.relpath(js_path, HERE))
    if getattr(args, "fail_on_issue", False) and hard > 0:
        raise SystemExit(3)


def cmd_login(args, cfg):
    api = cfg["live_api"]
    w = Wiki(api, cfg, args, auto_login=False)
    user = args.user or w.account()[0]
    password = args.password or (w.account()[1] if not args.user else "")
    if not user:
        try:
            user = input("用户名：").strip()
        except EOFError:
            raise SystemExit("需要用户名")
    if not password:
        import getpass
        password = getpass.getpass("密码：")
    ui = w.login(user, password)
    p("已登录：%s（id=%s）" % (ui.get("name"), ui.get("id")))
    rights = w.call({"action": "query", "meta": "userinfo", "uiprop": "rights"})["query"]["userinfo"]
    rs = rights.get("rights") or []
    p("关键权限：edit=%s writeapi=%s" % ("edit" in rs, "writeapi" in rs))
    if "writeapi" not in rs:
        p("警告：该账号没有 writeapi，API 写入会被拒。")
    w.close()
    p("cookie 已保存，之后运行会自动复用。")


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def build_parser():
    ap = argparse.ArgumentParser(
        prog="mcwfix", description="中文 Minecraft Wiki 开发版标记批量处理工具",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--cookie-file", default=None, help="浏览器导出的 cookies.txt（Netscape 格式）")
    ap.add_argument("--jar", default=None, help="cookie 缓存文件路径")
    ap.add_argument("--user", default=None)
    ap.add_argument("--password", default=None)
    ap.add_argument("--trace", action="store_true", help="打印每一次 API 请求及其耗时")
    ap.add_argument("--proxy", default=None,
                    help="代理：auto（默认，跟系统/环境变量）| none（直连）| http://host:port")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("probe", help="检查主站的连通性、通道与登录状态")
    s.add_argument("--anon", action="store_true", help="按匿名运行，不登录（默认会登录）")

    s = sub.add_parser("fetch", help="按分类抓取页面源码并生成标记清单")
    s.add_argument("--anon", action="store_true", help="按匿名运行，不登录（默认会登录）")
    s.add_argument("--name", help="批次名（默认时间戳）")
    s.add_argument("--cat", action="append", help="分类名，可重复")
    s.add_argument("--template", action="append", help="模板名，可重复（默认用 config）")
    s.add_argument("--ns", default="0", help="命名空间，逗号分隔（默认 0）")
    s.add_argument("--extra", action="append", help="额外指定页面标题，可重复")
    s.add_argument("--limit", type=int)
    s.add_argument("--force", action="store_true")
    s.add_argument("--force-discard-edits", action="store_true",
                   help="重抓时连本地已修改的页一起覆盖")
    s.add_argument("--keep-all", action="store_true",
                   help="连「源码没有标记、只是被分类带进来」的页面也一起保存（默认跳过）")

    s = sub.add_parser("report", help="打印/重建标记清单")
    s.add_argument("--name", required=True)
    s.add_argument("--template", help="只看某个模板，如 \"In update\"")
    s.add_argument("--version", help="只看参数里含此版本号的标记，如 26.70 或 26.4")
    s.add_argument("--sort", choices=["pageid", "markers", "title"], default="pageid",
                   help="排序：pageid（默认，与文件名一致）/ markers / title")
    s.add_argument("--limit", type=int)

    s = sub.add_parser("rescan", help="不联网，只用本地源码重新扫描标记")
    s.add_argument("--anon", action="store_true",
                   help="按匿名运行（只有指定 --template 需要联网解析别名时才用得上）")
    s.add_argument("--name", required=True)
    s.add_argument("--template", action="append", help="改用这些模板名重新解析")

    s = sub.add_parser("lint", help="检查本地源码的括号与标签是否配对")
    s.add_argument("--name", required=True)
    s.add_argument("--only", nargs="*")
    s.add_argument("--changed", action="store_true", help="只检查你改过的页面")
    s.add_argument("--sort", choices=["pageid", "markers", "title"], default="pageid")
    s.add_argument("--fail-on-issue", action="store_true", help="有问题时退出码 3")

    s = sub.add_parser("check", help="检查页面是否被抓取后编辑过")
    s.add_argument("--anon", action="store_true", help="按匿名运行，不登录（默认会登录）")
    s.add_argument("--name", required=True)
    s.add_argument("--only", nargs="*", help="只检查这些标题")
    s.add_argument("--rebase-clean", action="store_true",
                   help="把本地未改但被别人改过的页面刷新到最新基线")
    s.add_argument("--max-print", type=int, default=40, help="最多逐条打印多少页（默认 40）")
    s.add_argument("--fail-on-conflict", action="store_true")

    s = sub.add_parser("diff", help="查看本地改动")
    s.add_argument("--name", required=True)
    s.add_argument("--only", nargs="*")
    s.add_argument("--limit", type=int)
    s.add_argument("--max-lines", type=int, default=200)
    s.add_argument("--sort", choices=["pageid", "markers", "title"], default="pageid",
                   help="排序：pageid（默认，与文件名一致）/ markers / title")
    s.add_argument("--page", type=int, help="只看第 N 页（配合 --page 精确定位）")
    s.add_argument("--per-page", type=int, default=8, help="交互分屏时每屏几页（默认 8）")
    s.add_argument("--no-pager", action="store_true", help="不分屏，一次全部输出")

    s = sub.add_parser("rebase", help="把线上新版本合进本地（三方合并，不写 wiki）")
    s.add_argument("--anon", action="store_true", help="按匿名运行，不登录（默认会登录）")
    s.add_argument("--name", required=True)
    s.add_argument("--only", nargs="*")
    s.add_argument("--resolved", action="store_true",
                   help="手工解决冲突后，把基线推进到线上版本（保留本地内容）")
    s.add_argument("--yes", action="store_true")

    s = sub.add_parser("apply", help="把本地改动提交到 wiki（默认 dry-run）")
    s.add_argument("--name", required=True)
    s.add_argument("--site", choices=["live"], required=True,
                   help="提交目标，必填：live（主站）。写操作不留默认值，防手滑")
    s.add_argument("--only", nargs="*")
    s.add_argument("--limit", type=int)
    s.add_argument("--sort", choices=list(ORDER_MODES), default="default",
                   help="提交顺序：default（manifest 顺序，默认）/ unicode（标题码点升序）/ "
                        "pageid / random（按固定种子打散）/ markers（标记数从多到少）")
    s.add_argument("--reverse", action="store_true", help="把 --sort 的结果整体反向")
    s.add_argument("--seed", default=None,
                   help="random 排序的种子（默认固定为 %s；同批次同种子顺序不变）" % DEFAULT_RANDOM_SEED)
    s.add_argument("--summary", help="编辑摘要，支持 {batch} {title}")
    s.add_argument("--yes", action="store_true", help="真正写入")
    s.add_argument("--allow-create", action="store_true")
    s.add_argument("--bot", action="store_true")
    s.add_argument("--interval", type=float, default=1.0, help="两次编辑间隔秒")
    s.add_argument("--no-verify", action="store_true", help="保存后不回读校验内容")
    s.add_argument("--no-lint", action="store_true", help="提交前不跑括号配对检查")
    s.add_argument("--confirm", action="store_true",
                   help="逐页确认：先看 diff 再决定提交，提交后可去 wiki 上看，按回车继续")

    s = sub.add_parser("sandbox", help="把某页写到主站的一个试验页，验证写入链路")
    s.add_argument("--name", required=True)
    s.add_argument("--page", required=True)
    s.add_argument("--site", choices=["live"], required=True,
                   help="目标站点，必填：live（主站）")
    s.add_argument("--target", default=None,
                   help="试验页标题；默认用 config 的 sandbox_target（User:{user}/沙盒）")
    s.add_argument("--mode", choices=["append", "replace"], default="append")
    s.add_argument("--text", help="用这段文字代替页面内容（验证链路用）")
    s.add_argument("--summary")
    s.add_argument("--yes", action="store_true")

    s = sub.add_parser("review", help="检查发布后标记改动（保守初筛，不写 wiki）")
    s.add_argument("--name", required=True)
    s.add_argument("--local", action="store_true", help="离线检查：base/ → pages/")
    s.add_argument("--anon", action="store_true", help="在线模式按匿名运行（默认登录）")
    s.add_argument("--since", default=None,
                   help="发布时点（ISO 8601，如 2026-12-08T16:00:00Z）：取该时点前的最后修订为基线")
    s.add_argument("--baseline-from-check", default=None,
                   help="用 check-*.json 快照里的 revid 作为基线（cur_revid or base_revid）")
    s.add_argument("--only", nargs="*", help="只检查这些标题")
    s.add_argument("--limit", type=int)
    s.add_argument("--released", default=None,
                   help="已发布版本，如 \"2026-d4\" 或 \"JE 26.4,BE 26.70\"（默认读 config.json 的 released）")
    s.add_argument("--content-threshold", type=float, default=0.65,
                   help="正文保留判定的最低 bigram 覆盖率（默认 0.65）")
    s.add_argument("--max-print", type=int, default=200, help="终端最多逐页打印多少条（默认 200）")
    s.add_argument("--show-suppressed", action="store_true", help="显示已按作用域豁免的项")
    s.add_argument("--json", action="store_true", help="把完整结果以 JSON 打到标准输出")
    s.add_argument("--fail-on-issue", action="store_true", help="有硬报时退出码 3")

    s = sub.add_parser("login", help="登录主站并缓存 cookie")
    return ap


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    if args.cmd == "probe":
        cmd_probe(args, cfg)
    elif args.cmd == "fetch":
        cmd_fetch(args, cfg)
    elif args.cmd == "report":
        cmd_report(args, cfg)
    elif args.cmd == "rescan":
        cmd_rescan(args, cfg)
    elif args.cmd == "lint":
        cmd_lint(args, cfg)
    elif args.cmd == "check":
        cmd_check(args, cfg)
    elif args.cmd == "diff":
        cmd_diff(args, cfg)
    elif args.cmd == "rebase":
        cmd_rebase(args, cfg)
    elif args.cmd == "apply":
        cmd_apply(args, cfg)
    elif args.cmd == "sandbox":
        cmd_sandbox(args, cfg)
    elif args.cmd == "review":
        cmd_review(args, cfg)
    elif args.cmd == "login":
        cmd_login(args, cfg)


if __name__ == "__main__":
    main()
