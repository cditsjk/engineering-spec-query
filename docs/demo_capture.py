# -*- coding: utf-8 -*-
"""驱动已启动的 Edge，实际跑关键词查询并截图（干净会话，不改页面 fetch）"""
import base64, json, os, time, urllib.request
import websocket

OUT = r"C:/Users/SU/WorkBuddy/2026-12-15-15-47-41/spec_tool/demo_result.png"
PORT = 9444
URL = "http://127.0.0.1:8765/"


def http_json(path):
    with urllib.request.urlopen("http://127.0.0.1:%d%s" % (PORT, path), timeout=5) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def main():
    tabs = [t for t in http_json("/json") if t.get("type") == "page"]
    tab = [t for t in tabs if "8765" in t.get("url", "")] or tabs
    ws = websocket.create_connection(tab[0]["webSocketDebuggerUrl"], timeout=40)
    seq = [0]

    def cmd(method, params=None):
        seq[0] += 1
        mid = seq[0]
        ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("method") == "Runtime.exceptionThrown":
                det = msg["params"]["exceptionDetails"]
                print("JS_ERROR:", det.get("text"),
                      det.get("exception", {}).get("description", "")[:200])
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return msg.get("result", {})

    cmd("Page.enable")
    cmd("Runtime.enable")
    # 重新加载干净页面
    cmd("Page.navigate", {"url": URL})
    time.sleep(2)

    def js(expr, awaitp=False):
        r = cmd("Runtime.evaluate", {"expression": expr, "returnByValue": True,
                                     "awaitPromise": awaitp})
        return r.get("result", {}).get("value")

    print("title:", js("document.title"))
    print("handler bound:", js("typeof document.getElementById('btnQuery').onclick"))
    # 填入关键词 + 点击
    js("document.getElementById('input').value='防火\\n钢结构设计\\n抗震设计';"
       "document.getElementById('onlyEng').checked=true;"
       "document.getElementById('btnQuery').click();'clicked'")
    print("after click:", js("document.getElementById('btnQuery').textContent"))

    # 等待结果卡片出现（最多 90s）
    stat = None
    for i in range(180):
        st = js("({cards:document.querySelectorAll('#results .card').length,"
                "btn:document.getElementById('btnQuery').textContent,"
                "panel:!document.getElementById('resultPanel').hidden,"
                "stat:document.getElementById('stat').textContent})")
        if i % 20 == 0:
            print("wait", i, st)
        if st and st.get("cards", 0) > 0:
            stat = st
            break
        time.sleep(0.5)

    summary = js("document.getElementById('stat').textContent")
    first = js("document.querySelector('#results .card .code') ? "
               "document.querySelector('#results .card .code').textContent : ''")
    bad = js("Array.from(document.querySelectorAll('#results .card .name'))"
             ".filter(function(e){return e.textContent.indexOf('<sacinfo>')>=0}).length")
    modes = js("Array.from(document.querySelectorAll('#results .qtitle .b-eng'))"
               ".map(function(e){return e.textContent}).join(',')")
    print("RESULT stat=%r first=%r leftover_tags=%s modes=%r" %
          (summary, first, bad, modes))

    metrics = cmd("Page.getLayoutMetrics")
    cs = metrics.get("cssContentSize", {})
    h = int(cs.get("height", 1400))
    cmd("Emulation.setDeviceMetricsOverride", {
        "width": 1280, "height": min(h + 60, 6000),
        "deviceScaleFactor": 1, "mobile": False})
    time.sleep(0.8)
    shot = cmd("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True})
    with open(OUT, "wb") as f:
        f.write(base64.b64decode(shot["data"]))
    print("saved:", OUT, os.path.getsize(OUT), "bytes")
    ws.close()


if __name__ == "__main__":
    main()
