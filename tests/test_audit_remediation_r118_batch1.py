"""Regression tests for R118 Batch 1 (F-401, F-402, F-403, F-404, F-406)."""
from __future__ import annotations

import ast
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def _parse(rel_path: str) -> ast.Module:
    return ast.parse((ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)


def _find_method(tree: ast.Module, class_name: str, method_name: str) -> ast.FunctionDef:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == method_name:
                    return item
    raise AssertionError(f"{class_name}.{method_name} not found")


class TestAuditRemediationR118Batch1(unittest.TestCase):
    """Verify Batch 1 P0/P1 Qt lifecycle, dialog, shutdown, and GPU recovery fixes."""

    def test_f401_database_dialog_retires_test_worker(self) -> None:
        src = (ROOT / "desktop/widgets/database_dialog.py").read_text(encoding="utf-8")
        tree = _parse("desktop/widgets/database_dialog.py")

        on_test = _find_method(tree, "DatabaseDialog", "_on_test")
        retire = _find_method(tree, "DatabaseDialog", "_retire_test_worker")
        done = _find_method(tree, "DatabaseDialog", "done")

        on_test_src = ast.get_source_segment(src, on_test) or ""
        retire_src = ast.get_source_segment(src, retire) or ""
        done_src = ast.get_source_segment(src, done) or ""

        self.assertIn("_TestWorker(spec, parent=None)", on_test_src)
        self.assertNotIn("_TestWorker(spec, parent=self)", on_test_src)
        self.assertIn("_retire_test_worker()", on_test_src)
        self.assertIn("retire_worker(", retire_src)
        self.assertIn("_retire_test_worker()", done_src)

    def test_f402_combine_dialog_retires_model_load_worker_and_checks_interrupt(self) -> None:
        src = (ROOT / "desktop/widgets/combine_dialog.py").read_text(encoding="utf-8")
        tree = _parse("desktop/widgets/combine_dialog.py")

        run_fn = _find_method(tree, "_ModelTableLoadWorker", "run")
        start_fn = _find_method(tree, "CombineDatasetsDialog", "_start_model_table_load")
        retire_fn = _find_method(tree, "CombineDatasetsDialog", "_retire_model_load_worker")
        done_fn = _find_method(tree, "CombineDatasetsDialog", "done")

        run_src = ast.get_source_segment(src, run_fn) or ""
        start_src = ast.get_source_segment(src, start_fn) or ""
        retire_src = ast.get_source_segment(src, retire_fn) or ""
        done_src = ast.get_source_segment(src, done_fn) or ""

        self.assertIn("isInterruptionRequested()", run_src)
        self.assertIn("_ModelTableLoadWorker(pending, parent=None)", start_src)
        self.assertNotIn("_ModelTableLoadWorker(pending, self)", start_src)
        self.assertIn("retire_worker(", retire_src)
        self.assertIn("_retire_model_load_worker()", done_src)

    def test_f403_new_table_dialog_uses_existing_name_not_editing_name(self) -> None:
        src = (ROOT / "desktop/widgets/new_table_dialog.py").read_text(encoding="utf-8")
        tree = _parse("desktop/widgets/new_table_dialog.py")

        accept_fn = _find_method(tree, "NewTableDialog", "_on_accept")
        accept_src = ast.get_source_segment(src, accept_fn) or ""

        self.assertIn('getattr(self, "_existing_name", "")', accept_src)
        self.assertNotIn("_editing_name", accept_src)

    def test_f404_upload_page_cancel_workers_covers_all_subpanels_runtime(self) -> None:
        src = (ROOT / "desktop/pages/upload_page.py").read_text(encoding="utf-8")
        tree = _parse("desktop/pages/upload_page.py")
        cancel_fn = _find_method(tree, "UploadPage", "cancel_workers")
        cancel_src = ast.get_source_segment(src, cancel_fn) or ""

        # Execute UploadPage.cancel_workers directly against lightweight stub panels
        ns: dict = {}
        exec("def _dummy(): pass", ns)
        fn_code = "def cancel_workers(self):\n" + "\n".join(
            line[4:] for line in cancel_src.splitlines()[1:]
        )
        exec(fn_code, ns)

        retired: list = []
        fake_workers_mod = types.ModuleType("desktop.workers")
        fake_workers_mod.retire_worker = lambda w: retired.append(w)

        calls: list[str] = []

        class _PanelWithCancel:
            def __init__(self, tag: str) -> None:
                self._tag = tag
                self._worker = None

            def cancel_workers(self) -> None:
                calls.append(self._tag)

        class _PanelWithWorker:
            def __init__(self, attr: str, token: str) -> None:
                setattr(self, attr, token)

        stub_upload = types.SimpleNamespace(
            stop_cloud_sync=lambda: calls.append("cloud_sync"),
            _metrics_panel=_PanelWithCancel("metrics"),
            _data_cleaner_panel=_PanelWithCancel("cleaner"),
            _column_manager_panel=_PanelWithWorker("_worker", "col_worker"),
            _dtype_transformer_panel=_PanelWithWorker("_worker", "dtype_worker"),
            _excel_loader_panel=_PanelWithWorker("_merge_worker", "excel_worker"),
        )

        with mock.patch.dict(sys.modules, {"desktop.workers": fake_workers_mod}):
            ns["cancel_workers"](stub_upload)

        self.assertEqual(calls, ["cloud_sync", "metrics", "cleaner"])
        self.assertEqual(retired, ["col_worker", "dtype_worker", "excel_worker"])
        self.assertIsNone(stub_upload._column_manager_panel._worker)
        self.assertIsNone(stub_upload._dtype_transformer_panel._worker)
        self.assertIsNone(stub_upload._excel_loader_panel._merge_worker)

        mw_src = (ROOT / "desktop/main_window.py").read_text(encoding="utf-8")
        mw_tree = _parse("desktop/main_window.py")
        close_fn = _find_method(mw_tree, "MainWindow", "closeEvent")
        close_src = ast.get_source_segment(mw_src, close_fn) or ""
        self.assertNotIn('"data_cleaner_panel"', close_src)
        self.assertNotIn('"column_manager_panel"', close_src)

    def test_f406_report_canvas_records_gpu_crash_and_ignores_normal_termination(self) -> None:
        src = (ROOT / "desktop/widgets/report_canvas.py").read_text(encoding="utf-8")
        tree = _parse("desktop/widgets/report_canvas.py")
        handler_fn = _find_method(tree, "ReportCanvas", "_on_render_process_terminated")
        handler_src = ast.get_source_segment(src, handler_fn) or ""

        # Execute the real handler body with stubbed logger, QTimer, and gpu_bootstrap
        recorded: list[str] = []
        scheduled: list[int] = []
        fake_gpu_mod = types.ModuleType("desktop.gpu_bootstrap")
        fake_gpu_mod.record_gpu_crash = lambda reason: recorded.append(reason)

        ns = {
            "log": mock.MagicMock(),
            "QTimer": types.SimpleNamespace(
                singleShot=lambda ms, cb: scheduled.append(ms)
            ),
        }
        fn_code = "def _on_render_process_terminated(self, status, exit_code):\n" + "\n".join(
            line[4:] for line in handler_src.splitlines()[1:]
        )
        exec(fn_code, ns)

        stub_canvas = types.SimpleNamespace(
            _render_crash_reloads=0,
            _last_html_digest="abc",
            _view=types.SimpleNamespace(reload=lambda: None),
        )

        with mock.patch.dict(sys.modules, {"desktop.gpu_bootstrap": fake_gpu_mod}):
            # Normal termination must NOT record a GPU crash or schedule reload
            ns["_on_render_process_terminated"](stub_canvas, "NormalTerminationStatus", 0)
            self.assertEqual(recorded, [])
            self.assertEqual(scheduled, [])

            # Abnormal termination MUST record GPU crash and schedule reload
            ns["_on_render_process_terminated"](stub_canvas, "CrashedTerminationStatus", 139)
            self.assertEqual(len(recorded), 1)
            self.assertIn("CrashedTerminationStatus", recorded[0])
            self.assertEqual(scheduled, [250])
            self.assertEqual(stub_canvas._render_crash_reloads, 1)


if __name__ == "__main__":
    unittest.main()
