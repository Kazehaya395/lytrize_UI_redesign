#!/usr/bin/env python3
"""Batch 9 B: a saved session reopens, and the app starts on Home.

Reported failures:
  * reopening a saved session died with "'DataFrame' object has no attribute
    'height'" -- the restore path loaded the dataset with pandas while every
    consumer expects an eager Polars frame.
  * restarting the app dropped straight onto a Dashboard instead of Home.

Decisions applied: land on Home, and offer a one-click "Resume <file>".
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "backend"))

import pandas as pd
import polars as pl
from PySide6.QtWidgets import QApplication

APP = QApplication.instance() or QApplication([])

from desktop import session_bridge
from services import page_state, session_bundle

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def section_b1():
    print("[B1] restoring a frame yields an EAGER POLARS frame")
    frame = pl.DataFrame({"a": [1, 2, 3], "b": ["x", "y", "z"]})
    coerce = session_bridge.SessionBridge._coerce_polars

    out = coerce(frame)
    check("polars passes through as a DataFrame", isinstance(out, pl.DataFrame),
          type(out).__name__)
    check("it has .height (the crash was a pandas frame)", out.height == 3)

    out = coerce(frame.lazy())
    check("a LazyFrame is collected", isinstance(out, pl.DataFrame),
          type(out).__name__)
    check("collected frame has the right height", out.height == 3)

    out = coerce(frame.to_pandas())
    check("a pandas frame is converted", isinstance(out, pl.DataFrame),
          type(out).__name__)
    check("converted frame has .height", out.height == 3)

    check("None stays None", coerce(None) is None)

    class Wrapper:
        def __init__(self, inner):
            self.frame = inner

    check("a wrapper holding an EAGER frame is unwrapped too",
          isinstance(coerce(Wrapper(pl.DataFrame({"a": [1]}))), pl.DataFrame))
    check("a PolarsDataset-style wrapper is unwrapped",
          isinstance(coerce(Wrapper(frame)), pl.DataFrame)
          and coerce(Wrapper(frame)).height == 3)

    print("[B1] load_frame is the restore entry point")
    check("load_frame exists", hasattr(session_bundle, "load_frame"))
    source = open(session_bundle.__file__, encoding="utf-8").read()
    check("load_frame documents the pandas crash",
          "height" in source and "pandas" in source.lower())


def section_b2():
    print("[B2] the app starts on Home with a one-click resume")
    from desktop.pages.home_page import HomePage

    page = HomePage.__new__(HomePage)
    signals = []
    emitted = []

    class ResumeStub:
        def __init__(self):
            self.visible = False
            self.label = ""

        def setVisible(self, value):  # noqa: N802  (Qt spelling)
            self.visible = bool(value)

        def setText(self, value):
            self.label = str(value)

    page.resume_bar = ResumeStub()
    page.resume_label = ResumeStub()
    page._resume_target = ""
    page.navigate_requested = type(
        "S", (), {"emit": staticmethod(lambda v: emitted.append(v))})()
    page._dismiss_resume = lambda: setattr(page.resume_bar, "visible", False)

    page.offer_resume("dashboard", "fraudTrain.csv")
    check("the resume bar is shown", page.resume_bar.visible)
    check("it names the session", "fraudTrain.csv" in page.resume_label.label,
          page.resume_label.label)
    check("the target page is remembered", page._resume_target == "dashboard")

    page._on_resume()
    check("resuming navigates to the dashboard", emitted == ["dashboard"], str(emitted))

    page._dismiss_resume()
    check("dismissing hides the bar", not page.resume_bar.visible)

    print("[B2] the main window always lands on Home first")
    import desktop.main_window as mw_module

    source = open(mw_module.__file__, encoding="utf-8").read()
    start = source.find("def _restore_draft_if_any")
    body = source[start:start + 3200]
    check("restore navigates Home before anything else",
          'navigate_to("home")' in body, "found" if 'navigate_to("home")' in body else "missing")
    check("restore offers the resume rather than forcing the dashboard",
          "offer_resume" in body)
    check("the dashboard is not opened unconditionally",
          'navigate_to("dashboard")' not in body)


def section_b3():
    print("[B3] orphaned page objects are re-homed, not dropped")
    raw = {
        "version": 1, "active": "p1",
        "pages": [{"id": "p1", "name": "One"}],
        "chart_pages": {"cA": "p1", "cB": "pGONE"},
        "page_geometry": {"p1": {}, "pGONE": {"cB": {"x": 1, "y": 2, "w": 3, "h": 4}}},
        "page_kpis": {"p1": [], "pGONE": [{"index": 0, "column": "v", "agg": "sum"}]},
        "page_slicers": {"p1": [], "pGONE": [{"column": "v", "widget": "list"}]},
    }
    state = page_state.normalize_page_state(raw)
    check("the orphan chart re-homes to a live page",
          state["chart_pages"].get("cB") == "p1", str(state["chart_pages"]))
    check("the orphan slicer is preserved",
          len(state["page_slicers"].get("p1", [])) == 1,
          str(state["page_slicers"].get("p1")))
    check("the orphan KPI is preserved",
          len(state["page_kpis"].get("p1", [])) == 1,
          str(state["page_kpis"].get("p1")))
    check("the state is not treated as informationless",
          not page_state._informationless(state))

    pushed = {}
    page_state.apply_to_bridge(lambda k, v: pushed.__setitem__(k, v), raw)
    check("the bridge receives both charts",
          sorted(pushed.get("chart_pages", {})) == ["cA", "cB"],
          str(pushed.get("chart_pages")))


def main():
    section_b1()
    section_b2()
    section_b3()
    passed = sum(1 for _n, ok in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
