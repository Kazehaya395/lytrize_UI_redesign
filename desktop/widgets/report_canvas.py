"""desktop/widgets/report_canvas.py -- the live dashboard canvas.

The dashboard is not an approximation of the exported report. It *is* the
report: ``services.export_service.build_export_report`` output, loaded into a
QWebEngineView. Every control on the page already writes into the HTML, so
there is nothing to wire per-setting and, more importantly, no second renderer
that could disagree with the file the user eventually gets.

Why this is shaped like Executive Matrix / web BI tools
---------------------------------------------------------
All three keep exactly one canvas and never swap the renderer; what they toggle
is the editing CHROME. the model-filter "View" button hides selection outlines and
handles over an unchanged canvas. web BI tools has no preview mode at all --
its canvas is always the real report. That is the model here:

* **Edit board** adds the ``.ly-editing`` class to ``<body>`` (grips, handles,
  outlines, hover toolbar, inline notes).
* **Preview** removes it. Same DOM, same pixels as the saved file. Switching is
  one CSS class, so the two modes cannot drift -- there is nothing to drift,
  because there is only one document.

Bridge protocol
---------------
The overlay talks to Qt over QWebChannel -- the same mechanism PlotlyWebView
already uses, inverted. JS proposes, Python disposes:

===============  ==========================  ================================
JS calls         Python does                 meaning
===============  ==========================  ================================
geometryChanged  validate, clamp, persist,   JS PROPOSED a placement; Python
                 re-render once              is the authority on what is legal
notesChanged     store note, re-render        text committed on blur
actionRequested  run the page's own handler   per-card buttons live in the page
slicerChanged    store the selection,         a slicer control was used; a
                 whole-report slicer re-runs every
                 all charts, a per-chart one only its target
editingReady     mark the bridge usable       JS finished wiring up
===============  ==========================  ================================

A drag therefore never regenerates anything mid-gesture: only a CSS ghost
outline moves, and the report is rebuilt once, on release.
"""

from __future__ import annotations

import hashlib
import os
import re
import logging
import tempfile
import threading
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEvent, QObject, QRunnable, QThreadPool, QTimer, Qt, QUrl, Signal, Slot
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget


log = logging.getLogger(__name__)

# One report file per content digest, so a re-render only rewrites the small
# HTML and the browser still sees a genuinely new URL (a reload to the SAME url
# is served from cache and silently shows the previous report).
def _resolve_report_dir() -> Path:
    """Return an unpredictable, owner-only (0o700 on POSIX) staging directory cleaned on exit."""
    import atexit
    import shutil

    path = Path(tempfile.mkdtemp(prefix="lytrize_canvas_"))
    try:
        if os.name != "nt":
            os.chmod(path, 0o700)
    except OSError:
        pass
    atexit.register(shutil.rmtree, str(path), True)
    return path


_REPORT_DIR = _resolve_report_dir()


def _js_string(text: str) -> str:
    """Encode *text* as a JavaScript string literal.

    ``json.dumps`` of a Python str produces a valid JS literal, and escaping
    the separators keeps a payload containing "</script" from terminating
    anything. Used to hand the interactive dataset to the live page without
    ever building the payload as a Python object tree.
    """
    import json
    return json.dumps(text).replace("</", "<\\/")


# Name of the dataset file the live document FETCHES after it has loaded.
#
# A fixed name, rewritten in place. Reusing one file keeps the report directory
# from growing by ~57 MB per render, and the digest of what was last written is
# remembered so an unchanged payload is not written a second time -- a board
# that is only being re-arranged reuses the rows already on disk.
_DATA_FILE = "lytrize-live-data.json"
_WRITTEN_PAYLOAD = {"digest": "", "size": 0}
_WRITE_LOCK = threading.Lock()
_MAX_CACHED_HTML_FILES = 4


def _prune_old_report_files(keep_path: Path) -> None:
    """Keep disk bounded in _REPORT_DIR by pruning stale digest HTML files."""
    try:
        candidates = sorted(
            (p for p in _REPORT_DIR.glob("report_*.html") if p != keep_path),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in candidates[_MAX_CACHED_HTML_FILES - 1:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass


class _ReportWriteSignals(QObject):
    # html, local path, payload digest ("" when nothing was written) -- the
    # error case is an empty path, exactly as before.
    written = Signal(str, str, str)


class _ReportWriteTask(QRunnable):
    """Write a rendered report away from the Qt UI thread."""

    def __init__(self, html: str, payload_text: str,
                 signals: _ReportWriteSignals) -> None:
        """Initialize the instance and its state."""
        super().__init__()
        self.html = html
        self.payload_text = payload_text or ""
        self.payload_digest = ""
        self.signals = signals

    def run(self) -> None:
        """Run the widget."""
        try:
            _REPORT_DIR.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                try:
                    os.chmod(_REPORT_DIR, 0o700)
                except OSError:
                    pass
            # The dataset goes in a sibling file the loaded page FETCHES. Not a
            # literal in the document (the parser would build a ~51 MB text
            # token before the first card can paint: 2.0 s to first paint at
            # 1.3 M rows) and not a runJavaScript argument either (handing 51 MB
            # over that way measured 2 s on its own). Fetching costs ~110 ms and
            # happens after the board is up.
            if self.payload_text:
                data_path = _REPORT_DIR / _DATA_FILE
                digest = hashlib.sha1(
                    self.payload_text.encode("utf-8")).hexdigest()
                with _WRITE_LOCK:
                    if (digest != _WRITTEN_PAYLOAD["digest"]
                            or not data_path.exists()):
                        temporary = data_path.with_suffix(f".{id(self):x}.tmp")
                        temporary.write_text(self.payload_text, encoding="utf-8")
                        temporary.replace(data_path)
                        _WRITTEN_PAYLOAD["digest"] = digest
                self.payload_digest = digest
            digest = hashlib.sha1(self.html.encode("utf-8")).hexdigest()[:12]
            path = _REPORT_DIR / f"report_{digest}.html"
            if not path.exists():
                temporary = path.with_suffix(f".{id(self):x}.tmp")
                temporary.write_text(self.html, encoding="utf-8")
                temporary.replace(path)
            _prune_old_report_files(path)
            if os.name != "nt":
                for _p in (path, _REPORT_DIR / _DATA_FILE):
                    try:
                        if _p.exists():
                            os.chmod(_p, 0o600)
                    except OSError:
                        pass
            try:
                self.signals.written.emit(self.html, str(path),
                                          self.payload_digest)
            except RuntimeError:
                pass
        except OSError as exc:
            try:
                self.signals.written.emit(self.html, "", str(exc))
            except RuntimeError:
                pass


class _ReportBridge(QObject):
    """Qt side of the editor overlay's QWebChannel.

    Deliberately dumb: it validates and forwards, and owns no state of its own.
    The page decides the geometry and the page stays the single renderer -- this
    object only decides what is legal and tells the page when to re-render.
    """

    geometry_changed = Signal(str, dict)
    notes_changed = Signal(str, str)
    action_requested = Signal(str, str)
    slicer_changed = Signal(str, str)     # index, raw payload JSON
    history_requested = Signal(str)       # 'undo' | 'redo' (mouse Back/Forward side buttons)
    editing_ready = Signal()

    def __init__(self, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._pending_reveal = ""
        self._ready = False

    @Slot(str, str)
    def geometryChanged(self, uid: str, geometry_json: str) -> None:  # noqa: N802
        """JS proposed a placement. Emit it; the page clamps and persists.

        The raw JSON string arrives rather than an object because QWebChannel
        only marshals primitives reliably across the boundary.
        """
        import json
        try:
            geom = json.loads(geometry_json)
        except (ValueError, TypeError):
            log.debug("bad geometry payload from canvas: %r", geometry_json)
            return
        if not isinstance(geom, dict) or not uid:
            return
        self.geometry_changed.emit(str(uid), geom)

    @Slot(str, str)
    def notesChanged(self, uid: str, text: str) -> None:  # noqa: N802
        """Perform notes changed."""
        if uid:
            self.notes_changed.emit(str(uid), str(text))

    @Slot(str, str)
    def actionRequested(self, uid: str, action: str) -> None:  # noqa: N802
        """Perform action requested."""
        if uid:
            self.action_requested.emit(str(uid), str(action))

    @Slot(str, str)
    def slicerChanged(self, index: str, payload: str) -> None:  # noqa: N802
        """A slicer control was used.

        The RAW JSON string is forwarded rather than parsed here: this object
        "validates and forwards, and owns no state of its own", and the shape
        of a selection is the page's business -- it is what decides which
        slice of the payload is a range and which is a list of values.
        """
        if index != "":
            self.slicer_changed.emit(str(index), str(payload))

    @Slot()
    def editingReady(self) -> None:  # noqa: N802
        """JS has connected over the bridge.

        Until this fires, every emit from the page is silently dropped, which is
        why the canvas does not reload the document before it arrives.
        """
        self._ready = True
        self.editing_ready.emit()


class ReportCanvas(QWidget):
    """The dashboard surface: the exported report, live and editable in place.

    Emits ``geometry_changed``/``notes_changed``/``action_requested``/
    ``slicer_changed`` for the page to act on; it never stores anything itself.
    """

    geometry_changed = Signal(str, dict)
    notes_changed = Signal(str, str)
    action_requested = Signal(str, str)
    slicer_changed = Signal(str, str)     # index, raw payload JSON
    history_requested = Signal(str)       # 'undo' | 'redo'

    def __init__(self, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._editing = True
        self._pending_edit_mode: Optional[bool] = None
        self._last_html: Optional[str] = None
        self._loading = False
        self._pending_payload_name = ""
        self._pending_payload_digest = ""
        self._write_signals = _ReportWriteSignals(self)
        self._write_signals.written.connect(self._on_report_written)

        self._bridge = _ReportBridge(self)
        self._bridge.geometry_changed.connect(self.geometry_changed)
        self._bridge.notes_changed.connect(self.notes_changed)
        self._bridge.action_requested.connect(self.action_requested)
        # Forwarded like the rest, in the same place: the bridge is wired to
        # the widget here once, and the page connects to the widget. Without
        # this line a slicer click reached the bridge and died there.
        self._bridge.slicer_changed.connect(self.slicer_changed)
        self._bridge.history_requested.connect(self.history_requested)

        self._view = None
        self._fallback: Optional[QLabel] = None
        try:
            from PySide6.QtWebChannel import QWebChannel
            from PySide6.QtWebEngineCore import QWebEngineSettings
            from PySide6.QtWebEngineWidgets import QWebEngineView

            self._view = QWebEngineView(self)
            self._view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
            self._view.settings().setAttribute(
                QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls,
                False,
            )
            # The interactive dataset is fetched from a sibling file next to
            # the document (see _attach_payload). A file:// page cannot read a
            # sibling file:// URL without this, and the failure mode is a board
            # that renders perfectly and never reacts to anything. Still no
            # network: local files only, and the CSP allows connect to nothing.
            self._view.settings().setAttribute(
                QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls,
                True,
            )
            # Explicitly enable GPU-backed 2D Canvas & WebGL when hardware acceleration is active
            # so ECharts canvas rendering offloads cleanly on Intel/AMD/NVIDIA iGPUs & dGPUs.
            try:
                from desktop.gpu_bootstrap import get_gpu_diagnostics
                hw_on = get_gpu_diagnostics().get("effective_mode", "gpu") != "software"
                self._view.settings().setAttribute(
                    QWebEngineSettings.WebAttribute.Accelerated2dCanvasEnabled,
                    hw_on,
                )
                self._view.settings().setAttribute(
                    QWebEngineSettings.WebAttribute.WebGLEnabled,
                    True,
                )
            except Exception:
                pass
            # Dashboard charts and map boundaries are bundled local assets;
            # the report canvas does not need network access.
            self._channel = QWebChannel(self._view.page())
            self._channel.registerObject("bridge", self._bridge)
            self._view.page().setWebChannel(self._channel)
            self._view.loadFinished.connect(self._on_load_finished)
            self._view.renderProcessTerminated.connect(self._on_render_process_terminated)
            self._view.installEventFilter(self)
            for _child in self._view.findChildren(QObject):
                try:
                    _child.installEventFilter(self)
                except Exception:
                    pass
            self._layout.addWidget(self._view)
        except ImportError:
            # Same degradation as PlotlyWebView: the app still runs, it just
            # says plainly why the canvas is empty instead of showing a
            # silently blank pane.
            log.info("QWebEngine not available; report canvas disabled")
            self._fallback = QLabel(
                "The live dashboard preview needs QtWebEngine, which this "
                "build does not have.\n\n"
                "HTML and PNG export still work.")
            self._fallback.setAlignment(Qt.AlignCenter)
            self._fallback.setWordWrap(True)
            self._fallback.setProperty("class", "faint")
            self._layout.addWidget(self._fallback)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        """Intercept mouse Back/Forward side buttons on QWebEngineView and dynamic children."""
        try:
            etype = event.type()
            if etype == QEvent.Type.ChildAdded:
                child = event.child()
                if child is not None and child.isWidgetType():
                    child.installEventFilter(self)
            elif etype == QEvent.Type.MouseButtonPress:
                btn = event.button()
                if btn == Qt.MouseButton.BackButton:
                    self.history_requested.emit("undo")
                    return True
                if btn == Qt.MouseButton.ForwardButton:
                    self.history_requested.emit("redo")
                    return True
        except Exception:
            pass
        return super().eventFilter(obj, event)

    def is_available(self) -> bool:
        """False when QtWebEngine is missing; the caller falls back."""
        return self._view is not None

    @property
    def has_webview(self) -> bool:
        """Whether a real QWebEngineView backs this canvas.

        Callers use it to decide whether the dashboard document may point at a
        sidecar payload file. Without a web view there is nothing to fetch it,
        so the document has to carry its own data.
        """
        return self._view is not None

    def is_ready(self) -> bool:
        """True after the current report document has installed its scripts."""
        return (self._view is not None and self._bridge._ready
                and not self._loading)

    def remember_reveal(self, selector: str) -> None:
        """Remember a card to re-highlight after the next document load.

        Adding a KPI or a slicer starts a full rebuild: the new card's columns
        are pulled in asynchronously and ``_regen_preview`` replaces the whole
        document. A reveal applied to the card that exists NOW is therefore
        wiped a few hundred milliseconds later -- which is why a just-added
        card still looked like every other card. The selector is kept here and
        re-applied once the new document has loaded.
        """
        self._pending_reveal = str(selector or "")

    def _ensure_page_active(self) -> None:
        if self._view is None:
            return
        try:
            from PySide6.QtWebEngineCore import QWebEnginePage
            page = self._view.page()
            if page.lifecycleState() != QWebEnginePage.LifecycleState.Active:
                page.setLifecycleState(QWebEnginePage.LifecycleState.Active)
        except Exception:
            pass

    def run_js(self, script: str, callback=None) -> None:
        """Evaluate JS in the report document, if there is one.

        A no-op without a webview, so callers do not each have to guard.
        """
        if self._view is not None:
            self._ensure_page_active()
            if callable(callback):
                self._view.page().runJavaScript(script, callback)
            else:
                self._view.page().runJavaScript(script)

    def set_report(self, html: str, payload_text: str = "") -> None:
        """Show *html* as the dashboard.

        Identical content is skipped: a control that fires redundantly would
        otherwise reload the page and flash the whole board, which is the
        single most distracting thing a live preview can do.

        *payload_text* is the interactive dataset when the document was built
        WITHOUT it (``build_export_report(defer_payload=True)``). It is written
        beside the document and fetched by the page after the board is up,
        which is what makes a 1.3 M-row board paint in 0.3 s instead of 2.0 s.
        An empty value is normal: it means the data is embedded in *html*.
        """
        if self._view is None:
            return
        html_digest = hashlib.sha1(html.encode("utf-8", errors="ignore")).hexdigest()
        if html_digest == getattr(self, "_last_html_digest", ""):
            return
        self._last_html_digest = html_digest
        self._last_html = ""
        try:
            from PySide6.QtWebEngineCore import QWebEngineSettings
            online_imagery = 'name="lytrize-online-imagery" content="true"' in html
            self._view.settings().setAttribute(
                QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls,
                online_imagery,
            )
        except Exception:
            log.debug("could not update online basemap permission", exc_info=True)
        self._loading = True
        # Held until the new document has loaded; attaching to the old one
        # would feed the rows to a page that is about to be thrown away.
        self._pending_payload_name = _DATA_FILE if payload_text else ""
        QThreadPool.globalInstance().start(
            _ReportWriteTask(html, payload_text, self._write_signals))

    def _on_render_process_terminated(self, status, exit_code: int) -> None:
        """Auto-recover on abnormal WebEngine termination and notify the GPU crash-loop guard."""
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
            "ReportCanvas render process terminated abnormally (status=%s, exit_code=%s)",
            status,
            exit_code,
        )
        try:
            from desktop.gpu_bootstrap import record_gpu_crash
            record_gpu_crash(f"report_canvas_render_process_terminated:{status}:{exit_code}")
        except Exception:
            log.debug("gpu_bootstrap.record_gpu_crash failed", exc_info=True)
        reloads = int(getattr(self, "_render_crash_reloads", 0))
        if reloads < 2 and self._view is not None:
            self._render_crash_reloads = reloads + 1
            self._last_html_digest = ""
            QTimer.singleShot(250, self._view.reload)

    def _on_report_written(self, html: str, path: str, payload_digest: str) -> None:
        """Load only the most recent report after its file write completes.

        *payload_digest* identifies the dataset file on disk, so the fetch that
        follows the load can be made uncacheable against the EXACT bytes it is
        about to read. Without it a re-render with new data could be handed the
        previous payload out of the file cache.
        """
        cur_digest = hashlib.sha1(html.encode("utf-8", errors="ignore")).hexdigest()
        if cur_digest != getattr(self, "_last_html_digest", ""):
            return
        if not path:
            self._loading = False
            log.error("could not write report canvas file: %s", payload_digest)
            return
        self._pending_payload_digest = payload_digest or ""
        if self._view is not None:
            self._ensure_page_active()
            self._view.load(QUrl.fromLocalFile(path))

    def _write(self, html: str) -> Optional[Path]:
        """Write the report to a digest-named file and return its path.

        A real file, never ``setHtml()``: the document can exceed Chromium's
        ~2 MB data-URL ceiling. Digest-named so a re-render is a genuinely new
        URL -- reloading the same path is served from cache and would keep
        showing the previous report.

        """
        try:
            _REPORT_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            log.exception("could not create report canvas directory")
            return None
        digest = hashlib.sha1(html.encode("utf-8")).hexdigest()[:12]
        path = _REPORT_DIR / f"report_{digest}.html"
        try:
            path.write_text(html, encoding="utf-8")
        except OSError:
            log.exception("could not write report canvas file")
            return None
        return path

    # -- Edit / Preview -----------------------------------------------------

    def set_editing(self, on: bool) -> None:
        """Toggle the editing chrome.

        This is the whole of the Edit/Preview switch: one class on <body>. The
        report underneath is never re-rendered, which is exactly why the two
        modes cannot disagree -- there is only one document.
        """
        on = bool(on)
        self._editing = on
        if self._view is None:
            return
        if self._loading:
            # Mid-load, so lySetEditing does not exist yet. Applied on
            # loadFinished instead; remembering the intent is what stops
            # Preview from flashing back to Edit mode.
            self._pending_edit_mode = on
            return
        self._view.page().runJavaScript(
            f"window.lySetEditing && window.lySetEditing({str(on).lower()});")

    def is_editing(self) -> bool:
        """Return whether editing."""
        return self._editing

    def _attach_payload(self, name: str, digest: str = "") -> None:
        """Point the loaded document at its dataset and let it fetch.

        The document was built with its interactive engine and chart models but
        no data (``build_export_report(defer_payload=True)``). The rows sit in a
        sibling file written by ``_ReportWriteTask``; this asks the page to pull
        them in.

        Deliberately a FETCH, not a runJavaScript literal: passing the 51 MB
        payload as a JS argument measured 2 s of stall on the UI thread, while
        fetching the same bytes took ~110 ms and left the first card painted.
        Only the file name crosses the Qt/JS boundary here.
        """
        if self._view is None or not name:
            return
        # The cache-busting query is the digest of the bytes just written, so a
        # byte-identical payload keeps its cache entry and a changed one never
        # reuses it. Chromium treats each distinct query as a distinct entry.
        url = name + (f"?v={digest}" if digest else "")
        script = (
            "(function(){var x=new XMLHttpRequest();x.open('GET',%s,true);"
            "x.onload=function(){if(x.status&&x.status!==200)return;"
            "window.__lytrizeAttachPayload&&window.__lytrizeAttachPayload(x.responseText);};"
            "x.onerror=function(){};x.send();})()" % _js_string(url))
        self._view.page().runJavaScript(script)

    def _on_load_finished(self, ok: bool) -> None:
        """Handle the load finished event."""
        self._loading = False
        if ok and self._pending_payload_name:
            digest = getattr(self, "_pending_payload_digest", "")
            self._pending_payload_digest = ""
            self._attach_payload(self._pending_payload_name, digest)
        if not ok:
            log.warning("report canvas failed to load")
            return
        mode = (self._pending_edit_mode
                if self._pending_edit_mode is not None else self._editing)
        self._pending_edit_mode = None
        # Re-applied on every load: the document was replaced, so the class and
        # any selection went with it.
        self._view.page().runJavaScript(
            "window.lySetEditing && window.lySetEditing(%s);"
            % ("true" if mode else "false"))
        # The card the user just added is brand new in THIS document, so the
        # reveal applied before the rebuild points at a destroyed element.
        pending = getattr(self, "_pending_reveal", "")
        if pending:
            self._pending_reveal = ""
            self._view.page().runJavaScript(
                "window.__lytrizeRevealNew && "
                f"window.__lytrizeRevealNew({_js_string(str(pending))});")
        if not getattr(self, "_gpu_renderer_probed", False):
            self._gpu_renderer_probed = True
            self._probe_runtime_gpu_renderer()

    def _probe_runtime_gpu_renderer(self) -> None:
        if self._view is None:
            return
        probe_js = (
            "(function(){try{var c=document.createElement('canvas');"
            "var gl=c.getContext('webgl')||c.getContext('experimental-webgl');"
            "if(!gl)return '';var ext=gl.getExtension('WEBGL_debug_renderer_info');"
            "return ext?String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL)||''):"
            "String(gl.getParameter(gl.RENDERER)||'');}catch(e){return '';}})()"
        )
        def _on_res(val) -> None:
            if val:
                try:
                    from desktop.gpu_bootstrap import record_runtime_renderer
                    record_runtime_renderer(str(val))
                except Exception:
                    pass
        try:
            self._view.page().runJavaScript(probe_js, _on_res)
        except Exception:
            pass

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        if self._view is not None and not self._loading:
            try:
                from PySide6.QtWebEngineCore import QWebEnginePage
                self._view.page().setLifecycleState(QWebEnginePage.LifecycleState.Frozen)
            except Exception:
                pass

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._view is not None:
            try:
                from PySide6.QtWebEngineCore import QWebEnginePage
                self._view.page().setLifecycleState(QWebEnginePage.LifecycleState.Active)
            except Exception:
                pass
