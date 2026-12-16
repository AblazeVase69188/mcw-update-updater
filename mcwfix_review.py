# -*- coding: utf-8 -*-
"""
mcwfix_review.py —— 「发布后标记改动」保守检查（review 命令的规则层）

只做纯文本分析，不联网、不写文件。对外主要接口：
  build_release_ctx(cfg, released_override) -> ctx
  review_page(title, old_text, new_text, ctx, alias_map, content_threshold=0.65)
      -> (issues, suppressed)

规则与口径见 analysis/review-spec.md 与 README 的 review 章节。
"""
from __future__ import annotations

import datetime as _dt
import os
import re
from collections import defaultdict

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
EDITION_ALIAS = {"je": "je", "java": "je", "be": "be", "bedrock": "be"}

EXPERIMENTAL_FAMILY = ("Experimental", "In exp", "Experimental in development")

# 2026 年四次 drop 的两版版本号（与 Template:In update 的 switch 表一致）
DEFAULT_DROPS = {
    "2026-d1": {"je": "26.1", "be": "26.10"},
    "2026-d2": {"je": "26.2", "be": "26.30"},
    "2026-d3": {"je": "26.3", "be": "26.50"},
    "2026-d4": {"je": "26.4", "be": "26.70"},
}

DROP_SHORT_RE = re.compile(r"^(\d{2})d([1-4])(?:\s+2)?$", re.I)
DROP_LONG_RE = re.compile(r"^drop\s+([1-4])\s+(20\d{2})(?:\s+2)?$", re.I)
EXPLICIT_VER_RE = re.compile(
    r"^(?:(je|be|java|bedrock)\b\s*)?(\d+(?:\.\d+)+)(?:\s+2)?$", re.I)
FUTURE_RE = re.compile(r"^(?:(je|be|java|bedrock)\b\s*)?future$", re.I)

HEADING_RE = re.compile(r"^(={2,6})\s*(.+?)\s*\1\s*$", re.M)
COMMENT_RE = re.compile(r"<!--.*?-->", re.S)

ONLY_CALL_RE = re.compile(r"\{\{\s*only\s*(?=\||\}\})", re.I)
IN_CALL_RE = re.compile(r"\{\{\s*in\s*(?=\||\}\})", re.I)
EXCL_CALL_RE = re.compile(r"\{\{\s*exclusive\s*(?=\||\}\})", re.I)


def _mw():
    """延迟导入 mcwfix，避免与 mcwfix.py 顶部的 import 形成循环。"""
    import mcwfix
    return mcwfix


# --------------------------------------------------------------------------- #
# 版本 / drop 规范化
# --------------------------------------------------------------------------- #
def parse_drop_token(value):
    """'26d4' / '26d4 2' / 'drop 4 2026' / 'drop 4 2026 2' -> '2026-d4'；不匹配返回 None。"""
    s = re.sub(r"\s+", " ", (value or "").strip())
    m = DROP_SHORT_RE.match(s)
    if m:
        yy, n = int(m.group(1)), int(m.group(2))
        if yy < 26:
            return None
        return "%d-d%d" % (2000 + yy, n)
    m = DROP_LONG_RE.match(s)
    if m:
        n, year = int(m.group(1)), int(m.group(2))
        if year < 2026:
            return None
        return "%d-d%d" % (year, n)
    return None


def _ver_tuple(ver):
    try:
        return tuple(int(x) for x in str(ver).split("."))
    except Exception:
        return None


def _infer_editions_for_version(ver, drops):
    eds = set()
    for item in drops.values():
        if str(item.get("je")) == ver:
            eds.add("je")
        if str(item.get("be")) == ver:
            eds.add("be")
    return eds


def parse_version_value(value, drops):
    """把一个参数值解析成版本条目列表。

    每条：{"edition","version","future","drop","unknown","raw"}
    - drop 写法展开成两个平台（je+be），带 drop id；
    - `je 26.4` / `BE 26.70` 这种带前缀的直接定平台；
    - 不带前缀的 `26.4` 按 drops 表里的版本号推断平台；推断不出时两个平台都记；
    - `be future` / `future` 记 future=True；
    - 解析不了的返回 []。
    """
    s = re.sub(r"\s+", " ", (value or "").strip())
    if not s:
        return []
    m = FUTURE_RE.match(s)
    if m:
        lab = (m.group(1) or "").lower()
        eds = [EDITION_ALIAS[lab]] if lab else ["je", "be"]
        return [{"edition": ed, "version": "future", "future": True, "drop": None,
                 "unknown": False, "raw": s} for ed in eds]
    drop = parse_drop_token(s)
    if drop:
        item = drops.get(drop)
        if not item:
            return [{"edition": None, "version": None, "future": False, "drop": drop,
                     "unknown": True, "raw": s}]
        return [{"edition": ed, "version": str(item[ed]), "future": False, "drop": drop,
                 "unknown": False, "raw": s} for ed in ("je", "be")]
    m = EXPLICIT_VER_RE.match(s)
    if m:
        lab, ver = (m.group(1) or "").lower(), m.group(2)
        if lab:
            eds = [EDITION_ALIAS[lab]]
        else:
            eds = sorted(_infer_editions_for_version(ver, drops)) or ["je", "be"]
        return [{"edition": ed, "version": ver, "future": False, "drop": None,
                 "unknown": False, "raw": s} for ed in eds]
    return []


def build_release_ctx(cfg, released_override=None):
    """构造已发布版本上下文。失败抛 ValueError（带中文提示）。"""
    drops_raw = cfg.get("drops")
    drops = {}
    if isinstance(drops_raw, dict) and drops_raw:
        for k, v in drops_raw.items():
            if isinstance(v, dict) and v.get("je") and v.get("be"):
                drops[str(k)] = {"je": str(v["je"]), "be": str(v["be"])}
    if not drops:
        drops = dict(DEFAULT_DROPS)

    raw = released_override if released_override is not None else cfg.get("released")
    if isinstance(raw, str):
        items = [x.strip() for x in raw.replace("，", ",").split(",") if x.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw if str(x).strip()]
    elif raw:
        items = [str(raw)]
    else:
        items = []
    if not items:
        raise ValueError("没有配置已发布版本：请在 config.json 的 released 里写（如 [\"2026-d4\"]），"
                         "或用 --released \"2026-d4\" / --released \"JE 26.4,BE 26.70\" 指定。")

    released_drops = set()
    released = {"je": set(), "be": set()}
    unknown_tokens = []
    for tok in items:
        drop = parse_drop_token(tok)
        if drop:
            if drop in drops:
                released_drops.add(drop)
                released["je"].add(drops[drop]["je"])
                released["be"].add(drops[drop]["be"])
            else:
                # 也允许 released 里直接写 drop id（如 "2026-d4"）：它本身不匹配 DROP_*_RE
                if tok in drops:
                    released_drops.add(tok)
                    released["je"].add(drops[tok]["je"])
                    released["be"].add(drops[tok]["be"])
                else:
                    unknown_tokens.append(tok)
            continue
        if tok in drops:
            released_drops.add(tok)
            released["je"].add(drops[tok]["je"])
            released["be"].add(drops[tok]["be"])
            continue
        entries = parse_version_value(tok, drops)
        if not entries or any(e.get("unknown") for e in entries):
            unknown_tokens.append(tok)
            continue
        for e in entries:
            released[e["edition"]].add(e["version"])

    if not any(released.values()):
        raise ValueError("released 里的值都没解析出来：%s" % (", ".join(items)))

    max_tuples = {}
    for ed in ("je", "be"):
        ts = [_ver_tuple(v) for v in released[ed]]
        ts = [x for x in ts if x]
        if ts:
            max_tuples[ed] = max(ts)
    ctx = {"drops": drops, "released_drops": released_drops,
           "released": released, "max_tuples": max_tuples,
           "unknown_tokens": unknown_tokens}
    return ctx


def version_status(entry, ctx):
    """released / past / future / unknown"""
    if entry.get("unknown"):
        return "unknown"
    if entry.get("future"):
        return "future"
    ed, ver = entry.get("edition"), entry.get("version")
    if entry.get("drop") in ctx["released_drops"] or ver in ctx["released"][ed]:
        return "released"
    t = _ver_tuple(ver)
    mx = ctx["max_tuples"].get(ed)
    if t and mx:
        if t < mx:
            return "past"
        if t > mx:
            return "future"
    return "future"


# --------------------------------------------------------------------------- #
# 文本工具
# --------------------------------------------------------------------------- #
def _brace_end(masked, start):
    """从 `{{` 起点找到配对的 `}}` 之后的位置。"""
    depth, i, n = 0, start, len(masked)
    while i < n - 1:
        two = masked[i:i + 2]
        if two == "{{":
            depth += 1
            i += 2
            continue
        if two == "}}":
            depth -= 1
            i += 2
            if depth <= 0:
                return i
            continue
        i += 1
    return n


def _parse_args(call):
    """把模板调用拆成 (named, positional)。"""
    mw = _mw()
    parts = mw.split_params(call)[1:]
    named, pos = {}, []
    for part in parts:
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$", part, re.S)
        if m:
            named[m.group(1).strip().lower()] = m.group(2).strip()
        else:
            pos.append(part.strip())
    return named, pos


def iter_markers(text, alias_map):
    """找出所有标记模板调用（带位置）。"""
    mw = _mw()
    masked = mw.mask_noise(text)
    headings = [(m.start(), len(m.group(1)), m.group(2).strip()) for m in HEADING_RE.finditer(masked)]
    out, spans = [], []
    for m in re.finditer(r"\{\{", masked):
        pos = m.start()
        if any(a <= pos < b for a, b in spans):
            continue
        name, _npos = mw._read_name(masked, m.end())
        if not name or len(name) > 80:
            continue
        canon = alias_map.get(mw.norm_tpl_name(name))
        if not canon:
            continue
        end = _brace_end(masked, pos)
        call_masked = masked[pos:end]
        call_raw = text[pos:end]
        named, posl = _parse_args(call_masked)
        line = masked.count("\n", 0, pos) + 1
        section = ""
        for hoff, _lvl, htitle in headings:
            if hoff < pos:
                section = htitle
            else:
                break
        out.append({
            "template": canon, "name_written": name,
            "start": pos, "end": end, "line": line, "section": section,
            "call": re.sub(r"\s+", " ", call_raw).strip(),
            "named": named, "positional": posl,
        })
        spans.append((pos, end))
    return out


def _clean_o(value):
    """o= / only= 参数 -> 'je' / 'be' / 'other' / None"""
    s = (value or "").strip().lower()
    if not s:
        return None
    if s in EDITION_ALIAS:
        return EDITION_ALIAS[s]
    return "other"


def _platform_set(values):
    """一组平台参数 -> set；认不出的记 'other'。"""
    out = set()
    for v in values:
        s = (v or "").strip().lower()
        if not s:
            continue
        if s in EDITION_ALIAS:
            out.add(EDITION_ALIAS[s])
        else:
            out.add("other")
    return out


def _classify_marker(mk, ctx):
    """解析标记为统一结构（entries 带 status）。"""
    drops = ctx["drops"]
    t = mk["template"]
    named, pos = mk["named"], mk["positional"]
    info = {"template": t, "family": "other", "semantics": None,
            "entries": [], "content": named.get("for") or None,
            "o": None, "raw": mk["call"], "line": mk["line"],
            "section": mk["section"]}

    def _add_versions_from(positional, drop_named=False):
        for p in positional:
            for e in parse_version_value(p, drops):
                e = dict(e)
                e["status"] = version_status(e, ctx)
                info["entries"].append(e)

    if t in ("Upcoming", "Until"):
        info["family"] = "upcoming" if t == "Upcoming" else "until"
        info["semantics"] = info["family"]
        _add_versions_from(pos)
        info["o"] = _clean_o(named.get("o") or named.get("only"))
    elif t == "In update":
        info["family"] = "in_update"
        tt = (named.get("t") or named.get("template") or "").strip().lower()
        if tt in ("", "upcoming"):
            info["semantics"] = "upcoming"
        elif tt in ("unt", "until"):
            info["semantics"] = "until"
        else:
            info["semantics"] = None
        if pos:
            for e in parse_version_value(pos[0], drops):
                e = dict(e)
                e["status"] = version_status(e, ctx)
                info["entries"].append(e)
            rest = [x for x in pos[1:] if x]
            if "for" not in named and rest:
                info["content"] = rest[0]
        info["o"] = _clean_o(named.get("o") or named.get("only"))
    elif t in ("InUpcoming", "InUntil"):
        info["family"] = "page_tag"
        _add_versions_from(pos)
        info["o"] = _clean_o(named.get("o") or named.get("only"))
    elif t in ("Added in development", "Removed in development"):
        info["family"] = "page_tag"
        for key, ed in (("jev", "je"), ("bev", "be")):
            if named.get(key):
                for e in parse_version_value("%s %s" % (ed, named[key]), drops):
                    e = dict(e); e["status"] = version_status(e, ctx)
                    info["entries"].append(e)
        _add_versions_from([p for p in pos if "=" not in p])
    elif t in EXPERIMENTAL_FAMILY:
        info["family"] = "experimental"
    return info


def _released_entries(info):
    return [e for e in info["entries"] if e["status"] in ("released", "past")]


def _future_entries(info):
    return [e for e in info["entries"] if e["status"] == "future"]


# --------------------------------------------------------------------------- #
# 对照表 -> 期望类别
# --------------------------------------------------------------------------- #
def expectation(info):
    """对旧标记给出发布后的期望类别。返回 dict 或 None。"""
    fam = info["family"]
    if fam == "experimental":
        return None
    rel = _released_entries(info)
    fut = _future_entries(info)
    if not rel:
        return None
    if fam == "in_update":
        if fut:
            return {"category": "MIXED", "severity": "soft",
                    "note": "同一标记含未发布版本与已发布版本，请按对照表人工确认"}
        if info["semantics"] == "upcoming":
            return {"category": "KEEP", "severity": "hard", "note": ""}
        if info["semantics"] == "until":
            return {"category": "DELETE", "severity": "hard", "note": ""}
        return {"category": None, "severity": "soft",
                "note": "In update 的 t/template 语义无法判定，请人工确认"}
    if fam in ("upcoming", "until"):
        if fut:
            return {"category": "MIXED", "severity": "soft",
                    "note": "同一标记含未发布版本与已发布版本，请按对照表人工确认"}
        eds = {e["edition"] for e in rel}
        o = info.get("o")
        if fam == "upcoming":
            if eds == {"je", "be"}:
                if o is None:
                    return {"category": "KEEP", "severity": "hard", "note": ""}
                return {"category": None, "severity": "soft",
                        "note": "两版版本号同时出现却带 o 参数，请人工确认"}
            if eds == {"je"}:
                if o == "be":
                    return {"category": "KEEP", "severity": "hard", "note": ""}
                if o is None:
                    return {"category": "ONLY_JE", "severity": "soft",
                            "note": "单版本 upcoming：若为 Java 独有应改为 only|JE；若是漏写基岩版版本号则保留正文"}
                return {"category": None, "severity": "soft",
                        "note": "该 Upcoming 参数组合不常见，请人工确认"}
            if eds == {"be"}:
                if o == "je":
                    return {"category": "KEEP", "severity": "hard", "note": ""}
                if o is None:
                    return {"category": "ONLY_BE", "severity": "soft",
                            "note": "单版本 upcoming：若为基岩版独有应改为 only|BE；若是漏写 Java 版版本号或延期则保留正文/标记"}
                return {"category": None, "severity": "soft",
                        "note": "该 Upcoming 参数组合不常见，请人工确认"}
            return None
        # until
        if eds == {"je", "be"}:
            if o is None:
                return {"category": "DELETE", "severity": "hard", "note": ""}
            return {"category": None, "severity": "soft",
                    "note": "两版版本号同时出现却带 o 参数，请人工确认"}
        if eds == {"je"}:
            if o == "je":
                return {"category": "DELETE", "severity": "hard", "note": ""}
            if o is None:
                return {"category": "ONLY_BE", "severity": "soft",
                        "note": "Until 仅 JE：若基岩版保留该内容应改为 only|BE；若只是旧值被替换，删掉即可"}
            return {"category": None, "severity": "soft",
                    "note": "该 Until 参数组合不常见，请人工确认"}
        if eds == {"be"}:
            if o == "be":
                return {"category": "DELETE", "severity": "hard", "note": ""}
            if o is None:
                return {"category": "ONLY_JE", "severity": "soft",
                        "note": "Until 仅 BE：若 Java 版保留该内容应改为 only|JE；若只是旧值被替换，删掉即可"}
            return {"category": None, "severity": "soft",
                    "note": "该 Until 参数组合不常见，请人工确认"}
    return None


# --------------------------------------------------------------------------- #
# 正文匹配（归一化 + bigram 覆盖率）
# --------------------------------------------------------------------------- #
def norm_with_map(text):
    """归一化：跳注释、跳空白、小写。返回 (归一化串, 原文字符下标列表)。"""
    skip = [False] * len(text)
    for m in COMMENT_RE.finditer(text):
        for i in range(m.start(), m.end()):
            skip[i] = True
    out, idx = [], []
    for i, ch in enumerate(text):
        if skip[i] or ch.isspace():
            continue
        out.append(ch.lower())
        idx.append(i)
    return "".join(out), idx


def norm_plain(text):
    s = COMMENT_RE.sub("", text or "")
    return re.sub(r"\s+", "", s).lower()


def _content_chars(s):
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", s, flags=re.I)


def _bigrams(chars):
    if len(chars) < 2:
        return set(chars)
    return {chars[i:i + 2] for i in range(len(chars) - 1)}


def locate_content(new_text, content):
    """在新文本里找正文。

    返回 {"exact":[(raw_start, raw_end), ...], "coverage": float,
          "probe": (raw_start, raw_end)|None}
    """
    nc = norm_plain(content)
    res = {"exact": [], "coverage": 0.0, "probe": None}
    if not nc:
        return res
    nn, imap = norm_with_map(new_text)
    start = 0
    while True:
        i = nn.find(nc, start)
        if i < 0:
            break
        res["exact"].append((imap[i], imap[i + len(nc) - 1] + 1))
        start = i + 1
    cc = _content_chars(nc)
    if cc:
        gn = _bigrams(_content_chars(nn))
        gc = _bigrams(cc)
        if gc:
            res["coverage"] = len(gc & gn) / float(len(gc))
    if not res["exact"] and len(nc) >= 3:
        probe = nc[:min(8, len(nc))]
        i = nn.find(probe)
        if i >= 0:
            res["probe"] = (imap[i], imap[i + len(probe) - 1] + 1)
    return res


# --------------------------------------------------------------------------- #
# 平台作用域
# --------------------------------------------------------------------------- #
def _find_calls(masked, start, end, pattern):
    """在 masked[start:end] 内找模板调用；返回 [(call_start, call_end, call_str)]"""
    out = []
    for m in pattern.finditer(masked, start, end):
        cs = m.start()
        ce = _brace_end(masked, cs)
        out.append((cs, ce, masked[cs:ce]))
    return out


def _call_platforms(call):
    """only / in / exclusive 调用的平台集合 + named 参数。"""
    named, pos = _parse_args(call)
    plats = _platform_set([p for p in pos if p])
    return plats, named


def _title_scope(title):
    s = set()
    if "Java版" in (title or ""):
        s.add("je")
    if "基岩版" in (title or ""):
        s.add("be")
    return s


def _lineno(text, pos):
    return text.count("\n", 0, max(0, pos)) + 1


def scope_at(new_text, span, title):
    """给定正文在新文本里的范围 (start, end)，找出所有平台作用域。

    返回 {"scopes": [(kind, set, evidence), ...], "snippet": "..."}
    """
    masked = _mw().mask_noise(new_text)
    start, end = span
    found = []

    ts = _title_scope(title)
    if ts:
        found.append(("页面标题", ts, "标题含「%s」" % ("Java版" if ts == {"je"} else
                                                     "基岩版" if ts == {"be"} else "Java版/基岩版")))

    # --- only ---
    # 1) for= 包裹：找包住正文的 only 调用
    for cs, ce, call in _find_calls(masked, max(0, start - 8000), end, ONLY_CALL_RE):
        if cs < start and ce >= end:
            plats, named = _call_platforms(call)
            if "for" in named:
                found.append(("only(包裹)", plats, call.strip()[:90]))
                break
    # 2) 后缀：正文后面紧跟的 only（不带 for）
    m = re.match(r"^\s*(\{\{\s*only\s*\|[^{}]*\}\})", masked[end:end + 200], re.I)
    if m:
        call = m.group(1)
        plats, named = _call_platforms(call)
        if "for" not in named:
            found.append(("only(后缀)", plats, call.strip()[:90]))

    # --- in：同一行内、正文之前最近的一个 ---
    ls = masked.rfind("\n", 0, start) + 1
    calls = _find_calls(masked, ls, start, IN_CALL_RE)
    if calls:
        cs, ce, call = calls[-1]
        if ce <= start:
            plats, _named = _call_platforms(call)
            found.append(("in(同行)", plats, call.strip()[:90]))

    # --- exclusive ---
    headings = [(m.start(), len(m.group(1)), m.group(2).strip())
                for m in HEADING_RE.finditer(masked)]
    prev_h = [h for h in headings if h[0] < start]
    if prev_h:
        hs = prev_h[-1][0]
        # 同一标题段落内：带 section 的 exclusive
        calls = _find_calls(masked, hs, start, EXCL_CALL_RE)
        if calls:
            cs, ce, call = calls[-1]
            plats, named = _call_platforms(call)
            if "section" in named and str(named["section"]).strip().lower() not in ("0", "no", "false"):
                found.append(("exclusive(段落)", plats, call.strip()[:90]))
    # 页面级：导言里 / 前面不带 section 的 exclusive（跨段落仍有效）
    calls = _find_calls(masked, 0, start, EXCL_CALL_RE)
    page_calls = []
    for cs, ce, call in calls:
        plats, named = _call_platforms(call)
        if "section" not in named:
            page_calls.append((plats, call))
    if page_calls:
        plats, call = page_calls[-1]
        found.append(("exclusive(页面)", plats, call.strip()[:90]))

    snippet = re.sub(r"\s+", " ", new_text[max(0, start - 30):min(len(new_text), end + 30)])
    return {"scopes": found, "snippet": snippet}


def _scope_text(scopes):
    if not scopes:
        return "未找到平台限定"
    parts = []
    for kind, plats, ev in scopes:
        names = "/".join("JE" if p == "je" else "BE" if p == "be" else "其他平台"
                         for p in sorted(plats))
        parts.append("%s → %s（%s）" % (kind, names or "无平台", ev))
    return "；".join(parts)


# --------------------------------------------------------------------------- #
# 单页检查
# --------------------------------------------------------------------------- #
def _issue(rule, severity, message, detail="", line=None, old_call=None):
    d = {"rule": rule, "severity": severity, "message": message}
    if detail:
        d["detail"] = detail
    if line:
        d["line"] = line
    if old_call:
        d["old_call"] = old_call
    return d


def _fmt_versions(entries, statuses=None, with_status=False):
    out = []
    for e in entries:
        if statuses and e["status"] not in statuses:
            continue
        ed = "JE" if e["edition"] == "je" else "BE" if e["edition"] == "be" else "?"
        ver = e["version"] if e["version"] else (e.get("drop") or "?")
        s = "%s %s" % (ed, ver)
        if with_status:
            s += "(%s)" % e["status"]
        out.append(s)
    return "、".join(out)


def _meaningful_content(content):
    s = (content or "").strip()
    if not s:
        return False
    if re.fullmatch(r"(?:&[A-Za-z0-9#]+;)+", s):
        return False
    return len(_content_chars(norm_plain(s))) >= 2


def review_page(title, old_text, new_text, ctx, alias_map, content_threshold=0.65):
    """检查单页改动，返回 (issues, suppressed)。"""
    old_markers = iter_markers(old_text, alias_map)
    new_markers = iter_markers(new_text, alias_map)
    old_infos = [(_classify_marker(mk, ctx), mk) for mk in old_markers]
    new_infos = [(_classify_marker(mk, ctx), mk) for mk in new_markers]

    issues, suppressed = [], []
    changed = old_text != new_text

    # ---------- M1: Experimental 家族，人工复核 ----------
    exp_old = [mk for mk in old_markers if mk["template"] in EXPERIMENTAL_FAMILY]
    exp_new = [mk for mk in new_markers if mk["template"] in EXPERIMENTAL_FAMILY]
    if changed and (exp_old or exp_new):
        calls = ["旧：" + mk["call"][:160] for mk in exp_old[:3]]
        calls += ["新：" + mk["call"][:160] for mk in exp_new[:3]]
        issues.append(_issue(
            "M1", "manual", "涉及实验性模板（Experimental / In exp / Experimental in development），请人工复核",
            detail="；".join(calls), line=(exp_old[0]["line"] if exp_old else None)))

    # ---------- R1: 新文本残留已发布标记 ----------
    for info, mk in new_infos:
        if info["family"] == "experimental":
            continue
        rel = _released_entries(info)
        if rel:
            issues.append(_issue(
                "R1", "hard", "残留已发布版本标记（%s）" % info["template"],
                detail="版本：%s" % _fmt_versions(rel), line=mk["line"], old_call=mk["call"][:200]))

    # ---------- R2: 未发布标记丢失 ----------
    new_future_sets = []
    for info2, _mk2 in new_infos:
        if info2["family"] == "experimental":
            continue
        for e in _future_entries(info2):
            new_future_sets.append((info2["template"], e["edition"], e["version"], e.get("drop")))
    for info, mk in old_infos:
        if info["family"] == "experimental":
            continue
        missing = []
        for e in _future_entries(info):
            hit = False
            for (tp, ed, ver, drop) in new_future_sets:
                if tp != info["template"]:
                    continue
                if e.get("drop") and drop and e["drop"] == drop:
                    hit = True; break
                if not e.get("drop") and ed == e["edition"] and ver == e["version"]:
                    hit = True; break
            if not hit:
                missing.append("%s %s" % ("JE" if e["edition"] == "je" else "BE", e["version"]))
        if missing:
            issues.append(_issue(
                "R2", "hard", "未发布版本标记丢失：修改后找不到 %s 的 %s 版本标记" % (
                    info["template"], "、".join(missing)),
                detail="旧标记：%s" % mk["call"][:200], line=mk["line"], old_call=mk["call"][:200]))

    # ---------- R3/R4/R5/R6: 已发布标记的正文 / 平台限定 ----------
    for info, mk in old_infos:
        if info["family"] == "experimental":
            continue
        exp = expectation(info)
        if not exp:
            continue
        cat, sev, note = exp.get("category"), exp.get("severity", "soft"), exp.get("note", "")
        content = (info.get("content") or "").strip()

        if cat is None:
            # 形态不明 / 混合：给人工确认软提示
            issues.append(_issue(
                "R?", "soft", "标记形态需人工确认：%s" % (note or "无法自动判定"),
                detail="旧标记：%s" % mk["call"][:200], line=mk["line"], old_call=mk["call"][:200]))
            continue
        if cat == "MIXED":
            # 未发布部分由 R2 管；这里只处理已发布版本是否清干净由 R1 管
            continue
        if not _meaningful_content(content):
            continue

        loc = locate_content(new_text, content)
        exact = loc["exact"]
        cov = loc["coverage"]
        short_content = len(_content_chars(norm_plain(content))) < 6

        if cat == "KEEP":
            if not exact and cov < content_threshold:
                issues.append(_issue(
                    "R3", "hard", "应保留的正文疑似丢失（期望保留）",
                    detail="旧标记 %s；正文：%s；匹配度 %.2f" % (
                        mk["call"][:160], content[:120], cov),
                    line=mk["line"], old_call=mk["call"][:200]))
                continue
            # R6: 两版都有的内容被包进 only
            if exact:
                for span in exact[:8]:
                    sc = scope_at(new_text, span, title)
                    for kind, plats, ev in sc["scopes"]:
                        if kind.startswith("only") and plats == {"je"} or \
                                kind.startswith("only") and plats == {"be"}:
                            issues.append(_issue(
                                "R6", "soft", "疑似误加 only：该内容发布后两版都应有",
                                detail="%s；正文：%s；位置：%s" % (
                                    ev, content[:80], sc["snippet"][:120]),
                                line=mk["line"], old_call=mk["call"][:200]))
                            break
                    else:
                        continue
                    break
        elif cat in ("ONLY_JE", "ONLY_BE"):
            expect_ed = "je" if cat == "ONLY_JE" else "be"
            expect_name = "only|JE" if expect_ed == "je" else "only|BE"
            if not exact:
                if cov < content_threshold:
                    if sev == "hard":
                        issues.append(_issue(
                            "R3", "hard", "应保留的正文疑似丢失（期望保留并限定 %s）" % expect_name,
                            detail="旧标记 %s；正文：%s；匹配度 %.2f" % (
                                mk["call"][:160], content[:120], cov),
                            line=mk["line"], old_call=mk["call"][:200]))
                    else:
                        issues.append(_issue(
                            "R5", "soft", "正文未原样保留：若另一平台仍保留该内容，应改为 %s；否则可忽略（需人工确认）" % expect_name,
                            detail="旧标记 %s；正文：%s；匹配度 %.2f" % (
                                mk["call"][:160], content[:120], cov),
                            line=mk["line"], old_call=mk["call"][:200]))
                else:
                    issues.append(_issue(
                        "R5", sev, "正文疑似被改写，无法确认是否已限定 %s（需人工确认）" % expect_name,
                        detail="旧标记 %s；正文：%s；匹配度 %.2f" % (
                            mk["call"][:160], content[:120], cov),
                        line=mk["line"], old_call=mk["call"][:200]))
                continue
            ok_any = False
            evidence = None
            for span in exact[:8]:
                sc = scope_at(new_text, span, title)
                ok = any(plats == {expect_ed} for _k, plats, _e in sc["scopes"])
                if ok:
                    ok_any = True
                    suppressed.append(_issue(
                        "R5", "suppressed", "已豁免：正文已有 %s 平台限定" % expect_name,
                        detail="%s；正文：%s" % (_scope_text(sc["scopes"]), content[:80]),
                        line=mk["line"], old_call=mk["call"][:200]))
                    break
                if evidence is None:
                    evidence = sc
            if not ok_any:
                ev = evidence or {"scopes": [], "snippet": ""}
                issues.append(_issue(
                    "R5", sev, "疑似缺少平台限定：应为 %s" % expect_name,
                    detail="旧标记 %s；正文：%s；现有作用域：%s；位置：%s" % (
                        mk["call"][:160], content[:80], _scope_text(ev["scopes"]),
                        ev["snippet"][:120]),
                    line=mk["line"], old_call=mk["call"][:200]))
        elif cat == "DELETE":
            if short_content:
                continue
            if exact or cov >= 0.85:
                issues.append(_issue(
                    "R4", "hard", "失效内容疑似残留（发布后两版都不应保留）",
                    detail="旧标记 %s；正文：%s；匹配度 %.2f" % (
                        mk["call"][:160], content[:120], cov),
                    line=mk["line"], old_call=mk["call"][:200]))
    return issues, suppressed
