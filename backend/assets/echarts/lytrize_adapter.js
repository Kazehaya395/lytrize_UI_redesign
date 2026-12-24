/* Lytrize semantic ChartModel v1 -> Apache ECharts options.
 * Keep saved data declarative. This adapter owns layout policy, including a
 * fixed single-line scroll legend and reserved plot space for outside labels.
 */
(function (global) {
  "use strict";

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
      return ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"})[c];
    });
  }

  function cleanNumber(value) {
    if (value === null || value === undefined || value === "") return null;
    var n = Number(value);
    return Number.isFinite(n) ? n : null;
  }

  /* Tooltip numbers: grouped thousands, short decimals. The old formatter
     printed the raw value array ("-75.0152,40.71,555,8") which read as
     garbage; now only the metric is printed, formatted. */
  function fmtLyNumber(value) {
    var n = Number(value);
    if (!isFinite(n)) return String(value == null ? "" : value);
    var abs = Math.abs(n);
    if (abs >= 1000) {
      var s = n.toLocaleString(undefined, {maximumFractionDigits: 2});
      return s;
    }
    if (abs >= 1) return String(Math.round(n * 1000) / 1000);
    if (n !== 0 && abs < 0.001) return n.toExponential(2);
    return String(Math.round(n * 10000) / 10000);
  }

  /* ---- Number display for chart values ------------------------------------
     The tooltip printed the RAW float the model carried, so a mean of
     59.29274509803921 showed all seventeen digits. Value formatting is a
     display concern and is shared by every surface that prints a number --
     the tooltip, the data labels, the axis ticks -- so it lives in one place.

     `format` is {units, decimals}:
       units    "auto" (compact K/B/M), "none" (plain grouped thousands),
                "thousands" (always K), "millions" (always M), "billions"
       decimals 0..6, or omitted/"auto" for the old short form.
     Sub-unit magnitudes are never rounded away: with decimals=0 a value of
     0.42 still prints 0.42, because printing "0" for real data is a lie. */
  function formatLyValue(value, format) {
    var n = Number(value);
    if (value === null || value === undefined || value === "" || !isFinite(n)) {
      return value === null || value === undefined ? "" : String(value);
    }
    var fmt = format || {};
    var units = String(fmt.units || "auto").toLowerCase();
    var rawDecimals = fmt.decimals;
    var autoDecimals = rawDecimals === undefined || rawDecimals === null ||
      rawDecimals === "" || String(rawDecimals).toLowerCase() === "auto";
    var decimals = autoDecimals ? null : Math.max(0, Math.min(6, Number(rawDecimals)));
    var abs = Math.abs(n);
    var scaled = n, suffix = "";
    var compact = units === "auto" || units === "thousands" ||
      units === "millions" || units === "billions" || units === "trillions";
    if (compact) {
      /* A forced unit is the MINIMUM scale, not a cap. "Thousands" applied
         literally printed 6,000,000 as "6000K" and pinned a 0..150 axis to
         "0.001K"; the unit chosen should be the smallest one that keeps the
         number readable, and it escalates from there. */
      var rank = {thousands: 1, millions: 2, billions: 3, trillions: 4}[units] || 0;
      var use = 0;
      if (abs >= 1e12 && rank <= 4) use = 12;
      else if (abs >= 1e9 && rank <= 3) use = 9;
      else if (abs >= 1e6 && rank <= 2) use = 6;
      else if (abs >= 1e3 && rank <= 1) use = 3;
      else if (units === "trillions" && abs >= 1e10) use = 12;
      else if (units === "billions" && abs >= 1e7) use = 9;
      else if (units === "millions" && abs >= 1e4) use = 6;
      else if (units === "thousands" && abs >= 1e1) use = 3;
      if (use === 12) { scaled = n / 1e12; suffix = "T"; }
      else if (use === 9) { scaled = n / 1e9; suffix = "B"; }
      else if (use === 6) { scaled = n / 1e6; suffix = "M"; }
      else if (use === 3) { scaled = n / 1e3; suffix = "K"; }
    }
    /* Rounding can cross a unit boundary: 999,999 with one decimal is
       "1000.0 K", which reads as a bug. Escalate to the next unit whenever the
       rounded magnitude reaches 1000 and a bigger unit is available. */
    if (suffix) {
      var probePlaces = (decimals === null) ? 2 : Math.max(decimals, 0);
      if (Math.abs(Number(scaled.toFixed(probePlaces))) >= 1000) {
        if (suffix === "K") { scaled = scaled / 1e3; suffix = "M"; }
        else if (suffix === "M") { scaled = scaled / 1e3; suffix = "B"; }
        else if (suffix === "B") { scaled = scaled / 1e3; suffix = "T"; }
      }
    }
    // Sub-unit values keep the precision they need; a fixed 0..6 decimal
    // count would otherwise turn 0.42 into "0".
    var places = decimals;
    if (places === null) places = Math.abs(scaled) >= 1 ? 2 : 4;
    var text;
    if (Math.abs(scaled) < 1 && scaled !== 0 && places < 2) places = 2;
    if (places === 0) {
      text = String(Math.round(scaled));
    } else {
      text = scaled.toFixed(places).replace(/\.?0+$/, "");
      if (text === "" || text === "-") text = "0";
    }
    // A NON-ZERO value must never print as "0" -- the requested decimal count
    // is a display preference, not licence to claim the measurement was zero
    // (0.42 with decimals=0, or 12.5 micro-units). Add just enough places to
    // keep the value visible, and fall back to scientific notation when even
    // six places cannot show it.
    if (Number(text) === 0 && scaled !== 0) {
      var spare = 0;
      while (Number(scaled.toFixed(spare)) === 0 && spare < 6) spare += 1;
      if (Number(scaled.toFixed(spare)) !== 0) {
        text = scaled.toFixed(spare).replace(/\.?0+$/, "");
      } else {
        text = scaled.toExponential(2);
      }
    }
    if (!suffix && units === "none") {
      // Grouped thousands for a plain reading ("1,234,567").
      var parts = text.split(".");
      parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ",");
      text = parts.join(".");
    }
    return text + suffix;
  }

  /* The value formatter for a given chart surface: the chart-level format,
     unless the layout overrode it for labels or tooltips specifically. */
  function lyNumberFormat(display, layout, scope) {
    var dUnits = display && display.units;
    var dDec = display && display.decimals;
    var base = (layout && (layout.number_format || layout.value_format)) ||
      (display && (display.number_format || display.value_format)) ||
      ((dUnits !== undefined || dDec !== undefined) ?
        {units: dUnits || "auto", decimals: dDec !== undefined ? dDec : "auto"} : {});
    if (!base || typeof base !== "object") base = {};
    if (!scope) return base;
    var override = (layout && layout[scope + "_format"]) ||
      (display && display[scope + "_format"]) || null;
    if (!override || typeof override !== "object") return base;
    return {units: override.units || base.units || "auto",
            decimals: override.decimals !== undefined ? override.decimals : base.decimals};
  }

  function escHtml(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function fontStyle(typography, part, size, color) {
    var heading = part === "header";
    var style = String((typography || {})[heading ? "header_font_style" : "font_style"] || "Normal").toLowerCase();
    var fallbackColor = heading ? "#111827" : "#263247";
    return {
      fontFamily: String((typography || {})[heading ? "header_family" : "family"] || "Inter"),
      fontSize: Number(size || (heading ? 20 : 12)),
      fontWeight: style.indexOf("bold") >= 0 ? 700 : 400,
      fontStyle: style.indexOf("italic") >= 0 || style.indexOf("oblique") >= 0 ? "italic" : "normal",
      color: configuredColor(color, fallbackColor)
    };
  }

  function parseColor(value) {
    var match = String(value || "").match(/^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([\d.]+))?/i);
    if (match && match[4] !== undefined && Number(match[4]) === 0) return null;
    if (match) return [Number(match[1]), Number(match[2]), Number(match[3])];
    var hex = String(value || "").trim().replace(/^#/, "");
    if (/^[0-9a-f]{3}$/i.test(hex)) hex = hex.split("").map(function (c) { return c + c; }).join("");
    if (/^[0-9a-f]{6}$/i.test(hex)) return [parseInt(hex.slice(0, 2), 16), parseInt(hex.slice(2, 4), 16), parseInt(hex.slice(4, 6), 16)];
    return null;
  }

  function cardHostTheme(root) {
    var node = root;
    while (node && typeof node.getAttribute === "function") {
      var t = node.getAttribute("data-ly-card-theme") || node.getAttribute("data-ly-theme-mode");
      if (t === "light" || t === "dark") return t;
      node = node.parentElement;
    }
    return "";
  }

  function contrastColor(root, fallback, themeMode) {
    var hostTheme = cardHostTheme(root);
    if (hostTheme === "light") return "#111827";
    if (hostTheme === "dark") return "#f8fafc";
    if (themeMode === "dark") return "#f8fafc";
    if (themeMode === "light") return "#111827";
    var node = root;
    while (node && typeof getComputedStyle === "function") {
      var color = getComputedStyle(node).backgroundColor;
      var rgb = parseColor(color);
      if (rgb) {
        var luminance = (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) / 255;
        return luminance > 0.55 ? "#111827" : "#f8fafc";
      }
      node = node.parentElement;
    }
    var ink = parseColor(fallback);
    if (ink) {
      var inkLightness = (0.2126 * ink[0] + 0.7152 * ink[1] + 0.0722 * ink[2]) / 255;
      return inkLightness > 0.55 ? "#f8fafc" : "#111827";
    }
    return "#111827";
  }

  function configuredColor(value, fallback) {
    var color = String(value || "").trim();
    return !color || color.toLowerCase() === "auto" ? fallback : color;
  }

  function formatCompactNumber(value) {
    if (value === null || value === undefined || !isFinite(value)) return "";
    var n = Number(value);
    var sign = n < 0 ? "-" : "";
    var abs = Math.abs(n);
    if (abs >= 1e12) return sign + trimNum(abs / 1e12) + "T";
    if (abs >= 1e9) return sign + trimNum(abs / 1e9) + "B";
    if (abs >= 1e6) return sign + trimNum(abs / 1e6) + "M";
    if (abs >= 1e3) return sign + trimNum(abs / 1e3) + "K";
    return sign + trimNum(abs);
  }
  function trimNum(v) {
    if (v >= 100) return String(Math.round(v));
    if (v >= 10) return String(Math.round(v * 10) / 10);
    return String(Math.round(v * 100) / 100);
  }
  // Graphics are the only label surface guaranteed to paint for every ECharts
  // component in every renderer (the continuous visualMap drops its default
  // tick labels and its `name` on some builds), so chart chrome that must
  // always be visible -- the colour-bar title -- is drawn this way.
  var log = {error: function (message) {
    if (typeof console !== "undefined" && console.error) console.error(message);
  }};

  function pushGraphic(option, item) {
    if (!option.graphic) option.graphic = [];
    if (!Array.isArray(option.graphic)) option.graphic = [option.graphic];
    // Every graphic element created through this helper is chart chrome that
    // must paint ON TOP of the series. Without an explicit z, ECharts gives a
    // graphic element z=0 while a map/heatmap series defaults to z=2 -- so the
    // colour-bar caption was present in the option (and in the display list)
    // but was drawn UNDERNEATH the map fill and never became visible. That is
    // why a map looked like it had no colour-bar title at all.
    if (item.z == null) item.z = 20;
    option.graphic.push(item);
  }

  function orderedNames(names, order) {
    var result = names.slice();
    var mode = String(order || "Normal").toLowerCase();
    if (mode.indexOf("reverse") >= 0 || mode.indexOf("z-a") >= 0) result.reverse();
    else if (mode.indexOf("a-z") >= 0) result.sort(function (a, b) { return a.localeCompare(b); });
    return result;
  }

  function effectiveFrameZoom(display, width, height, fallbackZoom) {
    var span = Number(display && display.map_frame_span);
    var w = Number(width), h = Number(height);
    if (!isFinite(span) || span <= 0 || !isFinite(w) || !isFinite(h) || w <= 0 || h <= 0) {
      return Math.max(1, isFinite(fallbackZoom) ? fallbackZoom : 1);
    }
    // World pixel width at zoom 1 == 0.92*min(W,H); grow until the span fills
    // ~84% of the panel width (leaves room for the colour bar on the right).
    var base = 0.92 * Math.min(w, h);
    var zoom = (0.84 * w * 360) / (span * base);
    return Math.max(1.5, Math.min(12, zoom));
  }

  function mapProjection(name) {
    var mode = String(name || "natural earth").toLowerCase();
    if (mode !== "natural earth" && mode !== "mercator" && mode !== "equirectangular") {
      mode = "natural earth";
    }
    // ECharts lays projections out with y growing DOWNWARD on screen and,
    // when a projection is set, disables its usual y flip (invertY=false).
    // Projections must therefore return north-negative y; unproject reverses
    // that. Both take and return lon/lat in DEGREES, like ECharts' own
    // Mercator example (y = -ln(tan(pi/4 + phi/2))).
    if (mode === "equirectangular") {
      return {project: function (point) {
        return [point[0] * Math.PI / 180, -point[1] * Math.PI / 180];
      }, unproject: function (point) {
        return [point[0] * 180 / Math.PI, -point[1] * 180 / Math.PI];
      }};
    }
    if (mode === "mercator") {
      return {project: function (point) {
        var lambda = point[0] * Math.PI / 180;
        var phi = Math.max(-85.05112878, Math.min(85.05112878, point[1])) * Math.PI / 180;
        return [lambda, -Math.log(Math.tan(Math.PI / 4 + phi / 2))];
      }, unproject: function (point) {
        return [point[0] * 180 / Math.PI,
          (2 * Math.atan(Math.exp(-point[1])) - Math.PI / 2) * 180 / Math.PI];
      }};
    }
    function xFactor(phi) {
      // Natural Earth parallels, l(phi): see Wikipedia "Natural Earth
      // projection". The previous powers (phi^12/phi^14/phi^16) drove the
      // factor negative above ~65 deg and folded the high latitudes inside
      // out, rendering the world as a thin distorted band.
      var p2 = phi * phi, p4 = p2 * p2, p6 = p4 * p2, p10 = p6 * p4, p12 = p6 * p6;
      return 0.8707 - 0.131979 * p2 - 0.013791 * p4 +
        0.003971 * p10 - 0.001529 * p12;
    }
    function yProject(phi) {
      var p2 = phi * phi, p4 = p2 * p2, p6 = p4 * p2, p8 = p4 * p4;
      return phi * (1.007226 + p2 * (0.015085 + p4 * (-0.044475 + 0.028874 * p2 - 0.005916 * p4)));
    }
    return {project: function (point) {
      var lambda = point[0] * Math.PI / 180;
      var phi = Math.max(-89.5, Math.min(89.5, point[1])) * Math.PI / 180;
      return [lambda * xFactor(phi), -yProject(phi)];
    }, unproject: function (point) {
      var y = -point[1];
      var phi = Math.max(-1.56, Math.min(1.56, y));
      for (var i = 0; i < 12; i++) {
        var delta = 1e-6;
        var derivative = (yProject(phi + delta) - yProject(phi - delta)) / (2 * delta);
        if (!Number.isFinite(derivative) || Math.abs(derivative) < 1e-9) break;
        phi -= (yProject(phi) - y) / derivative;
      }
      return [point[0] / xFactor(phi) * 180 / Math.PI, phi * 180 / Math.PI];
    }};
  }

  function buildOption(model, width, height, root) {
    if (!model || model.schema_version !== 1 || model.kind !== "chart") {
      throw new Error("Unsupported Lytrize chart model");
    }
    var display = model.display || {};
    var recipe = model.recipe || {};
    var typography = Object.assign({}, display.typography || {}, recipe.typography || {});
    var layout = recipe.layout || {};
    var legend = display.legend || {};
    var labels = display.labels || {};
    var titleText = model.title || "";
    var topTitle = display.title_position !== "bottom";
    // executive responsive tiers (enabled by default unless display.responsive === false):
    // Progressive element hiding protects the main plot area when 3-4 charts share a row.
    var responsiveOn = display.responsive !== false;
    var isCompact = responsiveOn && (width < 400 || height < 245);
    var isTight = responsiveOn && (width < 310 || height < 205);
    var isUltraCompact = responsiveOn && (width < 235 || height < 165);
    var headerPx = Number(typography.header_size || display.title_size);
    if (!isFinite(headerPx) || headerPx <= 0) { headerPx = 20; }
    var effectiveHeaderPx = isTight ? Math.min(headerPx, 14) :
      (isCompact ? Math.min(headerPx, 16) : headerPx);
    var titleBand = titleText ? Math.max(isCompact ? 26 : 34, effectiveHeaderPx + (isCompact ? 10 : 16)) : 8;
    var legendPos = String(legend.position || "bottom center").toLowerCase().replace(/[_-]+/g, " ").replace(/\s+/g, " ").trim();
    var legendTitle = String(legend.title || "");
    var _rawSeries = (model.data && Array.isArray(model.data.series)) ? model.data.series : [];
    var _isCatChart = model.chart_type === "categorical" || model.chart_type === "bar";
    // A lone single-series categorical bar chart has category names on its axis;
    // ECharts only renders legend entries matching series[].name, so reserving a
    // top/side legend band creates a phantom empty gap when no overlay series exists.
    var isPhantomBarLegend = _isCatChart && _rawSeries.length === 1 && (_rawSeries[0].type !== "line") && !display.category_colors && legend.force_show !== true;
    // Progressive hiding step 1: drop legend on ultra-compact cards to preserve plot area.
    var hasLegend = legend.show !== false && !isUltraCompact && !isPhantomBarLegend;
    var atTop = legendPos.indexOf("top") === 0;
    var atBottom = legendPos.indexOf("bottom") === 0;
    var atLeft = legendPos === "left";
    var atRight = legendPos === "right";
    var atCenter = legendPos.indexOf("center") >= 0;
    var atEnd = legendPos.indexOf("right") >= 0 && !atRight;
    var legendOrientation = String(legend.layout || "auto").toLowerCase();
    if (legendOrientation !== "vertical" && legendOrientation !== "horizontal") {
      legendOrientation = (atLeft || atRight) ? "vertical" : "horizontal";
    }
    var legendEntryCount = 0;
    if (hasLegend) {
      if (Array.isArray(legend.data) && legend.data.length) {
        legendEntryCount = legend.data.length;
      } else if (_rawSeries.length > 1) {
        legendEntryCount = _rawSeries.length;
      } else if (_rawSeries.length === 1) {
        var _sv = _rawSeries[0].values;
        legendEntryCount = Array.isArray(_sv) ? _sv.length : 0;
      }
    }
    var legendRowHeight = Math.max(16, Number(legend.font_size || 11) + 8);
    var legendRows = legendOrientation === "vertical" ? 0 :
      Math.max(1, Math.ceil((legendEntryCount * 92) / Math.max(160, width - 24)));
    var legendWantedBand = Math.max(30, legendRows * legendRowHeight + 10);
    var legendMaxBand = isTight ? 24 : (isCompact ? Math.min(30, Math.round(height * 0.16)) : Math.max(30, Math.round(height / 3)));
    var legendBand = !hasLegend ? 6 : legendOrientation === "vertical" ?
      Math.min(Math.max(76, height * 0.28), Math.max(76, height * 0.44)) :
      Math.min(legendMaxBand, legendWantedBand);
    // Compact arrow pager (type: "scroll") for BOTH horizontal (top/bottom) and
    // vertical (left/right) legends whenever entries exceed one clean line/column,
    // preventing vertical legends from wrapping into column 2 over the chart.
    var availVertLegendH = Math.max(40, height - titleBand - 20);
    var vertLegendOverflows = legendOrientation === "vertical" &&
      (legendEntryCount * (legendRowHeight + 2)) > availVertLegendH;
    var legendMustScroll = hasLegend && (
      (legendOrientation !== "vertical" && legendWantedBand > legendMaxBand) ||
      vertLegendOverflows
    );
    var legendTitleBand = hasLegend && legendTitle ? Math.max(20,
      Number(typography.legend_title_size || legend.title_font_size || 11) + 8) : 0;
    var sideLegend = atLeft || atRight;
    // Width a vertical left/right legend column occupies, so the plot
    // grid can leave room for it instead of sitting underneath it.
    var sideLegendWidth = (hasLegend && sideLegend && legendOrientation === "vertical") ?
      Math.max(74, Math.min(150, width * 0.28)) : 0;
    var sideLegendGutter = sideLegendWidth ? sideLegendWidth + 18 : 0;
    var isRose = model.chart_type === "nightingale_rose";
    var isPie = model.chart_type === "pie_chart" || model.chart_type === "pie" || isRose;
    var isSunburst = model.chart_type === "sunburst";
    var isSankey = model.chart_type === "sankey";
    var isCalendar = model.chart_type === "calendar_heatmap";
    var isWaterfall = model.chart_type === "waterfall";
    var isFunnel = model.chart_type === "funnel";
    var isGauge = model.chart_type === "radial_gauge";
    var isGlobeMap = false;
    var isCategorical = model.chart_type === "categorical" || model.chart_type === "bar";
    var isScatter = model.chart_type === "scatter_plot" || model.chart_type === "scatter";
    var isHeatmap = model.chart_type === "matrix_heatmap" || model.chart_type === "heatmap";
    var isMap = (model.chart_type === "map_plot" || isGlobeMap) && model.data && model.data.map &&
      !!model.data.map.asset;
    var satellite = isMap && String(display.map_basemap || "").toLowerCase() === "satellite";
    var isDarkMap = isMap && (satellite || String(display.map_theme || "").toLowerCase() === "dark");
    var autoValueColor = contrastColor(root, display.text_color || "#111827", display.theme_mode);
    var _lightCardDarkDefaults = {"#f8fafc": "#111827", "#f1f5f9": "#111827", "#e2e8f0": "#334155",
      "#cbd5e1": "#475569", "#f8fbff": "#0f172a", "#ecfeff": "#0f172a", "#fff7ff": "#0f172a",
      "#fff7ed": "#0f172a", "#eff6ff": "#0f172a", "#effaf3": "#0f172a", "#ffffff": "#111827", "#fff": "#111827"};
    var _safeLightInk = function (c, fallback) {
      var resolved = configuredColor(c, fallback);
      if (autoValueColor === "#111827" && !isDarkMap) {
        var mapped = _lightCardDarkDefaults[String(resolved || "").toLowerCase()];
        if (mapped) return mapped;
      }
      return resolved;
    };
    var axisInk = isDarkMap ? "#e2e8f0" : _safeLightInk(typography.axis_tick_color,
      autoValueColor);
    var axisTitleInk = _safeLightInk(typography.axis_title_color, axisInk);
    var headerInk = _safeLightInk(typography.header_color,
      isDarkMap ? "#f8fafc" : axisInk);
    var oldDefaultLabelColor = ["#fff", "#ffffff", "#e2e8f0", "#f8fafc"].indexOf(
      String((labels || {}).color || "").toLowerCase()) >= 0;
    var valueLabelColor = _safeLightInk(typography.value_label_color,
      oldDefaultLabelColor ? autoValueColor : _safeLightInk((labels || {}).color, autoValueColor));
    var tooltipColor = _safeLightInk(typography.tooltip_color, autoValueColor);
    // One formatter instance for the chart's tooltip rows; the format itself is
    // resolved from layout/display so the settings panel can drop in values.
    var tooltipNumberFormat = lyNumberFormat(display, layout, "tooltip");
    var labelNumberFormat = lyNumberFormat(display, layout, "label");
    var axisNumberFormat = lyNumberFormat(display, layout, "axis");
    var tooltipValueFormatter = function (value) {
      return formatLyValue(value, tooltipNumberFormat);
    };
    var tooltipBackground = autoValueColor === "#111827" ? "rgba(255,255,255,.96)" : "rgba(15,23,42,.96)";
    var customTooltipMap = (typography.tooltip_labels && typeof typography.tooltip_labels === "object")
      ? typography.tooltip_labels : {};
    var customLegacyRaw = String(typography.tooltip_label || "").trim();
    var customLegacyParts = customLegacyRaw
      ? customLegacyRaw.split(/[|,]/).map(function (s) { return s.trim(); }).filter(Boolean) : [];
    function stripTablePrefix(raw) {
      return String(raw || "").replace(/\b[A-Za-z_][A-Za-z0-9_]*\.\s*(?=[A-Za-z_])/g, "");
    }
    function customHeaderPrefix() {
      var h = customTooltipMap.__header__;
      return (h && String(h).trim()) ? (String(h).trim() + ": ") : "";
    }
    function resolveTooltipLabel(rawKey, fallbackDefault, seriesIdx) {
      var k = String(rawKey || "");
      var cleanK = stripTablePrefix(k);
      var mapped = customTooltipMap[k] || customTooltipMap[cleanK];
      if (!mapped && typeof seriesIdx === "number") {
        mapped = customTooltipMap["__series_" + seriesIdx + "__"];
      }
      if (mapped && String(mapped).trim()) {
        return String(mapped).trim();
      }
      if (typeof seriesIdx === "number" && customLegacyParts.length) {
        return customLegacyParts[Math.min(seriesIdx, customLegacyParts.length - 1)];
      }
      return stripTablePrefix(fallbackDefault != null ? fallbackDefault : k);
    }
    // Legend ink mirrors theme_figure (chart_display._LIGHT_TEXT_REMAP): a
    // stored DARK default is rewritten for a light card, a colour the user
    // picked survives untouched, and "auto"/unset falls back to the ink
    // computed for the card. autoValueColor is "#111827" exactly when the
    // card under the chart reads light (app light mode or a light export
    // board), so the same rule holds on screen and in exports.
    var legendLightRemap = {"#f8fafc": "#1e293b", "#f1f5f9": "#1e293b", "#e2e8f0": "#334155",
      "#cbd5e1": "#334155", "#94a3b8": "#475569", "#64748b": "#475569",
      "#f5f7ff": "#0f172a", "#ffffff": "#1e293b", "#fff": "#1e293b",
      "white": "#1e293b"};
    var themedLegendColor = function (value, fallback) {
      var ink = String(value || "").trim();
      if (!ink || ink.toLowerCase() === "auto") return fallback;
      return autoValueColor === "#111827" ? (legendLightRemap[ink.toLowerCase()] || ink) : ink;
    };
    var legendItemColor = isDarkMap
      ? configuredColor(typography.legend_item_color, configuredColor(legend.item_color, "#f1f5f9"))
      : themedLegendColor(typography.legend_item_color,
          themedLegendColor(legend.item_color, autoValueColor));
    var legendTitleColor = isDarkMap
      ? configuredColor(typography.legend_title_color, configuredColor(legend.title_color, legendItemColor))
      : themedLegendColor(typography.legend_title_color,
          themedLegendColor(legend.title_color, legendItemColor));
    var legendTitleWidth = legendTitle && !sideLegend ?
      Math.min(Math.max(42, legendTitle.length * Number(legend.font_size || 11) * 0.62 + 8),
        Math.max(42, width * 0.42)) : 0;
    var AUTO_LIGHT_PALETTE = ["#4f46e5", "#0ea5e9", "#10b981", "#f59e0b", "#ef4444", "#8b5cf6", "#ec4899", "#14b8a6"];
    var AUTO_DARK_PALETTE = ["#818cf8", "#38bdf8", "#34d399", "#fbbf24", "#f87171", "#a78bfa", "#f472b6", "#2dd4bf"];
    var isDarkTheme = String(display.theme_mode || "").toLowerCase() === "dark" || !!isDarkMap;
    var useAutoThemePalette = display.palette_mode === "auto" || (!display.palette && !display.colors);
    var color = useAutoThemePalette ? (isDarkTheme ? AUTO_DARK_PALETTE : AUTO_LIGHT_PALETTE) : (display.palette || display.colors);
    var animEnabled = display.animation !== false;
    var mapBgDefault = (isDarkMap && !satellite) ? "#0f172a" : "transparent";
    var cardBgChoice = (display.chart_background && display.chart_background !== "transparent")
      ? display.chart_background : mapBgDefault;
    var option = {
      backgroundColor: isMap ? cardBgChoice : (display.chart_background || "transparent"),
      animation: animEnabled,
      animationThreshold: Number(display.animation_threshold || 1500),
      animationDuration: animEnabled ? Number(display.animation_duration || 420) : 0,
      animationEasing: display.animation_easing || "cubicOut",
      animationDurationUpdate: animEnabled ? Number(display.animation_duration_update || 380) : 0,
      animationEasingUpdate: display.animation_easing_update || "cubicInOut",
      textStyle: fontStyle(typography, "body", typography.axis_tick_size,
        axisInk),
      color: Array.isArray(color) ? color : undefined,
      title: titleText ? {
        text: titleText,
        left: String(display.title_align || typography.header_align || "left").toLowerCase(),
        top: topTitle ? 4 : undefined,
        bottom: topTitle ? undefined : (hasLegend && !atTop ? legendBand + 2 : 4),
        width: Math.max(80, width - 18),
        overflow: "truncate",
        backgroundColor: satellite ? "rgba(15,23,42,0.58)" : undefined,
        borderRadius: satellite ? 6 : 0,
        textStyle: Object.assign(fontStyle(typography, "header",
          effectiveHeaderPx,
          headerInk), {overflow: "truncate"},
          isDarkMap ? {textBorderColor: "rgba(15,23,42,0.88)", textBorderWidth: 2} : {}),
        padding: isCompact ? [3, 6] : [4, 8]
      } : undefined,
      legend: hasLegend ? {
        type: legendMustScroll ? "scroll" : "plain",
        orient: legendOrientation,
        left: (atLeft || legendPos.indexOf("left") >= 0) ? 6 :
          atCenter ? "center" : (atEnd || atRight) ? undefined : 8 + legendTitleWidth,
        right: (atEnd || atRight) ? 6 : undefined,
        top: atTop ? titleBand + legendTitleBand + 2 : sideLegend ? "middle" : undefined,
        bottom: atBottom ? (titleText && !topTitle ? titleBand + 2 : 2) : undefined,
        width: sideLegend ? Math.max(74, Math.min(150, width * 0.28)) :
          Math.max(40, width - legendTitleWidth - 16),
        height: sideLegend ? Math.max(40, height - titleBand - 12) : legendBand,
        pageIconSize: 9,
        pageButtonItemGap: 4,
        pageTextStyle: {color: legendItemColor, fontSize: 10},
        itemWidth: isCompact ? 8 : 10,
        itemHeight: isCompact ? 8 : 10,
        itemGap: isCompact ? 6 : 10,
        textStyle: fontStyle(typography, "body",
          typography.legend_item_size || legend.font_size,
          legendItemColor),
        selectedMode: (legend.click === false || layout.legend_itemclick === "false" || layout.legend_itemclick === "none")
          ? false
          : ((legend.click === "single" || layout.legend_itemclick === "toggleothers") ? "single" : true),
        borderColor: layout.show_border ? configuredColor(display.text_color, axisInk) : "transparent",
        borderWidth: layout.show_border ? 1 : 0,
        padding: layout.show_border ? 6 : 2
      } : {show: false},
      tooltip: {trigger: isPie || isScatter || isHeatmap || isMap ? "item" : "axis", confine: true,
        backgroundColor: tooltipBackground, borderColor: autoValueColor === "#111827" ? "#cbd5e1" : "#475569",
        valueFormatter: tooltipValueFormatter,
        formatter: function (params) {
          var list = Array.isArray(params) ? params : (params ? [params] : []);
          if (!list.length) return "";
          var first = list[0] || {};
          if (isHeatmap) {
            var hv = Array.isArray(first.value) ? first.value : [];
            var xCats = (model.data && (model.data.x_categories || model.data.categories)) || display.heatmap_columns || [];
            var yCats = (model.data && model.data.y_categories) || display.heatmap_rows || [];
            var xVal = (hv.length >= 1 && xCats[hv[0]] != null) ? xCats[hv[0]] : (first.name || hv[0]);
            var yVal = (hv.length >= 2 && yCats[hv[1]] != null) ? yCats[hv[1]] : hv[1];
            var zVal = hv.length >= 3 ? hv[2] : first.value;
            var xLbl = resolveTooltipLabel("__x__", display.x_title || "X");
            var yLbl = resolveTooltipLabel("__y__", display.y_title || "Y");
            var vLbl = resolveTooltipLabel("__value__", display.value_title || "Value", 0);
            var hLines = [];
            if (xVal != null && String(xVal) !== "") hLines.push(escapeHtml(xLbl) + ": <strong>" + escapeHtml(xVal) + "</strong>");
            if (yVal != null && String(yVal) !== "") hLines.push(escapeHtml(yLbl) + ": <strong>" + escapeHtml(yVal) + "</strong>");
            hLines.push(escapeHtml(vLbl) + ": <strong>" + escapeHtml(tooltipValueFormatter(zVal)) + "</strong>");
            return hLines.join("<br/>");
          }
          if (isScatter) {
            var sv = Array.isArray(first.value) ? first.value : [];
            var sLines = [];
            var sName = resolveTooltipLabel(first.seriesName || "", first.seriesName || "", typeof first.seriesIndex === "number" ? first.seriesIndex : 0);
            if (sName) sLines.push((first.marker || "") + "<strong>" + escapeHtml(sName) + "</strong>");
            if (sv.length >= 2) {
              var sxLbl = resolveTooltipLabel("__x__", display.x_title || "X");
              var syLbl = resolveTooltipLabel("__y__", display.y_title || "Y");
              sLines.push(escapeHtml(sxLbl) + ": <strong>" + escapeHtml(tooltipValueFormatter(sv[0])) + "</strong>");
              sLines.push(escapeHtml(syLbl) + ": <strong>" + escapeHtml(tooltipValueFormatter(sv[1])) + "</strong>");
              if (sv.length >= 3 && sv[2] != null && sv[2] !== "") {
                var szLbl = resolveTooltipLabel("__size__", display.size_title || "Size");
                sLines.push(escapeHtml(szLbl) + ": <strong>" + escapeHtml(tooltipValueFormatter(sv[2])) + "</strong>");
              }
            }
            return sLines.join("<br/>");
          }
          var lines = [];
          var hdrPrefix = customHeaderPrefix();
          if (!isPie && !isMap) {
            var header = first.axisValueLabel != null ? first.axisValueLabel : (first.name || "");
            if (String(header).trim() !== "") {
              lines.push("<strong>" + escapeHtml(hdrPrefix + header) + "</strong>");
            }
          } else if (first.name != null && String(first.name).trim() !== "") {
            lines.push("<strong>" + escapeHtml(hdrPrefix + first.name) + "</strong>");
          }
          for (var i = 0; i < list.length; i++) {
            var item = list[i] || {};
            var sIdx = typeof item.seriesIndex === "number" ? item.seriesIndex : i;
            var rawKey = isPie ? (item.seriesName || "__value__") : (item.seriesName || item.name || "");
            var label = resolveTooltipLabel(rawKey, rawKey || "Value", sIdx);
            if (isPie && customTooltipMap.__value__ && String(customTooltipMap.__value__).trim()
                && !customTooltipMap[rawKey] && !customTooltipMap[stripTablePrefix(rawKey)]) {
              label = String(customTooltipMap.__value__).trim();
            }
            var rawVal = Array.isArray(item.value) ? item.value[item.value.length - 1] : item.value;
            if (!isPie && !isMap) {
              if (rawVal === null || rawVal === undefined || rawVal === "") continue;
              if (typeof rawVal === "number" && !isFinite(rawVal)) continue;
            }
            var formatted = tooltipValueFormatter(rawVal);
            var marker = item.marker || "";
            lines.push(marker + escapeHtml(label) + (formatted !== "" ? ": <strong>" + escapeHtml(formatted) + "</strong>" : ""));
          }
          return lines.join("<br/>");
        },
        textStyle: fontStyle(typography, "body", typography.tooltip_size || 12, tooltipColor)},
      aria: {enabled: true},
      series: []
    };
    if (hasLegend && legendTitle) {
      // The title always sits directly ABOVE the legend category list, for
      // horizontal and vertical legends alike (left / right / top / bottom).
      var sideTop = (titleText && !topTitle) ? 4 : 8;
      var legendTitleTop = sideLegend ? (atTop ? titleBand + 3 : sideTop)
        : (atTop ? titleBand + 3
          : atBottom ? height - legendBand - legendTitleBand - 2
          : sideTop);
      // style.x/style.y + textAlign are the only reliable graphic-text
      // anchors (see the colour-bar title fix) -- style.align is ignored.
      var titleX, titleAlign;
      if (atCenter) { titleX = width / 2; titleAlign = "center"; }
      else if (atEnd || atRight) { titleX = width - 8; titleAlign = "right"; }
      else { titleX = 8; titleAlign = "start"; }
      pushGraphic(option, {type: "text", id: "lytrize-legend-title",
        silent: true, style: {text: legendTitle,
          x: titleX,
          y: legendTitleTop + Math.max(10, legendTitleBand / 2),
          textAlign: titleAlign,
          textVerticalAlign: "middle",
          fill: legendTitleColor,
          font: (String(typography.font_style || "Normal").toLowerCase().indexOf("italic") >= 0 ? "italic " : "") +
            (String(typography.font_style || "Normal").toLowerCase().indexOf("bold") >= 0 ? "700 " : "400 ") +
            Number(typography.legend_title_size || legend.title_font_size || legend.font_size || 11) + "px \"" +
            String(typography.family || "Inter") + "\""}});
      if (sideLegend) {
        // Start the category list below its title instead of underneath it.
        option.legend.top = legendTitleTop + legendTitleBand;
        option.legend.bottom = 4;
        option.legend.height = Math.max(36, height - option.legend.top - 10);
      }
    }
    if (option.legend && option.legend.show !== false) {
      var explicitLegendMap = (layout.legend_labels && typeof layout.legend_labels === "object")
        ? layout.legend_labels : null;
      var hasCustomLegend = !!(
        (explicitLegendMap && Object.keys(explicitLegendMap).length)
        || Object.keys(customTooltipMap).length
        || customLegacyParts.length
      );
      if (hasCustomLegend) {
        option.legend.formatter = function (name) {
          var key = String(name == null ? "" : name);
          if (explicitLegendMap) {
            var direct = explicitLegendMap[key] || explicitLegendMap[stripTablePrefix(key)];
            if (direct && String(direct).trim()) return String(direct).trim();
          }
          return resolveTooltipLabel(key, key);
        };
      }
    }
    var series = (model.data && model.data.series) || [];

    if ((isSunburst || isSankey || isCalendar || isWaterfall || isFunnel || model.chart_type === "line_area") &&
        display.adv_notice && width >= 360 && height >= 180) {
      pushGraphic(option, {type: "text", id: "lytrize-adv-notice", silent: true,
        style: {text: String(display.adv_notice).slice(0, 88),
          x: width - 10, y: 14, textAlign: "right", textVerticalAlign: "middle",
          fill: axisInk, opacity: 0.72,
          font: "400 10px \"" + String(typography.family || "Inter") + "\""}});
    }

    if (isSunburst) {
      var treeRaw = model.data && model.data.tree || [];
      var sbPal = Array.isArray(color) && color.length ? color : null;
      var tree = !sbPal ? treeRaw : treeRaw.map(function (rootNode) {
        if (!rootNode || !Array.isArray(rootNode.children)) return rootNode;
        var outRoot = Object.assign({}, rootNode);
        outRoot.children = rootNode.children.map(function (child, ci) {
          return Object.assign({}, child, {itemStyle: Object.assign({}, child.itemStyle || {}, {color: (child.itemStyle && child.itemStyle.color) || sbPal[ci % sbPal.length]})});
        });
        return outRoot;
      });
      var rootTotal = Number((tree[0] && tree[0].value) || 0);
      var sunburstAvailable = Math.max(80, Math.min(width, height - (topTitle ? titleBand : 8)));
      var sunburstRadius = Math.max(32, Math.min(92, 88 * sunburstAvailable / Math.max(1, Math.min(width, height))));
      var sunburstCenterY = Math.min(58, 50 + (topTitle && titleText ? titleBand * 34 / Math.max(1, height) : 0));
      var sbSortMode = String(display.sunburst_sort || "desc").toLowerCase();
      var sbSort = sbSortMode === "asc" ? "asc" : (sbSortMode === "source" || sbSortMode === "none" ? null : "desc");
      option.legend = {show: false};
      option.tooltip.trigger = "item";
      option.tooltip.formatter = function (params) {
        var path = (params && params.treePathInfo) || [];
        var crumb = path.slice(1).map(function (n) { return escHtml(n.name); }).join(" &rsaquo; ");
        if (!crumb) crumb = escHtml(params && params.name || "All");
        var val = cleanNumber(params && params.value);
        var valTxt = val !== null ? escHtml(tooltipValueFormatter(val)) : "0";
        var parentNode = path.length >= 2 ? path[path.length - 2] : null;
        var parentVal = parentNode ? cleanNumber(parentNode.value) : rootTotal;
        var sbValLbl = resolveTooltipLabel("__value__", display.value_title || "Value", 0);
        var parts = ["<b>" + escHtml(customHeaderPrefix()) + crumb + "</b>", escHtml(sbValLbl) + ": " + valTxt];
        if (val !== null && parentVal > 0 && path.length > 1) {
          parts.push("Share of parent: " + (val * 100 / parentVal).toFixed(1) + "%");
        }
        if (val !== null && rootTotal > 0) {
          parts.push("Share of total: " + (val * 100 / rootTotal).toFixed(1) + "%");
        }
        return parts.join("<br/>");
      };
      option.series = [{type: "sunburst", data: tree,
        center: ["50%", sunburstCenterY + "%"],
        radius: [Number(display.sunburst_inner_radius || 0) + "%", sunburstRadius + "%"],
        sort: sbSort,
        nodeClick: display.sunburst_node_click || "rootToNode",
        emphasis: {focus: "ancestor"},
        label: Object.assign(fontStyle(typography, "body",
          Number(typography.value_label_size || typography.axis_tick_size || 11), valueLabelColor),
          {rotate: display.sunburst_label_rotate || "radial", minAngle: 4}),
        levels: [{}, {itemStyle: {borderWidth: 2, borderColor: (option.backgroundColor && option.backgroundColor !== "transparent") ? option.backgroundColor : (autoValueColor === "#111827" ? "#ffffff" : "#1e293b")},
          label: {rotate: display.sunburst_label_rotate || "tangential"}}, {itemStyle: {borderWidth: 1,
          borderColor: (option.backgroundColor && option.backgroundColor !== "transparent") ? option.backgroundColor : (autoValueColor === "#111827" ? "#ffffff" : "#1e293b")}}]}];
    } else if (isSankey) {
      var flow = model.data && model.data.sankey || {};
      var totalFlow = Number(flow.total_flow || 0);
      var skOrient = display.sankey_orient || "horizontal";
      option.legend = {show: false};
      option.tooltip.trigger = "item";
      option.tooltip.formatter = function (params) {
        if (!params) return "";
        var val = cleanNumber(params.value);
        var valTxt = val !== null ? escHtml(tooltipValueFormatter(val)) : "0";
        var pctTxt = (val !== null && totalFlow > 0) ? (" (" + (val * 100 / totalFlow).toFixed(1) + "% of visible flow)") : "";
        var skValLbl = resolveTooltipLabel("__value__", display.value_title || (params.dataType === "edge" ? "Flow" : "Total"), 0);
        if (params.dataType === "edge" && params.data) {
          return "<b>" + escHtml(customHeaderPrefix() + params.data.source) + " &rarr; " + escHtml(params.data.target) + "</b><br/>" + escHtml(skValLbl) + ": " + valTxt + pctTxt;
        }
        return "<b>" + escHtml(customHeaderPrefix() + params.name) + "</b><br/>" + escHtml(skValLbl) + ": " + valTxt + pctTxt;
      };
      var skPal = Array.isArray(color) && color.length ? color : null;
      var skNodes = (flow.nodes || []).map(function (node, idx) {
        if (!skPal) return node;
        return Object.assign({}, node, {itemStyle: Object.assign({}, node.itemStyle || {}, {color: (node.itemStyle && node.itemStyle.color) || skPal[idx % skPal.length]})});
      });
      option.series = [{type: "sankey", data: skNodes, links: flow.links || [],
        orient: skOrient,
        nodeAlign: display.sankey_align || "justify",
        nodeWidth: Math.max(8, Number(display.sankey_node_width || 18)),
        nodeGap: Math.max(4, Number(display.sankey_node_gap || 10)),
        layoutIterations: Math.max(0, Math.min(64, Number(display.sankey_iterations || 32))),
        draggable: display.sankey_draggable !== false,
        label: Object.assign(fontStyle(typography, "body",
          Number(typography.value_label_size || typography.axis_tick_size || 11), valueLabelColor), {position: skOrient === "vertical" ? "top" : "right"}),
        lineStyle: {color: display.sankey_link_color || "gradient", curveness: 0.5, opacity: (function () { var raw = Number(display.sankey_link_opacity); if (!isFinite(raw) || raw <= 0) return 0.48; return raw > 1 ? Math.min(1, raw / 100) : Math.min(1, raw); })()},
        emphasis: {focus: "adjacency"}}];
    } else if (isCalendar) {
      var calendar = model.data && model.data.calendar || {};
      var values = calendar.values || [];
      var dates = values.map(function (point) { return cleanNumber(point[1]); })
        .filter(function (value) { return value !== null; });
      var dateMin = cleanNumber(display.heatmap_color_min);
      var dateMax = cleanNumber(display.heatmap_color_max);
      if (dateMin === null || dateMax === null || dateMax <= dateMin) {
        dateMin = dates.length ? Math.min.apply(null, dates) : 0;
        dateMax = dates.length ? Math.max.apply(null, dates) : 1;
        if (dateMax <= dateMin) dateMax = dateMin + 1;
      }
      var showBar = display.show_colorbar !== false;
      var firstDay = display.calendar_first_day === 0 ? 0 : 1;
      option.legend = {show: false};
      option.tooltip.trigger = "item";
      option.tooltip.formatter = function (params) {
        var pair = params && params.value;
        if (!Array.isArray(pair)) return "";
        return "<b>" + escHtml(customHeaderPrefix() + pair[0]) + "</b><br/>" + escHtml(resolveTooltipLabel("__value__", display.value_title || "Value", 0)) + ": " + escHtml(tooltipValueFormatter(pair[1]));
      };
      var calLabelSize = Number(typography.value_label_size || typography.axis_tick_size || 11);
      var calLabelColor = configuredColor(typography.value_label_color, axisInk);
      var calHdrLbl = (customTooltipMap.__header__ && String(customTooltipMap.__header__).trim())
        ? String(customTooltipMap.__header__).trim() : "";
      var calValLbl = resolveTooltipLabel("__value__", display.value_title || "", 0);
      option.calendar = {top: (topTitle ? titleBand : 12) + 8,
        left: 48, right: 24, bottom: showBar ? 38 : 20, range: calendar.range || [],
        cellSize: display.calendar_cell_size || ["auto", 18],
        orient: display.calendar_orient || "horizontal",
        yearLabel: Object.assign(fontStyle(typography, "body", Math.max(calLabelSize + 3, 14), calLabelColor),
          {show: display.calendar_year_label !== false},
          calHdrLbl ? {formatter: function () { return calHdrLbl; }} : {}),
        monthLabel: fontStyle(typography, "body", calLabelSize, calLabelColor),
        dayLabel: Object.assign(fontStyle(typography, "body", Math.max(8, calLabelSize - 1), calLabelColor),
          {firstDay: firstDay})};
      var calBarTop = String(display.colorbar_position || "bottom").toLowerCase().indexOf("top") >= 0;
      option.visualMap = {min: dateMin, max: dateMax, calculable: false,
        orient: "horizontal", left: "center", top: calBarTop ? (topTitle ? titleBand : 6) : undefined, bottom: calBarTop ? undefined : 4,
        text: [formatLyValue(dateMax, axisNumberFormat) + (calValLbl ? " " + calValLbl : ""), formatLyValue(dateMin, axisNumberFormat)],
        inRange: {color: display.heatmap_colors || ["#e2e8f0", "#2563eb"]},
        show: showBar,
        textStyle: fontStyle(typography, "body", calLabelSize, valueLabelColor)};
      option.series = [{type: "heatmap", coordinateSystem: "calendar",
        data: values.map(function (point) { return [point[0], cleanNumber(point[1])]; })
          .filter(function (point) { return point[1] !== null; })}];
    } else if (isWaterfall) {
      var wfStepsRaw = Array.isArray(model.data && model.data.waterfall_steps) && model.data.waterfall_steps.length
        ? model.data.waterfall_steps : null;
      var wfSteps = null;
      if (wfStepsRaw) {
        var desiredStart = Number(display.waterfall_start || 0);
        var firstNonTotal = wfStepsRaw.find(function (s) { return s && !s.is_total; });
        var bakedStart = firstNonTotal ? Number(firstNonTotal.start || 0) : 0;
        if (Number.isFinite(desiredStart) && Math.abs(desiredStart - bakedStart) > 1e-9) {
          var runningLive = desiredStart;
          wfSteps = wfStepsRaw.map(function (st) {
            if (!st) return st;
            var v = Number(st.value || 0);
            if (st.is_total) {
              var totEnd = st.step_type === "total" && st.is_computed_total ? runningLive : (Number(st.end || v) + (desiredStart - bakedStart));
              runningLive = totEnd;
              return Object.assign({}, st, {start: 0, end: totEnd, value: totEnd});
            }
            var s0 = runningLive;
            runningLive = runningLive + v;
            return Object.assign({}, st, {start: s0, end: runningLive});
          });
        } else {
          wfSteps = wfStepsRaw;
        }
      }
      if (!wfSteps) {
        var runningFb = Number(display.waterfall_start || 0);
        wfSteps = (series[0] && series[0].values || []).map(function (pair) {
          var nm = String(pair[0]), v = cleanNumber(pair[1]);
          if (v === null) return null;
          var isT = (model.data && model.data.waterfall_totals || []).indexOf(nm) >= 0;
          var st = isT ? "total" : (v >= 0 ? "increase" : "decrease");
          var s0 = isT ? 0 : runningFb;
          runningFb = isT ? v : runningFb + v;
          return {name: nm, value: v, step_type: st, start: s0, end: runningFb, is_total: isT, contributors: []};
        }).filter(function (item) { return item !== null; });
      }
      var wfNames = [], baseArr = [], riseArr = [], fallArr = [], totArr = [], negTailRise = [], negTailFall = [];
      var wfShowLabels = display.waterfall_labels !== false;
      var wfConnPairs = [];
      wfSteps.forEach(function (st, index) {
        wfNames.push(String(st.name));
        var lo = Math.min(Number(st.start || 0), Number(st.end || 0));
        var hi = Math.max(Number(st.start || 0), Number(st.end || 0));
        var span = hi - lo;
        var mkItem = function (barVal, meta) {
          return {value: barVal, wfStep: meta};
        };
        if (st.is_total) {
          baseArr.push(0);
          riseArr.push(null);
          fallArr.push(null);
          negTailRise.push(null);
          negTailFall.push(null);
          totArr.push(mkItem(Number(st.end || 0), st));
        } else if (lo >= 0) {
          baseArr.push(lo);
          totArr.push(null);
          negTailRise.push(null);
          negTailFall.push(null);
          if (st.value >= 0) { riseArr.push(mkItem(span, st)); fallArr.push(null); }
          else { fallArr.push(mkItem(span, st)); riseArr.push(null); }
        } else if (hi <= 0) {
          baseArr.push(hi);
          totArr.push(null);
          negTailRise.push(null);
          negTailFall.push(null);
          if (st.value >= 0) { riseArr.push(mkItem(-span, st)); fallArr.push(null); }
          else { fallArr.push(mkItem(-span, st)); riseArr.push(null); }
        } else {
          // Bridge crosses zero: draw [0, hi] positive and [lo, 0] negative seamlessly
          baseArr.push(0);
          totArr.push(null);
          if (st.value >= 0) {
            riseArr.push(mkItem(hi, st)); fallArr.push(null);
            negTailRise.push(mkItem(lo, st)); negTailFall.push(null);
          } else {
            fallArr.push(mkItem(lo, st)); riseArr.push(null);
            negTailFall.push(mkItem(hi, st)); negTailRise.push(null);
          }
        }
        if (index + 1 < wfSteps.length) {
          wfConnPairs.push([index, Number(st.end || 0), index + 1]);
        }
      });
      var wfLblFmt = function (params) {
        var meta = params && params.data && params.data.wfStep;
        if (!meta) return "";
        if (Number(meta.value) === 0) return "";
        var prefix = (!meta.is_total && meta.value > 0) ? "+" : "";
        return prefix + formatLyValue(meta.value, labelNumberFormat);
      };
      option.legend = Object.assign({}, option.legend, {
        show: display.show_legend !== false && (!display.legend || display.legend.show !== false),
        data: ["Increase", "Decrease", "Total"]
      });
      option.tooltip.trigger = "axis";
      option.tooltip.axisPointer = {type: "shadow"};
      option.tooltip.formatter = function (paramsList) {
        var list = Array.isArray(paramsList) ? paramsList : [paramsList];
        var hit = null;
        for (var k = 0; k < list.length; k++) {
          if (list[k] && list[k].data && list[k].data.wfStep) { hit = list[k].data.wfStep; break; }
        }
        if (!hit) return "";
        var badge = String(hit.step_type || "delta").toUpperCase();
        var deltaTxt = (!hit.is_total && hit.value > 0 ? "+" : "") + formatLyValue(hit.value, tooltipNumberFormat);
        var wfValLbl = resolveTooltipLabel("__value__", hit.is_total ? "Balance" : "Change", 0);
        var lines = [
          "<b>" + escHtml(customHeaderPrefix() + hit.name) + "</b> <span style='opacity:0.75'>[" + escHtml(badge) + "]</span>",
          escHtml(wfValLbl) + ": " + escHtml(deltaTxt),
          "Running total: " + escHtml(formatLyValue(hit.end, tooltipNumberFormat))
        ];
        if (!hit.is_total) {
          lines.push("Bridge: " + escHtml(formatLyValue(hit.start, tooltipNumberFormat)) + " &rarr; " + escHtml(formatLyValue(hit.end, tooltipNumberFormat)));
        }
        if (Array.isArray(hit.contributors) && hit.contributors.length) {
          lines.push("<span style='opacity:0.75'>Top drivers:</span>");
          hit.contributors.slice(0, 4).forEach(function (c) {
            var sign = c.value > 0 ? "+" : "";
            lines.push("&nbsp;&nbsp;" + escHtml(c.name) + ": " + escHtml(sign + formatLyValue(c.value, tooltipNumberFormat)));
          });
        }
        return lines.join("<br/>");
      };
      option.grid = {left: 58, right: 22, top: titleBand + 8,
        bottom: Math.max(legendBand, 28) + (!topTitle ? titleBand : 8) + (display.x_title ? 16 : 0), containLabel: true};
      if (sideLegendGutter) {
        if (atLeft) option.grid.left += sideLegendGutter; else option.grid.right += sideLegendGutter;
      }
      option.xAxis = {type: "category", data: wfNames,
        name: display.x_title || "", nameLocation: "middle", nameGap: 26,
        nameTextStyle: fontStyle(typography, "body", typography.axis_title_size, axisTitleInk),
        axisLabel: Object.assign(fontStyle(typography, "body", typography.axis_tick_size || 11, axisInk), {hideOverlap: true})};
      option.yAxis = {type: "value",
        name: display.y_title || "",
        nameTextStyle: fontStyle(typography, "body", typography.axis_title_size, axisTitleInk),
        axisLabel: Object.assign(fontStyle(typography, "body", typography.axis_tick_size || 11, axisInk),
          {formatter: function (v) { return formatLyValue(v, axisNumberFormat); }}),
        splitLine: {show: display.show_grid !== false, lineStyle: {opacity: 0.18, color: axisInk}}};
      var wfBarLbl = Object.assign(
        fontStyle(typography, "body", Number(typography.value_label_size || typography.axis_tick_size || 11), valueLabelColor),
        {show: wfShowLabels, position: "top", formatter: wfLblFmt}
      );
      var wfSeriesList = [
        {id: "wf-base", name: "Base", type: "bar", stack: "waterfall", silent: true, tooltip: {show: false},
          universalTransition: animEnabled, itemStyle: {color: "transparent", borderColor: "transparent"},
          emphasis: {disabled: true}, data: baseArr},
        {id: "wf-increase", name: "Increase", type: "bar", stack: "waterfall", universalTransition: animEnabled,
          itemStyle: {color: display.increase_color || "#10b981"}, label: wfBarLbl, data: riseArr},
        {id: "wf-decrease", name: "Decrease", type: "bar", stack: "waterfall", universalTransition: animEnabled,
          itemStyle: {color: display.decrease_color || "#ef4444"}, label: wfBarLbl, data: fallArr},
        {id: "wf-total", name: "Total", type: "bar", stack: "waterfall", universalTransition: animEnabled,
          itemStyle: {color: display.total_color || "#6366f1"}, label: wfBarLbl, data: totArr}
      ];
      if (negTailRise.some(function (x) { return x !== null; })) {
        wfSeriesList.push({id: "wf-inc-neg", name: "Increase", type: "bar", stack: "waterfall",
          universalTransition: animEnabled, itemStyle: {color: display.increase_color || "#10b981"}, data: negTailRise});
      }
      if (negTailFall.some(function (x) { return x !== null; })) {
        wfSeriesList.push({id: "wf-dec-neg", name: "Decrease", type: "bar", stack: "waterfall",
          universalTransition: animEnabled, itemStyle: {color: display.decrease_color || "#ef4444"}, data: negTailFall});
      }
      if (display.waterfall_connectors !== false && wfConnPairs.length) {
        wfSeriesList.push({
          id: "wf-connectors", name: "__connectors", type: "custom", silent: true, z: 3, tooltip: {show: false},
          renderItem: function (params, api) {
            var p1 = api.coord([api.value(0), api.value(1)]);
            var p2 = api.coord([api.value(2), api.value(1)]);
            var halfW = Math.min(24, api.size([1, 0])[0] * 0.28);
            return {type: "line", shape: {x1: p1[0] + halfW, y1: p1[1], x2: p2[0] - halfW, y2: p2[1]},
              style: {stroke: axisInk, lineWidth: 1, lineDash: [3, 3], opacity: 0.55}};
          },
          data: wfConnPairs
        });
      }
      option.series = wfSeriesList;
    } else if (isFunnel) {
      var fnStages = Array.isArray(model.data && model.data.funnel_stages) && model.data.funnel_stages.length
        ? model.data.funnel_stages
        : (series[0] && series[0].values || []).map(function (pair) {
            return {name: String(pair[0]), value: cleanNumber(pair[1])};
          }).filter(function (point) { return point.value !== null; });
      var fnFirstVal = fnStages.length ? cleanNumber(fnStages[0].value) : null;
      var fnPal = Array.isArray(color) && color.length ? color : null;
      var funnelData = fnStages.map(function (st, idx) {
        var v = cleanNumber(st.value);
        var prev = idx > 0 ? cleanNumber(fnStages[idx - 1].value) : null;
        var stNorm = Object.assign({}, st, {
          overall_conversion: st.overall_conversion != null ? st.overall_conversion : (v !== null && fnFirstVal > 0 ? Math.round(v * 10000 / fnFirstVal) / 100 : null),
          stage_conversion: st.stage_conversion != null ? st.stage_conversion : (v !== null && prev > 0 ? Math.round(v * 10000 / prev) / 100 : (idx === 0 && v > 0 ? 100 : null)),
          drop_off_count: st.drop_off_count != null ? st.drop_off_count : (prev !== null && v !== null ? (prev - v) : 0),
          drop_off_rate: st.drop_off_rate != null ? st.drop_off_rate : (prev > 0 && v !== null ? Math.round((prev - v) * 10000 / prev) / 100 : null)
        });
        var item = {name: String(st.name), value: v, funnelStage: stNorm};
        if (fnPal) item.itemStyle = {color: st.itemColor || fnPal[idx % fnPal.length]};
        return item;
      }).filter(function (p) { return p.value !== null; });
      var fnLblMode = String(display.funnel_label_mode || "val_pct_first");
      option.legend = {show: false};
      option.tooltip.trigger = "item";
      option.tooltip.formatter = function (params) {
        var st = params && params.data && params.data.funnelStage;
        if (!st) return "";
        var lines = [
          "<b>" + escHtml(customHeaderPrefix() + st.name) + "</b>",
          escHtml(resolveTooltipLabel("__value__", display.value_title || "Value", 0)) + ": " + escHtml(tooltipValueFormatter(st.value))
        ];
        if (st.overall_conversion != null) lines.push("Overall conversion: " + Number(st.overall_conversion).toFixed(1) + "%");
        if (st.stage_conversion != null) lines.push("Step conversion: " + Number(st.stage_conversion).toFixed(1) + "%");
        if (st.drop_off_rate != null) {
          lines.push("Drop-off: " + escHtml(tooltipValueFormatter(st.drop_off_count || 0)) + " (" + Number(st.drop_off_rate).toFixed(1) + "%)");
        }
        if (st.segments && typeof st.segments === "object") {
          var segKeys = Object.keys(st.segments).slice(0, 4);
          if (segKeys.length) {
            lines.push("<span style='opacity:0.75'>Segments:</span>");
            segKeys.forEach(function (sk) {
              lines.push("&nbsp;&nbsp;" + escHtml(sk) + ": " + escHtml(tooltipValueFormatter(st.segments[sk])));
            });
          }
        }
        return lines.join("<br/>");
      };
      option.series = [{id: "funnel-0", type: "funnel", universalTransition: animEnabled, data: funnelData,
        sort: display.funnel_sort || "none", orient: display.funnel_orient || "vertical",
        left: "8%", top: titleBand + 8, bottom: 12, width: "84%",
        minSize: String(display.funnel_min_size || 0) + "%",
        maxSize: String(display.funnel_max_size || 100) + "%",
        gap: Math.max(0, Number(display.funnel_gap || 2)),
        label: Object.assign(fontStyle(typography, "body", Number(typography.value_label_size || typography.axis_tick_size || 11), valueLabelColor),
          {show: labels.show !== false, position: display.funnel_label_position || "inside",
           formatter: function (params) {
             var st = params && params.data && params.data.funnelStage;
             if (!st) return String(params.name || "");
             if (Number(st.value) === 0) return "";
             var vTxt = formatLyValue(st.value, labelNumberFormat);
             if (fnLblMode === "value") return st.name + ": " + vTxt;
             if (fnLblMode === "pct_first") return st.name + ": " + (st.overall_conversion != null ? Number(st.overall_conversion).toFixed(1) + "%" : vTxt);
             if (fnLblMode === "pct_prev") return st.name + ": " + (st.stage_conversion != null ? Number(st.stage_conversion).toFixed(1) + "%" : vTxt);
             if (fnLblMode === "dropoff") return st.name + ": " + (st.drop_off_rate != null ? "-" + Number(st.drop_off_rate).toFixed(1) + "%" : vTxt);
             return st.name + ": " + vTxt + (st.overall_conversion != null ? " (" + Number(st.overall_conversion).toFixed(1) + "%)" : "");
           }}),
        labelLine: {show: display.funnel_label_position === "outside"},
        itemStyle: {borderColor: (display.funnel_border_color && String(display.funnel_border_color).toLowerCase() !== "auto") ? display.funnel_border_color : (autoValueColor === "#111827" ? "#ffffff" : "#1e293b"), borderWidth: Number(display.funnel_border_width || 1)},
        emphasis: {label: {fontWeight: "bold"}}}];
    } else if (isGauge) {
      var gMeta = (model.data && model.data.gauge) || {};
      var gSeries0 = series[0] || {};
      var gRawVal = gMeta.value != null ? cleanNumber(gMeta.value)
        : (gSeries0.values && gSeries0.values[0] ? cleanNumber(gSeries0.values[0][1]) : 0);
      var gVal = gRawVal !== null ? gRawVal : 0;
      var parseOptNum = function (v) {
        if (v === null || v === undefined) return null;
        var s = String(v).trim();
        if (!s || s.toLowerCase() === "auto" || s.toLowerCase() === "none") return null;
        var n = Number(s);
        return isFinite(n) ? n : null;
      };
      var gMinDisp = parseOptNum(display.gauge_min);
      var gMaxDisp = parseOptNum(display.gauge_max);
      var gTgtDisp = parseOptNum(display.gauge_target);
      var gMin = gMinDisp !== null ? gMinDisp : (cleanNumber(gMeta.min) !== null ? cleanNumber(gMeta.min) : 0);
      var gMax = gMaxDisp !== null ? gMaxDisp : (cleanNumber(gMeta.max) !== null ? cleanNumber(gMeta.max) : 100);
      if (gMax <= gMin) gMax = gMin + 100;
      var gTarget = gTgtDisp !== null ? gTgtDisp : cleanNumber(gMeta.target);
      var gMetricName = String(gMeta.metric_name || gSeries0.name || display.value_title || "Value");
      var gStyle = String(display.gauge_style || "progress").toLowerCase();
      var gArcDeg = String(display.gauge_arc || "220");
      var gAngles = {
        "180": [180, 0],
        "220": [200, -20],
        "270": [225, -45],
        "300": [240, -60]
      }[gArcDeg] || [200, -20];
      var gStartAngle = gAngles[0], gEndAngle = gAngles[1];
      var gShowPtr = display.gauge_show_pointer !== false;
      var gShowProg = display.gauge_show_progress !== false;
      var gShowTicks = display.gauge_show_ticks !== false;
      var gPal0 = (Array.isArray(color) && color.length) ? color[0] : "#6366f1";
      var gPal1 = (Array.isArray(color) && color.length > 1) ? color[1] : "#06b6d4";
      var gPal2 = (Array.isArray(color) && color.length > 2) ? color[2] : (gPal1 || "#f97316");
      var gValColorRaw = String(display.gauge_value_color || "").trim();
      var gTgtColorRaw = String(display.gauge_target_color || "").trim();
      var gAccent = (gValColorRaw && gValColorRaw.toLowerCase() !== "auto") ? gValColorRaw : gPal0;
      var gTargetColor = (gTgtColorRaw && gTgtColorRaw.toLowerCase() !== "auto") ? gTgtColorRaw : gPal2;
      var isDarkTheme = String(display.theme_mode || "").toLowerCase() === "dark";
      var gTrackColor = isDarkTheme ? "rgba(148,163,184,0.22)" : "rgba(15,23,42,0.10)";
      var gZoneColors = gStyle === "zones"
        ? [[0.5, "#ef4444"], [0.8, "#f59e0b"], [1, "#10b981"]]
        : (gStyle === "speedometer"
          ? [[0.3, gAccent], [0.7, gPal1], [1, gTargetColor]]
          : [[1, gTrackColor]]);
      // Compute pixel-exact bounding box below top title (or above bottom title)
      // so the gauge arc, outer ticks, and target needle never collide with the title
      // even when squeezed into a compact dashboard card.
      var gOuterExtra = (gTarget !== null ? 9 : 0) + (gShowTicks ? 7 : 0);
      var gTopPad = (titleText && topTitle ? (titleBand + 8) : 8) + gOuterExtra;
      var gBottomPad = (titleText && !topTitle ? (titleBand + 8) : 8) + (gShowTicks ? 4 : 0);
      var gAvailH = Math.max(52, height - gTopPad - gBottomPad);
      var gAvailW = Math.max(68, width - 16 - gOuterExtra * 2);
      var gBotFactor = gArcDeg === "180" ? 0.20 : (gArcDeg === "220" ? 0.54 : (gArcDeg === "270" ? 0.78 : 0.90));
      var gRadiusPx = Math.max(24, Math.floor(Math.min(gAvailW * 0.48, gAvailH / (1 + gBotFactor))));
      var gSpanH = gRadiusPx * (1 + gBotFactor);
      var gCenterYPx = Math.round(gTopPad + gRadiusPx + Math.max(0, (gAvailH - gSpanH) * 0.5));
      var minDim = Math.max(64, gRadiusPx * 2);
      var gCompact = minDim < 180;
      var gLineWidth = Math.max(7, Math.min(18, Math.round(gRadiusPx * 0.14)));
      var gCenterY = gCenterYPx;
      var gRadius = gRadiusPx;
      var gAutoDetailSize = Math.max(12, Math.min(34, Math.round(gRadiusPx * 0.28)));
      var gCfgValSize = Number(typography.value_label_size || 0);
      var gUseExplicitValSize = gCfgValSize > 0 && (Boolean(typography.value_label_size_explicit) || gCfgValSize !== 11);
      var gDetailSize = gUseExplicitValSize ? Math.max(8, Math.min(48, gCfgValSize)) : gAutoDetailSize;
      var gTitleSize = Math.max(10, Math.min(18, gUseExplicitValSize ? Math.round(gDetailSize * 0.5) : Math.round(gRadiusPx * 0.11)));
      var gSpan = Math.max(gMax - gMin, 1e-9);
      var gPctMax = ((gVal - gMin) / gSpan) * 100;
      var gPctTgt = (gTarget !== null && Math.abs(gTarget) > 1e-12) ? (gVal / gTarget) * 100 : null;
      var gDeltaTgt = gTarget !== null ? (gVal - gTarget) : null;

      option.legend = {show: false};
      option.tooltip.trigger = "item";
      option.tooltip.formatter = function () {
        var customHdr = (customTooltipMap.__header__ && String(customTooltipMap.__header__).trim())
          ? String(customTooltipMap.__header__).trim() : gMetricName;
        var rawValMapped = customTooltipMap["__value__"] || customTooltipMap[gMetricName]
          || customTooltipMap[stripTablePrefix(gMetricName)] || customTooltipMap["__series_0__"];
        var valLbl = (rawValMapped && String(rawValMapped).trim())
          ? String(rawValMapped).trim()
          : resolveTooltipLabel(gMetricName, display.value_title || gMetricName || "Value", 0);
        var lines = [
          "<b>" + escHtml(customHdr) + "</b>",
          escHtml(valLbl) + ": " + escHtml(tooltipValueFormatter(gVal)),
          "Scale: " + escHtml(formatLyValue(gMin, labelNumberFormat)) + " &ndash; " + escHtml(formatLyValue(gMax, labelNumberFormat)) + " (" + gPctMax.toFixed(1) + "%)"
        ];
        if (gTarget !== null) {
          var tDefault = String(gMeta.target_label || "Target");
          var tLbl = resolveTooltipLabel("__target__", tDefault);
          lines.push(escHtml(tLbl) + ": " + escHtml(tooltipValueFormatter(gTarget)) +
            (gPctTgt !== null ? " (" + gPctTgt.toFixed(1) + "% achieved)" : ""));
          var sign = gDeltaTgt >= 0 ? "+" : "";
          lines.push("Delta vs " + escHtml(tLbl) + ": " + sign + escHtml(tooltipValueFormatter(gDeltaTgt)));
        }
        return lines.join("<br/>");
      };

      var gaugeSeries = [{
        id: "radial-gauge-0",
        type: "gauge",
        universalTransition: animEnabled,
        min: gMin,
        max: gMax,
        startAngle: gStartAngle,
        endAngle: gEndAngle,
        center: ["50%", gCenterY],
        radius: gRadius,
        splitNumber: gCompact ? 4 : 5,
        progress: {
          show: gShowProg && gStyle !== "zones",
          roundCap: true,
          width: gLineWidth,
          itemStyle: {color: gAccent}
        },
        pointer: {
          show: gShowPtr,
          icon: gStyle === "speedometer" ? "path://M2.9,0.7L2.9,0.7c1.4,0,2.6,1.2,2.6,2.6v115c0,1.4-1.2,2.6-2.6,2.6l0,0c-1.4,0-2.6-1.2-2.6-2.6V3.3C0.3,1.9,1.4,0.7,2.9,0.7z" : "triangle",
          length: gStyle === "speedometer" ? "64%" : "58%",
          width: gStyle === "speedometer" ? 5 : 8,
          offsetCenter: [0, gStyle === "speedometer" ? "-8%" : "-12%"],
          itemStyle: {color: gAccent}
        },
        anchor: {
          show: gShowPtr,
          showAbove: true,
          size: gCompact ? 10 : 14,
          itemStyle: {borderWidth: 3, borderColor: gAccent, color: isDarkTheme ? "#0f172a" : "#ffffff"}
        },
        axisLine: {
          roundCap: gStyle === "progress",
          lineStyle: {width: gLineWidth, color: gZoneColors}
        },
        axisTick: {
          show: gShowTicks && !gCompact,
          distance: -gLineWidth - 6,
          length: 5,
          lineStyle: {color: axisInk, width: 1, opacity: 0.45}
        },
        splitLine: {
          show: gShowTicks,
          distance: -gLineWidth - 8,
          length: gCompact ? 6 : 10,
          lineStyle: {color: axisInk, width: 1.5, opacity: 0.6}
        },
        axisLabel: Object.assign(
          fontStyle(typography, "body", Math.max(9, Number(typography.axis_tick_size || 10)), axisInk),
          {
            show: gShowTicks && !gCompact,
            distance: Math.round(gLineWidth + Math.max(20, Math.max(9, Number(typography.axis_tick_size || 10)) * 1.7)),
            formatter: function (v) { return formatLyValue(v, labelNumberFormat); }
          }
        ),
        title: Object.assign(
          fontStyle(typography, "body", gTitleSize, axisInk),
          {
            show: !gCompact,
            offsetCenter: [0, gArcDeg === "180" ? "16%" : "48%"]
          }
        ),
        detail: Object.assign(fontStyle(typography, "body", gDetailSize, valueLabelColor), {
          valueAnimation: animEnabled,
          fontWeight: 700,
          offsetCenter: [0, gArcDeg === "180" ? "-12%" : "28%"],
          formatter: function (v) { return formatLyValue(v, labelNumberFormat); }
        }),
        data: [{value: gVal, name: gMetricName}]
      }];

      if (gTarget !== null) {
        gaugeSeries.push({
          id: "radial-gauge-target",
          type: "gauge",
          silent: true,
          min: gMin,
          max: gMax,
          startAngle: gStartAngle,
          endAngle: gEndAngle,
          center: ["50%", gCenterY],
          radius: gRadius,
          axisLine: {show: false},
          axisTick: {show: false},
          splitLine: {show: false},
          axisLabel: {show: false},
          detail: {show: false},
          title: {show: false},
          pointer: {
            show: true,
            icon: "rect",
            length: Math.max(12, gLineWidth + 8),
            width: 3,
            offsetCenter: [0, -(100 - Math.round((gLineWidth / Math.max(gRadiusPx * 2, 1)) * 100)) + "%"],
            itemStyle: {color: gTargetColor, shadowBlur: 4, shadowColor: "rgba(0,0,0,0.25)"}
          },
          data: [{value: gTarget}]
        });
      }
      option.series = gaugeSeries;
    } else if (isMap) {
      var mapMeta = model.data.map || {};
      var mapDisplay = display;
      var mapSeries = series[0] || {values: []};
      var isChoropleth = mapMeta.mode === "choropleth" || mapMeta.mode === "geojson";
      var isFlowMap = mapMeta.mode === "flows";
      var isRouteMap = mapMeta.mode === "routes";
      var isHexMap = mapMeta.mode === "hexbin";
      var isDensityMap = mapMeta.mode === "density" || mapMeta.mode === "kde";
      var isChoroplethMode = isChoropleth;
      var mapValues = (mapSeries.values || []).map(function (item) {
        if (item && !Array.isArray(item)) return item;
        return {name: String(item[0]), value: cleanNumber(item[1]),
          displayName: item[2] || String(item[0]), details: item[3] || {}};
      }).filter(function (item) { return item.value !== null; });
      var mapCenter = Array.isArray(mapDisplay.map_center) ? mapDisplay.map_center : [0, 0];
      // ECharts sizes the projection's base fit to 0.92*min(W,H) (the wider
      // aspect side), so the renderer re-frames data/scope bounds against the
      // ACTUAL panel: Python reports the span (degrees) to cover; without
      // that knowledge any pre-baked zoom opens country views zoomed out.
      var mapZoom = effectiveFrameZoom(mapDisplay, width, height,
        Number(mapDisplay.map_zoom || 1));
      var mapProjectionFn = mapProjection(satellite ? "mercator" : mapDisplay.map_projection);
      // With a custom projection active, ECharts interprets `center` in
      // PROJECTED coordinates, not lon/lat degrees (aspectScale is also
      // ignored). Projecting here keeps the view centred on the requested
      // scope; passing degrees rendered a thin off-centre band.
      var projCenter = (mapProjectionFn && typeof mapProjectionFn.project === "function")
        ? mapProjectionFn.project(mapCenter) : mapCenter;
      option.tooltip = {trigger: "item", confine: true,
        backgroundColor: tooltipBackground,
        borderColor: autoValueColor === "#111827" ? "#cbd5e1" : "#475569",
        textStyle: fontStyle(typography, "body", typography.tooltip_size || 12, tooltipColor),
        formatter: function (params) {
        var data = params && params.data || {};
        var details = data.details || {};
        var parts = ["<strong>" + escapeHtml(customHeaderPrefix() + (data.displayName || params.name || "")) + "</strong>"];
        var metricValue = (Array.isArray(data.value) ? data.value[2] : data.value);
        var mTitle = resolveTooltipLabel(mapDisplay.map_value_title || "Value", mapDisplay.map_value_title || "Value", 0);
        if (metricValue != null && !isNaN(Number(metricValue))) {
          parts.push(escapeHtml(mTitle) + ": " + escapeHtml(formatLyValue(metricValue, tooltipNumberFormat)));
        } else if (metricValue != null) {
          parts.push(escapeHtml(mTitle) + ": " + escapeHtml(metricValue));
        }
        Object.keys(details).forEach(function (key) {
          if (details[key] == null) return;
          var dv = details[key];
          var dLbl = resolveTooltipLabel(key, key);
          parts.push(escapeHtml(dLbl) + ": " +
            escapeHtml(isFinite(Number(dv)) && String(dv).trim() !== "" ? formatLyValue(dv, tooltipNumberFormat) : dv));
        });
        return parts.join("<br>");
      }};
      var colorbarPosition = String(mapDisplay.colorbar_position || "right").toLowerCase();
      var colorbarOrientation = String(mapDisplay.colorbar_orientation || "auto").toLowerCase();
      var colorbarVertical = colorbarOrientation === "vertical" ||
        (colorbarOrientation === "auto" &&
          (colorbarPosition === "left" || colorbarPosition === "right"));
      var mapMin = mapDisplay.heatmap_min == null ? 0 : Number(mapDisplay.heatmap_min);
      var mapMax = mapDisplay.heatmap_max == null ? 1 : Number(mapDisplay.heatmap_max);
      // The RAMP is fitted to a robust domain; min/max stay the true extremes.
      // A single outlier city otherwise owns the top of the gradient and every
      // ordinary marker collapses onto the same low-end colour.
      var rampMin = mapDisplay.heatmap_color_min == null ? mapMin
        : Number(mapDisplay.heatmap_color_min);
      var rampMax = mapDisplay.heatmap_color_max == null ? mapMax
        : Number(mapDisplay.heatmap_color_max);
      if (!isFinite(rampMin) || !isFinite(rampMax) || rampMax <= rampMin) {
        rampMin = mapMin; rampMax = mapMax;
      }
      var paletteArr = mapDisplay.heatmap_colors || ["#eff6ff", "#1d4ed8"];
      var breaks = Array.isArray(mapDisplay.heatmap_breaks) ? mapDisplay.heatmap_breaks : [];
      var usePiecewise = breaks.length >= 3 && !isFlowMap && !isRouteMap && mapDisplay.map_numeric_color !== false;
      if (usePiecewise) {
        var pieces = [];
        for (var bi = 0; bi < breaks.length - 1; bi++) {
          var b0 = Number(breaks[bi]), b1 = Number(breaks[bi + 1]);
          if (!isFinite(b0) || !isFinite(b1)) continue;
          var tCol = (bi + 0.5) / Math.max(1, breaks.length - 1);
          var cIdx = Math.min(paletteArr.length - 1, Math.floor(tCol * paletteArr.length));
          var piece = {min: b0, max: b1, color: paletteArr[cIdx],
            label: formatLyValue(b0, axisNumberFormat) + " – " + formatLyValue(b1, axisNumberFormat)};
          if (bi === 0) piece.gte = b0;
          pieces.push(piece);
        }
        option.visualMap = {
          type: "piecewise", pieces: pieces.length ? pieces : undefined,
          orient: colorbarVertical ? "vertical" : "horizontal",
          left: colorbarVertical ? (colorbarPosition === "left" ? 8 : undefined) : "center",
          right: colorbarVertical && colorbarPosition === "right" ? 8 : undefined,
          top: colorbarVertical
            ? Math.max(44, titleBand + 6 + (Number(mapDisplay.colorbar_tick_size || 10) + 6))
            : (colorbarPosition === "top" ? Math.max(4, titleBand) : undefined),
          bottom: !colorbarVertical && colorbarPosition !== "top" ? 6 : undefined,
          textStyle: fontStyle(typography, "body", mapDisplay.colorbar_tick_size || 10,
            configuredColor(mapDisplay.colorbar_tick_color,
              isDarkMap ? "#f1f5f9" : configuredColor(mapDisplay.text_color, valueLabelColor))),
          borderColor: mapDisplay.colorbar_border ? "rgba(100,116,139,.55)" : "transparent",
          borderWidth: mapDisplay.colorbar_border ? 1 : 0,
          show: mapDisplay.show_colorbar !== false && pieces.length > 0,
        };
      } else {
        option.visualMap = {type: "continuous", min: rampMin,
          max: rampMax, calculable: false,
          orient: colorbarVertical ? "vertical" : "horizontal",
          left: colorbarVertical ? (colorbarPosition === "left" ? 8 : undefined) : "center",
          right: colorbarVertical && colorbarPosition === "right" ? 8 : undefined,
          top: colorbarVertical
            ? Math.max(44, titleBand + 6 + (Number(mapDisplay.colorbar_tick_size || 10) + 6))
            :
            (colorbarPosition === "top" ? Math.max(4, titleBand) : undefined),
          bottom: !colorbarVertical && colorbarPosition !== "top" ? 6 : undefined,
          itemWidth: colorbarVertical ? 12 : 10,
          itemHeight: colorbarVertical ? Math.max(70, height * 0.58) : Math.min(Math.max(160, Math.round(width * 0.36)), 340),
          padding: 0,
          // Top label says "and above" when outliers were folded into the top
          // colour, so the bar cannot be misread as the absolute maximum.
          text: [formatLyValue(rampMax, axisNumberFormat) +
                   (Number(mapDisplay.heatmap_outliers || 0) > 0 ? "+" : ""),
                 formatLyValue(rampMin, axisNumberFormat)],
          textStyle: fontStyle(typography, "body", mapDisplay.colorbar_tick_size || 10,
            configuredColor(mapDisplay.colorbar_tick_color,
              isDarkMap ? "#f1f5f9" : configuredColor(mapDisplay.text_color, valueLabelColor))),
          borderColor: mapDisplay.colorbar_border ? "rgba(100,116,139,.55)" : "transparent",
          borderWidth: mapDisplay.colorbar_border ? 1 : 0,
          show: mapDisplay.show_colorbar !== false,
          inRange: {color: paletteArr}};
      }
      option.visualMap.show = mapDisplay.show_colorbar !== false &&
        (isChoropleth || isDensityMap || isHexMap || isFlowMap || isRouteMap || mapDisplay.map_numeric_color === true ||
         rampMax > rampMin);
      // Keep the caption (it explains WHY) but drop the empty gradient. This
      // runs AFTER the gate above: the gate recomputes `show` from scratch, so
      // suppressing the bar first only to have the gate switch it back on left
      // a full gradient painted over data that has exactly one value.
      if (mapDisplay.map_colour_constant === true) {
        option.visualMap.show = false;
      }
      if (isChoropleth) {
        // Choropleths encode values via visualMap, never a single-series legend dot.
        option.legend = {show: false};
        // Keep the choropleth shapes transparent over satellite tiles. A
        // visualMap would otherwise paint opaque fills over the imagery.
        if (satellite) option.visualMap = undefined;
        var choroNameMap = Object.assign({}, mapMeta.name_map || {});
        if (typeof echarts !== "undefined" && typeof echarts.getMap === "function") {
          try {
            var regMap = echarts.getMap(mapMeta.id);
            if (regMap && regMap.geoJson && !regMap.__lyDisplayNameMap) {
              var gMap = {};
              var feats = Array.isArray(regMap.geoJson.features) ? regMap.geoJson.features : [];
              for (var fi = 0; fi < feats.length; fi++) {
                var fp = feats[fi] && feats[fi].properties;
                if (fp && fp.name) gMap[String(fp.name)] = String(fp.display_name || fp.name);
              }
              regMap.__lyDisplayNameMap = gMap;
            }
            if (regMap && regMap.__lyDisplayNameMap) {
              choroNameMap = Object.assign({}, regMap.__lyDisplayNameMap, choroNameMap);
            }
          } catch (e) { /* ignore map cache lookup */ }
        }
        var choroHoverFmt = function (p) {
          return (p && p.data && p.data.displayName) || (p && choroNameMap[p.name]) || (p && p.name) || "";
        };
        var choroLabelFmt = function (p) {
          if (!p || !p.data || p.data.value == null) return "";
          return p.data.displayName || choroNameMap[p.name] || p.name || "";
        };
        option.series = [{id: mapSeries.id || "choropleth", name: mapSeries.name || model.title,
          type: "map", map: mapMeta.id, nameProperty: "name", data: mapValues,
          showLegendSymbol: false,
          center: projCenter, zoom: mapZoom, roam: true, scaleLimit: {min: 0.5, max: 48},
          projection: mapProjectionFn,
          layoutCenter: ["48%", "54%"], layoutSize: "92%",
          labelLayout: {hideOverlap: true},
          itemStyle: {areaColor: satellite ? "rgba(0,0,0,0)" : (mapDisplay.map_land_color || "#1e293b"),
            borderColor: mapDisplay.map_borders ? (mapDisplay.map_border_color || (isDarkMap ? "rgba(148,163,184,0.68)" : "rgba(203,213,225,.68)")) : "transparent",
            /* A 0.55-0.65px stroke is drawn but does not SURVIVE: at world zoom
               on a ~900px map that is well under one device pixel per border,
               and antialiasing dissolves it into the land fill. "Borders" was
               ticked and the user saw no borders. 1.2px is the smallest width
               that reads as a line at this scale without turning the map into
               a wireframe. */
            borderWidth: mapDisplay.map_borders ? 1.2 : 0},
          emphasis: {
            label: {show: true, fontSize: 11, fontWeight: "600", formatter: choroHoverFmt,
              color: isDarkMap ? "#ffffff" : configuredColor(mapDisplay.text_color, "#0f172a")},
            itemStyle: {areaColor: satellite ? "rgba(129,140,248,0.32)" : "#818cf8"}
          },
          select: {disabled: true},
          label: {show: mapDisplay.map_show_labels === true, fontSize: 9,
            formatter: choroLabelFmt,
            color: configuredColor(mapDisplay.map_label_color, isDarkMap ? "#e2e8f0" : "rgba(71,85,105,0.85)"),
            textBorderColor: isDarkMap ? "rgba(15,23,42,0.85)" : "rgba(255,255,255,0.85)",
            textBorderWidth: 2}}];
      } else {
        option.geo = Object.assign({map: mapMeta.id, roam: true, center: projCenter, zoom: mapZoom,
          scaleLimit: {min: 0.5, max: 48}, projection: mapProjectionFn,
          layoutCenter: ["50%", "54%"], layoutSize: "92%",
          silent: !isChoroplethMode,
          select: {disabled: true},
          // A scatter map is about its POINTS. Drawing 250 ISO codes
          // ("USA", "SJM", "BMU") across the landmass was pure visual noise on
          // top of the markers the user actually asked for, and polygon hit-testing
          // caused severe pan/hover flicker on satellite/dark maps.
          label: {show: isChoroplethMode && mapDisplay.map_show_labels !== false,
            fontSize: 9, color: configuredColor(mapDisplay.map_label_color, isDarkMap ? "#e2e8f0" : "rgba(71,85,105,0.75)")},
          emphasis: isChoroplethMode
            ? {label: {show: true, fontSize: 10, color: isDarkMap ? "#ffffff" : configuredColor(mapDisplay.text_color, "#0f172a")},
               itemStyle: {areaColor: satellite ? "rgba(129,140,248,0.28)" : (mapDisplay.map_emphasis_color || "#cbd5e1")}}
            : {disabled: true},
          itemStyle: {areaColor: satellite ? "rgba(0,0,0,0)" : (mapDisplay.map_land_color || "#e8edf4"),
            borderColor: mapDisplay.map_borders ? (mapDisplay.map_border_color || (isDarkMap ? "rgba(148,163,184,0.62)" : "#9aa8ba")) : "transparent",
            borderWidth: mapDisplay.map_borders ? 1.2 : 0}},
          // Imagery sits at z 0; the boundary stroke must stay visible above
          // it, so the geo component (which paints fill/borders) is lifted
          // just above the tiles but below the data series (z 2).
          satellite ? {z: 1} : {});
        // A continuous visualMap bound to dimension 2 turns points whose
        // third value is null into fill="none" -- the whole scatter vanishes
        // even with show:false. Bind it only when the model really carries a
        // numeric colour dimension (or this is a density grid, whose cells
        // always carry a count); otherwise drop it and let itemStyle paint.
        if (isDensityMap || isHexMap || mapDisplay.map_numeric_color === true) {
          option.visualMap.dimension = 2;
          option.visualMap.seriesIndex = 0;
          // Belt and braces: an out-of-range colour so null cells paint gray
          // instead of disappearing.
          option.visualMap.outOfRange = {color: ["#64748b"]};
        } else {
          option.visualMap = undefined;
        }
        if (isFlowMap || isRouteMap) {
          if (mapDisplay.map_numeric_color !== true) {
            option.visualMap = undefined;
          }
          var lineColors = mapDisplay.heatmap_colors || ["#38bdf8", "#f43f5e"];
          var lineHiColor = lineColors[lineColors.length - 1] || "#6366f1";
          var lineLo = Number(mapDisplay.heatmap_min || 0), lineHi = Number(mapDisplay.heatmap_max || 1);
          var flowItems = (mapSeries.values || []).map(function (it) {
            var val = Number(it.value || 1);
            var t = lineHi > lineLo ? Math.max(0, Math.min(1, (val - lineLo) / (lineHi - lineLo))) : 0.5;
            return {
              name: it.name || "Flow", displayName: it.name || "Flow",
              coords: it.coords || [], value: val, details: it.details || {},
              lineStyle: {
                width: isFlowMap ? (1.2 + t * 4.5) : 2.5,
                opacity: Number(mapDisplay.map_marker_opacity || 0.78),
                color: lineColors[Math.min(lineColors.length - 1, Math.floor(t * lineColors.length))] || lineHiColor,
              },
            };
          });
          option.series = [{
            id: mapSeries.id || (isFlowMap ? "flows" : "routes"),
            name: mapSeries.name || model.title,
            type: "lines", coordinateSystem: "geo",
            polyline: !!isRouteMap,
            data: flowItems,
            effect: isFlowMap ? {show: true, period: 5, trailLength: 0.25, symbol: "arrow", symbolSize: 5} : undefined,
            lineStyle: {curveness: isFlowMap ? 0.25 : 0, opacity: Number(mapDisplay.map_marker_opacity || 0.78)},
            emphasis: {lineStyle: {width: 4, opacity: 1}},
            z: 3,
          }];
          if (isFlowMap && flowItems.length) {
            var epSeen = Object.create(null), epPts = [];
            flowItems.forEach(function (fl) {
              (fl.coords || []).forEach(function (pt, idxP) {
                var lbl = idxP === 0 ? (fl.details && fl.details.Origin) : (fl.details && fl.details.Destination);
                var k = (lbl || pt.join(","));
                if (!epSeen[k] && Array.isArray(pt) && pt.length >= 2) {
                  epSeen[k] = true;
                  epPts.push({name: k, displayName: k, value: [pt[0], pt[1], fl.value], details: fl.details || {}});
                }
              });
            });
            option.series.push({
              id: "flow-endpoints", name: "Hubs", type: "scatter", coordinateSystem: "geo",
              data: epPts, symbolSize: 6,
              itemStyle: {color: lineHiColor, borderColor: "#fff", borderWidth: 1},
              label: {show: true, position: "right", fontSize: 9, color: isDarkMap ? "#f8fafc" : axisInk,
                formatter: function (p) { return (p && p.data && p.data.displayName) || ""; }},
              labelLayout: {hideOverlap: true}, z: 4,
            });
          }
        } else if (isHexMap) {
          option.visualMap.dimension = 2;
          option.visualMap.seriesIndex = 0;
          var hexPath = "path://M 50 0 L 93.3 25 L 93.3 75 L 50 100 L 6.7 75 L 6.7 25 Z";
          var hexValues = (mapSeries.values || []).map(function (item) {
            return {name: item.name || "Hexbin", value: item.value,
              details: item.details || {}, displayName: item.displayName || item.name};
          });
          option.series = [{
            id: mapSeries.id || "map-hexbin", name: mapSeries.name || "Hexbin",
            type: "scatter", coordinateSystem: "geo", data: hexValues,
            symbol: hexPath,
            symbolSize: function (item) {
              var rawValue = Array.isArray(item) ? item[2] : (item && item.value && item.value[2]);
              var v = Number(rawValue), min = Number(mapDisplay.heatmap_min || 0), max = Number(mapDisplay.heatmap_max || 1);
              var ratio = Number.isFinite(v) && max > min ? Math.max(0, Math.min(1, (v - min) / (max - min))) : 0.4;
              return Math.max(10, Math.min(28, 10 + Math.sqrt(ratio) * 18));
            },
            itemStyle: {opacity: Number(mapDisplay.map_marker_opacity || 0.85),
              borderColor: "rgba(255,255,255,.35)", borderWidth: 0.7},
            encode: {value: 2}, progressive: 4000, animation: false, z: 2,
          }];
        } else if (isDensityMap) {
          var densityValues = (mapSeries.values || []).map(function (item) {
            return {name: item.name || "Density", value: item.value,
              details: item.details || {}, displayName: item.displayName || item.name};
          });
          option.series = [{id: mapSeries.id || "map-density", name: mapSeries.name || "Density",
            // Geo heatmap layers have inconsistent support across the bundled
            // ECharts builds. Render the bounded density grid as a graduated
            // geo scatter instead: every source row still contributes, the
            // visualMap colors each cell, and the circles remain visible over
            // both local boundaries and satellite imagery.
            type: "scatter", coordinateSystem: "geo", data: densityValues,
            symbol: "circle",
            symbolSize: function (item) {
              var rawSize = Array.isArray(item) ? item[3] :
                (item && item.value && item.value[3]);
              if (mapDisplay.map_size_by_value === true && Number.isFinite(Number(rawSize))) {
                return Math.max(4, Math.min(32, Number(rawSize)));
              }
              var rawValue = Array.isArray(item) ? item[2] :
                (item && item.value && item.value[2]);
              var value = Number(rawValue);
              var min = Number(mapDisplay.heatmap_min || 0);
              var max = Number(mapDisplay.heatmap_max || 1);
              var ratio = Number.isFinite(value) && max > min ?
                Math.max(0, Math.min(1, (value - min) / (max - min))) : 0.25;
              return Math.max(7, Math.min(30, 7 + Math.sqrt(ratio) * 23));
            },
            itemStyle: {opacity: Number(mapDisplay.map_marker_opacity || 0.82),
              borderColor: "rgba(255,255,255,.45)", borderWidth: 0.5},
            encode: {value: 2}, progressive: 4000, animation: false}];
        } else {
          option.series = series.map(function (s, index) {
            return {id: s.id || "map-points-" + index, name: s.name || "Locations",
              type: "scatter", coordinateSystem: "geo",
              data: (s.values || []).map(function (point) {
                var item = point && !Array.isArray(point) ? point : {};
                return {name: item.name || "Location", displayName: item.displayName || item.name || "Location",
                  value: item.value || [], details: item.details || {},
                  itemStyle: item.itemColor ? {color: item.itemColor} : undefined};
              }),
              symbolSize: function (params) {
                if (mapDisplay.map_size_by_value !== true) {
                  return Math.max(2, Number(mapDisplay.map_marker_size || 6));
                }
                var raw = params && params.value && Number(params.value[3]);
                var min = Number(mapDisplay.map_marker_min || 4), max = Number(mapDisplay.map_marker_max || 22);
                if (!Number.isFinite(raw)) return Math.max(min, 8);
                return Math.max(min, Math.min(max, raw));
              },
              // Categorical maps colour each point through itemColor, but the
              // LEGEND swatch comes from the series colour. Without this the
              // legend showed the generic option palette (blue/purple) while
              // the markers were red/orange -- "colour category legend" that
              // lied about the map. Pin the series colour to the category's.
              itemStyle: {opacity: Number(mapDisplay.map_marker_opacity || 0.82),
                color: ((s.values || []).find(function (point) {
                  return point && point.itemColor; }) || {}).itemColor},
              // The user asked for a map that names its locations. A scatter
              // map had NO label config at all, so every marker was anonymous
              // and the only name in the picture was a country ISO code.
              // Density grids would turn into a wall of "Density", so labels
              // are limited to one marker per place -- exactly the case where
              // the model carries one point per name.
              // Satellite imagery is mid-to-dark everywhere, so the theme's
              // axis ink (dark on a light card) was invisible over it. Over
              // tiles the label falls back to white with a soft shadow.
              label: {show: mapDisplay.map_show_labels !== false && !isDensityMap,
                position: "right", distance: 4, fontSize: 9,
                color: configuredColor(mapDisplay.map_label_color,
                  isDarkMap ? "#f8fafc" : axisInk),
                textBorderColor: isDarkMap ? "rgba(15,23,42,.88)" : undefined,
                textBorderWidth: isDarkMap ? 2 : 0,
                formatter: function (params) {
                  var item = params && params.data || {};
                  return String(item.displayName || item.name || "");
                }},
              labelLayout: {hideOverlap: true},
              animation: false,
              emphasis: {scale: 1.2, label: {show: true, fontSize: 10, color: isDarkMap ? "#ffffff" : undefined},
                itemStyle: {borderColor: "#fff", borderWidth: 1}},
              encode: {value: 2}, progressive: 3000, progressiveThreshold: 5000,
              z: 2};
          });
        }
      }
      // Colour-bar title is drawn only when the (final) colorbar survives
      // to render -- a satellite choropleth nulls the visualMap and would
      // otherwise get an orphaned title.
            // This build's continuous visualMap silently drops its `name` (see the
            // heatmap branch), so the colour-bar title is drawn as a graphic text
            // element -- anchored next to the bar exactly like the heatmap one.
            // A colour measure with no variation cannot produce a meaningful
            // ramp. Say so ON the caption instead of showing an empty gradient
            // that looks like a rendering fault -- the user's file simply has
            // one distinct value in that column.
            var mapCbConstant = mapDisplay.map_colour_constant === true;
            var mapCbTitle = String(mapDisplay.colorbar_title || "").trim();
            if (mapCbConstant && mapCbTitle) {
              // Quote the value so the statement is verifiable at a glance.
              var constLow = Number(mapDisplay.heatmap_min);
              var constHigh = Number(mapDisplay.heatmap_max);
              var constMid = (constLow + constHigh) / 2;
              mapCbTitle += " \u2014 one value (" + formatLyValue(constMid, axisNumberFormat) +
                "), nothing to scale";
            }
            // The caption is drawn even when the gradient is suppressed: with
            // a single value the explanation IS the colour bar, and hiding it
            // would leave the card with no statement about colour at all.
            // Explain a one-value colour column on the canvas itself. The
            // caption is drawn whether or not the gradient survived, because
            // with a constant measure this sentence IS the colour legend.
            if (mapDisplay.map_colour_notice) {
              pushGraphic(option, {id: "lytrize-map-colour-notice", type: "text",
                left: 8, top: Math.max(2, titleBand), z: 20, silent: true,
                style: {text: String(mapDisplay.map_colour_notice),
                  fill: "#f8fafc", backgroundColor: "rgba(15,23,42,.82)",
                  width: Math.max(140, Math.min(360, width - 24)),
                  overflow: "break", lineHeight: 15, padding: [4, 6],
                  font: "12px sans-serif"}});
            }
            if (option.visualMap && (option.visualMap.show || mapCbConstant) && mapCbTitle) {
              var mapCbSize = Number(mapDisplay.colorbar_title_size || 11);
              var mapCbFontStyle = String((typography || {}).font_style || "Normal").toLowerCase();
              var mapCbFont = (mapCbFontStyle.indexOf("italic") >= 0 ? "italic " : "") +
                (mapCbFontStyle.indexOf("bold") >= 0 ? "700 " : "400 ") +
                mapCbSize + "px \"" + String((typography || {}).family || "Inter") + "\"";
              var mapCbInk = String(configuredColor(mapDisplay.colorbar_title_color,
                configuredColor(mapDisplay.text_color, valueLabelColor)));
              // A long caption used to run straight off the right edge of the
              // card: the text element had no width box, so ECharts never
              // wrapped it and nothing pulled it back inside the canvas.
              // Give it a real box, and wrap rather than truncate -- the whole
              // point of this caption is the explanation.
              var mapCbBoxWidth = Math.max(60, Math.min(
                (colorbarPosition === "left" || colorbarPosition === "right")
                  ? Math.round(width * 0.30) : Math.round(width - 24), 320));
              var mapCbTitleItem = {type: "text", silent: true, style: {
                text: mapCbTitle, fill: mapCbInk, font: mapCbFont,
                textAlign: "center", textVerticalAlign: "middle",
                width: mapCbBoxWidth, overflow: "break", lineHeight: mapCbSize + 2}};
              if (colorbarVertical) {
                // A colour bar with no caption is the bug the user reported.
                // The caption used to be placed only (size + 4)px above the
                // bar's top edge, where it was then covered by the bar's own
                // MAX tick label -- so the map looked like it had no colour
                // bar title at all. Reserve a real band above the bar:
                // caption line, then the tick line, then the gradient.
                var mapCbTickBand = Number(mapDisplay.colorbar_tick_size || 10) + 6;
                var mapCbTitleY = Math.max(2, titleBand);
                mapCbTitleItem.style.y = mapCbTitleY + mapCbSize / 2;
                mapCbTitleItem.style.x = width / 2;
                mapCbTitleItem.style.textAlign = "center";
                if (colorbarPosition === "right") {
                  // With textAlign: "right", style.x is the RIGHT anchor edge.
                  mapCbTitleItem.style.x = Math.max(8, width - 8);
                  mapCbTitleItem.style.textAlign = "right";
                } else if (colorbarPosition === "left") {
                  mapCbTitleItem.style.x = 8;
                  mapCbTitleItem.style.textAlign = "start";
                }
                if (option.visualMap) {
                  var mapCbBarTop = mapCbTitleY + mapCbSize + 6 + mapCbTickBand;
                  option.visualMap.top = Math.max(44, mapCbBarTop);
                  // Never let the reserved caption band push the bar off-card.
                  var cbAvail = height - option.visualMap.top - mapCbTickBand - 8;
                  if (cbAvail > 40) {
                    option.visualMap.itemHeight = Math.min(
                      Number(option.visualMap.itemHeight) || cbAvail, cbAvail);
                  }
                }
              } else if (colorbarPosition === "top") {
                var mapCbTopH = Math.max(4, titleBand);
                mapCbTitleItem.style.x = width / 2;
                mapCbTitleItem.style.y = mapCbTopH + 10 + 6 + mapCbSize / 2;
              } else {
                mapCbTitleItem.style.x = width / 2;
                mapCbTitleItem.style.y = height - 6 - 10 - 6 - mapCbSize / 2;
              }
              mapCbTitleItem.id = "lytrize-cb-title";
              pushGraphic(option, mapCbTitleItem);
            }
    } else if (isPie) {
      var source = series[0] || {values: []};
      var pieData = (source.values || []).map(function (pair) {
        return {name: String(pair[0] == null ? "" : pair[0]), value: cleanNumber(pair[1]),
          selected: Number(display.pull_slices || 0) > 0};
      }).filter(function (point) { return point.value !== null; });
      if (option.legend && option.legend.show !== false) {
        option.legend.data = orderedNames(pieData.map(function (point) { return point.name; }), layout.legend_order);
      }
      // Fit the pie in the measured space left after the title and legend.
      // Fixed 33%/67% centers and a 48px minimum diameter pushed small charts
      // under their headers and left a large empty band beside side legends.
      if (sideLegend && hasLegend && width < 340) {
        // Preserve the user's requested position in the recipe. Temporarily
        // move a side legend to a compact single-row scrollable bottom bar
        // when a narrow card cannot support two usable columns.
        sideLegend = false;
        atLeft = false; atRight = false; atTop = false; atBottom = true;
        legendOrientation = "horizontal";
        var compactPieLegH = Math.max(22, Number(legend.font_size || 11) + 10);
        legendBand = compactPieLegH;
        option.legend.type = "scroll";
        option.legend.orient = "horizontal";
        option.legend.left = "center";
        option.legend.right = undefined;
        option.legend.top = undefined;
        option.legend.bottom = (!topTitle && titleText ? titleBand + 2 : 4);
        option.legend.width = Math.max(32, width - 16);
        option.legend.height = compactPieLegH;
        if (legendTitle && Array.isArray(option.graphic) && option.graphic.length) {
          option.graphic[0].style.x = width / 2;
          option.graphic[0].style.textAlign = "center";
          option.graphic[0].style.y = Math.max(6, height - legendBand -
            (titleText && !topTitle ? titleBand : 0) - legendTitleBand / 2 - 2);
        }
      }
      var pieLegendWidth = sideLegend && hasLegend ?
        Math.min(180, Math.max(76, width * 0.28)) : 0;
      var pieTop = (topTitle && titleText ? titleBand + 4 : 6) +
        (atTop && hasLegend ? legendBand + legendTitleBand + 4 : 0);
      var pieBottom = (!topTitle && titleText ? titleBand + 4 : 6) +
        (atBottom && hasLegend ? legendBand + 6 : 0);
      var pieLeft = 6, pieRight = Math.max(6, width - 6);
      if (sideLegend && hasLegend) {
        if (atLeft) pieLeft = pieLegendWidth + 10;
        if (atRight) pieRight = Math.max(pieLeft, width - pieLegendWidth - 10);
        var pieLegAvailH = Math.max(24, height - pieTop - pieBottom);
        option.legend.width = pieLegendWidth;
        option.legend.height = pieLegAvailH;
        option.legend.top = pieTop;
        option.legend.bottom = pieBottom;
        option.legend.left = atLeft ? 6 : undefined;
        option.legend.right = atRight ? 6 : undefined;
        if ((pieData.length * (legendRowHeight + 2)) > pieLegAvailH) {
          option.legend.type = "scroll";
        }
      }
      var compactPie = width < 360 || height < 260;
      var outsidePieLabels = labels.show !== false && labels.position !== "inside";
      var labelGutterX = outsidePieLabels ? (compactPie ? 46 : 56) : 10;
      var labelGutterY = outsidePieLabels ? (compactPie ? 22 : 30) : 10;
      var plotWidth = Math.max(0, pieRight - pieLeft - labelGutterX);
      var plotHeight = Math.max(0, height - pieTop - pieBottom - labelGutterY);
      var diameter = Math.max(0, Math.min(plotWidth, plotHeight));
      var cx = (pieLeft + pieRight) / 2;
      var cy = pieTop + Math.max(0, height - pieTop - pieBottom) / 2;
      var outerRadius = Math.max(0, Math.round(diameter * (compactPie ? 0.48 : 0.46)));
      // Compute donut inner radius in pixels proportional to outerRadius so
      // narrow cards never crush the ring against a full-canvas percentage.
      var donutRatioFrac = Math.max(0.28, Math.min(0.68, Number(display.donut_ratio || 42) / 100));
      var innerRadius = (!isRose && display.donut && outerRadius > 14) ?
        Math.round(outerRadius * donutRatioFrac) : 0;
      var pieLabelPosition = (compactPie && outerRadius < 56 && labels.position !== "inside") ? "inside" :
        (labels.position || "outside");
      var pieMinAngle = compactPie ? Math.max(Number(labels.min_angle || 3), 16) : Number(labels.min_angle || 3);
      var pieLabelSize = Number(typography.slice_value_size || labels.font_size || typography.value_label_size || typography.axis_tick_size || 11);
      var pieLabelColor = configuredColor(typography.slice_value_color, valueLabelColor);
      if (compactPie) pieLabelSize = Math.max(9, pieLabelSize - 1);
      option.series = [{
        id: source.id || "series-0", name: source.name || model.title,
        type: "pie", roseType: isRose ? (display.rose_type || "area") : undefined,
        universalTransition: animEnabled,
        radius: [innerRadius, outerRadius],
        center: [cx, cy], data: pieData,
        // boolean true means 'single' in ECharts 6; the Pull option pulls ALL slices.
        selectedMode: Number(display.pull_slices || 0) > 0 ? "multiple" : false,
        selectedOffset: Math.round(outerRadius * Math.max(0, Math.min(0.5,
          Number(display.pull_slices || 0)))),
        startAngle: Number(display.rotation || 0),
        clockwise: display.direction !== "counterclockwise",
        avoidLabelOverlap: true,
        minShowLabelAngle: pieMinAngle,
        labelLayout: {hideOverlap: true, moveOverlap: "shiftY"},
        label: Object.assign(fontStyle(typography, "body", pieLabelSize, pieLabelColor), {
          show: labels.show !== false && !isUltraCompact, position: pieLabelPosition,
          formatter: function (params) {
            var nm = String(params && params.name != null ? params.name : "");
            var pct = params && params.percent != null ? (params.percent + "%") : "";
            var rawVal = params && params.value != null ? Number(params.value) : null;
            if (rawVal !== null && isFinite(rawVal) && rawVal === 0) return "";
            var valTxt = (rawVal !== null && isFinite(rawVal)) ? formatLyValue(rawVal, labelNumberFormat) : String(params && params.value != null ? params.value : "");
            if (labels.formatter === "label+percent") return nm + "\n" + pct;
            if (labels.formatter === "label+value") return nm + "\n" + valTxt;
            if (labels.formatter === "percent") return pct;
            if (labels.formatter === "value") return valTxt;
            return nm;
          }}),
        labelLine: {show: labels.show !== false && !isUltraCompact && pieLabelPosition === "outside",
          length: compactPie ? 5 : 10, length2: compactPie ? 4 : 8, smooth: 0.15}
      }];
      if (!isRose && display.donut && display.donut_center_total && innerRadius >= 22) {
        var finiteVals = [];
        for (var vi = 0; vi < pieData.length; vi++) {
          var pv = Number(pieData[vi] && pieData[vi].value);
          if (Number.isFinite(pv)) finiteVals.push(pv);
        }
        var rawCenterAgg = display.center_total_agg || display.agg || "";
        if (!rawCenterAgg && model.recipe && model.recipe.config) {
          var rcfg = model.recipe.config;
          var rMet = rcfg.y;
          if (Array.isArray(rMet)) rMet = rMet.length ? rMet[0] : null;
          if (rMet == null || rMet === "" || rMet === "None") {
            rawCenterAgg = "count";
          } else {
            rawCenterAgg = rcfg.agg || "mean";
          }
        }
        var normAgg = String(rawCenterAgg || "sum").trim().toLowerCase();
        if (normAgg === "avg" || normAgg === "average") normAgg = "mean";
        var centerVal = 0;
        var centerLabel = "Total";
        var hasExactCenter = (display.center_total_value !== null && display.center_total_value !== undefined && display.center_total_value !== "" && Number.isFinite(Number(display.center_total_value)));
        var hideNonAssocCenter = false;
        if (hasExactCenter) {
          centerVal = Number(display.center_total_value);
          centerLabel = (normAgg === "mean") ? "Average"
            : (normAgg === "median") ? "Median"
            : (normAgg === "min") ? "Min"
            : (normAgg === "max") ? "Max"
            : (normAgg === "count") ? "Count"
            : "Total";
        } else if (finiteVals.length > 0) {
          var sumVal = 0;
          for (var si = 0; si < finiteVals.length; si++) sumVal += finiteVals[si];
          if (normAgg === "mean") {
            // Do not compute unweighted mean of per-slice averages (Simpson's paradox)
            // when exact dataset-level center_total_value was not supplied.
            hideNonAssocCenter = true;
            centerLabel = "Average";
          } else if (normAgg === "median") {
            // Do not compute median of per-slice medians without raw observations.
            hideNonAssocCenter = true;
            centerLabel = "Median";
          } else if (normAgg === "min") {
            centerVal = finiteVals[0];
            for (var mi = 1; mi < finiteVals.length; mi++) {
              if (finiteVals[mi] < centerVal) centerVal = finiteVals[mi];
            }
            centerLabel = "Min";
          } else if (normAgg === "max") {
            centerVal = finiteVals[0];
            for (var xi = 1; xi < finiteVals.length; xi++) {
              if (finiteVals[xi] > centerVal) centerVal = finiteVals[xi];
            }
            centerLabel = "Max";
          } else if (normAgg === "count") {
            centerVal = sumVal;
            centerLabel = "Count";
          } else {
            centerVal = sumVal;
            centerLabel = "Total";
          }
        } else {
          centerLabel = (normAgg === "mean") ? "Average"
            : (normAgg === "median") ? "Median"
            : (normAgg === "min") ? "Min"
            : (normAgg === "max") ? "Max"
            : (normAgg === "count") ? "Count"
            : "Total";
        }
        var centerFmt = (display.center_total_precision !== undefined && display.center_total_precision !== null && isFinite(Number(display.center_total_precision)))
          ? Object.assign({}, labelNumberFormat, {decimals: Math.max(0, Math.min(6, Math.round(Number(display.center_total_precision))))})
          : labelNumberFormat;
        var totalText = formatLyValue(centerVal, centerFmt);
        var baseCenterSz = Math.max(8, Math.min(28, Number(display.center_total_size || typography.pie_center_total_size || 12)));
        var maxFitCenterSz = Math.max(9, Math.floor(innerRadius * 0.36));
        var centerSz = Math.min(baseCenterSz, maxFitCenterSz);
        // ECharts graphic text honours textAlign/textVerticalAlign only
        // through style.x/style.y; style.align with left/top is silently
        // ignored and left-anchored the total beside the donut. Placing
        // style.x/style.y on the pie centre pins it to the absolute centre
        // no matter where a side legend moved the pie.
        if (!hideNonAssocCenter) {
        option.graphic = (option.graphic || []).concat([{
          id: "ly-donut-center-total",
          type: "text", z: 20, silent: true,
          style: {text: centerLabel + "\n" + totalText,
            x: cx, y: cy,
            textAlign: "center", textVerticalAlign: "middle",
            lineHeight: Math.round(centerSz * 1.28),
            fill: configuredColor(display.center_total_color || typography.pie_center_total_color, autoValueColor),
            font: (function () {
              var st = String(display.center_total_style || typography.pie_center_total_style || "Bold").toLowerCase();
              var fam = String(display.center_total_family || typography.pie_center_total_family || typography.family || "Inter");
              var italic = (st.indexOf("italic") >= 0 || st.indexOf("oblique") >= 0) ? "italic " : "";
              var weight = st.indexOf("bold") >= 0 ? "700 " : "400 ";
              return italic + weight + centerSz + "px \"" + fam.replace(/"/g, "") + "\"";
            }())}
        }]);
        } else {
          option.graphic = option.graphic || [];
        }
      } else {
        // Keep option.graphic as an explicit array so replaceMerge:['graphic']
        // clears any prior center graphic without emitting $action:"remove"
        // (which crashes ECharts 6 when the element does not exist yet).
        option.graphic = option.graphic || [];
      }
    } else if (isScatter) {
      var scatterTop = (topTitle ? titleBand : 12) + (atTop && hasLegend ? legendBand + legendTitleBand : 4);
      var scatterBottom = (!atTop && hasLegend ? legendBand + legendTitleBand : 8) + (!topTitle ? titleBand : 8);
      option.grid = {left: isCompact ? 10 : 14, right: isCompact ? 10 : 16, top: scatterTop, bottom: scatterBottom,
        containLabel: true, show: !!display.show_border,
        borderWidth: display.show_border ? 1 : 0,
        borderColor: display.border_color || "#cbd5e1"};
      if (sideLegendGutter) {
        if (atLeft) option.grid.left += sideLegendGutter; else option.grid.right += sideLegendGutter;
      }
      var scatterAxisFmt = function (v) { return formatLyValue(v, axisNumberFormat); };
      option.xAxis = {type: "value", name: display.x_title || "", scale: true,
        axisLabel: Object.assign(fontStyle(typography, "body", typography.axis_tick_size, axisInk), {formatter: scatterAxisFmt}),
        nameTextStyle: fontStyle(typography, "body", typography.axis_title_size, axisTitleInk),
        splitLine: {show: display.show_grid !== false, lineStyle: {opacity: 0.18, color: axisInk}}};
      option.yAxis = {type: "value", name: display.y_title || "", scale: true,
        axisLabel: Object.assign(fontStyle(typography, "body", typography.axis_tick_size, axisInk), {formatter: scatterAxisFmt}),
        nameTextStyle: fontStyle(typography, "body", typography.axis_title_size, axisTitleInk),
        splitLine: {show: display.show_grid !== false, lineStyle: {opacity: 0.18, color: axisInk}}};
      option.series = series.map(function (s, i) {
        if (s.type === "line") {
          var lineStyle = s.style || {};
          // Line shape is the SAME interpolation vocabulary the line charts
          // use (linear / spline / hv / vh / hvh / vhv) -- it drives the
          // trendline's smoothing and step mode. The previous build mapped
          // "diamond"/"triangle" onto the point symbols and "dashed"/
          // "dotted" onto the dash, none of which exist in LINE_SHAPES, so
          // the control looked connected while every chart drew a dashed
          // circle-marked line. trend dash stays dashed unless the series
          // carries its own dash; interpolation is the line_shape's job.
          var trendShape = String(display.line_shape || "linear").toLowerCase();
          var trendStepShapes = ["hv", "vh", "hvh", "vhv"];
          var trendStep = trendStepShapes.indexOf(trendShape) >= 0 ?
            (trendShape === "vh" || trendShape === "vhv" ? "end" :
              (trendShape === "hvh" ? "middle" : "start")) : undefined;
          return {id: s.id || "series-" + i, name: s.name || "Trend",
            type: "line", smooth: trendShape === "spline", step: trendStep,
            data: (s.values || []).map(function (pair) {
              return [cleanNumber(pair[0]), cleanNumber(pair[1])];
            }).filter(function (pair) { return pair[0] !== null && pair[1] !== null; }),
            showSymbol: false, symbol: "none", silent: true,
            lineStyle: {color: lineStyle.color || "#ef4444",
              width: Number(display.line_width || lineStyle.width || 2),
              type: display.line_style === "solid" ? "solid" :
                (display.line_style === "dotted" ? "dotted" :
                  (display.line_style === "dashed" ? "dashed" : (lineStyle.dash || "dashed")))},
            areaStyle: display.line_fill && display.line_fill !== "none" ? {opacity: 0.16} : undefined,
            tooltip: {show: false}, z: 4};
        }
        return {id: s.id || "series-" + i, name: s.name || s.id || "Series " + (i + 1),
          // A scatter draws bare points; the marker shape has no dedicated
          // control of its own, so keep the established circle instead of
          // the old dead "diamond"/"triangle" mapping off line_shape.
          type: "scatter", symbol: "circle",
          universalTransition: animEnabled && !display.large,
          symbolSize: display.size_by_value ? function (value) {
            return Number(value && value[2] || display.symbol_size || 6);
          } : Number(display.symbol_size || 8),
          itemStyle: {opacity: Number(display.symbol_opacity || 0.8),
            color: (s.style || {}).color},
          large: !!display.large, progressive: display.large ? 4000 : 0,
          data: (s.values || []).map(function (pair) {
            var point = [cleanNumber(pair[0]), cleanNumber(pair[1])];
            if (pair.length > 2) point.push(cleanNumber(pair[2]));
            return point;
          }).filter(function (pair) { return pair[0] !== null && pair[1] !== null; })};
      });
    } else if (isHeatmap) {
      var rows = display.heatmap_rows || [];
      var columns = display.heatmap_columns || [];
      var colorbarPosition = String(display.colorbar_position || "right").toLowerCase();
      var colorbarOrientation = String(display.colorbar_orientation || "auto").toLowerCase();
      var colorbarVertical = colorbarOrientation === "vertical" ||
        (colorbarOrientation === "auto" &&
          (colorbarPosition === "left" || colorbarPosition === "right"));
      var colorbarAtTop = colorbarPosition === "top";
      var colorbarAtLeft = colorbarPosition === "left";
      var colorbarAtRight = colorbarPosition === "right";
      var colorbarTitle = String(display.colorbar_title || "").trim();
      var cbTickSz = Number(display.colorbar_tick_size || 10);
      var cbTitleSize = Number(display.colorbar_title_size || 11);
      var cbTitleBlock = (display.show_colorbar !== false && colorbarTitle) ? (cbTitleSize + 8) : 0;
      var colorbarBarThickness = colorbarVertical ? 14 : 12;
      var colorbarBarLength = colorbarVertical
        ? Math.max(80, Math.round(height * (colorbarTitle ? 0.52 : 0.62)))
        : Math.min(Math.max(160, Math.round(width * 0.36)), 340);
      var heatValues = (series[0] && series[0].values) || [];
      var numericValues = heatValues.map(function (point) { return cleanNumber(point[2]); })
        .filter(function (v) { return v !== null; });
      var minValue = numericValues.length ? Math.min.apply(null, numericValues) : 0;
      var maxValue = numericValues.length ? Math.max.apply(null, numericValues) : 1;
      var colorbarMin = display.heatmap_min == null ? minValue : display.heatmap_min;
      var colorbarMax = display.heatmap_max == null ? maxValue : display.heatmap_max;
      var cbMaxLbl = formatLyValue(colorbarMax, axisNumberFormat);
      var cbMinLbl = formatLyValue(colorbarMin, axisNumberFormat);
      var cbEstTickW = Math.max(String(cbMaxLbl).length, String(cbMinLbl).length) * cbTickSz * 0.62;
      var cbEstTitleW = colorbarTitle ? (colorbarTitle.length * cbTitleSize * 0.62) : 0;
      var cbSidePad = 12;
      var cbCoreW = Math.max(colorbarBarThickness, cbEstTickW);
      var cbBandW = Math.max(cbCoreW, cbEstTitleW);
      var cbVertOffset = Math.round(cbSidePad + Math.max(0, (cbBandW - cbCoreW) / 2));
      var cbHorizTopY = topTitle ? (titleBand + 6) : 10;
      var cbHorizBotPad = 8;
      var colorbarSpace = display.show_colorbar === false ? 8
        : (colorbarVertical ? Math.ceil(cbSidePad + cbBandW + 14)
          : (cbHorizBotPad + colorbarBarThickness + cbTitleBlock + 10));
      // Typography "Value colour" is the general ink for chart values. A
      // heatmap keeps its data ink inside the cells -- the Layout "Ann
      // color" control owns those -- so Value colour carries the matrix's
      // tick labels. Precedence: an explicitly configured Value colour
      // wins; otherwise the explicitly configured Axis colour; otherwise
      // the auto contrast ink.
      var heatTickInk = configuredColor(typography.value_label_color,
        configuredColor(typography.axis_tick_color, autoValueColor));
      // The Value ink doubles as the fallback for the matrix axis titles --
      // "Value colour" is the chart's value ink (ticks, axis headers, other
      // chart values); an explicitly set axis-title colour still wins.
      var heatAxisTitleInk = configuredColor(typography.axis_title_color, heatTickInk);
      option.grid = {
        left: (colorbarVertical && colorbarAtLeft) ? colorbarSpace : 76,
        right: (colorbarVertical && !colorbarAtLeft) ? colorbarSpace : 20,
        top: (topTitle ? titleBand : 12) + 4 +
          (display.show_colorbar !== false && colorbarAtTop && !colorbarVertical ? colorbarSpace : 0),
        bottom: (!topTitle ? titleBand : 8) +
          (display.show_colorbar === false ? 8 : (!colorbarAtTop && !colorbarVertical ? colorbarSpace : 16)),
        containLabel: true};
      option.xAxis = {type: "category", data: columns, name: display.x_title || "",
        splitArea: {show: true}, axisLabel: Object.assign(fontStyle(typography, "body",
          typography.axis_tick_size, heatTickInk), {hideOverlap: true}),
        nameTextStyle: fontStyle(typography, "body", typography.axis_title_size, heatAxisTitleInk)};
      option.yAxis = {type: "category", data: rows, name: display.y_title || "",
        splitArea: {show: true}, axisLabel: Object.assign(fontStyle(typography, "body",
          typography.axis_tick_size, heatTickInk), {hideOverlap: true}),
        nameTextStyle: fontStyle(typography, "body", typography.axis_title_size, heatAxisTitleInk)};
      var colorbarTickInk = configuredColor(display.colorbar_tick_color || display.text_color,
        autoValueColor);
      var colorbarTitleInk = configuredColor(display.colorbar_title_color || display.text_color,
        colorbarTickInk);
      // The continuous visualMap draws NO tick labels unless calculable:true
      // (which would add draggable data-filtering handles -- not a display
      // colorbar) or an explicit text pair is given. Supply one.
      // ECharts continuous visualMap ALWAYS keeps itemWidth = bar THICKNESS
      // and itemHeight = bar LENGTH, rotating the bar 90deg when
      // orient === "horizontal" (swapping them draws a vertical bar through
      // the middle of the heatmap!).
      option.visualMap = {
        show: display.show_colorbar !== false,
        type: "continuous",
        dimension: 2, seriesIndex: 0,
        min: colorbarMin,
        max: colorbarMax,
        calculable: false,
        padding: 0,
        orient: colorbarVertical ? "vertical" : "horizontal",
        left: colorbarVertical ? (colorbarAtLeft ? cbVertOffset : undefined) : "center",
        right: colorbarVertical && !colorbarAtLeft ? cbVertOffset : undefined,
        top: colorbarVertical ? "middle" : (colorbarAtTop ? cbHorizTopY : undefined),
        bottom: !colorbarVertical && !colorbarAtTop ? cbHorizBotPad : undefined,
        itemWidth: colorbarBarThickness,
        itemHeight: colorbarBarLength,
        text: [cbMaxLbl, cbMinLbl],
        textGap: 6,
        inRange: display.heatmap_colors ? {color: display.heatmap_colors} : undefined,
        borderColor: display.colorbar_border ? "#94a3b8" : "transparent",
        borderWidth: display.colorbar_border ? 1 : 0,
        textStyle: fontStyle(typography, "body", cbTickSz,
          colorbarTickInk)};
      // The colour-bar title is drawn by the host, not by visualMap: the
      // continuous visualMap silently drops its `name` on some builds, which
      // is why a custom title never appeared.
      if (display.show_colorbar !== false && colorbarTitle) {
        var cbTitleFont = (String(typography.font_style || "Normal").toLowerCase().indexOf("italic") >= 0 ? "italic " : "") +
          (String(typography.font_style || "Normal").toLowerCase().indexOf("bold") >= 0 ? "700 " : "400 ") +
          cbTitleSize + "px \"" + String(typography.family || "Inter") + "\"";
        // ECharts graphic text only honours textAlign/textVerticalAlign via
        // style.x/style.y; anchor deterministically on the bar's exact center.
        var cbTitleItem = {type: "text", silent: true, style: {
          text: colorbarTitle,
          fill: colorbarTitleInk, font: cbTitleFont,
          textAlign: "center", textVerticalAlign: "middle"}};
        if (colorbarVertical) {
          var barTop = Math.round((height - colorbarBarLength) / 2);
          cbTitleItem.style.y = Math.max(cbTitleSize / 2 + 4, barTop - 6 - cbTickSz - 6 - cbTitleSize / 2);
          cbTitleItem.style.x = colorbarAtLeft
            ? (cbSidePad + cbBandW / 2)
            : (width - cbSidePad - cbBandW / 2);
        } else if (colorbarAtTop) {
          // Just below the horizontal bar, inside the reserved top space.
          cbTitleItem.style.x = width / 2;
          cbTitleItem.style.y = cbHorizTopY + colorbarBarThickness + 6 + cbTitleSize / 2;
        } else {
          // Just above the horizontal bar, inside the reserved bottom space.
          cbTitleItem.style.x = width / 2;
          cbTitleItem.style.y = height - cbHorizBotPad - colorbarBarThickness - 6 - cbTitleSize / 2;
        }
        cbTitleItem.id = "lytrize-cb-title";
        pushGraphic(option, cbTitleItem);
      }
      var colIdxMap = Object.create(null);
      for (var cmi = 0; cmi < columns.length; cmi++) colIdxMap[columns[cmi]] = cmi;
      var rowIdxMap = Object.create(null);
      for (var rmi = 0; rmi < rows.length; rmi++) rowIdxMap[rows[rmi]] = rmi;
      option.series = [{id: (series[0] && series[0].id) || "heatmap",
        name: (series[0] && series[0].name) || "Value", type: "heatmap",
        data: heatValues.map(function (point) {
          var ci = colIdxMap[point[0]];
          var ri = rowIdxMap[point[1]];
          return [ci !== undefined ? ci : -1, ri !== undefined ? ri : -1, cleanNumber(point[2])];
        }).filter(function (point) { return point[0] >= 0 && point[1] >= 0 && point[2] !== null; }),
        label: Object.assign(fontStyle(typography, "body", labels.font_size || typography.value_label_size || 10,
          configuredColor(labels.color, autoValueColor)), {
          show: labels.show === undefined ? (width > 420 && height > 300) : labels.show !== false,
          formatter: function (params) {
            var value = params.value && params.value[2];
            if (value == null) return "";
            var isCorr = String(((model.recipe || {}).chart_type) || "").toLowerCase() === "correlation";
            if (!isCorr && Number(value) === 0) return "";
            var precision = Number.isFinite(Number(labels.precision)) ?
              Math.max(0, Math.min(10, Number(labels.precision))) : 2;
            var cellFmt = {
              units: (labelNumberFormat && labelNumberFormat.units) || "auto",
              decimals: (labelNumberFormat && labelNumberFormat.decimals !== undefined &&
                labelNumberFormat.decimals !== "auto") ? labelNumberFormat.decimals : precision
            };
            return formatLyValue(value, cellFmt);
          }}),
        itemStyle: (display.show_border || display.colorbar_border) ? {
          borderColor: autoValueColor === "#111827" ? "rgba(15,23,42,0.34)" : "rgba(248,250,252,0.38)",
          borderWidth: 1
        } : undefined,
        emphasis: {itemStyle: {shadowBlur: 10, shadowColor: "rgba(0,0,0,.35)"}}}];
    } else {
      var categories = [], catIndexMap = Object.create(null);
      series.forEach(function (s) {
        (s.values || []).forEach(function (pair) {
          var category = String(pair[0] == null ? "" : pair[0]);
          if (catIndexMap[category] === undefined) {
            catIndexMap[category] = categories.length;
            categories.push(category);
          }
        });
      });
      var horizontal = display.orientation === "horizontal";
      var gridTop = (topTitle && titleText ? titleBand : (isCompact ? 8 : 12)) +
        (atTop && hasLegend ? legendBand + legendTitleBand + 2 : (isCompact ? 4 : 6));
      var gridBottom = (!atTop && hasLegend ? legendBand + legendTitleBand + 2 : (isCompact ? 6 : 8)) +
        (!topTitle && titleText ? titleBand : (isCompact ? 4 : 8));
      var axisColor = axisInk;
      var tickFontSize = Number(typography.axis_tick_size || 11);
      if (isTight) tickFontSize = Math.max(9, tickFontSize - 1);
      var axisLabelStyle = Object.assign(fontStyle(typography, "body",
        tickFontSize, axisColor), {hideOverlap: true, rotate: 0});
      var showBorder = display.show_border !== undefined ? !!display.show_border : !!layout.show_border;
      // containLabel: true automatically reserves exact space for tick labels;
      // keep outer margins tight so 3-4 charts per row use maximum plot area.
      option.grid = {
        show: showBorder,
        borderWidth: showBorder ? 1 : 0,
        borderColor: configuredColor(display.border_color || layout.border_color, "#cbd5e1"),
        left: isCompact ? 8 : 12, right: isCompact ? 10 : 14, top: gridTop,
        bottom: gridBottom, containLabel: true};
      var dualXAxis = display.dual_axis && display.dual_axis_orientation === "x";
      var dualYAxis = display.dual_axis && !dualXAxis;
      // Progressive hiding step 2: drop axis titles on tight cards (<310px wide or <205px tall).
      var showAxisTitles = !isTight;
      var effXTitle = showAxisTitles ? (display.x_title || "") : "";
      var effYTitle = showAxisTitles ? (display.y_title || "") : "";
      var effX2Title = showAxisTitles ? (display.x2_title || "") : "";
      var effY2Title = showAxisTitles ? (display.y2_title || "") : "";
      // Progressive X-axis Auto-Tilt (30 / 45 / 60 deg) before skipping ticks:
      // keeps the majority of month/weekday/country/product ticks visible on
      // squeezed 3-4 column cards without clipping or overlapping.
      var estPlotW = Math.max(80, width - (option.grid.left || 12) - (option.grid.right || 14) -
        (dualYAxis ? 68 : 38) - (sideLegendGutter || 0));
      var estPlotH = Math.max(60, height - gridTop - gridBottom - 26);
      var catXLabelStyle = Object.assign({}, axisLabelStyle);
      if (!horizontal && categories.length > 1) {
        var totalCatChars = 0, maxCatChars = 0;
        for (var ci = 0; ci < categories.length; ci++) {
          var clen = Math.min(16, String(categories[ci] || "").length);
          totalCatChars += clen;
          if (clen > maxCatChars) maxCatChars = clen;
        }
        var effCatChars = Math.max(totalCatChars / categories.length, maxCatChars * 0.85);
        var avgLabelPx = Math.max(38, effCatChars * (tickFontSize * 0.66) + 14);
        var slotPxX = estPlotW / categories.length;
        if (slotPxX >= avgLabelPx) {
          catXLabelStyle.rotate = 0;
          catXLabelStyle.interval = 0;
        } else if (slotPxX >= avgLabelPx * 0.62) {
          catXLabelStyle.rotate = 30;
          catXLabelStyle.interval = 0;
        } else if (slotPxX >= avgLabelPx * 0.42) {
          catXLabelStyle.rotate = 45;
          catXLabelStyle.interval = 0;
        } else {
          catXLabelStyle.rotate = 60;
          var minTiltedSlot = Math.max(16, tickFontSize * 1.45);
          if (slotPxX < minTiltedSlot) {
            var maxTiltedTicks = Math.max(2, Math.floor(estPlotW / minTiltedSlot));
            catXLabelStyle.interval = Math.max(1, Math.ceil(categories.length / maxTiltedTicks) - 1);
            catXLabelStyle.showMinLabel = true;
            catXLabelStyle.showMaxLabel = true;
          } else {
            catXLabelStyle.interval = 0;
          }
        }
      }
      var valXLabelStyle = Object.assign({}, axisLabelStyle);
      if (horizontal && estPlotW < 235) {
        valXLabelStyle.rotate = estPlotW < 165 ? 45 : 30;
      }
      var catYLabelStyle = Object.assign({}, axisLabelStyle);
      if (horizontal && width < 380) {
        catYLabelStyle.width = Math.max(54, Math.round(width * 0.28));
        catYLabelStyle.overflow = "truncate";
      }
      var primaryXAxis = horizontal ? {type: "value", position: "bottom", name: effXTitle, axisLabel: valXLabelStyle} :
        {type: "category", position: "bottom", data: categories, name: effXTitle, axisLabel: catXLabelStyle};
      var secondaryXAxis = {type: "value", name: effX2Title,
        position: "top", scale: true, axisLabel: Object.assign({}, axisLabelStyle),
        splitLine: {show: false}};
      option.xAxis = dualXAxis ? [primaryXAxis, secondaryXAxis] : primaryXAxis;
      var primaryYAxis = horizontal ? {type: "category", position: "left", data: categories, inverse: true,
        name: effYTitle, axisLabel: catYLabelStyle} :
        {type: "value", position: "left", name: effYTitle, scale: true, axisLabel: Object.assign({}, axisLabelStyle)};
      var secondaryYAxis = {type: "value", name: effY2Title,
        position: "right", scale: true, alignTicks: true, axisLabel: Object.assign({}, axisLabelStyle),
        splitLine: {show: false}};
      option.yAxis = dualYAxis ? [primaryYAxis, secondaryYAxis] : primaryYAxis;
      if (dualXAxis) option.grid.top = gridTop + 22;
      if (sideLegendGutter) {
        if (atLeft) option.grid.left += sideLegendGutter; else option.grid.right += sideLegendGutter;
      }
      /* A secondary measure whose every value is zero draws a line flat on the
         axis: correct, but it looks exactly like a broken secondary axis (the
         reported "secondary axis not working", seen on a fraud SAMPLE with no
         frauds in it). Say which it is, on the canvas, instead of leaving the
         user to guess. */
      var secondaryNotice = String(display.secondary_notice || "");
      if ((dualYAxis || dualXAxis) && !secondaryNotice) {
        series.forEach(function (s) {
          if (Number(s.axis) !== 1) return;
          var nums = (s.values || []).map(function (p) {
            return cleanNumber(p[1]);
          }).filter(function (v) { return v !== null && isFinite(v); });
          if (nums.length && nums.every(function (v) { return v === 0; })) {
            secondaryNotice = String(s.name || "Secondary measure") +
              " is 0 in every category \u2014 the axis is drawn, the line sits on 0.";
          }
        });
      }
      // Progressive hiding step 3: hide gridlines on ultra-compact cards.
      var showGrid = !isUltraCompact && ((display.show_grid !== undefined) ? !!display.show_grid : (layout.show_grid !== false));
      var effectiveAxisFmt = (axisNumberFormat && (axisNumberFormat.units || axisNumberFormat.decimals !== undefined))
        ? axisNumberFormat : (isCompact ? {units: "auto"} : null);
      [].concat(option.xAxis, option.yAxis).forEach(function (axis) {
        axis.nameTextStyle = fontStyle(typography, "body",
          typography.axis_title_size, axisTitleInk);
        axis.axisLine = {lineStyle: {color: axisColor}};
        axis.splitLine = {show: showGrid && axis !== secondaryYAxis && axis.type === "value",
          lineStyle: {color: axisColor, opacity: 0.18}};
        if (axis.type === "value" && isCompact) {
          axis.splitNumber = isTight ? 3 : 4;
        }
        // Axis ticks carry the chosen number format (and auto-abbreviate on compact cards).
        if (axis.type === "value" && effectiveAxisFmt) {
          axis.axisLabel = Object.assign({}, axis.axisLabel, {
            formatter: function (value) { return formatLyValue(value, effectiveAxisFmt); }});
        }
      });
      var paletteColors = (Array.isArray(color) && color.length) ? color :
        ((Array.isArray(display.palette) && display.palette.length) ? display.palette : []);
      var swatchColor = function (index) {
        return paletteColors.length ? paletteColors[index % paletteColors.length] : null;
      };
      // A LONE bar series colours its bars PER CATEGORY (the established
      // look), so its legend offers one row per category -- each row carries
      // the exact colour of that category's bar as its swatch. Charts with
      // several bar series (Statistical Mean/Min/Max/Std Dev) keep ONE colour
      // per series so every bar matches the swatch on its own series row; a
      // dual-axis overlay line keeps series rows so its click-to-hide works.
      var barSeriesCount = 0;
      series.forEach(function (s) { if (s.type !== "line") barSeriesCount += 1; });
      var categoryLegend = isCategorical && barSeriesCount === 1 && categories.length > 0;
      var areaMode = String(display.area_mode || "").toLowerCase();
      var isStacked100 = areaMode === "stacked_area_100";
      var isStackedArea = areaMode === "stacked_area" || isStacked100 ||
        display.line_fill === "tonexty" || display.line_fill === "tonextx";
      var isAreaFill = areaMode === "area" || isStackedArea ||
        (display.line_fill && display.line_fill !== "none");
      var areaOpacity = Math.max(0.05, Math.min(1.0,
        Number(display.area_opacity == null ? 0.30 : display.area_opacity)));
      var areaGradient = display.area_gradient !== false;
      function hexToRgba(hex, alpha) {
        if (!hex || typeof hex !== "string") return "rgba(99,102,241," + alpha + ")";
        var c = hex.trim();
        if (c.indexOf("rgba") === 0 || c.indexOf("rgb") === 0) return c;
        if (c[0] === "#") c = c.slice(1);
        if (c.length === 3) c = c[0] + c[0] + c[1] + c[1] + c[2] + c[2];
        if (c.length !== 6) return hex;
        var r = parseInt(c.slice(0, 2), 16), g = parseInt(c.slice(2, 4), 16), b = parseInt(c.slice(4, 6), 16);
        if (!isFinite(r) || !isFinite(g) || !isFinite(b)) return hex;
        return "rgba(" + r + "," + g + "," + b + "," + alpha + ")";
      }
      var pctTotals = null;
      if (isStacked100 && categories.length) {
        pctTotals = Object.create(null);
        categories.forEach(function (c) { pctTotals[c] = 0; });
        series.forEach(function (s) {
          if (s.type !== "line" || Number(s.axis) === 1) return;
          (s.values || []).forEach(function (pair) {
            var v = cleanNumber(pair[1]);
            if (v !== null && isFinite(v)) {
              var k = String(pair[0] == null ? "" : pair[0]);
              pctTotals[k] = (pctTotals[k] || 0) + Math.abs(v);
            }
          });
        });
        var pY = Array.isArray(option.yAxis) ? option.yAxis[0] : option.yAxis;
        if (pY && pY.type === "value") {
          pY.min = 0;
          pY.max = 100;
          pY.axisLabel = Object.assign({}, pY.axisLabel, {
            formatter: function (v) { return Math.round(v) + "%"; }
          });
        }
      }
      option.series = series.map(function (s, i) {
        var lookup = Object.create(null);
        var seriesStyle = s.style || {};
        (s.values || []).forEach(function (pair) { lookup[String(pair[0])] = cleanNumber(pair[1]); });
        var isLine = s.type === "line";
        var isSecondaryAxis = Number(s.axis) === 1;
        var lineColor = seriesStyle.color || swatchColor(i);
        var axisLabelsVisible = isSecondaryAxis ?
          (display.secondary_show_value_labels !== undefined ? !!display.secondary_show_value_labels : labels.show !== false) :
          (display.primary_show_value_labels !== undefined ? !!display.primary_show_value_labels : labels.show !== false);
        var data = categories.map(function (category, pointIndex) {
          var value = lookup[category];
          if (isLine && isStacked100 && !isSecondaryAxis && value !== null && isFinite(value)) {
            var tot = pctTotals ? (pctTotals[category] || 0) : 0;
            value = tot > 0 ? Math.round((Math.abs(value) / tot) * 10000) / 100 : 0;
          }
          if (isLine && horizontal && dualXAxis) {
            return [cleanNumber(value), category];
          }
          if (!isCategorical) return value;
          var datum = {name: category, value: value};
          // Bars carry the colour their legend row promises: the category
          // swatch for a lone bar series, the series colour otherwise. Line
          // series keep their lineStyle colour instead.
          var datumColor = isLine ? null : categoryLegend ? swatchColor(pointIndex) :
            (seriesStyle.color || swatchColor(i));
          if (datumColor) datum.itemStyle = {color: datumColor};
          return datum;
        });
        var lineAreaStyle = undefined;
        if (isLine && isAreaFill && !isSecondaryAxis) {
          if (areaGradient && lineColor) {
            lineAreaStyle = {
              color: {
                type: "linear", x: 0, y: 0, x2: 0, y2: 1,
                colorStops: [
                  {offset: 0, color: hexToRgba(lineColor, areaOpacity)},
                  {offset: 1, color: hexToRgba(lineColor, Math.max(0.02, Math.round(areaOpacity * 0.12 * 100) / 100))}
                ]
              }
            };
          } else {
            lineAreaStyle = {color: lineColor || undefined, opacity: areaOpacity};
          }
        }
        var lineDash = seriesStyle.dash || display.line_style || "solid";
        return {id: s.id || "series-" + i, name: s.name || s.id || "Series " + (i + 1),
          type: isLine ? "line" : "bar", smooth: isLine && !!display.smooth,
          connectNulls: isLine ? !!display.connect_nulls : undefined,
          universalTransition: animEnabled,
          xAxisIndex: dualXAxis && isSecondaryAxis ? 1 : 0,
          yAxisIndex: dualYAxis && isSecondaryAxis ? 1 : 0,
          step: isLine && ["hv", "vh", "hvh", "vhv"].indexOf(display.line_shape) >= 0 ?
            (display.line_shape === "vh" || display.line_shape === "vhv" ? "end" :
              display.line_shape === "hvh" ? "middle" : "start") : undefined,
          showSymbol: isLine && display.markers !== false,
          symbolSize: isLine ? Number(display.marker_size || 6) : undefined,
          lineStyle: isLine ? {width: Number(display.line_width || 2),
            color: lineColor || undefined, type: lineDash} : undefined,
          areaStyle: lineAreaStyle,
          stack: !isLine && (display.bar_mode === "stack" || display.bar_mode === "relative") ?
            "lytrize-bars" : (isLine && isStackedArea && !isSecondaryAxis ? "lytrize-area" : undefined),
          // Bar Gap Compression (executive): narrow the empty space between
          // bars before shrinking bars themselves when categories are dense.
          barCategoryGap: (isCategorical || model.chart_type === "distribution") ?
            (function () {
              if (display.bar_gap != null) {
                return (Math.round(Math.max(0, Math.min(0.9, Number(display.bar_gap))) * 1000) / 10) + "%";
              }
              var slotPx = (horizontal ? estPlotH : estPlotW) / Math.max(1, categories.length);
              if (slotPx < 18) return "8%";
              if (slotPx < 28) return "14%";
              if (slotPx < 40 || isCompact) return "20%";
              return "28%";
            }()) : undefined,
          barGap: display.histogram_overlay || display.bar_mode === "overlay" ?
            "-100%" : undefined,
          itemStyle: isLine ? (lineColor ? {color: lineColor} : undefined) :
            (display.histogram_opacity !== undefined ? {opacity: Number(display.histogram_opacity)} :
              (display.bar_mode === "overlay" && display.bar_opacity !== undefined ? {opacity: Math.max(0.2, Math.min(1, Number(display.bar_opacity)))} : undefined)),
          barMaxWidth: (isCategorical || !isLine) ? 48 : undefined,
          labelLayout: series.length >= 3 ? {hideOverlap: true} : {hideOverlap: true, moveOverlap: "shiftY"},
          label: (function () {
            // Collision Detection & Min/Max/First/Last Priority: on crowded or
            // narrow charts, prioritize Min, Max, First, and Last values so
            // key insights stay crisp without overlapping labels.
            var baseLblSize = Number(labels.font_size || typography.value_label_size || 11);
            var effLblSize = isCompact ? Math.max(9, baseLblSize - (isTight ? 2 : 1)) : baseLblSize;
            var slotPx = (horizontal ? estPlotH : estPlotW) / Math.max(1, categories.length);
            // Horizontal bars place each label on its own row to the right of
            // the bar, so scale font size down to fit tight rows before
            // suppressing labels with Min/Max/First/Last priority.
            var tightHorizLabel = horizontal && slotPx < effLblSize + 2;
            if (tightHorizLabel) {
              effLblSize = Math.max(8, Math.min(effLblSize, Math.floor(slotPx) - 1));
            }
            var minLabelSlot = horizontal ? 9 : 46;
            var crowdedLabels = responsiveOn && categories.length > 4 && (
              (!horizontal && isTight) ||
              slotPx < minLabelSlot ||
              (!horizontal && series.length >= 2 && width < 440)
            );
            var priorityIdx = null;
            if (crowdedLabels) {
              var firstIdx = -1, lastIdx = -1, minIdx = -1, maxIdx = -1;
              var minVal = Infinity, maxVal = -Infinity;
              for (var di = 0; di < data.length; di++) {
                var rawD = data[di];
                var dv = (rawD && typeof rawD === "object") ? (Array.isArray(rawD) ? rawD[0] : rawD.value) : rawD;
                var dn = dv == null ? NaN : Number(dv);
                if (!isFinite(dn)) continue;
                if (firstIdx < 0) firstIdx = di;
                lastIdx = di;
                if (dn < minVal) { minVal = dn; minIdx = di; }
                if (dn > maxVal) { maxVal = dn; maxIdx = di; }
              }
              priorityIdx = Object.create(null);
              if (firstIdx >= 0) priorityIdx[firstIdx] = true;
              if (lastIdx >= 0) priorityIdx[lastIdx] = true;
              if (minIdx >= 0) priorityIdx[minIdx] = true;
              if (maxIdx >= 0) priorityIdx[maxIdx] = true;
            }
            return {
              show: axisLabelsVisible && !isUltraCompact,
              position: (labels.position || layout.label_position) === "inside" ? "inside" :
                ((labels.position || layout.label_position) === "outside" ?
                  (horizontal ? "right" : "top") : ((labels.position || layout.label_position) || "top")),
              color: valueLabelColor,
              fontSize: effLblSize,
              lineHeight: tightHorizLabel ? effLblSize : undefined,
              padding: tightHorizLabel ? 0 : undefined,
              fontFamily: String(typography.family || "Inter"),
              fontWeight: String(typography.font_style || "Normal").toLowerCase().indexOf("bold") >= 0 ? 700 : 400,
              fontStyle: String(typography.font_style || "Normal").toLowerCase().indexOf("italic") >= 0 ? "italic" : "normal",
              formatter: function (params) {
                if (priorityIdx && typeof params.dataIndex === "number" && !priorityIdx[params.dataIndex]) {
                  return "";
                }
                var value = Array.isArray(params.value)
                  ? (horizontal ? params.value[0] : params.value[1])
                  : (params.value && typeof params.value === "object" ? params.value.value : params.value);
                if (value == null) return "";
                var n = Number(value);
                if (isFinite(n) && n === 0) return "";
                if (isLine && isStacked100 && !isSecondaryAxis && isFinite(n)) {
                  return n.toFixed(1).replace(/\.0$/, "") + "%";
                }
                return isFinite(n) ? formatLyValue(n, labelNumberFormat) : String(value);
              }
            };
          }()),
          data: data};
      });
      if (option.legend) {
        if (categoryLegend) {
          // One row per category, in the axis's legend_order, each swatch the
          // exact colour that category's bar uses; a dual-axis overlay line
          // appends its series row so its colour and click-to-hide survive.
          var legendRows = orderedNames(categories, layout.legend_order).map(function (category) {
            var row = {name: category};
            var catIdx = catIndexMap[category];
            var swatch = swatchColor(catIdx !== undefined ? catIdx : 0);
            if (swatch) row.itemStyle = {color: swatch};
            return row;
          });
          series.forEach(function (s, i) {
            if (s.type !== "line") return;
            var lineRow = {name: String(s.name || s.id || "Series " + (i + 1))};
            var lineSwatch = (s.style || {}).color || swatchColor(i);
            if (lineSwatch) lineRow.itemStyle = {color: lineSwatch};
            legendRows.push(lineRow);
          });
          option.legend.data = legendRows;
        } else {
          var names = series.map(function (s, i) { return String(s.name || s.id || "Series " + (i + 1)); });
          option.legend.data = orderedNames(names, layout.legend_order);
        }
      }
    }

    if (secondaryNotice) {
      // Reserve a band for the notice instead of painting over the plot: the
      // first version sat on top of the right-hand axis ticks and hid the very
      // scale it was describing. The band is added to BOTH the grid top and
      // the notification's own top, so the chart shrinks by exactly the room
      // the sentence needs.
      var noticeBand = 26;
      if (option.grid && typeof option.grid.top === "number") {
        option.grid.top += noticeBand;
      }
      if (typeof headerPx === "number" && option.grid && typeof option.grid.top !== "number") {
        option.grid.top = noticeBand;
      }
      pushGraphic(option, {id: "lytrize-secondary-notice", type: "text",
        right: 22, top: Math.max(2, (Number(option.grid && option.grid.top) || noticeBand) - noticeBand), z: 20, silent: true,
        style: {text: String(secondaryNotice),
          fill: "#f8fafc", backgroundColor: "rgba(15,23,42,.82)",
          width: Math.max(140, Math.min(360, width * 0.5)),
          overflow: "break", lineHeight: 15, padding: [4, 6],
          align: "right", font: "12px sans-serif"}});
    }
    // Axis titles belong centred on their axis. ECharts defaults
    // nameLocation to "end", which strands the x-axis title at the extreme
    // right edge (and clips it on single-axis charts) instead of centring
    // it under the axis line. The y-axis title had the same bug: it
    // rendered horizontally at the TOP of the axis line instead of centred
    // on it.
    //
    // containLabel only reserves room for the tick LABELS -- the centred
    // axis NAME is painted away from the axis line and needs its own slice
    // of the grid margin, otherwise it renders past the canvas edge and
    // clips (seen on the categorical bar live preview). Reserve label room
    // + nameGap + the title's font size whenever an axis title exists.
    var xAxisTitleSize = Number(typography && typography.axis_title_size || 12);
    [].concat(option.xAxis || []).forEach(function (axis) {
      if (axis && axis.name && !axis.nameLocation) {
        var xRot = Number((axis.axisLabel && axis.axisLabel.rotate) || 0);
        var rotExtra = xRot >= 45 ? 24 : (xRot >= 30 ? 16 : 0);
        axis.nameLocation = "middle";
        axis.nameGap = Number(axis.nameGap || (Math.max(28, xAxisTitleSize + 16) + rotExtra));
        var xPad = Math.min(48, xAxisTitleSize + 18 + rotExtra);
        if (option.grid && typeof option.grid === "object") {
          if (axis.position === "top") {
            if (typeof option.grid.top === "number") option.grid.top += xPad;
          } else if (typeof option.grid.bottom === "number") {
            option.grid.bottom += xPad;
          }
        }
      }
    });
    var yAxisTitleSize = Number(typography && typography.axis_title_size || 12);
    [].concat(option.yAxis || []).forEach(function (axis) {
      if (axis && axis.name && !axis.nameLocation) {
        var isRightY = (axis.position || "left") === "right";
        axis.nameLocation = "middle";
        if (axis.nameRotate === undefined || axis.nameRotate === null) {
          axis.nameRotate = isRightY ? -90 : 90;
        }
        axis.nameGap = Number(axis.nameGap || Math.max(46, yAxisTitleSize + 34));
        if (option.grid && typeof option.grid === "object") {
          var pad = Math.min(36, yAxisTitleSize + 18);
          if (isRightY) {
            if (typeof option.grid.right === "number") option.grid.right += pad;
          } else if (typeof option.grid.left === "number") {
            option.grid.left += pad;
          }
        }
      }
    });
    if (display.empty_message) {
      option.title = {text: String(display.empty_message), left: "center", top: "middle",
        textStyle: {fontSize: 13, color: display.text_color || "#8b93b5", fontWeight: 400}};
      option.series = [];
      option.xAxis = undefined;
      option.yAxis = undefined;
      option.legend = undefined;
      option.visualMap = undefined;
      option.calendar = undefined;
      option.geo = undefined;
      option.graphic = undefined;
      option.grid = undefined;
    }
    Object.keys(option).forEach(function (key) { if (option[key] === undefined) delete option[key]; });
    return option;
  }

  function satelliteTileWindow(chart, coordTarget, root, display) {
    // Recover the VISIBLE lon/lat window without ECharts' pixel→data API.
    // That API (convertFromPixel) returns the raw projected-plane coordinate
    // for custom projections, NOT lon/lat degrees -- feeding it into the old
    // tile maths placed every imagery tile at the far-east edge and left the
    // rest of the map unpainted ("satellite image glitch out" once zoomed).
    // The geo similarity transform is uniform scale + translation, so two
    // longitude probes pin it exactly: pixel = a·plane + t with t = pixel(0,0).
    var probes = null;
    if (chart && typeof chart.convertToPixel === "function" && coordTarget) {
      try {
        var p00 = chart.convertToPixel(coordTarget, [0, 0]);
        var p10 = chart.convertToPixel(coordTarget, [1, 0]);
        if (p00 && p10 && isFinite(p00[0]) && isFinite(p00[1]) &&
            isFinite(p10[0]) && isFinite(p10[1])) {
          var a = (p10[0] - p00[0]) * 180 / Math.PI;
          if (isFinite(a) && Math.abs(a) > 1e-6) probes = {p00: p00, perRadian: a};
        }
      } catch (_) { probes = null; }
    }
    var width = root && root.clientWidth || 600, height = root && root.clientHeight || 320;
    if (probes) {
      var perRadian = probes.perRadian, origin = probes.p00;
      function toLonLat(px, py) {
        var planeX = (px - origin[0]) / perRadian;
        var planeY = (py - origin[1]) / perRadian;
        var lon = planeX * 180 / Math.PI;
        var lat = (2 * Math.atan(Math.exp(-planeY)) - Math.PI / 2) * 180 / Math.PI;
        return [Math.max(-180, Math.min(180, lon)),
                Math.max(-85.05112878, Math.min(85.05112878, lat))];
      }
      var nw = toLonLat(0, 0), se = toLonLat(width, height);
      return {lonW: Math.min(nw[0], se[0]), lonE: Math.max(nw[0], se[0]),
              latN: Math.max(nw[1], se[1]), latS: Math.min(nw[1], se[1]),
              pxPerDeg: Math.abs(perRadian) * Math.PI / 180};
    }
    // Fallback when the chart cannot report its layout yet (very first frame):
    // estimate the window from the configured centre/zoom.
    var center = Array.isArray(display.map_center) ? display.map_center : [0, 0];
    var rootW = root && root.clientWidth || 600, rootH = root && root.clientHeight || 320;
    var zoom = effectiveFrameZoom(display, rootW, rootH, Number(display.map_zoom || 1));
    var halfW = 180 / zoom, halfH = halfW * (height / Math.max(1, width)) * 1.35;
    return {lonW: Math.max(-180, center[0] - halfW), lonE: Math.min(180, center[0] + halfW),
            latN: Math.min(85, center[1] + halfH), latS: Math.max(-85, center[1] - halfH),
            pxPerDeg: 0.92 * Math.min(width, height) * zoom / 360};
  }

  function satelliteTiles(win) {
    var level = Math.max(2, Math.min(13,
      Math.round(Math.log2(Math.max(1e-6, win.pxPerDeg) * 360 / 260))));
    function mercY(latDeg) {
      var phi = Math.max(-85.05112878, Math.min(85.05112878, latDeg)) * Math.PI / 180;
      return (1 - Math.asinh(Math.tan(phi)) / Math.PI) / 2;
    }
    function latOfTile(y, count) {
      return Math.atan(Math.sinh(Math.PI * (1 - 2 * y / count))) * 180 / Math.PI;
    }
    for (;;) {
      var count = Math.pow(2, level), spanDeg = 360 / count, tiles = [];
      var x0 = Math.max(0, Math.floor((win.lonW + 180) / spanDeg));
      var x1 = Math.min(count - 1, Math.floor((win.lonE + 180) / spanDeg));
      var y0 = Math.max(0, Math.floor(mercY(win.latN) * count));
      var y1 = Math.min(count - 1, Math.floor(mercY(win.latS) * count));
      for (var y = y0; y <= y1; y++) {
        for (var x = x0; x <= x1; x++) {
          tiles.push({x: x, y: y,
            west: x * spanDeg - 180, east: (x + 1) * spanDeg - 180,
            north: latOfTile(y, count), south: latOfTile(y + 1, count),
            url: "https://services.arcgisonline.com/ArcGIS/rest/services/" +
                 "World_Imagery/MapServer/tile/" + level + "/" + y + "/" + x});
        }
      }
      if (tiles.length <= 56 || level >= 13) return {level: level, tiles: tiles};
      level++;
    }
  }

  function satelliteTileSeries(sized) {
    // One custom geo series, rendered BY THE SAME PIPELINE that draws the
    // polygons and dots: the imagery therefore tracks every zoom/pan with no
    // screen-space math, no georoam bookkeeping and no possible drift.
    return {
      id: "lytrize-satellite", name: "Satellite imagery", type: "custom",
      coordinateSystem: "geo", silent: true, animation: false, clip: true,
      z: 0,
      dimensions: ["west", "south", "east", "north", "url"],
      encode: {x: "west", y: "south"},
      renderItem: function (params, api) {
        var nw = api.coord([api.value(0), api.value(3)]);
        var se = api.coord([api.value(2), api.value(1)]);
        if (!nw || !se || !isFinite(nw[0]) || !isFinite(nw[1]) ||
            !isFinite(se[0]) || !isFinite(se[1])) return;
        var x = Math.min(nw[0], se[0]), y = Math.min(nw[1], se[1]);
        var width = Math.abs(se[0] - nw[0]), height = Math.abs(se[1] - nw[1]);
        if (width <= 0 || height <= 0) return;
        return {type: "image", silent: true,
          shape: {x: x, y: y, width: width, height: height},
          style: {image: api.value(4)}};
      },
      data: sized.tiles.map(function (tile) {
        return [tile.west, tile.south, tile.east, tile.north, tile.url];
      }),
    };
  }

  function applySatelliteBasemap(chart, model, root) {
    if (!model || model.chart_type !== "map_plot") return;
    var display = (model && model.display) || {};
    var active = String(display.map_basemap || "").toLowerCase() === "satellite";
    var ops = [];
    var prevIds = Array.isArray(chart && chart.__lytrizeTileIds) ? chart.__lytrizeTileIds : [];

    if (!active) {
      // Style changed away from satellite (e.g. Local boundaries Dark/Light):
      // remove every old raster tile + Esri attribution immediately so imagery
      // never bleeds behind vector boundaries.
      if (prevIds.length) {
        prevIds.forEach(function (id) { ops.push({id: id, $action: "remove"}); });
      }
      if (chart && chart.__lytrizeAttrShown) {
        ops.push({id: "lytrize-imagery-attribution", $action: "remove"});
        chart.__lytrizeAttrShown = false;
      }
      if (chart) {
        chart.__lytrizeTileIds = [];
        chart.__lytrizeTileSig = "";
      }
    } else if (chart && root && typeof chart.convertToPixel === "function") {
      var state = chart.getOption() || {};
      var series = state.series || [];
      var mapSeriesIndex = -1;
      for (var i = 0; i < series.length; i++) {
        if (series[i] && series[i].type === "map") { mapSeriesIndex = i; break; }
      }
      var geoComponent = state.geo && (Array.isArray(state.geo) ? state.geo[0] : state.geo);
      var hasGeo = !!(geoComponent && (geoComponent.map || geoComponent.id));
      var coordTarget = hasGeo ? {geoIndex: 0}
        : (mapSeriesIndex >= 0 ? {seriesIndex: mapSeriesIndex} : null);
      var win = coordTarget ? satelliteTileWindow(chart, coordTarget, root, display) : null;
      var tileIds = [];
      if (win) {
        var sized = satelliteTiles(win);
        if (hasGeo || mapSeriesIndex >= 0) {
          var level = sized.level;
          var sigParts = [String(level)];
          var images = [];
          for (var t = 0; t < sized.tiles.length; t++) {
            var tile = sized.tiles[t];
            try {
              var pNw = chart.convertToPixel(coordTarget, [tile.west, tile.north]);
              var pSe = chart.convertToPixel(coordTarget, [tile.east, tile.south]);
              if (!pNw || !pSe || !isFinite(pNw[0]) || !isFinite(pNw[1]) ||
                  !isFinite(pSe[0]) || !isFinite(pSe[1])) continue;
              var imgX = Math.round(Math.min(pNw[0], pSe[0])), imgY = Math.round(Math.min(pNw[1], pSe[1]));
              var imgW = Math.ceil(Math.abs(pSe[0] - pNw[0])) + 1, imgH = Math.ceil(Math.abs(pSe[1] - pNw[1])) + 1;
              if (imgW <= 1 || imgH <= 1) continue;
              var tileId = "lytrize-satellite-" + level + "-" + tile.x + "-" + tile.y;
              tileIds.push(tileId);
              sigParts.push(tileId + ":" + imgX + "," + imgY + "," + imgW + "," + imgH);
              images.push({id: tileId, type: "image", silent: true, z: 0,
                style: {image: tile.url, x: imgX, y: imgY, width: imgW, height: imgH}});
            } catch (tileErr) { /* skip this tile */ }
          }
          var nextTileSig = sigParts.join("|");
          if (nextTileSig !== chart.__lytrizeTileSig) {
            for (var p = 0; p < prevIds.length; p++) {
              if (tileIds.indexOf(prevIds[p]) < 0) ops.push({id: prevIds[p], $action: "remove"});
            }
            for (var m = 0; m < images.length; m++) ops.push(images[m]);
            chart.__lytrizeTileIds = tileIds;
            chart.__lytrizeTileSig = nextTileSig;
          }
        }
      }
      if (!chart.__lytrizeAttrShown) {
        ops.push({id: "lytrize-imagery-attribution", type: "text",
          right: 8, bottom: 5, z: 20, silent: true,
          style: {text: "Powered by Esri | Imagery \u00a9 Esri, Maxar, Earthstar Geographics, and the GIS User Community",
            fill: "#fff", backgroundColor: "rgba(0,0,0,.65)", padding: [3, 5],
            font: "11px sans-serif"}});
        chart.__lytrizeAttrShown = true;
      }
    }
    var mapNoticeText = [display.map_notice, display.map_diagnostics_notice]
      .filter(function (s) { return s && String(s).trim(); }).join(" · ");
    if (mapNoticeText) {
      var isDarkPill = String(display.map_theme || "").toLowerCase() === "dark" ||
        String(display.map_basemap || "").toLowerCase() === "satellite";
      var cwAvail = 460;
      try {
        var cw = chart && chart.getWidth ? chart.getWidth() : 0;
        if (cw) cwAvail = Math.max(160, Math.min(460, cw - 32));
      } catch (e) { /* fall through */ }
      var noticeStyle = {
        text: mapNoticeText,
        fill: isDarkPill ? "#f1f5f9" : "#334155",
        backgroundColor: isDarkPill ? "rgba(15,23,42,0.84)" : "rgba(255,255,255,0.92)",
        borderColor: isDarkPill ? "rgba(148,163,184,0.35)" : "rgba(148,163,184,0.55)",
        borderWidth: 1,
        borderRadius: 6,
        lineHeight: 15,
        padding: [4, 9],
        font: "11px sans-serif"
      };
      if (mapNoticeText.length > 68 || cwAvail < 360) {
        noticeStyle.width = cwAvail;
        noticeStyle.overflow = "break";
      }
      ops.push({id: "lytrize-map-notice", type: "text", left: 10, bottom: 8,
        z: 20, silent: true, style: noticeStyle});
    } else if (chart && chart.__lytrizeNoticeShown) {
      ops.push({id: "lytrize-map-notice", $action: "remove"});
      chart.__lytrizeNoticeShown = false;
    }
    if (mapNoticeText && chart) chart.__lytrizeNoticeShown = true;
    if (chart && typeof chart.setOption === "function" && ops.length) {
      try {
        // Single batched graphic update: avoids 3 separate canvas repaints per pan/zoom.
        chart.setOption({graphic: ops}, {lazyUpdate: true});
      } catch (e) {
        log.error("Lytrize ECharts adapter: setOption failed: " + e);
      }
    }
  }

  global.LytrizeEChartsAdapter = {buildOption: buildOption, escapeHtml: escapeHtml,
    formatLyValue: formatLyValue,
    applySatelliteBasemap: applySatelliteBasemap};
})(window);
