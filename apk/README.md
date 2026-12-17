# 工程建设规范查询工具 · Android 版

基于 Capacitor 的 Android 封装，核心查询逻辑从桌面版 `server.py` 移植为 JS（`www/app.js`）。

## 为什么需要原生插件

官方标准接口（`std.samr.gov.cn` / `www.ccsn.org.cn`）不返回 CORS 头，WebView 里用 `fetch` 直连会被浏览器跨域策略拦截。因此写了 `plugins/native-http` 原生插件，用 Android `HttpURLConnection` 发请求，再把 status/body 回传 JS。插件内置域名白名单，不接受任意 URL。

## 目录结构

```
apk/
├── capacitor.config.json      # appId / webDir / 插件配置
├── package.json               # Capacitor 依赖 + 本地插件
├── www/
│   ├── index.html             # 移动端界面
│   └── app.js                 # 核心查询逻辑（三源/排序/可信度/替代关系）
└── plugins/native-http/       # 原生 HTTP 桥接插件
    ├── dist/                  # JS 接口定义
    └── android/               # NativeHttpPlugin.java + Manifest
```

## 构建

云端自动构建：推送到 `apk/` 或 `.github/workflows/build-apk.yml` 会触发 GitHub Actions，产物作为 Release 附件发布。

本地构建（需 JDK 17 + Android SDK）：

```bash
cd apk
npm install
npx cap add android       # 首次
npx cap sync android
cd android && ./gradlew assembleDebug
```

APK 输出：`apk/android/app/build/outputs/apk/debug/app-debug.apk`

## 功能范围（核心查询优先）

- 编号精确查询（纯数字核心检索、版本年份精确匹配）
- 关键词模糊查询（三源并发、工程建设相关度排序）
- 结果标注官方来源、查询时间、状态、替代关系
- 启动自检三源状态，异常醒目提示

暂未移植：截图 OCR、Excel/CSV 批量导入（手机端使用场景较弱，后续按需加入）。
