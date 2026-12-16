# -*- coding: utf-8 -*-
"""用 CDP 驱动真实浏览器，验证 v1.1 可信度 UI 与核对摘要渲染"""
import base64, json, time, urllib.request
import websocket

PORT = 9444
URL = "http://127.0.0.1:8765/"
OUT = r"C:/Users/SU/WorkBuddy/2026-12-15-15-47-41/spec_tool/v11_verify.png"

def http_json(path):
    with urllib.request.urlopen("http://127.0.0.1:%d%s" % (PORT, path), timeout=5) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))

def main():
    tabs = [t for t in http_json("/json") if t.get("type") == "page"]
    tab = [t for t in tabs if "8765" in t.get("url", "")] or tabs
    ws = websocket.create_connection(tab[0]["webSocketDebuggerUrl"], timeout=60)
    seq = [0]

    def cmd(method, params=None):
        seq[0] += 1
        mid = seq[0]
        ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("method") == "Runtime.exceptionThrown":
                d = msg["params"]["exceptionDetails"]
                print("JS_ERROR:", d.get("text"), d.get("exception", {}).get("description", "")[:150])
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return msg.get("result", {})

    cmd("Page.enable"); cmd("Runtime.enable")
    cmd("Page.navigate", {"url": URL})
    time.sleep(2)

    def js(expr):
        return cmd("Runtime.evaluate", {"expression": expr, "returnByValue": True}).get("result", {}).get("value")

    # 查询一条编号 + 一条未找到，验证可信度与警示
    js("document.getElementById('input').value='GB 50016-2014\\n不存在的标准XYZ123';"
       "document.getElementById('btnQuery').click();'ok'")

    for i in range(180):
        st = js("({cards:document.querySelectorAll('#results .card').length,"
                "btn:document.getElementById('btnQuery').textContent})")
        if st and st.get("cards", 0) > 0 and st.get("btn") == "开始查询":
            break
        time.sleep(0.5)

    checks = {
        "stat": js("document.getElementById('stat').textContent"),
        "summary": js("document.getElementById('summary').textContent.trim()"),
        "src_count": js("document.querySelectorAll('#results .card .src').length"),
        "match_badges": js("Array.from(document.querySelectorAll('#results .card .b-gray'))"
                           ".map(function(e){return e.textContent}).slice(0,6).join(' | ')"),
        "notices": js("Array.from(document.querySelectorAll('#results .notice'))"
                      ".map(function(e){return e.textContent}).join(' || ')"),
        "first_src": js("document.querySelector('#results .card .src') ? "
                        "document.querySelector('#results .card .src').textContent : ''"),
        "export_btn": js("!!document.getElementById('btnExportCsv')"),
        "import_btn": js("!!document.getElementById('btnImport')"),
        "disclaimer": js("document.body.textContent.indexOf('正式采用前请务必打开官方详情核对原文')>=0"),
    }
    for k, v in checks.items():
        print("%s: %s" % (k, v))

    h = int(cmd("Page.getLayoutMetrics").get("cssContentSize", {}).get("height", 1200))
    cmd("Emulation.setDeviceMetricsOverride", {"width": 1280, "height": min(h + 60, 5000),
                                               "deviceScaleFactor": 1, "mobile": False})
    time.sleep(0.8)
    shot = cmd("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True})
    with open(OUT, "wb") as f:
        f.write(base64.b64decode(shot["data"]))
    print("saved:", OUT)
    ws.close()

if __name__ == "__main__":
    main()
