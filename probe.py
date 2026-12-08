#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读探针（2026-12-07）——只记录，不发 Telegram，不碰 uw_monitor.py / uw_state.json / main 分支。

记什么（写进仓库的 probe-data 分支；只存时间、数值、计数、标记，不存 FJ / UW 新闻原文）：
  q    每分钟一条：CNBC 的美债 2Y / 10Y、VIX、SPY（现价、前收、CNBC 自己的成交时间 → 算延迟和更新频率）
  nw   每条新闻一行：来源（uw / fj）、发布时间、我们第一次看到的时间、是否过监控现有规则、是否带数字、与另一家的重合与先后
  ev   经济数据发布后，各来源最先出现的相关新闻（任意一条 / 带数字的一条）离发布时间多少秒
  kal  Kalshi 公开接口：能不能读到、有哪些美联储盘口、买卖价（连续记录 12/09 会议的加息概率）
  cal  当天的经济日历（UW）：用来算"发布后多久读到数字"
  p    每次请求的状态（HTTP 码 / 耗时 / 条数）；403 / 401 / 429 连续两次就对该来源停手，不换身份、不绕过（UW 自己的 429 = 并发满了，跳过这一轮即可）

运行方式：见 probe.yml（GitHub 自带定时，07:30 ET 一段、12:30 ET 一段；手动 Run workflow 可做几分钟的冒烟测试）。
"""
from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone, time as dtime
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import requests

try:                                    # 解析别人给的 XML：优先 defusedxml（防恶意实体）；没装就退回标准库
    from defusedxml import ElementTree as XML
except ImportError:                     # pragma: no cover
    import xml.etree.ElementTree as XML

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

UW_BASE = "https://api.unusualwhales.com"
CNBC_QUOTE = "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
CNBC_PARAMS = {"requestMethod": "itv", "noform": "1", "partnerId": "2", "fund": "1", "exthrs": "1", "output": "json", "events": "1"}
CNBC_SYMS = ("US2Y", "US10Y", ".VIX", "SPY")
# 与 uw_monitor.py 完全相同的请求头：这样测到的就是监控真正会遇到的情况
CNBC_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                "Accept": "application/json,text/plain,*/*"}
KALSHI_HOSTS = ("https://api.elections.kalshi.com/trade-api/v2", "https://external-api.kalshi.com/trade-api/v2")
KALSHI_SERIES = ("KXFEDDECISION", "KXFED")
FJ_URL = "https://www.financialjuice.com/feed.ashx?xy=rss"

# ---- 与 uw_monitor.py 相同的新闻过滤规则（原样复制，用来量"现有规则会放过多少"）----
NEWS_DENY = re.compile(r"newswire|globenewswire|business ?wire|accesswire|newsfile|einpresswire|prweb|marketwired|decrypt|blockchain news|coindesk|cointelegraph|the block", re.I)
NEWS_MACRO = re.compile(r"\b(fed|fomc|powell|warsh|treasury|yields?|tariffs?|sanctions?|iran|israel|ukraine|zelensky|russia|china|taiwan|oil|opec|inflation|cpi|ppi|pce|jobs|payrolls?|gdp|recession|"
                        r"shutdown|debt ceiling|rate (cut|hike)s?|reverse repo|repo|srf|default|downgrade|export controls?|trump|congress|testimony|testif\w+)\b", re.I)
NEWS_MEGA = re.compile(r"\b(nvidia|apple|microsoft|amazon|alphabet|google|meta platforms|tesla|broadcom|jpmorgan|berkshire|netflix|oracle)\b", re.I)
MEGA_TK = {"AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "META", "AVGO", "TSLA", "BRK.B", "JPM", "LLY", "V", "WMT", "ORCL", "XOM", "MA", "NFLX", "COST", "JNJ"}

# ---- 经济数据：日历里的事件名 → key；以及新闻标题里怎么认出它 ----
EV_NAME = {
    "CPI": re.compile(r"\bCPI\b|Consumer Price", re.I),
    "PPI": re.compile(r"\bPPI\b|Producer Price", re.I),
    "NFP": re.compile(r"Employment Report|Non-?farm|Payroll", re.I),
    "CLAIMS": re.compile(r"Jobless Claims", re.I),
    "RETAIL": re.compile(r"Retail Sales", re.I),
    "FOMC": re.compile(r"Federal Reserve interest rate decision|\bFOMC\b", re.I),
    "PCE": re.compile(r"\bPCE\b", re.I),
    "UMICH": re.compile(r"Michigan", re.I),
    "GDP": re.compile(r"\bGDP\b", re.I),
}
EV_TEXT = {
    "CPI": re.compile(r"\bCPI\b|consumer prices?", re.I),
    "PPI": re.compile(r"\bPPI\b|producer prices?", re.I),
    "NFP": re.compile(r"payrolls?|non-?farm|employment report|jobs report|unemployment rate", re.I),
    "CLAIMS": re.compile(r"jobless claims|initial claims|unemployment claims", re.I),
    "RETAIL": re.compile(r"retail sales", re.I),
    "FOMC": re.compile(r"\bFOMC\b|fed(?:eral reserve)? (?:raises|hikes|holds|keeps|lifts|leaves|cuts)|(?:raises|hikes|holds|keeps|lifts|leaves|cuts) (?:interest )?rates?|rate decision|federal funds", re.I),
    "PCE": re.compile(r"\bPCE\b", re.I),
    "UMICH": re.compile(r"michigan", re.I),
    "GDP": re.compile(r"\bGDP\b", re.I),
}
# "带数字"的粗判：有数字，并且有 % / bp / k / m / b 单位或 vs / exp / est / prior / actual 之类的对比词（粗略，会有少量误判）
_PRINT_UNIT = re.compile(r"\d\s*(?:%|bps?\b|k\b|m\b|b\b)|\b(?:vs\.?|versus|exp(?:ected)?|est(?:imates?)?|cons(?:ensus)?|prior|prev(?:ious)?|actual|forecast)\b", re.I)
_STOP = {"the", "and", "for", "with", "from", "that", "this", "its", "has", "have", "will", "after", "says", "say", "are", "was", "were", "been", "over", "into", "amid", "than", "more", "less"}


# ============================== 小工具 ==============================
def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    if not s or not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def num(x):
    if x is None or isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x) if math.isfinite(x) else None
    if isinstance(x, str):
        t = x.strip().replace(",", "").replace("%", "")
        if not t:
            return None
        try:
            v = float(t)
        except ValueError:
            return None
        return v if math.isfinite(v) else None
    return None


def env(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    return v.strip() if v is not None and v.strip() != "" else default


def uw_err_code(r):
    """UW 出错时返回的错误码（如 concurrent_limit_exceeded / volatility_scope_required）；取不到返回 None。"""
    try:
        j = r.json()
    except ValueError:
        return None
    if not isinstance(j, dict):
        return None
    e = j.get("error")
    return j.get("code") or (e.get("code") if isinstance(e, dict) else None)


def has_print(text: str) -> bool:
    return bool(re.search(r"\d", text)) and bool(_PRINT_UNIT.search(text))


def toks(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9$%.]+", text.lower()) if len(w) > 2 and w not in _STOP}


def similar(a: set, b: set) -> bool:
    inter = len(a & b)
    return inter >= 3 and inter / max(1, len(a | b)) >= 0.5


# ============================== 解析（纯函数，便于测试）==============================
def _cnbc_time(s):
    """CNBC 的时间戳形如 2026-11-27T13:00:00.000-0500；解析不了返回 None。"""
    if not s or not isinstance(s, str):
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", s.strip())
    if not m:
        return None
    off = m.group(2)
    if off and off != "Z" and ":" not in off:
        off = off[:3] + ":" + off[3:]
    return parse_iso(m.group(1) + (off or "Z"))


def parse_cnbc(raw) -> dict:
    """CNBC 批量行情 → {代码(大写): {v: 现价, p: 前收, lt: CNBC 成交时间(UTC datetime)|None}}。"""
    try:
        rows = (raw.get("FormattedQuoteResult") or {}).get("FormattedQuote") or []
    except AttributeError:
        return {}
    if isinstance(rows, dict):
        rows = [rows]
    out = {}
    for r in rows:
        if not isinstance(r, dict) or not r.get("symbol"):
            continue
        v = num(r.get("last"))
        if v is None:
            continue
        out[str(r["symbol"]).upper()] = {"v": v, "p": num(r.get("previous_day_closing")), "lt": _cnbc_time(r.get("last_time"))}
    return out


def parse_rss(content) -> list:
    """RSS 2.0 → [{id, title, ts(UTC datetime)|None}]；XML 坏了会抛异常（由调用方记录）。"""
    root = XML.fromstring(content)
    out = []
    for it in root.iter("item"):
        def g(tag):
            return (it.findtext(tag) or "").strip()
        title, guid, link, pub = g("title"), g("guid"), g("link"), g("pubDate")
        ts = None
        if pub:
            try:
                ts = parsedate_to_datetime(pub)
                ts = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
            except (TypeError, ValueError):
                ts = None
        if title:
            out.append({"id": guid or link or title, "title": html.unescape(title), "ts": ts})
    return out


def _kprob(m: dict, name: str):
    """Kalshi 的价格有两种写法：整数美分（yes_bid=54）或美元（yes_bid_dollars="0.5400" / 浮点）→ 统一成 0~1 的概率。"""
    for k in (name + "_dollars", name):
        raw = m.get(k)
        v = num(raw)
        if v is None:
            continue
        if k.endswith("_dollars") or isinstance(raw, float) or (isinstance(raw, str) and "." in raw):
            return round(v, 4)
        return round(v / 100.0, 4)
    return None


def parse_kalshi(raw, now: datetime | None = None, horizon_days: int = 45):
    """→ (第一条记录的字段名列表, [近期盘口…])；结构不对返回 (None, [])。字段名列表用来确认接口格式。"""
    mk = raw.get("markets") if isinstance(raw, dict) else None
    if not isinstance(mk, list):
        return None, []
    keys = sorted(mk[0].keys()) if mk and isinstance(mk[0], dict) else []
    out = []
    for m in mk:
        if not isinstance(m, dict):
            continue
        ct = parse_iso(m.get("close_time") or m.get("expiration_time"))
        if now is not None and ct is not None and (ct - now).days > horizon_days:
            continue
        out.append({"tk": str(m.get("ticker"))[:44], "ti": str(m.get("title") or m.get("yes_sub_title") or "")[:70],
                    "b": _kprob(m, "yes_bid"), "a": _kprob(m, "yes_ask"), "l": _kprob(m, "last_price"),
                    "v": num(m.get("volume")), "ct": iso(ct) if ct else None})
    out.sort(key=lambda x: (x["ct"] or "", x["tk"]))
    return keys, out[:40]


def parse_calendar(raw, day) -> list:
    """UW 经济日历 → 指定日期（ET）的事件：[{t: epoch, n: 名称, fc, pv, type}]。"""
    rows = raw.get("data") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return []
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        t = parse_iso(r.get("time"))
        if t is None or t.astimezone(ET).date() != day:
            continue
        out.append({"t": int(t.timestamp()), "n": str(r.get("event") or "")[:60], "fc": r.get("forecast"), "pv": r.get("prev"), "type": str(r.get("type") or "")})
    out.sort(key=lambda x: x["t"])
    return out


# ============================== 基础设施 ==============================
class Clock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def sleep(self, s: float):
        time.sleep(s)


class Log:
    def __init__(self, path: str, clock):
        self.path, self.clock, self.n = path, clock, 0

    def rec(self, d: dict):
        d = {"t": iso(self.clock.now()), **d}
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(d, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.n += 1


class Store:
    """把数据目录提交并推到 probe-data 分支。只推这个分支，永远不碰 main，所以不会和监控的状态提交打架。任何失败都只返回 False，不抛异常。"""

    def __init__(self, directory: str, push: bool, sleep=time.sleep, run=subprocess.run):
        self.dir, self.push, self.sleep, self.run = directory, push, sleep, run

    def _git(self, *args):
        return self.run(["git", "-C", self.dir, *args], capture_output=True, text=True, timeout=90)

    def commit_push(self, msg: str) -> bool:
        if not self.push:
            return True
        try:
            self._git("add", "-A")
            if self._git("diff", "--cached", "--quiet").returncode == 0:
                return True
            r = self._git("-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com", "commit", "-q", "-m", msg)
            if r.returncode != 0:
                return False
            for i in range(4):
                if self._git("push", "-q", "origin", "HEAD:refs/heads/probe-data").returncode == 0:
                    return True
                self._git("pull", "--rebase", "-q", "origin", "probe-data")
                self.sleep(2 * (i + 1))
        except (subprocess.SubprocessError, OSError):
            return False
        return False


class Task:
    def __init__(self, name, every, fn):
        self.name, self.every, self.fn, self.last = name, every, fn, None


# ============================== 探针本体 ==============================
class Probe:
    def __init__(self, log: Log, store: Store, clock, uw_key: str, s_pub, s_open, s_uw, fj_url: str = FJ_URL,
                 smoke: bool = False, commit_every: float = 1800.0):
        self.log, self.store, self.clock = log, store, clock
        self.uw_key, self.s_pub, self.s_open, self.s_uw, self.fj_url = uw_key, s_pub, s_open, s_uw, fj_url
        self.smoke, self.commit_every = smoke, commit_every
        self.stop = False
        self.halt: dict = {}                  # 来源 → 停手原因（HTTP 码）
        self.block: dict = {}                 # 来源 → 连续被拦次数
        self.seen: set = set()                # 已记录过的新闻（来源 + id 的哈希）
        self.recent: list = []                # 最近 6 小时的新闻词集（只在内存里，用来判重合，不落盘）
        self.events: dict = {}                # 今天的经济数据 key → 发布时间(epoch)
        self.ev_seen: set = set()
        self.cal_ok = False                   # 当天日历是否已读到（没读到就每 5 分钟再试，直到读到）
        self.fj_etag = self.fj_lm = None
        self.fj_hdr_last = None
        self.kal_keys_logged = False
        self.fj_bad = 0                       # FJ 连续解析失败次数（地址改了 / 返回了网页）
        self.kal_miss = 0                     # Kalshi 连续没读到任何近期盘口的次数
        self.t_start = self.clock.now().timestamp()
        self.counts: dict = {}
        self.tasks = [Task("q", self.every_q, self.task_q), Task("uw", self.every_news, self.task_uw_news),
                      Task("fj", self.every_news, self.task_fj), Task("kal", self.every_news, self.task_kal)]

    # ---------- 节奏 ----------
    def every_q(self, now) -> float:
        return 60.0

    def every_news(self, now) -> float:
        """平时 5 分钟一次；经济数据发布前 2 分钟到后 20 分钟改成每分钟（要量"发布后多久读到数字"）。冒烟测试每分钟。"""
        if self.smoke:
            return 60.0
        ts = now.timestamp()
        return 60.0 if any(rel - 120 <= ts <= rel + 1200 for rel in self.events.values()) else 300.0

    def request_stop(self):
        self.stop = True

    # ---------- 记账 ----------
    def bump(self, key: str, n: int = 1):
        self.counts[key] = self.counts.get(key, 0) + n

    def p(self, src: str, st: int, ms: int, **extra):
        self.log.rec({"k": "p", "s": src, "st": st, "ms": ms, **{k: v for k, v in extra.items() if v is not None}})

    def note(self, src: str, st: int, uw_code: str | None = None):
        """被拦的处理：外部来源 403 / 401 / 429 连续两次就停手（本次运行不再请求，不换身份不绕过）；UW 自己的 429（并发满）只跳过这一轮。"""
        bad = {401, 403} if src == "uw" else {401, 403, 429}
        if src in ("fj", "cnbc"):
            bad |= {404, 410}                                        # 地址没了：连续两次就别再敲门（Kalshi 的 404 只表示某个系列不存在，不算）
        if st in bad:
            self.block[src] = self.block.get(src, 0) + 1
            if self.block[src] >= 2 and src not in self.halt:
                self.halt[src] = st
                self.log.rec({"k": "halt", "s": src, "st": st, "code": uw_code})
        elif st in (200, 304):
            self.block[src] = 0

    # ---------- 新闻入账（UW 与 FJ 共用）----------
    def ingest(self, src: str, items: list) -> int:
        now = self.clock.now()
        fs = int(now.timestamp())
        new = 0
        items = sorted(items, key=lambda x: (x["ts"] is None, x["ts"].timestamp() if x["ts"] else 0))
        self.recent = [o for o in self.recent if o["fs"] > fs - 6 * 3600]
        for it in items:
            h = hashlib.sha1(f"{src}|{it['id']}".encode("utf-8")).hexdigest()[:10]
            if h in self.seen:
                continue
            self.seen.add(h)
            new += 1
            text, ts = it["title"], it["ts"]
            pub = int(ts.timestamp()) if ts else None
            base = pub is not None and pub < self.t_start - 120          # 开始记录之前就有的存量，不算"新到"，也不算延迟
            sn = str(it.get("sn") or "")
            macro = bool(NEWS_MACRO.search(text))
            mega = bool(NEWS_MEGA.search(text) or any(str(x).upper() in MEGA_TK for x in (it.get("tk") or [])))
            tradex = sn.lower() == "tradex"
            if src == "uw":
                px = it.get("mj") is True and not NEWS_DENY.search(sn) and (macro or mega or tradex)
            else:
                px = macro or mega
            prt = has_print(text)
            rec = {"k": "nw", "s": src, "h": h, "pub": pub, "fs": fs, "lag": (fs - pub) if pub is not None else None,
                   "cat": "+".join(n for n, f in (("macro", macro), ("mega", mega), ("tradex", tradex)) if f) or "-", "px": int(px), "num": int(prt)}
            if src == "uw":
                rec["mj"], rec["sn"] = int(it.get("mj") is True), sn[:20]
            evk = None
            for key, rel in self.events.items():
                if EV_TEXT[key].search(text) and rel - 300 <= fs <= rel + 4 * 3600:
                    evk = evk or key
                    if not base:
                        for kind in ("any", "num") if prt else ("any",):
                            if (src, key, kind) not in self.ev_seen:
                                self.ev_seen.add((src, key, kind))
                                self.log.rec({"k": "ev", "s": src, "ev": key, "kind": kind, "lag": fs - rel, "h": h})
            if evk:
                rec["ev"] = evk
            tk = toks(text)
            for o in reversed(self.recent):
                if o["s"] != src and similar(tk, o["tk"]):
                    rec["ov"] = o["h"]
                    rec["lead"] = None if (base or o.get("b")) else fs - o["fs"]      # lead>0：对方更早被我们看到；存量的"第一次看到"不是真的，没法比先后
                    break
            self.recent.append({"s": src, "tk": tk, "h": h, "fs": fs, "b": base})
            if base:
                rec["b"] = 1
            self.log.rec(rec)
        self.bump(f"{src}_new", new)
        return new

    # ---------- 各来源 ----------
    def task_q(self, now):
        if "cnbc" in self.halt:
            return
        t0 = time.monotonic()
        try:
            r = self.s_pub.get(CNBC_QUOTE, params={"symbols": "|".join(CNBC_SYMS), **CNBC_PARAMS}, timeout=(3, 8))
        except requests.RequestException as e:
            self.p("cnbc", 0, int((time.monotonic() - t0) * 1000), err=type(e).__name__)
            return
        ms = int((time.monotonic() - t0) * 1000)
        self.note("cnbc", r.status_code)
        if r.status_code != 200:
            self.p("cnbc", r.status_code, ms)
            return
        try:
            rows = parse_cnbc(r.json())
        except ValueError:
            self.p("cnbc", 200, ms, err="bad_json")
            return
        rec = {"k": "q", "st": 200, "ms": ms}
        t = self.clock.now()
        for sym in CNBC_SYMS:
            q = rows.get(sym.upper())
            rec[sym] = None if not q else {"v": q["v"], "p": q["p"], "lt": iso(q["lt"]) if q["lt"] else None,
                                           "age": int(t.timestamp() - q["lt"].timestamp()) if q["lt"] else None}
        self.log.rec(rec)
        self.bump("q")

    def task_uw_news(self, now):
        if not self.uw_key or "uw" in self.halt:
            return
        t0 = time.monotonic()
        try:
            r = self.s_uw.get(UW_BASE + "/api/news/headlines", params={"limit": 100}, timeout=(5, 20))
        except requests.RequestException as e:
            self.p("uw", 0, int((time.monotonic() - t0) * 1000), err=type(e).__name__)
            return
        ms = int((time.monotonic() - t0) * 1000)
        if r.status_code != 200:
            code = uw_err_code(r)
            self.p("uw", r.status_code, ms, err=str(code)[:40] if code else None)
            self.note("uw", r.status_code, code)
            return
        self.note("uw", 200)
        try:
            raw = r.json()
        except ValueError:
            self.p("uw", 200, ms, err="bad_json")
            return
        rows = raw.get("data") if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            self.p("uw", 200, ms, err="no_list")
            return
        items = []
        for x in rows:
            if not isinstance(x, dict) or not x.get("headline"):
                continue
            items.append({"id": str(x.get("headline")), "title": html.unescape(str(x.get("headline"))).strip(), "ts": parse_iso(x.get("created_at")),
                          "mj": x.get("is_major"), "sn": x.get("source"), "tk": x.get("tickers") if isinstance(x.get("tickers"), list) else []})
        oldest = min((i["ts"].timestamp() for i in items if i["ts"]), default=None)
        new = self.ingest("uw", items)
        self.p("uw", 200, ms, n=len(items), new=new, old=int(oldest) if oldest else None)

    def task_fj(self, now):
        if "fj" in self.halt:
            return
        hdr = {}
        if self.fj_etag:
            hdr["If-None-Match"] = self.fj_etag
        if self.fj_lm:
            hdr["If-Modified-Since"] = self.fj_lm
        t0 = time.monotonic()
        try:
            r = self.s_open.get(self.fj_url, headers=hdr, timeout=(5, 15))
        except requests.RequestException as e:
            self.p("fj", 0, int((time.monotonic() - t0) * 1000), err=type(e).__name__)
            return
        ms = int((time.monotonic() - t0) * 1000)
        self.note("fj", r.status_code)
        if r.status_code != 200:
            self.p("fj", r.status_code, ms)
            return
        self.fj_etag, self.fj_lm = r.headers.get("ETag"), r.headers.get("Last-Modified")
        try:
            items = parse_rss((r.content or b"")[:2_000_000])
            if not items:
                raise ValueError("no_items")                          # 能解析但一条都没有：多半不是 RSS 了
        except Exception as e:  # noqa: BLE001  —— XML 坏了 / 不是 RSS（比如被改址到网页）：记下来；连续 6 次就停手
            self.fj_bad += 1
            self.p("fj", 200, ms, err="no_items" if str(e) == "no_items" else f"parse:{type(e).__name__}")
            if self.fj_bad >= 6 and "fj" not in self.halt:
                self.halt["fj"] = "parse"
                self.log.rec({"k": "halt", "s": "fj", "st": "parse"})
            return
        self.fj_bad = 0
        hd = {k: r.headers.get(k) for k in ("Age", "Cache-Control", "Last-Modified", "Date", "CF-Cache-Status", "X-Cache") if r.headers.get(k)}
        newest = max((i["ts"].timestamp() for i in items if i["ts"]), default=None)
        new = self.ingest("fj", items)
        keep = hd if hd != self.fj_hdr_last else None             # 响应头只在变化时记（看 CDN 缓存和新鲜度）
        self.fj_hdr_last = hd
        self.p("fj", 200, ms, n=len(items), new=new, newest=int(newest) if newest else None, hdr=keep)

    def task_kal(self, now):
        if "kal" in self.halt:
            return
        any_mk = False
        for series in KALSHI_SERIES:
            got = None
            for host in KALSHI_HOSTS:
                t0 = time.monotonic()
                try:
                    r = self.s_open.get(f"{host}/markets", params={"series_ticker": series, "status": "open", "limit": 200}, timeout=(5, 15))
                except requests.RequestException as e:
                    self.p("kal", 0, int((time.monotonic() - t0) * 1000), err=type(e).__name__, host=host[8:24], series=series)
                    continue                                          # 只有网络错误才换另一个官方域名
                ms = int((time.monotonic() - t0) * 1000)
                self.note("kal", r.status_code)
                if r.status_code == 200:
                    got = (r, host, ms)
                    break
                self.p("kal", r.status_code, ms, host=host[8:24], series=series)
                if r.status_code in (401, 403, 429):
                    return                                            # 被拦 / 要认证：记录就停，不换域名、不试别的写法
                if r.status_code < 500:
                    break                                             # 404 等：这个系列没有，试下一个系列
            if not got:
                continue
            r, host, ms = got
            try:
                keys, mk = parse_kalshi(r.json(), self.clock.now())
            except ValueError:
                self.p("kal", 200, ms, err="bad_json", series=series)
                continue
            rec = {"k": "kal", "series": series, "host": host[8:24], "ms": ms, "n": len(mk), "mk": mk}
            if keys is not None and not self.kal_keys_logged:
                rec["keys"] = keys
                self.kal_keys_logged = True
            self.log.rec(rec)
            self.bump("kal")
            any_mk = any_mk or bool(mk)
        self.kal_miss = 0 if any_mk else self.kal_miss + 1
        if self.kal_miss >= 12 and "kal" not in self.halt:               # 连续一小时都没有任何近期美联储盘口：系列代码可能不对，别一直敲
            self.halt["kal"] = "nomarket"
            self.log.rec({"k": "halt", "s": "kal", "st": "nomarket"})

    def task_cal(self):
        """一次：当天经济日历（UW）。同时算出"发布时间"，给新闻的事件窗口和加密轮询用。"""
        if not self.uw_key or "uw" in self.halt:
            return
        t0 = time.monotonic()
        try:
            r = self.s_uw.get(UW_BASE + "/api/market/economic-calendar", timeout=(5, 20))
        except requests.RequestException as e:
            self.p("uw", 0, int((time.monotonic() - t0) * 1000), err=type(e).__name__, what="cal")
            return
        ms = int((time.monotonic() - t0) * 1000)
        if r.status_code != 200:
            self.p("uw", r.status_code, ms, what="cal")
            self.note("uw", r.status_code)
            return
        try:
            evs = parse_calendar(r.json(), self.clock.now().astimezone(ET).date())
        except ValueError:
            self.p("uw", 200, ms, err="bad_json", what="cal")
            return
        self.cal_ok = True
        for e in evs:
            if e["type"] != "report":
                continue
            for key, rx in EV_NAME.items():
                if rx.search(e["n"]):
                    self.events[key] = min(self.events.get(key, e["t"]), e["t"])
        self.log.rec({"k": "cal", "ev": [{"t": e["t"], "n": e["n"], "fc": e["fc"], "pv": e["pv"]} for e in evs], "keys": sorted(self.events)})

    # ---------- 主循环 ----------
    def run(self, start_at: datetime | None, end_at: datetime, mode: str):
        while start_at and self.clock.now() < start_at and not self.stop:            # 比开始时间早到就等
            self.clock.sleep(min(5.0, max(0.5, (start_at - self.clock.now()).total_seconds())))
        self.t_start = self.clock.now().timestamp()
        self.log.rec({"k": "start", "mode": mode, "end": iso(end_at), "uw": bool(self.uw_key), "py": sys.version.split()[0],
                      "run": os.environ.get("GITHUB_RUN_ID"), "ev": os.environ.get("GITHUB_EVENT_NAME")})
        self.task_cal()
        last_commit, last_print, last_cal = self.clock.now().timestamp(), 0.0, self.clock.now().timestamp()
        while not self.stop:
            now = self.clock.now()
            if now >= end_at:
                break
            ts = now.timestamp()
            live = [t for t in self.tasks if t.name not in self._halted_names()]
            if not live:
                self.log.rec({"k": "note", "msg": "所有来源都已停手，提前结束"})
                break
            for t in live:
                if t.last is None or ts - t.last >= t.every(now) - 0.5:
                    t.last = ts
                    try:
                        t.fn(now)
                    except Exception as e:  # noqa: BLE001  —— 单个来源出任何错都不能影响其它来源
                        self.log.rec({"k": "err", "s": t.name, "e": f"{type(e).__name__}: {str(e)[:100]}"})
                    now = self.clock.now()
                    ts = now.timestamp()
            if self.uw_key and not self.cal_ok and "uw" not in self.halt and ts - last_cal >= 300:
                last_cal = ts
                self.task_cal()
            if ts - last_commit >= self.commit_every:
                self.store.commit_push(f"probe: {mode} {iso(now)}")
                last_commit = ts
            if ts - last_print >= 600:
                print(f"[probe] {now.astimezone(ET):%H:%M:%S} ET  q={self.counts.get('q', 0)} uw新={self.counts.get('uw_new', 0)} fj新={self.counts.get('fj_new', 0)} kal={self.counts.get('kal', 0)} 停手={self.halt or '-'}", flush=True)
                last_print = ts
            waits = [t.last + t.every(now) - ts for t in live if t.last is not None]
            self.clock.sleep(max(0.5, min(1.0, min(waits))) if waits else 1.0)
        self.log.rec({"k": "sum", "mode": mode, "counts": self.counts, "halt": self.halt, "n": self.log.n})
        self.store.commit_push(f"probe: {mode} end {iso(self.clock.now())}")

    def _halted_names(self) -> set:
        m = {"cnbc": "q", "uw": "uw", "fj": "fj", "kal": "kal"}
        return {m[k] for k in self.halt if k in m} | (set() if self.uw_key else {"uw"})


# ============================== 时段与入口 ==============================
def plan(now: datetime, minutes: int, start_s: str = "07:30", am_end_s: str = "13:20", end_s: str = "16:10", max_hours: float = 5.83):
    """→ (等到几点开始(UTC)|None, 结束时刻(UTC)|None, 模式, 说明)。
    冒烟测试：现在开始跑 minutes 分钟，不看交易时段。正常：周一到周五 start_s 起；11:00 之前启动的是上午段（到 am_end_s），之后启动的是下午段（到 end_s）；单段最长 max_hours 小时（GitHub 单任务上限 6 小时）。"""
    if minutes > 0:
        return None, now + timedelta(minutes=minutes), "smoke", ""
    et = now.astimezone(ET)
    if et.weekday() >= 5:
        return None, None, "", "周末，不运行"

    def at(s):
        h, m = s.split(":")
        return datetime.combine(et.date(), dtime(int(h), int(m)), tzinfo=ET).astimezone(UTC)

    start = at(start_s)
    mode = "am" if et.time() < dtime(11, 0) else "pm"
    end = at(am_end_s if mode == "am" else end_s)
    begin = max(now, start)
    end = min(end, begin + timedelta(hours=max_hours))
    if now >= end:
        return None, None, "", "已过结束时间，不运行"
    return (start if now < start else None), end, mode, ""


def main() -> int:
    clock = Clock()
    now = clock.now()
    try:
        minutes = int(env("PROBE_MINUTES", "0"))
    except ValueError:
        minutes = 0
    start_at, end_at, mode, why = plan(now, minutes, env("PROBE_START", "07:30"), env("PROBE_AM_END", "13:20"), env("PROBE_END", "16:10"))
    if end_at is None:
        print(f"[probe] {why}")
        return 0
    data_dir = env("PROBE_DATA_DIR", "data")
    name = f"smoke_{now:%Y%m%d_%H%M%S}.jsonl" if mode == "smoke" else f"probe_{now.astimezone(ET):%Y-%m-%d}.jsonl"
    log = Log(os.path.join(data_dir, name), clock)
    store = Store(data_dir, env("PROBE_PUSH", "0") == "1")
    repo = env("GITHUB_REPOSITORY", "personal/spy-monitor")
    s_open = requests.Session()
    s_open.headers.update({"User-Agent": f"spy-monitor-probe/1.0 (+https://github.com/{repo}; personal, read-only research)",
                           "Accept": "application/json, application/rss+xml, application/xml;q=0.9, */*;q=0.5"})
    s_pub = requests.Session()
    s_pub.headers.update(CNBC_HEADERS)
    s_uw = requests.Session()
    key = env("UW_API_KEY")
    s_uw.headers.update({"Authorization": f"Bearer {key}", "Accept": "application/json"})
    probe = Probe(log, store, clock, key, s_pub, s_open, s_uw, fj_url=env("FJ_RSS_URL", FJ_URL), smoke=(mode == "smoke"))
    signal.signal(signal.SIGTERM, lambda *_: probe.request_stop())
    probe.run(start_at, end_at, mode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
