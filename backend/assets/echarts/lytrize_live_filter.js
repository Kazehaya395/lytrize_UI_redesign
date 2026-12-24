/* LytrizeLiveFilter: in-browser slicer/KPI recompute for exported HTML.
 * Pure data engine, no DOM/echarts deps. Mirrors filter_service +
 * kpi_service semantics: null-safe, NaN-as-missing, per-chart scoping. */
(function (global) {
"use strict";
function strVal(v) {
  if (v === null || v === undefined) return "";
  if (typeof v === "number" && !isFinite(v)) return "";
  return String(v);
}
function numVal(v) {
  if (v === null || v === undefined || v === "") return null;
  if (typeof v === "number") return isFinite(v) ? v : null;
  var s = String(v).trim();
  if (!s) return null;
  var neg = false;
  if (s.charAt(0) === "(" && s.charAt(s.length - 1) === ")") {
    neg = true;
    s = s.slice(1, -1).trim();
  }
  s = s.replace(/^(?:USD|EUR|GBP|INR|JPY|AUD|CAD|CHF|CNY|HKD|SGD|NZD|SEK|NOK|DKK|KRW|BRL|MXN|ZAR|AED|SAR|TRY|PLN|THB|IDR|MYR|PHP|VND|TWD|RUB|CZK|HUF|ILS|CLP|COP|PEN|PKR|BDT|LKR|NPR)\s+/i, "");
  s = s.replace(/\s+(?:USD|EUR|GBP|INR|JPY|AUD|CAD|CHF|CNY|HKD|SGD|NZD|SEK|NOK|DKK|KRW|BRL|MXN|ZAR|AED|SAR|TRY|PLN|THB|IDR|MYR|PHP|VND|TWD|RUB|CZK|HUF|ILS|CLP|COP|PEN|PKR|BDT|LKR|NPR)$/i, "");
  s = s.replace(/%$/, "");
  s = s.replace(/[\s$€£¥₹₩₽]+/g, "");
  if (!s) return null;
  // Detect European decimal format (e.g. "1.234,56" or "-12,50") before stripping grouping commas
  if (/^[+-]?\d{1,3}(?:\.\d{3})+,\d+$/.test(s) || (/^[+-]?\d+,\d{1,2}$/.test(s) && s.indexOf(".") < 0)) {
    s = s.replace(/\./g, "").replace(",", ".");
  } else {
    s = s.replace(/,/g, "");
  }
  var n = Number(s);
  if (!isFinite(n)) return null;
  return neg ? -Math.abs(n) : n;
}
function normStr(v) { return strVal(v).trim().toLowerCase(); }
/* 2e: Date.parse is one of the most expensive things this engine does, and a
 * datetime column holds a small number of DISTINCT strings relative to its
 * length in the common case (a date, or a handful of timestamps). Parsing the
 * same string once per row was the single largest cost of a date slice.
 *
 * _dateCache maps column -> {raw: string, ms: number} for the last lookup, and
 * parseDateCached() consults it. Stored as two parallel arrays per column so
 * the hit test is a string compare, not a Map hash, which matters most in the
 * case this exists for: a long run of identical values.
 */
/* column -> array of parsed epoch ms. Populated by parseDateColumn() on first
 * use of a date-range slice; reset() is available to callers that swap the
 * payload out from under the engine. */
var _dateCache = { reset: function () { _dateCache.store = {}; }, store: {} };
function _parseDateUtcMs(raw) {
  if (raw === null || raw === undefined || raw === "") return NaN;
  if (typeof raw === "number") return isFinite(raw) ? raw : NaN;
  var s = typeof raw === "string" ? raw.trim() : String(raw).trim();
  if (!s) return NaN;
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return Date.parse(s + "T00:00:00Z");
  if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?(\.\d+)?$/.test(s)) {
    return Date.parse(s.replace(" ", "T") + "Z");
  }
  return Date.parse(s);
}
function parseDateColumn(cache, key, arr, n) {
  var store = cache.store || (cache.store = {});
  var hit = store[key];
  /* Reuse the parsed column when it is the SAME array of the same length.
   * The payload's column arrays are stable for the life of a document, and a
   * slicer drag re-filters the same column many times, so this turns every
   * drag after the first into an array read instead of N Date.parse calls. */
  if (hit && hit.arr === arr && hit.out.length === n) return hit.out;
  var out = new Array(n);
  var lastKey = null, lastMs = NaN;
  for (var i = 0; i < n; i++) {
    var raw = arr[i];
    if (raw === null || raw === undefined || raw === "") { out[i] = NaN; continue; }
    var sraw = typeof raw === "string" ? raw : String(raw);
    /* Date.parse is the expensive call; a datetime column is usually long
     * runs of a repeated value (a date, or a handful of timestamps). */
    if (sraw === lastKey) { out[i] = lastMs; continue; }
    lastKey = sraw;
    lastMs = _parseDateUtcMs(sraw);
    out[i] = lastMs;
  }
  var storeKeys = Object.keys(store);
  if (storeKeys.length >= 16) delete store[storeKeys[0]];
  store[key] = {arr: arr, out: out};
  return out;
}
function compileSearchMatcher(rawQuery) {
  var raw = strVal(rawQuery).trim();
  if (!raw) return null;
  var numOp = /^(>=|<=|!=|==|=|>|<)\s*([+-]?\d+(?:\.\d+)?)$/.exec(raw);
  if (numOp) {
    var op = numOp[1], rhs = Number(numOp[2]);
    return function (cell) {
      var q = numVal(cell);
      if (q === null) return false;
      if (op === ">") return q > rhs;
      if (op === ">=") return q >= rhs;
      if (op === "<") return q < rhs;
      if (op === "<=") return q <= rhs;
      if (op === "!=") return q !== rhs;
      return q === rhs;
    };
  }
  var numRng = /^([+-]?\d+(?:\.\d+)?)\s*\.\.\s*([+-]?\d+(?:\.\d+)?)$/.exec(raw);
  if (numRng) {
    var loV = Number(numRng[1]), hiV = Number(numRng[2]);
    if (loV > hiV) { var tmpV = loV; loV = hiV; hiV = tmpV; }
    return function (cell) {
      var q = numVal(cell);
      return q !== null && q >= loV && q <= hiV;
    };
  }
  var slashRx = /^\/(.+)\/([a-zA-Z]*)$/.exec(raw);
  if (slashRx) {
    try {
      var flags = slashRx[2] || "i";
      var rx1 = new RegExp(slashRx[1], flags.replace(/[^gimsuy]/g, "") || "i");
      return function (cell) {
        if (cell === null || cell === undefined || cell === "") return false;
        return rx1.test(strVal(cell));
      };
    } catch (e) {}
  } else if (/[\^$|[\]\\]|(\.\*)|(\.\+)/.test(raw)) {
    try {
      var rx2 = new RegExp(raw, "i");
      return function (cell) {
        if (cell === null || cell === undefined || cell === "") return false;
        return rx2.test(strVal(cell));
      };
    } catch (e) {}
  }
  var nd = raw.toLowerCase();
  return function (cell) {
    if (cell === null || cell === undefined || cell === "") return false;
    return strVal(cell).toLowerCase().indexOf(nd) >= 0;
  };
}
function fuzzySubseqScore(candidateLower, queryLower) {
  var qi = 0, gaps = 0, lastMatch = -1;
  for (var ci = 0; ci < candidateLower.length && qi < queryLower.length; ci++) {
    if (candidateLower[ci] === queryLower[qi]) {
      if (lastMatch >= 0) gaps += (ci - lastMatch - 1);
      lastMatch = ci;
      qi++;
    }
  }
  return qi === queryLower.length ? Math.max(1, 50 - gaps) : 0;
}
function matchSearchSuggestions(values, rawQuery, limit) {
  var cap = Math.max(1, parseInt(limit, 10) || 14);
  var list = Array.isArray(values) ? values : [];
  var raw = strVal(rawQuery).trim();
  if (!raw) return list.slice(0, cap);
  var matcher = compileSearchMatcher(raw);
  var ql = raw.toLowerCase();
  var exactPrefix = [], substrRx = [], similar = [];
  for (var i = 0; i < list.length; i++) {
    var v = strVal(list[i]);
    if (!v) continue;
    var vl = v.toLowerCase();
    if (vl === ql || vl.indexOf(ql) === 0) {
      exactPrefix.push(v);
    } else if (matcher && matcher(v)) {
      substrRx.push(v);
    } else if (ql.length >= 2 && exactPrefix.length + substrRx.length < cap) {
      var sc = fuzzySubseqScore(vl, ql);
      if (sc > 0) similar.push({v: v, s: sc});
    }
  }
  similar.sort(function (a, b) { return b.s - a.s; });
  var out = exactPrefix.concat(substrRx);
  for (var j = 0; j < similar.length && out.length < cap; j++) out.push(similar[j].v);
  return out.slice(0, cap);
}
function getSpec(s) {
  if (!s || typeof s !== "object") return {};
  if (s.spec && typeof s.spec === "object") return s.spec;
  var o = {};
  ["kind","column","values","value","low","high","n","mode","target","targets","scope"].forEach(function (k) {
    if (s[k] !== undefined) o[k] = s[k];
  });
  return o;
}
function sameBound(value, bound, spec) {
  if (bound === undefined || bound === null || bound === "") return false;
  var a = String(value), b = String(bound);
  if (a === b) return true;
  var isDate = (spec && (String(spec.bounds_kind || spec.kind_of_bounds || "")
                .toLowerCase() === "datetime"));
  if (isDate) {
    var da = Number(a), db = Number(b);
    if (isFinite(da) && isFinite(db) && a.trim() !== "" && b.trim() !== "") {
      return Math.abs(da - db) <= 86400000;
    }
    var pa = _parseDateUtcMs(a), pb = _parseDateUtcMs(b);
    if (isFinite(pa) && isFinite(pb)) return Math.abs(pa - pb) <= 86400000;
    return false;
  }
  var na = numVal(a), nb = numVal(b);
  if (na !== null && nb !== null && isFinite(na) && isFinite(nb)) {
    return Math.abs(na - nb) <= 1e-9;
  }
  return false;
}
function isActive(s, sel) {
  var spec = getSpec(s);
  var v = sel && sel[s.uid] !== undefined ? sel[s.uid] : null;
  var kind = String(spec.kind || s.kind || "in").toLowerCase();
  var vals = v !== null ? v : spec.values;
  if (kind === "in") {
    return Array.isArray(vals) ? vals.length > 0 : vals !== null && vals !== undefined && String(vals) !== "";
  }
  if (kind === "not_in") return Array.isArray(vals) && vals.length > 0;
  if (kind === "range") {
    var lo = v && v.low !== undefined ? v.low : spec.low;
    var hi = v && v.high !== undefined ? v.high : spec.high;
    var hasLo = lo !== null && lo !== undefined && lo !== "";
    var hasHi = hi !== null && hi !== undefined && hi !== "";
    if (!hasLo && !hasHi) return false;
    /* Compare by VALUE, not by string. A datetime bound arrives as "2019-01-01"
     * in one place and "2019-01-01 00:00:18" in another, so string equality
     * reported a slider sitting at its full span as an active filter -- which
     * is why the banner read "1296675 / 1296675 rows in selection" while the
     * map was unfiltered. A sub-day difference on a multi-year range is the
     * same position, so datetimes get a one-day tolerance. */
    var loNarrowed = hasLo && !sameBound(lo, spec.min, spec);
    var hiNarrowed = hasHi && !sameBound(hi, spec.max, spec);
    return (spec.min !== undefined || spec.max !== undefined) ? (loNarrowed || hiNarrowed) : true;
  }
  if (kind === "search") { var t = v !== null ? v : spec.value; return !!(t && String(t).trim()); }
  if (kind === "top_n") return true;
  return false;
}
function slicerTargets(s) {
  var out = [];
  var spec = getSpec(s);
  var raw = (s && Array.isArray(s.targets)) ? s.targets : (Array.isArray(spec.targets) ? spec.targets : []);
  raw.forEach(function (t) {
    var ts = String(t || "").trim();
    if (ts && out.indexOf(ts) < 0) out.push(ts);
  });
  var single = String((s && s.target) || spec.target || "").trim();
  if (single && out.indexOf(single) < 0) out.push(single);
  return out;
}
function appliesTo(s, uid) {
  if (String(uid) === "__kpi__" && s && s.affect_kpis === false) return false;
  var scope = String((s && s.scope) || "report").toLowerCase();
  if (scope !== "chart" && scope !== "charts") return true;
  if (String(uid) === "__kpi__") return false;
  return slicerTargets(s).indexOf(String(uid)) >= 0;
}
/* A slicer may carry page: "<page-id>". A page-scoped slicer filters only
 * charts and KPIs living on that page; report-wide (scope=report, no page)
 * slicers filter everywhere. Passing page=null/undefined keeps the old
 * behaviour byte for byte (used by the single-page export). */
function slicerPage(s) {
  var p = String((s || {}).page || "").trim();
  return p && p !== "__global__" ? p : null;
}
function activeFor(slicers, sel, uid, page) {
  var o = [];
  (slicers || []).forEach(function (s) {
    if (!s || !s.column) return;
    var sp = slicerPage(s);
    if (sp && page && page !== sp) return;
    if (!appliesTo(s, uid)) return;
    if (isActive(s, sel)) o.push(s);
  });
  return o;
}
function hasActive(slicers, sel) {
  return (slicers || []).some(function (s) { return isActive(s, sel); });
}
function _hydrateOneTable(tbl, name) {
  if (!tbl || typeof tbl !== "object") return tbl;
  if (name && !tbl._tableName) tbl._tableName = String(name);
  var dicts = tbl.dicts;
  if (dicts && typeof dicts === "object" && Array.isArray(tbl.columns) && Array.isArray(tbl.rows)) {
    for (var i = 0; i < tbl.columns.length; i++) {
      var colName = tbl.columns[i];
      var vocab = dicts[colName];
      if (!Array.isArray(vocab)) continue;
      var encoded = tbl.rows[i];
      if (!Array.isArray(encoded)) continue;
      var expanded = new Array(encoded.length);
      for (var r = 0; r < encoded.length; r++) {
        var code = encoded[r];
        expanded[r] = (typeof code === "number" && code >= 0 && code < vocab.length) ? vocab[code] : null;
      }
      tbl.rows[i] = expanded;
    }
    delete tbl.dicts;
  }
  return tbl;
}
function hydratePayload(payload) {
  if (!payload || typeof payload !== "object") return payload;
  if (payload.tables && typeof payload.tables === "object") {
    Object.keys(payload.tables).forEach(function (tName) {
      _hydrateOneTable(payload.tables[tName], tName);
    });
  }
  _hydrateOneTable(payload, payload.default_table || "");
  return payload;
}
function resolveTablePayload(payload, tableName, columnHint) {
  if (!payload || typeof payload !== "object") return payload;
  if (!payload.tables || typeof payload.tables !== "object") return payload;
  var tables = payload.tables;
  if (tableName && tables[tableName]) return tables[tableName];
  if (columnHint) {
    var defName = payload.default_table;
    if (defName && tables[defName] && (tables[defName].columns || []).indexOf(columnHint) >= 0) {
      return tables[defName];
    }
    var keys = Object.keys(tables);
    for (var i = 0; i < keys.length; i++) {
      var cand = tables[keys[i]];
      if (cand && Array.isArray(cand.columns) && cand.columns.indexOf(columnHint) >= 0) {
        return cand;
      }
    }
  }
  if (payload.default_table && tables[payload.default_table]) return tables[payload.default_table];
  var firstKey = Object.keys(tables)[0];
  return firstKey ? tables[firstKey] : payload;
}
function filterIdx(payload, slicers, sel, uid, cache, page) {
  var n = payload.total_rows || 0;
  if (!n || !payload.columns) return [];
  var act = activeFor(slicers, sel, uid, page);
  // One board update asks for the same report-wide selection once per chart
  // and again for KPIs. Cache by the active slicers and their selected values
  // so a million-row mask is built once per distinct scope, not per card.
  var cacheKey = null;
  if (cache) {
    cacheKey = String(payload._tableName || "") + "::" + act.map(function (s) {
      var id = String(s.uid || "");
      return id + "=" + JSON.stringify(sel && sel[id] !== undefined ? sel[id] : null);
    }).join("|");
    if (Object.prototype.hasOwnProperty.call(cache, cacheKey)) return cache[cacheKey];
  }
  var ci = payload._colIndex;
  if (!ci || payload._colIndexLen !== payload.columns.length) {
    ci = Object.create(null);
    for (var cii = 0; cii < payload.columns.length; cii++) ci[payload.columns[cii]] = cii;
    payload._colIndex = ci;
    payload._colIndexLen = payload.columns.length;
  }
  if (!act.length) {
    var a = new Array(n); for (var i = 0; i < n; i++) a[i] = i;
    if (cache) cache[cacheKey] = a;
    return a;
  }
  var ord = [], top = [];
  act.forEach(function (s) {
    ((String((getSpec(s).kind || s.kind || "in")).toLowerCase() === "top_n") ? top : ord).push(s);
  });
  var keep = typeof Uint8Array !== "undefined" ? new Uint8Array(n) : new Array(n);
  if (keep.fill) keep.fill(1); else { for (var r = 0; r < n; r++) keep[r] = 1; }
  function _resolveSlicerCol(s) {
    if (!s || !s.column) return undefined;
    var scol = String(s.column);
    var stbl = s.table ? String(s.table) : "";
    var payloadTbl = String((payload && (payload.table || payload.primary_table)) || "");
    var dot = scol.indexOf(".");
    if (stbl) {
      // Explicit table scope: match qualified table.col first, and only allow bare column
      // when this payload itself is that table (never fall back to other tables' columns).
      if (dot > 0) {
        if (ci[scol] !== undefined) return ci[scol];
        if (!payloadTbl || scol.slice(0, dot) === payloadTbl) {
          var bareSame = scol.slice(dot + 1);
          if (ci[bareSame] !== undefined) return ci[bareSame];
        }
        return undefined;
      }
      if (ci[stbl + "." + scol] !== undefined) return ci[stbl + "." + scol];
      if ((!payloadTbl || payloadTbl === stbl) && ci[scol] !== undefined) return ci[scol];
      return undefined;
    }
    if (ci[scol] !== undefined) return ci[scol];
    if (dot > 0) {
      var bare = scol.slice(dot + 1);
      if (ci[bare] !== undefined) return ci[bare];
      return undefined;
    }
    var suffix = "." + scol;
    var matchIdx = undefined;
    for (var ck in ci) {
      if (Object.prototype.hasOwnProperty.call(ci, ck) && ck.length > suffix.length && ck.slice(-suffix.length) === suffix) {
        if (matchIdx !== undefined) { matchIdx = undefined; break; }
        matchIdx = ci[ck];
      }
    }
    return matchIdx;
  }
  ord.forEach(function (s) {
    var spec = getSpec(s);
    var kind = String(spec.kind || s.kind || "in").toLowerCase();
    var c = _resolveSlicerCol(s);
    if (c === undefined) return;
    var col = payload.rows[c] || [];
    var v = sel && sel[s.uid] !== undefined ? sel[s.uid] : null;
    var vals = (v !== null && kind !== "range" && kind !== "search") ? v : spec.values;
    var i, j, k;
    if (kind === "in" || kind === "not_in") {
      var want = Object.create(null);
      var wantNull = false;
      var hasAny = false;
      (Array.isArray(vals) ? vals : [vals]).forEach(function (x) {
        if (x === null || x === undefined || String(x) === "") {
          wantNull = true;
          hasAny = true;
        } else {
          want[normStr(x)] = true;
          hasAny = true;
        }
      });
      if (!hasAny) return;
      var neg = kind === "not_in";
      for (i = 0; i < n; i++) {
        if (!keep[i]) continue;
        var cellIn = col[i];
        var matched;
        if (Array.isArray(cellIn)) {
          matched = false;
          for (var si = 0; si < cellIn.length; si++) {
            var itemIn = cellIn[si];
            if (itemIn === null || itemIn === undefined || String(itemIn) === "") {
              if (wantNull) { matched = true; break; }
            } else if (want[normStr(itemIn)] === true) {
              matched = true; break;
            }
          }
        } else if (cellIn === null || cellIn === undefined || String(cellIn) === "") {
          matched = wantNull;
        } else {
          matched = want[normStr(cellIn)] === true;
        }
        keep[i] = neg ? !matched : matched;
      }
    } else if (kind === "range") {
      var lo0 = v && v.low !== undefined ? v.low : spec.low;
      var hi0 = v && v.high !== undefined ? v.high : spec.high;
      var lo = numVal(lo0), hi = numVal(hi0);
      var isD = (payload.dtypes || {})[s.column] === "datetime" ||
                String(spec.bounds_kind || spec.kind_of_bounds || "").toLowerCase() === "datetime" ||
                (/^\d{4}-\d{2}-\d{2}/.test(String(lo0 || "")) || /^\d{4}-\d{2}-\d{2}/.test(String(hi0 || "")));
      if (isD) {
        /* 2e: the bounds were Date.parsed once per ROW inside the loop, and
         * every row's cell value was parsed with no reuse. Hoist the bounds
         * and walk the column once with a single-pass cache. */
        var tL = (lo0 !== null && lo0 !== undefined && lo0 !== "") ? _parseDateUtcMs(lo0) : NaN;
        var tH = (hi0 !== null && hi0 !== undefined && hi0 !== "") ? _parseDateUtcMs(hi0) : NaN;
        if (isFinite(tH) && String(hi0).trim().length === 10) tH += 86399999;
        var dates = parseDateColumn(_dateCache, s.column, col, n);
        for (j = 0; j < n; j++) {
          if (!keep[j]) continue;
          var t = dates[j];
          if (!isFinite(t)) { keep[j] = false; continue; }
          if (isFinite(tL) && t < tL) { keep[j] = false; continue; }
          if (isFinite(tH) && t > tH) keep[j] = false;
        }
      } else {
        for (j = 0; j < n; j++) {
          if (!keep[j]) continue;
          var cell = col[j];
          if (Array.isArray(cell)) {
            var anyOk = false;
            for (var sj = 0; sj < cell.length; sj++) {
              var qItem = numVal(cell[sj]);
              if (qItem === null) continue;
              if ((lo === null || qItem >= lo) && (hi === null || qItem <= hi)) { anyOk = true; break; }
            }
            if (!anyOk) keep[j] = false;
            continue;
          }
          if (cell === null || cell === undefined || cell === "") { keep[j] = false; continue; }
          var q = numVal(cell);
          if (q === null) { keep[j] = false; continue; }
          if (lo !== null && q < lo) keep[j] = false;
          if (hi !== null && q > hi) keep[j] = false;
        }
      }
    } else if (kind === "search") {
      var matcher = compileSearchMatcher(v !== null ? v : spec.value);
      if (!matcher) return;
      for (k = 0; k < n; k++) {
        if (!keep[k]) continue;
        var cellS = col[k];
        if (Array.isArray(cellS)) {
          var sHit = false;
          for (var sk = 0; sk < cellS.length; sk++) { if (matcher(cellS[sk])) { sHit = true; break; } }
          if (!sHit) keep[k] = false;
        } else if (!matcher(cellS)) {
          keep[k] = false;
        }
      }
    }
  });
  var res = [];
  for (var m = 0; m < n; m++) if (keep[m]) res.push(m);
  top.forEach(function (s) {
    var spec = getSpec(s);
    var c = _resolveSlicerCol(s);
    if (c === undefined || !res.length) { res = []; return; }
    var col = payload.rows[c] || [];
    var v = sel && sel[s.uid] !== undefined ? sel[s.uid] : null;
    var cnt = parseInt((v && v.n !== undefined ? v.n : spec.n), 10);
    if (!isFinite(cnt) || cnt < 1) return;
    var asc = String((v && v.mode) || spec.mode || (spec.least ? "smallest" : "largest")).toLowerCase().indexOf("small") >= 0;
    res.sort(function (p, q) {
      var x = numVal(col[p]), y = numVal(col[q]);
      if (x === null && y === null) return 0;
      if (x === null) return 1;
      if (y === null) return -1;
      return asc ? x - y : y - x;
    });
    res = res.slice(0, cnt);
  });
  if (cache) cache[cacheKey] = res;
  return res;
}
function aggr(payload, idx, dim, met, op) {
  op = String(op || (met ? "mean" : "count")).toLowerCase();
  var ci = Object.create(null);
  payload.columns.forEach(function (c, i) { ci[c] = i; });
  var dC = dim && ci[dim] !== undefined ? payload.rows[ci[dim]] : null;
  var mC = met && ci[met] !== undefined ? payload.rows[ci[met]] : null;
  var g = Object.create(null), order = [];
  idx.forEach(function (r) {
    var raw = dC ? dC[r] : "(all)";
    if (raw === null || raw === undefined || raw === "") return;
    var k = strVal(raw);
    if (!Object.prototype.hasOwnProperty.call(g, k)) {
      g[k] = {count: 0, nonNull: 0, valid: 0, sum: 0, min: Infinity, max: -Infinity, values: []};
      order.push(k);
    }
    var bucket = g[k];
    bucket.count++;
    if (mC) {
      var rawM = mC[r];
      if (rawM !== null && rawM !== undefined && rawM !== "") bucket.nonNull++;
    }
    var q = mC ? numVal(mC[r]) : 1;
    if (q === null) return;
    bucket.valid++;
    bucket.sum += q;
    if (q < bucket.min) bucket.min = q;
    if (q > bucket.max) bucket.max = q;
    if (op === "median") bucket.values.push(q);
  });
  function calc(bucket) {
    if (op === "count") return mC ? bucket.nonNull : bucket.count;
    if (!bucket.valid) return null;
    if (op === "sum") return bucket.sum;
    if (op === "min") return bucket.min;
    if (op === "max") return bucket.max;
    if (op === "median") {
      var s = bucket.values.sort(function (a, b) { return a - b; });
      var mid = Math.floor(s.length / 2);
      return s.length % 2 ? s[mid] : (s[mid-1] + s[mid]) / 2;
    }
    return bucket.sum / bucket.valid;
  }
  return order.map(function (k) { return [k, calc(g[k])]; });
}
function sortP(pairs, sort, topN, sortOrder) {
  var m = String(sort || "value_desc").toLowerCase();
  var s = pairs.slice();
  var rank = null;
  if (Array.isArray(sortOrder) && sortOrder.length) {
    rank = Object.create(null);
    for (var ri = 0; ri < sortOrder.length; ri++) {
      var rk = String(sortOrder[ri]);
      if (rank[rk] === undefined) rank[rk] = ri;
    }
  }
  if (m.indexOf("cat_asc") >= 0 || m.indexOf("category_asc") >= 0 || m.indexOf("a-z") >= 0 || m.indexOf("a\u2192z") >= 0 || m.indexOf("alpha") >= 0) {
    s.sort(function (a, b) {
      if (rank) {
        var ra = rank[String(a[0])] !== undefined ? rank[String(a[0])] : sortOrder.length;
        var rb = rank[String(b[0])] !== undefined ? rank[String(b[0])] : sortOrder.length;
        if (ra !== rb) return ra - rb;
      }
      return String(a[0]).localeCompare(String(b[0]));
    });
  } else if (m.indexOf("cat_desc") >= 0 || m.indexOf("category_desc") >= 0 || m.indexOf("z-a") >= 0 || m.indexOf("z\u2192a") >= 0) {
    s.sort(function (a, b) {
      if (rank) {
        var ra = rank[String(a[0])] !== undefined ? rank[String(a[0])] : sortOrder.length;
        var rb = rank[String(b[0])] !== undefined ? rank[String(b[0])] : sortOrder.length;
        if (ra !== rb) return rb - ra;
      }
      return String(b[0]).localeCompare(String(a[0]));
    });
  } else if (m.indexOf("value_asc") >= 0 || m.indexOf("value (asc)") >= 0 || m.indexOf("\u2191") >= 0) {
    s.sort(function (a, b) {
      var av = a[1], bv = b[1];
      var aNull = (av === null || av === undefined || typeof av !== "number" || !isFinite(av));
      var bNull = (bv === null || bv === undefined || typeof bv !== "number" || !isFinite(bv));
      if (aNull && bNull) return 0;
      if (aNull) return 1;
      if (bNull) return -1;
      return av - bv;
    });
  } else {
    s.sort(function (a, b) {
      var av = a[1], bv = b[1];
      var aNull = (av === null || av === undefined || typeof av !== "number" || !isFinite(av));
      var bNull = (bv === null || bv === undefined || typeof bv !== "number" || !isFinite(bv));
      if (aNull && bNull) return 0;
      if (aNull) return 1;
      if (bNull) return -1;
      return bv - av;
    });
  }
  if (topN && topN > 0 && s.length > topN) {
    var head = s.slice(0, topN);
    var rest = s.slice(topN);
    var sumOther = 0;
    for (var oi = 0; oi < rest.length; oi++) sumOther += Number(rest[oi][1] || 0);
    head.push(["Other (" + rest.length + ")", sumOther]);
    s = head;
  }
  return s;
}
function distinctSlicerOptions(payload, slicer, limit, allowedIndexes, preserveSelected) {
  var column = String((slicer || {}).column || "");
  var tbl = resolveTablePayload(payload, slicer && slicer.table, column);
  var ci = (tbl && tbl.columns ? tbl.columns : []).indexOf(column);
  if (ci < 0) return [];
  var values = tbl.rows[ci] || [], dtype = (tbl.dtypes || {})[column] || "string";
  var cap = Math.max(1, parseInt(limit, 10) || 5000);
  if (dtype === "boolean" && !Array.isArray(allowedIndexes)) return ["True", "False"];
  var counts = Object.create(null), first = [], rawByKey = Object.create(null);
  function _addVal(val) {
    if (val === null || val === undefined || val === "") return;
    if (Array.isArray(val)) {
      for (var ai = 0; ai < val.length; ai++) _addVal(val[ai]);
      return;
    }
    var k = String(val);
    if (!Object.prototype.hasOwnProperty.call(counts, k)) {
      counts[k] = 0;
      rawByKey[k] = val;
      first.push(k);
    }
    counts[k]++;
  }
  if (Array.isArray(allowedIndexes)) {
    for (var j = 0; j < allowedIndexes.length; j++) {
      _addVal(values[allowedIndexes[j]]);
    }
  } else {
    for (var i = 0; i < values.length; i++) {
      _addVal(values[i]);
    }
  }
  if (Array.isArray(preserveSelected)) {
    preserveSelected.forEach(function (sv) {
      if (sv === null || sv === undefined || sv === "") return;
      var sk = String(sv);
      if (!Object.prototype.hasOwnProperty.call(counts, sk)) {
        counts[sk] = 0;
        rawByKey[sk] = sv;
        first.push(sk);
      }
    });
  }
  var sortOrder = (payload && payload.sort_orders) ? (payload.sort_orders[col] || payload.sort_orders[String(col).split(".").pop()]) : null;
  if (Array.isArray(sortOrder) && sortOrder.length) {
    var rankMap = Object.create(null);
    for (var si = 0; si < sortOrder.length; si++) {
      rankMap[String(sortOrder[si])] = si;
    }
    first.sort(function (a, b) {
      var ra = Object.prototype.hasOwnProperty.call(rankMap, a) ? rankMap[a] : 1e9;
      var rb = Object.prototype.hasOwnProperty.call(rankMap, b) ? rankMap[b] : 1e9;
      if (ra !== rb) return ra - rb;
      return counts[b] - counts[a];
    });
  } else if (dtype === "number") {
    first.sort(function (a, b) { return Number(rawByKey[a]) - Number(rawByKey[b]); });
  } else if (dtype === "datetime") {
    first.sort(function (a, b) { return Date.parse(a) - Date.parse(b); });
  } else {
    first.sort(function (a, b) { return counts[b] - counts[a]; });
  }
  return first.slice(0, cap);
}
function cascadingSlicerOptions(payload, slicers, selection, limit, cache) {
  var out = {};
  var list = Array.isArray(slicers) ? slicers : [];
  var sel = selection || {};
  list.forEach(function (s) {
    if (!s || !s.uid || !s.column) return;
    var widget = String(s.widget || "").toLowerCase();
    if (widget !== "list" && widget !== "dropdown" && widget !== "search") return;
    var others = list.filter(function (x) {
      return x && x.uid !== s.uid;
    });
    var page = slicerPage(s);
    var scope = String(s.scope || "report").toLowerCase();
    var targetUid = scope === "chart"
      ? String(s.target || getSpec(s).target || "__any__")
      : (scope === "charts" ? (slicerTargets(s)[0] || "__any__") : "__any__");
    var otherActive = activeFor(others, sel, targetUid, page);
    var curSel = sel[s.uid];
    var preserve = Array.isArray(curSel) ? curSel : (curSel ? [curSel] : []);
    var sTblName = (targetUid && targetUid !== "__any__" && payload && payload.chart_tables && payload.chart_tables[targetUid]) || s.table;
    var sTbl = resolveTablePayload(payload, sTblName, s.column);
    if (!otherActive.length) {
      out[String(s.uid)] = distinctSlicerOptions(sTbl, s, limit || 5000, null, preserve);
    } else {
      var rows = filterIdx(sTbl, others, sel, targetUid, cache || null, page);
      out[String(s.uid)] = distinctSlicerOptions(sTbl, s, limit || 5000, rows, preserve);
    }
  });
  return out;
}
var OPMAP = {avg:"mean",average:"mean",mean:"mean",sum:"sum",median:"median",count:"count","row count":"count",row_count:"count",rows:"count",min:"min",max:"max",distinct:"nunique","distinct count":"nunique",distinct_count:"nunique",nunique:"nunique"};
var DIMK = ["x","x_cols","index_col","columns_col","geo_col","location_col","color","x_col","source_col","target_col","path_cols","date_col"];
var METK = ["y","y_cols","values_col","value_col","color_col","size_col","y_col"];
function firstCol(cfg, keys) {
  for (var i = 0; i < keys.length; i++) {
    var v = cfg[keys[i]];
    if (Array.isArray(v) && v.length) return String(v[0]);
    if (typeof v === "string" && v && v !== "None") return v;
  }
  return null;
}
function allCols(cfg, keys) {
  var o = [];
  keys.forEach(function (k) {
    var v = cfg[k];
    if (Array.isArray(v)) v.forEach(function (c) { if (c && o.indexOf(c) < 0) o.push(String(c)); });
    else if (typeof v === "string" && v && v !== "None" && o.indexOf(v) < 0) o.push(v);
  });
  return o;
}
function calcList(vals, op) {
  if (op === "count") return vals.length;
  var ns = [];
  for (var i = 0; i < vals.length; i++) if (vals[i] !== null && isFinite(vals[i])) ns.push(vals[i]);
  if (!ns.length) return null;
  if (op === "sum") return ns.reduce(function (a, b) { return a + b; }, 0);
  if (op === "min") return Math.min.apply(null, ns);
  if (op === "max") return Math.max.apply(null, ns);
  if (op === "median") {
    var s = ns.slice().sort(function (a, b) { return a - b; }), m = Math.floor(s.length / 2);
    return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
  }
  return ns.reduce(function (a, b) { return a + b; }, 0) / ns.length;
}
function dateBucket(raw, part) {
  if (raw === null || raw === undefined || raw === "") return null;
  var p = String(part || "None").trim().toLowerCase();
  var rawStr = strVal(raw).trim();
  if (!p || p === "none") return {label: rawStr, order: isFinite(Date.parse(raw)) ? Date.parse(raw) : 0};
  var mIso = rawStr.match(/^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ](\d{1,2})(?::(\d{1,2})(?::(\d{1,2}))?)?)?/);
  var rawTs = Date.parse(raw);
  var y, mo, da, hr, dw;
  if (mIso) {
    y = parseInt(mIso[1], 10);
    mo = parseInt(mIso[2], 10);
    da = parseInt(mIso[3], 10);
    hr = mIso[4] !== undefined ? parseInt(mIso[4], 10) : 0;
    var utcDay = new Date(Date.UTC(y, mo - 1, da)).getUTCDay();
    dw = utcDay === 0 ? 7 : utcDay;
  } else {
    if (!isFinite(rawTs)) return {label: rawStr, order: 0};
    var d = new Date(rawTs);
    y = d.getUTCFullYear();
    mo = d.getUTCMonth() + 1;
    da = d.getUTCDate();
    hr = d.getUTCHours();
    dw = d.getUTCDay() === 0 ? 7 : d.getUTCDay();
  }
  if (p === "year" || p === "y") return {label: String(y), order: y};
  if (p.indexOf("quarter") >= 0 || p === "q") {
    var qn = Math.floor((mo - 1) / 3) + 1;
    return {label: y + " Q" + qn, order: y * 10 + qn};
  }
  if (p.indexOf("month name") >= 0 || p === "month_name") {
    var mfull = ["January","February","March","April","May","June","July","August","September","October","November","December"];
    return {label: mfull[mo - 1], order: mo};
  }
  if (p.indexOf("month") >= 0 || p === "m" || p === "m_num") {
    return {label: String(mo), order: mo};
  }
  if (p.indexOf("weekday") >= 0 || p.indexOf("day of week") >= 0 || p === "dow") {
    var dfull = ["Monday","Tuesday","Wednesday","Thursday","Friday","Saturday","Sunday"];
    return {label: dfull[dw - 1], order: dw};
  }
  if (p === "day" || p === "d" || p.indexOf("yyyy-mm-dd") >= 0) {
    return {label: String(da), order: da};
  }
  if (p.indexOf("hour") >= 0 || p === "h") {
    return {label: String(hr).padStart(2, "0") + ":00", order: hr};
  }
  return {label: rawStr, order: isFinite(rawTs) ? rawTs : 0};
}
function buildCrossTab(payload, idx, rowCol, colCol, valCol, op, sortRows, topNRows) {
  var ri = payload.columns.indexOf(rowCol), ci = payload.columns.indexOf(colCol);
  var vi = valCol ? payload.columns.indexOf(valCol) : -1;
  if (ri < 0 || ci < 0) return null;
  var rArr = payload.rows[ri] || [], cArr = payload.rows[ci] || [], vArr = vi >= 0 ? (payload.rows[vi] || []) : null;
  var rowSet = [], colSet = [], rowSeen = Object.create(null), colSeen = Object.create(null);
  var cells = Object.create(null), rowTotals = Object.create(null);
  idx.forEach(function (r) {
    var rv = rArr[r], cv = cArr[r];
    if (rv === null || rv === undefined || String(rv) === "" || cv === null || cv === undefined || String(cv) === "") return;
    var rk = strVal(rv), ck = strVal(cv);
    if (!rowSeen[rk]) { rowSeen[rk] = true; rowSet.push(rk); rowTotals[rk] = []; }
    if (!colSeen[ck]) { colSeen[ck] = true; colSet.push(ck); }
    var cellKey = rk + "\u0000" + ck;
    if (!cells[cellKey]) cells[cellKey] = [];
    var nv = vArr ? numVal(vArr[r]) : 1;
    cells[cellKey].push(nv);
    rowTotals[rk].push(nv);
  });
  var colSortOrder = (payload && payload.sort_orders) ? (payload.sort_orders[colCol] || payload.sort_orders[String(colCol).split(".").pop()]) : null;
  if (Array.isArray(colSortOrder) && colSortOrder.length) {
    var cRank = Object.create(null);
    for (var cri = 0; cri < colSortOrder.length; cri++) cRank[String(colSortOrder[cri])] = cri;
    colSet.sort(function (a, b) {
      var ra = Object.prototype.hasOwnProperty.call(cRank, String(a)) ? cRank[String(a)] : 1e9;
      var rb = Object.prototype.hasOwnProperty.call(cRank, String(b)) ? cRank[String(b)] : 1e9;
      return ra !== rb ? (ra - rb) : String(a).localeCompare(String(b));
    });
  } else {
    colSet.sort(function (a, b) { return String(a).localeCompare(String(b)); });
  }
  var rowSortOrder = (payload && payload.sort_orders) ? (payload.sort_orders[rowCol] || payload.sort_orders[String(rowCol).split(".").pop()]) : null;
  var rowPairs = rowSet.map(function (rk) { return [rk, calcList(rowTotals[rk], op)]; });
  var effRowSort = sortRows || (rowSortOrder ? "category_asc" : "value_desc");
  var sortedRows = sortP(rowPairs, effRowSort, topNRows, rowSortOrder).map(function (p) { return p[0]; });
  return {rows: sortedRows, cols: colSet, cells: cells, rowTotals: rowTotals};
}
function advCalc(vals, ents, op) {
  if (op === "nunique") {
    var seen = Object.create(null), cnt = 0;
    var arr = (ents && ents.length) ? ents : vals;
    for (var i = 0; i < arr.length; i++) {
      var v = arr[i];
      if (v === null || v === undefined || v === "") continue;
      var k = String(v);
      if (!seen[k]) { seen[k] = true; cnt++; }
    }
    return cnt;
  }
  return calcList(vals, op);
}
function _semExtractMetricRefs(cfg) {
  var refs = [], seen = Object.create(null);
  function add(v) {
    if (typeof v === "string" && v.indexOf("metric:") === 0 && v.length > 7 && !seen[v]) {
      seen[v] = true; refs.push(v);
    }
  }
  ["y", "value", "metric", "size", "y_cols", "metrics", "values",
   "dual_y", "dual_y_col", "dual_y_ts", "secondary_y", "secondary_y_col", "secondary_metric"].forEach(function (k) {
    var val = cfg[k];
    if (Array.isArray(val)) val.forEach(add);
    else add(val);
  });
  return refs;
}
function rebuild(model, payload, idx, rootPayloadArg, idxByTableArg, nonDateIdxByTableArg) {
  try {
    var recipe = model.recipe || {}, cfg = recipe.config || {};
    var ct = recipe.chart_type || model.chart_type || "";
    var opRaw = cfg.agg || cfg.agg_func || "mean";
    var op = OPMAP[String(opRaw).toLowerCase()] || "mean";
    var sort = cfg.sort || cfg.sort_by || "value_desc";
    var rawTopN = String(cfg.top_n === undefined || cfg.top_n === null ? "" : cfg.top_n).trim().toLowerCase();
    var topN = parseInt(cfg.top_n, 10);
    if (rawTopN === "all" || rawTopN === "none" || rawTopN === "off" || (isFinite(topN) && topN < 0)) {
      topN = 0;
    } else if (!isFinite(topN) || topN === 0) {
      topN = 0;  // 0 = show all categories (matches Python _resolve_top_n)
    }
    var out = Object.assign({}, model, {
      data: Object.assign({}, model.data || {}),
      display: Object.assign({}, model.display || {}),
      recipe: model.recipe ? Object.assign({}, model.recipe) : undefined
    });
    var dim, met, pairs;
    // Dynamic Semantic Metric chart evaluation (single-table & multi-grain star schema)
    var rootPay = rootPayloadArg || (typeof window !== "undefined" && window.__LYTRIZE_DATA__) || payload;
    var semMap = (rootPay && rootPay.semantic_metrics) || (payload && payload.semantic_metrics) || {};
    var semRefs = _semExtractMetricRefs(cfg);
    if (semRefs.length && semMap) {
      var validRefs = semRefs.filter(function (r) { return !!semMap[r.slice(7)]; });
      if (validRefs.length) {
        dim = firstCol(cfg, DIMK) || ((model.data && model.data.dimensions) ? model.data.dimensions[0] : null);
        var grpCol = firstCol(cfg, ["color_col", "hue", "group", "series_col", "stack_col"]);
        var evalDims = dim ? (grpCol && grpCol !== dim ? [dim, grpCol] : [dim]) : [];
        if (evalDims.length === 1 && (ct === "pie_chart" || ct === "nightingale_rose" || ct === "funnel" || ct === "treemap")) {
          var mSpec0 = semMap[validRefs[0].slice(7)];
          var mRes0 = evalSemanticMetric(mSpec0, rootPay, idxByTableArg || idx, null, evalDims, nonDateIdxByTableArg);
          var mPairs0 = [];
          if (mRes0 && Array.isArray(mRes0.groups)) {
            for (var mp = 0; mp < mRes0.groups.length; mp++) {
              var mv = mRes0.values[mp];
              if (mv !== null && mv !== undefined && isFinite(Number(mv))) {
                mPairs0.push([String(mRes0.groups[mp][0]), Number(mv)]);
              }
            }
          }
          var so0 = (payload && payload.sort_orders && evalDims && evalDims[0]) ? payload.sort_orders[evalDims[0]] : null;
          mPairs0 = sortP(mPairs0, sort, topN, so0);
          var s0m = (model.data.series || [])[0] || {};
          out.data.series = [{id: s0m.id || "main", name: s0m.name || mSpec0.name || "value", type: s0m.type || (ct === "funnel" ? "funnel" : "pie"), values: mPairs0}];
          return out;
        }
        if (evalDims.length === 1) {
          var catSet = Object.create(null), catOrder = [], perRefMap = [];
          validRefs.forEach(function (refStr) {
            var sp = semMap[refStr.slice(7)];
            var ev = evalSemanticMetric(sp, rootPay, idxByTableArg || idx, null, evalDims, nonDateIdxByTableArg);
            var lookup = Object.create(null);
            if (ev && Array.isArray(ev.groups)) {
              for (var ei = 0; ei < ev.groups.length; ei++) {
                var k = String(ev.groups[ei][0]);
                var v = ev.values[ei];
                if (v !== null && v !== undefined && isFinite(Number(v))) {
                  lookup[k] = Number(v);
                  if (!catSet[k]) { catSet[k] = true; catOrder.push(k); }
                }
              }
            }
            perRefMap.push({ spec: sp, map: lookup });
          });
          var leadPairs = catOrder.map(function (c) {
            var lv = perRefMap[0].map[c];
            return [c, lv === undefined ? 0 : lv];
          });
          var soLead = (payload && payload.sort_orders && evalDims && evalDims[0]) ? payload.sort_orders[evalDims[0]] : null;
          leadPairs = sortP(leadPairs, sort, topN, soLead);
          var finalCats = leadPairs.map(function (p) { return p[0]; });
          out.data.series = perRefMap.map(function (entry, si) {
            var origS = (model.data.series || [])[si] || (model.data.series || [])[0] || {};
            var sObj = {
              id: origS.id || ("sem_" + si),
              name: origS.name || entry.spec.name || ("Metric " + (si + 1)),
              type: origS.type || (ct.indexOf("line") >= 0 || ct.indexOf("area") >= 0 ? "line" : "bar"),
              values: finalCats.map(function (c) {
                var v = entry.map[c];
                return [c, v === undefined ? null : v];
              })
            };
            if (origS.axis !== undefined) sObj.axis = origS.axis;
            return sObj;
          });
          return out;
        }
      }
    }
    if (ct === "pie_chart" || ct === "nightingale_rose") {
      dim = firstCol(cfg, DIMK) || ((model.data.dimensions || [])[0]);
      met = firstCol(cfg, METK);
      var hasM = !!(met && payload.columns.indexOf(met) >= 0);
      var soPie = (payload && payload.sort_orders && dim) ? payload.sort_orders[dim] : null;
      pairs = sortP(aggr(payload, idx, dim, hasM ? met : null, hasM ? op : "count"), sort, topN, soPie);
      var s0 = (model.data.series || [])[0] || {};
      out.data.series = [{id: s0.id || "main", name: s0.name || "value", type: "pie", values: pairs}];
      if (hasM && (op === "mean" || op === "median")) {
        var ovPie = aggr(payload, idx, null, met, op);
        out.display = Object.assign({}, out.display || {}, {
          center_total_agg: op,
          center_total_value: (ovPie && ovPie.length) ? ovPie[0][1] : null
        });
      }
      return out;
    }
    if (ct === "statistical") {
      var statDim = firstCol(cfg, ["x", "x_cols"]);
      if (statDim && payload.columns.indexOf(statDim) < 0) statDim = null;
      var statMets = allCols(cfg, ["y", "y_cols"]).filter(function (c) { return payload.columns.indexOf(c) >= 0; });
      if (!statMets.length && model.data.dimensions) {
        var dimTail = statDim && model.data.dimensions.length > 1 ? model.data.dimensions.slice(1) : model.data.dimensions;
        statMets = dimTail.filter(function (c) { return payload.columns.indexOf(c) >= 0; });
      }
      var statFns = [
        ["Mean", function (ns) { return ns.reduce(function (a, b) { return a + b; }, 0) / ns.length; }],
        ["Min", function (ns) { return Math.min.apply(null, ns); }],
        ["Max", function (ns) { return Math.max.apply(null, ns); }],
        ["Std Dev", function (ns) { if (ns.length < 2) return null; var mu = ns.reduce(function (a, b) { return a + b; }, 0) / ns.length; return Math.sqrt(ns.reduce(function (a, b) { return a + (b - mu) * (b - mu); }, 0) / (ns.length - 1)); }]
      ];
      if (statDim && statMets.length) {
        var targetMet = (model.data.dimensions && model.data.dimensions[1] && payload.columns.indexOf(model.data.dimensions[1]) >= 0) ? model.data.dimensions[1] : statMets[0];
        var sdi = payload.columns.indexOf(statDim), smi = payload.columns.indexOf(targetMet);
        var gBuckets = Object.create(null), gOrder = [];
        idx.forEach(function (r) {
          var gk = strVal(payload.rows[sdi][r]), gv = numVal(payload.rows[smi][r]);
          if (!gk || gv === null) return;
          if (!gBuckets[gk]) { gBuckets[gk] = []; gOrder.push(gk); }
          gBuckets[gk].push(gv);
        });
        out.data.series = statFns.map(function (pair, si) {
          var og = (model.data.series || [])[si] || {};
          return {id: og.id || pair[0].toLowerCase(), name: og.name || pair[0], type: og.type || "bar",
            values: gOrder.map(function (gk) { return [gk, gBuckets[gk].length ? pair[1](gBuckets[gk]) : 0]; })};
        });
        return out;
      }
      if (statMets.length) {
        var mNums = {};
        statMets.forEach(function (mc) { mNums[mc] = kNums(payload, idx, mc); });
        out.data.series = statFns.map(function (pair, si) {
          var og = (model.data.series || [])[si] || {};
          return {id: og.id || pair[0].toLowerCase(), name: og.name || pair[0], type: og.type || "bar",
            values: statMets.map(function (mc) { return [mc, mNums[mc].length ? pair[1](mNums[mc]) : 0]; })};
        });
        return out;
      }
    }
    if (ct === "distribution") {
      var distMet = (model.data.dimensions && model.data.dimensions[0]) || firstCol(cfg, ["x", "x_cols"]);
      var dmi = distMet ? payload.columns.indexOf(distMet) : -1;
      if (dmi < 0) return null;
      var colorCol = cfg.color || cfg.color_col || ((model.data.dimensions || [])[1]) || null;
      if (colorCol === "None" || payload.columns.indexOf(colorCol) < 0) colorCol = null;
      var dci2 = colorCol ? payload.columns.indexOf(colorCol) : -1;
      var bins = Math.max(5, Math.min(200, parseInt((model.display && model.display.histogram_bins) || 35, 10) || 35));
      var dVals = [], dMin = Infinity, dMax = -Infinity, dGroups = [], dSeen = Object.create(null);
      idx.forEach(function (r) {
        var nv = numVal(payload.rows[dmi][r]);
        if (nv === null) return;
        var grp = dci2 >= 0 ? (strVal(payload.rows[dci2][r]) || "(Missing)") : "__all__";
        if (!dSeen[grp]) { dSeen[grp] = true; dGroups.push(grp); }
        if (nv < dMin) dMin = nv;
        if (nv > dMax) dMax = nv;
        dVals.push([nv, grp]);
      });
      if (!dVals.length) { out.data.series = []; return out; }
      var span = (dMax - dMin) || 1, bw = span / bins, labels = [], counts = Object.create(null);
      for (var bi = 0; bi < bins; bi++) {
        var blo = dMin + bw * bi, bhi = bi === bins - 1 ? dMax : dMin + bw * (bi + 1);
        labels.push(Number(blo.toPrecision(4)) + "\u2013" + Number(bhi.toPrecision(4)));
      }
      dVals.forEach(function (pair) {
        var bidx = span ? Math.min(bins - 1, Math.max(0, Math.floor((pair[0] - dMin) / bw))) : 0;
        var ck = pair[1] + "\u0000" + bidx;
        counts[ck] = (counts[ck] || 0) + 1;
      });
      out.data.series = dGroups.map(function (grp) {
        return {id: grp, name: grp === "__all__" ? distMet : grp, type: "bar",
          values: labels.map(function (lbl, bi2) { return [lbl, counts[grp + "\u0000" + bi2] || 0]; })};
      });
      return out;
    }
    if (ct === "line_area") {
      dim = firstCol(cfg, ["x", "x_cols"]) || ((model.data.dimensions || [])[0]);
      var laXidx = dim ? payload.columns.indexOf(dim) : -1;
      if (laXidx < 0) return null;
      var laMets = allCols(cfg, ["y", "y_cols"]).filter(function (c) { return payload.columns.indexOf(c) >= 0; });
      if (!laMets.length) return null;
      var laColorCol = firstCol(cfg, ["color_col"]);
      var laCidx = (laColorCol && laColorCol !== "None") ? payload.columns.indexOf(laColorCol) : -1;
      var laSer = [];
      var laCats = [], laCatMap = Object.create(null);
      if (laCidx >= 0) {
        var laGroups = Object.create(null), laGrpList = [];
        var laMidx0 = payload.columns.indexOf(laMets[0]);
        idx.forEach(function (r) {
          var xv = payload.rows[laXidx][r];
          if (xv === null || xv === undefined || String(xv) === "") return;
          var xk = String(xv);
          if (!laCatMap[xk]) { laCatMap[xk] = true; laCats.push(xk); }
          var gv = payload.rows[laCidx][r];
          var gk = (gv === null || gv === undefined || String(gv) === "") ? "(Missing)" : String(gv);
          if (!laGroups[gk]) { laGroups[gk] = Object.create(null); laGrpList.push(gk); }
          if (!laGroups[gk][xk]) laGroups[gk][xk] = [];
          laGroups[gk][xk].push(numVal(payload.rows[laMidx0][r]));
        });
        laCats.sort();
        if (topN > 0 && laCats.length > topN) laCats = laCats.slice(0, topN);
        laGrpList.slice(0, 12).forEach(function (gk, gi) {
          var og = (model.data.series || [])[gi] || {};
          laSer.push({
            id: og.id || (laMets[0] + "__" + gk),
            name: gk,
            type: "line",
            values: laCats.map(function (c) {
              var arr = laGroups[gk][c];
              return [c, arr && arr.length ? calcList(arr, op) : null];
            })
          });
        });
      } else {
        var laBuckets = Object.create(null);
        idx.forEach(function (r) {
          var xv = payload.rows[laXidx][r];
          if (xv === null || xv === undefined || String(xv) === "") return;
          var xk = String(xv);
          if (!laBuckets[xk]) { laBuckets[xk] = laMets.map(function () { return []; }); laCats.push(xk); }
          laMets.forEach(function (m, mi) {
            var mc = payload.columns.indexOf(m);
            laBuckets[xk][mi].push(numVal(payload.rows[mc][r]));
          });
        });
        laCats.sort();
        if (topN > 0 && laCats.length > topN) laCats = laCats.slice(0, topN);
        laMets.forEach(function (m, mi) {
          var og = (model.data.series || [])[mi] || {};
          laSer.push({
            id: og.id || m,
            name: og.name || m,
            type: "line",
            values: laCats.map(function (c) { return [c, calcList(laBuckets[c][mi], op)]; })
          });
        });
      }
      if (laColorCol && laColorCol !== "None" && laSer.length >= 2) {
        var sparseCnt = 0;
        laSer.forEach(function (sr) {
          var nn = (sr.values || []).filter(function (p) { return p[1] !== null && p[1] !== undefined && isFinite(Number(p[1])); }).length;
          if (nn <= 1) sparseCnt++;
        });
        if (sparseCnt / laSer.length >= 0.8) {
          laSer.forEach(function (sr) { sr.type = "bar"; });
        }
      }
      var laSecs = allCols(cfg, ["dual_y_cols", "dual_y", "dual_y_col"]).filter(function (c) {
        return c && c !== "None" && payload.columns.indexOf(c) >= 0 && laMets.indexOf(c) < 0;
      });
      if (laSecs.length) {
        var laSecOp = OPMAP[String(cfg.dual_y_agg || "mean").toLowerCase()] || "mean";
        var origSecList = (model.data.series || []).filter(function (sr) { return Number(sr.axis) === 1; });
        laSecs.forEach(function (laSec, si) {
          var laSecIdx = payload.columns.indexOf(laSec);
          var laSecBk = Object.create(null);
          idx.forEach(function (r) {
            var xv = payload.rows[laXidx][r];
            if (xv === null || xv === undefined || String(xv) === "") return;
            var xk = String(xv);
            if (!laSecBk[xk]) laSecBk[xk] = [];
            laSecBk[xk].push(numVal(payload.rows[laSecIdx][r]));
          });
          var ogSec = origSecList.find(function (sr) { return sr.id === (laSec + "-secondary"); }) || origSecList[si] || {};
          laSer.push({
            id: ogSec.id || (laSec + "-secondary"),
            name: ogSec.name || laSec,
            type: "line",
            axis: 1,
            style: {dash: "dashed"},
            values: laCats.map(function (c) { return [c, laSecBk[c] ? calcList(laSecBk[c], laSecOp) : null]; })
          });
        });
      }
      out.data.series = laSer;
      return out;
    }
    if (ct === "time_series") {
      dim = firstCol(cfg, ["x", "x_cols", "date_col"]) || ((model.data.dimensions || [])[0]);
      var tsDidx = dim ? payload.columns.indexOf(dim) : -1;
      if (tsDidx < 0) return null;
      var tsMets = allCols(cfg, ["y", "y_cols"]).filter(function (c) { return payload.columns.indexOf(c) >= 0; });
      var dpart = cfg.date_part || "None";
      function tsAggr(mcol, mop) {
        var mi2 = mcol ? payload.columns.indexOf(mcol) : -1;
        var bk = Object.create(null), ord = [], sortKey = Object.create(null);
        idx.forEach(function (r) {
          var rawD = payload.rows[tsDidx][r];
          if (rawD === null || rawD === undefined || String(rawD) === "") return;
          var db = dateBucket(rawD, dpart);
          if (!db || !db.label) return;
          var lbl = db.label;
          if (!bk[lbl]) { bk[lbl] = []; ord.push(lbl); sortKey[lbl] = db.order; }
          bk[lbl].push(mi2 >= 0 ? numVal(payload.rows[mi2][r]) : 1);
        });
        ord.sort(function (a, b) { return sortKey[a] - sortKey[b]; });
        return ord.map(function (k) { return [k, calcList(bk[k], mcol ? mop : "count")]; });
      }
      var tsList = tsMets.length ? tsMets : [null];
      var tsSer = [];
      tsList.forEach(function (m, si) {
        var og = (model.data.series || [])[si] || {};
        tsSer.push({id: og.id || ("series-" + si), name: og.name || (m || "Count"),
          type: og.type || "line", axis: 0, y_axis_index: og.y_axis_index || 0, values: tsAggr(m, op)});
      });
      var tsSecs = allCols(cfg, ["dual_y_cols", "dual_y_ts", "dual_y", "dual_y_col"]).filter(function (c) {
        return c && c !== "None" && payload.columns.indexOf(c) >= 0 && tsMets.indexOf(c) < 0;
      });
      if (tsSecs.length) {
        var tsSecOp = OPMAP[String(cfg.dual_y_agg || cfg.dual_agg || "mean").toLowerCase()] || "mean";
        var bc = (tsSer[0] && tsSer[0].values) ? tsSer[0].values.map(function (p) { return p[0]; }) : [];
        var origTsSecs = (model.data.series || []).filter(function (sr) { return Number(sr.axis) === 1; });
        tsSecs.forEach(function (tsSec, si) {
          var sp = tsAggr(tsSec, tsSecOp), smap = Object.create(null);
          sp.forEach(function (p) { smap[String(p[0])] = p[1]; });
          var cats = bc.length ? bc : sp.map(function (p) { return p[0]; });
          var ogTs2 = origTsSecs.find(function (sr) { return sr.id === (tsSec + "-secondary"); }) || origTsSecs[si] || {};
          tsSer.push({id: ogTs2.id || (tsSec + "-secondary"), name: ogTs2.name || tsSec,
            type: ogTs2.type || "line", axis: 1, style: {dash: "dashed"},
            values: cats.map(function (c) { return [c, smap[String(c)] !== undefined ? smap[String(c)] : null]; })});
        });
      }
      out.data.series = tsSer;
      return out;
    }
    if (ct === "categorical") {
      var catOp = (ct === "waterfall" || ct === "funnel")
        ? (OPMAP[String(cfg.agg || cfg.agg_func || "sum").toLowerCase()] || "sum")
        : op;
      var catSort = ct === "waterfall" ? (cfg.sort || cfg.sort_by || "category_asc") : sort;
      var dims = allCols(cfg, DIMK);
      if (!dims.length && model.data.dimensions && model.data.dimensions.length) dims = [String(model.data.dimensions[0])];
      var mets = allCols(cfg, METK);
      dim = (model.data.dimensions && model.data.dimensions[0] && payload.columns.indexOf(model.data.dimensions[0]) >= 0) ? model.data.dimensions[0] : (dims[0] || null);
      var list = mets.length ? mets : [null];
      if (ct === "categorical" && model.data.series && model.data.series.length === 1 && mets.length > 1 && model.data.dimensions && model.data.dimensions[1] && payload.columns.indexOf(model.data.dimensions[1]) >= 0) {
        list = [model.data.dimensions[1]];
      }
      var ser = [];
      list.forEach(function (m, si) {
        var soCat = (payload && payload.sort_orders && dim) ? payload.sort_orders[dim] : null;
        var pr = sortP(aggr(payload, idx, dim, m, m ? catOp : "count"), catSort, (ct === "waterfall" || ct === "funnel") ? 60 : topN, soCat);
        var og = (model.data.series || [])[si] || {};
        ser.push({id: og.id || ("series-" + si), name: og.name || (m || "Count"),
          type: og.type || "bar", axis: og.axis || 0, values: pr});
      });
      var secCol = cfg.dual_y || cfg.dual_y_ts || cfg.dual_y_col || cfg.secondary_y_col || cfg.secondary_y || cfg.secondary_metric || null;
      if (secCol && secCol !== "None" && payload.columns.indexOf(secCol) >= 0) {
        var secOp = OPMAP[String(cfg.dual_y_agg || cfg.dual_agg || cfg.secondary_agg || "mean").toLowerCase()] || "mean";
        var secPairs = aggr(payload, idx, dim, secCol, secOp);
        var secMap = Object.create(null);
        secPairs.forEach(function (p) { secMap[String(p[0])] = p[1]; });
        var baseCats = (ser[0] && ser[0].values) ? ser[0].values.map(function (p) { return p[0]; }) : secPairs.map(function (p) { return p[0]; });
        var aligned = baseCats.map(function (c) { return [c, secMap[String(c)] !== undefined ? secMap[String(c)] : null]; });
        var og2 = (model.data.series || [])[ser.length] || {};
        ser.push({id: og2.id || "secondary", name: og2.name || secCol,
          type: og2.type || "line", axis: 1, values: aligned});
      }
      out.data.series = ser;
      return out;
    }
    if (ct === "correlation") {
      var corrCols = (model.data.dimensions || allCols(cfg, ["x", "x_cols"])).filter(function (c) { return payload.columns.indexOf(c) >= 0; });
      if (corrCols.length < 2) return null;
      var cIdxs = corrCols.map(function (c) { return payload.columns.indexOf(c); });
      var cPts = [];
      for (var r0 = 0; r0 < corrCols.length; r0++) {
        for (var c0 = 0; c0 < corrCols.length; c0++) {
          if (r0 === c0) { cPts.push([corrCols[c0], corrCols[r0], 1]); continue; }
          var xs = [], ys = [], ax = payload.rows[cIdxs[r0]] || [], ay = payload.rows[cIdxs[c0]] || [];
          idx.forEach(function (ri2) { var vx = numVal(ax[ri2]), vy = numVal(ay[ri2]); if (vx !== null && vy !== null) { xs.push(vx); ys.push(vy); } });
          if (xs.length < 2) { cPts.push([corrCols[c0], corrCols[r0], null]); continue; }
          var mx = xs.reduce(function (a, b) { return a + b; }, 0) / xs.length, my = ys.reduce(function (a, b) { return a + b; }, 0) / ys.length;
          var num = 0, dx2 = 0, dy2 = 0;
          for (var pi = 0; pi < xs.length; pi++) { var dx = xs[pi] - mx, dy = ys[pi] - my; num += dx * dy; dx2 += dx * dx; dy2 += dy * dy; }
          var den = Math.sqrt(dx2 * dy2);
          cPts.push([corrCols[c0], corrCols[r0], den > 0 ? Number((num / den).toFixed(4)) : 0]);
        }
      }
      out.data.series = [{id: "correlation", name: "Correlation", type: "heatmap", values: cPts}];
      out.display = out.display || {};
      out.display.heatmap_rows = corrCols;
      out.display.heatmap_columns = corrCols;
      return out;
    }
    if (ct === "data_table" || (model.chart_type === "data_table" && ct !== "matrix_table" && ct !== "matrix_heatmap" && (!cfg.index_col || !cfg.columns_col))) {
      var dtCols = (Array.isArray(cfg.columns) && cfg.columns.length)
        ? cfg.columns.filter(function (c) { return payload.columns.indexOf(c) >= 0; })
        : (model.data.dimensions || []).filter(function (c) { return payload.columns.indexOf(c) >= 0; });
      if (!dtCols.length) return null;
      var dtColIdxs = dtCols.map(function (c) { return payload.columns.indexOf(c); });
      var dtOrder = [];
      for (var dri = 0; dri < idx.length; dri++) dtOrder.push(idx[dri]);
      var sortByCol = cfg.sort_by && payload.columns.indexOf(cfg.sort_by) >= 0 ? cfg.sort_by : null;
      if (sortByCol) {
        var sbi = payload.columns.indexOf(sortByCol);
        var sArr = payload.rows[sbi] || [];
        var sdRaw = String(cfg.sort_dir || "").trim().toLowerCase();
        var sDesc = sdRaw.indexOf("desc") === 0 || sdRaw.indexOf("\u2193") >= 0;
        dtOrder.sort(function (a, b) {
          var va = sArr[a], vb = sArr[b];
          var na = numVal(va), nb = numVal(vb);
          if (na !== null && nb !== null) return sDesc ? (nb - na) : (na - nb);
          var sa = strVal(va), sb = strVal(vb);
          if (sa === sb) return 0;
          return sDesc ? (sb < sa ? -1 : 1) : (sa < sb ? -1 : 1);
        });
      }
      var maxRows = parseInt(cfg.max_rows, 10);
      if (!isFinite(maxRows) || maxRows < 1) maxRows = 500;
      var slicedOrder = dtOrder.slice(0, maxRows);
      var flatRows = slicedOrder.map(function (r) {
        return dtColIdxs.map(function (ci) {
          var cell = (payload.rows[ci] || [])[r];
          return cell === undefined ? null : cell;
        });
      });
      out.data.dimensions = dtCols;
      out.data.series = [{id: "table", name: ((model.data.series && model.data.series[0] && model.data.series[0].name) || "Data Table"), type: "table", values: flatRows}];
      out.display = out.display || {};
      out.display.table_has_row_total = false;
      var wantTotals = (cfg.show_totals === true) || (cfg.show_totals !== false && Array.isArray(out.display.table_col_totals) && out.display.table_col_totals.length > 0);
      if (wantTotals) {
        var dtypesMap = payload.dtypes || {};
        out.display.table_col_totals = dtCols.map(function (c, cPos) {
          if (cPos === 0) return "Total (" + dtOrder.length + " rows)";
          var dtKind = dtypesMap[c] || "";
          var ci = dtColIdxs[cPos], colArr = payload.rows[ci] || [];
          var sumV = 0, anyNum = false;
          for (var ti = 0; ti < dtOrder.length; ti++) {
            var qv = numVal(colArr[dtOrder[ti]]);
            if (qv !== null) { sumV += qv; anyNum = true; }
          }
          if (anyNum && (dtKind === "numeric" || dtKind === "number" || dtKind === "")) return sumV;
          return null;
        });
      } else {
        out.display.table_col_totals = [];
      }
      return out;
    }
    if (ct === "matrix_heatmap" || ct === "matrix_table" || model.chart_type === "data_table") {
      var rCol = cfg.index_col || ((model.data.dimensions || [])[0]), cCol = cfg.columns_col || ((model.data.dimensions || [])[1]);
      var vCol = cfg.values_col || ((model.data.dimensions || [])[2]);
      if (!rCol || !cCol || payload.columns.indexOf(rCol) < 0 || payload.columns.indexOf(cCol) < 0) return null;
      var topR = parseInt(cfg.top_n_rows, 10);
      if (!isFinite(topR) || topR < 1) topR = 0;
      var effOp = vCol && payload.columns.indexOf(vCol) >= 0 ? op : "count";
      var xt = buildCrossTab(payload, idx, rCol, cCol, vCol, effOp, cfg.sort_rows || "value_desc", topR);
      if (!xt) return null;
      if (ct === "matrix_table" || model.chart_type === "data_table") {
        var totHdr = ({sum:"Overall Total",mean:"Overall Average",median:"Overall Median",min:"Overall Minimum",max:"Overall Maximum",count:"Overall Count"})[effOp] || "Overall Total";
        var grandLbl = ({sum:"Grand Total",mean:"Overall Average",median:"Overall Median",min:"Overall Minimum",max:"Overall Maximum",count:"Grand Count"})[effOp] || "Grand Total";
        var showRowTot = (cfg.show_row_totals !== undefined) ? Boolean(cfg.show_row_totals) : ((out.display && out.display.table_has_row_total !== undefined) ? Boolean(out.display.table_has_row_total) : true);
        var showColTot = (cfg.show_col_totals !== undefined) ? Boolean(cfg.show_col_totals) : true;
        out.data.dimensions = showRowTot ? [rCol].concat(xt.cols).concat([totHdr]) : [rCol].concat(xt.cols);
        var colBuckets = xt.cols.map(function () { return []; });
        var allBucket = [];
        var tRows = xt.rows.map(function (rk) {
          var rowVals = xt.cols.map(function (ck, ci) {
            var bucket = xt.cells[rk + "\u0000" + ck];
            if (bucket && bucket.length) {
              for (var bi = 0; bi < bucket.length; bi++) {
                colBuckets[ci].push(bucket[bi]);
                allBucket.push(bucket[bi]);
              }
              return calcList(bucket, effOp);
            }
            return null;
          });
          if (showRowTot) {
            var rTot = xt.rowTotals[rk] && xt.rowTotals[rk].length ? calcList(xt.rowTotals[rk], effOp) : null;
            return [rk].concat(rowVals).concat([rTot]);
          }
          return [rk].concat(rowVals);
        });
        out.data.series = [{id: "pivot", name: "Pivot Table", type: "table", values: tRows}];
        out.display = out.display || {};
        out.display.table_hierarchy = [];
        out.display.table_has_row_total = showRowTot;
        if (showColTot) {
          var colTots = [grandLbl].concat(colBuckets.map(function (b) {
            return b.length ? calcList(b, effOp) : null;
          }));
          if (showRowTot) colTots.push(allBucket.length ? calcList(allBucket, effOp) : null);
          out.display.table_col_totals = colTots;
        } else {
          out.display.table_col_totals = [];
        }
        return out;
      }
      var hPts = [], hVals = [];
      xt.rows.forEach(function (rk) {
        xt.cols.forEach(function (ck) {
          var bucket = xt.cells[rk + "\u0000" + ck];
          var val2 = bucket && bucket.length ? calcList(bucket, vCol && payload.columns.indexOf(vCol) >= 0 ? op : "count") : null;
          if (val2 !== null && isFinite(val2)) hVals.push(val2);
          hPts.push([ck, rk, val2]);
        });
      });
      out.data.series = [{id: "matrix", name: ((model.data.series && model.data.series[0] && model.data.series[0].name) || "Matrix"), type: "heatmap", values: hPts}];
      out.display = out.display || {};
      out.display.heatmap_rows = xt.rows;
      out.display.heatmap_columns = xt.cols;
      if (hVals.length) {
        var hmin = Math.min.apply(null, hVals), hmax = Math.max.apply(null, hVals);
        if (hmin === hmax) { hmin -= 0.5; hmax += 0.5; }
        out.display.heatmap_min = hmin;
        out.display.heatmap_max = hmax;
      }
      return out;
    }
    if (ct === "scatter_plot") {
      var sxCol = cfg.x_col || ((model.data.dimensions || [])[0]), syCol = cfg.y_col || ((model.data.dimensions || [])[1]);
      var sxi = sxCol ? payload.columns.indexOf(sxCol) : -1, syi = syCol ? payload.columns.indexOf(syCol) : -1;
      if (sxi < 0 || syi < 0) return null;
      var scCol = cfg.color_col && cfg.color_col !== "None" && payload.columns.indexOf(cfg.color_col) >= 0 ? cfg.color_col : null;
      var ssCol = cfg.size_col && cfg.size_col !== "None" && payload.columns.indexOf(cfg.size_col) >= 0 ? cfg.size_col : null;
      var sci = scCol ? payload.columns.indexOf(scCol) : -1, ssi = ssCol ? payload.columns.indexOf(ssCol) : -1;
      var step = idx.length > 3500 ? Math.ceil(idx.length / 3500) : 1;
      var sGroups = Object.create(null), sRaw = [], szList = [];
      for (var ii = 0; ii < idx.length; ii += step) {
        var rr = idx[ii], vx2 = numVal(payload.rows[sxi][rr]), vy2 = numVal(payload.rows[syi][rr]);
        if (vx2 === null || vy2 === null) continue;
        var sgrp = sci >= 0 ? (strVal(payload.rows[sci][rr]) || "(Missing)") : "__all__";
        var vsz = ssi >= 0 ? numVal(payload.rows[ssi][rr]) : null;
        if (vsz !== null) szList.push(vsz);
        sRaw.push([sgrp, vx2, vy2, vsz]);
      }
      var szMin = szList.length ? Math.min.apply(null, szList) : 0, szMax = szList.length ? Math.max.apply(null, szList) : 0;
      sRaw.forEach(function (item) {
        var pt = [item[1], item[2]];
        if (ssi >= 0 && szList.length) {
          var sv = item[3] !== null ? item[3] : szMin;
          pt.push(szMax > szMin ? 4 + ((sv - szMin) / (szMax - szMin)) * 24 : 12);
        }
        if (!sGroups[item[0]]) sGroups[item[0]] = [];
        sGroups[item[0]].push(pt);
      });
      var sOut = Object.keys(sGroups).sort().map(function (gn) {
        return {id: gn, name: gn === "__all__" ? syCol : gn, type: "scatter", values: sGroups[gn]};
      });
      var trMode = String(cfg.trendline || "None").toLowerCase();
      if (trMode && trMode !== "none" && sRaw.length >= 3) {
        var nPts = sRaw.length, sumX = 0, sumY = 0, sumXY = 0, sumX2 = 0, minX = Infinity, maxX = -Infinity;
        sRaw.forEach(function (it) { sumX += it[1]; sumY += it[2]; sumXY += it[1] * it[2]; sumX2 += it[1] * it[1]; if (it[1] < minX) minX = it[1]; if (it[1] > maxX) maxX = it[1]; });
        var denom = nPts * sumX2 - sumX * sumX;
        if (denom !== 0 && maxX > minX) {
          var slope = (nPts * sumXY - sumX * sumY) / denom, intercept = (sumY - slope * sumX) / nPts;
          sOut.push({id: "trendline", name: "Trend", type: "line", values: [[minX, slope * minX + intercept], [maxX, slope * maxX + intercept]]});
        }
      }
      out.data.series = sOut;
      return out;
    }
    if (ct === "outlier") {
      var oCol = cfg.column || firstCol(cfg, ["columns", "cols"]) || ((model.data.dimensions || [])[1]);
      var oci = oCol ? payload.columns.indexOf(oCol) : -1;
      if (oci < 0) return null;
      var mult = parseFloat(cfg.multiplier);
      if (!isFinite(mult) || mult < 0) mult = 1.5;
      var oPairs = [];
      idx.forEach(function (r) { var nv2 = numVal(payload.rows[oci][r]); if (nv2 !== null) oPairs.push([r, nv2]); });
      if (!oPairs.length) { out.data.series = []; return out; }
      var sortedV = oPairs.map(function (p) { return p[1]; }).sort(function (a, b) { return a - b; });
      function qtile(arr, q) { var pos = (arr.length - 1) * q, b = Math.floor(pos), rest = pos - b; return arr[b + 1] !== undefined ? arr[b] + rest * (arr[b + 1] - arr[b]) : arr[b]; }
      var q1 = qtile(sortedV, 0.25), q3 = qtile(sortedV, 0.75), iqr = q3 - q1, loB = q1 - mult * iqr, hiB = q3 + mult * iqr;
      var normPts = [], outPts = [];
      oPairs.forEach(function (p) { if (p[1] < loB || p[1] > hiB) outPts.push(p); else normPts.push(p); });
      out.data.series = [
        {id: "normal", name: "Normal", type: "scatter", values: normPts},
        {id: "outliers", name: "Outliers", type: "scatter", values: outPts}
      ];
      return out;
    }
    if (ct === "map_plot") {
      var mapMeta = (model.data && model.data.map) || {};
      if (mapMeta.mode === "choropleth" && mapMeta.key_map) {
        var gCol = cfg.geo_col || cfg.location_col || ((model.data.dimensions || [])[0]);
        var gci = gCol ? payload.columns.indexOf(gCol) : -1;
        if (gci < 0) return null;
        var fillDim = (model.data.dimensions || [])[1];
        var mvCand = (fillDim && fillDim !== "Rows" && payload.columns.indexOf(fillDim) >= 0)
          ? fillDim
          : ((cfg.color_col && cfg.color_col !== "None" && payload.columns.indexOf(cfg.color_col) >= 0) ? cfg.color_col : cfg.value_col);
        var mvCol = mvCand && mvCand !== "None" && payload.columns.indexOf(mvCand) >= 0 ? mvCand : null;
        var mvi = mvCol ? payload.columns.indexOf(mvCol) : -1;
        var mop = OPMAP[String(cfg.agg_func || cfg.agg || "sum").toLowerCase()] || "sum";
        if (!mvCol) mop = "count";
        var mBuckets = Object.create(null);
        idx.forEach(function (r) {
          var rawG = payload.rows[gci][r];
          if (rawG === null || rawG === undefined) return;
          var iso = mapMeta.key_map[String(rawG)];
          if (!iso) return;
          if (!mBuckets[iso]) mBuckets[iso] = [];
          mBuckets[iso].push(mvi >= 0 ? numVal(payload.rows[mvi][r]) : 1);
        });
        var mRows = [], mVals = [], nmap = mapMeta.name_map || {};
        Object.keys(mBuckets).forEach(function (iso) {
          var v3 = calcList(mBuckets[iso], mop);
          if (isFinite(v3)) { mVals.push(v3); mRows.push([iso, v3, nmap[iso] || iso, {}]); }
        });
        var ms0 = (model.data.series || [])[0] || {};
        out.data.series = [{id: ms0.id || "choropleth", name: ms0.name || model.title, type: "map", values: mRows}];
        if (mVals.length && out.display) {
          var mlo = Math.min.apply(null, mVals), mhi = Math.max.apply(null, mVals);
          out.display.heatmap_min = mlo;
          out.display.heatmap_max = mhi === mlo ? mlo + 1 : mhi;
        }
        return out;
      }
      var latC = cfg.swap_lat_lon ? cfg.lon_col : cfg.lat_col;
      var lonC = cfg.swap_lat_lon ? cfg.lat_col : cfg.lon_col;
      var locC = cfg.location_col || cfg.geo_col;
      var colC = cfg.color_col && cfg.color_col !== "None" && payload.columns.indexOf(cfg.color_col) >= 0 ? cfg.color_col : null;
      var sizC = cfg.size_col && cfg.size_col !== "None" && payload.columns.indexOf(cfg.size_col) >= 0 ? cfg.size_col : null;
      var lati = latC ? payload.columns.indexOf(latC) : -1, loni = lonC ? payload.columns.indexOf(lonC) : -1;
      var loci = locC ? payload.columns.indexOf(locC) : -1, coli = colC ? payload.columns.indexOf(colC) : -1;
      var sizi = sizC ? payload.columns.indexOf(sizC) : -1;
      var cmap = mapMeta.center_map || null;
      var hDims = [cfg.hover_dim1, cfg.hover_dim2].filter(function (c) { return c && c !== "None" && payload.columns.indexOf(c) >= 0; });
      var hDimIdx = hDims.map(function (c) { return payload.columns.indexOf(c); });
      var hVals = [];
      [["hover_val1", "hover_val1_agg"], ["hover_val2", "hover_val2_agg"]].forEach(function (pair) {
        var vc = cfg[pair[0]];
        if (vc && vc !== "None" && payload.columns.indexOf(vc) >= 0) {
          var opk = OPMAP[String(cfg[pair[1]] || "sum").toLowerCase()] || "sum";
          hVals.push({col: vc, ci: payload.columns.indexOf(vc), op: opk, label: opk.toUpperCase() + "(" + vc + ")"});
        }
      });
      // Map category -> existing itemColor from baseline model so filtered slices keep identical hues
      var catColorMap = Object.create(null), isCatModel = false;
      (model.data.series || []).forEach(function (ser) {
        var pts = ser && ser.values;
        if (Array.isArray(pts) && pts.length && pts[0] && pts[0].itemColor) {
          isCatModel = true;
          catColorMap[String(ser.name)] = pts[0].itemColor;
        }
      });
      var fallbackCatPalette = ["#4361ee", "#f72585", "#06d6a0", "#ffbe0b", "#7209b7", "#fb5607", "#3a86ff", "#8338ec"];
      function _validCoord(lon, lat) {
        return lon !== null && lat !== null && isFinite(lon) && isFinite(lat) && lat >= -90 && lat <= 90 && lon >= -180 && lon <= 180;
      }
      function _scaleSize(vals, v, loPx, hiPx) {
        if (!vals.length || v === null || !isFinite(v)) return Math.max(loPx, 8);
        var slo = Math.min.apply(null, vals), shi = Math.max.apply(null, vals);
        if (shi <= slo) return Math.max(loPx, 8);
        var t = Math.max(0, Math.min(1, (v - slo) / (shi - slo)));
        return loPx + Math.sqrt(t) * (hiPx - loPx);
      }
      if ((lati >= 0 && loni >= 0) || (loci >= 0 && cmap)) {
        var mvCol2 = cfg.value_col && cfg.value_col !== "None" && payload.columns.indexOf(cfg.value_col) >= 0 ? cfg.value_col : null;
        var mvi2 = mvCol2 ? payload.columns.indexOf(mvCol2) : -1;
        var mop2 = OPMAP[String(cfg.agg_func || cfg.agg || "mean").toLowerCase()] || "mean";
        var sLo = Number((out.display && out.display.map_marker_min) || 4), sHi = Number((out.display && out.display.map_marker_max) || 22);
        var metricKeyCol = mvCol2 || (coli >= 0 && !isCatModel ? colC : null);
        var meti2 = mvi2 >= 0 ? mvi2 : (coli >= 0 && !isCatModel ? coli : -1);
        var grpLoc = !!(loci >= 0 && metricKeyCol && !(loci >= 0 && colC && !mvCol2));

        if (mapMeta.mode === "density" && !grpLoc && lati >= 0 && loni >= 0) {
          var cells = Object.create(null);
          idx.forEach(function (r) {
            var mlon = numVal(payload.rows[loni][r]), mlat = numVal(payload.rows[lati][r]);
            if (!_validCoord(mlon, mlat)) return;
            var yb = Math.max(0, Math.min(44, Math.floor((Math.max(-90, Math.min(90, mlat)) + 90) * 0.25)));
            var xb = Math.max(0, Math.min(44, Math.floor((Math.max(-180, Math.min(180, mlon)) + 180) * 0.125)));
            var ck = yb + ":" + xb;
            if (!cells[ck]) {
              cells[ck] = {latSum: 0, lonSum: 0, n: 0, met: [], siz: [], ext: hVals.map(function () { return []; }), dim0: {}};
            }
            var c = cells[ck];
            c.latSum += mlat; c.lonSum += mlon; c.n += 1;
            if (meti2 >= 0) { var mv = numVal(payload.rows[meti2][r]); if (mv !== null) c.met.push(mv); }
            if (sizi >= 0) { var sv = numVal(payload.rows[sizi][r]); if (sv !== null) c.siz.push(sv); }
            hDimIdx.forEach(function (di, idxD) {
              if (c.dim0[idxD] === undefined) { var dv = strVal(payload.rows[di][r]); if (dv) c.dim0[idxD] = dv; }
            });
            hVals.forEach(function (hv, idxV) {
              var ev = numVal(payload.rows[hv.ci][r]); if (ev !== null) c.ext[idxV].push(ev);
            });
          });
          var dKeys = Object.keys(cells), dMetrics = [], dSizes = [];
          var dItems = dKeys.map(function (ck) {
            var c = cells[ck], val = meti2 >= 0 ? calcList(c.met, mop2) : c.n;
            var sv = sizi >= 0 ? calcList(c.siz, mop2) : null;
            if (isFinite(val)) dMetrics.push(val);
            if (sv !== null && isFinite(sv)) dSizes.push(sv);
            var det = {"Rows in cell": c.n};
            hDims.forEach(function (dn, idxD) { if (c.dim0[idxD] !== undefined) det[dn] = c.dim0[idxD]; });
            hVals.forEach(function (hv, idxV) { det[hv.label] = calcList(c.ext[idxV], hv.op); });
            return {lon: c.lonSum / c.n, lat: c.latSum / c.n, val: val, sv: sv, det: det};
          });
          var dPts = dItems.map(function (it) {
            var vArr = [it.lon, it.lat, it.val];
            if (sizi >= 0) vArr.push(_scaleSize(dSizes, it.sv, 6, 28));
            return {name: "Density", value: vArr, details: it.det};
          });
          out.data.series = [{id: "density", name: "Density", type: "heatmap", values: dPts}];
          if (dMetrics.length && out.display) {
            var dlo = Math.min.apply(null, dMetrics), dhi = Math.max.apply(null, dMetrics);
            out.display.heatmap_min = dlo; out.display.heatmap_max = dhi === dlo ? dlo + 1 : dhi;
            out.display.heatmap_color_min = dlo; out.display.heatmap_color_max = out.display.heatmap_max;
          }
          return out;
        }

        if (grpLoc) {
          var locBk = Object.create(null);
          idx.forEach(function (r) {
            var lv = strVal(payload.rows[loci][r]);
            if (!lv) return;
            var lonLat = (lati >= 0 && loni >= 0) ? [numVal(payload.rows[loni][r]), numVal(payload.rows[lati][r])] : (cmap ? cmap[lv] : null);
            if (!lonLat || !_validCoord(lonLat[0], lonLat[1])) return;
            if (!locBk[lv]) locBk[lv] = {pt: lonLat, vals: [], cols: [], siz: [], dims: {}, ext: hVals.map(function () { return []; })};
            var b = locBk[lv];
            b.vals.push(meti2 >= 0 ? (numVal(payload.rows[meti2][r]) || 0) : 1);
            if (coli >= 0) b.cols.push(isCatModel ? strVal(payload.rows[coli][r]) : numVal(payload.rows[coli][r]));
            if (sizi >= 0) { var sv2 = numVal(payload.rows[sizi][r]); if (sv2 !== null) b.siz.push(sv2); }
            hDimIdx.forEach(function (di, idxD) { if (b.dims[idxD] === undefined) { var dv = strVal(payload.rows[di][r]); if (dv) b.dims[idxD] = dv; } });
            hVals.forEach(function (hv, idxV) { var ev = numVal(payload.rows[hv.ci][r]); if (ev !== null) b.ext[idxV].push(ev); });
          });
          var lKeys = Object.keys(locBk), lSizes = [], lNums = [], grpMap = Object.create(null), catList = [];
          lKeys.forEach(function (lv) {
            var b = locBk[lv];
            if (sizi >= 0) { var sr = calcList(b.siz, mop2); if (isFinite(sr)) { b.szVal = sr; lSizes.push(sr); } }
          });
          var aggTitlePfx = mop2 === "mean" ? "AVG" : mop2.toUpperCase();
          var vTitle = String((out.display && out.display.map_value_title) || "");
          lKeys.forEach(function (lv) {
            var b = locBk[lv], v = calcList(b.vals, mop2);
            var cLab = coli >= 0 && isCatModel ? String(b.cols.find(function (x) { return x !== null && x !== ""; }) || "Other") : "__all__";
            var cNum = (coli >= 0 && !isCatModel) ? calcList(b.cols, mop2) : v;
            if (isFinite(cNum)) lNums.push(cNum);
            var sPx = sizi >= 0 ? _scaleSize(lSizes, b.szVal, sLo, sHi) : 8;
            var det = {};
            if (mvCol2 && coli >= 0 && !isCatModel && mvCol2 !== colC) {
              var mLbl = aggTitlePfx + "(" + mvCol2 + ")";
              if (mLbl !== vTitle) det[mLbl] = v;
            }
            if (sizi >= 0 && sizC) {
              var sLbl = aggTitlePfx + "(" + sizC + ")";
              if (sLbl !== vTitle && det[sLbl] === undefined) det[sLbl] = b.szVal;
            }
            hDims.forEach(function (dn, idxD) { if (b.dims[idxD] !== undefined) det[dn] = b.dims[idxD]; });
            hVals.forEach(function (hv, idxV) { det[hv.label] = calcList(b.ext[idxV], hv.op); });
            if (!grpMap[cLab]) { grpMap[cLab] = []; catList.push(cLab); }
            var ptObj = {name: lv, displayName: lv, value: [b.pt[0], b.pt[1], cNum, sPx], details: det};
            if (isCatModel) ptObj.itemColor = catColorMap[cLab] || fallbackCatPalette[catList.indexOf(cLab) % fallbackCatPalette.length];
            grpMap[cLab].push(ptObj);
          });
          out.data.series = catList.map(function (cLab, ci2) {
            return {id: "locations-" + ci2, name: isCatModel ? cLab : (colC || "Locations"), type: "scatter", values: grpMap[cLab]};
          }).sort(function (a, b) { return (b.values ? b.values.length : 0) - (a.values ? a.values.length : 0); });
          if (lNums.length && out.display && !isCatModel) {
            var llo = Math.min.apply(null, lNums), lhi = Math.max.apply(null, lNums);
            out.display.heatmap_min = llo; out.display.heatmap_max = lhi === llo ? llo + 1 : lhi;
          }
          return out;
        }
        if (lati >= 0 && loni >= 0) {
          var mStep = idx.length > 3500 ? Math.ceil(idx.length / 3500) : 1;
          var rSizes = [], rNums = [], rRows = [];
          for (var mi3 = 0; mi3 < idx.length; mi3 += mStep) {
            var mr = idx[mi3], mlon = numVal(payload.rows[loni][mr]), mlat = numVal(payload.rows[lati][mr]);
            if (!_validCoord(mlon, mlat)) continue;
            var mval = (coli >= 0 && !isCatModel) ? numVal(payload.rows[coli][mr]) : (mvi2 >= 0 ? numVal(payload.rows[mvi2][mr]) : 1);
            var sv3 = sizi >= 0 ? numVal(payload.rows[sizi][mr]) : null;
            if (sv3 !== null && isFinite(sv3)) rSizes.push(sv3);
            if (mval !== null && isFinite(mval) && !isCatModel) rNums.push(mval);
            rRows.push({mr: mr, lon: mlon, lat: mlat, val: mval, sv: sv3});
          }
          var rGrp = Object.create(null), rCats = [];
          var rTitle = String((out.display && out.display.map_value_title) || "");
          rRows.forEach(function (it) {
            var cLab = (coli >= 0 && isCatModel) ? String(strVal(payload.rows[coli][it.mr]) || "Other") : "__all__";
            if (!rGrp[cLab]) { rGrp[cLab] = []; rCats.push(cLab); }
            var mlbl = loci >= 0 ? strVal(payload.rows[loci][it.mr]) : "";
            var det = {};
            if (coli >= 0 && colC && colC !== rTitle) det[colC] = strVal(payload.rows[coli][it.mr]);
            if (sizi >= 0 && sizC && sizC !== rTitle && it.sv !== null && det[sizC] === undefined) det[sizC] = it.sv;
            hDims.forEach(function (dn, idxD) { var dv = strVal(payload.rows[hDimIdx[idxD]][it.mr]); if (dv) det[dn] = dv; });
            hVals.forEach(function (hv) { var ev = numVal(payload.rows[hv.ci][it.mr]); if (ev !== null) det[hv.label] = ev; });
            var pt = {name: mlbl || "Location", displayName: mlbl || "Location", value: [it.lon, it.lat, it.val, sizi >= 0 ? _scaleSize(rSizes, it.sv, sLo, sHi) : 8], details: det};
            if (isCatModel) pt.itemColor = catColorMap[cLab] || fallbackCatPalette[rCats.indexOf(cLab) % fallbackCatPalette.length];
            rGrp[cLab].push(pt);
          });
          out.data.series = rCats.map(function (cLab, ci3) {
            return {id: "locations-" + ci3, name: isCatModel ? cLab : (colC || "Locations"), type: "scatter", values: rGrp[cLab]};
          }).sort(function (a, b) { return (b.values ? b.values.length : 0) - (a.values ? a.values.length : 0); });
          if (rNums.length && out.display && !isCatModel) {
            var rlo = Math.min.apply(null, rNums), rhi = Math.max.apply(null, rNums);
            out.display.heatmap_min = rlo; out.display.heatmap_max = rhi === rlo ? rlo + 1 : rhi;
          }
          return out;
        }
      }
    }
    if (ct === "sankey") {
      var src = cfg.source_col, dst = cfg.target_col, val = cfg.value_col;
      if (!src || !dst || payload.columns.indexOf(src) < 0 || payload.columns.indexOf(dst) < 0 || src === dst) return null;
      var stCols = [src, dst];
      ["stage3_col", "stage4_col"].forEach(function (k) {
        var c = cfg[k];
        if (c && c !== "None" && payload.columns.indexOf(c) >= 0 && stCols.indexOf(c) < 0) stCols.push(c);
      });
      var multiSt = stCols.length > 2;
      var hasVal = !!(val && val !== "Row count" && payload.columns.indexOf(val) >= 0);
      var vi0 = hasVal ? payload.columns.indexOf(val) : -1;
      var entC = cfg.entity_col && cfg.entity_col !== "None" ? cfg.entity_col : null;
      var ei0 = (entC && payload.columns.indexOf(entC) >= 0) ? payload.columns.indexOf(entC) : -1;
      var skLinks = [];
      for (var si = 0; si < stCols.length - 1; si++) {
        var ciA = payload.columns.indexOf(stCols[si]), ciB = payload.columns.indexOf(stCols[si + 1]);
        var pairMap = Object.create(null);
        idx.forEach(function (r) {
          var a = strVal(payload.rows[ciA][r]), b = strVal(payload.rows[ciB][r]);
          if (!a || !b) return;
          var sn = multiSt ? ((si + 1) + ": " + a) : a;
          var tn = multiSt ? ((si + 2) + ": " + b) : b;
          if (sn === tn) return;
          var k = sn + "\u0000" + tn;
          if (!pairMap[k]) pairMap[k] = {source: sn, target: tn, vals: [], ents: []};
          pairMap[k].vals.push(vi0 >= 0 ? numVal(payload.rows[vi0][r]) : 1);
          if (op === "nunique") pairMap[k].ents.push(ei0 >= 0 ? payload.rows[ei0][r] : (vi0 >= 0 ? payload.rows[vi0][r] : r));
        });
        Object.keys(pairMap).forEach(function (k) {
          var q = pairMap[k], v = advCalc(q.vals, q.ents, op);
          if (isFinite(v) && v > 0) skLinks.push({source: q.source, target: q.target, value: v, stage: si + 1});
        });
      }
      skLinks.sort(function (a, b) { return b.value - a.value; });
      var skAdj = Object.create(null), dagLinks = [];
      function _skReaches(start, goal) {
        var st = [start], vis = Object.create(null);
        while (st.length) {
          var cur = st.pop();
          if (cur === goal) return true;
          if (vis[cur]) continue;
          vis[cur] = true;
          (skAdj[cur] || []).forEach(function (nx) { st.push(nx); });
        }
        return false;
      }
      skLinks.forEach(function (lk) {
        if (_skReaches(lk.target, lk.source)) return;
        if (!skAdj[lk.source]) skAdj[lk.source] = [];
        skAdj[lk.source].push(lk.target);
        dagLinks.push(lk);
      });
      var rawCapS = String(cfg.top_n || "120").trim().toLowerCase();
      var skCap = rawCapS === "all" ? null : Math.max(10, Math.min(1000, parseInt(rawCapS, 10) || 120));
      var keptSk = skCap ? dagLinks.slice(0, skCap) : dagLinks;
      var nodeMap = Object.create(null), skFlow = 0;
      keptSk.forEach(function (lk) { nodeMap[lk.source] = true; nodeMap[lk.target] = true; skFlow += lk.value; });
      out.data.sankey = {nodes: Object.keys(nodeMap).sort().map(function (n) { return {name: n}; }), links: keptSk, total_flow: skFlow};
      return out;
    }
    if (ct === "sunburst") {
      var paths = allCols(cfg, ["path_cols"]);
      if (!paths.length) paths = (model.data.dimensions || []).slice(0, 3);
      var cols = paths.map(function (c) { return payload.columns.indexOf(c); }).filter(function (ci) { return ci >= 0; });
      if (!cols.length) return null;
      var mv = firstCol(cfg, METK), mi = (mv && mv !== "Row count") ? payload.columns.indexOf(mv) : -1;
      var entSb = cfg.entity_col && cfg.entity_col !== "None" ? cfg.entity_col : null;
      var eiSb = (entSb && payload.columns.indexOf(entSb) >= 0) ? payload.columns.indexOf(entSb) : -1;
      var nullPol = String(cfg.null_policy || "exclude").toLowerCase();
      var sbSort = String(cfg.sunburst_sort || (out.display && out.display.sunburst_sort) || "desc").toLowerCase();
      var rawCapSb = String(cfg.top_n || "15").trim().toLowerCase();
      var sbCap = rawCapSb === "all" ? null : Math.max(3, Math.min(100, parseInt(rawCapSb, 10) || 15));
      var groups = Object.create(null), groupOrder = [];
      idx.forEach(function (r) {
        var key = [], bad = false;
        for (var i = 0; i < cols.length; i++) {
          var s = strVal(payload.rows[cols[i]][r]);
          if (!s) { if (nullPol === "unknown") s = "Unknown"; else { bad = true; break; } }
          key.push(s);
        }
        if (bad) return;
        var k = key.join("\u001f");
        if (!groups[k]) { groups[k] = {key: key, values: [], ents: []}; groupOrder.push(k); }
        groups[k].values.push(mi < 0 ? 1 : numVal(payload.rows[mi][r]));
        if (op === "nunique") groups[k].ents.push(eiSb >= 0 ? payload.rows[eiSb][r] : (mi >= 0 ? payload.rows[mi][r] : r));
      });
      var root = {name: "All", children: [], _childMap: Object.create(null)};
      groupOrder.forEach(function (k) {
        var g = groups[k], v = advCalc(g.values, g.ents, op);
        if (!isFinite(v) || v < 0) return;
        var node = root;
        for (var gi = 0; gi < g.key.length; gi++) {
          var name = g.key[gi];
          var child = node._childMap[name];
          if (!child) {
            child = {name: name, children: [], _childMap: Object.create(null)};
            node._childMap[name] = child;
            node.children.push(child);
          }
          node = child;
        }
        node.value = (node.value || 0) + v;
      });
      function finishSb(n) {
        if (n._childMap) delete n._childMap;
        if (n.children && n.children.length) {
          n.children.forEach(finishSb);
          if (sbSort === "asc") n.children.sort(function (a, b) { return (a.value || 0) - (b.value || 0); });
          else if (sbSort === "desc") n.children.sort(function (a, b) { return (b.value || 0) - (a.value || 0); });
          if (sbCap && n.children.length > sbCap) {
            var head = n.children.slice(0, sbCap - 1), tail = n.children.slice(sbCap - 1);
            var oSum = tail.reduce(function (a, b) { return a + (b.value || 0); }, 0);
            if (oSum > 0) head.push({name: "Other (" + tail.length + ")", value: oSum, _is_other: true});
            n.children = head;
          }
          n.value = n.children.reduce(function (a, b) { return a + (b.value || 0); }, 0);
        } else {
          delete n.children;
        }
      }
      finishSb(root);
      out.data.tree = [root];
      return out;
    }
    if (ct === "calendar_heatmap") {
      var dc = cfg.date_col, dci = payload.columns.indexOf(dc);
      var vc = firstCol(cfg, METK), vci = (vc && vc !== "Row count") ? payload.columns.indexOf(vc) : -1;
      var entCa = cfg.entity_col && cfg.entity_col !== "None" ? cfg.entity_col : null;
      var eiCa = (entCa && payload.columns.indexOf(entCa) >= 0) ? payload.columns.indexOf(entCa) : -1;
      if (dci < 0) return null;
      var days = Object.create(null);
      idx.forEach(function (r) {
        var raw = strVal(payload.rows[dci][r]), date = raw.slice(0, 10);
        if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return;
        if (!days[date]) days[date] = {vals: [], ents: []};
        days[date].vals.push(vci < 0 ? 1 : numVal(payload.rows[vci][r]));
        if (op === "nunique") days[date].ents.push(eiCa >= 0 ? payload.rows[eiCa][r] : (vci >= 0 ? payload.rows[vci][r] : r));
      });
      var sDays = Object.keys(days).sort(), daily = [];
      var dayMap = Object.create(null);
      sDays.forEach(function (d) { dayMap[d] = advCalc(days[d].vals, days[d].ents, op); });
      if (String(cfg.missing_policy || "blank").toLowerCase() === "zero" && sDays.length) {
        var t0 = Date.parse(sDays[0] + "T00:00:00Z"), t1 = Date.parse(sDays[sDays.length - 1] + "T00:00:00Z");
        if (isFinite(t0) && isFinite(t1) && (t1 - t0) / 86400000 <= 3660) {
          for (var t = t0; t <= t1; t += 86400000) {
            var ds = new Date(t).toISOString().slice(0, 10);
            daily.push([ds, Object.prototype.hasOwnProperty.call(dayMap, ds) ? dayMap[ds] : 0]);
          }
        } else {
          sDays.forEach(function (d) { daily.push([d, dayMap[d]]); });
        }
      } else {
        sDays.forEach(function (d) { daily.push([d, dayMap[d]]); });
      }
      if (daily.length && out.display) {
        var sortedV = daily.map(function (p) { return p[1]; }).filter(function (v) { return isFinite(v); }).sort(function (a, b) { return a - b; });
        var cLo = sortedV[0], cHi = sortedV[sortedV.length - 1];
        if (String(cfg.color_scale_mode || "minmax").toLowerCase() === "robust" && sortedV.length >= 20) {
          cLo = sortedV[Math.floor(sortedV.length * 0.05)];
          cHi = sortedV[Math.min(sortedV.length - 1, Math.floor(sortedV.length * 0.95))];
        }
        out.display.heatmap_color_min = cLo;
        out.display.heatmap_color_max = cHi <= cLo ? cLo + 1 : cHi;
      }
      out.data.calendar = {values: daily, range: sDays.length ? [sDays[0], sDays[sDays.length - 1]] : []};
      return out;
    }
    if (ct === "waterfall") {
      var wfDim = firstCol(cfg, ["x", "x_cols"]) || (model.data.dimensions && model.data.dimensions[0]);
      var wdi = wfDim ? payload.columns.indexOf(wfDim) : -1;
      if (wdi < 0) return null;
      var wfVal = firstCol(cfg, METK), wvi = (wfVal && wfVal !== "Row count") ? payload.columns.indexOf(wfVal) : -1;
      var wfOrdC = cfg.order_col && cfg.order_col !== "None" ? payload.columns.indexOf(cfg.order_col) : -1;
      var wfStC = cfg.step_type_col && cfg.step_type_col !== "None" ? payload.columns.indexOf(cfg.step_type_col) : -1;
      var wfBrkC = cfg.breakdown_col && cfg.breakdown_col !== "None" ? payload.columns.indexOf(cfg.breakdown_col) : -1;
      var wfEntC = cfg.entity_col && cfg.entity_col !== "None" ? payload.columns.indexOf(cfg.entity_col) : -1;
      var wfBuckets = Object.create(null), wfSrcOrder = [];
      idx.forEach(function (r, seqPos) {
        var dk = strVal(payload.rows[wdi][r]);
        if (!dk) return;
        if (!wfBuckets[dk]) {
          wfBuckets[dk] = {name: dk, vals: [], ents: [], srcOrd: seqPos, usrOrd: null, stepType: null, brk: Object.create(null)};
          wfSrcOrder.push(dk);
        }
        var b = wfBuckets[dk];
        var v = wvi >= 0 ? numVal(payload.rows[wvi][r]) : 1;
        b.vals.push(v);
        if (op === "nunique") b.ents.push(wfEntC >= 0 ? payload.rows[wfEntC][r] : (wvi >= 0 ? payload.rows[wvi][r] : r));
        if (wfOrdC >= 0 && b.usrOrd === null) b.usrOrd = payload.rows[wfOrdC][r];
        if (wfStC >= 0 && !b.stepType) b.stepType = strVal(payload.rows[wfStC][r]);
        if (wfBrkC >= 0) {
          var bk = strVal(payload.rows[wfBrkC][r]);
          if (bk) {
            if (!b.brk[bk]) b.brk[bk] = [];
            b.brk[bk].push(v);
          }
        }
      });
      var wfRows = wfSrcOrder.map(function (dk) {
        var b = wfBuckets[dk];
        var contribs = [];
        if (wfBrkC >= 0) {
          contribs = Object.keys(b.brk).map(function (bk) {
            return {name: bk, value: calcList(b.brk[bk], op === "nunique" ? "count" : op)};
          }).sort(function (a, b2) { return Math.abs(b2.value) - Math.abs(a.value); }).slice(0, 6);
        }
        return {name: b.name, value: advCalc(b.vals, b.ents, op), srcOrd: b.srcOrd, usrOrd: b.usrOrd, stepType: b.stepType, contributors: contribs};
      });
      var wfMode = String(cfg.order_mode || "source").toLowerCase();
      if (wfMode === "order_col" && wfOrdC >= 0) {
        wfRows.sort(function (a, b) {
          var na = numVal(a.usrOrd), nb = numVal(b.usrOrd);
          if (na !== null && nb !== null) return na - nb;
          return String(a.usrOrd || "").localeCompare(String(b.usrOrd || ""));
        });
      } else if (wfMode === "category_asc" || wfMode === "alpha") {
        wfRows.sort(function (a, b) { return a.name.localeCompare(b.name); });
      } else if (wfMode === "value_desc") {
        wfRows.sort(function (a, b) { return b.value - a.value; });
      } else if (wfMode === "value_asc") {
        wfRows.sort(function (a, b) { return a.value - b.value; });
      }
      var wfCapRaw = String(cfg.top_n || "60").trim().toLowerCase();
      var wfCap = wfCapRaw === "all" ? null : Math.max(3, Math.min(300, parseInt(wfCapRaw, 10) || 60));
      if (wfCap) wfRows = wfRows.slice(0, wfCap);
      var runningWf = Number((out.display && out.display.waterfall_start) || 0);
      var wfSteps = [], wfTotals = [], wfPairs = [];
      wfRows.forEach(function (r) {
        var st = String(r.stepType || "").trim().toLowerCase(), nl = r.name.trim().toLowerCase();
        if (!st) {
          if (nl === "start" || nl === "opening" || nl === "opening balance" || nl === "initial") st = "start";
          else if (nl.indexOf("subtotal") >= 0) st = "subtotal";
          else if (nl === "total" || nl === "net total" || nl === "ending balance" || nl === "closing balance" || nl === "grand total") st = "total";
          else st = "delta";
        }
        var startV = 0, endV = 0, val = r.value, kindSt = "increase";
        if (st === "start" || st === "opening" || st === "initial") {
          kindSt = "start"; startV = 0; endV = val; runningWf = val; wfTotals.push(r.name);
        } else if (st === "subtotal" || st === "sub-total") {
          kindSt = "subtotal"; startV = 0; endV = runningWf; val = runningWf; wfTotals.push(r.name);
        } else if (st === "total" || st === "end" || st === "ending") {
          kindSt = "total";
          endV = (wfStC >= 0 || val !== 0) ? val : runningWf;
          val = endV; runningWf = endV; wfTotals.push(r.name);
        } else {
          kindSt = val >= 0 ? "increase" : "decrease";
          startV = runningWf; runningWf += val; endV = runningWf;
        }
        wfSteps.push({name: r.name, value: val, step_type: kindSt, start: startV, end: endV,
          is_total: kindSt === "start" || kindSt === "subtotal" || kindSt === "total", contributors: r.contributors});
        wfPairs.push([r.name, val]);
      });
      var wfS0 = (out.data.series || [])[0] || {};
      out.data.series = [{id: wfS0.id || "wf", name: wfS0.name || "value", type: "bar", values: wfPairs}];
      out.data.waterfall_totals = wfTotals;
      out.data.waterfall_steps = wfSteps;
      return out;
    }
    if (ct === "radial_gauge") {
      var gValCol = firstCol(cfg, METK);
      var gVi = (gValCol && gValCol !== "Row count") ? payload.columns.indexOf(gValCol) : -1;
      var gTgtMode = String(cfg.target_mode || "").trim().toLowerCase();
      var gTgtCol = (cfg.target_col && cfg.target_col !== "None") ? cfg.target_col : null;
      var gTgtRowCount = gTgtCol === "Row count";
      var gTi = (gTgtCol && !gTgtRowCount) ? payload.columns.indexOf(gTgtCol) : -1;
      var gRawTOp = String(cfg.target_agg || op || "mean").trim().toLowerCase();
      var gTOp = gRawTOp === "avg" ? "mean" : (gRawTOp === "distinct" || gRawTOp === "distinct count" ? "nunique" : (gRawTOp === "row count" ? "count" : gRawTOp));
      var gVals = [], gEnts = [], gTgts = [], gTgtEnts = [];
      idx.forEach(function (r) {
        var v = gVi >= 0 ? numVal(payload.rows[gVi][r]) : 1;
        if (v !== null && isFinite(v)) gVals.push(v);
        if (op === "nunique") gEnts.push(gVi >= 0 ? payload.rows[gVi][r] : r);
        if (gTi >= 0) {
          var rawTv = payload.rows[gTi][r];
          if (gTOp === "nunique") {
            if (rawTv !== null && rawTv !== undefined && rawTv !== "") gTgtEnts.push(rawTv);
          } else if (gTOp === "count") {
            if (rawTv !== null && rawTv !== undefined && rawTv !== "") gTgts.push(1);
          } else {
            var tv = numVal(rawTv);
            if (tv !== null && isFinite(tv)) gTgts.push(tv);
          }
        }
      });
      var gNewVal = advCalc(gVals, gEnts, gVi >= 0 ? op : "count");
      if (!isFinite(gNewVal)) gNewVal = 0;
      var prevGauge = Object.assign({}, (model.data && model.data.gauge) || {});
      var gNewTgt = prevGauge.target != null ? Number(prevGauge.target) : null;
      if (gTgtMode === "none") {
        gNewTgt = null;
      } else if (gTgtMode === "manual number" || gTgtMode === "manual") {
        var parsedM = Number(String(cfg.target_value || "").replace(/,/g, ""));
        gNewTgt = isFinite(parsedM) && String(cfg.target_value || "").trim() !== "" ? parsedM : gNewTgt;
      } else if (gTgtRowCount) {
        gNewTgt = idx.length;
      } else if (gTi >= 0) {
        gNewTgt = advCalc(gTgts, gTgtEnts, gTOp);
      }
      var gMinV = prevGauge.min != null ? Number(prevGauge.min) : 0;
      var gMaxV = prevGauge.max != null ? Number(prevGauge.max) : 100;
      if (gMaxV <= gMinV) gMaxV = gMinV + 100;
      var gSpanV = Math.max(gMaxV - gMinV, 1e-9);
      prevGauge.value = gNewVal;
      prevGauge.target = gNewTgt;
      prevGauge.pct_of_max = Math.round(((gNewVal - gMinV) / gSpanV) * 10000) / 100;
      prevGauge.pct_of_target = (gNewTgt !== null && Math.abs(gNewTgt) > 1e-12)
        ? Math.round((gNewVal / gNewTgt) * 10000) / 100 : null;
      prevGauge.delta_target = gNewTgt !== null ? Math.round((gNewVal - gNewTgt) * 10000) / 10000 : null;
      out.data.gauge = prevGauge;
      var gS0 = (out.data.series && out.data.series[0]) || {id: gValCol || "count", name: prevGauge.metric_name || "Value", type: "gauge"};
      out.data.series = [Object.assign({}, gS0, {values: [[gS0.name || prevGauge.metric_name || "Value", gNewVal]]})];
      return out;
    }
    if (ct === "funnel") {
      var fnDim = firstCol(cfg, ["x", "x_cols"]) || (model.data.dimensions && model.data.dimensions[0]);
      var fdi = fnDim ? payload.columns.indexOf(fnDim) : -1;
      if (fdi < 0) return null;
      var fnVal = firstCol(cfg, METK), fvi = (fnVal && fnVal !== "Row count") ? payload.columns.indexOf(fnVal) : -1;
      var fnOrdC = cfg.order_col && cfg.order_col !== "None" ? payload.columns.indexOf(cfg.order_col) : -1;
      var fnEntC = cfg.entity_col && cfg.entity_col !== "None" ? payload.columns.indexOf(cfg.entity_col) : -1;
      var fnSegC = cfg.segment_col && cfg.segment_col !== "None" ? payload.columns.indexOf(cfg.segment_col) : -1;
      var fnBuckets = Object.create(null), fnSrcOrder = [];
      idx.forEach(function (r, seqPos) {
        var dk = strVal(payload.rows[fdi][r]);
        if (!dk) return;
        if (!fnBuckets[dk]) {
          fnBuckets[dk] = {name: dk, vals: [], ents: [], srcOrd: seqPos, usrOrd: null, segs: Object.create(null)};
          fnSrcOrder.push(dk);
        }
        var b = fnBuckets[dk], v = fvi >= 0 ? numVal(payload.rows[fvi][r]) : 1;
        b.vals.push(v);
        var ent = fnEntC >= 0 ? payload.rows[fnEntC][r] : (fvi >= 0 ? payload.rows[fvi][r] : r);
        if (op === "nunique") b.ents.push(ent);
        if (fnOrdC >= 0 && b.usrOrd === null) b.usrOrd = payload.rows[fnOrdC][r];
        if (fnSegC >= 0) {
          var sg = strVal(payload.rows[fnSegC][r]);
          if (sg) {
            if (!b.segs[sg]) b.segs[sg] = {vals: [], ents: []};
            b.segs[sg].vals.push(v);
            if (op === "nunique") b.segs[sg].ents.push(ent);
          }
        }
      });
      var fnRows = fnSrcOrder.map(function (dk) {
        var b = fnBuckets[dk], segOut = {};
        if (fnSegC >= 0) {
          Object.keys(b.segs).forEach(function (sg) {
            segOut[sg] = advCalc(b.segs[sg].vals, b.segs[sg].ents, op);
          });
        }
        return {name: b.name, value: advCalc(b.vals, b.ents, op), srcOrd: b.srcOrd, usrOrd: b.usrOrd, segments: segOut};
      });
      var fnMode = String(cfg.order_mode || (fnOrdC >= 0 ? "order_col" : "source")).toLowerCase();
      if (fnMode === "order_col" && fnOrdC >= 0) {
        fnRows.sort(function (a, b) {
          var na = numVal(a.usrOrd), nb = numVal(b.usrOrd);
          if (na !== null && nb !== null) return na - nb;
          return String(a.usrOrd || "").localeCompare(String(b.usrOrd || ""));
        });
      } else if (fnMode === "value_desc") {
        fnRows.sort(function (a, b) { return b.value - a.value; });
      } else if (fnMode === "value_asc") {
        fnRows.sort(function (a, b) { return a.value - b.value; });
      }
      var fnCapRaw = String(cfg.top_n || "60").trim().toLowerCase();
      var fnCap = fnCapRaw === "all" ? null : Math.max(2, Math.min(200, parseInt(fnCapRaw, 10) || 60));
      if (fnCap) fnRows = fnRows.slice(0, fnCap);
      var fnStages = [], fnPairs = [], firstFn = null, prevFn = null;
      fnRows.forEach(function (r) {
        var v = r.value;
        if (firstFn === null) firstFn = v;
        var oc = firstFn > 0 ? Math.round(v * 10000 / firstFn) / 100 : null;
        var sc = (prevFn !== null && prevFn > 0) ? Math.round(v * 10000 / prevFn) / 100 : (prevFn === null && v > 0 ? 100 : null);
        var dc = prevFn !== null ? (prevFn - v) : 0;
        var dr = (sc !== null && prevFn !== null) ? Math.round((100 - sc) * 100) / 100 : null;
        fnStages.push({name: r.name, value: v, overall_conversion: oc, stage_conversion: sc,
          drop_off_count: Math.round(dc * 10000) / 10000, drop_off_rate: dr, segments: r.segments});
        fnPairs.push([r.name, v]);
        prevFn = v;
      });
      var fnS0 = (out.data.series || [])[0] || {};
      out.data.series = [{id: fnS0.id || "fn", name: fnS0.name || "value", type: "bar", values: fnPairs}];
      out.data.funnel_stages = fnStages;
      return out;
    }
    /* Chart types with no browser-side rebuild are left to the caller:
     * returning null tells it to keep the server-built model instead of
     * painting a half-recomputed chart. */
    return null;
  } catch (e) {
    return null;
  }
}
function kNums(payload, idx, col) {
  var c = payload.columns.indexOf(col);
  if (c < 0) return [];
  var arr = payload.rows[c] || [], o = [];
  idx.forEach(function (r) { var q = numVal(arr[r]); if (q !== null) o.push(q); });
  return o;
}
function nnCount(payload, idx, col) {
  if (!col) return idx.length;
  var c = payload.columns.indexOf(col);
  if (c < 0) return 0;
  var arr = payload.rows[c] || [], n = 0;
  idx.forEach(function (r) { var v = arr[r]; if (v !== null && v !== undefined) n++; });
  return n;
}
function fNum(v) {
  /* Mirrors kpi_service.fmt_num: integral counts stay integral and the
   * magnitude picks the precision. */
  if (v === null || v === undefined || !isFinite(v)) return "--";
  if (Number.isInteger(v) && Math.abs(v) < 1e15) return Math.trunc(v).toLocaleString("en-US");
  var a = Math.abs(v), d;
  if (a >= 1000) d = 0; else if (a >= 100) d = 1; else if (a >= 1) d = 2;
  else if (a >= 0.001) d = 4; else return v.toExponential(2);
  return Number(v).toLocaleString("en-US", {minimumFractionDigits: d, maximumFractionDigits: d});
}
function fPct(p) {
  /* Mirrors kpi_service.fmt_pct: signed one-decimal percent. */
  if (p === null || p === undefined || !isFinite(p)) return "--";
  return (p >= 0 ? "+" : "") + p.toFixed(1);
}
function kpiShare(recipe, payload, idx, col) {
  /* Mirrors kpi_service._kpi_share: the share of this (slicer-filtered)
   * frame's total that sits on one value of the group column. */
  var groupCol = recipe.group_col || null, filterVal = recipe.filter_val;
  var ci = payload.columns.indexOf(col);
  var gi = groupCol ? payload.columns.indexOf(groupCol) : -1;
  if (!groupCol || ci < 0 || gi < 0) return {value: "0.0", delta: null};
  var match = filterVal !== null && filterVal !== undefined && filterVal !== "";
  var want = strVal(filterVal), total = 0, sub = 0;
  idx.forEach(function (r) {
    var q = numVal(payload.rows[ci][r]); if (q === null) return;
    total += q;
    if (match && strVal(payload.rows[gi][r]) === want) sub += q;
  });
  if (!total) return {value: "0.0", delta: null};
  return {value: fPct(sub / total * 100), delta: null};
}
function kpiTopBot(recipe, payload, idx, t) {
  /* Mirrors kpi_service._kpi_extreme_cat: sum the metric per category and
   * report "Category: total" for the highest (or lowest) category. */
  var groupCol = recipe.group_col || null, metCol = recipe.metric_col || null;
  var gi = groupCol ? payload.columns.indexOf(groupCol) : -1;
  var mi = metCol ? payload.columns.indexOf(metCol) : -1;
  if (gi < 0 || mi < 0) return {value: "--", delta: null};
  var totals = Object.create(null);
  idx.forEach(function (r) {
    var raw = payload.rows[gi][r];
    if (raw === null || raw === undefined || String(raw) === "") return;
    var q = numVal(payload.rows[mi][r]); if (q === null) return;
    var k = strVal(raw);
    totals[k] = (totals[k] || 0) + q;
  });
  var keys = Object.keys(totals);
  if (!keys.length) return {value: "--", delta: null};
  var top = String(t).indexOf("top") >= 0;
  keys.sort(function (a, b) { return top ? totals[b] - totals[a] : totals[a] - totals[b]; });
  var best = keys[0];
  return {value: best + ": " + fNum(totals[best]), delta: null};
}
function kpiPeriod(recipe, payload, idx, t, col) {
  /* Mirrors kpi_service._kpi_period_change: percentage change of the latest
   * calendar period against the one immediately before it. An absent month or
   * year does not shift the pairing. */
  var isYear = String(t).indexOf("year") >= 0 || String(t) === "yoy";
  var dateCol = recipe.filter_col || recipe.trend_date_col || null;
  if (!dateCol) {
    dateCol = (payload.columns || []).filter(function (name) {
      return (payload.dtypes || {})[name] === "datetime";
    })[0] || null;
  }
  var ci = col ? payload.columns.indexOf(col) : -1;
  var di = dateCol ? payload.columns.indexOf(dateCol) : -1;
  if (ci < 0 || di < 0) return {value: "--", delta: null};
  var dates = payload.rows[di] || [], values = payload.rows[ci] || [];
  var buckets = Object.create(null);
  idx.forEach(function (r) {
    var time = _parseDateUtcMs(dates[r]), q = numVal(values[r]);
    if (!isFinite(time) || q === null) return;
    var d = new Date(time);
    var key = isYear
      ? String(d.getUTCFullYear())
      : d.getUTCFullYear() + "-" + String(d.getUTCMonth() + 1).padStart(2, "0");
    buckets[key] = (buckets[key] || 0) + q;
  });
  var keys = Object.keys(buckets).sort();
  if (keys.length < 2) return {value: "--", delta: null};
  var latest = keys[keys.length - 1], previous = keys[keys.length - 2];
  if (isYear) {
    if (Number(latest) - Number(previous) !== 1) return {value: "--", delta: null};
  } else {
    var lp = latest.split("-"), pp = previous.split("-");
    var expected = Number(lp[0]) * 12 + Number(lp[1]) - 1;
    var actual = Number(pp[0]) * 12 + Number(pp[1]) - 1;
    if (expected - actual !== 1) return {value: "--", delta: null};
  }
  var prev = buckets[previous];
  if (!prev) return {value: "--", delta: null};
  var pct = (buckets[latest] - prev) / Math.abs(prev) * 100;
  return {value: fPct(pct), delta: fPct(pct) + "%"};
}
function kPer(payload, idx, dCol, vCol) {
  var cd = payload.columns.indexOf(dCol), cv = payload.columns.indexOf(vCol);
  var per = {};
  if (cd < 0 || cv < 0) return per;
  var da = payload.rows[cd] || [], va = payload.rows[cv] || [];
  idx.forEach(function (r) {
    var t = _parseDateUtcMs(da[r]);
    if (!isFinite(t)) return;
    var d = new Date(t);
    var k = d.getUTCFullYear() + "-" + ("0" + (d.getUTCMonth() + 1)).slice(-2);
    var q = numVal(va[r]);
    if (q === null) return;
    per[k] = (per[k] || 0) + q;
  });
  return per;
}
function fN(v, d) {
  if (v === null || v === undefined || !isFinite(v)) return "--";
  return Number(v).toLocaleString("en-US", {maximumFractionDigits: d !== undefined ? d : 2});
}

function kpiSimple(t, list) {
  var emp = {value: "--", delta: null};
  if (!list.length) return emp;
  var s = list.reduce(function (a, b) { return a + b; }, 0);
  if (t === "sum" || (t.indexOf("total") >= 0 && t.indexOf("share") < 0)) return {value: fN(s), delta: null};
  if (t === "mean" || t.indexOf("average") >= 0) return {value: fN(s / list.length), delta: null};
  if (t === "median") {
    var o = list.slice().sort(function (a, b) { return a - b; });
    var m = Math.floor(o.length / 2);
    return {value: fN(o.length % 2 ? o[m] : (o[m - 1] + o[m]) / 2), delta: null};
  }
  if (t === "min" || t.indexOf("minimum") >= 0) {
    var mn = list[0];
    for (var mi = 1; mi < list.length; mi++) if (list[mi] < mn) mn = list[mi];
    return {value: fN(mn), delta: null};
  }
  if (t === "max" || t.indexOf("maximum") >= 0) {
    var mx = list[0];
    for (var xi = 1; xi < list.length; xi++) if (list[xi] > mx) mx = list[xi];
    return {value: fN(mx), delta: null};
  }
  if (t === "std" || t.indexOf("std") >= 0) {
    if (list.length < 2) return emp;
    var mu = s / list.length;
    var va = list.reduce(function (a, b) { return a + (b - mu) * (b - mu); }, 0) / (list.length - 1);
    return {value: fN(Math.sqrt(va)), delta: null};
  }
  return {value: fN(s), delta: null};
}
function evalRowFormula(formula, payload, idx) {
  /* Safe recursive-descent arithmetic evaluator matching
   * polars_engine.compile_numeric_formula(...).sum() -- no eval/Function. */
  var colMap = Object.create(null);
  var exprStr = String(formula || "").replace(/`([^`]+)`/g, function (_, cname) {
    var ci = payload.columns.indexOf(cname);
    if (ci < 0) throw new Error("Unknown column");
    var tok = "__c" + ci + "__";
    colMap[tok] = ci;
    return tok;
  });
  // Also match bare column names (longest first so multi-word/prefix cols win)
  var sortedCols = (payload.columns || []).slice().sort(function (a, b) { return b.length - a.length; });
  sortedCols.forEach(function (cname) {
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(cname)) return;
    var ci = payload.columns.indexOf(cname), tok = "__c" + ci + "__";
    exprStr = exprStr.replace(new RegExp("\\b" + cname + "\\b", "g"), function () { colMap[tok] = ci; return tok; });
  });
  var tokens = exprStr.match(/__c\d+__|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?|[+\-*/()]|\S+/g) || [];
  if (!tokens.length) return null;
  function evalOneRow(r) {
    var pos = 0;
    function parseExpr() {
      var left = parseTerm();
      while (pos < tokens.length && (tokens[pos] === "+" || tokens[pos] === "-")) {
        var op = tokens[pos++], right = parseTerm();
        if (left === null || right === null) left = null;
        else left = op === "+" ? left + right : left - right;
      }
      return left;
    }
    function parseTerm() {
      var left = parseFactor();
      while (pos < tokens.length && (tokens[pos] === "*" || tokens[pos] === "/")) {
        var op = tokens[pos++], right = parseFactor();
        if (left === null || right === null || (op === "/" && right === 0)) left = null;
        else left = op === "*" ? left * right : left / right;
      }
      return left;
    }
    function parseFactor() {
      var t = tokens[pos++];
      if (t === "+") return parseFactor();
      if (t === "-") { var v = parseFactor(); return v === null ? null : -v; }
      if (t === "(") { var e = parseExpr(); if (tokens[pos] === ")") pos++; return e; }
      if (Object.prototype.hasOwnProperty.call(colMap, t)) return numVal(payload.rows[colMap[t]][r]);
      var n = Number(t);
      if (!isFinite(n)) throw new Error("Invalid token");
      return n;
    }
    var val = parseExpr();
    if (pos !== tokens.length) throw new Error("Trailing token");
    return val !== null && isFinite(val) ? val : null;
  }
  var total = 0, any = false;
  for (var i = 0; i < idx.length; i++) {
    var rv = evalOneRow(idx[i]);
    if (rv !== null) { total += rv; any = true; }
  }
  return any ? total : 0;
}

/* ---------------------------------------------------------------------------
 * Lytrize Semantic Layer -- Client-Side Metric Evaluator (Phase 5 HTML Parity)
 * Evaluates compiled AST specs emitted by backend/services/metric_engine.py
 * across single-table or multi-grain (payload.tables) exports with zero fan-out.
 * -------------------------------------------------------------------------*/
function _semResolveTable(payload, tableName) {
  if (payload && payload.tables && typeof payload.tables === "object") {
    if (tableName && tableName !== "__default__" && payload.tables[tableName]) {
      return { name: tableName, tbl: payload.tables[tableName] };
    }
    var defName = payload.default_table || Object.keys(payload.tables)[0];
    if (defName && payload.tables[defName]) {
      return { name: defName, tbl: payload.tables[defName] };
    }
  }
  return { name: tableName || "__default__", tbl: payload };
}
function _semColIdx(tbl, colName, tableName) {
  if (!tbl || !tbl.columns) return -1;
  var idx = tbl.columns.indexOf(colName);
  if (idx >= 0) return idx;
  if (tableName && tableName !== "__default__") {
    idx = tbl.columns.indexOf(tableName + "." + colName);
    if (idx >= 0) return idx;
  }
  var dot = String(colName || "").indexOf(".");
  if (dot >= 0) {
    idx = tbl.columns.indexOf(String(colName).slice(dot + 1));
    if (idx >= 0) return idx;
  }
  return -1;
}
function _semCellVal(tbl, colIdx, rowIdx) {
  if (!tbl || colIdx < 0 || !tbl.rows || !tbl.rows[colIdx]) return null;
  var raw = tbl.rows[colIdx][rowIdx];
  if (tbl.dicts && tbl.columns && tbl.dicts[tbl.columns[colIdx]]) {
    var d = tbl.dicts[tbl.columns[colIdx]];
    if (typeof raw === "number" && raw >= 0 && raw < d.length) return d[raw];
  }
  return raw;
}
function _semAllIdx(tbl) {
  var n = (tbl && tbl.total_rows) || (tbl && tbl.rows && tbl.rows[0] ? tbl.rows[0].length : 0);
  var out = new Array(n);
  for (var i = 0; i < n; i++) out[i] = i;
  return out;
}
function _semEvalRowExpr(node, tbl, rowIdx, tableName) {
  if (!node || typeof node !== "object") return null;
  var op = node.op;
  if (op === "lit") return node.value;
  if (op === "col") {
    var ci = _semColIdx(tbl, node.column, node.table || tableName);
    return ci < 0 ? null : _semCellVal(tbl, ci, rowIdx);
  }
  if (op === "neg") {
    var nv = numVal(_semEvalRowExpr(node.expr, tbl, rowIdx, tableName));
    return nv === null ? null : -nv;
  }
  if (op === "not") {
    return !Boolean(_semEvalRowExpr(node.expr, tbl, rowIdx, tableName));
  }
  if (op === "unary") {
    var uv = _semEvalRowExpr(node.arg, tbl, rowIdx, tableName);
    if (node.unary === "not" || node.unary === "NOT") return !uv;
    var un = numVal(uv);
    if (un === null) return null;
    return node.unary === "-" ? -un : un;
  }
  if (op === "logic") {
    var lf = String(node.func || "").toLowerCase();
    var la = (node.args || []).map(function (a) { return Boolean(_semEvalRowExpr(a, tbl, rowIdx, tableName)); });
    if (lf === "not") return !la[0];
    if (lf === "and") return la.every(Boolean);
    if (lf === "or") return la.some(Boolean);
    return false;
  }
  if (op === "cmp") {
    var lv = _semEvalRowExpr(node.left, tbl, rowIdx, tableName);
    var rv = _semEvalRowExpr(node.right, tbl, rowIdx, tableName);
    var cmp = node.cmp;
    if (cmp === "==" || cmp === "=") return String(lv) === String(rv) || (numVal(lv) !== null && numVal(rv) !== null && numVal(lv) === numVal(rv));
    if (cmp === "!=" || cmp === "<>") return !(String(lv) === String(rv) || (numVal(lv) !== null && numVal(rv) !== null && numVal(lv) === numVal(rv)));
    var ln = numVal(lv), rn = numVal(rv);
    if (ln === null || rn === null) return false;
    if (cmp === "<") return ln < rn;
    if (cmp === "<=") return ln <= rn;
    if (cmp === ">") return ln > rn;
    if (cmp === ">=") return ln >= rn;
    return false;
  }
  if (op === "bin") {
    var bl = numVal(_semEvalRowExpr(node.left, tbl, rowIdx, tableName));
    var br = numVal(_semEvalRowExpr(node.right, tbl, rowIdx, tableName));
    if (bl === null || br === null) return null;
    if (node.arith === "+") return bl + br;
    if (node.arith === "-") return bl - br;
    if (node.arith === "*") return bl * br;
    if (node.arith === "/") return br === 0 ? null : bl / br;
    return null;
  }
  if (op === "call") {
    var fn = String(node.func || "").toUpperCase();
    var args = (node.args || []).map(function (a) { return _semEvalRowExpr(a, tbl, rowIdx, tableName); });
    if (fn === "DIVIDE") {
      var a0 = numVal(args[0]), a1 = numVal(args[1]), alt = args.length >= 3 ? numVal(args[2]) : null;
      return (a0 === null || a1 === null || a1 === 0) ? alt : (a0 / a1);
    }
    if (fn === "IF") return args[0] ? args[1] : (args.length >= 3 ? args[2] : null);
    if (fn === "COALESCE") {
      for (var i = 0; i < args.length; i++) if (args[i] !== null && args[i] !== undefined) return args[i];
      return null;
    }
    var n0 = numVal(args[0]);
    if (n0 === null) return null;
    if (fn === "ABS") return Math.abs(n0);
    if (fn === "CEIL") return Math.ceil(n0);
    if (fn === "FLOOR") return Math.floor(n0);
    if (fn === "SQRT") return n0 < 0 ? null : Math.sqrt(n0);
    if (fn === "ROUND") {
      var d = args.length >= 2 && numVal(args[1]) !== null ? numVal(args[1]) : 0;
      var f = Math.pow(10, d);
      return Math.round(n0 * f) / f;
    }
    if (fn === "POWER") {
      var p1 = numVal(args[1]);
      return p1 === null ? null : Math.pow(n0, p1);
    }
    if (fn === "MIN" || fn === "MAX") {
      var nums = args.map(numVal).filter(function (x) { return x !== null; });
      if (!nums.length) return null;
      return fn === "MIN" ? Math.min.apply(null, nums) : Math.max.apply(null, nums);
    }
    if (fn === "AND") return args.every(Boolean);
    if (fn === "OR") return args.some(Boolean);
    if (fn === "NOT") return !Boolean(args[0]);
  }
  return null;
}
function _semComputeLeaf(leaf, tbl, rowIndices, tableName) {
  var fn = String(leaf.func || "sum").toLowerCase();
  var cond = leaf.condition || null;
  if (fn === "count_rows") {
    if (!cond) return rowIndices.length;
    var cIf = 0;
    for (var i = 0; i < rowIndices.length; i++) {
      if (_semEvalRowExpr(cond, tbl, rowIndices[i], tableName)) cIf++;
    }
    return cIf;
  }
  var valExpr = leaf.value_expr || null;
  var ci = (!valExpr && leaf.column) ? _semColIdx(tbl, leaf.column, leaf.table || tableName) : -1;
  if (!valExpr && ci < 0) return (fn === "sum" || fn === "count" || fn === "n_unique") ? 0 : null;
  if (fn === "count" || fn === "n_unique" || fn === "count_distinct") {
    var seen = Object.create(null), cnt = 0;
    for (var j = 0; j < rowIndices.length; j++) {
      var r = rowIndices[j];
      if (cond && !_semEvalRowExpr(cond, tbl, r, tableName)) continue;
      var v = valExpr ? _semEvalRowExpr(valExpr, tbl, r, tableName) : _semCellVal(tbl, ci, r);
      if (v === null || v === undefined || String(v) === "") continue;
      if (fn === "count") cnt++;
      else seen[String(v)] = true;
    }
    return fn === "count" ? cnt : Object.keys(seen).length;
  }
  var vals = [];
  for (var k = 0; k < rowIndices.length; k++) {
    var rr = rowIndices[k];
    if (cond && !_semEvalRowExpr(cond, tbl, rr, tableName)) continue;
    var rawV = valExpr ? _semEvalRowExpr(valExpr, tbl, rr, tableName) : _semCellVal(tbl, ci, rr);
    var nv = numVal(rawV);
    if (nv !== null) vals.push(nv);
  }
  if (!vals.length) return fn === "sum" ? 0 : null;
  if (fn === "sum") {
    var s = 0;
    for (var m = 0; m < vals.length; m++) s += vals[m];
    return s;
  }
  if (fn === "mean" || fn === "avg") {
    var sa = 0;
    for (var m2 = 0; m2 < vals.length; m2++) sa += vals[m2];
    return sa / vals.length;
  }
  if (fn === "min") {
    var mn = vals[0];
    for (var m3 = 1; m3 < vals.length; m3++) if (vals[m3] < mn) mn = vals[m3];
    return mn;
  }
  if (fn === "max") {
    var mx = vals[0];
    for (var m4 = 1; m4 < vals.length; m4++) if (vals[m4] > mx) mx = vals[m4];
    return mx;
  }
  if (fn === "median") {
    vals.sort(function (a, b) { return a - b; });
    var mid = Math.floor(vals.length / 2);
    return vals.length % 2 ? vals[mid] : (vals[mid - 1] + vals[mid]) / 2;
  }
  return null;
}
function _semEvalPostNode(node, leafMap) {
  if (!node || typeof node !== "object") return null;
  var op = node.op;
  if (op === "lit") return node.value;
  if (op === "leaf") return Object.prototype.hasOwnProperty.call(leafMap, node.alias) ? leafMap[node.alias] : null;
  if (op === "neg") {
    var pnv = numVal(_semEvalPostNode(node.expr, leafMap));
    return pnv === null ? null : -pnv;
  }
  if (op === "not") {
    return !Boolean(_semEvalPostNode(node.expr, leafMap));
  }
  if (op === "unary") {
    var v = _semEvalPostNode(node.arg, leafMap);
    if (node.unary === "not" || node.unary === "NOT") return !v;
    var vn = numVal(v);
    if (vn === null) return null;
    return node.unary === "-" ? -vn : vn;
  }
  if (op === "logic") {
    var lf = String(node.func || "").toLowerCase();
    var la = (node.args || []).map(function (a) { return Boolean(_semEvalPostNode(a, leafMap)); });
    if (lf === "not") return !la[0];
    if (lf === "and") return la.every(Boolean);
    if (lf === "or") return la.some(Boolean);
    return false;
  }
  if (op === "cmp") {
    var cl = _semEvalPostNode(node.left, leafMap);
    var cr = _semEvalPostNode(node.right, leafMap);
    var cmp = node.cmp;
    if (cmp === "==" || cmp === "=") return cl === cr;
    if (cmp === "!=" || cmp === "<>") return cl !== cr;
    var cn1 = numVal(cl), cn2 = numVal(cr);
    if (cn1 === null || cn2 === null) return false;
    if (cmp === "<") return cn1 < cn2;
    if (cmp === "<=") return cn1 <= cn2;
    if (cmp === ">") return cn1 > cn2;
    if (cmp === ">=") return cn1 >= cn2;
    return false;
  }
  if (op === "bin") {
    var ln = numVal(_semEvalPostNode(node.left, leafMap));
    var rn = numVal(_semEvalPostNode(node.right, leafMap));
    if (ln === null || rn === null) return null;
    if (node.arith === "+") return ln + rn;
    if (node.arith === "-") return ln - rn;
    if (node.arith === "*") return ln * rn;
    if (node.arith === "/") return rn === 0 ? null : ln / rn;
    return null;
  }
  if (op === "call") {
    var fn = String(node.func || "").toUpperCase();
    var args = (node.args || []).map(function (a) { return _semEvalPostNode(a, leafMap); });
    if (fn === "DIVIDE") {
      var a0 = numVal(args[0]), a1 = numVal(args[1]), alt = args.length >= 3 ? numVal(args[2]) : null;
      return (a0 === null || a1 === null || a1 === 0) ? alt : (a0 / a1);
    }
    if (fn === "IF") return args[0] ? args[1] : (args.length >= 3 ? args[2] : null);
    if (fn === "COALESCE") {
      for (var i = 0; i < args.length; i++) if (args[i] !== null && args[i] !== undefined) return args[i];
      return null;
    }
    var n0 = numVal(args[0]);
    if (n0 === null) return null;
    if (fn === "ABS") return Math.abs(n0);
    if (fn === "CEIL") return Math.ceil(n0);
    if (fn === "FLOOR") return Math.floor(n0);
    if (fn === "SQRT") return n0 < 0 ? null : Math.sqrt(n0);
    if (fn === "ROUND") {
      var d = args.length >= 2 && numVal(args[1]) !== null ? numVal(args[1]) : 0;
      var f = Math.pow(10, d);
      return Math.round(n0 * f) / f;
    }
    if (fn === "POWER") {
      var p1 = numVal(args[1]);
      return p1 === null ? null : Math.pow(n0, p1);
    }
    if (fn === "MIN" || fn === "MAX") {
      var pNums = args.map(numVal).filter(function (x) { return x !== null; });
      if (!pNums.length) return null;
      return fn === "MIN" ? Math.min.apply(null, pNums) : Math.max.apply(null, pNums);
    }
    if (fn === "AND") return args.every(Boolean);
    if (fn === "OR") return args.some(Boolean);
    if (fn === "NOT") return !Boolean(args[0]);
  }
  return null;
}
function _semParseDateMs(val) {
  if (val === null || val === undefined || val === "") return NaN;
  var s = String(val).trim();
  if (s.length >= 10 && /^\d{4}-\d{2}-\d{2}/.test(s)) {
    var t = Date.parse(s.slice(0, 10) + "T00:00:00Z");
    if (isFinite(t)) return t;
  }
  var d = Date.parse(s);
  return isFinite(d) ? d : NaN;
}
function _semShiftMonthsUTC(ms, deltaMonths) {
  var d = new Date(ms);
  var y = d.getUTCFullYear();
  var m = d.getUTCMonth() + deltaMonths;
  var day = d.getUTCDate();
  var target = new Date(Date.UTC(y, m, 1));
  var lastDay = new Date(Date.UTC(target.getUTCFullYear(), target.getUTCMonth() + 1, 0)).getUTCDate();
  return Date.UTC(target.getUTCFullYear(), target.getUTCMonth(), Math.min(day, lastDay));
}
function _semFilterTimeIntelRows(tbl, rowIds, ti, tableName, allRowIds) {
  if (!ti || !ti.date_col || !rowIds || !rowIds.length) return rowIds;
  var ci = _semColIdx(tbl, ti.date_col, tableName);
  if (ci < 0 && ti.date_table) ci = _semColIdx(tbl, ti.date_table + "." + ti.date_col, tableName);
  if (ci < 0) return rowIds;
  var minMs = Infinity, maxMs = -Infinity;
  for (var i = 0; i < rowIds.length; i++) {
    var ms = _semParseDateMs(_semCellVal(tbl, ci, rowIds[i]));
    if (isFinite(ms)) {
      if (ms < minMs) minMs = ms;
      if (ms > maxMs) maxMs = ms;
    }
  }
  if (!isFinite(maxMs)) return [];
  var maxD = new Date(maxMs);
  var kind = String(ti.kind || "").toLowerCase();
  var lo = minMs, hi = maxMs;
  var needsUnfilteredPool = false;
  if (kind === "ytd") {
    lo = Date.UTC(maxD.getUTCFullYear(), 0, 1);
    needsUnfilteredPool = true;
  } else if (kind === "qtd") {
    lo = Date.UTC(maxD.getUTCFullYear(), Math.floor(maxD.getUTCMonth() / 3) * 3, 1);
    needsUnfilteredPool = true;
  } else if (kind === "mtd") {
    lo = Date.UTC(maxD.getUTCFullYear(), maxD.getUTCMonth(), 1);
    needsUnfilteredPool = true;
  } else if (kind === "prev_year") {
    lo = _semShiftMonthsUTC(minMs, -12);
    hi = _semShiftMonthsUTC(maxMs, -12);
    needsUnfilteredPool = true;
  } else if (kind === "prev_quarter") {
    lo = _semShiftMonthsUTC(minMs, -3);
    hi = _semShiftMonthsUTC(maxMs, -3);
    needsUnfilteredPool = true;
  } else if (kind === "prev_month") {
    lo = _semShiftMonthsUTC(minMs, -1);
    hi = _semShiftMonthsUTC(maxMs, -1);
    needsUnfilteredPool = true;
  } else if (kind === "rolling_sum" || kind === "rolling_avg") {
    var p = Math.max(1, Number(ti.periods || 30));
    lo = maxMs - (p - 1) * 86400000;
    needsUnfilteredPool = true;
  }
  var pool = (needsUnfilteredPool && allRowIds && allRowIds.length) ? allRowIds : rowIds;
  var out = [];
  for (var j = 0; j < pool.length; j++) {
    var mVal = _semParseDateMs(_semCellVal(tbl, ci, pool[j]));
    if (isFinite(mVal) && mVal >= lo && mVal <= hi) out.push(pool[j]);
  }
  return out;
}
function _semShiftCalKeyStr(rawStr, deltaMonths) {
  var s = String(rawStr || "").trim();
  if (!s) return null;
  var mYmd = /^(\d{4})-(\d{2})-(\d{2})(.*)$/.exec(s);
  if (mYmd) {
    var yr = parseInt(mYmd[1], 10), mo = parseInt(mYmd[2], 10), dy = parseInt(mYmd[3], 10), tail = mYmd[4];
    var target = new Date(Date.UTC(yr, mo - 1 + deltaMonths, 1));
    var ny = target.getUTCFullYear(), nm = target.getUTCMonth() + 1;
    var lastD = new Date(Date.UTC(ny, nm, 0)).getUTCDate();
    var nd = Math.min(dy, lastD);
    return String(ny).padStart(4, "0") + "-" + String(nm).padStart(2, "0") + "-" + String(nd).padStart(2, "0") + tail;
  }
  var mYm = /^(\d{4})-(\d{2})$/.exec(s);
  if (mYm) {
    var t2 = new Date(Date.UTC(parseInt(mYm[1], 10), parseInt(mYm[2], 10) - 1 + deltaMonths, 1));
    return String(t2.getUTCFullYear()).padStart(4, "0") + "-" + String(t2.getUTCMonth() + 1).padStart(2, "0");
  }
  var mYq = /^(\d{4})-Q([1-4])$/i.exec(s);
  if (mYq) {
    var totQ = parseInt(mYq[1], 10) * 4 + (parseInt(mYq[2], 10) - 1) + Math.trunc(deltaMonths / 3);
    var qy = Math.floor(totQ / 4), qn = ((totQ % 4) + 4) % 4 + 1;
    return String(qy).padStart(4, "0") + "-Q" + qn;
  }
  var mY = /^(\d{4})$/.exec(s);
  if (mY) return String(parseInt(mY[1], 10) + Math.trunc(deltaMonths / 12)).padStart(4, "0");
  return null;
}
function _semApplyGroupedTimeIntel(mapForLeaf, keyTuples, ti) {
  if (!ti || !ti.kind) return mapForLeaf;
  var kind = String(ti.kind || "").toLowerCase();
  var keys = Object.keys(mapForLeaf);
  if (!keys.length) return mapForLeaf;
  // Group keys by secondary partition dimensions (tuple[1..])
  var byPart = Object.create(null);
  keys.forEach(function (kStr) {
    var tup = keyTuples[kStr] || [kStr];
    var pKey = tup.length > 1 ? tup.slice(1).join("\u001f") : "";
    if (!byPart[pKey]) byPart[pKey] = [];
    byPart[pKey].push({ kStr: kStr, dim0: String(tup[0] || "") });
  });
  var outMap = Object.create(null);
  Object.keys(byPart).forEach(function (pKey) {
    var items = byPart[pKey].slice().sort(function (a, b) {
      return a.dim0 < b.dim0 ? -1 : (a.dim0 > b.dim0 ? 1 : 0);
    });
    if (kind === "ytd" || kind === "mtd" || kind === "qtd") {
      var accByGrp = Object.create(null);
      items.forEach(function (it) {
        var d0 = it.dim0, gKey;
        if (kind === "ytd") gKey = d0.slice(0, 4);
        else if (kind === "mtd") gKey = d0.slice(0, 7);
        else {
          var ms = _semParseDateMs(d0);
          if (isFinite(ms)) {
            var dd = new Date(ms);
            gKey = dd.getUTCFullYear() + "-Q" + (Math.floor(dd.getUTCMonth() / 3) + 1);
          } else {
            gKey = d0.slice(0, 7);
          }
        }
        var cur = mapForLeaf[it.kStr];
        var v = (cur !== null && cur !== undefined && isFinite(Number(cur))) ? Number(cur) : 0;
        accByGrp[gKey] = (accByGrp[gKey] || 0) + v;
        outMap[it.kStr] = accByGrp[gKey];
      });
    } else if (kind === "prev_year" || kind === "prev_quarter" || kind === "prev_month") {
      var deltaM = kind === "prev_year" ? -12 : (kind === "prev_quarter" ? -3 : -1);
      var byDim0 = Object.create(null);
      items.forEach(function (it) { byDim0[it.dim0] = mapForLeaf[it.kStr]; });
      var anyCal = false;
      var calOut = Object.create(null);
      items.forEach(function (it) {
        var pk = _semShiftCalKeyStr(it.dim0, deltaM);
        if (pk !== null) {
          anyCal = true;
          calOut[it.kStr] = Object.prototype.hasOwnProperty.call(byDim0, pk) ? byDim0[pk] : null;
        } else {
          calOut[it.kStr] = null;
        }
      });
      if (anyCal) {
        items.forEach(function (it) { outMap[it.kStr] = calOut[it.kStr]; });
      } else {
        for (var si = 0; si < items.length; si++) {
          outMap[items[si].kStr] = si > 0 ? mapForLeaf[items[si - 1].kStr] : null;
        }
      }
    } else if (kind === "rolling_sum" || kind === "rolling_avg") {
      var win = Math.max(1, parseInt(ti.periods || 3, 10));
      for (var ri = 0; ri < items.length; ri++) {
        var lo = Math.max(0, ri - win + 1), sumW = 0, cntW = 0;
        for (var wi = lo; wi <= ri; wi++) {
          var wv = mapForLeaf[items[wi].kStr];
          if (wv !== null && wv !== undefined && isFinite(Number(wv))) { sumW += Number(wv); cntW++; }
        }
        outMap[items[ri].kStr] = cntW ? (kind === "rolling_avg" ? (sumW / cntW) : sumW) : null;
      }
    } else {
      items.forEach(function (it) { outMap[it.kStr] = mapForLeaf[it.kStr]; });
    }
  });
  return outMap;
}
function evalSemanticMetric(metricSpec, payload, idxByTable, allIdxByTable, dims, nonDateIdxByTable) {
  /* Evaluate a compiled semantic metric (scalar when dims empty, or grouped map). */
  if (!metricSpec || !metricSpec.post_ast) return null;
  var leaves = metricSpec.leaves || [];
  var dimList = Array.isArray(dims) ? dims.filter(Boolean) : [];
  if (!dimList.length) {
    var leafVals = Object.create(null);
    for (var i = 0; i < leaves.length; i++) {
      var lf = leaves[i];
      var res = _semResolveTable(payload, lf.table);
      var allIds = (allIdxByTable && allIdxByTable[res.name]) || _semAllIdx(res.tbl);
      var useUnfiltered = lf.ignore_all || (Array.isArray(lf.override_dims) && lf.override_dims.length > 0);
      var rows = useUnfiltered
        ? allIds
        : ((idxByTable && idxByTable[res.name]) || (Array.isArray(idxByTable) ? idxByTable : allIds));
      if (lf.time_intel) {
        var tiBaseIds = (nonDateIdxByTable && nonDateIdxByTable[res.name]) || (Array.isArray(nonDateIdxByTable) ? nonDateIdxByTable : allIds);
        rows = _semFilterTimeIntelRows(res.tbl, rows, lf.time_intel, res.name, tiBaseIds);
      }
      if (lf.time_intel && String(lf.time_intel.kind || "").toLowerCase() === "rolling_avg" && lf.time_intel.date_col) {
        var dciRA = _semColIdx(res.tbl, lf.time_intel.date_col, res.name);
        if (dciRA < 0 && lf.time_intel.date_table) dciRA = _semColIdx(res.tbl, lf.time_intel.date_table + "." + lf.time_intel.date_col, res.name);
        if (dciRA >= 0) {
          var byDay = Object.create(null);
          for (var rdi = 0; rdi < rows.length; rdi++) {
            var dms = _semParseDateMs(_semCellVal(res.tbl, dciRA, rows[rdi]));
            if (!isFinite(dms)) continue;
            var dd = new Date(dms);
            var dk = dd.getUTCFullYear() + "-" + String(dd.getUTCMonth() + 1).padStart(2, "0") + "-" + String(dd.getUTCDate()).padStart(2, "0");
            if (!byDay[dk]) byDay[dk] = [];
            byDay[dk].push(rows[rdi]);
          }
          var dKeys = Object.keys(byDay), dSum = 0, dCnt = 0;
          for (var dki = 0; dki < dKeys.length; dki++) {
            var dv = _semComputeLeaf(lf, res.tbl, byDay[dKeys[dki]], res.name);
            if (dv !== null && dv !== undefined && isFinite(Number(dv))) { dSum += Number(dv); dCnt++; }
          }
          leafVals[lf.alias] = dCnt ? (dSum / dCnt) : null;
          continue;
        }
      }
      leafVals[lf.alias] = _semComputeLeaf(lf, res.tbl, rows, res.name);
    }
    return _semEvalPostNode(metricSpec.post_ast, leafVals);
  }
  // Grouped multi-grain evaluation: bucket each leaf on its own grain table, then stitch by key.
  var allKeys = Object.create(null);
  var keyTuples = Object.create(null);
  var perLeafByKey = Object.create(null);
  var scalarLeaves = Object.create(null);
  for (var li = 0; li < leaves.length; li++) {
    var leaf = leaves[li];
    var rtbl = _semResolveTable(payload, leaf.table);
    var allRIds = (allIdxByTable && allIdxByTable[rtbl.name]) || _semAllIdx(rtbl.tbl);
    var useAllRows = leaf.ignore_all || (Array.isArray(leaf.override_dims) && leaf.override_dims.length > 0);
    var rowIds = useAllRows
      ? allRIds
      : ((idxByTable && idxByTable[rtbl.name]) || (Array.isArray(idxByTable) ? idxByTable : allRIds));
    if (leaf.ignore_all || leaf.ignore_grouping_only) {
      if (leaf.time_intel) {
        var tiBase1 = (nonDateIdxByTable && nonDateIdxByTable[rtbl.name]) || (Array.isArray(nonDateIdxByTable) ? nonDateIdxByTable : allRIds);
        rowIds = _semFilterTimeIntelRows(rtbl.tbl, rowIds, leaf.time_intel, rtbl.name, tiBase1);
      }
      scalarLeaves[leaf.alias] = _semComputeLeaf(leaf, rtbl.tbl, rowIds, rtbl.name);
      continue;
    }
    var dimColIdxs = dimList.map(function (d) { return _semColIdx(rtbl.tbl, d, rtbl.name); });
    if (dimColIdxs.some(function (c) { return c < 0; })) {
      if (leaf.time_intel) {
        var tiBase2 = (nonDateIdxByTable && nonDateIdxByTable[rtbl.name]) || (Array.isArray(nonDateIdxByTable) ? nonDateIdxByTable : allRIds);
        rowIds = _semFilterTimeIntelRows(rtbl.tbl, rowIds, leaf.time_intel, rtbl.name, tiBase2);
      }
      scalarLeaves[leaf.alias] = _semComputeLeaf(leaf, rtbl.tbl, rowIds, rtbl.name);
      continue;
    }
    var tiIsDateAxis = false;
    if (leaf.time_intel) {
      var d0Name = String(dimList[0] || "").split(".").pop().toLowerCase();
      var tiDCol = String(leaf.time_intel.date_col || "").split(".").pop().toLowerCase();
      if (d0Name && tiDCol && d0Name === tiDCol) {
        tiIsDateAxis = true;
      } else {
        for (var sc = 0; sc < Math.min(rowIds.length, 20); sc++) {
          var sv0 = _semCellVal(rtbl.tbl, dimColIdxs[0], rowIds[sc]);
          if (sv0 !== null && sv0 !== undefined && /^\d{4}(?:-\d{2}(?:-\d{2})?|-Q[1-4])?$/i.test(String(sv0).trim())) {
            tiIsDateAxis = true;
            break;
          }
        }
      }
      if (!tiIsDateAxis) {
        var tiBase3 = (nonDateIdxByTable && nonDateIdxByTable[rtbl.name]) || (Array.isArray(nonDateIdxByTable) ? nonDateIdxByTable : allRIds);
        rowIds = _semFilterTimeIntelRows(rtbl.tbl, rowIds, leaf.time_intel, rtbl.name, tiBase3);
      }
    }
    var buckets = Object.create(null);
    for (var ri = 0; ri < rowIds.length; ri++) {
      var rIdx = rowIds[ri];
      var tup = dimColIdxs.map(function (ci) {
        var cv = _semCellVal(rtbl.tbl, ci, rIdx);
        return cv === null || cv === undefined ? "" : String(cv);
      });
      var kStr = tup.join("\u001f");
      if (!buckets[kStr]) buckets[kStr] = [];
      buckets[kStr].push(rIdx);
      if (!allKeys[kStr]) { allKeys[kStr] = true; keyTuples[kStr] = tup; }
    }
    var mapForLeaf = Object.create(null);
    Object.keys(buckets).forEach(function (kStr) {
      mapForLeaf[kStr] = _semComputeLeaf(leaf, rtbl.tbl, buckets[kStr], rtbl.name);
    });
    if (leaf.time_intel && tiIsDateAxis) {
      mapForLeaf = _semApplyGroupedTimeIntel(mapForLeaf, keyTuples, leaf.time_intel);
    }
    perLeafByKey[leaf.alias] = mapForLeaf;
  }
  var groups = [], values = [];
  Object.keys(allKeys).forEach(function (kStr) {
    var lm = Object.create(null);
    for (var j = 0; j < leaves.length; j++) {
      var al = leaves[j].alias;
      if (Object.prototype.hasOwnProperty.call(scalarLeaves, al)) lm[al] = scalarLeaves[al];
      else lm[al] = (perLeafByKey[al] && Object.prototype.hasOwnProperty.call(perLeafByKey[al], kStr)) ? perLeafByKey[al][kStr] : null;
    }
    groups.push(keyTuples[kStr]);
    values.push(_semEvalPostNode(metricSpec.post_ast, lm));
  });
  return { groups: groups, values: values };
}
function formatSemanticScalar(val, spec) {
  if (val === null || val === undefined || !isFinite(Number(val))) return "--";
  var num = Number(val);
  spec = spec || {};
  var fmt = String(spec.format_type || spec.number_format || "auto").toLowerCase();
  var rawDec = spec.decimals;
  var isAutoDec = (rawDec === undefined || rawDec === null || rawDec === "" || rawDec === "auto");
  var dec = isAutoDec ? 2 : Math.max(0, Math.min(6, Number(rawDec)));
  var unitRaw = String(spec.units || spec.unit || "auto").toLowerCase();
  var prefix = String(spec.prefix || "");
  var suffix = String(spec.suffix || "");
  function _fmtFixed(v, p) {
    return Number(v).toLocaleString("en-US", { minimumFractionDigits: p, maximumFractionDigits: p });
  }
  if (fmt === "percent") {
    return prefix + _fmtFixed(num * 100, dec) + "%" + suffix;
  }
  if (fmt === "integer") { dec = 0; isAutoDec = false; }
  var av = Math.abs(num), uDiv = 1, uTag = "";
  if (unitRaw === "auto") {
    if (av >= 1e12) { uDiv = 1e12; uTag = "T"; }
    else if (av >= 1e9) { uDiv = 1e9; uTag = "B"; }
    else if (av >= 1e6) { uDiv = 1e6; uTag = "M"; }
    else if (av >= 1e3) { uDiv = 1e3; uTag = "K"; }
  } else if ((unitRaw === "t" || unitRaw === "trillions") && av >= 1e10) {
    uDiv = 1e12; uTag = "T";
  } else if ((unitRaw === "b" || unitRaw === "billions") && av >= 1e7) {
    uDiv = av >= 1e12 ? 1e12 : 1e9; uTag = av >= 1e12 ? "T" : "B";
  } else if ((unitRaw === "m" || unitRaw === "millions") && av >= 1e4) {
    if (av >= 1e12) { uDiv = 1e12; uTag = "T"; }
    else if (av >= 1e9) { uDiv = 1e9; uTag = "B"; }
    else { uDiv = 1e6; uTag = "M"; }
  } else if ((unitRaw === "k" || unitRaw === "thousands") && av >= 1e1) {
    if (av >= 1e12) { uDiv = 1e12; uTag = "T"; }
    else if (av >= 1e9) { uDiv = 1e9; uTag = "B"; }
    else if (av >= 1e6) { uDiv = 1e6; uTag = "M"; }
    else { uDiv = 1e3; uTag = "K"; }
  }
  var scaled = num / uDiv;
  var places = isAutoDec ? ((!uTag && Math.floor(scaled) === scaled) ? 0 : 2) : dec;
  var body = _fmtFixed(scaled, places);
  var effPrefix = prefix || (fmt === "currency" ? "$" : "");
  return effPrefix + body + uTag + suffix;
}

function kpiKeyOf(recipe) {
  var raw = String((recipe && (recipe.kpi_key || recipe.kpi_type || recipe.type)) || "sum").trim().toLowerCase();
  if (raw === "metric" || raw === "model metric") return "metric";
  if (raw === "vs_mean" || raw.indexOf("vs column average") >= 0 || raw.indexOf("vs mean") >= 0 || raw.indexOf("vs avg") >= 0 || raw.indexOf("vs. mean") >= 0) return "vs_mean";
  if (raw === "share" || raw.indexOf("category share") >= 0 || raw.indexOf("% of total") >= 0 || raw.indexOf("share") >= 0) return "share";
  if (raw === "top_cat" || raw.indexOf("top category") >= 0) return "top_cat";
  if (raw === "bottom_cat" || raw.indexOf("bottom category") >= 0) return "bottom_cat";
  if (raw === "mom_given" || raw.indexOf("chosen month") >= 0 || raw.indexOf("given month") >= 0 || (raw.indexOf("month") >= 0 && recipe && recipe.baseline_period)) return "mom_given";
  if (raw === "mom" || raw.indexOf("latest month") >= 0 || raw.indexOf("month") >= 0) return "mom";
  if (raw === "yoy" || raw.indexOf("latest year") >= 0 || raw.indexOf("year") >= 0) return "yoy";
  if (raw === "running" || raw.indexOf("running") >= 0) return "running";
  if (raw === "custom" || raw.indexOf("custom") >= 0) return "custom";
  if (raw === "date_range" || raw.indexOf("date range") >= 0) return "date_range";
  if (raw === "count_nonnull" || raw.indexOf("non-empty") >= 0) return "count_nonnull";
  if (raw === "count" || raw.indexOf("count (rows)") >= 0 || (raw.indexOf("count") >= 0 && raw.indexOf("row") >= 0)) return "count";
  if (raw === "nunique" || raw.indexOf("unique") >= 0) return "nunique";
  if (raw === "missing" || raw.indexOf("missing") >= 0) return "missing";
  if (raw === "mean" || raw.indexOf("average") >= 0 || raw === "avg") return "mean";
  if (raw === "median" || raw.indexOf("median") >= 0) return "median";
  if (raw === "min" || raw.indexOf("minimum") >= 0) return "min";
  if (raw === "max" || raw.indexOf("maximum") >= 0) return "max";
  if (raw === "std" || raw.indexOf("deviation") >= 0) return "std";
  return "sum";
}
function kpiMain(recipe, payload, idx, rootPayloadArg, idxByTableArg, nonDateIdxByTableArg) {
  recipe = recipe || {};
  var t = kpiKeyOf(recipe);
  var emp = {value: "--", delta: null};
  var col = recipe.col || null;
  if (t === "metric") {
    var rootPayload = rootPayloadArg || (typeof window !== "undefined" && window.__LYTRIZE_DATA__) || payload;
    var semMap = (rootPayload && rootPayload.semantic_metrics) || (payload && payload.semantic_metrics) || {};
    var mSpec = semMap[recipe.metric_id];
    if (!mSpec) return emp;
    var mVal = evalSemanticMetric(mSpec, rootPayload, idxByTableArg || idx, null, [], nonDateIdxByTableArg);
    return {value: formatSemanticScalar(mVal, mSpec), delta: null};
  }
  if (t === "count") return {value: fN(idx.length, 0), delta: null};
  if (t === "count_nonnull") return {value: fN(nnCount(payload, idx, col), 0), delta: null};
  if (t === "nunique") {
    var ci = payload.columns.indexOf(col);
    if (ci < 0) return emp;
    var arr = payload.rows[ci] || [], seen = {};
    idx.forEach(function (r) { var v = arr[r]; if (v !== null && v !== undefined && String(v) !== "") seen[normStr(v)] = true; });
    return {value: fN(Object.keys(seen).length, 0), delta: null};
  }
  if (t === "missing") {
    var cm = payload.columns.indexOf(col);
    if (cm < 0) return emp;
    var am = payload.rows[cm] || [], n = 0;
    idx.forEach(function (r) { var v = am[r]; if (v === null || v === undefined || String(v) === "") n++; });
    var mpct = (n / Math.max(1, idx.length)) * 100;
    return {value: fN(n, 0), delta: null, suffix: " (" + mpct.toFixed(1) + "%)"};
  }
  if (t === "date_range") {
    var cd = payload.columns.indexOf(col);
    if (cd < 0) return emp;
    var ad = payload.rows[cd] || [], minT = Infinity, maxT = -Infinity, minRaw = "", maxRaw = "";
    idx.forEach(function (r) {
      var x = Date.parse(ad[r]);
      if (isFinite(x)) {
        if (x < minT) { minT = x; minRaw = String(ad[r]).slice(0, 10); }
        if (x > maxT) { maxT = x; maxRaw = String(ad[r]).slice(0, 10); }
      }
    });
    if (!isFinite(minT)) return emp;
    return {value: minRaw + " \u2192 " + maxRaw, delta: null};
  }
  var nums = col ? kNums(payload, idx, col) : [];
  if (t === "sum" || t === "mean" || t === "median" || t === "min" || t === "max" || t === "std") return kpiSimple(t, nums);
  if (t === "share") return kpiShare(recipe, payload, idx, col);
  if (t === "vs_mean") {
    if (!nums.length) return emp;
    var allAvg = nums.reduce(function (a, b) { return a + b; }, 0) / nums.length;
    if (!allAvg) return emp;
    var gci2 = recipe.group_col ? payload.columns.indexOf(recipe.group_col) : -1, mci2 = col ? payload.columns.indexOf(col) : -1;
    if (gci2 < 0 || mci2 < 0) return emp;
    var wantG = String(recipe.filter_val === undefined || recipe.filter_val === null ? "" : recipe.filter_val);
    var subNums = [];
    idx.forEach(function (r) {
      if (String(payload.rows[gci2][r]) === wantG) {
        var nv = numVal(payload.rows[mci2][r]);
        if (nv !== null) subNums.push(nv);
      }
    });
    if (!subNums.length) return emp;
    var subAvg = subNums.reduce(function (a, b) { return a + b; }, 0) / subNums.length;
    var vpct = ((subAvg - allAvg) / Math.abs(allAvg)) * 100;
    return {value: fPct(vpct), delta: fPct(vpct) + "%"};
  }
  if (t === "top_cat" || t === "bottom_cat") {
    return kpiTopBot(recipe, payload, idx, t);
  }
  if (t === "mom_given") {
    var bp = String(recipe.baseline_period || "").trim();
    var parts = bp.split("-");
    if (parts.length >= 2) {
      var by = parseInt(parts[0], 10), bm = parseInt(parts[1], 10);
      if (isFinite(by) && bm >= 1 && bm <= 12) {
        var ny = bm === 12 ? by + 1 : by, nm = bm === 12 ? 1 : bm + 1;
        var bKey = by + "-" + String(bm).padStart(2, "0"), nKey = ny + "-" + String(nm).padStart(2, "0");
        var perMap = kPer(payload, idx, recipe.filter_col, col);
        var bVal = perMap[bKey], aVal = perMap[nKey];
        if (bVal === undefined || aVal === undefined || bVal === 0) return emp;
        var gpct = ((aVal - bVal) / Math.abs(bVal)) * 100;
        return {value: fPct(gpct), delta: fPct(gpct) + "%"};
      }
    }
    return emp;
  }
  if (t === "mom" || t === "yoy" || t.indexOf("month") >= 0 || t.indexOf("year") >= 0) {
    return kpiPeriod(recipe, payload, idx, t, col);
  }
  if (t === "running" || t.indexOf("running") >= 0) {
    var dciR = payload.columns.indexOf(recipe.filter_col), vciR = payload.columns.indexOf(col);
    if (dciR < 0 || vciR < 0) return emp;
    var rSum = 0, rAny = false, rMaxT = -Infinity;
    idx.forEach(function (r) {
      var rt = _parseDateUtcMs(payload.rows[dciR][r]);
      if (!isFinite(rt)) return;
      if (rt > rMaxT) rMaxT = rt;
      var rq = numVal(payload.rows[vciR][r]);
      if (rq !== null) { rSum += rq; rAny = true; }
    });
    if (!rAny && !isFinite(rMaxT)) return emp;
    var rSuffix = "";
    if (isFinite(rMaxT)) {
      var rd = new Date(rMaxT), rMonths = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
      rSuffix = " to " + String(rd.getUTCDate()).padStart(2, "0") + " " + rMonths[rd.getUTCMonth()] + " " + String(rd.getUTCFullYear()).slice(-2);
    }
    return {value: fN(rSum), delta: null, suffix: rSuffix};
  }
  if (t === "custom" || t.indexOf("custom") >= 0) {
    var f = String(recipe.formula || "").trim();
    var mm = f.match(/^(SUM|AVG|MEAN|MIN|MAX|COUNT)\s*\(\s*([^)]+)\s*\)$/i);
    if (mm) {
      var fn = mm[1].toUpperCase();
      var tg = mm[2].trim().replace(/^[`"']|[`"']$/g, "");
      var li = kNums(payload, idx, tg);
      if (fn === "COUNT") return {value: fN(li.length, 0), delta: null};
      if (!li.length) return emp;
      var s3 = li.reduce(function (a, b) { return a + b; }, 0);
      if (fn === "SUM") return {value: fN(s3), delta: null};
      if (fn === "AVG" || fn === "MEAN") return {value: fN(s3 / li.length), delta: null};
      if (fn === "MIN") return {value: fN(Math.min.apply(null, li)), delta: null};
      if (fn === "MAX") return {value: fN(Math.max.apply(null, li)), delta: null};
    }
    try {
      var customVal = evalRowFormula(f, payload, idx);
      if (customVal !== null) return {value: fN(customVal), delta: null};
    } catch (err) {}
    return {value: "n/a", delta: null};
  }
  return kpiSimple(t, nums);
}
function bucketKeyForTime(time, gran) {
  var d = new Date(time), y = d.getUTCFullYear(), m = d.getUTCMonth() + 1, day = d.getUTCDate();
  if (gran === "year") return String(y);
  if (gran === "quarter") return y + "-Q" + Math.ceil(m / 3);
  if (gran === "day") return y + "-" + String(m).padStart(2, "0") + "-" + String(day).padStart(2, "0");
  if (gran === "week") {
    var jan1 = Date.UTC(y, 0, 1);
    var wk = Math.max(1, Math.ceil((((time - jan1) / 86400000) + 1) / 7));
    return y + "-W" + String(wk).padStart(2, "0");
  }
  return y + "-" + String(m).padStart(2, "0");
}
function kpiTrend(recipe, payload, idx, mainResult) {
  recipe = recipe || {};
  var spark = (recipe.sparkline && typeof recipe.sparkline === "object") ? recipe.sparkline : {};
  if (spark.enabled === false) return null;
  var t = kpiKeyOf(recipe);
  if (t === "date_range") return null;
  var dateCol = spark.date_col || recipe.trend_date_col || recipe.filter_col || null;
  if (!dateCol) {
    dateCol = (payload.columns || []).filter(function (name) {
      return (payload.dtypes || {})[name] === "datetime";
    })[0] || (payload.columns || []).filter(function (name) {
      var nl = String(name || "").toLowerCase();
      return nl.indexOf("date") >= 0 || nl.indexOf("time") >= 0;
    })[0] || null;
  }
  var di = (payload.columns || []).indexOf(dateCol);
  if (di < 0 || idx.length < 2) return null;
  var isCount = (t === "count" || t.indexOf("count (rows)") >= 0);
  var valueCol = recipe.col || recipe.metric_col || null;
  var vi = valueCol ? (payload.columns || []).indexOf(valueCol) : -1;
  if (!isCount && vi < 0) return null;
  var gran = String(spark.granularity || "auto").toLowerCase();
  if (gran === "auto") gran = (t === "yoy" || t.indexOf("year") >= 0) ? "year" : "month";
  var cap = gran === "day" ? 60 : (gran === "week" ? 52 : (gran === "quarter" ? 16 : (gran === "year" ? 15 : 24)));

  var groupCol = recipe.group_col || null;
  var gi = groupCol ? (payload.columns || []).indexOf(groupCol) : -1;
  var winningCat = null;
  var isTopBot = (t === "top_cat" || t === "bottom_cat" || t.indexOf("top category") >= 0 || t.indexOf("bottom category") >= 0);
  if (isTopBot) {
    var valTxt = mainResult && mainResult.value != null ? String(mainResult.value) : "";
    if (gi < 0 || valTxt.indexOf(": ") < 0 || valTxt === "--") return null;
    winningCat = valTxt.split(": ")[0];
  }
  var isShare = (t === "share" || t.indexOf("share") >= 0 || t.indexOf("% of total") >= 0);
  var isVsMean = (t === "vs_mean" || t.indexOf("vs mean") >= 0 || t.indexOf("vs avg") >= 0 || t.indexOf("vs. mean") >= 0);
  var wantCat = String(recipe.filter_val === undefined || recipe.filter_val === null ? "" : recipe.filter_val);
  if ((isShare || isVsMean) && (gi < 0 || !wantCat)) return null;

  var dates = payload.rows[di] || [];
  var values = vi >= 0 ? (payload.rows[vi] || []) : null;
  var groups = gi >= 0 ? (payload.rows[gi] || []) : null;
  var grouped = Object.create(null);

  idx.forEach(function (row) {
    var time = Date.parse(dates[row]);
    if (!isFinite(time)) return;
    if (isTopBot && String(groups[row]) !== winningCat) return;
    var key = bucketKeyForTime(time, gran);
    var b = grouped[key];
    if (!b) b = grouped[key] = {sum: 0, n: 0, rows: 0, nonnull: 0, missing: 0, min: Infinity, max: -Infinity, vals: [], subSum: 0, subN: 0, uniq: Object.create(null)};
    b.rows++;
    if (isCount) return;
    var rawCell = values[row];
    if (rawCell === null || rawCell === undefined || rawCell === "" || (typeof rawCell === "number" && !isFinite(rawCell))) {
      b.missing++;
      return;
    }
    b.nonnull++;
    b.uniq[String(rawCell)] = 1;
    var num = numVal(rawCell);
    if (num === null) return;
    b.sum += num;
    b.n++;
    if (num < b.min) b.min = num;
    if (num > b.max) b.max = num;
    if (t === "median" || t === "std") b.vals.push(num);
    if ((isShare || isVsMean) && String(groups[row]) === wantCat) {
      b.subSum += num;
      b.subN++;
    }
  });

  var keys = Object.keys(grouped).sort();
  if (keys.length < 2) return null;
  var isPeriodPct = (t === "mom" || t === "yoy" || (t.indexOf("month") >= 0 && !recipe.baseline_period) || t.indexOf("year") >= 0);
  var rawPts = [];
  keys.forEach(function (k) {
    var b = grouped[k], v = null;
    if (isCount) v = b.rows;
    else if (t === "count_nonnull" || t.indexOf("non-empty") >= 0) v = b.nonnull;
    else if (t === "missing" || t.indexOf("missing") >= 0) v = b.missing;
    else if (t === "nunique" || t.indexOf("unique") >= 0) v = Object.keys(b.uniq).length;
    else if (isShare) v = b.sum ? (b.subSum / b.sum) * 100 : null;
    else if (isVsMean) {
      var totAvg = b.n ? b.sum / b.n : 0;
      var catAvg = b.subN ? b.subSum / b.subN : null;
      v = (totAvg && catAvg !== null) ? ((catAvg - totAvg) / Math.abs(totAvg)) * 100 : null;
    } else if (t === "mean" || t.indexOf("average") >= 0) v = b.n ? b.sum / b.n : null;
    else if (t === "min" || t.indexOf("minimum") >= 0) v = b.n ? b.min : null;
    else if (t === "max" || t.indexOf("maximum") >= 0) v = b.n ? b.max : null;
    else if (t === "median") {
      if (b.vals.length) {
        var sv = b.vals.slice().sort(function (x, y) { return x - y; }), mid = Math.floor(sv.length / 2);
        v = sv.length % 2 ? sv[mid] : (sv[mid - 1] + sv[mid]) / 2;
      }
    } else if (t === "std" || t.indexOf("std") >= 0) {
      if (b.vals.length >= 2) {
        var muS = b.sum / b.vals.length, ss = 0;
        for (var si = 0; si < b.vals.length; si++) { var dd = b.vals[si] - muS; ss += dd * dd; }
        v = Math.sqrt(ss / (b.vals.length - 1));
      } else {
        v = null;
      }
    } else v = b.sum;
    if (v !== null && isFinite(v)) rawPts.push([k, v]);
  });

  var trend = [];
  if (t === "running" || t.indexOf("running") >= 0) {
    var acc = 0;
    rawPts.forEach(function (pt) { acc += pt[1]; trend.push([pt[0], acc]); });
    trend = trend.slice(-cap);
  } else if (isPeriodPct && rawPts.length >= 3) {
    for (var pi = 1; pi < rawPts.length; pi++) {
      var pv = rawPts[pi - 1][1], cv = rawPts[pi][1];
      if (pv !== 0) trend.push([rawPts[pi][0], ((cv - pv) / Math.abs(pv)) * 100]);
    }
    trend = trend.slice(-cap);
  } else {
    trend = rawPts.slice(-cap);
  }
  if (trend.length < 2) return null;
  var first = trend[0][1], last = trend[trend.length - 1][1];
  var pct = first ? ((last - first) / Math.abs(first)) * 100 : null;
  var isFlat = (pct !== null && Math.abs(pct) < 1e-6) || (pct === null && Math.abs(last - first) < 1e-9);
  var numericUp = pct !== null ? pct > 0 : last > first;
  var cMode = String(spark.color_mode || "auto").toLowerCase();
  var inverted = (cMode === "invert") || !!spark.invert_polarity;
  var polarity = isFlat ? "neutral" : ((inverted ? !numericUp : numericUp) ? "good" : "bad");
  var direction = isFlat ? "flat" : (polarity === "good" ? "up" : "down");
  return {
    trend: trend,
    trend_polarity: polarity,
    trend_direction: direction,
    trend_change_pct: pct,
    numeric_up: numericUp,
    is_flat: isFlat
  };
}
function recomputeKpi(recipe, payload, idx, rootPayloadArg, idxByTableArg, nonDateIdxByTableArg) {
  var result = kpiMain(recipe, payload, idx, rootPayloadArg, idxByTableArg, nonDateIdxByTableArg);
  var spark = (recipe && recipe.sparkline && typeof recipe.sparkline === "object") ? recipe.sparkline : {};
  var inverted = (String(spark.color_mode || "auto").toLowerCase() === "invert") || !!spark.invert_polarity;
  var trend = kpiTrend(recipe, payload, idx, result);
  if (trend) {
    result.trend = trend.trend;
    result.trend_polarity = trend.trend_polarity;
    result.trend_direction = trend.trend_direction;
    result.trend_change_pct = trend.trend_change_pct;
    if (spark.show_delta === false) {
      result.delta = "";
    } else if (result.delta !== null && result.delta !== undefined && String(result.delta) !== "") {
      var dStr = String(result.delta).trim();
      var dMatch = dStr.match(/[+-]?\d+(?:\.\d+)?(?=%|\s*$)/);
      var dNum = dMatch ? parseFloat(dMatch[0]) : NaN;
      var dFlat = isFinite(dNum) && Math.abs(dNum) < 1e-6;
      var dNeg = dStr.indexOf("-") === 0 || dStr.indexOf("\u25bc") === 0 || (dMatch && dMatch[0].indexOf("-") === 0);
      if (dFlat) {
        result.delta = "\u2014 0.0%";
        result.trend_polarity = "neutral";
        result.trend_direction = "flat";
      } else {
        if (dStr.indexOf("\u25b2") !== 0 && dStr.indexOf("\u25bc") !== 0) {
          result.delta = (dNeg ? "\u25bc " : "\u25b2 ") + dStr.replace(/^[+-]/, "");
        }
        var isGood = inverted ? dNeg : !dNeg;
        result.trend_polarity = isGood ? "good" : "bad";
        result.trend_direction = isGood ? "up" : "down";
      }
    } else if (trend.is_flat) {
      result.delta = "\u2014 0.0%";
    } else {
      var nUp = trend.numeric_up !== false;
      result.delta = trend.trend_change_pct === null || trend.trend_change_pct === undefined
        ? (nUp ? "\u25b2 New" : "\u25bc \u2014")
        : ((nUp ? "\u25b2 " : "\u25bc ") + Math.abs(trend.trend_change_pct).toFixed(1) + "%");
    }
  } else {
    var vTxt = result && result.value != null ? String(result.value).trim() : "";
    if (vTxt.indexOf("-") === 0 || vTxt.indexOf("\u2212") === 0) {
      result.trend_polarity = inverted ? "good" : "bad";
      result.trend_direction = inverted ? "up" : "down";
    }
    if (spark.show_delta === false) result.delta = "";
  }
  return result;
}
function _deepCloneJson(v) {
  return v === undefined ? undefined : JSON.parse(JSON.stringify(v));
}
function snapshotThemeStyle(model) {
  if (!model || typeof model !== "object") return null;
  var series = (model.data && Array.isArray(model.data.series)) ? model.data.series : [];
  return {
    display: _deepCloneJson(model.display || {}),
    recipe_typography: (model.recipe && model.recipe.typography && typeof model.recipe.typography === "object")
      ? _deepCloneJson(model.recipe.typography)
      : null,
    series_styles: series.map(function (s) {
      return (s && typeof s === "object" && s.style && typeof s.style === "object")
        ? _deepCloneJson(s.style)
        : null;
    })
  };
}
function restoreThemeStyle(model, snap) {
  if (!model || typeof model !== "object" || !snap) return model;
  model.display = _deepCloneJson(snap.display || {});
  if (model.recipe && typeof model.recipe === "object") {
    if (snap.recipe_typography !== null && snap.recipe_typography !== undefined) {
      model.recipe.typography = _deepCloneJson(snap.recipe_typography);
    } else {
      delete model.recipe.typography;
    }
  }
  if (model.data && Array.isArray(model.data.series) && Array.isArray(snap.series_styles)) {
    model.data.series.forEach(function (s, idx) {
      if (!s || typeof s !== "object" || idx >= snap.series_styles.length) return;
      var st = snap.series_styles[idx];
      if (st !== null && st !== undefined) s.style = _deepCloneJson(st);
      else delete s.style;
    });
  }
  return model;
}
function applyThemeProfile(model, prof) {
  if (!model || typeof model !== "object" || !prof || typeof prof !== "object") return model;
  var disp = model.display = Object.assign({}, model.display || {});
  var typo = disp.typography = Object.assign({}, disp.typography || {});
  var labels = disp.labels = Object.assign({}, disp.labels || {});
  var legend = disp.legend = Object.assign({}, disp.legend || {});
  var tooltip = disp.tooltip = Object.assign({}, disp.tooltip || {});
  var pal = Array.isArray(prof.series_palette) ? prof.series_palette.slice() : [];
  var mode = String(prof.theme_mode || "dark");
  var text = String(prof.text || "#f8fafc");
  var muted = String(prof.muted || "#94a3b8");
  var accent = String(prof.accent || "#38bdf8");
  var inkPatch = {
    header_color: text,
    axis_tick_color: muted,
    axis_title_color: text,
    legend_color: text,
    legend_item_color: text,
    legend_title_color: text,
    value_label_color: text,
    tooltip_color: text,
    donut_center_color: text
  };
  Object.assign(typo, inkPatch);
  labels.color = text;
  legend.color = text;
  legend.item_color = text;
  legend.title_color = text;
  tooltip.color = text;
  Object.assign(disp, {
    theme_mode: mode,
    map_theme: mode,
    chart_background: "transparent",
    text_color: text,
    title_color: text,
    grid_color: String(prof.grid || ""),
    palette: pal,
    colors: pal,
    heatmap_colors: Array.isArray(prof.heatmap_colors) ? prof.heatmap_colors.slice() : [],
    colorbar_tick_color: muted,
    colorbar_title_color: text,
    gauge_value_color: accent,
    gauge_target_color: pal.length > 2 ? pal[2] : accent,
    table_header_color: String(prof.table_header_bg || ""),
    table_font_color: String(prof.table_text || ""),
    table_stripe_even_color: String(prof.table_even_bg || ""),
    table_stripe_odd_color: String(prof.table_odd_bg || ""),
    table_heat_color: String(prof.table_accent || "")
  });
  if (model.recipe && typeof model.recipe === "object") {
    model.recipe.typography = Object.assign({}, model.recipe.typography || {}, inkPatch);
  }
  if (model.data && Array.isArray(model.data.series) && pal.length) {
    var colorIdx = 0;
    model.data.series.forEach(function (s) {
      if (!s || typeof s !== "object") return;
      var role = String(s.role || "").toLowerCase();
      var sid = String(s.id || "").toLowerCase();
      var isTrend = role === "trend" || sid.slice(-6) === "-trend";
      if (isTrend) return;
      var st = String(s.type || "").toLowerCase();
      if (st !== "pie" && st !== "table" && st !== "heatmap") {
        s.style = Object.assign({}, s.style || {}, {color: pal[colorIdx % pal.length]});
      }
      colorIdx += 1;
    });
  }
  return model;
}
global.LytrizeLiveFilter = {filterRowIndexes: filterIdx, activeSlicersForChart: activeFor,
  hasActiveSlicers: hasActive, aggregate: aggr, sortPairs: sortP, rebuildModel: rebuild,
  recomputeKpi: recomputeKpi, distinctSlicerOptions: distinctSlicerOptions,
  cascadingSlicerOptions: cascadingSlicerOptions, matchSearchSuggestions: matchSearchSuggestions,
  compileSearchMatcher: compileSearchMatcher, hydratePayload: hydratePayload,
  resolveTablePayload: resolveTablePayload, snapshotThemeStyle: snapshotThemeStyle,
  restoreThemeStyle: restoreThemeStyle, applyThemeProfile: applyThemeProfile};

if (typeof window !== "undefined") {
  window.__lytrizeEvalSemanticMetric = evalSemanticMetric;
  window.__lytrizeFormatSemanticScalar = formatSemanticScalar;
}
if (typeof module !== "undefined" && module.exports) {
  module.exports = { evalSemanticMetric: evalSemanticMetric, formatSemanticScalar: formatSemanticScalar, numVal: numVal, filterRowIndexes: filterIdx, recomputeKpi: recomputeKpi, rebuildModel: rebuild, hydratePayload: hydratePayload };
}
})(typeof self !== "undefined" ? self : window);
