# -*- coding: utf-8 -*-
"""
官方接口自检脚本 —— 一键验证所有数据源是否可用、字段是否变化。

用法：
    python check_sources.py

用途：
    官方接口由对方控制，无法阻止其调整。若某天查询异常，先跑本脚本，
    可快速判断是「网络不通」「接口路径改了」还是「返回字段改名」。
    本脚本只读公开接口，不修改任何本地数据。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server as cfg   # 只读复用 server.py 的 config.json 加载与安全校验

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TIMEOUT = 18
OK = "[ OK ]"
BAD = "[FAIL]"


def fetch(url: str, params: dict | None = None, *, post: bool = False):
    """返回 (http_status, body_bytes, error_text)"""
    p = urllib.parse.urlparse(url)
    headers = {"User-Agent": UA, "Referer": "%s://%s/" % (p.scheme, p.netloc)}
    data = None
    if params is not None:
        if post:
            data = urllib.parse.urlencode(params).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            url += "?" + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read(), ""
    except urllib.error.HTTPError as e:
        return e.code, b"", "HTTP %s" % e.code
    except Exception as e:
        return 0, b"", repr(e)


def check_json(name: str, url: str, params: dict, fields: tuple,
               *, post: bool = False, list_key: str = "rows") -> bool:
    code, body, err = fetch(url, params, post=post)
    if code != 200:
        detail = err or "非 200"
        if code == 0 and "502" in detail:
            detail += "（代理网关拦截，源站可能不可达）"
        elif code == 0 and any(k in detail.lower() for k in ("refused", "10061")):
            detail += "（源站拒绝连接，疑似维护/宕机）"
        print("%s %-26s %s" % (BAD, name, detail))
        return False
    try:
        obj = json.loads(body.decode("utf-8", "ignore"))
        rows = obj.get(list_key) or []
    except Exception as e:
        print("%s %-26s 解析失败：%r" % (BAD, name, e))
        return False
    if not rows:
        print("%s %-26s HTTP 200 但无数据（可能是检索词无匹配，需人工确认）" % (BAD, name))
        return False
    missing = [f for f in fields if f not in rows[0]]
    if missing:
        print("%s %-26s 字段缺失：%s" % (BAD, name, ", ".join(missing)))
        return False
    sample = str(rows[0].get(fields[0], ""))[:52]
    print("%s %-26s %d 条 · 字段齐全 · 样例：%s" % (OK, name, len(rows), sample))
    return True


def main() -> None:
    print("=" * 70)
    print("官方接口自检 · %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    print("住建部地址：%s" % cfg.CCSN)
    print("接口路径：%s" % ", ".join(cfg.CCSN_API_PATHS))
    print("=" * 70)

    results = {}
    results["国标检索"] = check_json(
        "gbQueryPage", "https://std.samr.gov.cn/gb/search/gbQueryPage",
        {"searchText": "1499.1", "pageSize": 3, "pageNumber": 1},
        ("id", "C_STD_CODE", "C_C_NAME", "STATE"))
    results["行标检索"] = check_json(
        "hbPage", "https://std.samr.gov.cn/hb/search/hbPage",
        {"searchText": "JGJ 3", "pageSize": 3, "pageNumber": 1},
        ("id", "C_STD_CODE", "C_C_NAME", "STATE"))

    # 住建部：按 config.json 中的候选路径逐个探测
    ccsn_fields = ("Guid", "StandardCode", "StandardCNName", "StandardState",
                   "PublishDate", "PerformDate")
    ccsn_ok = False
    for p in cfg.CCSN_API_PATHS:
        if check_json("住建部 " + p, cfg.CCSN + p,
                      {"gjz": "50016", "pageIndex": 1, "pageSize": 2},
                      ccsn_fields, post=True, list_key="List"):
            ccsn_ok = True
            break
    results["住建部工程建设库"] = ccsn_ok
    old_path = "/api/StandardQuery.assx/queryStandard"
    if old_path not in cfg.CCSN_API_PATHS:
        old_code, _, _ = fetch(cfg.CCSN + old_path,
                               {"gjz": "50016", "pageIndex": 1, "pageSize": 2}, post=True)
        print("%s %-26s %s" % ("[INFO]" if old_code == 404 else BAD,
                               "住建部 /api（旧路径）",
                               "404（已废弃，符合预期）" if old_code == 404
                               else "HTTP %s（需人工确认）" % old_code))

    print("-" * 70)
    if not ccsn_ok:
        ccsn_code, _, ccsn_err = fetch(cfg.CCSN + cfg.CCSN_API_PATHS[0],
                                       {"gjz": "50016", "pageIndex": 1, "pageSize": 1}, post=True)
        home_code, _, home_err = fetch(cfg.CCSN + "/")
        if home_code != 200 and ccsn_code in (404, 405):
            print("诊断：官方站点整站异常（首页 HTTP %s，接口 HTTP %s），" % (home_code, ccsn_code))
            print("      属维护或上游服务未就绪，并非接口地址变更；程序每分钟自动重试，无需改代码。")
        elif ccsn_code in (404, 405):
            print("诊断：首页正常但接口返回 HTTP %s，地址或请求方式可能已调整。" % ccsn_code)
            print("      到官网抓包确认新路径，写入 config.json 的 ccsn_api_paths 后重启即可。")
        elif ccsn_code == 0:
            print("诊断：源站不可达（%s），属官方站点维护或网络故障，" % ccsn_err)
            print("      并非接口地址变更；程序每分钟自动重试，无需改代码或重启。")
        else:
            print("诊断：住建部源返回 HTTP %s，请稍后重试或访问官网核对。" % ccsn_code)

    # 详情页只验可达性与关键标记
    code, b, err = fetch("https://std.samr.gov.cn/gb/search/gbDetailed",
                         {"id": "1BD5B9878E592FCEE06397BE0A0A10CC"})
    html = b.decode("utf-8", "ignore")
    detail_ok = code == 200 and "代替了以下标准" in html
    print("%s %-26s %s" % (OK if detail_ok else BAD, "国标详情页/替代关系",
                           "可达且标记存在" if detail_ok else (err or "页面结构可能变化")))

    code, b, err = fetch("https://cdn.jsdelivr.net/npm/tesseract.js@5/dist/tesseract.min.js")
    print("%s %-26s %s" % (OK if code == 200 else BAD, "OCR 组件 CDN",
                           "可达" if code == 200 else (err or "不可达")))

    print("-" * 70)
    bad = [k for k, v in results.items() if not v]
    print("结论：%s" % ("全部通过" if not bad and detail_ok else
                        "需关注 → " + "、".join(bad + ([] if detail_ok else ["详情页"]))))
    print("说明：本脚本只做只读探测；结果以官方平台实际页面为准。")


if __name__ == "__main__":
    main()
