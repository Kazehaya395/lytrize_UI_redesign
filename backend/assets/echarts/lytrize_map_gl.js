/* Offline-first WebGL GPU map renderer for Lytrize powered by MapLibre GL JS.
 * Supports: Scatter, Bubble, Density, Supercluster Clustering, GPU KDE Heatmap,
 * Hexbin Polygons, Choropleth, Extruded 3D Polygons, OD Curved Arcs, Routes,
 * GeoJSON Geometry, Light/Dark Vector Boundaries, and opt-in Esri Satellite.
 */
(function (global) {
  "use strict";

  var _webglSupported = null;
  function supportsWebGL() {
    if (_webglSupported !== null) return _webglSupported;
    try {
      var canvas = document.createElement("canvas");
      var opts = { failIfMajorPerformanceCaveat: !global.__lytrizeForceWebGL };
      var gl = canvas.getContext("webgl2", opts) ||
        canvas.getContext("webgl", opts) ||
        canvas.getContext("experimental-webgl", opts);
      _webglSupported = !!gl;
    } catch (_) {
      _webglSupported = false;
    }
    return _webglSupported;
  }

  function shouldUseGL(model) {
    if (!global.maplibregl || !supportsWebGL() || !model) return false;
    if (model.chart_type !== "map_plot") return false;
    var disp = model.display || {};
    if (disp.empty_message) return false;
    var meta = (model.data && model.data.map) || {};
    var viz = String(disp.map_visualization || "").toLowerCase();
    // Spherical orthographic 3D globe stays on Canvas2D (MapLibre v3 uses Mercator).
    if (viz === "globe") return false;
    // Honour explicit Natural Earth / Equirectangular projection when not satellite/extruded.
    var proj = String(disp.map_projection || "").toLowerCase();
    var sat = String(disp.map_basemap || "").toLowerCase() === "satellite";
    if ((meta.mode === "choropleth") && viz !== "extruded" && !sat &&
        (proj === "natural earth" || proj === "equirectangular")) {
      return false;
    }
    return true;
  }

  function normKey(v) {
    return String(v == null ? "" : v).trim().toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  }

  function esc(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function fmtVal(v, numFmt) {
    if (v === null || v === undefined) return "";
    var n = Number(v);
    if (!Number.isFinite(n)) return String(v);
    var nf = numFmt && typeof numFmt === "object" ? numFmt : null;
    if (nf) {
      var uRaw = String(nf.units || "auto").toLowerCase();
      var av = Math.abs(n), div = 1, suf = "";
      if (uRaw === "auto") {
        if (av >= 1e9) { div = 1e9; suf = "B"; }
        else if (av >= 1e6) { div = 1e6; suf = "M"; }
        else if (av >= 1e3) { div = 1e3; suf = "K"; }
      } else if (uRaw === "b" || uRaw === "billions") { div = 1e9; suf = "B"; }
      else if (uRaw === "m" || uRaw === "millions") { div = 1e6; suf = "M"; }
      else if (uRaw === "k" || uRaw === "thousands") { div = 1e3; suf = "K"; }
      var dec = (nf.decimals !== undefined && nf.decimals !== null && nf.decimals !== "" && nf.decimals !== "auto")
        ? Math.max(0, Math.min(6, Number(nf.decimals))) : 2;
      var scaled = n / div;
      var body = scaled.toLocaleString(undefined, { maximumFractionDigits: dec });
      return String(nf.prefix || "") + body + suf + String(nf.suffix || "");
    }
    if (Math.abs(n) >= 1000) return n.toLocaleString(undefined, { maximumFractionDigits: 2 });
    return Number.isInteger(n) ? String(n) : n.toFixed(2).replace(/\.?0+$/, "");
  }

  function hexToRgb(hex) {
    var s = String(hex || "").replace("#", "");
    if (s.length === 3) s = s.split("").map(function (c) { return c + c; }).join("");
    if (!/^[0-9a-f]{6}$/i.test(s)) return [59, 130, 246];
    return [parseInt(s.slice(0, 2), 16), parseInt(s.slice(2, 4), 16), parseInt(s.slice(4, 6), 16)];
  }

  function samplePalette(palette, t) {
    var arr = (Array.isArray(palette) && palette.length) ? palette : ["#eff6ff", "#1d4ed8"];
    var clamped = Math.max(0, Math.min(1, isFinite(t) ? t : 0.5));
    var idx = clamped * (arr.length - 1);
    var a = Math.floor(idx), b = Math.min(arr.length - 1, a + 1), f = idx - a;
    var ca = hexToRgb(arr[a]), cb = hexToRgb(arr[b]);
    return "rgb(" + Math.round(ca[0] + (cb[0] - ca[0]) * f) + "," +
      Math.round(ca[1] + (cb[1] - ca[1]) * f) + "," +
      Math.round(ca[2] + (cb[2] - ca[2]) * f) + ")";
  }

  function colorForValue(v, display) {
    var palette = display.heatmap_colors || ["#eff6ff", "#1d4ed8"];
    var breaks = Array.isArray(display.heatmap_breaks) ? display.heatmap_breaks : [];
    if (breaks.length >= 3) {
      for (var i = 0; i < breaks.length - 1; i++) {
        if (v <= Number(breaks[i + 1]) || i === breaks.length - 2) {
          return samplePalette(palette, (i + 0.5) / (breaks.length - 1));
        }
      }
    }
    var lo = Number(display.heatmap_color_min != null ? display.heatmap_color_min : (display.heatmap_min || 0));
    var hi = Number(display.heatmap_color_max != null ? display.heatmap_color_max : (display.heatmap_max || 1));
    var t = hi > lo ? (v - lo) / (hi - lo) : 0.5;
    return samplePalette(palette, t);
  }

  function curvedArcCoords(src, dst, steps) {
    var n = steps || 24;
    var dx = dst[0] - src[0], dy = dst[1] - src[1];
    var dist = Math.hypot(dx, dy);
    if (dist < 1e-4) return [src, dst];
    var mx = (src[0] + dst[0]) * 0.5 - dy * 0.18;
    var my = (src[1] + dst[1]) * 0.5 + dx * 0.18;
    var pts = [];
    for (var i = 0; i <= n; i++) {
      var t = i / n, omt = 1 - t;
      pts.push([
        omt * omt * src[0] + 2 * omt * t * mx + t * t * dst[0],
        Math.max(-85, Math.min(85, omt * omt * src[1] + 2 * omt * t * my + t * t * dst[1])),
      ]);
    }
    return pts;
  }

  function buildGeoJsonSources(model, baseGeojson) {
    var meta = (model.data && model.data.map) || {};
    var disp = model.display || {};
    var mode = String(meta.mode || "scatter").toLowerCase();
    var viz = String(disp.map_visualization || "").toLowerCase();
    var series = (model.data && model.data.series) || [];
    var s0 = series[0] || { values: [] };

    // 1. Base boundaries (clone lightweight shallow property map only when choropleth/geojson)
    var baseFc = (baseGeojson && Array.isArray(baseGeojson.features))
      ? baseGeojson : { type: "FeatureCollection", features: [] };

    var choroFc = null;
    if (mode === "choropleth" || mode === "geojson" || viz === "extruded") {
      var byKey = Object.create(null), byName = Object.create(null);
      var vals = [];
      (s0.values || []).forEach(function (r) {
        if (!Array.isArray(r)) return;
        var k = normKey(r[0]), nm = normKey(r[2] || r[0]), num = Number(r[1]);
        byKey[k] = r; byName[nm] = r;
        if (Number.isFinite(num)) vals.push(num);
      });
      var lo = vals.length ? Math.min.apply(null, vals) : 0;
      var hi = vals.length ? Math.max.apply(null, vals) : 1;
      if (hi <= lo) hi = lo + 1;
      var landColor = disp.map_land_color || (String(disp.map_theme || "").toLowerCase() === "dark" ? "#1e293b" : "#e8edf4");

      choroFc = {
        type: "FeatureCollection",
        features: baseFc.features.map(function (f, idx) {
          var p = f.properties || {};
          var keys = [f.id, p.name, p.display_name, p.iso_a3, p.iso_3166_2, p.country_iso_a3];
          var row = null;
          for (var i = 0; i < keys.length; i++) {
            var nk = normKey(keys[i]);
            if (byKey[nk]) { row = byKey[nk]; break; }
            if (byName[nk]) { row = byName[nk]; break; }
          }
          var val = row && Number.isFinite(Number(row[1])) ? Number(row[1]) : null;
          var label = (row && row[2]) || p.display_name || p.name || String(f.id || "Region");
          var fill = val !== null ? colorForValue(val, disp) : landColor;
          var heightM = val !== null ? Math.round(40000 + Math.max(0, (val - lo) / (hi - lo)) * 900000) : 5000;
          return {
            type: "Feature",
            id: idx + 1,
            geometry: f.geometry,
            properties: {
              __lyLabel: String(label),
              __lyVal: val,
              __lyColor: fill,
              __lyHeight: heightM,
              __lyMatched: val !== null ? 1 : 0,
              __lyDetails: row && row[3] ? JSON.stringify(row[3]) : "{}",
            },
          };
        }),
      };
    }

    // 2. Foreground data layer (points, hexbins, flows, routes)
    var dataFc = { type: "FeatureCollection", features: [] };
    if (mode === "hexbin") {
      (s0.values || []).forEach(function (it, idx) {
        if (!it || !Array.isArray(it.ring) || it.ring.length < 4) return;
        var v = Number(Array.isArray(it.value) ? it.value[2] : it.value);
        dataFc.features.push({
          type: "Feature", id: idx + 1,
          geometry: { type: "Polygon", coordinates: [it.ring] },
          properties: {
            __lyLabel: String(it.name || "Hexbin"),
            __lyVal: Number.isFinite(v) ? v : 0,
            __lyColor: colorForValue(Number.isFinite(v) ? v : 0, disp),
            __lyDetails: JSON.stringify(it.details || {}),
          },
        });
      });
    } else if (mode === "flows" || mode === "routes") {
      var flLo = Number(disp.heatmap_min || 0), flHi = Number(disp.heatmap_max || 1);
      if (flHi <= flLo) flHi = flLo + 1;
      (s0.values || []).forEach(function (it, idx) {
        if (!it || !Array.isArray(it.coords) || it.coords.length < 2) return;
        var v = Number(it.value || 1);
        var ratio = Math.max(0, Math.min(1, (v - flLo) / (flHi - flLo)));
        var coords = mode === "flows" && it.coords.length === 2
          ? curvedArcCoords(it.coords[0], it.coords[1], 24)
          : it.coords;
        dataFc.features.push({
          type: "Feature", id: idx + 1,
          geometry: { type: "LineString", coordinates: coords },
          properties: {
            __lyLabel: String(it.name || (mode === "flows" ? "Flow" : "Route")),
            __lyVal: Number.isFinite(v) ? v : 1,
            __lyWidth: mode === "flows" ? (1.5 + ratio * 4.5) : 2.6,
            __lyColor: colorForValue(Number.isFinite(v) ? v : flLo, disp),
            __lyDetails: JSON.stringify(it.details || {}),
          },
        });
      });
    } else if (mode !== "choropleth" && mode !== "geojson") {
      var minPx = Number(disp.map_marker_min || 4), maxPx = Number(disp.map_marker_max || 22);
      var basePx = Math.max(2, Number(disp.map_marker_size || 6));
      var sizeBy = disp.map_size_by_value === true;
      var loD = Number(disp.heatmap_min || 0), hiD = Number(disp.heatmap_max || 1);
      if (hiD <= loD) hiD = loD + 1;
      var idxCounter = 1;
      series.forEach(function (ser) {
        var serName = String(ser.name || "Locations");
        (ser.values || []).forEach(function (pt) {
          var val = pt && pt.value;
          if (!Array.isArray(val) || val.length < 2) return;
          var lon = Number(val[0]), lat = Number(val[1]);
          if (!Number.isFinite(lon) || !Number.isFinite(lat)) return;
          var latC = Math.max(-85, Math.min(85, lat));
          var numVal = val[2] !== null && val[2] !== undefined && Number.isFinite(Number(val[2])) ? Number(val[2]) : null;
          var col = pt.itemColor || (numVal !== null ? colorForValue(numVal, disp) : "#4f46e5");
          var rad = basePx;
          if (sizeBy && val[3] !== undefined && Number.isFinite(Number(val[3]))) {
            rad = Math.max(minPx, Math.min(maxPx, Number(val[3]))) * 0.55;
          } else if (mode === "density" && numVal !== null) {
            var r = Math.max(0, Math.min(1, (numVal - loD) / (hiD - loD)));
            rad = Math.max(4, Math.min(18, 4 + Math.sqrt(r) * 14));
          }
          if (viz === "extruded") {
            // Build a compact hexagonal prism footprint around each city/point for 3D extrusion
            var degR = 0.28;
            var latScale = 1 / Math.max(0.35, Math.cos(latC * Math.PI / 180));
            var ring = [];
            for (var hi2 = 0; hi2 < 6; hi2++) {
              var ang = (hi2 * 60) * Math.PI / 180;
              ring.push([
                lon + Math.cos(ang) * degR * Math.min(2.2, latScale),
                Math.max(-85, Math.min(85, latC + Math.sin(ang) * degR)),
              ]);
            }
            ring.push(ring[0]);
            var exH = numVal !== null ? Math.round(60000 + Math.max(0, (numVal - loD) / (hiD - loD)) * 750000) : 120000;
            dataFc.features.push({
              type: "Feature", id: idxCounter++,
              geometry: { type: "Polygon", coordinates: [ring] },
              properties: {
                __lyLabel: String(pt.displayName || pt.name || "Location"),
                __lySeries: serName,
                __lyVal: numVal,
                __lyHeight: exH,
                __lyColor: col,
                __lyDetails: JSON.stringify(pt.details || {}),
              },
            });
          } else {
            dataFc.features.push({
              type: "Feature", id: idxCounter++,
              geometry: { type: "Point", coordinates: [lon, latC] },
              properties: {
                __lyLabel: String(pt.displayName || pt.name || "Location"),
                __lySeries: serName,
                __lyVal: numVal,
                __lyWeight: numVal !== null ? Math.max(0.05, Math.min(1, (numVal - loD) / (hiD - loD))) : 0.4,
                __lyColor: col,
                __lyRadius: rad,
                __lyCount: (pt.count !== undefined && pt.count !== null) ? Number(pt.count) : null,
                __lyShare: (pt.locationShare !== undefined && pt.locationShare !== null) ? Number(pt.locationShare) : null,
                __lyDetails: JSON.stringify(pt.details || {}),
              },
            });
          }
        });
      });
    }
    return { baseFc: baseFc, choroFc: choroFc, dataFc: dataFc };
  }

  function createStyleSpec(model, baseGeojson, sourcesData) {
    var meta = (model.data && model.data.map) || {};
    var disp = model.display || {};
    var mode = String(meta.mode || "scatter").toLowerCase();
    var viz = String(disp.map_visualization || "").toLowerCase();
    var dark = String(disp.map_theme || "").toLowerCase() === "dark";
    var sat = String(disp.map_basemap || "").toLowerCase() === "satellite";
    var land = disp.map_land_color || (dark ? "#1e293b" : "#e8edf4");
    var borderCol = disp.map_border_color || (dark ? "#64748b" : "#9aa8ba");
    var ocean = dark ? "#0b1322" : "#dbeafe";
    var opacity = Math.max(0.1, Math.min(1, Number(disp.map_marker_opacity || 0.85)));
    var showBorders = disp.map_borders !== false;

    var sources = {
      "ly-base": { type: "geojson", data: sourcesData.choroFc || sourcesData.baseFc },
      "ly-data": {
        type: "geojson",
        data: sourcesData.dataFc,
        cluster: mode === "cluster",
        clusterRadius: Number(disp.map_cluster_radius || 42),
        clusterMaxZoom: 14,
      },
    };
    if (sat) {
      sources["ly-sat"] = {
        type: "raster",
        tiles: ["https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"],
        tileSize: 256,
        maxzoom: 17,
      };
    }

    var layers = [{ id: "ly-bg", type: "background", paint: { "background-color": sat ? "#09111e" : ocean } }];
    if (sat) {
      layers.push({ id: "ly-sat-layer", type: "raster", source: "ly-sat", paint: { "raster-opacity": 0.96 } });
    }

    var isChoroOrGeom = (mode === "choropleth" || mode === "geojson");
    if (viz === "extruded" && isChoroOrGeom) {
      layers.push({
        id: "ly-base-extrude", type: "fill-extrusion", source: "ly-base",
        paint: {
          "fill-extrusion-color": ["coalesce", ["get", "__lyColor"], land],
          "fill-extrusion-height": ["coalesce", ["get", "__lyHeight"], 5000],
          "fill-extrusion-base": 0,
          "fill-extrusion-opacity": sat ? 0.72 : 0.9,
        },
      });
    } else if (!sat || isChoroOrGeom) {
      layers.push({
        id: "ly-base-fill", type: "fill", source: "ly-base",
        paint: {
          "fill-color": isChoroOrGeom ? ["coalesce", ["get", "__lyColor"], land] : land,
          "fill-opacity": sat ? (isChoroOrGeom ? 0.45 : 0.0) : 1.0,
        },
      });
    }

    if (showBorders) {
      layers.push({
        id: "ly-base-border", type: "line", source: "ly-base",
        paint: { "line-color": borderCol, "line-width": sat ? 1.0 : 1.15, "line-opacity": sat ? 0.75 : 0.9 },
      });
    }

    if (mode === "hexbin") {
      layers.push({
        id: "ly-hex-fill", type: "fill", source: "ly-data",
        paint: { "fill-color": ["get", "__lyColor"], "fill-opacity": opacity },
      });
      layers.push({
        id: "ly-hex-line", type: "line", source: "ly-data",
        paint: { "line-color": "rgba(255,255,255,0.45)", "line-width": 0.8 },
      });
    } else if (mode === "flows" || mode === "routes") {
      layers.push({
        id: "ly-lines", type: "line", source: "ly-data",
        layout: { "line-cap": "round", "line-join": "round" },
        paint: {
          "line-color": ["coalesce", ["get", "__lyColor"], "#6366f1"],
          "line-width": ["coalesce", ["get", "__lyWidth"], 2.4],
          "line-opacity": opacity,
        },
      });
    } else if (mode === "kde") {
      var heatColors = Array.isArray(disp.heatmap_colors) && disp.heatmap_colors.length >= 2
        ? disp.heatmap_colors : ["#3b82f6", "#22d3ee", "#facc15", "#ef4444"];
      var rampExpr = ["interpolate", ["linear"], ["heatmap-density"], 0, "rgba(0,0,0,0)"];
      for (var hi = 0; hi < heatColors.length; hi++) {
        rampExpr.push(0.15 + (hi / Math.max(1, heatColors.length - 1)) * 0.85, heatColors[hi]);
      }
      layers.push({
        id: "ly-kde-heat", type: "heatmap", source: "ly-data",
        paint: {
          "heatmap-weight": ["coalesce", ["get", "__lyWeight"], 0.4],
          "heatmap-intensity": ["interpolate", ["linear"], ["zoom"], 0, 1.1, 10, 2.5],
          "heatmap-radius": ["interpolate", ["linear"], ["zoom"], 0, Math.max(10, Number(disp.map_kde_radius || 22)), 10, 36],
          "heatmap-color": rampExpr,
          "heatmap-opacity": opacity,
        },
      });
    } else if (mode === "cluster") {
      var clPal = disp.heatmap_colors || ["#3b82f6", "#6366f1", "#ec4899"];
      layers.push({
        id: "ly-clusters", type: "circle", source: "ly-data",
        filter: ["has", "point_count"],
        paint: {
          "circle-color": ["step", ["get", "point_count"], clPal[0], 25, clPal[Math.floor(clPal.length / 2)], 150, clPal[clPal.length - 1]],
          "circle-radius": ["step", ["get", "point_count"], 15, 25, 21, 150, 28],
          "circle-opacity": 0.9,
          "circle-stroke-width": 1.5,
          "circle-stroke-color": "#ffffff",
        },
      });
      layers.push({
        id: "ly-points", type: "circle", source: "ly-data",
        filter: ["!", ["has", "point_count"]],
        layout: {
          "circle-sort-key": ["-", ["coalesce", ["get", "__lyRadius"], 5.5]],
        },
        paint: {
          "circle-color": ["coalesce", ["get", "__lyColor"], "#4f46e5"],
          "circle-radius": ["coalesce", ["get", "__lyRadius"], 5.5],
          "circle-opacity": opacity,
          "circle-stroke-width": 0.9,
          "circle-stroke-color": "rgba(255,255,255,0.6)",
        },
      });
    } else if (!isChoroOrGeom && viz === "extruded") {
      layers.push({
        id: "ly-city-extrude", type: "fill-extrusion", source: "ly-data",
        paint: {
          "fill-extrusion-color": ["coalesce", ["get", "__lyColor"], "#4f46e5"],
          "fill-extrusion-height": ["coalesce", ["get", "__lyHeight"], 120000],
          "fill-extrusion-base": 0,
          "fill-extrusion-opacity": opacity,
        },
      });
    } else if (!isChoroOrGeom) {
      layers.push({
        id: "ly-points", type: "circle", source: "ly-data",
        layout: {
          "circle-sort-key": ["-", ["coalesce", ["get", "__lyRadius"], 5.5]],
        },
        paint: {
          "circle-color": ["coalesce", ["get", "__lyColor"], "#4f46e5"],
          "circle-radius": ["coalesce", ["get", "__lyRadius"], 5.5],
          "circle-opacity": opacity,
          "circle-stroke-width": 0.85,
          "circle-stroke-color": dark || sat ? "rgba(255,255,255,0.65)" : "rgba(15,23,42,0.35)",
        },
      });
    }
    return { version: 8, sources: sources, layers: layers };
  }

  function readTypo(model) {
    return (model && model.recipe && model.recipe.typography) || (model && model.display && model.display.typography) || {};
  }

  function hexOrRgbLuma(color) {
    var s = String(color || "").trim();
    var m = s.match(/^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/i);
    var r, g, b;
    if (m) {
      r = Number(m[1]); g = Number(m[2]); b = Number(m[3]);
    } else {
      var h = s.replace(/^#/, "");
      if (/^[0-9a-f]{3}$/i.test(h)) h = h.split("").map(function (c) { return c + c; }).join("");
      if (!/^[0-9a-f]{6}$/i.test(h)) return 1;
      r = parseInt(h.slice(0, 2), 16); g = parseInt(h.slice(2, 4), 16); b = parseInt(h.slice(4, 6), 16);
    }
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255;
  }

  function applyTipStyle(tip, model) {
    if (!tip) return;
    var typ = readTypo(model);
    var sz = Math.max(8, Math.min(48, Number(typ.tooltip_size || 12)));
    var disp = (model && model.display) || {};
    var isLightMap = String(disp.theme_mode || "light").toLowerCase() === "light" &&
      String(disp.map_theme || "").toLowerCase() !== "dark" &&
      String(disp.map_basemap || "").toLowerCase() !== "satellite";
    var rawClr = String(typ.tooltip_color || "").trim();
    var isAutoClr = !rawClr || rawClr.toLowerCase() === "auto";
    var clr = isAutoClr ? (isLightMap ? "#0f172a" : "#f8fafc") : rawClr;
    var fam = String(typ.family || "Inter").trim() || "Inter";
    var fst = String(typ.font_style || "").toLowerCase();
    var darkText = isAutoClr ? isLightMap : (hexOrRgbLuma(clr) < 0.35);
    tip.style.color = clr;
    tip.style.fontSize = sz + "px";
    tip.style.fontFamily = '"' + fam + '",sans-serif';
    tip.style.fontStyle = fst.indexOf("italic") >= 0 ? "italic" : "normal";
    tip.style.fontWeight = fst.indexOf("bold") >= 0 ? "700" : "400";
    tip.style.lineHeight = "1.4";
    tip.style.maxWidth = Math.max(260, Math.round(sz * 17)) + "px";
    tip.style.background = darkText ? "rgba(255,255,255,0.96)" : "rgba(15,23,42,0.95)";
    tip.style.border = darkText ? "1px solid rgba(148,163,184,0.45)" : "1px solid rgba(148,163,184,0.28)";
  }

  function ensureHud(root, model, state) {
    var typ = readTypo(model);
    var bodyFam = String(typ.family || "Inter").trim() || "Inter";
    var hud = state.hud;
    if (!hud) {
      hud = document.createElement("div");
      hud.className = "ly-gl-hud";
      hud.style.cssText = "position:absolute;inset:0;pointer-events:none;z-index:12;";
      root.appendChild(hud);
      state.hud = hud;
    }
    hud.style.fontFamily = '"' + bodyFam + '","Noto Sans",sans-serif';
    var disp = model.display || {};
    var dark = String(disp.map_theme || "").toLowerCase() === "dark" || String(disp.map_basemap || "").toLowerCase() === "satellite";
    var cardLight = String(disp.theme_mode || "light").toLowerCase() === "light";
    var ink = (dark || !cardLight) ? "#f8fafc" : "#0f172a";
    var pillBg = (dark || !cardLight) ? "rgba(15,23,42,0.78)" : "rgba(255,255,255,0.88)";
    var hdrClr = String(typ.header_color || "").trim();
    var hdrInk = (hdrClr && hdrClr.toLowerCase() !== "auto") ? hdrClr : ink;
    var hdrFam = String(typ.header_family || bodyFam).trim() || bodyFam;
    var hdrSt = String(typ.header_font_style || "bold").toLowerCase();
    var hdrSize = Math.max(10, Math.min(36, Number(typ.header_size || disp.title_size || 15)));
    var hdrAlign = String(typ.header_align || "left").toLowerCase();
    var hdrPos = hdrAlign === "center" ? "left:50%;transform:translateX(-50%);" : (hdrAlign === "right" ? "right:12px;" : "left:12px;");
    var html = "";
    if (model.title) {
      html += '<div style="position:absolute;top:8px;' + hdrPos + 'max-width:75%;padding:3px 8px;border-radius:6px;background:' + pillBg + ';color:' + esc(hdrInk) + ';font-family:\'' + esc(hdrFam) + '\',sans-serif;font-size:' + hdrSize + 'px;font-weight:' + (hdrSt.indexOf("bold") >= 0 ? "700" : "500") + ';font-style:' + (hdrSt.indexOf("italic") >= 0 ? "italic" : "normal") + ';white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' + esc(model.title) + '</div>';
    }
    var legend = disp.legend || {};
    var series = (model.data && model.data.series) || [];
    var seriesNames = series.map(function (s) { return String(s.name || "Locations"); });
    var seriesSig = seriesNames.join("\u0001");
    if (state.legendSeriesSig !== seriesSig) {
      state.legendSeriesSig = seriesSig;
      state.hiddenSeries = Object.create(null);
    }
    var hiddenSeries = state.hiddenSeries || (state.hiddenSeries = Object.create(null));
    var _safeCssColor = function (val) {
      var s = String(val || "").trim();
      return /^(#[0-9a-fA-F]{3,8}|(?:rgb|hsl)a?\([0-9.,\s/%+-]+\))$/.test(s) ? s : "";
    };
    var _resolveInk = function (raw, fallback) {
      var s = String(raw || "").trim();
      if (!s || s.toLowerCase() === "auto") return fallback;
      return _safeCssColor(s) || fallback;
    };
    var showColorbar = false;
    var cbAtBottomRight = false;
    if (legend.show && series.length > 1 && series.length <= 25) {
      var lpos = String(legend.position || "bottom left").trim().toLowerCase();
      var lLayout = String(legend.layout || "auto").trim().toLowerCase();
      var lVert = lLayout === "vertical" || (lLayout === "auto" && (lpos === "left" || lpos === "right"));
      var lStyle = "";
      if (lpos === "top" || lpos === "top center") {
        lStyle = "top:38px;left:50%;transform:translateX(-50%);";
      } else if (lpos === "bottom" || lpos === "bottom center") {
        lStyle = "bottom:28px;left:50%;transform:translateX(-50%);";
      } else if (lpos === "left") {
        lStyle = "top:50%;left:10px;transform:translateY(-50%);";
      } else if (lpos === "right") {
        lStyle = "top:50%;right:10px;transform:translateY(-50%);";
      } else {
        lStyle = (lpos.indexOf("top") >= 0 ? "top:38px;" : "bottom:28px;") + (lpos.indexOf("right") >= 0 ? "right:10px;" : "left:10px;");
      }
      var legSz = Math.max(8, Math.min(24, Number(typ.legend_item_size || legend.font_size || 11)));
      var legInk = _resolveInk(typ.legend_item_color, ink);
      var legDir = lVert ? "flex-direction:column;align-items:flex-start;max-height:68%;overflow-y:auto;" : "flex-direction:row;flex-wrap:wrap;max-width:65%;";
      html += '<div class="ly-gl-legend" style="position:absolute;' + lStyle + 'display:flex;' + legDir + 'gap:6px 10px;padding:5px 10px;border-radius:6px;background:' + pillBg + ';color:' + esc(legInk) + ';font-size:' + legSz + 'px;pointer-events:auto;user-select:none;box-shadow:0 1px 4px rgba(15,23,42,0.12);">';
      series.forEach(function (s) {
        var sName = String(s.name || "Locations");
        var isHidden = !!hiddenSeries[sName];
        var c = ((s.values && s.values[0] && s.values[0].itemColor) || "#6366f1");
        html += '<span class="ly-gl-leg-item" data-series="' + esc(sName) + '" title="Click to toggle ' + esc(sName) + '" style="display:inline-flex;align-items:center;gap:4px;cursor:pointer;opacity:' + (isHidden ? "0.38" : "1") + ';text-decoration:' + (isHidden ? "line-through" : "none") + ';"><span style="width:9px;height:9px;border-radius:50%;background:' + esc(c) + ';display:inline-block;flex-shrink:0;"></span>' + esc(sName) + '</span>';
      });
      html += '</div>';
    } else if (disp.show_colorbar !== false && (disp.map_numeric_color || ((model.data && model.data.map && model.data.map.mode) || "") === "choropleth" || ((model.data && model.data.map && model.data.map.mode) || "") === "hexbin" || ((model.data && model.data.map && model.data.map.mode) || "") === "kde" || ((model.data && model.data.map && model.data.map.mode) || "") === "flow" || ((model.data && model.data.map && model.data.map.mode) || "") === "route") && disp.map_colour_constant !== true) {
      showColorbar = true;
      var rawPal = Array.isArray(disp.heatmap_colors) ? disp.heatmap_colors : ["#eff6ff", "#1d4ed8"];
      var pal = rawPal.map(_safeCssColor).filter(Boolean);
      if (pal.length < 2) pal = ["#eff6ff", "#1d4ed8"];
      var lo = disp.heatmap_color_min != null ? disp.heatmap_color_min : (disp.heatmap_min || 0);
      var hi = disp.heatmap_color_max != null ? disp.heatmap_color_max : (disp.heatmap_max || 1);
      var cbPos = String(disp.colorbar_position || "right").trim().toLowerCase();
      var cbOrient = String(disp.colorbar_orientation || "auto").trim().toLowerCase();
      var cbVert = cbOrient === "vertical" || (cbOrient === "auto" && (cbPos === "left" || cbPos === "right"));
      var cbTitleSz = Math.max(8, Math.min(36, Number(disp.colorbar_title_size || 11)));
      var cbTickSz = Math.max(8, Math.min(28, Number(disp.colorbar_tick_size || 10)));
      var cbTitleClr = _resolveInk(disp.colorbar_title_color, ink);
      var cbTickClr = _resolveInk(disp.colorbar_tick_color, ink);
      var cbBorder = disp.colorbar_border ? "border:1px solid rgba(100,116,139,0.55);" : "";
      var cbPosCss = "";
      if (cbPos === "top" || cbPos === "top center") {
        cbPosCss = "top:38px;left:50%;transform:translateX(-50%);";
      } else if (cbPos === "bottom" || cbPos === "bottom center") {
        cbPosCss = "bottom:26px;left:50%;transform:translateX(-50%);";
      } else if (cbPos === "left") {
        cbPosCss = "top:50%;left:10px;transform:translateY(-50%);";
      } else if (cbPos === "right") {
        cbPosCss = "top:50%;right:10px;transform:translateY(-50%);";
      } else if (cbPos.indexOf("top") >= 0 && cbPos.indexOf("left") >= 0) {
        cbPosCss = "top:38px;left:10px;";
      } else if (cbPos.indexOf("top") >= 0 && cbPos.indexOf("right") >= 0) {
        cbPosCss = "top:38px;right:10px;";
      } else if (cbPos.indexOf("bottom") >= 0 && cbPos.indexOf("left") >= 0) {
        cbPosCss = "bottom:26px;left:10px;";
      } else {
        cbPosCss = "bottom:26px;right:10px;";
        cbAtBottomRight = true;
      }
      var hiTxt = fmtVal(hi) + (Number(disp.heatmap_outliers || 0) > 0 ? "+" : "");
      var loTxt = fmtVal(lo);
      html += '<div class="ly-gl-colorbar" style="position:absolute;' + cbPosCss + 'padding:6px 9px;border-radius:6px;background:' + pillBg + ';' + cbBorder + 'box-shadow:0 1px 4px rgba(15,23,42,0.12);">';
      var cbTitleText = String(disp.colorbar_title || disp.map_value_title || "").trim();
      if (cbTitleText) {
        html += '<div style="font-weight:600;line-height:1.2;margin-bottom:5px;color:' + esc(cbTitleClr) + ';font-size:' + cbTitleSz + 'px;">' + esc(cbTitleText) + '</div>';
      }
      if (cbVert) {
        var vGrad = "linear-gradient(0deg," + pal.join(",") + ")";
        html += '<div style="display:flex;align-items:stretch;gap:7px;">';
        html += '<div style="width:12px;height:110px;border-radius:4px;background:' + esc(vGrad) + ';flex-shrink:0;"></div>';
        html += '<div style="display:flex;flex-direction:column;justify-content:space-between;line-height:1.1;color:' + esc(cbTickClr) + ';font-size:' + cbTickSz + 'px;"><span>' + esc(hiTxt) + '</span><span>' + esc(loTxt) + '</span></div>';
        html += '</div>';
      } else {
        var hGrad = "linear-gradient(90deg," + pal.join(",") + ")";
        html += '<div style="min-width:140px;height:9px;border-radius:4px;background:' + esc(hGrad) + ';"></div>';
        html += '<div style="display:flex;justify-content:space-between;gap:12px;margin-top:4px;line-height:1.1;color:' + esc(cbTickClr) + ';font-size:' + cbTickSz + 'px;"><span>' + esc(loTxt) + '</span><span>' + esc(hiTxt) + '</span></div>';
      }
      html += '</div>';
    }
    // Compact bubble-size legend when Size is mapped to a numeric measure
    if (disp.map_size_by_value === true && disp.map_size_title &&
        disp.map_size_min_val != null && disp.map_size_max_val != null &&
        Number(disp.map_size_max_val) > Number(disp.map_size_min_val)) {
      var sLo = Number(disp.map_size_min_val), sHi = Number(disp.map_size_max_val);
      var sMid = (sLo + sHi) * 0.5;
      var szBottom = cbAtBottomRight ? "78px" : "26px";
      var strokeCol = (dark || !cardLight) ? "rgba(226,232,240,0.75)" : "rgba(51,65,85,0.65)";
      html += '<div style="position:absolute;bottom:' + szBottom + ';right:10px;padding:4px 8px;border-radius:6px;background:' + pillBg + ';color:' + ink + ';font-size:10px;">';
      html += '<div style="font-weight:600;margin-bottom:3px;">Size: ' + esc(disp.map_size_title) + '</div>';
      html += '<div style="display:flex;align-items:center;gap:8px;">';
      html += '<span style="display:inline-flex;align-items:center;gap:3px;"><span style="width:6px;height:6px;border-radius:50%;border:1.5px solid ' + strokeCol + ';display:inline-block;"></span>' + esc(fmtVal(sLo)) + '</span>';
      html += '<span style="display:inline-flex;align-items:center;gap:3px;"><span style="width:10px;height:10px;border-radius:50%;border:1.5px solid ' + strokeCol + ';display:inline-block;"></span>' + esc(fmtVal(sMid)) + '</span>';
      html += '<span style="display:inline-flex;align-items:center;gap:3px;"><span style="width:15px;height:15px;border-radius:50%;border:1.5px solid ' + strokeCol + ';display:inline-block;"></span>' + esc(fmtVal(sHi)) + '</span>';
      html += '</div></div>';
    }
    var noticeText = [disp.map_notice, disp.map_diagnostics_notice].filter(Boolean).join(" · ");
    if (noticeText) {
      html += '<div style="position:absolute;bottom:4px;left:10px;max-width:62%;padding:2px 7px;border-radius:4px;background:' + pillBg + ';color:' + ink + ';opacity:.86;font-size:10px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' + esc(noticeText) + '</div>';
    }
    var sat = String(disp.map_basemap || "").toLowerCase() === "satellite";
    var attr = sat ? "Imagery © Esri, Maxar · Natural Earth" : "Natural Earth (offline)";
    html += '<div style="position:absolute;bottom:4px;right:8px;padding:1px 6px;border-radius:4px;background:' + pillBg + ';color:' + ink + ';opacity:.78;font-size:10px;">' + attr + '</div>';
    hud.innerHTML = html;
    // Wire interactive category legend clicks to MapLibre GPU filter
    var applySeriesFilter = function () {
      var map = state.map;
      if (!map) return;
      var meta2 = (state.model && state.model.data && state.model.data.map) || {};
      var mMode = String(meta2.mode || "scatter").toLowerCase();
      var hiddenList = Object.keys(hiddenSeries).filter(function (k) { return !!hiddenSeries[k]; });
      var visClause = hiddenList.length ? ["!", ["in", ["get", "__lySeries"], ["literal", hiddenList]]] : null;
      if (map.getLayer("ly-points")) {
        if (mMode === "cluster") {
          map.setFilter("ly-points", visClause ? ["all", ["!", ["has", "point_count"]], visClause] : ["!", ["has", "point_count"]]);
        } else {
          map.setFilter("ly-points", visClause);
        }
      }
      if (map.getLayer("ly-city-extrude")) {
        map.setFilter("ly-city-extrude", visClause);
      }
    };
    var legItems = hud.querySelectorAll(".ly-gl-leg-item");
    for (var li = 0; li < legItems.length; li++) {
      legItems[li].addEventListener("click", function (ev) {
        ev.stopPropagation();
        var sName = this.getAttribute("data-series");
        if (!sName) return;
        if (hiddenSeries[sName]) {
          delete hiddenSeries[sName];
        } else {
          hiddenSeries[sName] = true;
          // Never leave all categories hidden: reset all to visible if last one was toggled off
          var anyVis = seriesNames.some(function (n) { return !hiddenSeries[n]; });
          if (!anyVis) {
            Object.keys(hiddenSeries).forEach(function (k) { delete hiddenSeries[k]; });
          }
        }
        applySeriesFilter();
        ensureHud(root, state.model, state);
      });
    }
    if (state.loaded || (state.map && state.map.isStyleLoaded())) {
      applySeriesFilter();
    }
  }

  function drawLabelsOverlay(root, state) {
    var map = state.map, m = state.model;
    if (!map || !m || (!state.loaded && !map.isStyleLoaded())) return;
    var disp = m.display || {}, meta = (m.data && m.data.map) || {};
    var mode = String(meta.mode || "scatter").toLowerCase();
    var showLabels = disp.map_show_labels !== false && mode !== "density" && mode !== "kde" && mode !== "hexbin";
    var isCluster = mode === "cluster";
    var lc = state.labelCanvas;
    if (!lc) {
      lc = document.createElement("canvas");
      lc.className = "ly-gl-labels";
      lc.style.cssText = "position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:6;";
      root.appendChild(lc);
      state.labelCanvas = lc;
    }
    var w = Math.max(1, root.clientWidth), h = Math.max(1, root.clientHeight);
    var dpr = Math.min(2, global.devicePixelRatio || 1);
    if (lc.width !== Math.round(w * dpr) || lc.height !== Math.round(h * dpr)) {
      lc.width = Math.round(w * dpr); lc.height = Math.round(h * dpr);
    }
    var ctx = lc.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    if (isCluster && map.getLayer("ly-clusters")) {
      var clusters = map.queryRenderedFeatures({ layers: ["ly-clusters"] }) || [];
      ctx.font = "700 11px Inter, sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillStyle = "#ffffff";
      for (var ci = 0; ci < clusters.length; ci++) {
        var f = clusters[ci], coords = f.geometry && f.geometry.coordinates;
        if (!coords) continue;
        var pt = map.project(coords);
        var txt = String((f.properties && (f.properties.point_count_abbreviated || f.properties.point_count)) || "");
        if (txt) ctx.fillText(txt, pt.x, pt.y);
      }
    }
    if (showLabels && map.getLayer("ly-points")) {
      var pts = map.queryRenderedFeatures({ layers: ["ly-points"] }) || [];
      var dark = String(disp.map_theme || "").toLowerCase() === "dark" || String(disp.map_basemap || "").toLowerCase() === "satellite";
      var typLbl = readTypo(m);
      var lblSz = Math.max(8, Math.min(22, Number(typLbl.axis_tick_size || 10)));
      var lblFam = String(typLbl.family || "Inter").trim() || "Inter";
      var rawAxClr = String(typLbl.axis_tick_color || "").trim();
      var axClr = (rawAxClr && rawAxClr.toLowerCase() !== "auto") ? rawAxClr : (dark ? "#f8fafc" : "#0f172a");
      ctx.font = "500 " + lblSz + "px '" + lblFam + "', sans-serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      var boxes = [];
      for (var pi = 0; pi < pts.length && boxes.length < 70; pi++) {
        var pf = pts[pi], pcoords = pf.geometry && pf.geometry.coordinates;
        var lbl = pf.properties && pf.properties.__lyLabel;
        if (!pcoords || !lbl || lbl === "Location" || lbl === "Density") continue;
        var p = map.project(pcoords), tw = Math.min(110, ctx.measureText(lbl).width + 6), bx = p.x + 8, by = p.y - 7;
        if (bx < 4 || bx + tw > w - 4 || by < 24 || by + 14 > h - 20) continue;
        var collide = false;
        for (var bi = 0; bi < boxes.length; bi++) {
          var b = boxes[bi];
          if (!(bx + tw < b[0] || bx > b[2] || by + 14 < b[1] || by > b[3])) { collide = true; break; }
        }
        if (collide) continue;
        boxes.push([bx, by, bx + tw, by + 14]);
        if (dark) {
          ctx.lineWidth = 2.6;
          ctx.strokeStyle = "rgba(15,23,42,0.88)";
          ctx.strokeText(lbl, bx, p.y, 110);
        }
        ctx.fillStyle = axClr;
        ctx.fillText(lbl, bx, p.y, 110);
      }
    }
  }

  function attachEvents(root, state) {
    var map = state.map;
    if (state.eventsBound) return;
    state.eventsBound = true;
    map.on("render", function () { drawLabelsOverlay(root, state); });
    var tip = document.createElement("div");
    tip.className = "ly-gl-tip";
    tip.style.cssText = "position:absolute;display:none;pointer-events:none;z-index:20;padding:7px 10px;border-radius:6px;box-shadow:0 8px 20px rgba(2,6,23,.4);";
    applyTipStyle(tip, state.model);
    root.appendChild(tip);
    state.tip = tip;

    var queryLayers = ["ly-clusters", "ly-points", "ly-city-extrude", "ly-hex-fill", "ly-lines", "ly-base-extrude", "ly-base-fill"];
    map.on("mousemove", function (e) {
      var activeLayers = queryLayers.filter(function (id) { return !!map.getLayer(id); });
      if (!activeLayers.length) { tip.style.display = "none"; return; }
      var hits = map.queryRenderedFeatures(e.point, { layers: activeLayers });
      if (!hits || !hits.length) {
        tip.style.display = "none";
        map.getCanvas().style.cursor = "";
        return;
      }
      var top = hits[0], props = top.properties || {};
      if (top.layer && top.layer.id === "ly-base-fill" && !props.__lyMatched) {
        tip.style.display = "none";
        map.getCanvas().style.cursor = "";
        return;
      }
      map.getCanvas().style.cursor = "pointer";
      applyTipStyle(tip, state.model);
      var lines = [];
      if (props.cluster) {
        lines.push("<strong>Cluster</strong>");
        lines.push("Points: " + esc(props.point_count_abbreviated || props.point_count));
      } else {
        var _typ = readTypo(state.model);
        var _tmap = (_typ.tooltip_labels && typeof _typ.tooltip_labels === "object") ? _typ.tooltip_labels : {};
        var _stripTbl = function (s) {
          return String(s || "").replace(/\b[A-Za-z_][A-Za-z0-9_]*\.\s*(?=[A-Za-z_])/g, "");
        };
        var _resLbl = function (rawKey, fallback) {
          var k = String(rawKey || "");
          var ck = _stripTbl(k);
          var m = _tmap[k] || _tmap[ck];
          return (m && String(m).trim()) ? String(m).trim() : _stripTbl(fallback != null ? fallback : k);
        };
        var _hdrPfx = (_tmap.__header__ && String(_tmap.__header__).trim()) ? (String(_tmap.__header__).trim() + ": ") : "";
        var rawVtitle = (state.model && state.model.display && state.model.display.map_value_title) || "Value";
        var vtitle = _resLbl(rawVtitle, rawVtitle);
        var colocated = [];
        if (top.layer && top.layer.id === "ly-points" && top.geometry && Array.isArray(top.geometry.coordinates)) {
          var tLon = top.geometry.coordinates[0], tLat = top.geometry.coordinates[1];
          var tLbl = String(props.__lyLabel || "");
          var seenKeys = Object.create(null);
          for (var hi3 = 0; hi3 < hits.length && colocated.length < 6; hi3++) {
            var hf = hits[hi3];
            if (!hf || !hf.layer || hf.layer.id !== "ly-points") continue;
            var hp = hf.properties || {};
            var hc = hf.geometry && hf.geometry.coordinates;
            var sameCoord = hc && Math.abs(hc[0] - tLon) < 1e-4 && Math.abs(hc[1] - tLat) < 1e-4;
            var sameLabel = tLbl && String(hp.__lyLabel || "") === tLbl && sameCoord;
            if (!sameCoord && !sameLabel) continue;
            var dk = String(hp.__lySeries || "") + "|" + String(hf.id != null ? hf.id : hi3);
            if (seenKeys[dk]) continue;
            seenKeys[dk] = true;
            colocated.push(hp);
          }
        }
        var appendCountLine = function (pObj, outArr) {
          if (pObj.__lyCount !== undefined && pObj.__lyCount !== null && pObj.__lyCount !== "null") {
            var cNum = Number(pObj.__lyCount);
            if (Number.isFinite(cNum) && cNum > 0) {
              var sPart = "";
              if (pObj.__lyShare !== undefined && pObj.__lyShare !== null && pObj.__lyShare !== "null") {
                var shNum = Number(pObj.__lyShare);
                if (Number.isFinite(shNum)) sPart = " (" + fmtVal(shNum) + "%)";
              }
              outArr.push("Records: " + esc(fmtVal(cNum)) + sPart);
            }
          }
        };
        if (colocated.length > 1) {
          lines.push("<strong>" + esc(_hdrPfx + (props.__lyLabel || "Location")) + "</strong>");
          colocated.forEach(function (cp, ci2) {
            var dot = '<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:' + esc(cp.__lyColor || "#6366f1") + ';margin-right:5px;vertical-align:middle;"></span>';
            var sub = [];
            if (cp.__lyVal !== undefined && cp.__lyVal !== null && cp.__lyVal !== "null") {
              sub.push(esc(vtitle) + ": " + esc(fmtVal(cp.__lyVal)));
            }
            try {
              var cdet = JSON.parse(cp.__lyDetails || "{}");
              Object.keys(cdet).forEach(function (k) {
                if (cdet[k] !== null && cdet[k] !== undefined) sub.push(esc(_resLbl(k, k)) + ": " + esc(fmtVal(cdet[k])));
              });
            } catch (_) {}
            appendCountLine(cp, sub);
            var sep = ci2 > 0 ? "border-top:1px solid rgba(148,163,184,0.22);margin-top:4px;padding-top:4px;" : "margin-top:3px;";
            lines.push('<div style="' + sep + '">' + dot + sub.join(" · ") + "</div>");
          });
        } else {
          lines.push("<strong>" + esc(_hdrPfx + (props.__lyLabel || "Location")) + "</strong>");
          if (props.__lyVal !== undefined && props.__lyVal !== null && props.__lyVal !== "null") {
            lines.push(esc(vtitle) + ": " + esc(fmtVal(props.__lyVal)));
          }
          try {
            var det = JSON.parse(props.__lyDetails || "{}");
            Object.keys(det).forEach(function (k) {
              if (det[k] !== null && det[k] !== undefined) lines.push(esc(_resLbl(k, k)) + ": " + esc(fmtVal(det[k])));
            });
          } catch (_) {}
          appendCountLine(props, lines);
        }
      }
      tip.innerHTML = lines.join("<br>");
      tip.style.display = "block";
      var rw = root.clientWidth || 400, rh = root.clientHeight || 300;
      var twTip = tip.offsetWidth || 220, thTip = tip.offsetHeight || 110;
      tip.style.left = Math.max(6, Math.min(rw - twTip - 6, e.point.x + 12)) + "px";
      tip.style.top = Math.max(6, Math.min(rh - thTip - 6, e.point.y + 12)) + "px";
    });
    map.on("mouseleave", function () { tip.style.display = "none"; map.getCanvas().style.cursor = ""; });

    map.on("click", function (e) {
      var activeLayers = queryLayers.filter(function (id) { return !!map.getLayer(id); });
      if (!activeLayers.length) return;
      var hits = map.queryRenderedFeatures(e.point, { layers: activeLayers });
      if (!hits || !hits.length) return;
      var top = hits[0], props = top.properties || {};
      if (props.cluster && props.cluster_id != null && map.getSource("ly-data")) {
        map.getSource("ly-data").getClusterExpansionZoom(props.cluster_id, function (err, zoom) {
          if (!err) map.easeTo({ center: top.geometry.coordinates, zoom: zoom });
        });
        return;
      }
      if (typeof global.__lyToggleMapCrossFilter === "function" && state.model) {
        var m = state.model, cfg = (m.recipe && m.recipe.config) || {}, mMeta = (m.data && m.data.map) || {};
        var targetCol = (mMeta.mode === "choropleth" || mMeta.mode === "geojson")
          ? (cfg.geo_col || cfg.location_col) : (cfg.location_col || cfg.color_col);
        var val = props.__lyRawKey || props.__lyKey || props.__lyLabel || props.__lySeries;
        if (targetCol && val && val !== "Location" && val !== "Density" && val !== "Hexbin") {
          var keyAttr = (root.id || "").replace(/^chart-/, "");
          global.__lyToggleMapCrossFilter(keyAttr, m.uid || ("chart-" + keyAttr), targetCol, val);
        }
      }
    });
  }

  function dispose(root) {
    if (!root || !root.__lyGl) return;
    var st = root.__lyGl;
    try { if (st.ro) st.ro.disconnect(); } catch (_) {}
    try { if (st.map) st.map.remove(); } catch (_) {}
    try { if (st.hud) st.hud.remove(); } catch (_) {}
    try { if (st.labelCanvas) st.labelCanvas.remove(); } catch (_) {}
    try { if (st.tip) st.tip.remove(); } catch (_) {}
    try { if (st.container) st.container.remove(); } catch (_) {}
    delete root.__lyGl;
  }

  function render(root, model, geojson) {
    if (!shouldUseGL(model) || !root) return false;
    var disp = model.display || {}, meta = (model.data && model.data.map) || {}, cfg = (model.recipe && model.recipe.config) || {};
    var viz = String(disp.map_visualization || "").toLowerCase();
    var sat = String(disp.map_basemap || "").toLowerCase() === "satellite";
    var dark = String(disp.map_theme || "").toLowerCase() === "dark";
    var mode = String(meta.mode || "scatter").toLowerCase();
    var st = root.__lyGl;
    var camCenter = Array.isArray(disp.map_center) ? disp.map_center : [0, 20];
    var span = Number(disp.map_frame_span || 0);
    var mapZoom = span > 0 ? Math.max(0.8, Math.min(9.5, Math.log2(360 / span))) : Math.max(0.8, Number(disp.map_zoom || 1.2) - 0.3);
    var styleKey = [viz, sat ? "sat" : (dark ? "dark" : "light"), mode, disp.map_borders !== false ? 1 : 0, (disp.heatmap_colors || []).join(","), Number(disp.map_marker_opacity || 0.85).toFixed(2), disp.map_kde_radius || 24, meta.id || "", disp.map_projection || "", disp.map_cluster ? 1 : 0, disp.map_marker_size || "", disp.map_show_labels ? 1 : 0, disp.theme_mode || ""].join("|");
    var srcs = buildGeoJsonSources(model, geojson);

    if (!st) {
      root.textContent = "";
      if (getComputedStyle(root).position === "static") root.style.position = "relative";
      var holder = document.createElement("div");
      holder.className = "ly-gl-canvas-wrap";
      holder.style.cssText = "position:absolute;inset:0;width:100%;height:100%;user-select:none;-webkit-user-select:none;";
      root.appendChild(holder);
      var styleSpec = createStyleSpec(model, geojson, srcs);
      var map;
      try {
        map = new global.maplibregl.Map({
          container: holder,
          style: styleSpec,
          center: camCenter,
          zoom: mapZoom,
          pitch: viz === "extruded" ? 45 : 0,
          bearing: viz === "extruded" ? -14 : 0,
          attributionControl: false,
          preserveDrawingBuffer: Boolean((typeof window !== "undefined" && window.__lytrizeExportMode) || cfg.preserve_drawing_buffer || disp.preserve_drawing_buffer),
        });
      } catch (err) {
        holder.remove();
        return false;
      }
      st = {
        map: map, container: holder, model: model, styleKey: styleKey,
        lastCamSig: JSON.stringify([camCenter, disp.map_scope, meta.id]),
        loaded: false, pending: null,
      };
      root.__lyGl = st;
      map.on("load", function () {
        st.loaded = true;
        attachEvents(root, st);
        drawLabelsOverlay(root, st);
        map.once("idle", function () { drawLabelsOverlay(root, st); });
        if (st.pending) {
          var p = st.pending; st.pending = null;
          render(root, p.model, p.geojson);
        }
      });
      st.ro = new ResizeObserver(function () {
        if (st.map) try { st.map.resize(); } catch (_) {}
      });
      st.ro.observe(root);
      ensureHud(root, model, st);
      return true;
    }

    st.model = model;
    if (st.tip) applyTipStyle(st.tip, model);
    ensureHud(root, model, st);
    var camSig = JSON.stringify([camCenter, disp.map_scope, meta.id]);
    if (st.styleKey !== styleKey) {
      st.styleKey = styleKey;
      st.map.setStyle(createStyleSpec(model, geojson, srcs));
      st.map.setPitch(viz === "extruded" ? 45 : 0);
      st.map.setBearing(viz === "extruded" ? -14 : 0);
    } else if (st.loaded || st.map.isStyleLoaded()) {
      var ds = st.map.getSource("ly-data");
      if (ds && ds.setData) ds.setData(srcs.dataFc);
      var bs = st.map.getSource("ly-base");
      if (bs && bs.setData) bs.setData(srcs.choroFc || srcs.baseFc);
    } else {
      st.pending = { model: model, geojson: geojson };
    }
    if (st.lastCamSig !== camSig) {
      st.lastCamSig = camSig;
      st.map.jumpTo({ center: camCenter, zoom: mapZoom });
    }
    return true;
  }

  global.LytrizeGLMap = {
    supportsWebGL: supportsWebGL,
    shouldUseGL: shouldUseGL,
    render: render,
    dispose: dispose,
  };
})(window);
