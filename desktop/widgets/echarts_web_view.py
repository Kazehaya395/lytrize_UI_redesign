"""Offline Qt WebEngine host for renderer-neutral Lytrize ChartModels."""

from __future__ import annotations

from collections import OrderedDict
import json
import logging
from pathlib import Path
import threading
from typing import Optional

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtWidgets import QWidget, QVBoxLayout, QLabel

from modules.chart_model import validate_chart_model

log = logging.getLogger(__name__)

_HOST_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'self' file: qrc:; script-src 'self' file: qrc: 'unsafe-inline'; worker-src 'self' blob:; connect-src 'self' file: blob: data:<!--LYTRIZE_SAT_SRC-->; style-src 'self' 'unsafe-inline' file:; img-src file: data: blob:<!--LYTRIZE_SAT_SRC-->; font-src file: data:;">
<style><!--LYTRIZE_FONT_FACES-->
html,body,#lytrize-chart{width:100%;height:100%;margin:0;overflow:hidden;background:transparent}
body{font-family:Inter,'Noto Sans','Noto Emoji',sans-serif}
</style>
<link rel="stylesheet" href="../maplibre/maplibre-gl.css">
<script src="echarts.min.js"></script><script src="lytrize_adapter.js"></script><script src="lytrize_map_3d.js"></script><script src="../maplibre/maplibre-gl.js"></script><script src="lytrize_map_gl.js"></script>
</head><body><div id="lytrize-chart" role="img" aria-label="Interactive chart"></div>
<script>
(function(){
  let chart=null, model=null, renderer=null, activeThemeMode=null, resizeTimer=0, drawRevision=0;
  let lastW=0, lastH=0, lastStructSig='', hasPainted=false;
  function legendClickModeOf(m){
    const l=((m&&m.recipe&&m.recipe.layout)||{}), lg=((m&&m.display&&m.display.legend)||{});
    const raw=String(l.legend_itemclick||'').toLowerCase();
    if(lg.click===false||raw==='false'||raw==='none') return 'none';
    if(lg.click==='single'||raw==='toggleothers'||raw==='single') return 'toggleothers';
    return 'toggle';
  }
  function structSigOf(m){
    const d=(m&&m.display)||{}, dt=(m&&m.data)||{}, mp=(dt.map)||{};
    const ser=(dt.series||[]).map(function(s){return String(s.type||'')+':'+String(s.axis||0);}).join(',');
    return [m&&m.chart_type||'',d.orientation||'',d.dual_axis?1:0,d.dual_axis_orientation||'',d.x_title||'',d.y_title||'',d.x2_title||'',d.y2_title||'',d.map_visualization||'',mp.id||'',d.map_basemap||'',d.map_theme||'',d.map_projection||'',d.map_scope||'',d.donut?1:0,d.donut_center_total?1:0,d.center_total_agg||'',d.colorbar_position||'',d.colorbar_orientation||'',d.colorbar_title||'',legendClickModeOf(m),ser].join('|');
  }
  let mapLoadFailed=false;
  const pendingMaps={};
  const root=document.getElementById('lytrize-chart');
  // Boundary assets up to ~24 MB are registered inline by the host page
  // (synchronous registerMap) rather than fetched here: a multi-megabyte
  // local-file fetch can stall or fail silently in Qt WebEngine, leaving the
  // map canvas blank. The fetch path stays as a fallback for assets the host
  // did not inline (e.g. a future larger asset).
  function ensureMap(asset){
    const mapInfo={
      'countries-50m':{id:'lytrize_ne_countries_50m',legacy:'lytrize_ne_countries_110m',path:'maps/natural-earth/countries-50m.geojson'},
      'admin1-10m':{id:'lytrize_ne_admin1_10m',legacy:'lytrize_ne_admin1_50m',path:'maps/natural-earth/admin1-10m.geojson'},
      'countries-110m':{id:'lytrize_ne_countries_110m',legacy:'lytrize_ne_countries_50m',path:'maps/natural-earth/countries-50m.geojson'},
      'admin1-50m':{id:'lytrize_ne_admin1_50m',legacy:'lytrize_ne_admin1_10m',path:'maps/natural-earth/admin1-10m.geojson'}
    }[asset];
    if(!mapInfo) return Promise.reject(new Error('Unknown offline map asset'));
    if(echarts.getMap(mapInfo.id)) return Promise.resolve(mapInfo.id);
    if(pendingMaps[mapInfo.id]) return pendingMaps[mapInfo.id];
    pendingMaps[mapInfo.id]=fetch(mapInfo.path).then(function(response){
      if(!response.ok) throw new Error('Could not read local boundary data');
      return response.json();
    }).then(function(geojson){
      echarts.registerMap(mapInfo.id,{geoJSON:geojson});
      if(mapInfo.legacy) echarts.registerMap(mapInfo.legacy,{geoJSON:geojson});
      return mapInfo.id;
    }).finally(function(){delete pendingMaps[mapInfo.id];});
    return pendingMaps[mapInfo.id];
  }
  function drawOption(revision){
    if(revision!==drawRevision || !window.echarts || !window.LytrizeEChartsAdapter || !model) return;
    if(mapLoadFailed){root.textContent='';root.style.padding='';root.style.color='';root.style.whiteSpace='';mapLoadFailed=false;}
    const w=root.clientWidth, h=root.clientHeight;
    if(!w || !h) return;
    const prevW = lastW, prevH = lastH;
    lastW = w; lastH = h;
    const mapView=String((model.display&&model.display.map_visualization)||'').toLowerCase();
    if(model.chart_type==='map_plot' && window.LytrizeGLMap && window.LytrizeGLMap.shouldUseGL(model)){
      const map=model.data&&model.data.map&&model.data.map.id ? echarts.getMap(model.data.map.id) : null;
      const geo=(map&&(map.geoJSON||map.geoJson||map))||(model.data&&model.data.map&&model.data.map.custom_geojson)||{type:'FeatureCollection',features:[]};
      if(chart){chart.dispose();chart=null;hasPainted=false;lastStructSig='';}
      const prev3d=root.querySelector('canvas.lytrize-map-3d');
      if(prev3d){prev3d.remove();const t=root.querySelector('.lytrize-map-3d-tip');if(t)t.remove();}
      if(window.LytrizeGLMap.render(root,model,geo)){
        renderer='mapgl';
        activeThemeMode=String((model.display&&model.display.theme_mode)||'light');
        return;
      }
    }
    if(window.LytrizeGLMap) window.LytrizeGLMap.dispose(root);
    if(mapView==='globe'||mapView==='extruded'){
      if(chart){chart.dispose();chart=null;hasPainted=false;lastStructSig='';}
      renderer='map3d';activeThemeMode=String((model.display&&model.display.theme_mode)||'light');
      const oldCanvas=root.querySelector('canvas.lytrize-map-3d');
      const oldTip=root.querySelector('.lytrize-map-3d-tip');
      if(oldCanvas&&oldCanvas.__lyMode!==mapView){oldCanvas.remove();if(oldTip)oldTip.remove();}
      const map=echarts.getMap(model.data.map.id);
      if(!window.Lytrize3DMap||!map){root.textContent='3D map renderer or local boundary asset is unavailable.';return;}
      try{
        window.Lytrize3DMap.render(root,model,map.geoJSON||map.geoJson||map);
      }catch(error){
        root.textContent='3D map could not be rendered: '+String(error&&error.message||error);
        root.style.color='#fca5a5';
        root.style.padding='16px';
        root.style.whiteSpace='pre-wrap';
      }
      return;
    }
    const previous3d=root.querySelector('canvas.lytrize-map-3d');
    if(previous3d){previous3d.remove();const tip=root.querySelector('.lytrize-map-3d-tip');if(tip)tip.remove();}
    const isMapOr3D = model.chart_type === 'map_plot';
    const requested = (!isMapOr3D && model.display && model.display.renderer === 'svg') ? 'svg' : 'canvas';
    const themeMode = String((model.display && model.display.theme_mode) || 'light').toLowerCase();
    if(chart && (renderer!==requested || activeThemeMode!==themeMode)){chart.dispose();chart=null;hasPainted=false;lastStructSig='';}
    if(!chart){const initOpts={renderer:requested};chart=echarts.init(root,null,initOpts);renderer=requested;activeThemeMode=themeMode;hasPainted=false;lastStructSig='';}
    const nextSig = structSigOf(model);
    const canMerge = hasPainted && lastStructSig === nextSig;
    try{
      chart.setOption(window.LytrizeEChartsAdapter.buildOption(model,w,h,root),
                      canMerge ? {notMerge:false,replaceMerge:['series','graphic'],lazyUpdate:true} : {notMerge:true,lazyUpdate:false});
      if(!hasPainted || w !== prevW || h !== prevH){
        chart.resize({width:w,height:h});
      }
      hasPainted = true;
      lastStructSig = nextSig;
      window.LytrizeEChartsAdapter.applySatelliteBasemap(chart,model,root);
    }catch(error){
      // Never leave a silent blank canvas: put the real failure on screen
      // so it can be reported instead of guessed at.
      mapLoadFailed=true;
      root.textContent='Chart could not be rendered: '+String(error&&error.message||error);
      root.style.color='#fca5a5';
      root.style.padding='16px';
      root.style.whiteSpace='pre-wrap';
      return;
    }
    if(!chart.__lytrizeLegendClickBound){
      chart.__lytrizeLegendClickBound=true;
      chart.on('legendselectchanged',function(params){
        if(!model || legendClickModeOf(model)!=='toggleothers') return;
        const clicked=params&&params.name;
        const sel=(params&&params.selected)||{};
        const names=Object.keys(sel);
        if(!clicked || names.length<2) return;
        const othersVisible=names.some(function(n){return n!==clicked && sel[n]!==false;});
        const nextSel={};
        if(othersVisible){
          names.forEach(function(n){nextSel[n]=(n===clicked);});
        }else{
          names.forEach(function(n){nextSel[n]=true;});
        }
        chart.setOption({legend:{selected:nextSel}},false);
      });
    }
    if(!chart.__lytrizeMapRoamBound){
      chart.__lytrizeMapRoamBound=true;
      chart.on('georoam',function(){
        if(chart.__lytrizeMapRaf)cancelAnimationFrame(chart.__lytrizeMapRaf);
        chart.__lytrizeMapRaf=requestAnimationFrame(function(){
          chart.__lytrizeMapRaf=0;
          clearTimeout(chart.__lytrizeMapTimer);
          chart.__lytrizeMapTimer=setTimeout(function(){
            if(model)window.LytrizeEChartsAdapter.applySatelliteBasemap(chart,model,root);
          },45);
        });
      });
    }
  }
  function draw(){
    if(!window.echarts || !window.LytrizeEChartsAdapter || !model) return;
    const revision=++drawRevision;
    const mapMeta=model.data&&model.data.map;
    const asset=mapMeta&&mapMeta.asset;
    if(model.chart_type==='map_plot' && asset==='custom-geojson' && mapMeta.custom_geojson && mapMeta.id){
      if(!echarts.getMap(mapMeta.id)) echarts.registerMap(mapMeta.id,{geoJSON:mapMeta.custom_geojson});
      drawOption(revision);
      return;
    }
    if((model.chart_type==='map_plot') && asset){
      ensureMap(asset).then(function(){drawOption(revision);}).catch(function(error){
        if(revision!==drawRevision) return;
        mapLoadFailed=true;
        root.textContent='Local map boundary data could not be loaded: '+String(error&&error.message||error);
        root.style.color='#fca5a5';
        root.style.padding='16px';
      });
      return;
    }
    drawOption(revision);
  }
  window.addEventListener('error',function(event){
    if(root.textContent) return;
    root.textContent='Chart error: '+String((event&&event.message)||'unknown script error');
    root.style.color='#fca5a5';
    root.style.padding='16px';
    root.style.whiteSpace='pre-wrap';
  });
  window.lytrizeSetChartModel=function(next){model=next;draw();};
  window.lytrizeResizeOrDraw=function(){
    if(!model) return;
    const cw=root.clientWidth, ch=root.clientHeight;
    if(!cw || !ch) return;
    if(!hasPainted){ draw(); return; }
    if(cw!==lastW || ch!==lastH){
      if(chart){ try{ chart.resize({width:cw,height:ch}); }catch(e){} }
      clearTimeout(resizeTimer); resizeTimer=setTimeout(draw, 100);
    }
  };
  window.lytrizeDispose=function(){if(window.LytrizeGLMap)window.LytrizeGLMap.dispose(root);if(chart){chart.dispose();chart=null;}renderer=null;model=null;hasPainted=false;lastStructSig='';};
  new ResizeObserver(function(){
    const cw = root.clientWidth, ch = root.clientHeight;
    if (cw === lastW && ch === lastH) return;
    /* Paint at the new size immediately (cheap), but rebuild the option only
     * once the size settles. A full buildOption+setOption(notMerge) per 50ms
     * tick is what made canvas drag/resize feel laggy. */
    if (chart) { try { chart.resize({width: cw, height: ch}); } catch (e) {} }
    clearTimeout(resizeTimer);resizeTimer=setTimeout(draw, 250);
  }).observe(root);
  document.fonts&&document.fonts.ready.then(draw);
  window.addEventListener('beforeunload',window.lytrizeDispose);
})();
</script></body></html>"""


# Canonical offline boundary assets plus the legacy keys that saved sessions
# may carry. The register script registers EACH asset under its current id
# and the legacy id, so an old model's ``model.data.map.id`` still resolves.
_MAP_ASSETS = {
    "countries-50m": ("countries-50m.geojson",
                      ("lytrize_ne_countries_50m", "lytrize_ne_countries_110m")),
    "admin1-10m": ("admin1-10m.geojson",
                   ("lytrize_ne_admin1_10m", "lytrize_ne_admin1_50m")),
    "countries-110m": ("countries-110m.geojson",
                       ("lytrize_ne_countries_50m", "lytrize_ne_countries_110m")),
    "admin1-50m": ("admin1-50m.geojson",
                   ("lytrize_ne_admin1_10m", "lytrize_ne_admin1_50m")),
}
_MAX_MAP_CACHE = 2
_map_register_cache: OrderedDict[str, str] = OrderedDict()
_map_register_lock = threading.Lock()


def _local_map_register_js(asset: str):
    """Inline ``registerMap`` script for *asset*, or None when the file is absent.

    The analysis preview registers the bundled GeoJSON synchronously instead
    of fetch()-ing it: a local file fetch from this document is blocked or
    hangs in Qt WebEngine, which left the map canvas silently blank. The
    assets are read from disk here and injected once per asset per page.
    """
    with _map_register_lock:
        if asset in _map_register_cache:
            _map_register_cache.move_to_end(asset)
            return _map_register_cache[asset]
    entry = _MAP_ASSETS.get(asset)
    if not entry:
        return None
    filename, ids = entry
    path = echarts_asset_dir() / "maps" / "natural-earth" / filename
    try:
        geojson = path.read_text(encoding="utf-8")
    except OSError:
        log.warning("offline map asset missing: %s", path)
        return None
    payload = json.dumps(geojson)  # string literal; JSON.parse at runtime
    id_list = json.dumps(list(ids))
    script = ("(function(){var geo=JSON.parse(" + payload + ");"
              "var ids=" + id_list + ";"
              "for(var i=0;i<ids.length;i++){echarts.registerMap(ids[i],{geoJSON:geo});}"
              "return true;})()")
    with _map_register_lock:
        _map_register_cache[asset] = script
        _map_register_cache.move_to_end(asset)
        while len(_map_register_cache) > _MAX_MAP_CACHE:
            _map_register_cache.popitem(last=False)
    return script


def echarts_asset_dir() -> Path:
    """Return the shared vendored runtime path.

    Frozen builds resolve the extracted ``<bundle>/backend/assets/echarts``;
    the source tree keeps the repo-relative path. Never raises: a missing
    asset shows up as a failed chart, not as a broken import at startup.
    """
    try:
        from modules.runtime_paths import assets_root
        return assets_root() / "echarts"
    except Exception:  # backend not importable yet: keep the source-tree answer
        project_root = Path(__file__).resolve().parents[2]
        return project_root / "backend" / "assets" / "echarts"


class EChartsWebView(QWidget):
    """Render a ChartModel using the bundled ECharts runtime, fully offline.

    The host accepts semantic models only. It does not accept arbitrary HTML,
    JavaScript, or raw ECharts options from saved sessions.
    """

    render_error = Signal(str)

    def __init__(self, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._model: Optional[dict] = None
        self._loaded = False
        self._view = None
        self._web_view = None  # compatible size probe used by live chart settings
        self._fallback = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        asset_dir = echarts_asset_dir()
        required = (asset_dir / "echarts.min.js", asset_dir / "lytrize_adapter.js",
                    asset_dir / "lytrize_map_3d.js")
        missing = [path.name for path in required if not path.is_file()]
        try:
            from PySide6.QtWebEngineCore import QWebEngineSettings
            from PySide6.QtWebEngineWidgets import QWebEngineView
        except Exception as exc:
            missing.append(f"Qt WebEngine unavailable ({exc})")
        else:
            if not missing:
                try:
                    from font_bundle import font_face_css
                    font_css = font_face_css()
                except Exception as exc:
                    log.debug("Bundled font CSS unavailable: %s", exc)
                    font_css = ""
                self._view = QWebEngineView(self)
                self._web_view = self._view
                self._view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
                self._view.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
                self._view.page().setBackgroundColor(Qt.GlobalColor.transparent)
                settings = self._view.settings()
                web_attr = QWebEngineSettings.WebAttribute
                settings.setAttribute(
                    web_attr.LocalContentCanAccessFileUrls,
                    True,
                )
                # Remote access is enabled only for a chart that explicitly
                # selects the online satellite imagery basemap.
                settings.setAttribute(
                    web_attr.LocalContentCanAccessRemoteUrls,
                    False,
                )
                if hasattr(web_attr, "WebGLEnabled"):
                    settings.setAttribute(web_attr.WebGLEnabled, True)
                if hasattr(web_attr, "Accelerated2dCanvasEnabled"):
                    settings.setAttribute(web_attr.Accelerated2dCanvasEnabled, True)
                page = self._view.page()
                if hasattr(page, "renderProcessTerminated"):
                    page.renderProcessTerminated.connect(self._on_render_process_terminated)
                elif hasattr(self._view, "renderProcessTerminated"):
                    self._view.renderProcessTerminated.connect(self._on_render_process_terminated)
                self._view.loadFinished.connect(self._on_loaded)
                layout.addWidget(self._view)
                base = QUrl.fromLocalFile(str(asset_dir.resolve()) + "/")
                self._font_css = font_css
                self._base_url = base
                self._allow_satellite = False
                self._view.setHtml(self._build_host_html(False), base)

        self._registered_assets = set()
        if self._view is None:
            self._fallback = QLabel(
                "ECharts renderer unavailable: " + ", ".join(missing), self
            )
            self._fallback.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._fallback.setWordWrap(True)
            layout.addWidget(self._fallback)

    def set_chart_model(self, model: dict) -> None:
        """Validate and render a new model without reloading the WebEngine page."""
        try:
            self._model = validate_chart_model(model)
            self._sync_theme_mode()
        except Exception as exc:
            self.render_error.emit(str(exc))
            return
        if self._view is not None:
            online_imagery = (
                self._model.get("chart_type") == "map_plot" and
                str((self._model.get("display") or {}).get("map_basemap", "")) == "satellite")
            try:
                from PySide6.QtWebEngineCore import QWebEngineSettings
                self._view.settings().setAttribute(
                    QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls,
                    bool(online_imagery),
                )
            except Exception:
                log.debug("could not update online map permission", exc_info=True)
            if bool(online_imagery) != bool(getattr(self, "_allow_satellite", False)):
                self._allow_satellite = bool(online_imagery)
                self._loaded = False
                self._registered_assets.clear()
                self._view.setHtml(self._build_host_html(self._allow_satellite), self._base_url)
                return
        self._push_model()

    def _build_host_html(self, allow_satellite: bool = False) -> str:
        """Build the Visual Lab host HTML with strict offline CSP unless satellite imagery is active."""
        sat_src = " https://services.arcgisonline.com" if allow_satellite else ""
        return (
            _HOST_HTML
            .replace("<!--LYTRIZE_FONT_FACES-->", getattr(self, "_font_css", ""))
            .replace("<!--LYTRIZE_SAT_SRC-->", sat_src)
        )

    def clear(self) -> None:
        """Clear the widget."""
        self._model = None
        if self._view is not None and self._loaded:
            self._view.page().runJavaScript("window.lytrizeDispose && window.lytrizeDispose()")

    def apply_theme(self) -> None:
        """Re-apply the semantic model after the application theme changes."""
        self._sync_theme_mode()
        self._push_model()

    def _sync_theme_mode(self) -> None:
        """Synchronize theme mode."""
        if not self._model:
            return
        try:
            from desktop.theme import current_mode
            mode = current_mode()
        except Exception:
            mode = "dark"
        display = dict(self._model.get("display") or {})
        display["theme_mode"] = mode
        self._model["display"] = display

    def _on_render_process_terminated(self, status, exit_code: int) -> None:
        """Log abnormal WebEngine render crashes and notify the GPU crash-loop guard."""
        is_normal = False
        try:
            from PySide6.QtWebEngineCore import QWebEnginePage
            norm = getattr(
                getattr(QWebEnginePage, "RenderProcessTerminationStatus", None),
                "NormalTerminationStatus",
                None,
            )
            if norm is not None and status == norm:
                is_normal = True
        except Exception:
            pass
        if not is_normal and "normal" in str(status).lower():
            is_normal = True
        if is_normal:
            return
        log.warning(
            "QtWebEngine render process terminated abnormally (status=%s, exit_code=%s)",
            status,
            exit_code,
        )
        try:
            from desktop.gpu_bootstrap import record_gpu_crash
            record_gpu_crash(f"render_process_terminated:{status}:{exit_code}")
        except Exception:
            log.debug("gpu_bootstrap.record_gpu_crash failed", exc_info=True)

    def _on_loaded(self, ok: bool) -> None:
        """Handle the loaded event."""
        self._loaded = bool(ok)
        if not ok:
            self.render_error.emit("The local ECharts page could not be loaded")
            return
        self._push_model()

    def _push_model(self) -> None:
        """Perform push model."""
        if self._view is None or not self._loaded or self._model is None:
            return
        asset = None
        if self._model.get("chart_type") == "map_plot":
            asset = ((self._model.get("data") or {}).get("map") or {}).get("asset")
        if asset and asset not in getattr(self, "_registered_assets", set()):
            script = _local_map_register_js(asset)
            if script is not None:
                # Registered once per page lifetime; chain the model push so
                # the geo layer can resolve on the very first draw.
                self._registered_assets = getattr(self, "_registered_assets", set()) | {asset}
                self._view.page().runJavaScript(script, self._on_map_registered)
                return
        self._send_model()

    def _on_map_registered(self, ok) -> None:
        """Handle the map registered event."""
        self._send_model()

    def _send_model(self) -> None:
        """Perform send model."""
        if self._view is None or not self._loaded or self._model is None:
            return
        payload = json.dumps(self._model, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False)
        # A model title or label may contain markup-like text. Escaping the
        # script-closing sequence keeps the runJavaScript argument data-only.
        payload = (payload.replace("<", "\\u003c")
                   .replace("\u2028", "\\u2028")
                   .replace("\u2029", "\\u2029"))
        script = "window.lytrizeSetChartModel && window.lytrizeSetChartModel(" + payload + ")"
        self._view.page().runJavaScript(script, self._on_render_result)

    def _on_render_result(self, result) -> None:
        """Handle the render result event."""
        if isinstance(result, str) and result:
            self.render_error.emit(result)

    def ensure_painted(self) -> None:
        """Paint or resize the chart once the widget has real geometry."""
        if (self.isVisible() and self._view is not None
                and self._loaded and self._model is not None):
            self._view.page().runJavaScript(
                "window.lytrizeResizeOrDraw && window.lytrizeResizeOrDraw()"
            )

    def showEvent(self, event) -> None:  # noqa: N802
        """Handle widget show initialization."""
        super().showEvent(event)
        if self._view is not None and self._loaded and self._model is not None:
            QTimer.singleShot(0, self.ensure_painted)

    def closeEvent(self, event) -> None:  # noqa: N802
        """Handle widget close cleanup."""
        self.clear()
        super().closeEvent(event)
