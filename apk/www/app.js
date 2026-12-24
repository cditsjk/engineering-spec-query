/*
 * 工程建设规范查询工具 · Android 版核心逻辑
 * 由桌面版 server.py 移植：三源并发查询、纯数字核心检索、版本精确匹配、
 * 工程建设过滤、跨源一致性核对、详情页替代关系解析、可信度标注。
 * HTTP 通过 Capacitor NativeHttp 原生插件发出（官方接口无 CORS，WebView 直连会被拦）。
 */
(function (global) {
  'use strict';

  var BASE = 'https://std.samr.gov.cn';
  var CCSN = 'https://www.ccsn.org.cn';
  var MAX_ROWS = 20;
  var MAX_ROWS_KW = 40;
  var CACHE_TTL = 300000;      // 5 分钟
  var CACHE_MAX = 300;
  var POLITE_DELAY = 150;      // 相邻请求发起间隔（ms）
  var DETAIL_LIMIT = 8;

  var SOURCE_LABEL = {
    gb: '全国标准信息公共服务平台 · 国家标准',
    hb: '全国标准信息公共服务平台 · 行业标准',
    ccsn: '国家工程建设标准化信息网 · 住建部'
  };
  var KNOWN_STATES = ['现行', '现行有效', '即将实施', '废止', '被代替', '已废止',
    '作废', '有效', '在用', '即将废止', '全部代替', '部分代替'];
  var NON_CURRENT = ['废止', '被代替', '已废止', '作废', '即将废止', '全部代替', '部分代替'];
  var ENG_PREFIXES = ['JGJ', 'CJJ', 'JG', 'TB', 'JTG', 'JT', 'CECS', 'SL', 'DL', 'NB', 'TCECS'];
  var ENG_GB_CORE = /^5\d{4}$/;
  var ENG_KEYWORDS = ['建筑', '工程', '施工', '设计', '结构', '地基', '基础', '混凝土', '砌体',
    '钢结构', '防火', '消防', '道路', '桥梁', '隧道', '铁路', '公路', '市政', '城镇',
    '给排水', '暖通', '电气', '防雷', '抗震', '装饰', '幕墙', '监理', '验收', '安全',
    '勘察', '水利', '电力', '人防', '地下', '装配式', '绿色'];

  var PREFIX_RE = /(?:T\/CECS|GB\/T|GB\/Z|JGJ\/T|JGJ|CJJ\/T|CJJ|JG\/T|JG|JTG\/T|JTG|TB\/T|TB|JT\/T|JT|CECS|SL|DL\/T|DL|NB\/T|NB|SY\/T|SY|SH\/T|SH|HG\/T|HG|YB\/T|YB|AQ|GA|RF|GD|CB|MH|JC\/T|JC|GB)\s*/i;
  var TAG_RE = /<[^>]+>/g;

  // ---------- 工具 ----------
  function nowStamp() {
    var d = new Date();
    function p(n) { return (n < 10 ? '0' : '') + n; }
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' +
      p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }
  function stripTags(s) { return String(s == null ? '' : s).replace(TAG_RE, '').replace(/\s+/g, ' ').trim(); }
  function normState(s) {
    var v = String(s || '').trim();
    var table = { '现行有效': '现行', '有效': '现行', '在用': '现行', '已废止': '废止',
      '作废': '废止', '被代替': '被代替', '全部代替': '被代替', '部分代替': '被代替' };
    return table[v] || v;
  }
  function stateKnown(s) { return KNOWN_STATES.indexOf(normState(s)) >= 0; }
  function stateIsCurrent(s) { var n = normState(s); return n === '现行' || n === '即将实施'; }
  function dedupKey(code) {
    return String(code || '').replace(/[（(]\d{4}年版[）)]/g, '').replace(/[^A-Za-z0-9]/g, '').toUpperCase();
  }
  function codeYear(code) { var m = String(code || '').match(/(?:19|20)\d{2}/); return m ? m[0] : ''; }

  function normalizeQuery(text) {
    var raw = String(text || '').trim();
    var cleaned = raw.replace(/[《》]/g, '').trim();
    var prefix = '';
    var pm = cleaned.match(PREFIX_RE);
    if (pm) prefix = pm[0].trim().toUpperCase().replace(/\s/g, '');
    var nums = cleaned.match(/\d+(?:\.\d+)*/g) || [];
    var core = '';
    for (var i = 0; i < nums.length; i++) {
      var n = nums[i], head = n.split('.')[0];
      if (n.indexOf('.') < 0 && head.length === 4 && /^(19|20)/.test(head)) continue;
      core = n; break;
    }
    if (core) return { query: core, display: raw, prefix: prefix };
    return { query: cleaned.replace(/[《》\s]/g, '').slice(0, 120), display: raw, prefix: prefix };
  }

  function splitBatch(text) {
    var parts = String(text || '').split(/[\r\n;；]+/);
    var out = [];
    parts.forEach(function (p) {
      p = p.trim(); if (!p) return;
      p.split(/[,，]/).forEach(function (seg) { seg = seg.trim(); if (seg) out.push(seg); });
    });
    return out.slice(0, 200);
  }

  function keywordTokens(query) {
    var toks = String(query || '').match(/[\u4e00-\u9fa5]{2,}|[A-Za-z][A-Za-z0-9]*|\d+(?:\.\d+)+/g) || [];
    toks = toks.filter(function (t) { return t.length >= 2; });
    return toks.length ? toks : [query];
  }

  function isEngineering(code, prefix, name) {
    var c = String(code || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
    var m = c.match(/GB(\d{5})/);
    if (m && ENG_GB_CORE.test(m[1])) return true;
    var pn = String(prefix || '').toUpperCase().replace(/[/\s]/g, '');
    for (var i = 0; i < ENG_PREFIXES.length; i++) {
      if (c.indexOf(ENG_PREFIXES[i]) === 0) return true;
    }
    if (pn && ENG_PREFIXES.indexOf(pn) >= 0) return true;
    return false;
  }

  // ---------- 缓存 + 礼貌限速 ----------
  var cache = Object.create(null);
  var cacheKeys = [];
  function cacheGet(k) {
    var it = cache[k];
    if (!it) return null;
    if (Date.now() - it.t > CACHE_TTL) { delete cache[k]; return null; }
    return it.v;
  }
  function cacheSet(k, v) {
    if (cacheKeys.length >= CACHE_MAX) {
      var old = cacheKeys.shift(); if (old) delete cache[old];
    }
    cache[k] = { t: Date.now(), v: v };
    cacheKeys.push(k);
  }
  var nextSlot = 0;
  function takeSlot() {
    var now = Date.now();
    var slot = Math.max(now, nextSlot);
    nextSlot = slot + POLITE_DELAY;
    var wait = slot - now;
    return wait > 0 ? new Promise(function (r) { setTimeout(r, wait); }) : Promise.resolve();
  }

  // ---------- 原生 HTTP ----------
  function plugin() {
    var p = global.Capacitor && global.Capacitor.Plugins && global.Capacitor.Plugins.NativeHttp;
    if (!p) throw new Error('原生 HTTP 插件未就绪，请重新打开应用');
    return p;
  }
  function nativeRequest(url, method, body, headers) {
    return takeSlot().then(function () {
      return plugin().request({ url: url, method: method || 'GET', body: body || '', headers: headers || {} });
    }).then(function (res) {
      return { status: Number(res && res.status) || 0, body: String((res && res.body) || '') };
    });
  }
  function httpGet(url) { return nativeRequest(url, 'GET'); }
  function httpPostForm(url, params) {
    var body = Object.keys(params).map(function (k) {
      return encodeURIComponent(k) + '=' + encodeURIComponent(params[k]);
    }).join('&');
    return nativeRequest(url, 'POST', body, { 'Content-Type': 'application/x-www-form-urlencoded; charset=utf-8' });
  }
  function parseJson(res) {
    if (res.status !== 200 || !res.body) return null;
    try { return JSON.parse(res.body); } catch (e) { return null; }
  }

  // ---------- 三源查询 ----------
  function queryStd(query, kind, limit) {
    limit = limit || MAX_ROWS;
    var ck = kind + '|' + query + '|' + limit;
    var hit = cacheGet(ck); if (hit) return Promise.resolve(hit);
    var path = kind === 'gb' ? '/gb/search/gbQueryPage' : '/hb/search/hbPage';
    var url = BASE + path + '?' + 'searchText=' + encodeURIComponent(query) +
      '&pageSize=' + limit + '&pageNumber=1';
    return httpGet(url).then(function (res) {
      var obj = parseJson(res);
      var rows = (obj && (obj.rows || obj.List)) || [];
      var detailPath = kind === 'gb' ? 'gbDetailed' : 'stdHBDetailed';
      var out = rows.slice(0, limit).map(function (r) {
        return {
          id: String(r.id || ''),
          code: stripTags(r.C_STD_CODE || ''),
          name: stripTags(r.C_C_NAME || ''),
          state: String(r.STATE || '').trim(),
          issue: String(r.ISSUE_DATE || '').trim(),
          act: String(r.ACT_DATE || '').trim(),
          nature: String(r.STD_NATURE || '').trim(),
          trade: String(r.TRADE_DEPT_FULL || '').trim(),
          kind: kind, detail_path: detailPath
        };
      });
      cacheSet(ck, out);
      return out;
    }).catch(function () { return []; });
  }

  function queryCcsn(query, limit) {
    limit = limit || MAX_ROWS;
    var ck = 'ccsn|' + query + '|' + limit;
    var hit = cacheGet(ck); if (hit) return Promise.resolve(hit);
    var url = CCSN + '/newweb/api/StandardQuery.assx/queryStandard';
    return httpPostForm(url, { gjz: query, pageIndex: 1, pageSize: limit }).then(function (res) {
      var obj = parseJson(res);
      var rows = (obj && obj.List) || [];
      function pick(r) {
        var keys = ['StandardCode', 'stdCode', 'code', 'StandardNo'];
        for (var i = 0; i < keys.length; i++) if (r[keys[i]] != null) return String(r[keys[i]]).trim();
        return '';
      }
      function pv(r, keys) {
        for (var i = 0; i < keys.length; i++) if (r[keys[i]] != null) return String(r[keys[i]]).trim();
        return '';
      }
      var out = rows.slice(0, limit).map(function (r) {
        return {
          id: pv(r, ['Guid', 'guid', 'ID']),
          code: pick(r),
          name: pv(r, ['StandardCNName', 'StandardName', 'CNName', 'name']),
          state: pv(r, ['StandardState', 'state', 'Status']),
          issue: pv(r, ['PublishDate', 'publishDate', 'IssueDate']).slice(0, 10),
          act: pv(r, ['PerformDate', 'performDate', 'ActDate']).slice(0, 10),
          abolish: pv(r, ['AbolishDate', 'abolishDate']).slice(0, 10),
          replaces: (function () { var x = pv(r, ['ReplaceStandardCode', 'replaceStandardCode', 'ReplaceCode']); return x ? [x] : []; })(),
          nature: '工程建设标准',
          trade: pv(r, ['AreaOrTrade', 'areaOrTrade', 'Trade']),
          kind: 'ccsn', detail_path: 'ccsn', engineering: true
        };
      });
      cacheSet(ck, out);
      return out;
    }).catch(function () { return []; });
  }

  function fetchReplacement(kind, sid) {
    if (!sid) return Promise.resolve({});
    var ck = 'detail|' + kind + '|' + sid;
    var hit = cacheGet(ck); if (hit) return Promise.resolve(hit);
    var path = kind === 'gb' ? '/gb/search/gbDetailed' : '/hb/search/stdHBDetailed';
    var url = BASE + path + '?id=' + encodeURIComponent(sid);
    return httpGet(url).then(function (res) {
      var html = res.body || '';
      var info = { replaced_by: [], replaces: [], abolish: '' };
      var m = html.match(/废止日期<\/dt>\s*<dd[^>]*>([\s\S]*?)<\/dd>/);
      if (m) info.abolish = stripTags(m[1]);
      function linksIn(section, max, withId) {
        var re = /<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)<\/a>/gi;
        var lm, n = 0, out = [];
        while ((lm = re.exec(section)) !== null && n < max) {
          var code = stripTags(lm[2]);
          if (!code) continue;
          if (withId) {
            var idm = lm[1].match(/id=([0-9A-Fa-f]+)/i);
            out.push({ code: code, id: idm ? idm[1] : '' });
          } else out.push(code);
          n++;
        }
        return out;
      }
      m = html.match(/被以下标准替代([\s\S]*?)(?:<\/div>\s*<\/div>\s*<\/div>|$)/);
      if (m) info.replaced_by = linksIn(m[1], 5, true);
      m = html.match(/代替了以下标准([\s\S]*?)(?:<\/div>\s*<\/div>\s*<\/div>|$)/);
      if (m) info.replaces = linksIn(m[1], 5, false);
      cacheSet(ck, info);
      return info;
    }).catch(function () { return {}; });
  }

  // ---------- 一致性 / 可信度 ----------
  function checkConsistency(results) {
    var notes = [], byCode = {};
    results.forEach(function (r) {
      var key = dedupKey(r.code); if (!key) return;
      (byCode[key] = byCode[key] || []).push([r.kind || '', normState(r.state || '')]);
    });
    Object.keys(byCode).forEach(function (key) {
      var pairs = byCode[key], states = {}, list = [];
      pairs.forEach(function (p) { if (p[1]) states[p[1]] = 1; list.push(p); });
      var sn = Object.keys(states);
      if (sn.length > 1) {
        var desc = list.map(function (p) {
          return (SOURCE_LABEL[p[0]] || p[0]) + '：' + (p[1] || '状态不明');
        }).join('、');
        notes.push('来源状态不一致（' + key.slice(0, 24) + '）：' + desc + '。建议打开官方详情复核。');
      }
      var unknown = list.filter(function (p) { return !stateKnown(p[1]); });
      if (unknown.length && sn.length <= 1) {
        var s = list[0] ? list[0][1] : '';
        notes.push('状态待核实：' + unknown.map(function (p) {
          return SOURCE_LABEL[p[0]] || p[0];
        }).join('、') + ' 返回的状态“' + (s || '空') + '”非标准取值，建议核对官方原文。');
      }
    });
    return notes;
  }

  function annotate(r) {
    r.source = SOURCE_LABEL[r.kind] || '官方公开平台';
    r.source_url = r.kind === 'ccsn' ? CCSN + '/newweb/standardQuery?keyword=' + encodeURIComponent(r.code) : BASE + '/';
    r.checked_at = nowStamp();
    r.state_norm = normState(r.state || '');
    var flags = [];
    if (!stateKnown(r.state || '')) flags.push('状态待核实');
    if (NON_CURRENT.indexOf(r.state_norm) >= 0 || r.abolish) flags.push('状态变化');
    if (r.replaced_by && r.replaced_by.length) flags.push('已被替代');
    if (r.replaces && r.replaces.length) flags.push('替代旧标准');
    if (r.kind === 'ccsn') flags.push('住建部工程建设库');
    r.flags = flags;
    return r;
  }

  // ---------- 单条查询 ----------
  function queryOne(raw, onlyEng) {
    var np = normalizeQuery(raw);
    var query = np.query, display = np.display, prefix = np.prefix;
    if (!query) return Promise.resolve({ input: display, error: '未识别到有效标准号或名称', results: [], notes: [] });

    var kwMode = /[\u4e00-\u9fa5A-Za-z]/.test(query);
    var limit = kwMode ? MAX_ROWS_KW : MAX_ROWS;
    var toks = kwMode ? keywordTokens(query) : [];
    var wantYear = '';
    if (!kwMode) {
      var ys = String(display).match(/(?:19|20)\d{2}/g);
      if (ys) wantYear = ys[ys.length - 1];
    }

    var hbQ = query;
    var pu = prefix.toUpperCase().replace(/[/\s]/g, '');
    if (!kwMode && pu && pu !== 'GB' && pu !== 'GBT' && pu !== 'GBZ' && query.length <= 4 && /^\d+(?:\.\d+)?$/.test(query)) {
      hbQ = prefix + ' ' + query;
    }
    var ccsnQ = '';
    if (kwMode) ccsnQ = query;
    else if (ENG_GB_CORE.test(query)) ccsnQ = query;
    else if (['JGJ', 'CJJ', 'JG', 'TB', 'JTG', 'JT', 'CECS', 'JGJT', 'CJJT'].indexOf(pu) >= 0 && /^\d+(?:\.\d+)?$/.test(query)) {
      ccsnQ = pu.replace(/T/g, '') + query;
    } else if (ENG_KEYWORDS.some(function (k) { return query.indexOf(k) >= 0; }) || prefix.toUpperCase().indexOf('GB') === 0) {
      ccsnQ = query;
    }

    var jobs = [queryStd(query, 'gb', limit), queryStd(hbQ, 'hb', limit)];
    if (ccsnQ) jobs.push(queryCcsn(ccsnQ, limit));

    return Promise.all(jobs.map(function (p) { return p.catch(function () { return []; }); }))
      .then(function (arrays) {
        var found = [];
        arrays.forEach(function (a) { found = found.concat(a || []); });

        var puCmp = pu.replace(/T/g, '');
        var expect = (puCmp && /^\d+(?:\.\d+)?$/.test(query)) ? puCmp + query : query;
        var expCmp = expect.replace(/[\s/]/g, '').toUpperCase();

        found.sort(function (a, b) {
          var ra = rank(a), rb = rank(b);
          for (var i = 0; i < ra.length; i++) {
            if (ra[i] < rb[i]) return -1;
            if (ra[i] > rb[i]) return 1;
          }
          return 0;
        });
        function rank(r) {
          var name = r.name || '';
          if (kwMode) {
            var eng = r.engineering || isEngineering(r.code, prefix, name);
            var g = eng ? 0 : 1;
            var nr = name === query ? 0 : (name.indexOf(query) >= 0 ? 1 :
              (toks.some(function (t) { return name.indexOf(t) >= 0; }) ? 2 : 3));
            var pos = [name.indexOf(query)].concat(toks.map(function (t) { return name.indexOf(t); }))
              .filter(function (p) { return p >= 0; });
            var minPos = pos.length ? Math.min.apply(null, pos) : 99;
            return [g, nr, Math.min(minPos, 30), stateIsCurrent(r.state) ? 0 : 1];
          }
          var code = String(r.code || '').replace(/[\s/]/g, '').toUpperCase();
          var digits = String(r.code || '').replace(/\D/g, '');
          var core = query.replace(/\D/g, '');
          var y = wantYear && codeYear(r.code) === wantYear ? 0 : (wantYear ? 1 : 0);
          var sc = (expCmp && code.indexOf(expCmp) === 0) ? 0 :
            (core && core.length >= 2 && digits.indexOf(core) >= 0 ? 1 : 2);
          if (query && name.indexOf(query) >= 0) sc = Math.min(sc, 1);
          return [y, sc, stateIsCurrent(r.state) ? 0 : 1];
        }

        var seen = {}, results = [];
        found.forEach(function (r) {
          var key = dedupKey(r.code);
          if (!key || seen[key]) return;
          seen[key] = 1;
          var eng = r.engineering || isEngineering(r.code, prefix, r.name);
          if (onlyEng && !eng) return;
          r.engineering = eng;
          var cc = String(r.code || '').replace(/[\s/]/g, '').toUpperCase();
          if (!kwMode && expCmp && cc.indexOf(expCmp) === 0 && (!wantYear || codeYear(r.code) === wantYear)) r.match = '精确';
          else if (!kwMode && r.name && r.name.indexOf(query) >= 0) r.match = '相关';
          else r.match = kwMode ? '相关' : '泛化';
          results.push(r);
        });
        results = results.slice(0, limit);

        // 详情页替代关系（最多 8 条、非现行、非住建部）
        var detailRows = results.filter(function (r) { return !stateIsCurrent(r.state) && r.kind !== 'ccsn'; }).slice(0, DETAIL_LIMIT);
        return Promise.all(detailRows.map(function (r) {
          return fetchReplacement(r.kind, r.id).then(function (rep) {
            if (rep.abolish) r.abolish = rep.abolish;
            if (rep.replaced_by && rep.replaced_by.length) r.replaced_by = rep.replaced_by;
            if (rep.replaces && rep.replaces.length) r.replaces = rep.replaces;
          });
        })).then(function () {
          results.forEach(annotate);
          var notes = checkConsistency(results);
          var lowConf = false;
          if (!kwMode && results.length && results.every(function (r) { return r.match === '泛化'; })) {
            lowConf = true;
            notes = notes.concat(['未精确找到“' + display + '”：以下仅为编号片段相近的候选，请核对编号或改用关键词查询。']);
          }
          return {
            input: display, query: query, mode: kwMode ? 'keyword' : 'code',
            found: results.length > 0, low_confidence: lowConf, notes: notes, results: results
          };
        });
      })
      .catch(function (e) {
        return { input: display, error: '查询失败：' + (e && e.message ? e.message : String(e)), results: [], notes: [] };
      });
  }

  function runQuery(text, onlyEng) {
    var items = splitBatch(text);
    if (!items.length) return Promise.resolve({ items: [], count: 0 });
    return Promise.all(items.map(function (s) { return queryOne(s, onlyEng); }))
      .then(function (out) { return { items: out, count: out.length }; });
  }

  function health() {
    var probes = [
      queryStd('1499.1', 'gb', 1).then(function (r) { return ['gb', r.length > 0]; }),
      queryStd('JGJ 3', 'hb', 1).then(function (r) { return ['hb', r.length > 0]; }),
      queryCcsn('50016', 1).then(function (r) { return ['ccsn', r.length > 0]; })
    ];
    return Promise.all(probes).then(function (pairs) {
      var sources = {};
      pairs.forEach(function (p) {
        sources[p[0]] = { ok: p[1], name: SOURCE_LABEL[p[0]],
          note: p[1] ? '正常' : '暂不可达或接口已调整，请稍后重试并访问官网核对' };
      });
      return { ok: pairs.every(function (p) { return p[1]; }), sources: sources, checked_at: nowStamp() };
    });
  }

  global.SpecApp = { runQuery: runQuery, health: health, normalizeQuery: normalizeQuery };
})(window);
