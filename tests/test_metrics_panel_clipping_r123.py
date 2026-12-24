"""R123 regression tests for Data Studio Metrics Guided Builder clipping fix."""

from __future__ import annotations

import ast
import builtins
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
METRICS_PATH = ROOT / "desktop/pages/metrics_panel.py"


class TestMetricsPanelClippingR123(unittest.TestCase):
    def setUp(self):
        self.src = METRICS_PATH.read_text(encoding="utf-8")

    def test_scroll_area_and_splitter_prevent_vertical_clipping(self):
        self.assertIn("QScrollArea", self.src)
        self.assertIn("QFrame", self.src)
        self.assertIn("self._right_scroll = QScrollArea()", self.src)
        self.assertIn("self._right_scroll.setWidgetResizable(True)", self.src)
        self.assertIn("self._right_scroll.setFrameShape(QFrame.NoFrame)", self.src)
        self.assertIn("self._right_scroll.setWidget(right)", self.src)
        self.assertIn("right_splitter.addWidget(self._right_scroll)", self.src)
        self.assertIn("right_splitter.setStretchFactor(0, 0)", self.src)
        self.assertIn("right_splitter.setStretchFactor(1, 1)", self.src)
        self.assertIn("right_splitter.setSizes([340, 220])", self.src)

    def test_adaptive_tab_widget_and_form_layout_growth(self):
        self.assertIn("self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)", self.src)
        self.assertIn("cur = self.currentWidget()", self.src)
        self.assertIn("cur_h = cur.sizeHint().height() if cur is not None else 48", self.src)
        self.assertIn("g_lay = QGridLayout(guided_tab)", self.src)

    def test_no_undefined_names_in_metrics_panel(self):
        tree = ast.parse(self.src, filename=str(METRICS_PATH))
        builtin_names = set(dir(builtins)) | {
            "__file__", "__name__", "__doc__", "__package__", "__spec__", "__annotations__",
        }
        undefined = []

        class Visitor(ast.NodeVisitor):
            def __init__(self):
                self.scopes = [set(builtin_names)]
                self._collect(tree.body, self.scopes[0])

            def _add_t(self, t, sc):
                if isinstance(t, ast.Name):
                    sc.add(t.id)
                elif isinstance(t, (ast.Tuple, ast.List)):
                    for e in t.elts:
                        self._add_t(e, sc)
                elif isinstance(t, ast.Starred):
                    self._add_t(t.value, sc)

            def _collect(self, stmts, sc):
                for n in stmts:
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        sc.add(n.name)
                    elif isinstance(n, ast.Import):
                        for a in n.names:
                            sc.add(a.asname or a.name.split(".")[0])
                    elif isinstance(n, ast.ImportFrom):
                        for a in n.names:
                            sc.add("*" if a.name == "*" else (a.asname or a.name))
                    elif isinstance(n, ast.Assign):
                        for t in n.targets:
                            self._add_t(t, sc)
                    elif isinstance(n, ast.AnnAssign):
                        self._add_t(n.target, sc)
                    elif isinstance(n, (ast.For, ast.While)):
                        if isinstance(n, ast.For):
                            self._add_t(n.target, sc)
                        self._collect(n.body, sc)
                        self._collect(n.orelse, sc)
                    elif isinstance(n, ast.With):
                        for it in n.items:
                            if it.optional_vars:
                                self._add_t(it.optional_vars, sc)
                        self._collect(n.body, sc)
                    elif isinstance(n, ast.If):
                        self._collect(n.body, sc)
                        self._collect(n.orelse, sc)
                    elif isinstance(n, ast.Try):
                        self._collect(n.body, sc)
                        for h in n.handlers:
                            if h.name:
                                sc.add(h.name)
                            self._collect(h.body, sc)
                        self._collect(n.orelse, sc)
                        self._collect(n.finalbody, sc)

            def visit_FunctionDef(self, node):
                for d in node.decorator_list:
                    self.visit(d)
                for d in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]:
                    self.visit(d)
                sc = {a.arg for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs}
                if node.args.vararg:
                    sc.add(node.args.vararg.arg)
                if node.args.kwarg:
                    sc.add(node.args.kwarg.arg)
                self._collect(node.body, sc)
                self.scopes.append(sc)
                for st in node.body:
                    self.visit(st)
                self.scopes.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_ClassDef(self, node):
                for d in node.decorator_list + node.bases:
                    self.visit(d)
                sc = set()
                self._collect(node.body, sc)
                self.scopes.append(sc)
                for st in node.body:
                    self.visit(st)
                self.scopes.pop()

            def visit_Lambda(self, node):
                sc = {a.arg for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs}
                if node.args.vararg:
                    sc.add(node.args.vararg.arg)
                if node.args.kwarg:
                    sc.add(node.args.kwarg.arg)
                self.scopes.append(sc)
                self.visit(node.body)
                self.scopes.pop()

            def _comp(self, gens, exprs):
                sc = set()
                self.scopes.append(sc)
                for g in gens:
                    self.visit(g.iter)
                    self._add_t(g.target, sc)
                    for c in g.ifs:
                        self.visit(c)
                for e in exprs:
                    self.visit(e)
                self.scopes.pop()

            def visit_ListComp(self, n): self._comp(n.generators, [n.elt])
            def visit_SetComp(self, n): self._comp(n.generators, [n.elt])
            def visit_GeneratorExp(self, n): self._comp(n.generators, [n.elt])
            def visit_DictComp(self, n): self._comp(n.generators, [n.key, n.value])

            def visit_AnnAssign(self, n):
                if n.value is not None:
                    self.visit(n.value)

            def visit_Name(self, n):
                if isinstance(n.ctx, ast.Load):
                    if not any(n.id in s or "*" in s for s in self.scopes):
                        undefined.append((n.lineno, n.id))

        Visitor().visit(tree)
        self.assertEqual(undefined, [], f"Undefined names found in metrics_panel.py: {undefined}")


if __name__ == "__main__":
    unittest.main()
