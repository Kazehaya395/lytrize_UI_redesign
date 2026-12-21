"""desktop/workers.py -- QThread workers for long-running operations.

Prevents UI blocking during heavy dataframe, chart generation, and export
operations.  Each worker runs in its own QThread and communicates results
back to the main thread via Qt signals.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Optional

import pandas as pd
from PySide6.QtCore import QThread, Signal

log = logging.getLogger(__name__)


class ImportWorker(QThread):
    """Load a CSV/XLSX file in a background thread.

    The result is a **Polars** DataFrame: the whole application downstream of
    the import is Polars-native, so handing it a pandas frame would mean
    converting the data twice (once here, once at every consumer). pandas is
    still used to READ Excel, because Polars cannot parse ``.xlsx`` -- that
    frame is converted to Polars immediately, at this boundary, and never
    travels further as pandas.
    """

    finished_ok = Signal(object)      # emits pl.DataFrame
    polars_ready = Signal(object)     # emits optional PolarsDataset snapshot
    failed = Signal(str)              # emits error message

    def __init__(self, file_path: str, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._file_path = file_path

    def run(self) -> None:
        """Run the widget."""
        try:
            from pathlib import Path

            path = Path(self._file_path)
            suffix = path.suffix.lower()
            if suffix in (".csv", ".tsv"):
                sep = "\t" if suffix == ".tsv" else ","
                # Single-pass CSV/TSV ingest + materialized Polars/Parquet dataset
                # so downstream charts/slicers never re-scan raw text.
                try:
                    from services.data_engine import import_csv_fast
                    df_user, polars_data = import_csv_fast(path, separator=sep)
                    self.finished_ok.emit(df_user)
                    self.polars_ready.emit(polars_data)
                    return
                except Exception:
                    from services.polars_engine import open_csv
                    try:
                        polars_data = open_csv(path, separator=sep)
                        self.finished_ok.emit(self._user_frame(polars_data))
                        self.polars_ready.emit(polars_data)
                        return
                    except Exception:
                        if suffix == ".tsv":
                            df = pd.read_csv(path, sep="\t")
                        else:
                            from modules.utils.perf import read_csv_fast
                            df = read_csv_fast(path)
                        polars_data = self._dataset_from_pandas(df, path)
                        self.finished_ok.emit(
                            self._user_frame(polars_data)
                            if polars_data is not None else _to_polars(df))
                        self.polars_ready.emit(polars_data)
                        return
            elif path.suffix.lower() in (".parquet", ".pq"):
                from services.data_source import ParquetSource
                src = ParquetSource(path)
                polars_data = src.to_dataset()
                self.finished_ok.emit(self._user_frame(polars_data))
                self.polars_ready.emit(polars_data)
            else:
                # Rust calamine Excel reader -> Polars directly (with openpyxl fallback).
                from services.data_engine import read_excel_fast
                from services.polars_engine import ensure_dataset
                df_pl = read_excel_fast(path)
                polars_data = ensure_dataset(df_pl, source=str(path))
                self.finished_ok.emit(df_pl)
                self.polars_ready.emit(polars_data)
        except Exception as exc:
            log.error("ImportWorker failed: %s", exc)
            self.failed.emit(str(exc))

    @staticmethod
    def _dataset_from_pandas(df, path):
        """Build the lazy Polars snapshot for an imported frame, or None."""
        try:
            from services.polars_engine import ensure_dataset
            return ensure_dataset(df, source=str(path))
        except Exception as exc:
            log.info("Polars compatibility conversion unavailable: %s", exc)
            return None

    @staticmethod
    def _user_frame(dataset):
        """The dataset's rows WITHOUT the internal row-id column.

        ``PolarsDataset`` carries a ``__ly_row_id`` column so the native
        query engine can rank and join rows stably. That column is an
        implementation detail and must not appear in the user's table, the
        column-role drop-downs, or the exported CSV.
        """
        import polars as pl
        frame = dataset.frame.collect()
        row_id = getattr(dataset, "row_id", None)
        if row_id and row_id in frame.columns:
            frame = frame.drop(row_id)
        return frame


class DatabaseLoadWorker(QThread):
    """Load a table or query from a SQL database in a background thread.

    The database counterpart of :class:`ImportWorker`. The source is built
    through ``services.data_source`` (the plugin seam), and the row limit is
    pushed INTO the query as an outer LIMIT server-side -- an unbounded
    ``SELECT *`` against a production table must never materialise just
    because someone clicked Load. Errors are credentials-redacted before
    they reach the UI.
    """

    finished_ok = Signal(object)      # emits pl.DataFrame (no row-id)
    polars_ready = Signal(object)     # emits PolarsDataset snapshot
    failed = Signal(str)              # redacted error message

    def __init__(self, spec: dict, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._spec = dict(spec or {})

    def run(self) -> None:
        """Run the widget."""
        try:
            from services import data_source as ds
            spec = self._spec
            kwargs = {"engine": str(spec.get("engine") or "")}
            limit = spec.get("limit")
            if limit:
                kwargs["limit"] = int(limit)
            if spec.get("table"):
                kwargs["table"] = spec["table"]
            elif spec.get("query"):
                kwargs["query"] = spec["query"]
            source = ds.make_source(str(spec.get("kind", "postgres")),
                                    uri=str(spec.get("uri", "")), **kwargs)
            dataset = source.to_dataset()
            frame = dataset.frame.collect()
            row_id = getattr(dataset, "row_id", None)
            if row_id and row_id in frame.columns:
                frame = frame.drop(row_id)
            self.finished_ok.emit(frame)
            self.polars_ready.emit(dataset)
        except Exception as exc:
            from services.data_source import _redact
            log.error("DatabaseLoadWorker failed: %s", exc)
            self.failed.emit(_redact(str(exc)))




class SessionRefreshLoadWorker(QThread):
    """Load a replacement file or DB source and validate it against a saved session."""

    validated = Signal(object, object, object)  # df, source_spec, validation_report
    failed = Signal(str)

    def __init__(
        self,
        *,
        user_id: int,
        session_id: int,
        file_path: str = "",
        sheet_name: Any = None,
        db_spec: Optional[dict] = None,
        replay_pipeline: bool = True,
        target_table: Optional[str] = None,
        parent=None,
    ) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._user_id = user_id
        self._session_id = session_id
        self._file_path = file_path
        self._sheet_name = sheet_name
        self._db_spec = dict(db_spec or {}) if db_spec else None
        self._replay_pipeline = bool(replay_pipeline)
        self._target_table = str(target_table).strip() if target_table else None

    def run(self) -> None:
        """Run the widget."""
        try:
            from services.database_service import get_session_charts, get_session_meta
            from services.session_bundle import load_frame
            from services.session_refresh_service import (
                extract_session_requirements,
                load_replacement_database,
                load_replacement_file,
                validate_replacement_dataset,
            )

            meta = get_session_meta(self._session_id, self._user_id)
            if not meta:
                raise ValueError("Selected session could not be found.")
            charts = get_session_charts(self._session_id, self._user_id)
            old_df = None
            if meta.get("dataset_uri"):
                try:
                    old_df = load_frame(meta["dataset_uri"])
                except Exception:
                    old_df = None

            if self._db_spec:
                new_df, _ds, source_spec = load_replacement_database(self._db_spec)
            else:
                effective_sheet = self._sheet_name
                if effective_sheet in (None, ""):
                    from services.session_refresh_service import _safe_json_loads
                    if self._target_table and meta.get("model_json"):
                        mdata = _safe_json_loads(meta.get("model_json"), {})
                        tinfo = (mdata.get("tables") or {}).get(self._target_table) if isinstance(mdata, dict) else None
                        if isinstance(tinfo, dict) and tinfo.get("sheet_name") not in (None, ""):
                            effective_sheet = tinfo["sheet_name"]
                    if effective_sheet in (None, ""):
                        old_spec = _safe_json_loads(meta.get("source_spec_json"), {})
                        if isinstance(old_spec, dict) and old_spec.get("sheet_name") not in (None, ""):
                            effective_sheet = old_spec["sheet_name"]
                new_df, _ds, source_spec = load_replacement_file(
                    self._file_path,
                    sheet_name=effective_sheet,
                )

            if self._target_table:
                from services.session_refresh_service import validate_model_table_replacement
                report = validate_model_table_replacement(
                    new_df,
                    meta,
                    self._target_table,
                    session_charts=charts,
                    new_source_spec=source_spec,
                )
            else:
                reqs = extract_session_requirements(meta, charts, old_df=old_df)
                report = validate_replacement_dataset(
                    new_df,
                    reqs,
                    old_meta=meta,
                    new_source_spec=source_spec,
                    old_df=old_df,
                    replay_pipeline=self._replay_pipeline,
                )
            self.validated.emit(new_df, source_spec, report)
        except Exception as exc:
            from services.data_source import _redact
            log.error("SessionRefreshLoadWorker failed: %s", exc)
            self.failed.emit(_redact(str(exc)))


class SessionRefreshApplyWorker(QThread):
    """Apply a validated replacement dataset to a saved session in-place."""

    completed = Signal(object)  # summary dict
    failed = Signal(str)

    def __init__(
        self,
        *,
        user_id: int,
        session_id: int,
        new_df: Any,
        new_file_name: str,
        source_spec: Optional[dict] = None,
        replay_pipeline: bool = True,
        target_table: Optional[str] = None,
        parent=None,
    ) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._user_id = user_id
        self._session_id = session_id
        self._new_df = new_df
        self._new_file_name = new_file_name
        self._source_spec = dict(source_spec or {}) if source_spec else None
        self._replay_pipeline = bool(replay_pipeline)
        self._target_table = str(target_table).strip() if target_table else None

    def run(self) -> None:
        """Run the widget."""
        try:
            from services.session_refresh_service import refresh_session_with_dataset
            result = refresh_session_with_dataset(
                user_id=self._user_id,
                session_id=self._session_id,
                new_df=self._new_df,
                new_file_name=self._new_file_name,
                source_spec=self._source_spec,
                replay_pipeline=self._replay_pipeline,
                target_table=self._target_table,
            )
            self.completed.emit(result)
        except Exception as exc:
            from services.data_source import _redact
            log.error("SessionRefreshApplyWorker failed: %s", exc)
            self.failed.emit(_redact(str(exc)))


def _to_polars(df) -> "pl.DataFrame":
    """Convert a pandas frame to Polars, tolerating an unusable input."""
    import polars as pl
    if df is None:
        return pl.DataFrame()
    if isinstance(df, pl.DataFrame):
        return df
    try:
        return pl.from_pandas(df, include_index=False)
    except Exception as exc:
        log.error("could not convert the imported frame to Polars: %s", exc)
        return pl.DataFrame()


class ChartGenerationWorker(QThread):
    """Generate charts or native ChartModels in a background thread.

    ``layout_opts`` / ``typography_opts`` (from the Layout Options and
    Typography Options settings tabs) are applied to every produced
    figure right after generation so a chart is born already matching
    the user's display settings -- see ``chart_display.apply_display_options``.
    """

    finished_ok = Signal(object)      # list of (uid, title, legacy figure/model)
    failed = Signal(str)              # emits error message

    def __init__(self, aid: str, df: pd.DataFrame, widget_values: dict,
                 parent=None, *, layout_opts: Optional[dict] = None,
                 typography_opts: Optional[dict] = None,
                 roles: Optional[dict] = None, polars_dataset=None,
                 data_model=None, semantic_catalog=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._aid = aid
        self._df = df
        self._widget_values = widget_values
        self._layout_opts = dict(layout_opts) if layout_opts else None
        self._typo_opts = dict(typography_opts) if typography_opts else None
        if self._typo_opts:
            try:
                from font_bundle import resolve
                for key in ("family", "header_family"):
                    if self._typo_opts.get(key):
                        self._typo_opts[key] = resolve(self._typo_opts[key])
            except Exception:
                log.debug("font family resolution unavailable", exc_info=True)
        # Resolved column families from the page. Passing them keeps the
        # service-side defaults (e.g. "first four metrics") consistent with
        # the drop-downs the user actually saw, so the user's Column
        # Classification governs generation as well as the form.
        self._roles = roles
        self._polars_dataset = polars_dataset
        self._data_model = data_model
        self._semantic_catalog = semantic_catalog
        self._semantic_meta = None

    def _with_display_options(self, models):
        """Apply the selected ECharts display contract to every built model."""
        from services.polars_chart_service import apply_chart_model_display_options
        result = []
        for model in models or []:
            if not model:
                continue
            updated = apply_chart_model_display_options(
                model, self._layout_opts or {}, self._typo_opts or {})
            if self._semantic_meta and isinstance(updated, dict):
                rec = updated.setdefault("recipe", {})
                if isinstance(rec, dict):
                    rec["semantic"] = dict(self._semantic_meta)
            result.append(updated)
        return result

    def _get_dataset(self):
        """Return dataset."""
        if self._polars_dataset is not None:
            return self._polars_dataset
        from services.polars_engine import ensure_dataset
        return ensure_dataset(self._df)

    def run(self) -> None:
        """Run the widget."""
        try:
            if self._aid not in {"descriptive", "data_quality", "outlier"} and isinstance(self._widget_values, dict):
                from services.polars_chart_service import resolve_semantic_metric_chart
                _ds, _cfg, _lay, _smeta = resolve_semantic_metric_chart(
                    self._get_dataset(),
                    self._widget_values,
                    self._layout_opts,
                    data_model=self._data_model,
                    semantic_catalog=self._semantic_catalog,
                )
                if _smeta:
                    self._polars_dataset = _ds
                    self._widget_values = _cfg
                    self._layout_opts = _lay
                    self._semantic_meta = _smeta

            if self._aid == "descriptive":
                from services.polars_chart_service import build_descriptive_table_chart
                dataset = self._get_dataset()
                model = build_descriptive_table_chart(
                    dataset, roles=self._roles, layout=self._layout_opts,
                    typography=self._typo_opts,
                )
                self.finished_ok.emit(
                    [(item["uid"], item["title"], item)
                     for item in self._with_display_options([model])])
                return

            if self._aid == "pie_chart":
                # First native vertical slice: Polars performs the group and
                # aggregation, ChartModel carries the result, and the Analysis
                # page displays it with ECharts. This path does not construct
                # a Plotly figure or pass through the legacy chart runner.
                from services.polars_chart_service import build_pie_chart
                dataset = self._get_dataset()
                model = build_pie_chart(
                    dataset, self._widget_values, roles=self._roles,
                    layout=self._layout_opts, typography=self._typo_opts,
                )
                self.finished_ok.emit(
                    [(item["uid"], item["title"], item)
                     for item in self._with_display_options([model])])
                return

            if self._aid == "categorical":
                from services.polars_chart_service import build_categorical_charts
                dataset = self._get_dataset()
                models = build_categorical_charts(
                    dataset, self._widget_values, roles=self._roles,
                    layout=self._layout_opts, typography=self._typo_opts,
                )
                self.finished_ok.emit([
                    (model["uid"], model["title"], model)
                    for model in self._with_display_options(models)
                ])
                return

            if self._aid == "statistical":
                from services.polars_chart_service import build_statistical_charts
                dataset = self._get_dataset()
                models = build_statistical_charts(
                    dataset, self._widget_values, roles=self._roles,
                    layout=self._layout_opts, typography=self._typo_opts,
                )
                self.finished_ok.emit([
                    (model["uid"], model["title"], model)
                    for model in self._with_display_options(models)
                ])
                return

            if self._aid == "correlation":
                from services.polars_chart_service import build_correlation_chart
                dataset = self._get_dataset()
                model = build_correlation_chart(
                    dataset, self._widget_values, roles=self._roles,
                    layout=self._layout_opts, typography=self._typo_opts,
                )
                self.finished_ok.emit(
                    [(item["uid"], item["title"], item)
                     for item in self._with_display_options([model])])
                return

            if self._aid == "matrix_heatmap":
                from services.polars_chart_service import build_matrix_heatmap_chart
                dataset = self._get_dataset()
                model = build_matrix_heatmap_chart(
                    dataset, self._widget_values, roles=self._roles,
                    layout=self._layout_opts, typography=self._typo_opts,
                )
                self.finished_ok.emit(
                    [(item["uid"], item["title"], item)
                     for item in self._with_display_options([model])])
                return

            if self._aid == "matrix_table":
                from services.polars_chart_service import build_matrix_table_chart
                dataset = self._get_dataset()
                model = build_matrix_table_chart(
                    dataset, self._widget_values, roles=self._roles,
                    layout=self._layout_opts, typography=self._typo_opts,
                )
                self.finished_ok.emit(
                    [(item["uid"], item["title"], item)
                     for item in self._with_display_options([model])])
                return

            if self._aid == "time_series":
                from services.polars_chart_service import build_time_series_chart
                dataset = self._get_dataset()
                model = build_time_series_chart(
                    dataset, self._widget_values, roles=self._roles,
                    layout=self._layout_opts, typography=self._typo_opts,
                )
                self.finished_ok.emit(
                    [(item["uid"], item["title"], item)
                     for item in self._with_display_options([model])])
                return

            if self._aid == "line_area":
                from services.polars_chart_service import build_line_area_chart
                dataset = self._get_dataset()
                model = build_line_area_chart(
                    dataset, self._widget_values, roles=self._roles,
                    layout=self._layout_opts, typography=self._typo_opts,
                )
                self.finished_ok.emit(
                    [(item["uid"], item["title"], item)
                     for item in self._with_display_options([model])])
                return

            if self._aid == "distribution":
                from services.polars_chart_service import build_distribution_charts
                dataset = self._get_dataset()
                models = build_distribution_charts(
                    dataset, self._widget_values, roles=self._roles,
                    layout=self._layout_opts, typography=self._typo_opts,
                )
                self.finished_ok.emit([
                    (model["uid"], model["title"], model)
                    for model in self._with_display_options(models)
                ])
                return

            if self._aid == "scatter_plot":
                from services.polars_chart_service import build_scatter_chart
                dataset = self._get_dataset()
                model = build_scatter_chart(
                    dataset, self._widget_values, roles=self._roles,
                    layout=self._layout_opts, typography=self._typo_opts,
                )
                self.finished_ok.emit(
                    [(item["uid"], item["title"], item)
                     for item in self._with_display_options([model])])
                return

            if self._aid == "outlier":
                from services.polars_chart_service import build_outlier_charts
                dataset = self._get_dataset()
                columns = (self._widget_values.get("x_cols")
                           or self._widget_values.get("columns")
                           or (self._roles or {}).get("numeric")
                           or dataset.roles().get("numeric", [])[:6])
                models = build_outlier_charts(
                    dataset, columns,
                    multiplier=self._widget_values.get("multiplier", 1.5),
                    typography=self._typo_opts,
                )
                self.finished_ok.emit([
                    (model["uid"], model["title"], model)
                    for model in self._with_display_options(models)
                ])
                return

            if self._aid == "data_quality":
                from services.polars_chart_service import build_data_quality_charts
                dataset = self._get_dataset()
                models = build_data_quality_charts(dataset)
                self.finished_ok.emit([
                    (model["uid"], model["title"], model)
                    for model in self._with_display_options(models)
                ])
                return

            if self._aid == "map_plot":
                from services.polars_chart_service import build_map_plot_chart
                dataset = self._get_dataset()
                model = build_map_plot_chart(
                    dataset, self._widget_values, layout=self._layout_opts,
                    typography=self._typo_opts,
                )
                # Map Plot is an offline native route. Unsupported or empty
                # spatial input reports no chart instead of silently calling
                # the old network-backed Plotly basemap runner.
                self.finished_ok.emit(
                    [(item["uid"], item["title"], item)
                     for item in self._with_display_options([model])])
                return
            if self._aid == "sankey":
                from services.polars_chart_service import build_advanced_chart
                dataset = self._get_dataset()
                config = dict(self._widget_values or {})
                config["chart_type"] = "sankey"
                model = build_advanced_chart(
                    dataset, config, roles=self._roles,
                    layout=self._layout_opts, typography=self._typo_opts,
                )
                self.finished_ok.emit(
                    [(item["uid"], item["title"], item)
                     for item in self._with_display_options([model])])
                return

            from services.analysis_service import run_analysis_with_config

            results = run_analysis_with_config(
                self._aid,
                self._polars_dataset if self._semantic_meta else self._df,
                self._widget_values,
                roles=self._roles,
                data_model=None if self._semantic_meta else self._data_model,
                semantic_catalog=None if self._semantic_meta else self._semantic_catalog,
            )
            apply_display = (self._layout_opts is not None
                             or self._typo_opts is not None)
            out = []
            for uid, title, fig in results:
                if apply_display:
                    from services.polars_chart_service import apply_chart_model_display_options
                    fig = apply_chart_model_display_options(
                        fig, self._layout_opts or {}, self._typo_opts or {})
                    fig["uid"] = uid
                out.append((uid, title, fig))
            self.finished_ok.emit(out)
        except Exception as exc:
            log.error("ChartGenerationWorker failed: %s", exc)
            self.failed.emit(str(exc))


class ExportWorker(QThread):
    """Generate an HTML export in a background thread."""

    finished_ok = Signal(str, str)    # emits html, safe_file
    failed = Signal(str)              # emits error message

    def __init__(self, export_charts, session_name: str, state: dict,
                 orientation: str = "portrait", kpis=None,
                 dashboard_title: str = "", grid_cols_n: int = 2,
                 tile_geometry: Optional[dict] = None,
                 kpi_geometry: Optional[dict] = None,
                 slicers: Optional[list] = None,
                 slicer_geometry: Optional[dict] = None,
                 slicer_values: Optional[dict] = None,
                 report_payload: Optional[dict] = None,
                 report_specs: Optional[dict] = None,
                 geometry_mode: str = "free",
                 pages: Optional[list] = None,
                 timestamp: Optional[dict] = None,
                 story_cards: Optional[list] = None,
                 show_title: bool = True,
                 parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        # ALREADY-BUILT export tuples, not the raw session charts. The session
        # holds bare (uid, title, fig), which carries neither notes nor
        # chart_type, so rebuilding them here would quietly drop both.
        self._charts = list(export_charts or [])
        self._session_name = session_name
        self._state = state
        self._orientation = orientation
        self._kpis = kpis
        self._dashboard_title = dashboard_title
        self._grid_cols_n = grid_cols_n
        # Snapshot the arrangement now: the worker runs on its own thread, so
        # reading it lazily later would race with further user drags.
        self._tile_geometry = dict(tile_geometry or {})
        # KPI placement too: the caller supplies both maps, and accepting only
        # one made EVERY export fail with a TypeError before a byte was written.
        self._kpi_geometry = dict(kpi_geometry or {})
        # Slicers likewise. These three are read on the calling thread and
        # copied, for the same reason as the geometry maps: a slicer click on
        # the canvas must not change what an in-flight export is building.
        self._slicers = list(slicers or [])
        self._slicer_geometry = dict(slicer_geometry or {})
        self._slicer_values = dict(slicer_values or {})
        # The column-pruned dataset + per-chart specs for the in-browser
        # slicer engine. Built on the CALLING thread (only the dashboard has
        # the DataFrame; the export path itself is deliberately headless) and
        # snapshotted here for the same reason as the geometry maps. None is
        # a valid value: without slicers there is no engine to feed, and
        # generate_html_report then emits a purely static document.
        self._report_payload = dict(report_payload) if report_payload else None
        self._report_specs = dict(report_specs) if report_specs else None
        self._geometry_mode = str(geometry_mode or "free")
        # Per-page export slices (dashboard multi-page). None keeps the
        # single-page document byte-identical to before.
        self._pages = list(pages) if pages else None
        # The report timestamp card (or None when switched off). 1b: this was
        # read from a `timestamp` name that was never a parameter -- an
        # unbound NameError the moment an export ran, and the reason the card
        # vanished from saved HTML/PNG.
        self._timestamp = dict(timestamp) if isinstance(timestamp, dict) else None
        self._story_cards = [dict(c) for c in (story_cards or []) if isinstance(c, dict)]
        self._show_title = bool(show_title)

    def run(self) -> None:
        """Run the widget."""
        try:
            from services.export_service import build_export_report

            html, safe_file = build_export_report(
                self._charts, self._session_name, self._state,
                orientation=self._orientation,
                kpis=self._kpis,
                dashboard_title=self._dashboard_title,
                grid_cols_n=self._grid_cols_n,
                tile_geometry=self._tile_geometry,
                kpi_geometry=self._kpi_geometry,
                slicers=self._slicers,
                slicer_geometry=self._slicer_geometry,
                slicer_values=self._slicer_values,
                report_payload=self._report_payload,
                report_specs=self._report_specs,
                geometry_mode=self._geometry_mode,
                pages=self._pages,
                timestamp=self._timestamp,
                story_cards=self._story_cards,
                show_title=self._show_title,
            )
            self.finished_ok.emit(html, safe_file)
        except Exception as exc:
            log.error("ExportWorker failed: %s", exc)
            self.failed.emit(str(exc))


class ReportPreviewWorker(QThread):
    """Build the live dashboard document in a background thread.

    Separate from ExportWorker on purpose. That one owns a file dialog and a
    PNG render; this one fires every time a setting changes, so it does nothing
    but produce an HTML string and carries no dialogs, no prompts and no
    save-file responsibility that a 250 ms debounce would have to wait through.

    Emits the request's ``token`` alongside the HTML so the page can discard a
    render that finished after a newer one already replaced it.
    """

    # token, html, deferred payload text ("" = the rows are embedded)
    # Three values, but note that a slot taking only (token, html) is still
    # valid: PySide drops trailing arguments, and the page's own slot defaults
    # the third. Existing two-argument callers therefore keep working.
    ready = Signal(int, str, str)
    failed = Signal(int, str)       # token, error message

    def __init__(self, export_charts, session_name: str, state: dict,
                 token: int,
                 orientation: str = "portrait", kpis=None,
                 dashboard_title: str = "", grid_cols_n: int = 2,
                 tile_geometry: Optional[dict] = None,
                 kpi_geometry: Optional[dict] = None,
                 slicers: Optional[list] = None,
                 slicer_geometry: Optional[dict] = None,
                 slicer_values: Optional[dict] = None,
                 geometry_mode: str = "free",
                 extra_css: str = "", report_payload: Optional[dict] = None,
                 report_specs: Optional[dict] = None,
                 timestamp: Optional[dict] = None,
                 story_cards: Optional[list] = None,
                 show_title: bool = True,
                 canvas_sidecar: bool = True, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        # ALREADY-BUILT export tuples, exactly as ExportWorker takes them, so
        # the canvas and the saved file are built from the same data. Handing
        # this the raw session charts instead is what made notes appear in the
        # exported file and not on the canvas.
        self._charts = list(export_charts or [])
        self._session_name = session_name
        self._state = dict(state or {})
        self._token = int(token)
        self._orientation = orientation
        self._kpis = list(kpis or [])
        self._dashboard_title = dashboard_title
        self._grid_cols_n = grid_cols_n
        # Snapshot on the calling thread: this runs on its own, so reading
        # these lazily would race with further user gestures.
        self._tile_geometry = dict(tile_geometry or {})
        self._kpi_geometry = dict(kpi_geometry or {})
        # Slicers are part of the SAME document the saved file is built from,
        # so they are snapshotted here on the calling thread rather than read
        # back from the session when the worker runs.
        self._slicers = list(slicers or [])
        self._slicer_geometry = dict(slicer_geometry or {})
        self._slicer_values = dict(slicer_values or {})
        self._geometry_mode = str(geometry_mode or "free")
        self._extra_css = str(extra_css or "")
        self._report_payload = dict(report_payload or {})
        self._report_specs = dict(report_specs or {})
        # Keep the interactive payload OUT of the parsed document and hand it
        # back as a string the canvas attaches after the paint. Measured on a
        # 1.3 M-row board: first painted card 2.03 s -> 0.31 s. Saved exports
        # pass False and stay one self-contained file.
        self._canvas_sidecar = bool(canvas_sidecar)
        # 1b: the timestamp CARD was accepted here and then dropped -- it was
        # never stored and never forwarded to build_export_report, so the live
        # canvas never showed a date even with "Show report timestamp" ticked.
        # Snapshot it on the calling thread like every other geometry blob.
        self._timestamp = dict(timestamp) if isinstance(timestamp, dict) else None
        self._story_cards = [dict(c) for c in (story_cards or []) if isinstance(c, dict)]
        self._show_title = bool(show_title)
        # 1a: `pages=` is NOT a parameter of this worker (a paged board is a
        # static artifact; build_export_report raises when editor=True). The
        # canvas is single-page by design -- the page tab swaps the bridge's
        # charts and regenerates -- so the paged payload is deliberately not
        # accepted here. Accept and ignore it so a caller that passes it cannot
        # crash every preview with TypeError: unexpected keyword argument.
        # Deliberately no __init__ parameter: see _pages_payload / _switch_page.

    # Below this size the payload goes into the document: deferring a ~40 KB
    # blob would only cost an extra round-trip after paint and gain nothing.
    DEFER_MIN_BYTES = 256 * 1024

    def _defer_payload(self) -> bool:
        """Whether to build the document WITHOUT the data and attach it after.

        Live canvas only, and only when the payload is big enough to matter.
        A saved HTML/PNG export must stay one self-contained file, and a
        canvas without QtWebEngine has nothing to attach the rows with, so
        both get the embedded form (``canvas_sidecar`` False).
        """
        if not self._canvas_sidecar:
            return False
        payload = self._report_payload or {}
        if not payload.get("columns"):
            return False
        try:
            from modules.report_data import payload_json_size
            return payload_json_size(payload) >= self.DEFER_MIN_BYTES
        except Exception:
            return False

    def run(self) -> None:
        """Run the widget."""
        try:
            # A newer regen may have superseded this build while it sat in the
            # queue. Bail before the multi-second build_export_report rather
            # than running it for a result that gets discarded -- the canvas
            # freeze under rapid edits.
            if self.isInterruptionRequested():
                return
            from services.export_service import build_export_report

            deferred = self._defer_payload()
            html, _safe = build_export_report(
                self._charts, self._session_name, self._state,
                orientation=self._orientation,
                kpis=self._kpis,
                dashboard_title=self._dashboard_title,
                grid_cols_n=self._grid_cols_n,
                tile_geometry=self._tile_geometry,
                kpi_geometry=self._kpi_geometry,
                slicers=self._slicers,
                slicer_geometry=self._slicer_geometry,
                slicer_values=self._slicer_values,
                geometry_mode=self._geometry_mode,
                # The report payload is column-pruned and built in the input
                # worker. Embed it in the preview so slicers filter this
                # already-loaded ECharts board in place; the UI does not
                # rebuild and reload the document on each selection.
                extra_css=self._extra_css,
                editor=True,
                report_payload=self._report_payload,
                report_specs=self._report_specs,
                # 1b: forward the timestamp card. Without this the canvas and
                # the saved file disagreed about whether a date was shown.
                timestamp=self._timestamp,
                defer_payload=deferred,
                story_cards=self._story_cards,
                show_title=self._show_title,
            )
            # Serialise the payload only when the document was built without
            # it; "" tells the canvas everything is already inline.
            if self.isInterruptionRequested():
                return
            payload_text = ""
            if deferred:
                try:
                    from modules.echarts_export import _dumps_payload_cached
                    payload_text = _dumps_payload_cached(self._report_payload)
                except Exception as exc:
                    log.error("deferred payload serialisation failed: %s", exc)
                    payload_text = ""
            if self.isInterruptionRequested():
                return
            self.ready.emit(self._token, html, payload_text)
        except Exception as exc:
            log.error("ReportPreviewWorker failed: %s", exc)
            self.failed.emit(self._token, str(exc))


class ReportInputsWorker(QThread):
    """Assemble preview/export inputs off the UI thread.

    ``_export_inputs()`` re-runs slicer-affected chart recipes over the full
    DataFrame, downsamples figures, and JSON-serialises the report payload --
    all synchronous on the caller. Called after every drag release, every
    slicer click and every export, it was the "whole app freezes for a few
    seconds" report. The page snapshots cheap bridge state (plain dicts +
    the df reference) and this worker does the assembly; the result feeds
    ReportPreviewWorker/ExportWorker exactly as before. ``token`` lets the
    page discard a stale assembly when a newer one was requested.
    """

    ready = Signal(int, object)     # emits token, inputs dict
    failed = Signal(int, str)       # emits token, error message

    def __init__(self, token: int, snapshot: dict, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._token = token
        self._snapshot = snapshot

    def run(self) -> None:
        """Run the widget."""
        try:
            from services.chart_service import run_chart_recipe
            from services.slicer_service import (
                active_slicers, affected_charts, filter_frame,
                filter_frames_by_chart, slicers_for_kpi,
            )
            from services.export_service import build_export_charts
            from services.filter_service import distinct_values

            charts = list(self._snapshot.get("charts") or [])
            slicers = list(self._snapshot.get("slicers") or [])
            df = self._snapshot.get("df")
            dataset = self._snapshot.get("polars_dataset")
            data_model = self._snapshot.get("data_model")
            meta_map = self._snapshot.get("meta_map") or {}
            recipes = self._snapshot.get("recipes") or {}
            payload_recipes = self._snapshot.get("payload_recipes") or recipes
            payload_slicers = self._snapshot.get("payload_slicers") or slicers
            cols = int(self._snapshot.get("grid_cols_n", 2))
            kpis = list(self._snapshot.get("kpis") or [])
            payload_kpis = list(self._snapshot.get("payload_kpis") or kpis)

            has_df = df is not None and not (
                df.is_empty() if hasattr(df, "is_empty") and callable(df.is_empty)
                else getattr(df, "empty", len(df) == 0)
            )

            # Build the browser's column-pruned payload first. With this
            # payload present, the already-loaded ECharts document can filter
            # and update itself; Python only needs to rebuild chart snapshots
            # when interactive data is unavailable.
            is_html_export = bool(self._snapshot.get("is_html_export"))
            pushdown_mode = (
                False if is_html_export
                else (bool(self._snapshot.get("pushdown_mode")) or (data_model is not None))
            )
            total_rows = int(
                self._snapshot.get("row_count")
                or (df.height if hasattr(df, "height") else (len(df) if has_df else 0))
                or 0
            )
            report_payload = None
            if pushdown_mode and (dataset is not None or has_df):
                report_payload = {
                    "columns": [],
                    "rows": [],
                    "dtypes": {},
                    "total_rows": total_rows,
                    "pushdown": True,
                }
            elif data_model is not None:
                try:
                    from modules.report_data import build_model_report_payload
                    report_payload = build_model_report_payload(
                        data_model, payload_recipes, payload_slicers, payload_kpis,
                        meta_map=meta_map,
                    )
                except Exception:
                    log.debug("model report payload not built; static export",
                              exc_info=True)
                    report_payload = None
            elif dataset is not None or has_df:
                try:
                    from modules.report_data import (
                        build_report_payload, build_report_payload_polars,
                    )
                    if dataset is not None:
                        report_payload = build_report_payload_polars(
                            dataset, payload_recipes, payload_slicers, payload_kpis)
                    if (not report_payload or not report_payload.get("columns")) and has_df:
                        report_payload = build_report_payload(
                            df, payload_recipes, payload_slicers, payload_kpis)
                    if report_payload and data_model is not None:
                        _sem_cat = getattr(data_model, "semantic_catalog", None)
                        if _sem_cat is not None:
                            try:
                                from modules.report_data import serialize_semantic_metrics
                                _ser_m = serialize_semantic_metrics(_sem_cat, data_model)
                                if _ser_m:
                                    report_payload["semantic_metrics"] = _ser_m
                            except Exception:
                                log.debug("single-table semantic metrics serialization skipped", exc_info=True)
                except Exception:
                    log.debug("report payload not built; static export",
                              exc_info=True)
                    report_payload = None

            if self.isInterruptionRequested():
                return
            has_live_data = bool(
                report_payload
                and (report_payload.get("columns") or report_payload.get("tables"))
                and not report_payload.get("pushdown")
            )

            # Geometry stays on the page (_current_geometry reads bridge
            # state + does a grid-blob migration; duplicating it here would
            # drift). The worker returns filtered charts + payload; the page
            # merges its cheap geometry maps afterwards.
            if (not has_live_data and charts and active_slicers(slicers)
                    and has_df and recipes):
                try:
                    hit = set(affected_charts(recipes, slicers))
                    # Each chart re-runs against only the slicers that
                    # constrain it (report-scope = all; chart-scope = target),
                    # with each distinct filter set computed once. A report
                    # slicer is universal, so this re-runs every chart, but a
                    # report-only board still filters the data a single time.
                    target_uids = [c[0] for c in charts if c[0] in hit]
                    if data_model is not None:
                        frames = data_model.filter_frames_for_charts(
                            meta_map, slicers, target_uids
                        )
                    else:
                        frames = filter_frames_by_chart(df, slicers, target_uids)
                except Exception:
                    log.warning("ReportInputsWorker: filter failed; "
                                "charts left unfiltered", exc_info=True)
                    frames = {}
                if frames:
                    from services.chart_service import (
                        frame_fingerprint, recipe_cache_get,
                        recipe_cache_key, recipe_cache_put,
                    )
                    from services.slicer_service import slicers_for_chart
                    # Content fingerprint of the parent frame, computed once
                    # per regen. None -> cache bypassed for this pass
                    # (correctness first: a frame we cannot fingerprint is
                    # never served from cache).
                    df_fingerprint = None if data_model is not None else frame_fingerprint(df)
                    out = []
                    for chart in charts:
                        # A newer regen superseded this one: stop re-running
                        # recipes mid-way rather than finishing work whose
                        # result will be thrown away. This is what stops a
                        # burst of drags from piling up concurrent full
                        # re-runs over millions of rows -- the "canvas freeze"
                        # report.
                        if self.isInterruptionRequested():
                            return
                        uid = chart[0]
                        if uid not in frames:
                            out.append(chart)
                            continue
                        cache_key = None
                        if df_fingerprint:
                            try:
                                cache_key = recipe_cache_key(
                                    df_fingerprint,
                                    slicers_for_chart(slicers, uid),
                                    recipes.get(uid) or {})
                                cached = recipe_cache_get(cache_key)
                            except Exception:
                                cache_key, cached = None, None
                            if cached is not None:
                                out.append((uid, chart[1], cached[2],
                                            *chart[3:]))
                                continue
                        rebuilt = run_chart_recipe(recipes[uid], frames[uid])
                        if rebuilt is not None and cache_key:
                            try:
                                recipe_cache_put(cache_key, rebuilt)
                            except Exception:
                                log.debug("recipe cache put failed",
                                          exc_info=True)
                        out.append((uid, chart[1], rebuilt[2], *chart[3:])
                                   if rebuilt else chart)
                    charts = out

            if not has_live_data and kpis and active_slicers(slicers) and has_df:
                try:
                    kpi_slicers = slicers_for_kpi(slicers)
                    if kpi_slicers:
                        if data_model is not None:
                            kpis = data_model.recompute_kpis_for_model(kpis, slicers)
                        else:
                            from services import kpi_service as kpi_svc
                            kpis = kpi_svc.recompute_all(kpis, filter_frame(df, kpi_slicers))
                except Exception:
                    log.debug("ReportInputsWorker: static KPI recompute skipped", exc_info=True)

            if self.isInterruptionRequested():
                return
            meta_map = self._snapshot.get("meta_map") or {}
            notes = self._snapshot.get("notes") or {}
            chart_themes = (
                self._snapshot.get("chart_themes")
                or (self._snapshot.get("state") or {}).get("ex_chart_themes")
                or {}
            )
            export_charts = build_export_charts(
                charts, meta_map=meta_map, notes=notes,
                chart_themes=chart_themes)

            slicer_values: dict = {}
            if dataset is not None or has_df:
                for i, s in enumerate(slicers):
                    if self.isInterruptionRequested():
                        return
                    if not isinstance(s, dict):
                        continue
                    if str(s.get("widget") or s.get("widget_kind") or "").lower() \
                            not in ("list", "dropdown", "search"):
                        continue
                    try:
                        column = str(s.get("column") or "")
                        if data_model is not None:
                            vals = data_model.distinct_values_for_slicer(s, limit=500)
                            if vals:
                                slicer_values[str(i)] = vals
                        elif dataset is not None and column in dataset.schema:
                            import polars as pl
                            candidates = (dataset.frame.select(
                                pl.col(column).drop_nulls().unique(
                                    maintain_order=True).head(500))
                                .collect()[column].to_list())
                            slicer_values[str(i)] = [str(value) for value in candidates]
                        elif df is not None:
                            slicer_values[str(i)] = distinct_values(df, column)
                    except Exception:
                        continue

            self.ready.emit(self._token, {
                "charts": charts,
                "kpis": kpis,
                "export_charts": export_charts,
                "slicer_values": slicer_values,
                "report_payload": report_payload,
            })
        except Exception as exc:
            log.error("ReportInputsWorker failed: %s", exc)
            self.failed.emit(self._token, str(exc))


class SnapshotWorker(QThread):
    """Save a DataFrame snapshot in a background thread."""

    finished_ok = Signal()
    failed = Signal(str)

    def __init__(self, user_id: int, df: pd.DataFrame, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._user_id = user_id
        self._df = df

    def run(self) -> None:
        """Run the widget."""
        try:
            from services.session_service import SessionManager
            sm = SessionManager()
            sm.save_df_snapshot(self._user_id, self._df)
            self.finished_ok.emit()
        except Exception as exc:
            log.error("SnapshotWorker failed: %s", exc)
            self.failed.emit(str(exc))


class TransformWorker(QThread):
    """Run a data transform operation in a background thread.

    Generic worker that takes a callable and its arguments, runs it,
    and emits the result. Used for text clean, find/replace, column ops, etc.
    """

    finished_ok = Signal(object)   # emits result (DataFrame or Series)
    failed = Signal(str)           # emits error message
    progress = Signal(int)         # emits percentage (0-100)

    def __init__(self, func: Callable, *args, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._func = func
        self._args = args

    def run(self) -> None:
        """Run the widget."""
        try:
            self.progress.emit(10)
            result = self._func(*self._args)
            self.progress.emit(100)
            self.finished_ok.emit(result)
        except Exception as exc:
            log.error("TransformWorker failed: %s", exc)
            self.failed.emit(str(exc))


class ExcelMergeWorker(QThread):
    """Merge sheets or tables in a background thread via Polars & fastexcel."""

    finished_ok = Signal(object)   # emits (pl.DataFrame, merge_log)
    failed = Signal(str)           # emits error message

    def __init__(self, fact_source, join_configs: list[dict], parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._fact_source = fact_source
        self._join_configs = list(join_configs or [])

    def run(self) -> None:
        """Run the widget."""
        try:
            from services.dataset_composer import ComposeSource, compose_join

            fact = (
                self._fact_source
                if isinstance(self._fact_source, (ComposeSource, str, Path, dict))
                else {"name": "fact", "frame": self._fact_source}
            )
            res = compose_join(fact, self._join_configs)
            self.finished_ok.emit((res.df, res.log_lines))
        except Exception as exc:
            log.error("ExcelMergeWorker failed: %s", exc)
            self.failed.emit(str(exc))


class DatasetComposeWorker(QThread):
    """Combine multiple CSV/Parquet/Excel datasets via union or join off-thread."""

    finished_ok = Signal(object, str, str)  # (pl.DataFrame, summary, display_name)
    polars_ready = Signal(object)            # emits PolarsDataset
    model_ready = Signal(object)             # emits Optional[RelationshipModel]
    failed = Signal(str)

    def __init__(self, spec: dict, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._spec = dict(spec or {})

    def run(self) -> None:
        """Run the widget."""
        try:
            from services.dataset_composer import (
                compose_join,
                compose_union,
                compose_union_duckdb,
            )
            from services.polars_engine import PolarsDataset

            mode = str(self._spec.get("mode") or "union").lower()
            out_parquet = self._spec.get("out_parquet")
            model = None
            if mode == "model":
                from services.relationship_model import build_model_from_sources
                model, log_lines = build_model_from_sources(
                    self._spec.get("sources") or [],
                    self._spec.get("relationships") or [],
                    default_table=str(self._spec.get("default_table") or ""),
                    roles=self._spec.get("roles"),
                    positions=self._spec.get("positions"),
                    cloud_sources=self._spec.get("cloud_sources"),
                    preloaded_frames=self._spec.get("preloaded_frames"),
                    persist=True,
                )
                # Generate Calendar Date Table FIRST so Calendar sort_by rules & persistence apply cleanly
                if self._spec.get("auto_calendar"):
                    from services.relationship_model import Relationship
                    raw_rels = self._spec.get("relationships") or []
                    explicit_cal_rels = [
                        r for r in raw_rels
                        if isinstance(r, dict)
                        and (r.get("from_table") == "Calendar" or r.get("to_table") == "Calendar")
                    ]
                    cal_mt = model.generate_calendar_table(auto_link=not bool(explicit_cal_rels))
                    for rd in explicit_cal_rels:
                        ft, tt = rd.get("from_table", ""), rd.get("to_table", "")
                        if ft in model.tables and tt in model.tables:
                            model.add_relationship(Relationship.from_dict(rd))
                    try:
                        model.persist_tables()
                    except Exception:
                        pass
                    log_lines.append(
                        f"Generated Calendar Date Table ({cal_mt.rows} days, auto Sort-by-Column & Date Table marked)."
                    )
                for _tbl, _smap in (self._spec.get("sort_by") or {}).items():
                    if isinstance(_smap, dict):
                        for _col, _scol in _smap.items():
                            try:
                                model.set_sort_by(_tbl, _col, _scol)
                            except Exception:
                                pass
                df = model.default_frame()
                if df is None:
                    raise ValueError("Relationship model produced no default table.")
                summary = "\n".join(log_lines)
                label = str(self._spec.get("label") or f"{model.default_table}_model")
            elif mode == "join":
                res = compose_join(
                    self._spec["fact_source"],
                    self._spec.get("join_configs") or [],
                    out_parquet=out_parquet,
                )
                df = res.df
                summary = "\n".join(res.log_lines)
                label = str(self._spec.get("label") or "merged_dataset")
            else:
                sources = list(self._spec.get("sources") or [])
                source_col = self._spec.get("source_column")
                use_duckdb = bool(self._spec.get("use_duckdb", False))
                all_paths = all(
                    isinstance(s, (str, Path))
                    or (isinstance(s, dict) and s.get("path") and not s.get("sheet_name") and s.get("frame") is None)
                    for s in sources
                )
                if use_duckdb and all_paths:
                    paths = [s if isinstance(s, (str, Path)) else s["path"] for s in sources]
                    res = compose_union_duckdb(
                        paths,
                        source_column=source_col,
                        out_parquet=out_parquet,
                    )
                else:
                    res = compose_union(
                        sources,
                        source_column=source_col,
                        out_parquet=out_parquet,
                    )
                df = res.df
                summary = "\n".join(res.log_lines)
                label = str(self._spec.get("label") or f"combined_{len(sources)}_files")

            if self.isInterruptionRequested():
                return
            dataset = PolarsDataset.from_polars(
                df,
                source=f"composed:{label}",
                revision=f"compose:{df.height}x{df.width}",
            )
            self.model_ready.emit(model)
            self.polars_ready.emit(dataset)
            self.finished_ok.emit(df, summary, label)
        except Exception as exc:
            log.error("DatasetComposeWorker failed: %s", exc)
            self.failed.emit(str(exc))


class PayloadColumnsWorker(QThread):
    """Stream newly referenced columns into the live report worker without reload.

    When a chart, KPI, or slicer is added or edited after the canvas has
    already loaded, its columns might not be in the initial ``#report-payload``
    JSON. Rather than rebuilding the whole HTML report (which reloads every
    ECharts instance and stalls 555k-row sessions), this worker extracts ONLY
    the missing columns in vectorized Polars/Arrow (~25ms per column) and emits
    their JSON dict for ``window.__lytrizeAppendPayloadColumns``.
    """

    ready = Signal(int, object, object)  # token, list[str] cols, dict payload
    failed = Signal(int, str)

    def __init__(self, token: int, columns: list[str],
                 polars_dataset=None, df=None, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._token = int(token)
        self._columns = [str(c) for c in (columns or []) if c]
        self._dataset = polars_dataset
        self._df = df

    def run(self) -> None:
        """Run the widget."""
        try:
            from modules.report_data import build_columns_payload
            payload = build_columns_payload(
                self._df,
                self._dataset,
                self._columns,
            )
            if self.isInterruptionRequested():
                return
            self.ready.emit(self._token, list(self._columns), payload or {})
        except Exception as exc:
            log.debug("PayloadColumnsWorker failed: %s", exc, exc_info=True)
            self.failed.emit(self._token, str(exc))


class SlicerPushdownWorker(QThread):
    """Evaluate active slicers in Python (Polars/DuckDB) without browser raw rows.

    Returns compact ChartModels, recomputed KPIs, and cascading slicer option
    lists (~10-150 KB JSON) for ``window.__lytrizeApplyPushdown``. Keeps slicing
    sub-100ms on 1M+ row datasets with zero Chromium heap bloat.
    """

    ready = Signal(int, object)
    failed = Signal(int, str)

    def __init__(
        self,
        token: int,
        *,
        charts: list,
        recipes: dict,
        meta_map: dict,
        notes: dict,
        kpis: list,
        slicers: list,
        polars_dataset=None,
        df=None,
        data_model=None,
        semantic_catalog=None,
        total_rows: int = 0,
        parent=None,
    ) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._token = int(token)
        self._charts = list(charts or [])
        self._recipes = dict(recipes or {})
        self._meta_map = dict(meta_map or {})
        self._notes = dict(notes or {})
        self._kpis = list(kpis or [])
        self._slicers = list(slicers or [])
        self._dataset = polars_dataset
        self._df = df
        self._data_model = data_model
        self._semantic_catalog = semantic_catalog or (
            getattr(data_model, "semantic_catalog", None) if data_model is not None else None
        )
        self._total_rows = int(total_rows or 0)

    def run(self) -> None:
        """Run the widget."""
        try:
            import polars as pl
            from services.chart_service import (
                frame_fingerprint, recipe_cache_get,
                recipe_cache_key, recipe_cache_put, run_chart_recipe,
            )
            from services.export_service import build_export_charts
            from services.slicer_service import (
                active_slicers, affected_charts, filter_frame,
                filter_frames_by_chart, slicers_for_chart, slicers_for_kpi,
            )

            df = self._df
            if df is None and self._dataset is not None:
                df = self._dataset.frame.collect()
            if df is None:
                return
            if self.isInterruptionRequested():
                return

            total = int(self._total_rows or (df.height if hasattr(df, "height") else len(df)))
            active = active_slicers(self._slicers)
            charts = list(self._charts)

            if charts and self._recipes:
                if self._data_model is not None:
                    if active:
                        hit = set(affected_charts(self._recipes, self._slicers))
                        target_uids = [c[0] for c in charts if c[0] in hit]
                    else:
                        target_uids = [c[0] for c in charts if c and c[0] in self._recipes]
                    frames = self._data_model.filter_frames_for_charts(
                        self._meta_map, self._slicers if active else [], target_uids
                    )
                elif active:
                    hit = set(affected_charts(self._recipes, self._slicers))
                    frames = filter_frames_by_chart(
                        df, self._slicers,
                        [c[0] for c in charts if c[0] in hit],
                    )
                else:
                    frames = {c[0]: df for c in charts if c and c[0] in self._recipes}

                df_fp = None if self._data_model is not None else frame_fingerprint(df)
                rebuilt_charts = []
                for chart in charts:
                    if self.isInterruptionRequested():
                        return
                    uid = chart[0]
                    if uid not in frames or uid not in self._recipes:
                        rebuilt_charts.append(chart)
                        continue
                    eff_slicers = slicers_for_chart(self._slicers, uid) if active else []
                    cache_key = None
                    if df_fp:
                        try:
                            cache_key = recipe_cache_key(df_fp, eff_slicers, self._recipes[uid])
                            cached = recipe_cache_get(cache_key)
                        except Exception:
                            cache_key, cached = None, None
                        if cached is not None:
                            rebuilt_charts.append((uid, chart[1], cached[2], *chart[3:]))
                            continue
                    rebuilt = run_chart_recipe(
                        self._recipes[uid],
                        frames[uid],
                        data_model=self._data_model,
                        semantic_catalog=self._semantic_catalog,
                        active_filters=eff_slicers,
                    )
                    if rebuilt is not None:
                        if cache_key:
                            try:
                                recipe_cache_put(cache_key, rebuilt)
                            except Exception:
                                pass
                        rebuilt_charts.append((uid, chart[1], rebuilt[2], *chart[3:]))
                    else:
                        from modules.chart_model import make_chart_model
                        empty_fig = make_chart_model(
                            uid=str(uid),
                            chart_type="categorical",
                            title=str(chart[1] or "No data for this selection"),
                            data={"dimensions": [], "series": []},
                            display={
                                "empty_message": "No data for this selection",
                                "chart_background": "transparent",
                                "legend": {"show": False},
                            },
                            source={"engine": "polars"},
                        )
                        rebuilt_charts.append((uid, chart[1], empty_fig, *chart[3:]))
                charts = rebuilt_charts

            if self.isInterruptionRequested():
                return

            export_charts = build_export_charts(
                charts, meta_map=self._meta_map, notes=self._notes,
            )
            charts_by_uid = {}
            for item in export_charts:
                if isinstance(item, (list, tuple)) and len(item) >= 3 and isinstance(item[2], dict):
                    charts_by_uid[str(item[0])] = item[2]

            kpi_out = []
            if self._kpis:
                try:
                    if self._data_model is not None:
                        fresh_kpis = self._data_model.recompute_kpis_for_model(
                            self._kpis, self._slicers if active else []
                        )
                    else:
                        kpi_slicers = slicers_for_kpi(self._slicers)
                        kpi_df = filter_frame(df, kpi_slicers) if (active and kpi_slicers) else df
                        from services import kpi_service as kpi_svc
                        fresh_kpis = kpi_svc.recompute_all(
                            self._kpis,
                            kpi_df,
                            data_model=self._data_model,
                            semantic_catalog=self._semantic_catalog,
                            active_filters=kpi_slicers if active else None,
                        )
                    for idx, k in enumerate(fresh_kpis):
                        kpi_out.append({
                            "index": idx,
                            "prefix": str(k.get("prefix") or ""),
                            "value": str(k.get("value") if k.get("value") is not None else "--"),
                            "suffix": str(k.get("suffix") or ""),
                            "delta": k.get("delta"),
                            "trend": k.get("trend") or [],
                            "trend_change_pct": k.get("trend_change_pct"),
                            "trend_direction": k.get("trend_direction"),
                            "sparkline": k.get("sparkline"),
                        })
                except Exception:
                    log.debug("pushdown KPI recompute failed", exc_info=True)

            if self.isInterruptionRequested():
                return

            slicer_options = {}
            for idx, s in enumerate(self._slicers):
                if not isinstance(s, dict):
                    continue
                w = str(s.get("widget") or s.get("widget_kind") or "").lower()
                if w not in ("list", "dropdown", "search"):
                    continue
                col = str(s.get("column") or "")
                suid = str(s.get("uid") or f"slicer-{idx}")
                if not col:
                    continue
                others = [o for o_i, o in enumerate(self._slicers) if o_i != idx]
                try:
                    if self._data_model is not None:
                        vals = self._data_model.distinct_values_for_slicer(
                            s, other_slicers=others, limit=500
                        )
                    else:
                        if col not in df.columns:
                            continue
                        sub_df = filter_frame(df, others) if active_slicers(others) else df
                        vals = (
                            sub_df.lazy()
                            .select(pl.col(col).drop_nulls().unique(maintain_order=True).head(500))
                            .collect()[col]
                            .to_list()
                        )
                    slicer_options[suid] = [{"value": str(v), "label": str(v)} for v in vals]
                except Exception:
                    continue

            selected_count = total
            if active:
                try:
                    if self._data_model is not None:
                        sel_df = self._data_model.resolve_slicers_for_table(
                            self._data_model.default_table,
                            self._slicers,
                            include_lookup_dims=False,
                        )
                    else:
                        sel_df = filter_frame(df, self._slicers)
                    selected_count = int(sel_df.height if hasattr(sel_df, "height") else len(sel_df))
                except Exception:
                    selected_count = total

            if self.isInterruptionRequested():
                return
            self.ready.emit(self._token, {
                "chartsByUid": charts_by_uid,
                "kpis": kpi_out,
                "slicerOptions": slicer_options,
                "selected": selected_count,
                "total": total,
            })
        except Exception as exc:
            log.debug("SlicerPushdownWorker failed: %s", exc, exc_info=True)
            self.failed.emit(self._token, str(exc))




# ---------------------------------------------------------------------------
# App-level non-blocking worker retirement (avoids UI-thread wait() on dialog close)
# ---------------------------------------------------------------------------

_APP_RETIRING_WORKERS: list = []


def retire_worker(worker) -> None:
    """Cancel and retire a running QThread without blocking the Qt main thread."""
    if worker is None:
        return
    try:
        if hasattr(worker, "request_cancel"):
            worker.request_cancel()
        elif hasattr(worker, "requestInterruption"):
            worker.requestInterruption()
        if hasattr(worker, "isRunning") and worker.isRunning():
            try:
                worker.setParent(None)
            except Exception:
                pass
            if worker not in _APP_RETIRING_WORKERS:
                _APP_RETIRING_WORKERS.append(worker)
            try:
                worker.finished.connect(
                    lambda wk=worker: _APP_RETIRING_WORKERS.remove(wk)
                    if wk in _APP_RETIRING_WORKERS
                    else None
                )
                worker.finished.connect(worker.deleteLater)
            except Exception:
                pass
        else:
            worker.deleteLater()
    except RuntimeError:
        pass


def drain_retiring_workers(timeout_ms: int = 1500) -> None:
    """Bounded drain for app-level retired workers during MainWindow.closeEvent."""
    for wk in list(_APP_RETIRING_WORKERS):
        if wk is None:
            continue
        try:
            try:
                import shiboken6 as _shb
                if not _shb.isValid(wk):
                    continue
            except Exception:
                pass
            if hasattr(wk, "isRunning") and wk.isRunning():
                if hasattr(wk, "request_cancel"):
                    wk.request_cancel()
                elif hasattr(wk, "requestInterruption"):
                    wk.requestInterruption()
                wk.quit()
                wk.wait(timeout_ms)
        except RuntimeError:
            pass
        except Exception:
            pass
    _APP_RETIRING_WORKERS.clear()
