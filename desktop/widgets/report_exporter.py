"""desktop/widgets/report_exporter.py -- Offscreen PNG & PDF report exporters.

Encapsulates offscreen ``QWebEngineView`` rendering for Board Canvas exports so
``dashboard_page.py`` stays focused on dashboard orchestration.

Both PNG and PDF share the exact same standalone HTML document produced by
``ExportWorker`` and wait for ECharts / MapLibre canvases to settle before
capturing, guaranteeing 1:1 visual parity with HTML exports:
- **PDF (``OffscreenPdfExporter``):** Fits each dashboard page (``1..N``) cleanly
  onto exactly **one** PDF page via proportional per-page fit scaling so no
  dashboard page splits across sheets or drops to one-chart-per-page.
- **PNG (``OffscreenPngExporter``):** Captures each dashboard page (``1..N``)
  individually at its tight full-canvas bounding box (with navigation tabs
  hidden) so every page exports as a crisp single-page dashboard image.
"""

from __future__ import annotations

import logging
import re
import os
import tempfile
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

log = logging.getLogger(__name__)

# Printable A4 dimensions in CSS pixels at 96 DPI with 10 mm margins on each side:
# Landscape: (297 - 20) mm = 277 mm ≈ 1047 px wide; (210 - 20) mm = 190 mm ≈ 718 px tall.
# Portrait:  (210 - 20) mm = 190 mm ≈ 718 px wide;  (297 - 20) mm = 277 mm ≈ 1047 px tall.
_A4_PRINT_BOX_PX = {
    "landscape": (1035, 706),
    "portrait": (706, 1035),
}

# One-shot JS predicate run against the offscreen export page. Returns "wait"
# until ECharts has initialized and sized every chart before PNG/PDF capture.
SETTLE_JS = (
    "(function(){try{"
    "if(!window.echarts){return 'wait';}"
    "var rs=document.querySelectorAll('.ly-page.on .chart');if(!rs.length){rs=document.querySelectorAll('.chart');}var maps=0;"
    "for(var i=0;i<rs.length;i++){"
    "if(!rs[i].clientWidth||!rs[i].clientHeight){return 'wait';}"
    "var isMap=!!(rs[i].querySelector('canvas.maplibregl-canvas,canvas.lytrize-map-3d'));"
    "if(isMap){maps++;continue;}"
    "var c=echarts.getInstanceByDom(rs[i]);"
    "if(!c){return 'wait';}"
    "c.resize();}"
    "return 'ok:'+maps;"
    "}catch(e){return 'ok:0';}})()"
)


def build_pre_print_fit_js(orientation: str = "Landscape") -> str:
    """Build JS that reveals all pages (1..N), resizes charts, and fits each
    ``.ly-page`` proportionally onto a single PDF page without splitting tiles.
    """
    key = "portrait" if str(orientation or "").lower().startswith("port") else "landscape"
    avail_w, avail_h = _A4_PRINT_BOX_PX[key]
    return (
        "(function(){try{"
        f"var availW={avail_w},availH={avail_h};"
        "var tabs=document.getElementById('ly-tabs');if(tabs){tabs.style.display='none';}"
        "var pages=document.querySelectorAll('.ly-page');"
        "for(var p=0;p<pages.length;p++){"
        "var pg=pages[p];"
        "pages[p].classList.add('on');pg.style.display='block';"
        "pg.style.zoom='1';pg.style.transform='';"
        "var mh=parseInt(pg.getAttribute('data-min-height')||'0',10);"
        "if(mh>0){pg.style.minHeight=mh+'px';}"
        "}"
        "var cs=document.querySelectorAll('.chart');"
        "for(var i=0;i<cs.length;i++){"
        "var root=cs[i];var w=root.clientWidth||0,h=root.clientHeight||0;"
        "if(!w||!h||!window.echarts)continue;"
        "var inst=echarts.getInstanceByDom(root);"
        "if(!inst)continue;"
        "if(inst.__lytrizeModel&&window.LytrizeEChartsAdapter){"
        "try{inst.setOption(window.LytrizeEChartsAdapter.buildOption(inst.__lytrizeModel,w,h,root),"
        "{notMerge:true,lazyUpdate:false});}catch(_e){}}"
        "try{inst.resize({width:w,height:h});}catch(_e){}"
        "}"
        "for(var p=0;p<pages.length;p++){"
        "var pg=pages[p];"
        "var pr=pg.getBoundingClientRect();"
        "var maxR=pg.scrollWidth||pg.clientWidth||availW;"
        "var maxB=Math.max(pg.scrollHeight||0,parseInt(pg.getAttribute('data-min-height')||'0',10));"
        "var tiles=pg.querySelectorAll('.tile,.card,.kpi-card,.slicer-card,.story-card,.title-card');"
        "for(var t=0;t<tiles.length;t++){"
        "var tr=tiles[t].getBoundingClientRect();"
        "if(tr.width>0&&tr.height>0){"
        "maxR=Math.max(maxR,Math.ceil(tr.right-pr.left)+12);"
        "maxB=Math.max(maxB,Math.ceil(tr.bottom-pr.top)+12);"
        "}}"
        "maxR=Math.max(320,maxR);maxB=Math.max(240,maxB);"
        "var scale=Math.min(1.0,availW/maxR,availH/maxB);"
        "pg.style.width=maxR+'px';"
        "pg.style.height=maxB+'px';"
        "pg.style.overflow='hidden';"
        "pg.style.zoom=String(Math.max(0.25,Math.min(1.0,scale)));"
        "pg.style.pageBreakInside='avoid';pg.style.breakInside='avoid';"
        "}"
        "window.dispatchEvent(new Event('resize'));"
        "return 'revealed:'+pages.length;"
        "}catch(e){return 'revealed:0';}})()"
    )


# Backward-compatible constant used by tests and default Landscape print path.
PRE_PRINT_REVEAL_JS = build_pre_print_fit_js("Landscape")

SETTLE_INTERVAL_MS = 250
SETTLE_OK_BASE = 2


def _inject_export_mode_flag(html: str) -> str:
    """Set window.__lytrizeExportMode = true before MapLibre GL initializes."""
    flag_tag = "<script>window.__lytrizeExportMode=true;</script>"
    if "__lytrizeExportMode" in html:
        return html
    idx = html.lower().find("<head>")
    if idx >= 0:
        ins = idx + len("<head>")
        return html[:ins] + flag_tag + html[ins:]
    return flag_tag + html


def settle_required_oks(map_count: int) -> int:
    """Consecutive ready polls needed before capturing PNG or printing PDF."""
    return SETTLE_OK_BASE + 2 * max(0, int(map_count))


def _safe_page_slug(name: str, index: int) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(name or "").strip()).strip("_")
    return cleaned[:40] if cleaned else f"page{index + 1}"


class OffscreenPdfExporter:
    """Renders a standalone dashboard HTML document to a multi-page PDF.

    Fits each dashboard page (``1..N``) cleanly onto a single PDF page via
    ``build_pre_print_fit_js(orientation)`` so multi-column layouts stay intact
    and never split charts across pages.
    """

    def __init__(
        self,
        *,
        on_done: Callable[[Optional[bytes], str], None],
        orientation: str = "Landscape",
        render_width: int = 1200,
    ) -> None:
        self._on_done = on_done
        self._orientation = str(orientation or "Landscape")
        self._render_width = int(render_width or 1200)
        self._view = None
        self._html_path: Optional[Path] = None
        self._safe_file = "dashboard"
        self._deadline = 0.0
        self._oks = 0
        self._finished = False

    def start(self, html: str, safe_file: str) -> None:
        """Load *html* into an offscreen webview and print to PDF once settled."""
        from PySide6.QtCore import Qt, QUrl
        from PySide6.QtWebEngineWidgets import QWebEngineView

        self._safe_file = safe_file or "dashboard"
        self._finished = False

        try:
            from modules.runtime_paths import app_cache_dir
            tmp_dir = app_cache_dir() / "pdf_export"
        except Exception:
            uid_tag = f"_{os.getuid()}" if hasattr(os, "getuid") else ""
            tmp_dir = Path(tempfile.gettempdir()) / f"lytrize_pdf_export{uid_tag}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(tmp_dir, 0o700)
            except OSError:
                pass
        html_path = tmp_dir / f"{self._safe_file}_print.html"
        html_export = _inject_export_mode_flag(html)
        html_path.write_text(html_export, encoding="utf-8")
        self._html_path = html_path

        view = QWebEngineView()
        view.setAttribute(Qt.WA_DontShowOnScreen, True)
        view.resize(self._render_width, 900)
        view.show()
        self._view = view

        def _on_load(ok: bool) -> None:
            if not ok:
                self._complete(None)
                return
            self._deadline = time.monotonic() + 10.0
            self._oks = 0
            self._poll_settle()

        view.loadFinished.connect(_on_load)
        view.load(QUrl.fromLocalFile(str(html_path)))

    def _poll_settle(self) -> None:
        from PySide6.QtCore import QTimer

        if self._view is None or self._finished:
            return
        try:
            self._view.page().runJavaScript(SETTLE_JS, self._on_settle_result)
        except Exception:
            log.debug("PDF settle probe failed; printing after fallback delay", exc_info=True)
            QTimer.singleShot(1200, self._trigger_print)

    def _on_settle_result(self, result) -> None:
        from PySide6.QtCore import QTimer

        if self._view is None or self._finished:
            return
        text = str(result if result is not None else "ok:0")
        ready = text.startswith("ok")
        try:
            map_count = int(text.split(":", 1)[1])
        except (IndexError, ValueError):
            map_count = 0
        expired = time.monotonic() >= self._deadline
        if ready:
            self._oks += 1
            if self._oks >= settle_required_oks(map_count):
                self._trigger_print()
                return
        elif not expired:
            self._oks = 0
        if expired:
            self._trigger_print()
            return
        QTimer.singleShot(SETTLE_INTERVAL_MS, self._poll_settle)

    def _trigger_print(self) -> None:
        if self._view is None or self._finished:
            return
        try:
            from PySide6.QtCore import QMarginsF
            from PySide6.QtGui import QPageLayout, QPageSize

            orient = (
                QPageLayout.Orientation.Portrait
                if self._orientation.lower().startswith("port")
                else QPageLayout.Orientation.Landscape
            )
            layout = QPageLayout(
                QPageSize(QPageSize.PageSizeId.A4),
                orient,
                QMarginsF(10, 10, 10, 10),
                QPageLayout.Unit.Millimeter,
            )

            def _on_pdf_bytes(data) -> None:
                raw = bytes(data) if data is not None else b""
                self._complete(raw if raw else None)

            def _do_print(_revealed=None) -> None:
                if self._view is None or self._finished:
                    return
                self._view.page().printToPdf(_on_pdf_bytes, layout)

            try:
                from PySide6.QtCore import QTimer
                self._view.page().runJavaScript(
                    build_pre_print_fit_js(self._orientation)
                    if self._orientation.lower().startswith("port")
                    else PRE_PRINT_REVEAL_JS,
                    lambda _res: QTimer.singleShot(180, lambda: _do_print(_res)),
                )
            except Exception:
                _do_print()
        except Exception:
            log.exception("QWebEnginePage.printToPdf failed")
            self._complete(None)

    def _complete(self, pdf_bytes: Optional[bytes]) -> None:
        if self._finished:
            return
        self._finished = True
        safe_file = self._safe_file
        self.cleanup()
        self._on_done(pdf_bytes, safe_file)

    def cleanup(self) -> None:
        """Release the offscreen QWebEngineView and temporary HTML file."""
        view = self._view
        self._view = None
        if view is not None:
            try:
                view.close()
                view.deleteLater()
            except Exception:
                pass
        html_path = self._html_path
        self._html_path = None
        if html_path is not None:
            try:
                html_path.unlink(missing_ok=True)
            except Exception:
                pass


class OffscreenPngExporter:
    """Renders every dashboard page (``1..N``) to a tight single-page PNG.

    Hides the page navigation tab bar during capture and measures each
    ``.ly-page``'s exact bounding box so single-page dashboards export cleanly
    as one PNG and multi-page dashboards export one PNG per page.
    """

    def __init__(
        self,
        *,
        on_done: Callable[[List[Tuple[str, object]], str], None],
        render_width: int = 1200,
    ) -> None:
        self._on_done = on_done
        self._render_width = int(render_width or 1200)
        self._view = None
        self._html_path: Optional[Path] = None
        self._safe_file = "dashboard"
        self._pages: List[str] = []
        self._page_idx = 0
        self._captures: List[Tuple[str, object]] = []
        self._deadline = 0.0
        self._oks = 0
        self._finished = False

    def start(self, html: str, safe_file: str) -> None:
        from PySide6.QtCore import Qt, QUrl
        from PySide6.QtWebEngineWidgets import QWebEngineView

        self._safe_file = safe_file or "dashboard"
        self._finished = False
        self._pages = []
        self._page_idx = 0
        self._captures = []

        try:
            from modules.runtime_paths import app_cache_dir
            tmp_dir = app_cache_dir() / "png_export"
        except Exception:
            uid_tag = f"_{os.getuid()}" if hasattr(os, "getuid") else ""
            tmp_dir = Path(tempfile.gettempdir()) / f"lytrize_png_export{uid_tag}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(tmp_dir, 0o700)
            except OSError:
                pass
        html_path = tmp_dir / f"{self._safe_file}_render.html"
        html_export = _inject_export_mode_flag(html)
        html_path.write_text(html_export, encoding="utf-8")
        self._html_path = html_path

        view = QWebEngineView()
        view.setAttribute(Qt.WA_DontShowOnScreen, True)
        view.resize(self._render_width, 800)
        view.show()
        self._view = view

        def _on_load(ok: bool) -> None:
            if not ok:
                self._complete()
                return
            discover_js = (
                "(function(){try{"
                "var tabs=document.getElementById('ly-tabs');if(tabs){tabs.style.display='none';}"
                "var ps=document.querySelectorAll('.ly-page');"
                "if(!ps.length){return ['page1'];}"
                "var out=[];"
                "for(var i=0;i<ps.length;i++){"
                "var nm=ps[i].getAttribute('data-page-name')||ps[i].getAttribute('data-page-id')||('page'+(i+1));"
                "out.push(String(nm));"
                "}"
                "return out;"
                "}catch(e){return ['page1'];}})()"
            )
            view.page().runJavaScript(discover_js, self._on_pages_discovered)

        view.loadFinished.connect(_on_load)
        view.load(QUrl.fromLocalFile(str(html_path)))

    def _on_pages_discovered(self, result) -> None:
        if self._view is None or self._finished:
            return
        if isinstance(result, list) and result:
            self._pages = [_safe_page_slug(str(n), idx) for idx, n in enumerate(result)]
        else:
            self._pages = ["page1"]
        self._page_idx = 0
        self._prepare_current_page()

    def _prepare_current_page(self) -> None:
        if self._view is None or self._finished:
            return
        if self._page_idx >= len(self._pages):
            self._complete()
            return
        idx = self._page_idx
        activate_js = (
            "(function(){try{"
            "var ps=document.querySelectorAll('.ly-page');"
            f"var targetIdx={idx};"
            "for(var i=0;i<ps.length;i++){"
            "var active=(i===targetIdx);"
            "ps[i].classList.toggle('on',active);"
            "ps[i].style.display=active?'block':'none';"
            "}"
            "var pg=ps[targetIdx]||document.body;"
            "var pr=pg.getBoundingClientRect();"
            "var maxB=Math.max(pg.scrollHeight||0,document.body.scrollHeight||0,"
            "parseInt((pg.getAttribute&&pg.getAttribute('data-min-height'))||'0',10));"
            "var tiles=pg.querySelectorAll('.tile,.card,.kpi-card,.slicer-card,.story-card,.title-card');"
            "for(var t=0;t<tiles.length;t++){"
            "var tr=tiles[t].getBoundingClientRect();"
            "if(tr.width>0&&tr.height>0){maxB=Math.max(maxB,Math.ceil(tr.bottom-pr.top)+24);}"
            "}"
            "var cs=pg.querySelectorAll('.chart');"
            "for(var c=0;c<cs.length;c++){"
            "var inst=window.echarts&&window.echarts.getInstanceByDom(cs[c]);"
            "if(inst){try{inst.resize();}catch(_e){}}"
            "}"
            "return Math.max(400,Math.min(20000,Math.ceil(maxB)));"
            "}catch(e){return 1000;}})()"
        )
        self._view.page().runJavaScript(activate_js, self._on_page_height)

    def _on_page_height(self, height) -> None:
        if self._view is None or self._finished:
            return
        try:
            full_h = max(400, min(20000, int(height)))
        except (TypeError, ValueError):
            full_h = 1000
        self._view.resize(self._render_width, full_h)
        self._deadline = time.monotonic() + 10.0
        self._oks = 0
        self._poll_settle()

    def _poll_settle(self) -> None:
        from PySide6.QtCore import QTimer

        if self._view is None or self._finished:
            return
        try:
            self._view.page().runJavaScript(SETTLE_JS, self._on_settle_result)
        except Exception:
            QTimer.singleShot(1200, self._grab_current_page)

    def _on_settle_result(self, result) -> None:
        from PySide6.QtCore import QTimer

        if self._view is None or self._finished:
            return
        text = str(result if result is not None else "ok:0")
        ready = text.startswith("ok")
        try:
            map_count = int(text.split(":", 1)[1])
        except (IndexError, ValueError):
            map_count = 0
        expired = time.monotonic() >= self._deadline
        if ready:
            self._oks += 1
            if self._oks >= settle_required_oks(map_count):
                self._grab_current_page()
                return
        elif not expired:
            self._oks = 0
        if expired:
            self._grab_current_page()
            return
        QTimer.singleShot(SETTLE_INTERVAL_MS, self._poll_settle)

    def _grab_current_page(self) -> None:
        if self._view is None or self._finished:
            return
        pixmap = self._view.grab()
        label = self._pages[self._page_idx] if self._page_idx < len(self._pages) else f"page{self._page_idx + 1}"
        if pixmap is not None and not pixmap.isNull():
            self._captures.append((label, pixmap))
        self._page_idx += 1
        self._prepare_current_page()

    def _complete(self) -> None:
        if self._finished:
            return
        self._finished = True
        captures = list(self._captures)
        safe_file = self._safe_file
        self.cleanup()
        self._on_done(captures, safe_file)

    def cleanup(self) -> None:
        """Release the offscreen QWebEngineView and temporary HTML file."""
        view = self._view
        self._view = None
        if view is not None:
            try:
                view.close()
                view.deleteLater()
            except Exception:
                pass
        html_path = self._html_path
        self._html_path = None
        if html_path is not None:
            try:
                html_path.unlink(missing_ok=True)
            except Exception:
                pass
