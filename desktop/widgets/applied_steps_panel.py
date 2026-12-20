"""desktop/widgets/applied_steps_panel.py -- Applied Steps timeline, Undo/Redo, and Recipe I/O."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from desktop.widgets.icon_registry import make_icon_title


class AppliedStepsPanel(QWidget):
    """Displays recorded transformation steps with Undo/Redo, toggle, rename, delete, and JSON I/O."""

    status_message = Signal(str)

    def __init__(self, bridge, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.bridge = bridge
        self._build_ui()
        if hasattr(self.bridge, "pipeline_changed"):
            self.bridge.pipeline_changed.connect(self.refresh)
        if hasattr(self.bridge, "df_changed"):
            self.bridge.df_changed.connect(lambda _df: self.refresh())
        if hasattr(self.bridge, "state_changed"):
            self.bridge.state_changed.connect(lambda k, _v: self.refresh() if k in ("table_classifications", "num_cols", "cat_cols", "dt_cols") else None)
        self.refresh()

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        title_wrap, self.lbl_title = make_icon_title(
            "studio.applied_steps",
            "Applied Steps",
            icon_size=20,
            title_class="sectionTitle",
            spacing=8,
        )
        self.lbl_count = QLabel("0 steps")
        self.lbl_count.setProperty("class", "muted")
        self.cmb_table_filter = QComboBox()
        self.cmb_table_filter.setMaximumWidth(180)
        self.cmb_table_filter.setToolTip("Filter applied steps by table")
        self.cmb_table_filter.currentIndexChanged.connect(self.refresh)
        self.cmb_table_filter.setVisible(False)
        hdr.addWidget(title_wrap)
        hdr.addWidget(self.lbl_count)
        hdr.addWidget(self.cmb_table_filter)
        hdr.addStretch(1)

        self.btn_undo = QPushButton("Undo")
        self.btn_undo.setToolTip("Undo last transformation step (Ctrl+Z)")
        self.btn_undo.clicked.connect(self._on_undo)
        self.btn_redo = QPushButton("Redo")
        self.btn_redo.setToolTip("Redo undone transformation step (Ctrl+Y)")
        self.btn_redo.clicked.connect(self._on_redo)
        hdr.addWidget(self.btn_undo)
        hdr.addWidget(self.btn_redo)
        root.addLayout(hdr)

        self.list_steps = QListWidget()
        self.list_steps.setAlternatingRowColors(True)
        self.list_steps.currentRowChanged.connect(self._update_buttons)
        self.list_steps.itemDoubleClicked.connect(self._on_toggle)
        root.addWidget(self.list_steps, stretch=1)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.btn_toggle = QPushButton("Toggle")
        self.btn_toggle.clicked.connect(self._on_toggle)
        self.btn_rename = QPushButton("Rename")
        self.btn_rename.clicked.connect(self._on_rename)
        self.btn_delete = QPushButton("Delete")
        self.btn_delete.clicked.connect(self._on_delete)
        self.btn_export = QPushButton("Export Recipe")
        self.btn_export.clicked.connect(self._on_export)
        self.btn_import = QPushButton("Import Recipe")
        self.btn_import.clicked.connect(self._on_import)
        self.btn_apply_sync = QPushButton("Apply to Current Data")
        self.btn_apply_sync.setToolTip(
            "Verify Applied Steps against current data/classifications and re-apply any out-of-sync steps."
        )
        self.btn_apply_sync.clicked.connect(self._on_apply_sync)
        for btn in (self.btn_toggle, self.btn_rename, self.btn_delete, self.btn_apply_sync, self.btn_export, self.btn_import):
            actions.addWidget(btn)
        actions.addStretch(1)
        root.addLayout(actions)

    def refresh(self) -> None:
        """Sync step list and button enabled states with ``bridge.pipeline``."""
        pipe = getattr(self.bridge, "pipeline", None)
        if pipe is None:
            return
        model = getattr(self.bridge, "data_model", None)
        model_tables = (
            list(model.tables.keys())
            if (model is not None and getattr(model, "tables", None))
            else []
        )
        if len(model_tables) > 1:
            prev_tbl = str(self.cmb_table_filter.currentData() or "")
            self.cmb_table_filter.blockSignals(True)
            self.cmb_table_filter.clear()
            self.cmb_table_filter.addItem("All Tables", "")
            for tname in model_tables:
                tlabel = (
                    model.display_name_for_table(tname)
                    if hasattr(model, "display_name_for_table")
                    else tname
                )
                self.cmb_table_filter.addItem(tlabel, tname)
            idx_prev = self.cmb_table_filter.findData(prev_tbl)
            self.cmb_table_filter.setCurrentIndex(idx_prev if idx_prev >= 0 else 0)
            self.cmb_table_filter.blockSignals(False)
            self.cmb_table_filter.setVisible(True)
            selected_table = str(self.cmb_table_filter.currentData() or "")
        else:
            self.cmb_table_filter.blockSignals(True)
            self.cmb_table_filter.clear()
            self.cmb_table_filter.blockSignals(False)
            self.cmb_table_filter.setVisible(False)
            selected_table = ""

        cur_id = self._selected_step_id()
        self.list_steps.blockSignals(True)
        self.list_steps.clear()
        discrepancies = (
            self.bridge.verify_pipeline_sync()
            if hasattr(self.bridge, "verify_pipeline_sync")
            else {}
        )
        for idx, step in enumerate(pipe.steps, start=1):
            if selected_table and str(getattr(step, "table", "") or "") != selected_table:
                continue
            sync_warn = discrepancies.get(step.id, "")
            if not step.enabled:
                icon = "⏸️"
            elif step.last_error or sync_warn:
                icon = "⚠️"
            else:
                icon = "✅"
            err_suffix = (
                f" ⚠ ({step.last_error})"
                if step.last_error
                else (f" — Out of sync ({sync_warn})" if sync_warn else "")
            )
            text = f"{idx}. {icon} {step.label}{err_suffix}"
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, step.id)
            tip = f"Type: {step.step_type}\nCreated: {step.created_at}"
            if sync_warn:
                tip += f"\nDiscrepancy: {sync_warn}\nClick 'Apply to Current Data' to re-apply."
            item.setToolTip(tip)
            self.list_steps.addItem(item)
            if cur_id and step.id == cur_id:
                self.list_steps.setCurrentItem(item)
        self.list_steps.blockSignals(False)

        if selected_table:
            self.lbl_title.setText(f"Applied Steps ({selected_table})")
        elif len(model_tables) > 1:
            self.lbl_title.setText("Applied Steps (All Tables)")
        else:
            self.lbl_title.setText("Applied Steps")
        total = len(pipe.steps)
        active = sum(1 for s in pipe.steps if s.enabled)
        if discrepancies:
            self.lbl_count.setText(
                f"{active}/{total} active · ⚠ {len(discrepancies)} out of sync"
            )
        else:
            self.lbl_count.setText(f"{active}/{total} active" if total else "0 steps")
        if hasattr(self, "btn_apply_sync"):
            self.btn_apply_sync.setEnabled(active > 0)
            self.btn_apply_sync.setText(
                f"Apply {len(discrepancies)} Out-of-Sync"
                if discrepancies
                else "Apply to Current Data"
            )
        self.btn_undo.setEnabled(pipe.can_undo())
        self.btn_redo.setEnabled(pipe.can_redo())
        self.btn_export.setEnabled(total > 0)
        self._update_buttons()

    def _selected_step_id(self) -> str:
        """Perform selected step id."""
        item = self.list_steps.currentItem()
        return str(item.data(Qt.UserRole)) if item is not None else ""

    def _update_buttons(self) -> None:
        """Update buttons."""
        has_sel = self.list_steps.currentItem() is not None
        self.btn_toggle.setEnabled(has_sel)
        self.btn_rename.setEnabled(has_sel)
        self.btn_delete.setEnabled(has_sel)

    def _on_undo(self) -> None:
        """Handle the undo event."""
        if hasattr(self.bridge, "undo_pipeline") and self.bridge.undo_pipeline():
            self.status_message.emit("↩️ Undid last transformation step")

    def _on_redo(self) -> None:
        """Handle the redo event."""
        if hasattr(self.bridge, "redo_pipeline") and self.bridge.redo_pipeline():
            self.status_message.emit("↪️ Redid transformation step")

    def _on_apply_sync(self) -> None:
        """Verify and apply any out-of-sync Applied Steps to current data/classifications."""
        if not hasattr(self.bridge, "apply_steps_to_current_data"):
            return
        ok, msg, count = self.bridge.apply_steps_to_current_data()
        if not ok:
            QMessageBox.warning(self, "Apply Steps Warning", msg)
        elif count == 0:
            QMessageBox.information(self, "Applied Steps Verified", msg)
        else:
            self.status_message.emit(f"✅ {msg}")

    def _on_toggle(self) -> None:
        """Handle the toggle event."""
        step_id = self._selected_step_id()
        if not step_id or not hasattr(self.bridge, "toggle_pipeline_step"):
            return
        ok, err = self.bridge.toggle_pipeline_step(step_id)
        if not ok and err:
            QMessageBox.warning(self, "Pipeline Replay Note", err)
        else:
            self.status_message.emit("⏯️ Toggled step and replayed pipeline")

    def _on_rename(self) -> None:
        """Handle the rename event."""
        step_id = self._selected_step_id()
        pipe = getattr(self.bridge, "pipeline", None)
        if not step_id or pipe is None:
            return
        cur = next((s.label for s in pipe.steps if s.id == step_id), "")
        new_lbl, ok = QInputDialog.getText(self, "Rename Step", "Step label:", text=cur)
        if ok and new_lbl.strip():
            pipe.rename_step(step_id, new_lbl.strip())
            self.bridge.pipeline_changed.emit()

    def _on_delete(self) -> None:
        """Handle the delete event."""
        step_id = self._selected_step_id()
        if not step_id or not hasattr(self.bridge, "delete_pipeline_step"):
            return
        reply = QMessageBox.question(
            self,
            "Delete Step",
            "Remove this step from the Applied Steps pipeline?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        ok, err = self.bridge.delete_pipeline_step(step_id)
        if not ok and err:
            QMessageBox.warning(self, "Pipeline Replay Note", err)
        else:
            self.status_message.emit("🗑️ Removed step from pipeline")

    def _on_export(self) -> None:
        """Handle the export event."""
        pipe = getattr(self.bridge, "pipeline", None)
        if pipe is None or not pipe.steps:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Lytrize Recipe", "lytrize_recipe.json", "Lytrize Recipe (*.json)"
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(pipe.to_json())
        except OSError as exc:
            QMessageBox.warning(self, "Export Failed", f"Could not write recipe file:\n{exc}")
            return
        self.status_message.emit(f"📤 Exported {len(pipe.steps)} step(s) to recipe")

    def _on_import(self) -> None:
        """Handle the import event."""
        pipe = getattr(self.bridge, "pipeline", None)
        if pipe is None:
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Import Lytrize Recipe", "", "Lytrize Recipe (*.json)"
        )
        if not path:
            return
        if pipe.steps:
            reply = QMessageBox.question(
                self,
                "Replace Existing Steps",
                f"Importing this recipe will replace the {len(pipe.steps)} existing step(s) in this session.\n\nProceed?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read()
            pipe.load_json(raw, replace=True)
            ok, err = self.bridge.replay_pipeline()
            if not ok and err:
                QMessageBox.warning(self, "Replay Warning", f"Recipe loaded, replay stopped at:\n{err}")
            else:
                self.status_message.emit(f"📥 Imported and applied {len(pipe.steps)} step(s)")
        except Exception as exc:
            QMessageBox.critical(self, "Import Error", str(exc))
