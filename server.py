# -*- coding: utf-8 -*-
"""
工程建设规范查询工具 —— 本地后端服务

数据源：全国标准信息公共服务平台 std.samr.gov.cn 官方公开接口（实时，非内置数据）。
设计要点（对应原 PDF 记录的三轮调试结论）：
  1) 官方检索接口必须用“纯数字核心”检索；带 GB/T 等前缀会漏掉现行强制性国标 → 提取数字核心。
  2) 状态 / 发布 / 实施日期取列表接口字段；替代关系需请求详情页解析。
  3) 铁路 TB 等工程建设行业标准在国标库未收录时，回退到行业标准库并给出官方核验入口。

仅依赖 Python 标准库，便于 PyInstaller 单文件打包。
"""
from __future__ import annotations

import base64
import csv
import io
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
BASE = "https://std.samr.gov.cn"
DEFAULT_CCSN = "https://www.ccsn.org.cn"   # 国家工程建设标准化信息网（住建部工程建设国标权威源）
# 默认住建部接口路径候选；可在 exe 同目录 config.json 覆盖，无需重打包。
DEFAULT_CCSN_API_PATHS = (
    "/newweb/api/StandardQuery.assx/queryStandard",
    "/api/StandardQuery.assx/queryStandard",
)
DEFAULT_CCSN_HOME = "/newweb/standardQuery"
CCSN = DEFAULT_CCSN
CCSN_API_PATHS = DEFAULT_CCSN_API_PATHS
CCSN_HOME_PATH = DEFAULT_CCSN_HOME
CCSN_RETRY_INTERVAL = 60      # 住建部探测失败后自动重探间隔（秒），源站恢复无需重启
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " \
     "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
HTTP_TIMEOUT = 12            # 单次官方请求超时（秒）
CACHE_TTL = 300              # 查询结果缓存有效期（秒）
CACHE_MAX = 300              # 缓存条目上限（简单 LRU）
POLITE_DELAY = 0.15          # 官方接口请求间隔（秒），礼貌访问避免被封
MAX_BATCH = 200              # 单次最多查询条数（批量核对场景放宽）
MAX_QUERY_LEN = 120          # 单条查询最大字符数
MAX_IMPORT_ROWS = 200        # Excel/CSV 单次导入最大行数
MAX_IMPORT_BYTES = 4 * 1024 * 1024   # 导入文件最大 4MB（防解压炸弹/超大文件）
MAX_ROWS = 20                # 编号查询每个标准号保留的候选结果数
MAX_ROWS_KW = 40             # 关键词模糊查询保留的结果数（尽量多列相关规范）

# 工程建设行业标准前缀（设计 / 施工全周期）
# 仅保留与房建/市政/交通/水利/电力工程直接相关的行业，避免船舶(CB)/冶金(YB)/
# 医药(JC)等行业的同名产品标准混入关键词模糊结果。
ENG_PREFIXES = (
    "GB", "JGJ", "CJJ", "JG", "TB", "JTG", "JT", "CECS", "SL", "DL", "NB",
    "T/CECS",
)
# 工程建设国家标准编号段：GB 5xxxx（如 GB 50016 建筑设计防火规范、GB/T 51129）
ENG_GB_CORE = re.compile(r"^5\d{4}$")
# 普通 GB 编号（非 5xxxx）不算工程建设标准，防止所有 GB 都被误判
_ENG_PREFIX_NORM = tuple(p.upper().replace("/", "").replace(" ", "")
                         for p in ENG_PREFIXES if p != "GB")
# 工程建设语义关键词（用于无前缀中文名检索时的相关性标注）
ENG_KEYWORDS = (
    "建筑", "工程", "施工", "设计", "结构", "地基", "基础", "混凝土", "砌体",
    "钢结构", "防火", "消防", "道路", "桥梁", "隧道", "铁路", "公路", "市政",
    "城镇", "给排水", "暖通", "电气", "防雷", "抗震", "装饰", "幕墙", "监理",
    "验收", "安全", "勘察", "水利", "电力", "人防", "地下", "装配式", "绿色",
)

# 仅允许请求的官方域名（防 SSRF）；config.json 指定的公网官方域名会并入白名单
DEFAULT_ALLOWED_HOSTS = ("std.samr.gov.cn", "www.ccsn.org.cn")
ALLOWED_HOSTS = DEFAULT_ALLOWED_HOSTS

# 官方来源标注（用于结果可信度：让用户清楚每条数据来自哪个平台）
SOURCE_LABEL = {
    "gb": "全国标准信息公共服务平台 · 国家标准",
    "hb": "全国标准信息公共服务平台 · 行业标准",
    "ccsn": "国家工程建设标准化信息网 · 住建部",
}

# 已知的标准状态取值（用于识别“状态不明”）
_KNOWN_STATES = {
    "现行", "现行有效", "即将实施", "废止", "被代替", "已废止",
    "作废", "有效", "在用", "即将废止", "全部代替", "部分代替",
}
# 视为“非现行”的状态集合（用于状态变化/替代标注）
_NON_CURRENT = {"废止", "被代替", "已废止", "作废", "即将废止", "全部代替", "部分代替"}


def norm_state(s: str) -> str:
    """把各源状态码归一到标准取值；无法识别时返回原值（供前端标“状态待核实”）"""
    v = (s or "").strip()
    table = {
        "现行有效": "现行", "有效": "现行", "在用": "现行",
        "已废止": "废止", "作废": "废止", "被代替": "被代替",
        "全部代替": "被代替", "部分代替": "被代替",
    }
    return table.get(v, v)


def state_known(s: str) -> bool:
    return norm_state(s) in _KNOWN_STATES


def state_is_current(s: str) -> bool:
    n = norm_state(s)
    return n in ("现行", "即将实施")


def now_stamp() -> str:
    """结果可信度：查询时间（本地时间，秒级）"""
    return time.strftime("%Y-%m-%d %H:%M:%S")


def annotate_source(r: dict) -> dict:
    """给单条结果附上官方来源名称与查询时间"""
    r["source"] = SOURCE_LABEL.get(r.get("kind", ""), "官方公开平台")
    r["source_url"] = (
        CCSN + CCSN_HOME_PATH if r.get("kind") == "ccsn"
        else "https://std.samr.gov.cn/"
    )
    r["checked_at"] = now_stamp()
    return r


def check_consistency(results: list[dict]) -> list[str]:
    """跨源一致性核对：同一标准号在不同来源状态不一致 / 状态不明时给出提示。

    返回供用户复核的提示列表，前端会明确展示。
    """
    notes: list[str] = []
    # 按归一化标准号聚合不同来源的状态
    by_code: dict[str, list[tuple[str, str]]] = {}
    for r in results:
        key = _dedup_key(r.get("code", ""))
        if not key:
            continue
        by_code.setdefault(key, []).append(
            (r.get("kind", ""), norm_state(r.get("state", "")))
        )
    for key, pairs in by_code.items():
        states = {s for _, s in pairs if s}
        # 状态不一致（含一方未知另一方已知）
        if len(states) > 1:
            desc = "、".join("%s：%s" % (SOURCE_LABEL.get(k, k), s or "状态不明")
                            for k, s in pairs)
            notes.append("来源状态不一致（%s）：%s。建议打开官方详情复核。" %
                         (key[:24], desc))
        # 状态不明（任一来源无法识别）
        unknown = [k for k, s in pairs if not state_known(s)]
        if unknown and len(states) <= 1:
            notes.append("状态待核实：%s 返回的状态“%s”非标准取值，建议核对官方原文。" %
                         ("、".join(SOURCE_LABEL.get(k, k) for k in unknown),
                          next((s for _, s in pairs if s), "空")))
    return notes


def resource_path(rel: str) -> str:
    """兼容开发运行与 PyInstaller 打包运行"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


def _exe_dir() -> str:
    """打包后为 exe 所在目录，开发时为脚本所在目录"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _log_dir() -> str:
    """打包后写到可执行文件所在目录（而非 _MEIPASS 临时目录），便于排查"""
    return _exe_dir()


def log(msg: str) -> None:
    """windowed 模式下 stdout 可能为 None，安全落盘到日志文件"""
    try:
        with open(os.path.join(_log_dir(), "spec_tool.log"),
                  "a", encoding="utf-8") as f:
            f.write(time.strftime("[%H:%M:%S] ") + str(msg) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 外部地址配置：exe 同目录 config.json，换官网/接口地址无需重打包
# 安全约束：仅 HTTPS 公网域名，拒绝内网/IP/非 443 端口，仍受白名单保护
# ---------------------------------------------------------------------------
_PRIVATE_HOST_RE = re.compile(
    r"^(?:localhost|127\.|10\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.|"
    r"169\.254\.|0\.|::1|fe80:)", re.I)
_IPV4_RE = re.compile(r"^\d+(?:\.\d+){3}$")


def _safe_config_base(raw: object) -> str | None:
    """校验配置中的官网地址，只允许 https + 公网合法域名"""
    if not isinstance(raw, str):
        return None
    try:
        u = urlparse(raw.strip())
    except ValueError:
        return None
    if (u.scheme != "https" or u.username or u.password or u.query
            or u.fragment or u.path not in ("", "/") or u.port not in (None, 443)):
        return None
    host = (u.hostname or "").lower()
    if not host or "." not in host or _PRIVATE_HOST_RE.match(host) or _IPV4_RE.match(host):
        return None
    return "https://" + host


def _safe_config_path(raw: object) -> str | None:
    """校验配置中的接口路径，禁止路径穿越与协议相对 URL"""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s.startswith("/") or "//" in s or "\\" in s or ".." in s or "?" in s or "#" in s:
        return None
    return s


def load_config(create_template: bool = False) -> dict:
    """读取 exe 同目录 config.json，覆盖住建部地址与接口路径；无效项回退默认。"""
    global CCSN, CCSN_API_PATHS, CCSN_HOME_PATH, ALLOWED_HOSTS
    cfg_path = os.path.join(_exe_dir(), "config.json")
    base, paths, home = DEFAULT_CCSN, DEFAULT_CCSN_API_PATHS, DEFAULT_CCSN_HOME
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as f:
                obj = json.load(f)
            if not isinstance(obj, dict):
                raise ValueError("root must be an object")
            b = _safe_config_base(obj.get("ccsn_base", ""))
            if b:
                base = b
            else:
                log("config.json: invalid ccsn_base, fallback to default")
            ps = obj.get("ccsn_api_paths")
            if isinstance(ps, list) and ps:
                valid = [p for p in (_safe_config_path(x) for x in ps) if p]
                if valid:
                    paths = tuple(valid)
            h = _safe_config_path(obj.get("ccsn_home"))
            if h:
                home = h
        except Exception as e:
            log("config.json load failed: %r" % (e,))
    elif create_template:
        try:
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"ccsn_base": base, "ccsn_api_paths": list(paths),
                           "ccsn_home": home}, f, ensure_ascii=False, indent=2)
            log("created default config.json at " + cfg_path)
        except Exception as e:
            log("cannot write config.json: %r" % (e,))
    CCSN = base
    CCSN_API_PATHS = paths
    CCSN_HOME_PATH = home
    hosts = set(DEFAULT_ALLOWED_HOSTS)
    h = urlparse(base).hostname
    if h:
        hosts.add(h.lower())
    ALLOWED_HOSTS = tuple(sorted(hosts))
    return {"path": cfg_path, "base": base, "api_paths": paths,
            "home": home, "allowed_hosts": ALLOWED_HOSTS}


load_config(create_template=False)


# ---------------------------------------------------------------------------
# 查询词解析：提取“纯数字核心”是关键（PDF NO3 的根因）
# ---------------------------------------------------------------------------
PREFIX_RE = re.compile(
    r"(?:T/CECS|GB/T|GB/Z|JGJ/T|JGJ|CJJ/T|CJJ|JG/T|JG|JTG/T|JTG|TB/T|TB|"
    r"JT/T|JT|CECS|SL|DL/T|DL|NB/T|NB|SY/T|SY|SH/T|SH|HG/T|HG|YB/T|YB|"
    r"AQ|GA|RF|GD|CB|MH|JC/T|JC|GB)\s*", re.I)


def normalize_query(text: str) -> tuple[str, str, str]:
    """返回 (查询词, 展示用的原输入, 解析出的标准号前缀)
    策略：有数字编号 → 用纯数字核心检索；否则用中文名检索。
    """
    raw = text.strip()
    # 去掉书名号、空白
    cleaned = raw.replace("《", "").replace("》", "").strip()
    prefix = ""
    pm = PREFIX_RE.search(cleaned)
    if pm:
        prefix = pm.group(0).strip().upper().replace(" ", "")
    # 提取所有数字片段（含小数点），优先非 4 位年份的核心编号
    nums = re.findall(r"\d+(?:\.\d+)*", cleaned)
    core = ""
    for n in nums:
        head = n.split(".")[0]
        # 排除年份（19xx/20xx 且无小数点）
        if "." not in n and len(head) == 4 and head.startswith(("19", "20")):
            continue
        core = n
        break
    if core:
        return core, raw, prefix
    name = re.sub(r"[《》\s]", "", cleaned)
    return name[:MAX_QUERY_LEN], raw, prefix


def split_batch(text: str) -> list[str]:
    """把多行 / 分号 / 逗号分隔的输入拆成多条"""
    parts = re.split(r"[\r\n;；]+", text)
    out: list[str] = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        # 单条内若用逗号分隔编号，也拆开（中文名里一般不含逗号）
        for seg in re.split(r"[,，]", p):
            seg = seg.strip()
            if seg:
                out.append(seg)
    return out[:MAX_BATCH]


def is_engineering(code: str, prefix: str, name: str) -> bool:
    """严格按标准编号标注是否工程建设相关（关键词模糊查询时不靠名称猜测）。

    - GB 5xxxx 段为工程建设国标（GB 50016 等）
    - JGJ/CJJ/TB/JTG 等行业标准为工程建设行标
    - 不使用名称关键词判断：否则“防火膨胀密封件”等产品标准会被误纳。
    """
    c = re.sub(r"[^A-Z0-9]", "", code.upper())   # GB50016-2014 → GB500162014
    m = re.match(r"GB(\d{5})", c)
    if m and ENG_GB_CORE.match(m.group(1)):
        return True
    for p in _ENG_PREFIX_NORM:
        if c.startswith(p):
            return True
    # 用户明确指定了工程建设前缀时，保留其意图
    pu = prefix.upper().replace("/", "").replace(" ", "")
    if pu and pu in _ENG_PREFIX_NORM:
        return True
    return False


_KW_TOKEN_RE = re.compile(r"[\u4e00-\u9fa5]{2,}|[A-Za-z][A-Za-z0-9]*|\d+(?:\.\d+)+")


def keyword_tokens(query: str) -> list[str]:
    """把中文/英文关键词切成可匹配片段，用于模糊相关度评分"""
    toks = [t for t in _KW_TOKEN_RE.findall(query) if len(t) >= 2]
    return toks or [query]


# ---------------------------------------------------------------------------
# 官方接口访问（域名白名单 + 缓存 + 礼貌限速）
# ---------------------------------------------------------------------------
class TTLCache:
    def __init__(self, ttl: int, maxsize: int):
        self.ttl, self.maxsize = ttl, maxsize
        self._d: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()

    def get(self, key: str):
        with self._lock:
            item = self._d.get(key)
            if not item:
                return None
            ts, val = item
            if time.time() - ts > self.ttl:
                self._d.pop(key, None)
                return None
            return val

    def set(self, key: str, val) -> None:
        with self._lock:
            if len(self._d) >= self.maxsize:
                # 删除最早插入的条目（简单近似 LRU）
                oldest = next(iter(self._d), None)
                if oldest:
                    self._d.pop(oldest, None)
            self._d[key] = (time.time(), val)


_cache = TTLCache(CACHE_TTL, CACHE_MAX)
# 限速只保护“发起请求的时刻”，不把网络 IO 串行化：
# 锁内仅记录下一个允许的发起时间，真正的 urlopen 在锁外并发执行。
_rate_lock = threading.Lock()
_next_slot = [0.0]


def _take_slot() -> None:
    """令牌式限速：确保相邻请求的发起间隔 >= POLITE_DELAY，但不阻塞彼此的 IO"""
    with _rate_lock:
        now = time.time()
        slot = max(now, _next_slot[0])
        _next_slot[0] = slot + POLITE_DELAY
    delay = slot - time.time()
    if delay > 0:
        time.sleep(delay)


# 按 host 记录最近一次请求失败类别，用于区分「接口改址」与「源站不可达」
_fetch_errors: dict[str, str] = {}


def _classify_error(e: Exception) -> str:
    """把网络异常归类，避免把源站宕机误报成接口地址变更。"""
    if isinstance(e, HTTPError):
        return "path" if e.code in (400, 401, 403, 404, 405) else "server"
    text = str(e).lower()
    if any(k in text for k in ("refused", "10061", "tunnel", "502", "503", "504",
                               "timed out", "timeout", "unreachable", "dns", "resolve")):
        return "down"
    return "network"


def _fetch(path: str, params: dict, *, post: bool = False,
           base: str = BASE) -> bytes | None:
    """受控地请求官方接口：固定域名 + 固定路径，不接受任意 URL。

    post=False → GET query string；post=True → application/x-www-form-urlencoded。
    """
    host = base.split("/")[2]
    if host not in ALLOWED_HOSTS:          # SSRF 防线
        log("blocked host: " + host)
        return None
    headers = {"User-Agent": UA, "Referer": base + "/"}
    if post:
        url = base + path
        body = urlencode(params).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    else:
        url = base + path + "?" + urlencode(params)
        body = None
    _take_slot()                             # 仅错开发起时刻，IO 不持锁
    try:
        req = Request(url, data=body, headers=headers)
        with urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            data = resp.read()
        _fetch_errors.pop(host, None)
        return data
    except (URLError, HTTPError, TimeoutError, OSError) as e:
        _fetch_errors[host] = _classify_error(e)
        log("fetch error %s -> %s (%s)" % (url.split("?")[0], e, _fetch_errors[host]))
        return None


def _strip_tags(s: str) -> str:
    """去掉官方接口返回的高亮标签（<sacinfo> 等），保证展示与匹配都是纯文本"""
    return re.sub(r"\s+", " ", _TAG_RE.sub("", str(s))).strip()


def query_std(query: str, kind: str, limit: int | None = None) -> list[dict]:
    """查官方列表接口。kind: 'gb' 国标 / 'hb' 行业标准"""
    limit = limit or MAX_ROWS
    ck = "%s|%s|%d" % (kind, query, limit)
    cached = _cache.get(ck)
    if cached is not None:
        return cached
    if kind == "gb":
        data = _fetch("/gb/search/gbQueryPage",
                      {"searchText": query, "pageSize": limit, "pageNumber": 1})
        path = "gbDetailed"
    else:
        data = _fetch("/hb/search/hbPage",
                      {"searchText": query, "pageSize": limit, "pageNumber": 1})
        path = "stdHBDetailed"
    if not data:
        return []
    try:
        obj = json.loads(data.decode("utf-8", "ignore"))
        rows = obj.get("rows") or []
    except (ValueError, AttributeError):
        return []
    result = []
    for r in rows[:limit]:
        code = _strip_tags(r.get("C_STD_CODE", ""))
        name = _strip_tags(r.get("C_C_NAME", ""))
        result.append({
            "id": str(r.get("id", "")),
            "code": code,
            "name": name,
            "state": str(r.get("STATE", "")).strip(),
            "issue": str(r.get("ISSUE_DATE", "")).strip(),
            "act": str(r.get("ACT_DATE", "")).strip(),
            "nature": str(r.get("STD_NATURE", "")).strip(),
            "trade": str(r.get("TRADE_DEPT_FULL", "")).strip(),
            "kind": kind,
            "detail_path": path,
        })
    _cache.set(ck, result)
    return result


# 住建部接口探测状态：path=None 未探测 / "" 全部失败 / 非空=当前可用路径
# reason 记录失败类别（down=不可达，site=整站维护，path=接口改址，server=服务端错误）
_ccsn_state = {"path": None, "reason": "", "failed_at": 0.0}
_ccsn_lock = threading.Lock()


def probe_ccsn_path(force: bool = False) -> str:
    """自动探测可用的住建部接口路径，结果在进程内缓存。

    官方在 2026-12 把 /api/... 迁到 /newweb/api/...；以后若再改路径，
    只需在 CCSN_API_PATHS 追加候选，本函数会自动挑出可用的那个。
    探测失败时记录原因和时间戳，超过 CCSN_RETRY_INTERVAL 自动重探，
    源站恢复后无需重启程序；健康自检可 force=True 立即重探。
    """
    with _ccsn_lock:
        st = _ccsn_state
        if st["path"]:
            return st["path"]
        if (not force and st["path"] == ""
                and time.time() - st["failed_at"] < CCSN_RETRY_INTERVAL):
            return ""
        host = urlparse(CCSN).hostname or "www.ccsn.org.cn"
        _fetch_errors.pop(host, None)
        for p in CCSN_API_PATHS:
            data = _fetch(p, {"gjz": "50016", "pageIndex": 1, "pageSize": 1},
                          post=True, base=CCSN)
            if not data:
                continue
            try:
                obj = json.loads(data.decode("utf-8", "ignore"))
                if isinstance(obj.get("List"), list):
                    st["path"] = p
                    st["reason"] = ""
                    log("ccsn api path -> " + p)
                    return p
            except (ValueError, AttributeError):
                continue
        reason = _fetch_errors.get(host, "unknown")
        if reason == "path":
            # 首页也 404/异常 → 整站维护，而非单个接口迁移
            if _fetch("/", {}, base=CCSN) is None:
                reason = "site"
        st["path"] = ""
        st["reason"] = reason
        st["failed_at"] = time.time()
        log("ccsn api unavailable: reason=%s" % reason)
        return ""


def ccsn_diagnosis() -> str:
    """根据失败原因给出准确提示，不把源站宕机误报为接口地址变更。"""
    reason = _ccsn_state.get("reason", "")
    host = urlparse(CCSN).hostname or "www.ccsn.org.cn"
    if reason in ("down", "server", "network", "site"):
        return ("住建部工程建设库暂不可达（官方源站维护或网络故障，并非接口地址变更），"
                "GB 5xxxx 等工程建设国标可能查不到；程序会每分钟自动重试，"
                "急需核对请访问 %s 或住建部官网。" % host)
    if reason == "path":
        return ("住建部工程建设库接口地址可能已调整（返回 404/405），"
                "GB 5xxxx 等工程建设国标可能查不到；可修改 exe 同目录 config.json 的 "
                "ccsn_api_paths 后重启，或访问 %s 核对官方原文。" % host)
    return ("住建部工程建设库接口暂不可用，GB 5xxxx 等工程建设国标可能查不到；"
            "请稍后重试或访问 %s 核对官方原文。" % host)


def _pick_field(r: dict, *names: str) -> str:
    """字段兼容：官方若改字段名，按候选名依次取值，避免数据源整源失效。"""
    for n in names:
        v = r.get(n)
        if v is not None:
            return str(v).strip()
    return ""


def query_ccsn(query: str, limit: int | None = None) -> list[dict]:
    """查国家工程建设标准化信息网（住建部工程建设国标/行标权威源）。

    工程建设国家标准（GB 5xxxx，如 GB 50016 建筑设计防火规范）不纳入
    std.samr.gov.cn，官方指定到此库查询。接口为 POST 表单，返回 JSON。
    路径自动探测 + 字段多候选兼容，降低官方改接口带来的影响。
    """
    limit = limit or MAX_ROWS
    ck = "ccsn|%s|%d" % (query, limit)
    cached = _cache.get(ck)
    if cached is not None:
        return cached
    path = probe_ccsn_path()
    if not path:
        return []
    data = _fetch(path, {"gjz": query, "pageIndex": 1, "pageSize": limit},
                  post=True, base=CCSN)
    if not data:
        return []
    try:
        obj = json.loads(data.decode("utf-8", "ignore"))
        rows = obj.get("List") or []
    except (ValueError, AttributeError):
        return []
    result = []
    for r in rows[:limit]:
        code = _pick_field(r, "StandardCode", "stdCode", "code", "StandardNo")
        rep = _pick_field(r, "ReplaceStandardCode", "replaceStandardCode", "ReplaceCode")
        result.append({
            "id": _pick_field(r, "Guid", "guid", "ID"),
            "code": code,
            "name": _pick_field(r, "StandardCNName", "StandardName", "CNName", "name"),
            "state": _pick_field(r, "StandardState", "state", "Status"),
            "issue": _pick_field(r, "PublishDate", "publishDate", "IssueDate")[:10],
            "act": _pick_field(r, "PerformDate", "performDate", "ActDate")[:10],
            "abolish": _pick_field(r, "AbolishDate", "abolishDate")[:10],
            "replaces": [x for x in [rep] if x],
            "nature": "工程建设标准",
            "trade": _pick_field(r, "AreaOrTrade", "areaOrTrade", "Trade"),
            "kind": "ccsn",
            "detail_path": "ccsn",
            "engineering": True,
        })
    _cache.set(ck, result)
    return result


_TAG_RE = re.compile(r"<[^>]+>")
_REPLACED_RE = re.compile(
    r"repledDiv.*?</div>\s*</div>", re.S)   # 被替代面板（粗略边界，后面再收敛）
_LINK_RE = re.compile(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.S | re.I)


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", _TAG_RE.sub("", s)).strip()


def fetch_replacement(kind: str, sid: str) -> dict:
    """请求详情页，解析“被谁替代 / 代替了谁 / 废止日期”"""
    if not sid:
        return {}
    ck = "detail|%s|%s" % (kind, sid)
    cached = _cache.get(ck)
    if cached is not None:
        return cached
    path = "/gb/search/gbDetailed" if kind == "gb" else "/hb/search/stdHBDetailed"
    data = _fetch(path, {"id": sid})
    if not data:
        return {}
    html = data.decode("utf-8", "ignore")
    info: dict[str, object] = {"replaced_by": [], "replaces": [], "abolish": ""}

    # 现行状态 / 废止日期（详情页基础信息）
    m = re.search(r"废止日期</dt>\s*<dd[^>]*>(.*?)</dd>", html, re.S)
    if m:
        info["abolish"] = _clean(m.group(1))

    # “被以下标准替代”面板：绿色 panel-success 内的 repledDiv
    sec = re.search(r"被以下标准替代(.*?)(?:</div>\s*</div>\s*</div>|$)", html, re.S)
    if sec:
        for href, text in _LINK_RE.findall(sec.group(1))[:5]:
            code = _clean(text)
            if code:
                info["replaced_by"].append({"code": code, "id": re.search(r"id=([0-9A-Fa-f]+)", href).group(1) if re.search(r"id=([0-9A-Fa-f]+)", href) else ""})
    sec = re.search(r"代替了以下标准(.*?)(?:</div>\s*</div>\s*</div>|$)", html, re.S)
    if sec:
        for href, text in _LINK_RE.findall(sec.group(1))[:5]:
            code = _clean(text)
            if code:
                info["replaces"].append(code)
    _cache.set(ck, info)
    return info


def _dedup_key(code: str) -> str:
    """标准号归一化去重键：GB 50016-2014 / GB50016-2014（2018年版）视为同一标准"""
    c = re.sub(r"[（(]\d{4}年版[）)]", "", code)
    return re.sub(r"[^A-Za-z0-9]", "", c).upper()


def _query_one(raw: str, only_eng: bool) -> dict:
    """查询单条输入；自动识别「编号查询」与「关键词模糊查询」两种模式。

    纯数字编号 → 编号模式（保留原有精确匹配排序，避免 JGJ 3 的短核心噪声）；
    中文/英文词 → 关键词模式（三源模糊检索，按工程建设 + 名称相关度排序）。
    """
    query, display, prefix = normalize_query(raw)
    if not query:
        return {"input": display, "error": "未识别到有效标准号或名称", "results": []}

    kw_mode = bool(re.search(r"[\u4e00-\u9fa5A-Za-z]", query))
    limit = MAX_ROWS_KW if kw_mode else MAX_ROWS
    toks = keyword_tokens(query) if kw_mode else []
    # 精准度：用户显式写出的年份（如 GB 50016-2014 的 2014）用于版本精确匹配，
    # 避免“输入旧版却返回最新版”或反之。
    want_year = ""
    if not kw_mode:
        ys = re.findall(r"(?:19|20)\d{2}", display)
        if ys:
            want_year = ys[-1]

    # ---- 构造各源检索词 ----
    hb_q = query
    if not kw_mode and prefix and prefix.upper() not in ("GB", "GB/T", "GB/Z") \
            and len(query) <= 4 and re.fullmatch(r"\d+(?:\.\d+)?", query):
        hb_q = prefix + " " + query
    ccsn_q = ""
    pu = prefix.upper().replace("/", "").replace(" ", "")
    if kw_mode:
        ccsn_q = query                       # 关键词直接用住建部权威库模糊检索
    elif ENG_GB_CORE.match(query):
        ccsn_q = query
    elif pu in ("JGJ", "CJJ", "JG", "TB", "JTG", "JT", "CECS", "JGJT", "CJJT") \
            and re.fullmatch(r"\d+(?:\.\d+)?", query):
        ccsn_q = pu.replace("T", "") + query
    elif any(k in query for k in ENG_KEYWORDS) or prefix.upper().startswith("GB"):
        ccsn_q = query

    # ---- 三路官方源并发 ----
    jobs = [("gb", lambda: query_std(query, "gb", limit)),
            ("hb", lambda: query_std(hb_q, "hb", limit))]
    if ccsn_q:
        jobs.append(("ccsn", lambda: query_ccsn(ccsn_q, limit)))
    found: list[dict] = []
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        futures = [ex.submit(fn) for _, fn in jobs]
        for fut in futures:
            try:
                found.extend(fut.result())
            except Exception as e:            # 单源失败不影响其他源
                log("source query failed: %r" % e)

    # ---- 排序（精准度增强：年份完全匹配 > 编号前缀 > 现行） ----
    pu_cmp = pu.replace("T", "")
    expect = (pu_cmp + query) if (pu_cmp and re.fullmatch(r"\d+(?:\.\d+)?", query)) else query
    cur = ("现行", "现行有效")

    def code_year(code: str) -> str:
        m = re.search(r"(?:19|20)\d{2}", code)
        return m.group(0) if m else ""

    if kw_mode:
        # 关键词模式：工程建设优先 → 名称精确包含 → 关键词位置靠前 → 现行优先
        def rank(r: dict):
            name = r.get("name", "")
            eng = r.get("engineering") or is_engineering(r["code"], prefix, name)
            g = 0 if eng else 1
            if name == query:
                nr = 0
            elif query in name:
                nr = 1
            elif any(t in name for t in toks):
                nr = 2
            else:
                nr = 3
            positions = [name.find(query)] + [name.find(t) for t in toks]
            positions = [p for p in positions if p >= 0] or [99]
            return (g, nr, min(min(positions), 30), r["state"] not in cur)
    else:
        # 编号模式：年份精确匹配 > 编号精确/前缀 > 现行优先
        def rank(r: dict):
            code = re.sub(r"[\s/]", "", r["code"]).upper()
            exp = re.sub(r"[\s/]", "", expect).upper()
            digits = re.sub(r"\D", "", code)
            core = re.sub(r"\D", "", query)
            # 用户给了年份：版本对上优先（最精准信号）
            y = 0 if (want_year and code_year(r["code"]) == want_year) else (1 if want_year else 0)
            if exp and code.startswith(exp):
                score = 0
            elif core and len(core) >= 2 and core in digits:
                score = 1
            else:
                score = 2
            if query in r.get("name", ""):
                score = min(score, 1)
            return (y, score, r["state"] not in cur)

    found.sort(key=rank)
    exp_cmp = re.sub(r"[\s/]", "", expect).upper()
    seen: set[str] = set()
    results = []
    for r in found:
        key = _dedup_key(r["code"])
        if key in seen:
            continue
        seen.add(key)
        eng = r.get("engineering") or is_engineering(r["code"], prefix, r["name"])
        if only_eng and not eng:
            continue
        r["engineering"] = eng
        # 匹配强度：精确（编号/年份对上）/ 相关（编号片段或名称命中）/ 泛化（关键词相关）
        code_cmp = re.sub(r"[\s/]", "", r["code"]).upper()
        if not kw_mode and exp_cmp and code_cmp.startswith(exp_cmp) \
                and (not want_year or code_year(r["code"]) == want_year):
            r["match"] = "精确"
        elif not kw_mode and r.get("name") and query in r["name"]:
            r["match"] = "相关"
        else:
            r["match"] = "相关" if kw_mode else "泛化"
        results.append(r)
        if len(results) >= limit:
            break

    # ---- 详情页（替代关系）并发；限流保护：最多查 8 条，避免关键词模式请求风暴 ----
    detail_rows = [r for r in results[:8]
                   if not state_is_current(r["state"]) and r["kind"] != "ccsn"]
    if detail_rows:
        with ThreadPoolExecutor(max_workers=min(len(detail_rows), 4)) as ex:
            future_map = {ex.submit(fetch_replacement, r["kind"], r["id"]): r
                          for r in detail_rows}
            for fut, r in future_map.items():
                try:
                    rep = fut.result()
                    r.update({k: v for k, v in rep.items() if v})
                except Exception as e:
                    log("detail failed: %r" % e)

    # ---- 可信度标注：官方来源 + 查询时间 + 状态归一化 + 逐条标记 ----
    for r in results:
        annotate_source(r)
        r["state_norm"] = norm_state(r.get("state", ""))
        flags: list[str] = []
        if not state_known(r.get("state", "")):
            flags.append("状态待核实")
        if r.get("state_norm") in _NON_CURRENT or r.get("abolish"):
            flags.append("状态变化")
        if r.get("replaced_by"):
            flags.append("已被替代")
        if r.get("replaces"):
            flags.append("替代旧标准")
        if r.get("source") == SOURCE_LABEL["ccsn"]:
            flags.append("住建部工程建设库")
        r["flags"] = flags

    notes = check_consistency(results)
    # 住建部源不可用时按真实原因提示，避免误判为“接口改址”或“没有该标准”
    if ccsn_q and not _ccsn_state["path"]:
        notes = list(notes) + [ccsn_diagnosis()]
    # 编号模式：若没有任何“精确/相关”命中（全是泛化），明确提示未精确找到，
    # 避免用户把模糊结果误当成目标标准。
    low_conf = False
    if not kw_mode and results and all(r.get("match") == "泛化" for r in results):
        low_conf = True
        notes = list(notes) + [
            "未精确找到“%s”：以下仅为编号片段相近的候选，请核对编号或改用关键词查询。" % display
        ]
    return {"input": display, "query": query,
            "mode": "keyword" if kw_mode else "code",
            "found": bool(results), "low_confidence": low_conf, "notes": notes,
            "results": results}


def run_query(raw_text: str, only_eng: bool) -> dict:
    items = split_batch(raw_text)
    if not items:
        return {"items": [], "count": 0}
    # 多条输入并发，整体并发度受 _take_slot 的限速保护，不会压垮官方接口
    with ThreadPoolExecutor(max_workers=min(len(items), 4)) as ex:
        out = list(ex.map(lambda s: _query_one(s, only_eng), items))
    return {"items": out, "count": len(out)}


# ---------------------------------------------------------------------------
# 数据源健康自检：前端启动时展示，接口被改/宕机第一时间可见
# ---------------------------------------------------------------------------
_health_cache = TTLCache(60, 4)


def check_sources() -> dict:
    """轻量探测三个官方源是否可用；结果缓存 60 秒，避免频繁打扰官方接口。"""
    cached = _health_cache.get("all")
    if cached is not None:
        return cached
    probes = {
        "gb": lambda: bool(query_std("1499.1", "gb", 1)),
        "hb": lambda: bool(query_std("JGJ 3", "hb", 1)),
        "ccsn": lambda: bool(probe_ccsn_path(force=True)),
    }
    status: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=len(probes)) as ex:
        futs = {ex.submit(fn): name for name, fn in probes.items()}
        for fut, name in futs.items():
            try:
                ok = bool(fut.result())
            except Exception as e:
                log("health probe %s failed: %r" % (name, e))
                ok = False
            status[name] = {"ok": ok}
    labels = {
        "gb": "全国标准信息公共服务平台 · 国家标准",
        "hb": "全国标准信息公共服务平台 · 行业标准",
        "ccsn": "国家工程建设标准化信息网 · 住建部",
    }
    for k, v in status.items():
        v["name"] = labels[k]
        v["note"] = "正常" if v["ok"] else (
            ccsn_diagnosis() if k == "ccsn" else "接口暂不可用")
    status["ccsn"]["path"] = _ccsn_state["path"]
    status["ccsn"]["reason"] = _ccsn_state["reason"]
    result = {
        "ok": all(v["ok"] for v in status.values()),
        "sources": status,
        "checked_at": now_stamp(),
    }
    _health_cache.set("all", result)
    return result


# ---------------------------------------------------------------------------
# 批量导入：CSV / XLSX（纯标准库解析，无第三方依赖）
# ---------------------------------------------------------------------------
def _decode_text(data: bytes) -> str:
    """CSV 文本解码：优先 UTF-8 BOM，回退 GBK（国内 Excel 常见）"""
    for enc in ("utf-8-sig", "gbk", "utf-8"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "ignore")


def _read_xlsx(data: bytes) -> list[list[str]]:
    """从 .xlsx 读取首个工作表所有单元格文本（zipfile + ElementTree）。

    只取文本，不解析样式/公式；对公式单元格取其缓存值 <v>。
    """
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        # 共享字符串表
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root:
                shared.append("".join(t.text or "" for t in si.iter()
                                      if t.tag.endswith("}t")))
        # 定位第一个工作表
        sheet = "xl/worksheets/sheet1.xml"
        if sheet not in names:
            cands = sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
            if not cands:
                return []
            sheet = cands[0]
        root = ET.fromstring(z.read(sheet))
        rows: list[list[str]] = []
        for row in root.iter():
            if not row.tag.endswith("}row"):
                continue
            cells: list[str] = []
            for c in row:
                if not c.tag.endswith("}c"):
                    continue
                ctype = c.get("t", "")
                val = ""
                if ctype == "inlineStr":
                    val = "".join(t.text or "" for t in c.iter() if t.tag.endswith("}t"))
                else:
                    v = next((x for x in c if x.tag.endswith("}v")), None)
                    raw = (v.text or "") if v is not None else ""
                    if ctype == "s":
                        try:
                            val = shared[int(raw)]
                        except (ValueError, IndexError):
                            val = raw
                    else:
                        val = raw
                cells.append(val.strip())
            if any(cells):
                rows.append(cells)
        return rows


def parse_import(filename: str, data: bytes) -> tuple[list[str], str]:
    """解析上传的 Excel/CSV，抽取每行第一条非空文本作为查询项。

    返回 (查询项列表, 提示信息)。会跳过表头行，并限制行数防滥用。
    """
    fn = (filename or "").lower()
    if fn.endswith((".xlsx", ".xlsm")):
        if len(data) > MAX_IMPORT_BYTES:
            raise ValueError("文件过大（上限 4MB）")
        rows = _read_xlsx(data)
    elif fn.endswith((".csv", ".txt")):
        if len(data) > MAX_IMPORT_BYTES:
            raise ValueError("文件过大（上限 4MB）")
        rows = list(csv.reader(io.StringIO(_decode_text(data))))
    else:
        raise ValueError("仅支持 .xlsx / .csv / .txt 文件")

    header_words = ("标准号", "规范编号", "编号", "标准编号", "标准名称", "规范名称",
                    "名称", "序号", "code", "standard", "name", "no", "序号", "index")

    def looks_like_code(s: str) -> bool:
        return bool(re.search(r"[A-Za-z]{2,}\s*\d|[\u4e00-\u9fa5]{2,}|\d{3,}", s))

    # 选列：优先“表头命中关键词”的列，其次“标准号特征命中最多”的列。
    # 避免把第一列“序号/1,2,3”误当成标准编号。
    width = max((len(r) for r in rows), default=0)
    header_hint = [-1] * width
    for cells in rows[:3]:
        for i, c in enumerate(cells):
            lv = (c or "").strip().lower()
            if lv and any(w in lv for w in header_words):
                # “名称/序号”权重低，“编号/code”权重高
                header_hint[i] += 2 if any(w in lv for w in
                                          ("编号", "code", "标准号", "standard")) else 1
    col_score = [0] * width
    for cells in rows:
        for i, c in enumerate(cells):
            if c and looks_like_code(c.strip()):
                col_score[i] += 1
    pick = -1
    if any(h > 0 for h in header_hint):
        # 在表头命中的列里选数据特征分最高的
        cand = [i for i, h in enumerate(header_hint) if h > 0]
        pick = max(cand, key=lambda i: (col_score[i], header_hint[i]))
    elif width:
        pick = max(range(width), key=lambda i: col_score[i])

    out: list[str] = []
    for cells in rows:
        if pick >= 0 and pick < len(cells):
            val = (cells[pick] or "").strip()
        else:
            val = next((c.strip() for c in cells if c and c.strip()), "")
        if not val:
            continue
        if len(out) == 0 and any(w in val.lower() for w in header_words) and len(val) < 20:
            continue
        out.append(val[:MAX_QUERY_LEN])
        if len(out) >= MAX_IMPORT_ROWS:
            break
    note = ""
    if len(rows) > MAX_IMPORT_ROWS:
        note = "文件共 %d 行，仅导入前 %d 条" % (len(rows), MAX_IMPORT_ROWS)
    return out, note


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------
TOKEN = secrets.token_urlsafe(24)
_serving_port = [8765]          # main() 启动时写入实际监听端口


class Handler(BaseHTTPRequestHandler):
    server_version = "SpecQuery/1.0"

    def _host_ok(self) -> bool:
        """防 DNS rebinding / 跨源本地端口探测：校验 Host 头必须是回环地址。
        浏览器跨域请求会带真实 Host，恶意站点无法伪造为 127.0.0.1。"""
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        return host in ("127.0.0.1", "localhost", "::1")

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # 本地工具：禁止被外部页面嵌入
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if not self._host_ok():
            self._send(403, b"forbidden host", "text/plain; charset=utf-8")
            return
        if self.path == "/" or self.path.startswith("/index.html"):
            try:
                with open(resource_path("index.html"), "r", encoding="utf-8") as f:
                    html = f.read()
            except OSError:
                html = "<h3>前端资源缺失</h3>"
            html = html.replace("__CSRF_TOKEN__", TOKEN)
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/api/health":
            self._send(200, json.dumps(check_sources(), ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self):
        if not self._host_ok():
            self._send(403, b'{"error":"forbidden host"}', "application/json; charset=utf-8")
            return
        if self.path not in ("/api/query", "/api/import"):
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        # 校验 CSRF token（防恶意站点调用本地服务）
        token = self.headers.get("X-Token", "")
        if token != TOKEN:
            self._send(403, b'{"error":"forbidden"}', "application/json; charset=utf-8")
            return
        # 校验 Content-Type：只接受 JSON，避免跨站表单提交触发查询
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._send(415, b'{"error":"unsupported media type"}',
                       "application/json; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        # 导入接口需容纳 base64 编码的文件（约 1.33 倍），放宽上限但仍设硬边界
        max_len = MAX_IMPORT_BYTES * 2 if self.path == "/api/import" else 20000
        if length <= 0 or length > max_len:
            self._send(413, b'{"error":"payload too large"}', "application/json; charset=utf-8")
            return
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8", "ignore"))
        except ValueError:
            self._send(400, b'{"error":"bad json"}', "application/json; charset=utf-8")
            return

        if self.path == "/api/import":
            self._handle_import(data)
            return

        text = str(data.get("text", ""))[:4000]
        only_eng = bool(data.get("only_eng", True))
        try:
            resp = run_query(text, only_eng)
            self._send(200, json.dumps(resp, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
        except Exception as e:                  # 兜底，避免服务崩溃
            log("query exception: %r" % e)
            self._send(500, b'{"error":"internal"}', "application/json; charset=utf-8")

    def _handle_import(self, data: dict) -> None:
        """处理批量导入：接收 base64 文件，返回抽取出的查询项列表"""
        try:
            filename = str(data.get("filename", ""))
            raw = base64.b64decode(str(data.get("content", "")), validate=True)
            if len(raw) > MAX_IMPORT_BYTES:
                raise ValueError("文件过大（上限 4MB）")
            # 解压炸弹防护：xlsx 解压后总大小不得超过 32MB
            if filename.lower().endswith((".xlsx", ".xlsm")):
                with zipfile.ZipFile(io.BytesIO(raw)) as z:
                    total = sum(i.file_size for i in z.infolist())
                    if total > 32 * 1024 * 1024:
                        raise ValueError("压缩内容异常，已拒绝")
            items, note = parse_import(filename, raw)
            resp = {"items": items, "count": len(items), "note": note}
            self._send(200, json.dumps(resp, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
        except (ValueError, OSError, zipfile.BadZipFile, ET.ParseError) as e:
            log("import error: %r" % e)
            self._send(400, json.dumps({"error": str(e)[:120]}, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
        except Exception as e:                  # 兜底
            log("import exception: %r" % e)
            self._send(500, b'{"error":"internal"}', "application/json; charset=utf-8")

    def log_message(self, fmt, *args):
        pass                                    # 静默，避免 windowed 模式输出问题


def pick_port(start: int) -> int:
    for p in range(start, start + 20):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    return start


def main() -> None:
    cfg = load_config(create_template=True)
    log("config -> base=%s paths=%s" % (cfg["base"], cfg["api_paths"]))
    port = pick_port(8765)
    _serving_port[0] = port
    # 仅绑定回环地址：局域网内其他机器无法访问本地服务
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d/" % port
    log("server started at " + url)
    try:
        webbrowser.open(url)                    # 打开固定本地 URL，无 shell 注入
    except Exception:
        pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
