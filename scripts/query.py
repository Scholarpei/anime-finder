#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""anime-finder 查询脚本（仅依赖 Python 3.12 标准库）。

子命令
  run            识别、搜索与核验；--brief 返回决策摘要，--save-json 可另存完整结果
  resolve        Bangumi + AniList 解析番名 → 候选作品、全部别名、年份/集数/放送状态/关联作品
  search         用别名并行搜索 nyaa / 蜜柑计划 / Acgrip / 动漫花园 / acg.rip → 统一命中的 JSON
  seadex         按 AniList ID 查 SeaDex（seadex.moe）：发布组、best 标记、对比链接
  detail         核验单个条目：nyaa 详情页 / Acgrip 帖子（含附件列表）
  mikan-home     蜜柑首页：本季放送中的作品及其 bangumiId（搜索结果里没有作品 id）
  mikan-bangumi  蜜柑作品页：该作品全部字幕组 × 集数（id 来自 mikan-home）

输出均为 UTF-8 JSON。单个站点失败不会中断：失败记录在 "errors" 中，其余站点照常返回。
网络：先直连；失败后依次尝试系统/环境代理、--proxy 指定的代理。
"""
from __future__ import annotations

import argparse
import gzip
import http.cookiejar
import json
import re
import socket
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

VERSION = "1.2"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BGM_UA = f"anime-finder/{VERSION} (anime release lookup)"
DEFAULT_PROXY = ""
TIMEOUT = 25
SIZE_RE = re.compile(r"(\d[\d.,]*\s*(?:[KMGT]i?B))", re.I)
INFOHASH_RE = re.compile(r"btih:([A-Za-z0-9]{32,40})", re.I)
HEX40_RE = re.compile(r"\b[0-9a-fA-F]{40}\b")
BATCH_RE = re.compile(
    r"\bbatch\b|\bcomplete\b|\bfin\b|全集|合集|\b\d{1,3}\s*[-~～]\s*(?:ep?\s*)?\d{1,3}\b|\bBOX\b|全\s*\d+\s*[话話集]",
    re.I)
PAREN_GROUP_EXCLUDE = {"bd", "web", "tv", "raw", "bdrip", "bdremux", "webrip", "web-dl", "hdtv", "dvd",
                       "1080p", "720p", "2160p", "480p", "hevc", "x264", "x265", "10bit", "8bit", "av1",
                       "china", "japan", "big", "subtitle", "sub", "nc", "op", "ed", "pv", "cm", "sp"}
DATE_YMD_RE = re.compile(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})")
CJK_RE = re.compile(r"[぀-ヿ㐀-鿿]")
VERBOSE = False


def log(msg: str) -> None:
    if VERBOSE:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


# ================================================================== HTTP ====

class FetchError(Exception):
    def __init__(self, url: str, message: str, status: int | None = None, via: str | None = None):
        super().__init__(message)
        self.url, self.message, self.status, self.via = url, message, status, via

    def to_dict(self) -> dict:
        d = {"url": self.url, "error": self.message}
        if self.status:
            d["status"] = self.status
        if self.via:
            d["via"] = self.via
        return d


class HttpResult:
    def __init__(self, status: int, body: bytes, url: str, via: str, headers):
        self.status, self.body, self.url, self.via, self.headers = status, body, url, via, headers

    def text(self) -> str:
        ctype = self.headers.get("Content-Type", "") if self.headers is not None else ""
        m = re.search(r"charset=([\w-]+)", ctype, re.I)
        enc = m.group(1) if m else None
        if not enc:
            m = re.search(rb'charset=["\']?([\w-]+)', self.body[:4000], re.I)
            enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
        try:
            return self.body.decode(enc, "replace")
        except LookupError:
            return self.body.decode("utf-8", "replace")


_cache: dict[str, HttpResult] = {}
_cookie_jar = http.cookiejar.CookieJar()


def _proxy_listening(proxy_url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(proxy_url if "://" in proxy_url else "http://" + proxy_url)
        host = u.hostname
        if not host:
            return False
        port = u.port or (443 if u.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=0.8):
            return True
    except (OSError, ValueError):
        return False


def _attempt(url, data, headers, method, timeout, proxies, via):
    handlers = [urllib.request.HTTPCookieProcessor(_cookie_jar)]
    if proxies == {}:
        handlers.append(urllib.request.ProxyHandler({}))
    elif proxies:
        handlers.append(urllib.request.ProxyHandler(proxies))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read()
            if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                body = gzip.decompress(body)
            return HttpResult(resp.status, body, resp.geturl(), via, resp.headers)
    except urllib.error.HTTPError as e:
        body = b""
        try:
            body = e.read()
        except Exception:
            pass
        if body[:2] == b"\x1f\x8b":
            try:
                body = gzip.decompress(body)
            except Exception:
                pass
        mitigated = (e.headers.get("Cf-Mitigated") or "").lower() if e.headers else ""
        if e.code == 403 and (mitigated == "challenge" or b"Just a moment" in body):
            raise FetchError(url, "HTTP 403 Cloudflare challenge（需要真实浏览器）", 403, via)
        err = FetchError(url, f"HTTP {e.code}", e.code, via)
        if e.code == 429 and e.headers is not None:   # 限速：带上 Retry-After 供上层等待重试
            ra = re.sub(r"\D", "", e.headers.get("Retry-After") or "")
            err.retry_after = min(int(ra), 8) if ra else 3
        raise err
    except urllib.error.URLError as e:
        raise FetchError(url, f"URLError: {e.reason}", None, via)
    except (TimeoutError, socket.timeout):
        raise FetchError(url, "timeout", None, via)
    except OSError as e:
        raise FetchError(url, f"{type(e).__name__}: {e}", None, via)


def _routes(proxy: str, proxy_mode: str):
    """按需检查配置的代理。"""
    explicit = {"http": proxy, "https": proxy}
    if proxy_mode == "always" and proxy:
        yield explicit, "explicit-proxy"
        return
    yield {}, "direct"
    if proxy_mode == "never":
        return
    try:
        system = {k: v for k, v in urllib.request.getproxies().items() if k in ("http", "https", "all")}
    except OSError:
        system = {}
    if system:
        yield system, "system-proxy"
    if proxy and explicit != system and _proxy_listening(proxy):
        yield explicit, "explicit-proxy"


def fetch(url: str, *, data=None, headers: dict | None = None, method: str | None = None,
          timeout: int = TIMEOUT, proxy: str = DEFAULT_PROXY, proxy_mode: str = "fallback",
          cache: bool = True) -> HttpResult:
    """GET/POST；失败时按 直连 → 系统/环境代理 → --proxy 代理 的顺序重试。"""
    if cache and data is None and url in _cache:
        return _cache[url]
    hdrs = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "gzip", **(headers or {})}
    if data is not None and not isinstance(data, (bytes, bytearray)):
        data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    if method is None:
        method = "POST" if data is not None else "GET"
    last: FetchError | None = None
    for proxies, via in _routes(proxy, proxy_mode):
        try:
            for i in range(2):   # 429 限速时按 Retry-After 等一次再重试同一路线
                try:
                    r = _attempt(url, data, hdrs, method, timeout, proxies, via)
                    break
                except FetchError as e:
                    wait = getattr(e, "retry_after", None)
                    if e.status != 429 or i == 1 or wait is None:
                        raise
                    log(f"429 {via} {url}: 等 {wait}s 重试")
                    time.sleep(wait)
            log(f"OK {via} {url}")
            if cache and data is None:
                _cache[url] = r
            return r
        except FetchError as e:
            last = e
            log(f"FAIL {via} {url}: {e.message}")
            if e.status in (400, 401, 403, 404, 429):
                break
    raise last  # type: ignore[misc]


def fetch_json(url: str, payload=None, headers: dict | None = None, **kw) -> dict:
    hdrs = {"Accept": "application/json", **(headers or {})}
    r = fetch(url, data=payload, headers=hdrs, **kw)
    try:
        return json.loads(r.text())
    except json.JSONDecodeError as e:
        raise FetchError(url, f"JSON decode error: {e}; body[:200]={r.text()[:200]!r}")


def net_kw(kwargs: dict) -> dict:
    return {k: kwargs[k] for k in ("proxy", "proxy_mode") if k in kwargs}


# =============================================================== 文本工具 ====

class _TextExtractor(HTMLParser):
    BLOCK = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "dd", "dt", "table",
             "ul", "ol", "pre", "blockquote", "section", "article"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)


def html_to_text(s: str) -> str:
    p = _TextExtractor()
    p.feed(s)
    p.close()
    t = "".join(p.out)
    t = re.sub(r"[ \t\r\f\v ]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t)
    return t.strip()


def div_block(html: str, start: int) -> str:
    """从 start（某个 <div 的 '<' 位置）开始，返回配平的 </div> 之前的 HTML。"""
    depth = 0
    for m in re.finditer(r"<(/?)div\b", html[start:], re.I):
        depth += -1 if m.group(1) else 1
        if depth == 0:
            return html[start:start + m.start()]
    return html[start:start + 20000]


def norm_loose(s: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s or "")).strip().lower()


def norm_compact(s: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", s or ""), flags=re.UNICODE).lower()


def _is_cjk(s: str) -> bool:
    return CJK_RE.search(s) is not None


def _usable_alias(a: str) -> bool:
    n = norm_loose(a)
    if len(n) < 2 or re.fullmatch(r"[\d\s\-~～.]+", n) or re.search(r"https?://|www\.", n):
        return False
    if len(n) <= 3 and not _is_cjk(n):
        return False
    return True


def title_matches(title: str, aliases: list[str]) -> list[str]:
    """返回标题命中的别名（空列表 = 不命中）。"""
    tl, tc = norm_loose(title), norm_compact(title)
    hit: list[str] = []
    for a in aliases:
        al = norm_loose(a)
        if not _usable_alias(a):
            continue
        if al in tl:
            hit.append(a)
            continue
        ac = norm_compact(a)
        if len(ac) >= 2 and len(ac) <= len(tc) and ac in tc:
            hit.append(a)
    return hit


def parse_group(title: str) -> str | None:
    m = re.match(r"\s*(?:\[([^\]]{1,48})\]|【([^】]{1,48})】)", title)
    if m:
        g = (m.group(1) or m.group(2) or "").strip()
        if g and not SIZE_RE.fullmatch(g) and not re.fullmatch(r"[\dxX ]+", g):
            return g
    m = re.match(r"\s*\(([^)]{1,40})\)\s*(?=[A-Za-z぀-鿿【\[])", title)
    if m:
        g = m.group(1).strip()
        key = re.sub(r"\s+", "", g).lower()
        if g and key not in PAREN_GROUP_EXCLUDE and not re.search(r"\d", g) \
                and re.fullmatch(r"[A-Za-z][\w\-_. ]*", g):
            return g
    return None


def parse_specs(title: str) -> dict:
    d: dict = {}
    title = title.replace("_", " ")
    m = re.search(r"\b(?:\d{3,4}[x×])?(2160p|1080p|720p|480p|4K|UHD|FHD)\b", title, re.I)
    if m:
        v = m.group(1).lower()
        d["resolution"] = {"uhd": "2160p", "fhd": "1080p", "4k": "2160p"}.get(v, v)
    if re.search(r"\bHEVC\b|\bx265\b|\bH\.?265\b", title, re.I):
        d["codec"] = "HEVC"
    elif re.search(r"\bAV1\b", title, re.I):
        d["codec"] = "AV1"
    elif re.search(r"\bH\.?264\b|\bx264\b|\bAVC\b", title, re.I):
        d["codec"] = "H.264"
    if re.search(r"\b10[- ]?bits?\b|\bHi10P?\b|\bMain10\b|\bMa10p\b", title, re.I):
        d["bit_depth"] = "10bit"
    elif re.search(r"\b8[- ]?bits?\b", title, re.I):
        d["bit_depth"] = "8bit"
    if re.search(r"\bBD[- ]?Remux\b|\bBDMV\b|\bBD-ROM\b|\bBDISO\b|\bFull ?BD\b", title, re.I):
        d["source"] = "BDRemux"
    elif re.search(r"\bBDRip\b|\bBlu-?ray\b|\bBD\b(?!\w)", title, re.I):
        d["source"] = "BDRip"
    elif re.search(r"\bWEB[- ]?Rip\b|\bWEB[- ]?DL\b|\bWEB\b(?!\w)|\bWEBRip\b|\bNF\b|\bAMZN\b|\bCR\b|\bB-Global\b|\bBaha\b|\bBahaWD\b", title, re.I):
        d["source"] = "Web"
    elif re.search(r"\bHDTV\b|\bTVRip\b", title, re.I):
        d["source"] = "TV"
    elif re.search(r"\bDVD(?:Rip|-ISO)?\b", title, re.I):
        d["source"] = "DVD"
    return d


def parse_date_any(s: str | None) -> str | None:
    """尽力把各种日期字符串规范为 YYYY-MM-DD。"""
    if not s:
        return None
    s = s.strip()
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return "%04d-%02d-%02d" % tuple(int(x) for x in m.groups())
    m = DATE_YMD_RE.search(s)
    if m:
        return "%04d-%02d-%02d" % tuple(int(x) for x in m.groups())
    m = re.search(r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日", s)
    if m:
        return "%04d-%02d-%02d" % tuple(int(x) for x in m.groups())
    try:
        return parsedate_to_datetime(s).strftime("%Y-%m-%d")
    except Exception:
        return None


def date_to_epoch(d: str | None) -> float:
    if not d:
        return 0.0
    try:
        return datetime.strptime(d[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def _bytes_to_human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TiB"


def _int(s) -> int | None:
    try:
        return int(str(s).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None


def _clean(obj):
    """递归去掉 None / 空字符串 / 空容器 / False，减小输出体积。"""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()
                if v is not None and v != "" and v != [] and v != {} and v is not False}
    if isinstance(obj, list):
        return [_clean(v) for v in obj if v is not None and v != "" and v != [] and v != {} and v is not False]
    if isinstance(obj, set):
        return sorted(obj)
    return obj


LANG_PATTERNS = [
    (("简繁|简体繁体|繁體簡體|CHS\\s*[&/]\\s*CHT|CHT\\s*[&/]\\s*CHS|GB\\s*&\\s*BIG5|BIG5\\s*&\\s*GB|简繁中文"), ("zh-Hans", "zh-Hant")),
    (r"简体|简中|简日|CHS|\bSC\b|\bGB\b|简体中文", ("zh-Hans",)),
    (r"繁体|繁中|繁體|繁日|CHT|\bTC\b|BIG5|繁體中文", ("zh-Hant",)),
    (r"中日|双语|雙語|双语字幕|CHS_JP|CHT_JP|JP\s*[&/]\s*CH|CH\s*[&/]\s*JP|日文字幕|附日字|日字|JPCC|JPN|Japanese", ("ja",)),
    (r"English|\bENG\b|\bEN\b|英字|英文字幕", ("en",)),
    (r"VOSTFR|\bFR\b|French|法语", ("fr",)),
    (r"\bESP\b|spanish|西班牙", ("es",)),
    (r"arabic|\barabic\b|阿拉伯|\bAR\b", ("ar",)),
    (r"rus\b|русский|\bRUS\b|俄", ("ru",)),
    (r"\bKOR\b|韩语|韓語|韩文字幕", ("ko",)),
    (r"\bPT[-_ ]?BR\b|portugu", ("pt",)),
    (r"\bITA\b|italiano", ("it",)),
    (r"\bDEU\b|\bGER\b|deutsch", ("de",)),
]
KNOWN_LANG_GROUPS = {"SubsPlease": ("en",), "EMBER": ("en",), "ASW": ("en",), "YuiSubs": ("en",),
                     "ANi": ("zh-Hant",), "Lilith-Raws": ("zh-Hant",), "NC-Raws": ("zh-Hant",),
                     "Erai-raws": ("en", "es", "fr", "pt", "ar"), "ToonsHub": ("en", "es", "fr", "pt", "ar"),
                     "VARYE": ("en", "es", "fr", "pt", "ar"), "VARYG": ("en", "es", "fr", "pt", "ar")}


def detect_langs(title: str, group: str | None = None) -> list[str]:
    out: list[str] = []
    for pat, langs in LANG_PATTERNS:
        if re.search(pat, title, re.I):
            for x in langs:
                if x not in out:
                    out.append(x)
    if not out and group in KNOWN_LANG_GROUPS:
        out = list(KNOWN_LANG_GROUPS[group])
    if not out and re.search(r"\braw\b|\bRAW\b|无字|生肉", title):
        out = ["none"]
    return out


def make_hit(site: str, **kw) -> dict:
    """统一命中结构：补全发布组、规格、infohash、字幕语言、是否合集；去掉空值。"""
    title = kw.get("title") or ""
    if not kw.get("group"):
        kw["group"] = parse_group(title)
    specs = parse_specs(title)
    for k, v in specs.items():
        kw.setdefault(k, v)
    if kw.get("magnet"):
        m = INFOHASH_RE.search(kw["magnet"])
        if m:
            kw["infohash"] = m.group(1).lower()
    base = kw.pop("_base", "")
    if kw.get("torrent") and kw["torrent"].startswith("/"):
        kw["torrent"] = urllib.parse.urljoin(base, kw["torrent"])
    kw.pop("alias", None)
    kw.setdefault("lang", detect_langs(title, kw.get("group")))
    # "Season 2 - 01" / "S02E10" 里的季号不是集数范围，先去掉再判断合集
    kw.setdefault("batch", bool(BATCH_RE.search(re.sub(r"(?i)\bseason\s*\d{1,2}\b|\bS\d{1,2}\b", "", title))))
    d = {"site": site}
    for k, v in kw.items():
        if v is None or v == "" or v == [] or v == {} or v is False:
            continue
        d[k] = v
    return d


# =============================================================== 表格解析 ====

class _RowParser(HTMLParser):
    """收集每个 <tr> 内各 td 的文本、链接、input 属性、img alt。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[dict] = []
        self._tr = 0
        self._row: dict | None = None
        self._td: dict | None = None
        self._a: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "tr":
            self._tr += 1
            if self._tr == 1:
                self._row = {"tds": [], "cls": cls}
            return
        if self._row is None:
            return
        if tag == "td":
            self._td = {"text": [], "links": [], "inputs": [], "imgs": [], "attrs": a}
            self._row["tds"].append(self._td)
        elif tag == "a" and self._td is not None:
            self._a = {"href": a.get("href", ""), "title": a.get("title"), "cls": cls, "text": [], "attrs": a}
            self._td["links"].append(self._a)
        elif tag == "input" and self._td is not None:
            self._td["inputs"].append(a)
        elif tag == "img" and self._td is not None:
            self._td["imgs"].append(a.get("alt") or a.get("title") or "")
        elif tag == "br" and self._td is not None:
            self._td["text"].append("\n")

    def handle_endtag(self, tag):
        if tag == "tr":
            if self._tr == 1 and self._row is not None:
                self.rows.append(self._row)
            self._tr = max(0, self._tr - 1)
            if self._tr == 0:
                self._row = self._td = self._a = None
        elif tag == "td":
            self._td = self._a = None
        elif tag == "a":
            self._a = None

    def handle_data(self, data):
        if self._a is not None:
            self._a["text"].append(data)
        elif self._td is not None:
            self._td["text"].append(data)


def _rows(html: str) -> list[dict]:
    p = _RowParser()
    p.feed(html)
    p.close()
    return p.rows


def _td_texts(row: dict) -> list[str]:
    return ["".join(td["text"]).strip() for td in row["tds"]]


def _row_links(row: dict) -> list[dict]:
    return [l for td in row["tds"] for l in td["links"]]


# =============================================================== RSS 解析 ====

def parse_rss_items(xml_text: str) -> list[dict]:
    """通用 RSS 解析：带命名空间的子元素收纳到 ext（按本地名）。"""
    try:
        root = ET.fromstring(xml_text.encode("utf-8"))
    except ET.ParseError as e:
        raise FetchError("", f"RSS parse error: {e}")
    items: list[dict] = []
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        item: dict = {"ext": {}, "categories": []}
        for ch in el:
            t = ch.tag.split("}")[-1]
            namespaced = "}" in ch.tag
            if t == "title":
                item["title"] = (ch.text or "").strip()
            elif t == "link":
                item["link"] = (ch.attrib.get("href") or ch.text or "").strip()
            elif t == "enclosure":
                item["enclosure"] = ch.attrib.get("url")
                if ch.attrib.get("length"):
                    item["length"] = ch.attrib.get("length")
            elif t in ("author", "creator"):
                item["author"] = (ch.text or "").strip()
            elif t == "category":
                item["categories"].append((ch.attrib.get("text") or ch.text or "").strip())
            elif t in ("description", "summary"):
                item["description"] = ch.text or ""
            elif t in ("pubDate", "published", "updated"):
                item.setdefault("pubDate", (ch.text or "").strip())
            elif t in ("guid", "id"):
                item.setdefault("guid", (ch.text or "").strip())
            elif namespaced or len(ch):
                # 带命名空间的容器（如蜜柑的 <torrent xmlns=…><contentLength/>…</torrent>）把子元素按本地名摊平进 ext
                subs = [s for s in ch.iter() if s is not ch] if len(ch) else []
                if subs:
                    for s in subs:
                        st = s.tag.split("}")[-1]
                        if st and not item["ext"].get(st):
                            item["ext"][st] = (s.text or "").strip()
                else:
                    item["ext"][t] = (ch.text or "").strip()
            else:
                item.setdefault(t, (ch.text or "").strip())
        items.append(item)
    return items


# =================================================================== nyaa ====

NYAA = "https://nyaa.si"


def nyaa_search(alias: str, pages: int, **kw) -> tuple[list[dict], dict]:
    """第 1 页按做种数降序（活着的老合集会浮上来；默认按时间排序时几年前的条目会沉到第 3 页之后），
    其余页按默认的时间倒序（放送中的新集）。"""
    hits: list[dict] = []
    meta: dict = {"seen": 0}
    for p in range(pages):
        params = {"q": alias, "f": "0", "c": "1_0"}   # c=1_0 = 仅 Anime 大类（排除漫画生肉/音乐等）
        if p == 0:
            params.update({"s": "seeders", "o": "desc"})
        elif p > 1:
            params["p"] = str(p)
        url = NYAA + "/?" + urllib.parse.urlencode(params)
        r = fetch(url, headers={"Accept": "text/html"}, **net_kw(kw))
        html = r.text()
        rows = [row for row in _rows(html) if any(l["href"].startswith("/view/") for l in _row_links(row))]
        meta["seen"] += len(rows)
        if not rows:
            break
        for row in rows:
            h = _nyaa_row_to_hit(row)
            if h:
                hits.append(h)
        if len(rows) < 75:
            break
    if not hits and meta["seen"] == 0:
        return nyaa_rss(alias, **kw)
    return hits, meta


def _nyaa_row_to_hit(row: dict) -> dict | None:
    links = _row_links(row)
    # 评论链接 /view/<id>#comments 也带 title="N comments" 且排在标题链接前面，必须排除，否则标题会变成"2 comments"
    views = [l for l in links if re.fullmatch(r"/view/\d+", l["href"])]
    if not views:
        return None
    view = next((l for l in views if l.get("title")), views[0])
    m = re.search(r"/view/(\d+)", view["href"])
    if not m:
        return None
    tid = m.group(1)
    title = (view.get("title") or "".join(view["text"])).strip()
    tds = row["tds"]
    texts = _td_texts(row)
    seeders = leechers = downloads = size = date = None
    idx_ts = next((i for i, td in enumerate(tds) if td["attrs"].get("data-timestamp")), None)
    if idx_ts is not None:
        try:
            date = datetime.fromtimestamp(int(tds[idx_ts]["attrs"]["data-timestamp"]), tz=timezone.utc).strftime("%Y-%m-%d")
        except (ValueError, OverflowError, OSError):
            pass
        nums = [_int(t) for t in texts[idx_ts + 1:] if re.fullmatch(r"[\d,]+", t)]
        if len(nums) >= 3:
            seeders, leechers, downloads = nums[:3]
        elif len(nums) == 2:
            seeders, leechers = nums
        if idx_ts >= 1 and SIZE_RE.fullmatch(texts[idx_ts - 1] or ""):
            size = texts[idx_ts - 1]
    if size is None:
        m = next((SIZE_RE.search(t) for t in texts if SIZE_RE.search(t)), None)
        size = m.group(1) if m else None
    category = None
    for l in links:
        mm = re.search(r"[?&]c=([\d_]+)", l["href"])
        if mm:
            category = mm.group(1)
            break
    flags = []
    for f in (i.lower() for td in tds for i in td["imgs"]):
        if f in ("trusted", "remake") and f not in flags:
            flags.append(f)
    torrent = next((l["href"] for l in links if l["href"].startswith("/download/")), None)
    magnet = next((l["href"] for l in links if l["href"].startswith("magnet:")), None)
    return make_hit("nyaa", id=tid, title=title, page=f"{NYAA}/view/{tid}", url=f"{NYAA}/view/{tid}",
                    magnet=magnet, torrent=torrent, _base=NYAA, size=size, seeders=seeders, leechers=leechers,
                    downloads=downloads, date=date, category=category, flags=flags or None)


def nyaa_rss(alias: str, **kw) -> tuple[list[dict], dict]:
    url = NYAA + "/?" + urllib.parse.urlencode({"page": "rss", "q": alias, "f": "0"})
    r = fetch(url, headers={"Accept": "application/rss+xml, application/xml"}, **net_kw(kw))
    hits = []
    for it in parse_rss_items(r.text()):
        m = re.search(r"/view/(\d+)", it.get("guid") or it.get("link") or "")
        if not m:
            continue
        tid = m.group(1)
        ext = it.get("ext", {})
        link = it.get("link") or ""
        hits.append(make_hit("nyaa", id=tid, title=it.get("title", ""), page=f"{NYAA}/view/{tid}",
                             url=f"{NYAA}/view/{tid}", torrent=link if link.endswith(".torrent") else None,
                             magnet=f"magnet:?xt=urn:btih:{ext['infoHash']}" if ext.get("infoHash") else None,
                             size=ext.get("size"), seeders=_int(ext.get("seeders")),
                             leechers=_int(ext.get("leechers")), downloads=_int(ext.get("downloads")),
                             date=parse_date_any(it.get("pubDate")),
                             category=it["categories"][0] if it.get("categories") else None))
    return hits, {"seen": len(hits), "via": "rss"}


def _file_evidence(files: list[str]) -> dict:
    """扫描整个目录，避免前几行全是 CD 和扫图时漏掉随包外挂。"""
    counts, samples = {}, {}
    for line in files:
        name = re.sub(r"\s*\([\d.,]+ [KMGT]?i?B\)$", "", line, flags=re.I)
        match = re.search(r"\.(?:(chs|cht|sc|tc|zh[-_.]?(?:hans|hant|cn|tw)|jpn?|eng?)\.)?"
                          r"(mkv|mp4|m2ts|avi|ass|ssa|srt|sup|vtt)$", name, re.I)
        if match:
            kind = match.group(0).lower()
        elif re.search(r"(?:font|字体|字體).*\.(7z|zip|rar)$", name, re.I):
            kind = "fonts"
        else:
            continue
        counts[kind] = counts.get(kind, 0) + 1
        samples.setdefault(kind, name)
    return {"file_types": counts, "examples": samples}


def _subtitle_notes(description: str) -> list[str]:
    """先读完整说明再截摘要。新版是否取消旧版字幕，有时只写在末尾的重发说明里。"""
    lines = []
    for line in description.splitlines():
        if not re.search(r"字幕|官字|中字|生肉|内封|內封|外挂|外掛|subtitles?|\b(?:CHS|CHT|PGS|ASS|subs)\b", line, re.I):
            continue
        if re.search(r"没有字幕|不含字幕|无字幕|不再附|無字幕|no (?:chinese )?sub(?:title)?s?\b|without (?:chinese )?subs", line, re.I):
            lines.insert(0, line.strip())
        else:
            lines.append(line.strip())
    return [line[:500] for line in dict.fromkeys(lines)][:5]


def nyaa_detail(tid: str, **kw) -> dict:
    url = f"{NYAA}/view/{tid}"
    r = fetch(url, headers={"Accept": "text/html"}, **net_kw(kw))
    html = r.text()
    out: dict = {"site": "nyaa", "id": tid, "url": url}

    def dd(key: str) -> str | None:
        m = re.search(r"<dt>\s*" + re.escape(key) + r"\s*:?\s*</dt>\s*<dd[^>]*>(.*?)</dd>", html, re.S)
        return html_to_text(m.group(1)) if m else None

    def row(key: str) -> str | None:
        # 详情页元信息全部是 <div class="row"><div class="col-md-1">Seeders:</div><div class="col-md-5">…</div> 结构
        # （Category / Date / Submitter / Seeders / Information / Leechers / File size / Completed），没有 dl/dt
        m = re.search(r'<div class="col-md-1">\s*' + re.escape(key) + r'\s*:?\s*</div>\s*<div class="col-md-5"[^>]*>(.*?)</div>',
                      html, re.S)
        return html_to_text(m.group(1)) or None if m else None

    def field(key: str) -> str | None:
        return row(key) or dd(key)

    def num(key: str) -> int | None:
        return _int(re.sub(r"\D", "", field(key) or "") or None)

    m = re.search(r'<h3 class="panel-title">\s*<a[^>]*>(.*?)</a>', html, re.S)
    out["title"] = html_to_text(m.group(1)) if m else None
    out["category"] = field("Category")
    out["date"] = parse_date_any(field("Date")) or parse_date_any(field("Uploaded"))
    out["size"] = field("File size")
    out["seeders"] = num("Seeders")
    out["leechers"] = num("Leechers")
    out["completed"] = num("Completed") or num("Downloads")
    st = field("Submitter") or field("Uploader")
    if st:
        out["uploader"] = None if re.match(r"Anonymous|Hidden", st, re.I) else st
    m = HEX40_RE.search(field("Information") or field("Info hash") or "") or HEX40_RE.search(html)
    if m:
        out["infohash"] = m.group(0).lower()
    m = re.search(r'id="torrent-description"', html)
    if m:
        start = html.rfind("<div", 0, m.end())
        description = html_to_text(div_block(html, start))
        out["subtitle_notes"] = _subtitle_notes(description)
        out["description"] = description[:6000]
    m = re.search(r'class="torrent-file-list', html)
    if m:
        start = html.rfind("<div", 0, m.end())
        files = [ln.strip() for ln in html_to_text(div_block(html, start)).splitlines() if ln.strip()]
        out.update(_file_evidence(files))
        out["file_count"] = len(files)
        out["files"] = files[:30]
    return _clean(out)


# =================================================================== 蜜柑 ====

MIKAN = "https://mikanani.me"


def _mikan_rows_to_hits(html: str) -> list[dict]:
    hits = []
    for row in _rows(html):
        links = _row_links(row)
        wrap = next((l for l in links if "magnet-link-wrap" in l["cls"]), None)
        if not wrap:
            continue
        title = (wrap.get("title") or "".join(wrap["text"])).strip()
        inputs = [i for td in row["tds"] for i in td["inputs"]]
        magnet = next((i.get("data-magnet") for i in inputs if i.get("data-magnet")), None)
        torrent = next((l["href"] for l in links if l["href"].lower().endswith(".torrent")), None)
        sub = next((l for l in links if "subgroup-longname" in l["cls"]), None)
        bg = next((l for l in links if "/Home/Bangumi/" in l["href"]), None)
        bgid = re.search(r"/Home/Bangumi/(\d+)", bg["href"]).group(1) if bg else None
        texts = _td_texts(row)
        m = next((SIZE_RE.search(t) for t in texts if SIZE_RE.search(t)), None)
        date = next((parse_date_any(t) for t in texts if parse_date_any(t)), None)
        page = urllib.parse.urljoin(MIKAN + "/", wrap["href"])
        kw = dict(id=page.rstrip("/").split("/")[-1], title=title, page=page, url=page, magnet=magnet,
                  torrent=torrent, _base=MIKAN, size=m.group(1) if m else None, date=date, bangumi_id=bgid,
                  group="".join(sub["text"]).strip() if sub else None)
        if sub:
            kw["subgroup_id"] = (sub.get("attrs") or {}).get("data-subgroupid")
        hits.append(make_hit("mikan", **kw))
    return hits


def mikan_search(alias: str, pages: int, **kw) -> tuple[list[dict], dict]:
    """蜜柑优先走 RSS Search（XML 接口，1 秒多、单别名 100 条、无需解析 HTML）；RSS 失败或为空才退回 HTML 搜索。"""
    try:
        hits, meta = mikan_rss_search(alias, **kw)
        if hits:
            return hits, meta
    except FetchError as e:
        html_hits, html_meta = [], {"seen": 0}
        html_meta["rss_error"] = e.to_dict()
        return _mikan_html_search(alias, pages, kw, html_meta)
    return _mikan_html_search(alias, pages, kw, {"seen": 0, "rss_empty": True})


def _mikan_html_search(alias: str, pages: int, kw: dict, meta: dict) -> tuple[list[dict], dict]:
    hits: list[dict] = []
    for p in range(1, pages + 1):
        params = {"searchstr": alias}
        if p > 1:
            params["page"] = str(p)
        url = MIKAN + "/Home/Search?" + urllib.parse.urlencode(params)
        r = fetch(url, headers={"Accept": "text/html"}, **net_kw(kw))
        rows = _mikan_rows_to_hits(r.text())
        meta["seen"] += len(rows)
        if not rows:
            break
        hits.extend(rows)
        if len(rows) < 50:
            break
    meta["via"] = "html"
    return hits, meta


def mikan_rss_search(alias: str, **kw) -> tuple[list[dict], dict]:
    url = MIKAN + "/RSS/Search?" + urllib.parse.urlencode({"searchstr": alias})
    r = fetch(url, headers={"Accept": "application/rss+xml"}, **net_kw(kw))
    hits = []
    for it in parse_rss_items(r.text()):
        page = it.get("link") or ""
        ext = it.get("ext", {})
        ih = re.search(r"/([0-9a-f]{40})\.torrent", (it.get("enclosure") or "") + "") or re.search(r"/Home/Episode/([0-9a-f]{40})", page)
        length = ext.get("contentLength") or it.get("length")
        hits.append(make_hit("mikan", id=page.rstrip("/").split("/")[-1] or None, title=it.get("title", ""),
                             page=page, url=page, torrent=it.get("enclosure"),
                             magnet=f"magnet:?xt=urn:btih:{ih.group(1)}" if ih else None,
                             date=parse_date_any(it.get("pubDate") or ext.get("pubDate")),
                             size=_bytes_to_human(float(length)) if length and str(length).isdigit() else None))
    return hits, {"seen": len(hits), "via": "rss"}


def mikan_home(aliases: list[str] | None = None, **kw) -> dict:
    """蜜柑首页：本季放送中的作品卡片。作品 id（bangumiId）只出现在这里——搜索结果行和单集页都没有。
    给了 aliases 时只返回标题能匹配的作品；一个都没匹配上则返回全部，交给调用方人工判断。"""
    r = fetch(f"{MIKAN}/Home", headers={"Accept": "text/html"}, **net_kw(kw))
    html = r.text()
    items: list[dict] = []
    seen_ids: set[str] = set()
    for m in re.finditer(r"<a\b([^>]*?)>\s*(.*?)</a>", html, re.S):
        attrs, inner = m.group(1), m.group(2)
        if "an-text" not in attrs or "/Home/Bangumi/" not in attrs:
            continue
        bid = re.search(r"/Home/Bangumi/(\d+)", attrs)
        if not bid or bid.group(1) in seen_ids:
            continue
        seen_ids.add(bid.group(1))
        t = re.search(r'title="([^"]*)"', attrs)
        date = None
        i = html.rfind('date-text">', 0, m.start())
        if i >= 0 and m.start() - i < 400:
            date = html_to_text(html[i + 11:html.find("<", i + 11)]).strip() or None
        items.append(_clean({"id": bid.group(1), "title": html_to_text(t.group(1) if t else inner).strip(),
                             "date": date, "page": f"{MIKAN}/Home/Bangumi/{bid.group(1)}",
                             "rss": f"{MIKAN}/RSS/Bangumi?bangumiId={bid.group(1)}"}))
    note = None
    if aliases:
        for it in items:
            it["matched"] = title_matches(it["title"], aliases)
        picked = [it for it in items if it["matched"]]
        if picked:
            items = picked
        else:
            note = "别名未直接命中任何本季作品，下面是本季全部作品，请人工判断"
    return _clean({"total": len(seen_ids), "note": note, "items": items, "errors": []})


def mikan_bangumi(bangumi_id: str, group: str | None, pages: int, **kw) -> dict:
    """蜜柑作品页 /Home/Bangumi/<id>：该作品全部字幕组的全部发布（分页 ?page=N）。
    id 只能是数字；放送中作品的 id 用 mikan_home 取，已完结作品没有作品页入口，直接用 search 的命中。"""
    if not re.fullmatch(r"\d+", bangumi_id or ""):
        raise FetchError(url=f"{MIKAN}/Home/Bangumi/{bangumi_id}",
                         message="bangumiId 必须是数字：蜜柑搜索结果里没有作品 id，放送中的作品请先用 mikan-home 查 id")
    hits: list[dict] = []
    title = None
    seen = 0
    seen_ids: set = set()
    html = ""
    for p in range(1, pages + 1):
        url = f"{MIKAN}/Home/Bangumi/{bangumi_id}" + (f"?page={p}" if p > 1 else "")
        r = fetch(url, headers={"Accept": "text/html"}, **net_kw(kw))
        html = r.text()
        if title is None:
            m = re.search(r"<title>(.*?)</title>", html, re.S)
            title = html_to_text(m.group(1)).split(" - ", 1)[-1].strip() if m else None
        rows = _mikan_rows_to_hits(html)
        # 作品页对 ?page=N 不一定响应，第二页可能原样返回第一页：按单集 id 去重，没有新行就停
        new_rows = [h for h in rows if h.get("id") not in seen_ids]
        seen_ids.update(h.get("id") for h in new_rows)
        seen += len(rows)
        hits.extend(new_rows)
        if not new_rows or len(rows) < 25:
            break
    if group:
        hits = [h for h in hits if group.lower() in (h.get("group") or "").lower()]
    by_group: dict = {}
    for h in hits:
        g = h.get("group") or "(未知组)"
        e = by_group.setdefault(g, {"count": 0, "subgroup_id": h.get("subgroup_id"), "episodes": set(),
                                    "latest": None, "latest_date": None})
        e["count"] += 1
        if h.get("id"):
            e["episodes"].add(h["id"])
        if h.get("date", "") >= (e["latest_date"] or ""):
            e["latest_date"], e["latest"] = h.get("date"), h.get("title")
    for e in by_group.values():
        e["episodes"] = len(e["episodes"])
    # 页面侧栏列出本作品各字幕组的 subgroupid（RSS 按组订阅要用）
    subs: dict[str, str] = {}
    if html:
        for m in re.finditer(r'<a[^>]*class="subgroup-longname"[^>]*data-subgroupid="(\d+)"[^>]*>(.*?)</a>', html, re.S):
            name = html_to_text(m.group(2)).strip()
            if name:
                subs[name] = m.group(1)
    for g, e in by_group.items():
        name = next((n for n in subs if n == g), None) or next((n for n in subs if n in g), None)
        if name:
            e["subgroup_id"] = subs[name]
            e["rss"] = f"{MIKAN}/RSS/Bangumi?bangumiId={bangumi_id}&subgroupid={subs[name]}"
    hits.sort(key=lambda h: (h.get("group") or "", -date_to_epoch(h.get("date"))))
    ratings = load_ratings()
    return _clean({"bangumi_id": bangumi_id, "title": title, "page": f"{MIKAN}/Home/Bangumi/{bangumi_id}",
                   "group_filter": group,
                   "rss": f"{MIKAN}/RSS/Bangumi?bangumiId={bangumi_id}",
                   "seen": seen, "by_group": by_group, "hits": [compact_hit(h, ratings) for h in hits[:80]]})


# ================================================================= Acgrip ====

ACGRIP = "https://bbs.acgrip.com"


class _AcgripSearchParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.threads: list[dict] = []
        self._li: dict | None = None
        self._in_h3 = 0
        self._a: dict | None = None
        self._p: list[str] | None = None
        self._pcls = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "li" and "pbw" in cls.split():
            self._li = {"id": re.sub(r"\D", "", a.get("id") or "") or None, "href": "", "title": "", "meta": ""}
            return
        if self._li is None:
            return
        if tag == "h3":
            self._in_h3 += 1
        elif tag == "a" and self._in_h3 and self._a is None:
            self._a = {"href": a.get("href", ""), "text": []}
        elif tag == "a":
            board = re.search(r"(?:forum-|[?&]fid=)(\d+)", a.get("href") or "")
            if board:
                self._li["board"] = board.group(1)
        elif tag == "p":
            self._p = []
            self._pcls = cls

    def handle_endtag(self, tag):
        if self._li is None:
            return
        if tag == "h3":
            self._in_h3 = max(0, self._in_h3 - 1)
        elif tag == "a" and self._a is not None:
            self._li["href"] = self._a["href"]
            self._li["title"] = "".join(self._a["text"]).strip()
            self._a = None
        elif tag == "p" and self._p is not None:
            if "xg1" in self._pcls:
                self._li["meta"] = "".join(self._p).strip()
            self._p = None
        elif tag == "li":
            if self._li.get("title"):
                self.threads.append(self._li)
            self._li = None

    def handle_data(self, data):
        if self._a is not None:
            self._a["text"].append(data)
        elif self._p is not None:
            self._p.append(data)


def acgrip_search(alias: str, pages: int, **kw) -> tuple[list[dict], dict]:
    params = {"mod": "forum", "srchtxt": alias, "searchsubmit": "yes"}
    url = ACGRIP + "/search.php?" + urllib.parse.urlencode(params)
    r = fetch(url, headers={"Accept": "text/html", "Referer": ACGRIP + "/"}, **net_kw(kw))
    html = r.text()
    p = _AcgripSearchParser()
    p.feed(html)
    threads = list(p.threads)
    total = None
    m = re.search(r"找到.{0,300}?相关内容.{0,60}?(\d[\d,]*)\s*个", html, re.S)
    if m:
        total = _int(m.group(1))
    final = r.url
    for pg in range(2, pages + 1):
        if not re.search(r"searchid=\d+", final) or (total is not None and len(threads) >= total):
            break
        sep = "&" if "?" in final else "?"
        r2 = fetch(final + sep + "page=" + str(pg), headers={"Accept": "text/html", "Referer": url}, **net_kw(kw))
        p2 = _AcgripSearchParser()
        p2.feed(r2.text())
        new = [t for t in p2.threads if t["id"] not in {x["id"] for x in threads}]
        if not new:
            break
        threads.extend(new)
    hits = []
    for t in threads:
        if t.get("board") and t["board"] not in ("37", "46"):
            continue
        match = re.search(r"(?:tid=|thread-)(\d+)", t["href"])
        tid = t["id"] or (match.group(1) if match else None)
        if not tid:
            continue
        href = f"{ACGRIP}/forum.php?mod=viewthread&tid={tid}"
        hits.append(make_hit("acgrip", id=tid, title=t["title"], page=href, url=href, board=t.get("board"),
                             thread_meta=t.get("meta") or None, date=parse_date_any(t.get("meta")),
                             group=parse_group(t["title"])))
    notice = _acgrip_notice(html)
    if notice and not hits and not re.search(r"没有找到|没有搜索到|未找到", notice):
        raise FetchError(url, notice)
    return hits, {"seen": total or len(threads), "total": total, "notice": notice}


def _acgrip_notice(html: str) -> str | None:
    m = re.search(r'class="(?:alert_error|alert_info|alert_warn)"[^>]*>(.*?)</div>', html, re.S)
    if m:
        return html_to_text(m.group(1))[:200] or None
    return None


class _AcgripThreadParser(HTMLParser):
    """解析单独一层的正文、外链和附件，避免把回复里的修正版归到楼主名下。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.message: list[str] = []
        self.attachments: list[dict] = []
        self.links: list[str] = []
        self._in_t_f = 0
        self._dl: dict | None = None
        self._a: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "td" and "t_f" in cls.split() and self._in_t_f == 0 and not "".join(self.message).strip():
            self._in_t_f = 1
            return
        if self._dl is not None:
            if tag == "a" and self._a is None:
                self._a = {"href": a.get("href") or "", "text": []}
            return
        if tag == "dl" and "tattl" in cls.split():
            self._dl = {"name": None, "href": None, "texts": []}
        elif self._in_t_f:
            if tag == "td":
                self._in_t_f += 1
            elif tag == "a":
                url = a.get("href") or ""
                if url.startswith(("https://", "http://")) and url not in self.links:
                    self.links.append(url)
            elif tag in ("br", "p", "div", "li", "tr"):
                self.message.append("\n")

    def handle_endtag(self, tag):
        if tag == "a" and self._a is not None:
            if self._dl is not None:
                txt = "".join(self._a["text"]).strip()
                if "mod=attachment" in self._a["href"] and self._dl["name"] is None:
                    self._dl["name"], self._dl["href"] = txt, self._a["href"]
                elif txt:
                    self._dl["texts"].append(txt)
            self._a = None
            return
        if tag == "dl" and self._dl is not None:
            self.attachments.append(self._dl)
            self._dl = None
            return
        if tag == "td" and self._in_t_f:
            self._in_t_f -= 1

    def handle_data(self, data):
        if self._dl is not None:
            if self._a is not None:
                self._a["text"].append(data)
            else:
                self._dl["texts"].append(data)
        elif self._in_t_f:
            self.message.append(data)


def _acgrip_post(pid: str, html: str, page: int) -> dict:
    p = _AcgripThreadParser()
    p.feed(html)
    msg = re.sub(r"\n\s*\n+", "\n", "".join(p.message).replace("\r", "")).strip()
    comments = [html_to_text(m.group(1)) for m in re.finditer(r'<div class="psti">(.*?)</div>', html, re.S)]
    out = {"pid": pid, "page": page, "message": msg, "comments": comments}
    atts = []
    for d in p.attachments:
        text = re.sub(r"\s+", " ", " ".join(t.strip() for t in d["texts"] if t.strip()))
        sm = SIZE_RE.search(text)
        dm = re.search(r"下载次数[:：]?\s*(\d+)", text)
        nm = re.search(r"(售价[^\]]{0,40}|回复可见|需要登录[^\]]{0,40}|登录后[^\]]{0,40}|权限[^\]]{0,30}|购买[^\]]{0,30})", text)
        atts.append({"name": d["name"], "url": urllib.parse.urljoin(ACGRIP + "/", d["href"]) if d["href"] else None,
                     "size": sm.group(1) if sm else None, "downloads": _int(dm.group(1)) if dm else None,
                     "note": nm.group(1).strip() if nm else None})
    # 正文里以内联文本出现的附件（"xxx.7z (494 KB, 下载次数: 123)"）不在 dl.tattl 结构里，按文本补录
    for m in re.finditer(r"([^\n|]{1,180}?\.(?:7z|zip|rar|ass|srt|sup|mkv|ttf|ttc))\s*\(\s*([\d.]+\s*[KMGT]?i?B)\s*,\s*下载次数[:：]?\s*(\d+)\s*\)", msg, re.I):
        name = m.group(1).strip()
        if not any(a["name"] == name for a in atts):
            atts.append({"name": name, "url": None, "size": m.group(2), "downloads": _int(m.group(3)), "note": "正文附件"})
    out["attachments"] = [dict(a, name=unescape(a["name"]), pid=pid, page=page) for a in atts if a["name"]]
    out["links"] = [link for link in p.links if "mod=attachment" not in link]
    m = re.search(r"(您需要登录后才可以(?!回帖|回复|发表|评分)|回复可见|本帖隐藏的内容|"
                  r"游客，如果您要查看|阅读权限不足|只限作者可见|您无权查看|登录后下载)[^\n<]{0,60}", html)
    if m:
        out["access_note"] = html_to_text(m.group(0))[:120]
    return _clean(out)


def acgrip_thread(tid: str, *, all_pages: bool = False, **kw) -> dict:
    """日常只看第一页，按需沿公开分页读完。同一回复在推荐区和后续页只计一次。"""
    url = f"{ACGRIP}/forum.php?mod=viewthread&tid={tid}"
    if not re.fullmatch(r"\d+", tid):
        raise FetchError(url, "Acgrip 帖子 id 必须是数字")
    posts = {}
    notes, errors = [], []
    title = None
    total, read = 1, 0
    while read < total:
        page = read + 1
        page_url = url if page == 1 else f"{url}&page={page}"
        try:
            r = fetch(page_url, headers={"Accept": "text/html", "Referer": ACGRIP + "/"}, **net_kw(kw))
            html = r.text()
            blocks = re.split(r'<div\b[^>]*\bid="post_(\d+)"[^>]*>', html)
            if len(blocks) == 1:
                raise FetchError(page_url, _acgrip_notice(html) or "页面没有可读楼层，请检查访问条件或页面结构")
        except FetchError as e:
            if not read:
                raise
            errors.append(e.to_dict())
            break
        if page == 1:
            m = re.search(r'<span id="thread_subject"[^>]*>(.*?)</span>', blocks[0], re.S)
            if not m:
                m = re.search(r"<title>(.*?)</title>", blocks[0], re.S)
            title = html_to_text(m.group(1)) if m else None
            count = re.search(r'title="共\s*(\d+)\s*页"', html)
            if count:
                total = int(count.group(1))
        before = len(posts)
        for pid, block in zip(blocks[1::2], blocks[2::2]):
            if pid in posts:
                continue
            post = _acgrip_post(pid, block.split('id="postlistreply"', 1)[0], page)
            if post.get("access_note"):
                notes.append(post["access_note"])
            posts[pid] = post
        if len(posts) == before:
            errors.append({"url": page_url, "error": "分页重复，已停止"})
            break
        read = page
        if not all_pages:
            break
    first, *replies = posts.values()
    return _clean({
        "site": "acgrip", "id": tid, "url": url, "title": title, **first,
        "attachments": [a for post in posts.values() for a in post.get("attachments", [])],
        "access_note": " / ".join(dict.fromkeys(notes)), "replies": replies,
        "pages_read": read, "pages_total": total, "reply_count": len(replies),
        "comment_count": sum(len(p.get("comments", [])) for p in posts.values()), "errors": errors,
    })


# ================================================= 兜底：动漫花园 / acg.rip ====

DMHY = "https://share.dmhy.org"


def dmhy_search(alias: str, pages: int = 1, **kw) -> tuple[list[dict], dict]:
    url = DMHY + "/topics/rss/rss.xml?" + urllib.parse.urlencode({"keyword": alias})
    r = fetch(url, headers={"Accept": "application/rss+xml"}, **net_kw(kw))
    hits = []
    for it in parse_rss_items(r.text()):
        page = it.get("link") or ""
        magnet = it.get("enclosure") or ""
        desc = html_to_text(it.get("description") or "")
        sm = SIZE_RE.search(desc)
        hm = re.search(r"热度[:：]?\s*(\d+)", desc)
        mid = re.search(r"/topics/view/(\d+)", page)
        hits.append(make_hit("dmhy", id=mid.group(1) if mid else None, title=it.get("title", ""), page=page, url=page,
                             magnet=magnet if magnet.startswith("magnet:") else None, size=sm.group(1) if sm else None,
                             seeders=_int(hm.group(1)) if hm else None, date=parse_date_any(it.get("pubDate")),
                             group=it.get("author")))
    return hits, {"seen": len(hits)}


ACG_RIP = "https://acg.rip"


def acg_rip_search(alias: str, pages: int = 1, **kw) -> tuple[list[dict], dict]:
    url = ACG_RIP + "/.xml?" + urllib.parse.urlencode({"term": alias})
    r = fetch(url, headers={"Accept": "application/xml"}, **net_kw(kw))
    hits = []
    for it in parse_rss_items(r.text()):
        page = it.get("link") or ""
        ext = it.get("ext", {})
        enc = it.get("enclosure") or ""
        ih = ext.get("infoHash") or (INFOHASH_RE.search(enc).group(1) if INFOHASH_RE.search(enc) else None)
        tm = re.search(r"[?&/](?:tid|id|t)/?=(\d+)|/t/(\d+)", page)
        length = _int(ext.get("contentLength") or it.get("length"))
        hits.append(make_hit("acg_rip", id=(tm.group(1) or tm.group(2)) if tm else None, title=it.get("title", ""),
                             page=page, url=page, magnet=f"magnet:?xt=urn:btih:{ih}" if ih else None,
                             torrent=enc if enc.endswith(".torrent") else None,
                             size=_bytes_to_human(length) if length else None,
                             seeders=_int(ext.get("seeder") or ext.get("seeders") or ext.get("downloaders")),
                             date=parse_date_any(it.get("pubDate")),
                             category=it["categories"][0] if it.get("categories") else None))
    return hits, {"seen": len(hits)}


# ========================================================= Bangumi / AniList ====

BGM = "https://api.bgm.tv"
BGM_H = {"User-Agent": BGM_UA, "Accept": "application/json", "Content-Type": "application/json"}


def _infobox_aliases(infobox) -> list[str]:
    out: list[str] = []
    if not isinstance(infobox, list):
        return out
    for kv in infobox:
        if not isinstance(kv, dict) or kv.get("key") not in ("别名", "中文名", "英文名", "罗马音", "日文名", "简体中文名", "繁體中文名"):
            continue
        v = kv.get("value")
        for x in (v if isinstance(v, list) else [v]):
            if isinstance(x, dict):
                x = x.get("v") or x.get("k") or ""
            x = str(x).strip()
            if x and x not in out:
                out.append(x)
    return out


BGM_REL_KEEP = {"前传", "续集", "总集篇", "番外篇", "衍生", "外传", "前日谭", "后日谈", "番外", "同人", "平行世界",
                "同一世界观", "系列", "主线", "支线", "续作", "前作", "姊妹篇", "_alternative", "alternative"}
AN_REL_KEEP = {"SEQUEL", "PREQUEL", "SUMMARY", "SIDE_STORY", "SPIN_OFF", "ALTERNATIVE", "SAME_SETTING", "OTHER",
               "CHARACTER", "CONTAINS", "PARENT"}


def bangumi_search(keyword: str, limit: int, **kw) -> tuple[list[dict], int | None]:
    r = fetch_json(f"{BGM}/v0/search/subjects?limit={limit}", payload={"keyword": keyword, "filter": {"type": [2]}},
                   headers=BGM_H, **kw)
    return r.get("data") or [], r.get("total")


def bangumi_subject(sid: int, **kw) -> dict:
    return fetch_json(f"{BGM}/v0/subjects/{sid}", headers=BGM_H, **kw)


def bangumi_relations(sid: int, **kw) -> list[dict]:
    return fetch_json(f"{BGM}/v0/subjects/{sid}/subjects", headers=BGM_H, **kw)


ANILIST = "https://graphql.anilist.co"
ANILIST_Q = """
query ($search: String, $n: Int) { Page(page: 1, perPage: $n) { media(search: $search, type: ANIME) {
  id idMal format status season seasonYear episodes
  title { romaji english native }
  synonyms startDate { year month day }
  nextAiringEpisode { episode airingAt }
  relations { edges { relationType node { id format seasonYear status episodes title { romaji english native } } } }
} } }"""


def anilist_search(search: str, n: int = 8, **kw) -> list[dict]:
    r = fetch_json(ANILIST, payload={"query": ANILIST_Q, "variables": {"search": search, "n": n}},
                   headers={"Accept": "application/json", "Content-Type": "application/json"}, **kw)
    if r.get("errors"):
        e0 = r["errors"][0]
        raise FetchError(ANILIST, f"AniList GraphQL error: {e0.get('message') if isinstance(e0, dict) else e0}")
    return ((r.get("data") or {}).get("Page") or {}).get("media") or []


def _bgm_platform_fmt(platform: str | None, eps) -> str | None:
    p = (platform or "").upper()
    if "MOVIE" in p or "剧场" in p:
        return "MOVIE"
    if "OVA" in p or "OAD" in p:
        return "OVA"
    if "WEB" in p:
        return "ONA"
    if p.startswith("TV"):
        return "TV"
    if eps == 1:
        return "MOVIE"
    return platform or None


def _anilist_relations(an: dict | None) -> list[dict]:
    out = []
    for e in ((an or {}).get("relations") or {}).get("edges") or []:
        if (e.get("relationType") or "").upper() not in AN_REL_KEEP:
            continue
        n = e.get("node") or {}
        if (n.get("format") or "").upper() in ("MANGA", "NOVEL", "ONE_SHOT", "LIGHT_NOVEL", "MUSIC"):
            continue
        t = n.get("title") or {}
        out.append({"via": "anilist", "relation": e.get("relationType"), "title": t.get("english") or t.get("romaji"),
                    "jp": t.get("native"), "year": n.get("seasonYear"), "format": n.get("format"),
                    "status": n.get("status"), "anilist_id": n.get("id")})
    return out


def resolve_title(title: str, fmt: str | None, year: int | None, limit: int, **kw) -> dict:
    errors: list[dict] = []
    bgm_items: list[dict] = []
    an_items: list[dict] = []
    with ThreadPoolExecutor(max_workers=2) as ex:
        bgm = ex.submit(bangumi_search, title, limit, **kw)
        anilist = ex.submit(anilist_search, title, 8, **kw)
        try:
            bgm_items, _ = bgm.result()
        except FetchError as e:
            errors.append({"source": "bgm", **e.to_dict()})
        try:
            an_items = anilist.result()
        except FetchError as e:
            errors.append({"source": "anilist", **e.to_dict()})
    q_compact, q_loose = norm_compact(title), norm_loose(title)
    used_an: set = set()
    candidates: list[dict] = []
    extra_budget = [4]   # 额外 AniList 搜索次数上限（避免触发 30 次/分钟限速）
    searched = {norm_loose(title)}

    def match_of(aliases: list[str]) -> str:
        if any(norm_compact(a) == q_compact for a in aliases):
            return "exact"
        if any(len(norm_loose(a)) >= 2 and (q_loose in norm_loose(a) or norm_loose(a) in q_loose) for a in aliases):
            return "partial"
        return "other"

    def find_anilist(jp: str, cn: str, latin: list[str] | None = None):
        # AniList 的搜索对日文 / 中文名经常搜不到，所以再用 Bangumi infobox 里的英文 / 罗马字别名补搜
        extra_keys = [x for x in (jp, cn) if x] + [x for x in (latin or []) if x]
        for cand in an_items:
            if cand.get("id") in used_an:
                continue
            nt = norm_compact((cand.get("title") or {}).get("native") or "")
            if nt and nt in (norm_compact(jp), norm_compact(cn)):
                return cand
        for extra in extra_keys:
            if not extra or norm_loose(extra) in searched or extra_budget[0] <= 0:
                continue
            searched.add(norm_loose(extra))
            extra_budget[0] -= 1
            try:
                for cand in anilist_search(extra, 5, **kw):
                    if cand.get("id") in used_an:
                        continue
                    t = cand.get("title") or {}
                    if norm_compact(t.get("native") or "") == norm_compact(extra) or \
                            norm_compact(t.get("english") or "") == norm_compact(extra):
                        return cand
            except FetchError as e:
                errors.append({"source": "anilist", **e.to_dict()})
                return None
        return None

    # Bangumi 的详情与关联只依赖作品 ID，可与 AniList 补查同时进行。
    matched = []
    with ThreadPoolExecutor(max_workers=5) as ex:
        details = {b["id"]: ex.submit(_safe, bangumi_subject, b["id"], **kw)
                   for b in bgm_items[:5] if b.get("id")}
        related = {b["id"]: ex.submit(_safe, bangumi_relations, b["id"], **kw)
                   for b in bgm_items[:2] if b.get("id")}
        for b in bgm_items:
            cn, jp = (b.get("name_cn") or "").strip(), (b.get("name") or "").strip()
            an = find_anilist(jp, cn, [a for a in _infobox_aliases(b.get("infobox")) if not _is_cjk(a)][:3])
            if an:
                used_an.add(an["id"])
            matched.append(an)
    for b, an in zip(bgm_items, matched):
        cn, jp = (b.get("name_cn") or "").strip(), (b.get("name") or "").strip()
        sid = b.get("id")
        detail = details[sid].result() if sid in details else {}
        rels = related[sid].result() if sid in related else None
        rel_checked = isinstance(rels, list)
        relations = _bgm_relations(rels) if rel_checked else []
        date = parse_date_any(b.get("date") or (detail or {}).get("date"))
        aliases = [x for x in (cn, jp) if x]
        for x in _infobox_aliases(b.get("infobox")) + _infobox_aliases((detail or {}).get("infobox")):
            if x not in aliases:
                aliases.append(x)
        at = (an or {}).get("title") or {}
        for x in [at.get("english"), at.get("romaji")] + list((an or {}).get("synonyms") or []):
            if x and x not in aliases:
                aliases.append(x)
        candidates.append({
            "match": match_of(aliases),
            "title": {"cn": cn or None, "jp": jp or None, "english": at.get("english"), "romaji": at.get("romaji")},
            "aliases": aliases,
            "year": _int(date[:4]) if date else (an or {}).get("seasonYear"),
            "date": date,
            "season": (an or {}).get("season"),
            "episodes": b.get("eps") if b.get("eps") is not None else (an or {}).get("episodes"),
            "format": (an or {}).get("format") or _bgm_platform_fmt(b.get("platform"), b.get("eps")),
            "status": (an or {}).get("status"),
            "next_airing": (an or {}).get("nextAiringEpisode"),
            "bgm_id": sid, "anilist_id": an["id"] if an else None, "mal_id": (an or {}).get("idMal"),
            "tags": [t.get("name") for t in (b.get("tags") or [])[:6] if isinstance(t, dict)],
            "relations": relations + _anilist_relations(an), "rel_checked": rel_checked,
        })
    for an in an_items:
        if an.get("id") in used_an:
            continue
        at = an.get("title") or {}
        aliases = [x for x in (at.get("native"), at.get("english"), at.get("romaji")) if x]
        for s in an.get("synonyms") or []:
            if s and s not in aliases:
                aliases.append(s)
        candidates.append({
            "match": match_of(aliases),
            "title": {"cn": None, "jp": at.get("native"), "english": at.get("english"), "romaji": at.get("romaji")},
            "aliases": aliases, "year": an.get("seasonYear"), "date": None, "season": an.get("season"),
            "episodes": an.get("episodes"), "format": an.get("format"), "status": an.get("status"),
            "next_airing": an.get("nextAiringEpisode"), "bgm_id": None, "anilist_id": an.get("id"),
            "mal_id": an.get("idMal"), "tags": [], "relations": _anilist_relations(an)})
    type_note = None
    if fmt:
        # 站方常把网络播出的季度番归为 ONA，所以 TV 含 ONA；指定类型里没有对得上的作品时不按类型过滤
        want = fmt.upper()
        keys = {"TV": ("TV", "ONA"), "MOVIE": ("MOVIE",), "OVA": ("OVA", "SPECIAL", "ONA")}.get(want, (want,))
        typed = [c for c in candidates if any((c["format"] or "").upper().startswith(k) for k in keys)]
        if any(c["match"] != "other" for c in typed):
            candidates = typed
        else:
            type_note = f"ignored: no {want}-format candidate matches the title, candidates of every format are listed"
    if year:
        filtered = [c for c in candidates if c.get("year") == year]
        if filtered and any(c["match"] != "other" for c in filtered):
            candidates = filtered
        else:
            for c in candidates:
                if c["match"] == "exact":
                    c["match"] = "partial"
    candidates.sort(key=lambda c: ({"exact": 0, "partial": 1}.get(c["match"], 2), -(c.get("year") or 0)))
    for c in candidates:
        seen = set()
        c["aliases"] = [a for a in c["aliases"] if _usable_alias(a) and not (norm_compact(a) in seen or seen.add(norm_compact(a)))][:14]
        c["aliases_latin"] = [a for a in c["aliases"] if not _is_cjk(a)]
        c["aliases_cjk"] = [a for a in c["aliases"] if _is_cjk(a)]
    return _clean({"query": title, "candidates": candidates, "type_filter": type_note, "errors": errors})


# ================================================================== SeaDex ====

SEADEX = "https://seadex.moe"


def seadex_lookup(anilist_id: str, **kw) -> dict:
    params = {"filter": f"alID={anilist_id}", "expand": "trs,best", "perPage": 20}
    r = fetch_json(SEADEX + "/api/collections/entries/records?" + urllib.parse.urlencode(params),
                   headers={"Accept": "application/json"}, **kw)
    entries = []
    for it in r.get("items") or []:
        exp = it.get("expand") or {}
        trs = exp.get("trs") if isinstance(exp.get("trs"), list) else (it.get("trs") if isinstance(it.get("trs"), list) else [])
        trs = [t for t in trs if isinstance(t, dict)]
        best_raw = exp.get("best") if exp.get("best") is not None else it.get("best")
        if isinstance(best_raw, list):
            best_ids = {x.get("id") if isinstance(x, dict) else x for x in best_raw}
        elif isinstance(best_raw, dict):
            best_ids = set(best_raw.keys()) | {x.get("id") for x in best_raw.values() if isinstance(x, dict)}
        else:
            best_ids = set()
        releases = []
        for t in trs:
            files = [f for f in (t.get("files") or []) if isinstance(f, dict)]
            total = sum(_int(f.get("length")) or 0 for f in files)
            ih = t.get("infoHash") or ""
            ok = bool(HEX40_RE.fullmatch(ih))
            releases.append({
                "id": t.get("id"), "group": t.get("releaseGroup"),
                "best": bool(t.get("isBest") or t.get("id") in best_ids),
                "tracker": t.get("tracker"), "url": t.get("url"),
                "magnet": f"magnet:?xt=urn:btih:{ih.lower()}" if ok else None,
                "infohash": ih.lower() if ok else None,
                "files": len(files) or None, "size": _bytes_to_human(total) if total else None,
                "tags": [str(x) for x in (t.get("tags") or [])] or None,
                "updated": str(t.get("updated") or t.get("edited") or "")[:10] or None,
                "file_names": [f.get("name") for f in files[:6]] or None,
            })
        comp = [u for u in re.split(r"[,\s]+", it.get("comparison") or "") if u.startswith("http")]
        entries.append({"id": it.get("id"), "alID": it.get("alID"), "incomplete": it.get("incomplete"),
                        "notes": (it.get("notes") or "")[:1500] or None, "comparison": comp or None,
                        "releases": releases})
    return _clean({"anilist_id": anilist_id, "count": r.get("totalItems", len(entries)), "entries": entries})


# ================================================================ search ====

SITE_FUNCS = {"nyaa": nyaa_search, "mikan": mikan_search, "acgrip": acgrip_search,
              "dmhy": dmhy_search, "acg_rip": acg_rip_search}
SITE_PRIORITY = {s: i for i, s in enumerate(["nyaa", "mikan", "dmhy", "acg_rip", "acgrip"])}
ACGRIP_GAP = 1.0   # Discuz 搜索间隔，避免触发防灌水
ACGRIP_MAX_ALIASES = 3


def _task(site: str, alias: str, pages: int, kw: dict, sem: threading.Semaphore | None = None):
    def run():
        try:
            hits, meta = SITE_FUNCS[site](alias, pages, **kw)
            return site, alias, hits, meta, None
        except FetchError as e:
            return site, alias, [], {}, e.to_dict()

    return run() if sem is None else _with_sem(sem, run)


def _with_sem(sem, fn):
    with sem:
        return fn()


SITE_CONCURRENCY = {"nyaa": 2, "mikan": 4, "dmhy": 2, "acg_rip": 2}   # nyaa 并发一多就 429


def _zh_first(h: dict) -> int:
    """中文字幕发布排前面：字幕组有评分、lang 含 zh、或组名里有中文，任一满足即 0，否则 1。"""
    if h.get("sub") or any(str(l).startswith("zh") for l in (h.get("lang") or [])) or _is_cjk(h.get("group") or ""):
        return 0
    return 1


def _src_rank(h: dict) -> int:
    return {"BDRemux": 0, "BDRip": 1, "Web": 2, "TV": 3, "DVD": 4}.get(h.get("source"), 5)


def _tier_rank(h: dict) -> int:
    """发布组档位排序：T0 0，新番优先序 / Web 优先 1，老番 / 10bit 2，未收录或 CR 再封装 3，8bit 4，搬运 5；字幕组 ≥ +1 再提前一级。"""
    t = h.get("tier")
    if t in ("T0",):
        base = 0
    elif t in ("新番:Beatrice", "新番:VCB", "新番:Moozzi2", "Web优先"):
        base = 1
    elif t in ("老番关注", "10bit次选"):
        base = 2
    elif t == "8bit":
        base = 4
    elif t == "搬运":
        base = 5
    else:
        base = 3
    if h.get("sub") in ("+2", "+1"):
        base = max(0, base - 1)
    return base


def _video_priority(h: dict) -> tuple:
    """只找视频时按片源、发布组和规格排序，忽略字幕语言和评分。"""
    tier = h.get("tier")
    rank = TIER_ORDER.index(tier) if tier in TIER_ORDER else len(TIER_ORDER)
    return (_src_rank(h), rank, _spec_rank(h), not h.get("batch"), -(h.get("seeders") or 0))


def _acgrip_series(aliases: list[str], pages: int, kw: dict):
    all_hits, seen, errs, notices = [], 0, [], []
    for i, alias in enumerate(aliases[:ACGRIP_MAX_ALIASES]):
        if i:
            time.sleep(ACGRIP_GAP)
        site, _, hits, meta, err = _task("acgrip", alias, pages, kw)
        if err:
            errs.append({"alias": alias, **err})
        all_hits.extend(hits)
        seen += meta.get("seen", 0) or 0
        if meta.get("notice"):
            notices.append(meta["notice"])
    return "acgrip", None, all_hits, {"seen": seen, "errors": errs, "notice": notices or None}, None


def run_search(aliases: list[str], sites: list[str], pages: int, max_per_site: int, raw: bool, workers: int,
               single_cap: int = 2, *, ratings=None, on_ready=None, mode="full", **kw) -> dict:
    """single_cap：同一字幕组最多保留几条单集（放送中的作品调大，首选组的逐集链接才能直接从输出里拿）。"""
    t0 = time.time()
    sites = list(dict.fromkeys(sites))
    ratings = load_ratings() if ratings is None else ratings
    results = {s: {"hits": [], "seen": 0, "errors": []} for s in sites}
    unknown = [s for s in sites if s not in SITE_FUNCS]
    sems = {s: threading.Semaphore(SITE_CONCURRENCY.get(s, 4)) for s in sites}
    futures = []
    remaining = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        if "acgrip" in sites:
            futures.append(ex.submit(_acgrip_series, aliases, pages, kw))
            remaining["acgrip"] = 1
        # 按别名轮流调度各站，避免同站等待信号量的任务占满线程。
        for i, alias in enumerate(aliases):
            for site in sites:
                if site in unknown or site == "acgrip":
                    continue
                limit = 1 if site == "nyaa" and i >= 3 else pages
                futures.append(ex.submit(_task, site, alias, limit, kw, sems[site]))
                remaining[site] = len(aliases)
        for f in as_completed(futures):
            site, alias, hits, meta, err = f.result()
            results[site]["hits"].extend(hits)
            results[site]["seen"] += meta.get("seen", 0) or 0
            if err:
                results[site]["errors"].append({"alias": alias, **err} if alias else err)
            for e in meta.get("errors") or []:
                results[site]["errors"].append(e)
            remaining[site] -= 1
            if not remaining[site]:
                res = results[site]
                res["hits"] = _rank_hits(site, res["hits"], aliases, raw, ratings, max_per_site, single_cap, mode)
                if on_ready and res["hits"]:
                    on_ready(site, res["hits"][:max_per_site])
    return _merge_sites(results, unknown, aliases, max_per_site, t0)


def _thread_priority(hit: dict) -> tuple:
    """同系列帖子常命中相同的简称，优先正文标题贴近所查番名的分享帖。"""
    title = hit["title"]
    remaining = norm_compact(title)
    matches = sorted((norm_compact(a) for a in hit.get("matched", [])), key=len, reverse=True)
    for name in matches:
        remaining = remaining.replace(name, "")
    extra = re.search(r"fan\s*disc|粉丝碟|演唱会|演唱會|剧场|劇場|特典|映像|总集篇|總集篇", remaining, re.I)
    return (_discussion(hit), bool(extra), -len(matches),
            len(remaining), -date_to_epoch(hit.get("date")), -(_int(hit.get("id")) or 0))


def _extended_names(aliases):
    """如 Love Live! School Idol Project 比简称 Love Live! 更能区分同系列作品。"""
    names = {norm_compact(a) for a in aliases}
    return {name for name in names if any(
        name.startswith(base) and len(base) >= 4 and len(name) >= len(base) + 5 for base in names)}


def _rank_hits(site, hits, aliases, raw, ratings, max_per_site, single_cap, mode):
    uniq: dict = {}
    for h in hits:
        key = h.get("id") or h.get("page") or h.get("title")
        if key in uniq:
            continue
        matched = title_matches(h.get("title", ""), aliases)
        if not raw and not matched:
            continue
        h["matched"] = matched if not raw else []
        uniq[key] = h
    hs = list(uniq.values())
    for h in hs:   # 先标好 sub / tier，排序才知道哪些是中文字幕组
        h.update(annotate_group(h.get("group"), ratings))

    if site == "acgrip":
        # 同名帖可能是重发，也可能有不同附件。优先核验不同标题，原帖仍保留待查。
        unique, repeats, seen = [], [], set()
        for h in sorted(hs, key=_thread_priority):
            title = norm_compact(h["title"])
            (repeats if title in seen else unique).append(h)
            seen.add(title)
        return unique + repeats

    def _rank(h: dict):
        if mode == "video":
            return (_video_priority(h), -date_to_epoch(h.get("date")), h.get("id", ""))
        return (_zh_first(h), _src_rank(h), _tier_rank(h), not h.get("batch"), "zh-Hans" not in h.get("lang", []),
                _spec_rank(h), -(h.get("seeders") or 0), -date_to_epoch(h.get("date")), h.get("id", ""))

    hs.sort(key=_rank)
    # 每组限额：合集每组最多 3 条、单集每组最多 2 条，被挤掉的排到末尾，截断时只作填充
    per_group: dict = {}
    picked, deferred = [], []
    for h in hs:
        g = (h.get("group"), bool(h.get("batch")))
        per_group[g] = per_group.get(g, 0) + 1
        (picked if per_group[g] <= (3 if h.get("batch") else single_cap) else deferred).append(h)
    ranked = picked + deferred
    if mode != "video":
        # 留出可配外挂的原盘、生肉名额。
        zh = [h for h in ranked if _zh_first(h) == 0]
        other = [h for h in ranked if _zh_first(h) == 1]
        n_other = min(len(other), max_per_site // 3)
        cut = max_per_site - n_other
        ranked = zh[:cut] + other[:n_other] + zh[cut:] + other[n_other:]
        specific = _extended_names(aliases)
        if specific and not raw:
            # 至多预留一半名额，另一半仍按原顺序取，兼顾只用简短译名的中文发布。
            exact = [h for h in ranked if _src_rank(h) <= 1 and any(
                norm_compact(a) in specific for a in h["matched"])][:max_per_site // 2]
            ranked = exact + [h for h in ranked if h not in exact]
    if mode == "full" and site in ("nyaa", "mikan") and not raw:
        # 孤立的 VCB 生肉可能在截断前被同系列联名版、BDMV 挤掉。按完整别名择优保留。
        vcb = [h for h in ranked if h.get("tier") == "新番:VCB" and _src_rank(h) <= 1]
        if vcb:
            best = min(vcb, key=_vcb_rank)
            if best not in ranked[:max_per_site] and max_per_site >= 3:
                ranked.remove(best)
                ranked.insert(max_per_site - 1, best)
    return ranked


def _discussion(h: dict) -> bool:
    return bool(re.search(r"怎么|为什么|吗[？?]|讨论|求助|求档|请问|未校对|翻译问题", h.get("title") or ""))


def _spec_rank(h: dict) -> tuple:
    return (h.get("resolution") != "1080p", h.get("codec") != "HEVC", h.get("bit_depth") != "10bit")


def _merge_sites(results, unknown, aliases, max_per_site, t0):
    # 跨站去重（同 infohash 或同标题+体积）：保留高优先级站点的记录，其余并入 also_on
    index: dict = {}
    for site in sorted(results, key=lambda s: SITE_PRIORITY.get(s, 9)):
        kept = []
        for h in results[site]["hits"]:
            key = h.get("infohash") or (norm_compact(h.get("title", "")), h.get("size"))
            if site == "acgrip":
                key = (site, h["id"])
            if key in index:
                ph = index[key]
                ph.setdefault("also_on", []).append({"site": site, "id": h.get("id"), "url": h.get("url")})
                for k in ("magnet", "torrent", "seeders", "size", "date", "uploader", "group", "subgroup_id"):
                    if ph.get(k) is None and h.get(k) is not None:
                        ph[k] = h[k]
                continue
            if len(kept) >= max_per_site:
                continue
            index[key] = h
            kept.append(h)
        results[site]["hits"] = kept
    by_group: dict = {}
    for site in results:
        for h in results[site]["hits"]:
            g = h.get("group") or "(无组名)"
            e = by_group.setdefault(g, {"count": 0, "sites": set(), "best": h.get("title")})
            e["count"] += 1
            e["sites"].add(site)
    out_sites = {}
    for site in results:
        res = results[site]
        status = "unknown" if site in unknown else ("error" if res["errors"] else ("ok" if res["hits"] else "empty"))
        out_sites[site] = {"status": status, "seen": res["seen"], "returned": len(res["hits"]),
                           "errors": res["errors"] or None}
    return _clean({"aliases": aliases, "elapsed_s": round(time.time() - t0, 1), "sites": out_sites,
                   "by_group": {g: {**v, "sites": sorted(v["sites"])} for g, v in
                                sorted(by_group.items(), key=lambda kv: -kv[1]["count"])},
                   "hits": {s: results[s]["hits"] for s in results}})


# ==================================================================== main ====

# ============================================================ 评分表标注 ====

GROUPS_MD = Path(__file__).resolve().parent.parent / "references" / "groups.md"
SCORE_ORDER = {"+2": 2, "+1": 1, "±0": 0, "-1": -1, "-2": -2}
TIER_ORDER = ["T0", "新番:Beatrice", "新番:VCB", "新番:Moozzi2", "老番关注", "10bit次选", "Web优先", "Web:CR再封装", "8bit", "搬运"]


def _split_names(cell: str) -> list[str]:
    """'喵萌奶茶屋（Nekomoe kissaten）/ 悠哈璃羽字幕社' → ['喵萌奶茶屋', 'Nekomoe kissaten', '悠哈璃羽字幕社']。
    括号里的短词（≤16 字、无标点）当别名；'又名 X' 去掉前缀。"""
    names: list[str] = []
    for part in re.split(r"[、/](?![^（）]*）)", cell.replace("**", "")):
        part = part.strip()
        if not part:
            continue
        main = part.split("（", 1)[0].strip()
        if main and main not in names:
            names.append(main)
        m = re.search(r"（([^）]*)）", part)
        if m and not re.search(r"[；，。;,]", m.group(1)):
            for alias in re.split(r"[/、]", m.group(1)):
                alias = re.sub(r"^\s*又名\s*", "", alias.strip())
                if 0 < len(alias) <= 16 and alias != "—" and alias not in names:
                    names.append(alias)
    return names


def load_ratings() -> dict:
    """从 references/groups.md 解析评分：字幕组 → sub {名: 评分}，视频发布组 → video {名: 档位}。改评分只改 groups.md。"""
    try:
        text = GROUPS_MD.read_text(encoding="utf-8")
    except OSError:
        return {"sub": {}, "video": {}}

    def section(start: str, end: str) -> str:
        if start not in text:
            return ""
        body = text.split(start, 1)[-1].split(end, 1)[0]
        return body.split("\n", 1)[1] if "\n" in body else body   # 丢掉标题行剩余的部分（如"组（更次）"）

    def table_first_col(body: str) -> list[str]:
        names: list[str] = []
        for m in re.finditer(r"^\|\s*([^|]+?)\s*\|", body, re.M):
            cell = m.group(1)
            if cell.strip() == "组" or set(cell) <= set("-: "):
                continue
            names.extend(_split_names(cell))
        return names

    def list_line(body: str) -> list[str]:
        line = next((ln for ln in body.splitlines() if ln.strip() and not ln.lstrip().startswith("#")), "")
        return _split_names(line.split("。", 1)[0])

    sub, sub_names = {}, {}
    for m in re.finditer(r"^\|\s*\**\s*([+\-−±]\s*\d)\s*\**\s*\|\s*(.+?)\s*\|\s*$",
                         section("## 二、字幕组评分", "### 各组细节"), re.M):
        score = m.group(1).replace("−", "-").replace(" ", "")
        for entry in re.split(r"[、/](?![^（）]*）)", m.group(2)):
            names = _split_names(entry)
            for name in names:
                sub.setdefault(name, score)
                # 官字平台单独署名，括号内的平台不合并为同一字幕组。
                sub_names.setdefault(name, name if "官字" in entry else names[0])

    video: dict = {}

    def put(names, label: str):
        for n in names:
            video.setdefault(n, label)

    put(table_first_col(section("### T0", "### 新番优先序")), "T0")
    rank = 0
    for name_group in [_split_names(m.group(1)) for m in re.finditer(r"^\|\s*([^|]+?)\s*\|", section("### 新番优先序", "### 老番"), re.M)
                       if m.group(1).strip() != "组" and not set(m.group(1)) <= set("-: ")]:
        rank += 1
        put(name_group, {1: "新番:Beatrice", 2: "新番:VCB", 3: "新番:Moozzi2"}.get(rank, f"新番:{rank}"))
    put(list_line(section("### 老番", "### 其它 10bit")), "老番关注")
    put(list_line(section("### 其它 10bit", "### 8bit")), "10bit次选")
    put(list_line(section("### 8bit", "### Web")), "8bit")
    web = section("### Web 源", "### 电视源")
    put(["LoliHouse", "Ironclad"], "Web优先")
    m = re.search(r"Crunchyroll[^（]*（([^）]*)）", web)
    if m:
        put(_split_names(m.group(1)), "Web:CR再封装")
    put(list_line(section("### 搬运组", "## 二")), "搬运")
    return {"sub": sub, "sub_names": sub_names, "video": video}


def _subtitle_credits(label: str, ratings: dict) -> dict:
    """从署名或附件文件名提取字幕组及各自分数，联合发布时保留每个组。"""
    credits = {}
    for alias, group in ratings.get("sub_names", {}).items():
        pattern = re.escape(alias)
        if alias.isascii():
            pattern = r"(?<![A-Za-z0-9])" + pattern + r"(?![A-Za-z0-9])"
        if re.search(pattern, label, re.I):
            credits[group] = ratings["sub"][alias]
    return credits


def annotate_group(group: str | None, ratings: dict) -> dict:
    """'千夏字幕组&VCB-Studio' → {'sub': '+2', 'tier': '新番:VCB'}：按 & / + / x / and 拆成几部分，各查字幕评分和视频档位，取最好的。"""
    if not group:
        return {}
    sub_keys = {k.lower(): v for k, v in ratings.get("sub", {}).items()}
    vid_keys = {k.lower(): v for k, v in ratings.get("video", {}).items()}

    def lookup(table: dict, part: str):
        p = re.sub(r"\s+", " ", part).strip().lower()
        if not p:
            return None
        if p in table:
            return table[p]
        found = [v for k, v in table.items() if (len(k) >= 4 and k in p) or (len(p) >= 4 and p in k)]
        return found[0] if found else None

    subs, tiers = [], []
    for part in re.split(r"&|\+(?!$)|\s+x\s+|\s+and\s+", group, flags=re.I):
        s = lookup(sub_keys, part)
        t = ratings.get("video", {}).get(part.strip()) or lookup(vid_keys, part)
        if s:
            subs.append(s)
        if t:
            tiers.append(t)
    out = {}
    if subs and "搬运" not in tiers:
        out["sub"] = max(subs, key=lambda v: SCORE_ORDER.get(v, 0))
    if tiers:
        out["tier"] = min(tiers, key=lambda v: TIER_ORDER.index(v) if v in TIER_ORDER else 99)
    return out


# ============================================================= 一站式 run ====

ANILIST_ID_Q = """
query ($id: Int) { Media(id: $id, type: ANIME) {
  id idMal format status season seasonYear episodes
  title { romaji english native }
  synonyms startDate { year month day }
  nextAiringEpisode { episode airingAt }
  relations { edges { relationType node { id format seasonYear status episodes title { romaji english native } } } }
} }"""


def _bgm_relations(rels: list[dict]) -> list[dict]:
    return [{"via": "bgm", "relation": rel.get("relation"), "title": rel.get("name_cn") or rel.get("name"),
             "jp": rel.get("name"), "bgm_id": rel.get("id"), "date": rel.get("date")}
            for rel in rels if rel.get("type") in (None, 2) and rel.get("relation") in BGM_REL_KEEP]


def candidate_from_ids(bgm_id=None, anilist_id=None, **kw) -> tuple[dict, list]:
    """用户在候选列表里选定作品后，用 Bangumi / AniList 的 id 直接重建该候选（不再做标题匹配）。"""
    errors: list[dict] = []
    an: dict = {}
    b: dict = {}
    relations, rel_checked = [], False
    with ThreadPoolExecutor(max_workers=3) as ex:
        jobs = {}
        if anilist_id:
            jobs["anilist"] = ex.submit(fetch_json, ANILIST,
                                        payload={"query": ANILIST_ID_Q, "variables": {"id": int(anilist_id)}}, **kw)
        if bgm_id:
            jobs["bgm"] = ex.submit(bangumi_subject, int(bgm_id), **kw)
            jobs["relations"] = ex.submit(bangumi_relations, int(bgm_id), **kw)
        for source, future in jobs.items():
            try:
                result = future.result()
            except FetchError as e:
                errors.append({"source": source, **e.to_dict()})
                continue
            if source == "anilist":
                an = (result.get("data") or {}).get("Media") or {}
                if not an:
                    errors.append({"source": source, "error": "AniList 没有返回该作品"})
            elif source == "bgm":
                b = result or {}
            else:
                relations = _bgm_relations(result)
                rel_checked = True
    cn, jp = (b.get("name_cn") or "").strip(), (b.get("name") or "").strip()
    at = an.get("title") or {}
    jp = jp or at.get("native") or ""
    sd = an.get("startDate") or {}
    date = parse_date_any(b.get("date")) or (f"{sd.get('year')}-{sd.get('month')}-{sd.get('day')}" if sd.get("year") else None)
    aliases = [x for x in (cn, jp) if x]
    for x in _infobox_aliases(b.get("infobox")) + [at.get("english"), at.get("romaji")] + list(an.get("synonyms") or []):
        if x and x not in aliases:
            aliases.append(x)
    cand = {
        "match": "exact", "title": {"cn": cn or None, "jp": jp or None, "english": at.get("english"), "romaji": at.get("romaji")},
        "aliases": aliases, "year": _int(date[:4]) if date else an.get("seasonYear"), "date": date, "season": an.get("season"),
        "episodes": b.get("eps") if b.get("eps") is not None else an.get("episodes"),
        "format": an.get("format") or _bgm_platform_fmt(b.get("platform"), b.get("eps")), "status": an.get("status"),
        "next_airing": an.get("nextAiringEpisode"), "bgm_id": bgm_id or None, "anilist_id": an.get("id") or anilist_id,
        "mal_id": an.get("idMal"), "tags": [], "relations": relations + _anilist_relations(an), "rel_checked": rel_checked,
    }
    seen = set()
    cand["aliases"] = [a for a in cand["aliases"] if _usable_alias(a) and not (norm_compact(a) in seen or seen.add(norm_compact(a)))][:14]
    return cand, errors


def _safe(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except FetchError as e:
        return {"error": e.to_dict()}


def _short_magnet(h: dict) -> str | None:
    mm = INFOHASH_RE.search(h.get("magnet") or "")
    return f"magnet:?xt=urn:btih:{mm.group(1).lower()}" if mm else None


def compact_hit(h: dict, ratings: dict) -> dict:
    out = {k: h.get(k) for k in ("id", "group", "title", "source", "resolution", "codec", "bit_depth", "lang", "batch",
                                  "size", "seeders", "date", "flags") if h.get(k) not in (None, "", [])}
    out.update(annotate_group(h.get("group"), ratings))
    if out.get("sub"):
        out["sub_groups"] = _subtitle_credits(h["group"], ratings)
    out["page"] = h.get("page")
    out["magnet"] = _short_magnet(h)
    if h.get("also_on"):
        out["also_on"] = sorted({a.get("site") for a in h["also_on"] if a.get("site")})
    return {k: v for k, v in out.items() if v not in (None, "", [], {})}


_SEASON_TAIL = re.compile(r"^(.*?)[\s:：\-]*\b(?:Season|S)\s*(\d{1,2})$", re.I)
_SEASON_TAIL2 = re.compile(r"^(.*?)[\s:：\-]*\b(\d{1,2})(?:st|nd|rd|th)\s+Season$", re.I)


def _season_variants(alias: str) -> list[str]:
    """'Reincarnated as a Sword Season 2' → ['… S02', '… S2']：nyaa 上 ToonsHub / Erai 这类用 S02E10 命名，不带 Season 字样。"""
    m = _SEASON_TAIL.match(alias) or _SEASON_TAIL2.match(alias)
    if not m:
        return []
    base, n = m.group(1).strip(), int(m.group(2))
    return [f"{base} S{n:02d}", f"{base} S{n}"] if base else []


def search_aliases(c: dict) -> list[str]:
    """搜索用别名：中 / 日 / 英 / 罗马音各取一个，再补其它别名和季数变体，最多 5 个；去掉过长和不可用的。"""
    t = c.get("title") or {}
    ordered = [t.get("cn"), t.get("jp"), t.get("english"), t.get("romaji")] + list(c.get("aliases") or [])
    for a in list(ordered):
        ordered.extend(_season_variants(a or ""))
    out, seen = [], set()
    for a in ordered:
        if not a or not _usable_alias(a) or len(a) > 40:
            continue
        k = norm_compact(a)
        if k in seen:
            continue
        seen.add(k)
        out.append(a)
    return out[:5]


def _brief_candidate(c: dict) -> dict:
    out = {k: c.get(k) for k in ("match", "title", "year", "date", "season", "episodes", "format", "status", "bgm_id", "anilist_id", "mal_id")}
    out["aliases"] = (c.get("aliases") or [])[:6]
    return {k: v for k, v in out.items() if v not in (None, "", [])}


def _brief_detail(d: dict) -> dict:
    if not d or d.get("error"):
        return d
    out = {k: d.get(k) for k in ("id", "title", "uploader", "seeders", "leechers", "completed", "size",
                                 "date", "category", "file_types", "examples", "subtitle_notes")}
    if d.get("description"):
        out["description"] = d["description"][:900]
    if d.get("file_count"):
        out["file_count"] = d["file_count"]
        out["files"] = (d.get("files") or [])[:12]
    return {k: v for k, v in out.items() if v not in (None, "", [])}


def _brief_thread(t: dict, ratings: dict) -> dict:
    if not t or t.get("error"):
        return t
    out = {k: t.get(k) for k in ("id", "title", "url", "attachments", "access_note", "pages_read", "pages_total",
                                 "reply_count", "comment_count", "errors")}
    out["attachments"] = [dict(a, sub_groups=_subtitle_credits(a["name"], ratings))
                          for a in t.get("attachments", [])]
    if t.get("message"):
        out["message"] = t["message"][:600]
        if len(t["message"]) > 600:
            out["message_truncated"] = True
    out["updates"] = [{"pid": r["pid"], "message": r.get("message", "")[:170]} for r in t.get("replies", [])
                      if r.get("attachments") or re.search(
                          r"修正|修复|纠错|改轴|时轴|時間軸|調軸|匹配|勘误|v[2-9]\b", r.get("message", ""), re.I)][:8]
    return {k: v for k, v in out.items() if v not in (None, "", [])}


def _brief_seadex(sd: dict | None) -> dict | None:
    if not sd:
        return None
    entries = []
    for e in sd.get("entries") or []:
        rels = []
        for r in (e.get("releases") or [])[:12]:
            rels.append({k: v for k, v in (("group", r.get("group")), ("best", r.get("best") or None), ("size", r.get("size")),
                                           ("files", r.get("files")), ("url", r.get("url") or r.get("magnet"))) if v})
        entries.append({"comparison": e.get("comparison"), "incomplete": e.get("incomplete"),
                        "notes": (e.get("notes") or "")[:700] or None,
                        "best": list(dict.fromkeys(r.get("group") for r in e.get("releases") or [] if r.get("best"))),
                        "releases": rels})
    return _clean({"count": sd.get("count"), "entries": entries, "error": sd.get("error")})


def _mikan_subgroups(alias: str, **kw) -> dict[str, str]:
    """蜜柑搜索页侧栏的字幕组筛选器：{组名: subgroupid}（作品页本身没有 id，按组订阅 RSS 要用它）。"""
    url = MIKAN + "/Home/Search?" + urllib.parse.urlencode({"searchstr": alias})
    r = fetch(url, headers={"Accept": "text/html"}, **net_kw(kw))
    out: dict[str, str] = {}
    for m in re.finditer(r'<a[^>]*class="subgroup-longname"[^>]*data-subgroupid="(\d+)"[^>]*>(.*?)</a>', r.text(), re.S):
        name = html_to_text(m.group(2)).strip()
        if name:
            out[name] = m.group(1)
    return out


def _mikan_airing(aliases: list[str], **kw) -> dict:
    home = mikan_home(aliases, **kw)
    items = [it for it in home.get("items") or [] if it.get("matched")]
    if not items:
        return {"error": "mikan-home 没有匹配到本季作品"}
    exact = [it for it in items if norm_compact(it["title"]) in {norm_compact(a) for a in it["matched"]}]
    if len(exact or items) != 1:
        return {"error": "蜜柑有多个同名候选，请先确认季数", "other_home_matches": [i["title"] for i in items[:5]]}
    it = (exact or items)[0]
    bg = _safe(mikan_bangumi, it["id"], None, 1, **kw)
    by_group = bg.get("by_group") or {}
    subs = {}
    if any(not group.get("rss") for group in by_group.values()):
        subs = _safe(_mikan_subgroups, it.get("title") or aliases[0], **kw)
    if subs and not subs.get("error"):
        for g, e in by_group.items():
            if e.get("rss"):
                continue
            name = next((n for n in subs if n == g), None) or next((n for n in subs if n in g), None)
            if name:
                e["subgroup_id"] = subs[name]
                e["rss"] = f"{MIKAN}/RSS/Bangumi?bangumiId={it['id']}&subgroupid={subs[name]}"
    return _clean({"bangumi_id": it["id"], "title": bg.get("title") or it.get("title"), "home_date": it.get("date"),
                   "rss": bg.get("rss"), "by_group": by_group, "error": bg.get("error"),
                   "subgroups": subs if not subs.get("error") else None, "subgroup_error": subs.get("error"),
                   "other_home_matches": [i["title"] for i in items if i != it][:3]})


def _movie_hit(hit: dict, fmt: str | None) -> bool:
    title = hit.get("title", "")
    if fmt not in ("TV", "TV_SHORT", "ONA") or re.search(r"\bS\d{1,2}\b|\bTV\b", title, re.I):
        return False
    return bool(re.search(r"剧场版|剧场总集篇|劇場版|劇場総集編|\bGekijouban\b|\bMovie\b", title, re.I))


def _prefer_series(hits: list[dict], fmt: str | None) -> list[dict]:
    """TV 搜索会混入同名剧场版。只调整摘要和核验顺序，标准结果仍可查全。"""
    return sorted(hits, key=lambda h: _movie_hit(h, fmt))


def _vcb_rank(h):
    return (h.get("seeders") == 0, -len(h.get("matched", [])), not h.get("batch"), -(h.get("seeders") or 0))


def _detail_candidates(hits: list[dict], airing: bool, limit: int, mode: str, fmt: str | None = None) -> list[dict]:
    """优先核验有种的正片，已完结时避免同组单集用光名额。"""
    def priority(h):
        inactive = h.get("seeders") == 0
        if mode == "video":
            return (airing and h.get("source") != "Web", inactive, _video_priority(h))
        if airing:
            return (_zh_first(h), h.get("source") != "Web", _tier_rank(h), -date_to_epoch(h.get("date")), inactive)
        return (inactive, _src_rank(h), _zh_first(h), _tier_rank(h), not h.get("batch"),
                _spec_rank(h), -(h.get("seeders") or 0))

    selected, deferred, groups = [], [], set()
    for hit in _prefer_series(sorted(hits, key=priority), fmt):
        group = hit.get("group") or hit["id"]
        (deferred if group in groups else selected).append(hit)
        groups.add(group)
    ranked = selected + deferred
    top = ranked[:limit]
    if top and mode == "full" and not airing:
        # 原盘和 Remux 常占满核验名额，给 VCB（含无字幕版）和中文字幕发布各留一位。
        vcb = min((h for h in hits if h.get("tier") == "新番:VCB" and _src_rank(h) <= 1
                   and h.get("seeders") != 0 and not _movie_hit(h, fmt)),
                  key=_vcb_rank, default=None)
        credited = next((h for h in ranked if not _movie_hit(h, fmt) and h.get("sub") in ("+1", "+2")
                         and _src_rank(h) <= 1 and h.get("seeders") != 0), None)
        reserved = [vcb] if vcb else []
        if credited and credited != vcb:
            # 同一压制组也可能做了另一部续作，别名更弱时不为它挤掉已匹配的版本。
            if not vcb or credited.get("tier") != vcb.get("tier") or _vcb_rank(credited) <= _vcb_rank(vcb):
                reserved.append(credited)
        top = (reserved + [h for h in ranked if h not in reserved])[:limit]
    return top


def run_pipeline(title: str | None = None, fmt: str | None = None, year: int | None = None, *, bgm_id=None, anilist_id=None,
                 mode: str = "full", sites: list[str] | None = None, max_per_site: int = 12, detail_top: int = 3, **kw) -> dict:
    """一站式：识别 → 并行搜索 + SeaDex +（放送中）蜜柑作品页 → 并行核验入围条目 → 附上评分标注，一次返回。
    识别不唯一时返回 status=ask（附候选列表），由调用方向用户问一次后再用 --anilist-id / --bgm-id 重跑。"""
    t0 = time.time()
    if sites is None:
        sites = {"full": ["nyaa", "mikan", "acgrip"], "video": ["nyaa", "mikan"],
                 "subs": ["acgrip", "mikan"]}[mode]
    errors: list[dict] = []
    if bgm_id or anilist_id:
        c, errs = candidate_from_ids(bgm_id, anilist_id, **kw)
        cands, errors, type_note = [c], errs, None
    else:
        res = resolve_title(title, fmt, year, 10, **kw)
        cands, errors = res.get("candidates") or [], res.get("errors") or []
        type_note = res.get("type_filter")
    exact = [c for c in cands if c.get("match") == "exact"]
    if len(exact) != 1:
        return _clean({"status": "ask" if cands else "none", "query": title, "candidates": [_brief_candidate(c) for c in cands[:8]],
                       "hint": ("多个同名作品：请让用户选一个，再用 --anilist-id / --bgm-id 重跑" if len(exact) > 1 or cands else
                                "没有匹配到作品：换一种写法（英文名 / 罗马音 / 去掉'第X季'）再试"),
                       "type_filter": type_note, "errors": errors, "elapsed_s": round(time.time() - t0, 1)})
    c = exact[0]
    aliases = search_aliases(c)
    if not aliases:
        return _clean({"status": "none", "query": title, "errors": errors,
                       "hint": "没有可用于搜索的作品别名，请确认作品 ID 或换一种写法", "elapsed_s": round(time.time() - t0, 1)})
    airing = (c.get("status") or "").upper() == "RELEASING"
    ratings = load_ratings()
    with ThreadPoolExecutor(max_workers=8) as ex:
        checks = {"nyaa": [], "acgrip": []}

        def verify(site, hits):
            # 两个站的条目优先级不受后续跨站去重影响。单站查完就开始核验。
            if site == "nyaa":
                top = _detail_candidates(hits, airing, detail_top, mode, c.get("format"))
                checks[site] = [ex.submit(_safe, nyaa_detail, h["id"], **kw) for h in top]
            elif site == "acgrip":
                top = [h for h in _prefer_series(hits, c.get("format")) if not _discussion(h)][:detail_top]
                checks[site] = [ex.submit(_safe, acgrip_thread, h["id"], **kw) for h in top]

        f_seadex = f_mikan = None
        if c.get("anilist_id") and not airing and mode != "subs":
            f_seadex = ex.submit(_safe, seadex_lookup, c["anilist_id"], **kw)
        if airing and "mikan" in sites:
            f_mikan = ex.submit(_safe, _mikan_airing, aliases, **kw)
        search = run_search(aliases, sites, 2, max_per_site, False, 8, 6 if airing else 2,
                            ratings=ratings, on_ready=verify, mode=mode, **kw)
        seadex = f_seadex.result() if f_seadex else None
        mikan_air = f_mikan.result() if f_mikan else None
        details = [_brief_detail(f.result()) for f in checks["nyaa"]]
        threads = [_brief_thread(f.result(), ratings) for f in checks["acgrip"]]
    errors = list(errors) + [dict(e, site=s) for s, st in (search.get("sites") or {}).items() for e in (st.get("errors") or [])]
    hits_by_site = search.get("hits") or {}
    compact = {s: [compact_hit(h, ratings) for h in hs] for s, hs in hits_by_site.items()}
    return _clean({
        "status": "ok", "mode": mode, "elapsed_s": round(time.time() - t0, 1), "type_filter": type_note,
        "title": {k: c.get(k) for k in ("title", "year", "date", "season", "episodes", "format", "status", "next_airing",
                                        "bgm_id", "anilist_id", "mal_id", "tags")} | {
                                        # 查过关联作品且确实没有时写"无"，免得报告里说"脚本没返回"
                                        "relations": (c.get("relations") or [])[:6] or ("无" if c.get("rel_checked") else [])},
        "aliases_used": aliases, "airing": airing or None,
        "sites": search.get("sites"),
        "by_group": {g: v.get("count") for g, v in (search.get("by_group") or {}).items()},
        "hits": compact, "details": {"nyaa": details, "acgrip": threads},
        "seadex": _brief_seadex(seadex), "mikan_airing": mikan_air,
        "ratings": {"sub": ratings.get("sub"), "video": ratings.get("video")},
        "errors": errors,
    })


def _shortlist(site, hits, verified):
    """先保留已查过详情的条目，再补不同组的候选。排序只决定核验和展示范围。"""
    selected = [h for h in hits if h.get("id") in verified]
    groups = {h.get("group") for h in selected}
    for h in sorted(hits, key=lambda h: h.get("seeders") == 0):
        if len(selected) >= 5:
            break
        if h in selected or (site != "acgrip" and h.get("group") and h["group"] in groups):
            continue
        selected.append(h)
        groups.add(h.get("group"))
    return [{k: v for k, v in h.items() if k not in ("magnet", "also_on", "flags")} for h in selected]


def decision_view(result: dict) -> dict:
    """可选的短 JSON。保留原始标题、页面和证据，省略全表、重复描述与临时附件地址。"""
    if result.get("status") != "ok":
        return result
    view = {k: v for k, v in result.items() if k not in ("ratings", "by_group", "hits", "details", "sites")}
    view["title"] = {k: v for k, v in result["title"].items() if k not in ("tags", "relations", "mal_id")}
    details = result.get("details", {})
    view["hits"] = {}
    view["sites"] = {}
    for site, status in result.get("sites", {}).items():
        verified = {d["id"] for d in details.get(site, []) if d.get("id")}
        hits = _prefer_series(result.get("hits", {}).get(site, []), result["title"].get("format"))
        chosen = _shortlist(site, hits, verified)
        view["hits"][site] = chosen
        view["sites"][site] = {"status": status["status"], "returned": status["returned"], "shown": len(chosen)}
    nyaa, threads = [], []
    for d in details.get("nyaa", []):
        item = {k: d[k] for k in ("id", "uploader", "seeders", "file_types", "subtitle_notes", "error") if k in d}
        lines = [s.strip() for s in d.get("description", "").splitlines()
                 if re.search(r"字幕|中文|简繁|内封|外挂|subtitles?|Chinese|CHS|CHT|commentary|audio track", s, re.I)]
        item["notes"] = "\n".join(s for s in lines if s not in d.get("subtitle_notes", []))[:320]
        nyaa.append(item)
    for t in details.get("acgrip", []):
        item = {k: v for k, v in t.items() if k not in ("title", "attachments")}
        attachments = t.get("attachments", [])
        item["attachments"] = [{k: v for k, v in a.items() if k not in ("url", "downloads", "page")}
                               for a in attachments[:16]]
        if len(attachments) > 16:
            item["more_attachments"] = len(attachments) - 16
        threads.append(item)
    view["details"] = {"nyaa": nyaa, "acgrip": threads}
    if view.get("seadex"):
        sd = view["seadex"].copy()
        sd["entries"] = [{k: v for k, v in e.items() if k != "releases"} for e in sd.get("entries", [])]
        view["seadex"] = sd
    return _clean(view)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="query.py", description="anime-finder 查询脚本")
    ap.add_argument("--verbose", action="store_true", help="stderr 打印请求日志")
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--proxy", default=DEFAULT_PROXY, help="可选的 HTTP 代理地址")
    common.add_argument("--proxy-mode", choices=["fallback", "always", "never"], default="fallback")
    r = sub.add_parser("resolve", parents=[common], help="解析番名")
    r.add_argument("--title", required=True)
    r.add_argument("--type", help="限定格式前缀，如 TV / MOVIE / OVA")
    r.add_argument("--year", type=int)
    r.add_argument("--limit", type=int, default=10)
    s = sub.add_parser("search", parents=[common], help="多站搜索")
    s.add_argument("--aliases", nargs="+", required=True, help="别名列表（含引号的短语请加引号）")
    s.add_argument("--sites", default="nyaa,mikan,acgrip", help="逗号分隔：nyaa,mikan,acgrip,dmhy,acg_rip")
    s.add_argument("--pages", type=int, default=2)
    s.add_argument("--max-per-site", type=int, default=20)
    s.add_argument("--raw", action="store_true", help="不做别名过滤")
    s.add_argument("--workers", type=int, default=6)
    sd = sub.add_parser("seadex", parents=[common], help="按 AniList ID 查 SeaDex")
    sd.add_argument("--anilist-id", required=True)
    d = sub.add_parser("detail", parents=[common], help="核验单个条目")
    d.add_argument("--site", required=True, choices=["nyaa", "acgrip"])
    d.add_argument("--id", required=True, help="nyaa 条目 id / Acgrip tid")
    d.add_argument("--all-pages", action="store_true", help="Acgrip 按分页读全部公开回复、点评和附件信息")
    mh = sub.add_parser("mikan-home", parents=[common], help="蜜柑首页：本季放送中的作品及其 bangumiId")
    mh.add_argument("--aliases", nargs="*", help="只返回标题能匹配这些别名的作品")
    mb = sub.add_parser("mikan-bangumi", parents=[common], help="蜜柑作品页（全部字幕组×集数）")
    mb.add_argument("--id", required=True, help="蜜柑数字 bangumiId（用 mikan-home 查）")
    mb.add_argument("--group", help="只看标题含该字幕组名的发布")
    mb.add_argument("--pages", type=int, default=1)
    rn = sub.add_parser("run", parents=[common],
                        help="一站式：识别 → 搜索 → SeaDex → 核验入围条目 → 评分标注，一次拿全（推荐日常只用它）")
    rn.add_argument("--title", help="番名（中文 / 日文 / 英文）")
    rn.add_argument("--bgm-id", type=int, help="用户选定候选后：Bangumi 条目 id")
    rn.add_argument("--anilist-id", type=int, help="用户选定候选后：AniList 条目 id")
    rn.add_argument("--type", help="TV / MOVIE / OVA")
    rn.add_argument("--year", type=int)
    rn.add_argument("--mode", default="full", choices=["full", "video", "subs"], help="完整 / 只找视频 / 只找字幕")
    rn.add_argument("--sites", help="逗号分隔，默认 nyaa,mikan,acgrip（video 略过 acgrip，subs 略过 nyaa）")
    rn.add_argument("--max-per-site", type=int, default=12, help="每站最多返回条数（控制输出体积，避免被工具截断）")
    rn.add_argument("--detail-top", type=int, default=3, help="nyaa 和 Acgrip 各核验前 N 条，0 跳过")
    rn.add_argument("--brief", action="store_true", help="只打印决策摘要，保留核验信息和各站候选")
    rn.add_argument("--save-json", type=Path, help="将标准 run 结果另存为新文件，便于按需展开")
    args = ap.parse_args(argv)
    globals()["VERBOSE"] = args.verbose
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    if args.proxy_mode == "always" and not args.proxy:
        ap.error("--proxy-mode always 需要通过 --proxy 指定代理地址")
    kw = {"proxy": args.proxy, "proxy_mode": args.proxy_mode}
    try:
        if args.cmd == "resolve":
            out = resolve_title(args.title, args.type, args.year, args.limit, **kw)
        elif args.cmd == "search":
            sites = [x.strip() for x in args.sites.split(",") if x.strip()]
            out = run_search(args.aliases, sites, args.pages, args.max_per_site, args.raw, args.workers, **kw)
        elif args.cmd == "seadex":
            out = seadex_lookup(args.anilist_id, **kw)
        elif args.cmd == "detail":
            out = (nyaa_detail(args.id, **kw) if args.site == "nyaa" else
                   acgrip_thread(args.id, all_pages=args.all_pages, **kw))
        elif args.cmd == "mikan-home":
            out = mikan_home(args.aliases or None, **kw)
        elif args.cmd == "mikan-bangumi":
            out = mikan_bangumi(args.id, args.group, args.pages, **kw)
        elif args.cmd == "run":
            if not (args.title or args.bgm_id or args.anilist_id):
                ap.error("run 需要 --title，或 --bgm-id / --anilist-id")
            if args.max_per_site < 1 or args.detail_top < 0:
                ap.error("--max-per-site 至少为 1，--detail-top 不能为负数")
            sites = [x.strip() for x in args.sites.split(",") if x.strip()] if args.sites else None
            out = run_pipeline(args.title, args.type, args.year, bgm_id=args.bgm_id, anilist_id=args.anilist_id,
                               mode=args.mode, sites=sites, max_per_site=args.max_per_site, detail_top=args.detail_top, **kw)
        else:  # pragma: no cover
            out = {"error": f"unknown command {args.cmd}"}
    except FetchError as e:
        out = {"error": e.to_dict()}
    if args.cmd == "run" and args.save_json:
        try:
            stream = args.save_json.open("x", encoding="utf-8")
        except OSError as e:
            out = {**out, "save_error": str(e)}
        else:
            try:
                with stream:
                    json.dump(out, stream, ensure_ascii=False, indent=1)
            except OSError as e:
                args.save_json.unlink(missing_ok=True)
                out = {**out, "save_error": str(e)}
    if args.cmd == "run" and args.brief:
        print(json.dumps(decision_view(out), ensure_ascii=False, separators=(",", ":")))
    else:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0):
            print(json.dumps({"error": f"参数错误（exit {e.code}），用法见 stderr"}, ensure_ascii=False))
