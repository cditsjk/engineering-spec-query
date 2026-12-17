package com.cditsjk.nativehttp;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.List;

/**
 * 原生 HTTP 桥接插件。
 * 官方标准接口不带 CORS 头，WebView 里 fetch 会被浏览器跨域策略拦截，
 * 因此由原生层发请求（不受 CORS 限制），再把 status/body 回传给 JS。
 * 仅允许白名单官方域名，不接受任意 URL（防滥用 / SSRF）。
 */
@CapacitorPlugin(name = "NativeHttp")
public class NativeHttpPlugin extends Plugin {

    private static final List<String> ALLOWED_HOSTS = Arrays.asList(
            "std.samr.gov.cn", "www.ccsn.org.cn"
    );
    private static final String UA =
            "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                    + "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36";
    private static final int TIMEOUT_MS = 15000;

    @PluginMethod
    public void request(final PluginCall call) {
        final String url = call.getString("url", "");
        final String method = call.getString("method", "GET");
        final String body = call.getString("body", "");
        final JSObject headers = call.getObject("headers");

        if (url.isEmpty()) {
            call.reject("url is required");
            return;
        }
        // 域名白名单校验
        String host = "";
        try {
            host = new URL(url).getHost().toLowerCase();
        } catch (Exception e) {
            call.reject("invalid url");
            return;
        }
        boolean allowed = false;
        for (String h : ALLOWED_HOSTS) {
            if (host.equals(h) || host.endsWith("." + h)) { allowed = true; break; }
        }
        if (!allowed) {
            call.reject("host not allowed: " + host);
            return;
        }

        // 网络请求放到后台线程，避免阻塞 UI
        new Thread(new Runnable() {
            @Override
            public void run() {
                HttpURLConnection conn = null;
                try {
                    URL target = new URL(url);
                    conn = (HttpURLConnection) target.openConnection();
                    conn.setRequestMethod(method.toUpperCase());
                    conn.setConnectTimeout(TIMEOUT_MS);
                    conn.setReadTimeout(TIMEOUT_MS);
                    conn.setRequestProperty("User-Agent", UA);
                    conn.setRequestProperty("Referer",
                            target.getProtocol() + "://" + target.getHost() + "/");

                    if (headers != null) {
                        java.util.Iterator<String> keys = headers.keys();
                        while (keys.hasNext()) {
                            String k = keys.next();
                            String v = headers.getString(k);
                            if (v != null) conn.setRequestProperty(k, v);
                        }
                    }

                    if ("POST".equalsIgnoreCase(method) && !body.isEmpty()) {
                        conn.setDoOutput(true);
                        byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
                        conn.setFixedLengthStreamingMode(bytes.length);
                        OutputStream os = conn.getOutputStream();
                        os.write(bytes);
                        os.close();
                    }

                    int status = conn.getResponseCode();
                    InputStream is = (status >= 200 && status < 300)
                            ? conn.getInputStream() : conn.getErrorStream();
                    String text = "";
                    if (is != null) {
                        BufferedReader br = new BufferedReader(
                                new InputStreamReader(is, StandardCharsets.UTF_8));
                        StringBuilder sb = new StringBuilder();
                        String line;
                        while ((line = br.readLine()) != null) sb.append(line);
                        br.close();
                        text = sb.toString();
                    }
                    JSObject ret = new JSObject();
                    ret.put("status", status);
                    ret.put("body", text);
                    call.resolve(ret);
                } catch (Exception e) {
                    call.reject("request failed: " + e.getMessage());
                } finally {
                    if (conn != null) conn.disconnect();
                }
            }
        }).start();
    }
}
