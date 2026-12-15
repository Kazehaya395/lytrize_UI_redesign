"""desktop/widgets/report_exporter.py -- Offscreen PNG & PDF report exporter.

Encapsulates offscreen ``QWebEngineView`` rendering for Board Canvas exports so
``dashboard_page.py`` stays focused on dashboard orchestration.

Both PNG and PDF share the exact same standalone HTML document produced by
``ExportWorker`` and wait for ECharts / MapLibre canvases to settle before
capturing, guaranteeing 1:1 visual parity with HTML exports.
"""

from __future__ import annotations

import logging
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger(__name__)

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

# Pre-print reveal pass: temporarily reveals hidden pages (2..N) and resizes
# every ECharts/MapLibre instance so Chromium printToPdf renders non-active
# pages at full width instead of 0x0 hidden containers.
PRE_PRINT_REVEAL_JS = (
    "(function(){try{"
    "var pages=document.querySelectorAll('.ly-page');"
    "for(var p=0;p<pages.length;p++){"
    "pages[p].classList.add('on');pages[p].style.display='block';"
    "var mh=parseInt(pages[p].getAttribute('data-min-height')||'0',10);"
    "if(mh>0){pages[p].style.height=mh+'px';}"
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
    "window.dispatchEvent(new Event('resize'));"
    "return 'revealed:'+pages.length;"
    "}catch(e){return 'revealed:0';}})()"
)

SETTLE_INTERVAL_MS = 250
SETTLE_OK_BASE = 2


def settle_required_oks(map_count: int) -> int:
    """Consecutive ready polls needed before capturing PNG or printing PDF."""
    return SETTLE_OK_BASE + 2 * max(0, int(map_count))


class OffscreenPdfExporter:
    """Renders a standalone dashboard HTML document to a multi-page PDF.

    Uses ``QWebEnginePage.printToPdf`` on a hidden ``QWebEngineView``
    (``WA_DontShowOnScreen``) after waiting for ECharts/MapLibre canvases to
    settle. Honors ``@media print`` rules in ``echarts_export.py`` so multi-page
    reports break cleanly across PDF pages with background colours preserved.
    """

    def __init__(
        self,
        *,
        on_done: Callable[[Optional[bytes], str], None],
        orientation: str = "Landscape",
        render_width: int = 1200,
    ) -> None:
        """Initialize the offscreen PDF exporter."""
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

        tmp_dir = Path(tempfile.gettempdir()) / "lytrize_pdf_export"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        html_path = tmp_dir / f"{self._safe_file}_print.html"
        html_path.write_text(html, encoding="utf-8")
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
                    PRE_PRINT_REVEAL_JS,
                    lambda _res: QTimer.singleShot(150, lambda: _do_print(_res)),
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
