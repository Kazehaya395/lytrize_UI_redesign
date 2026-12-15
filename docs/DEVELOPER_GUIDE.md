# Lytrize Developer Guide (v2.0.0 Architecture & Codebase Manual)

This document is the authoritative technical reference for `lytrize_desktop` (`v2.0.0`), reflecting the verified architecture, module contracts, memory budgets, export parity engine, and testing workflows.

---

## 1. High-Level Architecture

Lytrize is a local-first desktop BI application (Windows and Linux) combining a **PySide6 (Qt 6)** native shell, a **Polars + DuckDB** columnar analytics backend, an **Apache ECharts 6 + MapLibre GL** visualization layer hosted inside `QWebEngineView`, and a **SQLite (WAL)** persistence store.

```
┌─────────────────────────────────────────────────────────────────────────┐
│ desktop/ (PySide6 UI, QWebEngineView, QThread Workers, SessionBridge)   │
│  ├─ pages/        Home, Upload/Data Studio, Visual Lab, Board Canvas,   │
│  │                Vault & Sync, Column Manager, Data Cleaner, Metrics   │
│  ├─ widgets/      ChartCard, EChartsView, NewTableDialog, PageTabBar,   │
│  │                analysis_settings/ (19 visuals), ReportExporter       │
│  └─ session_bridge.py  Qt Signals + In-Memory State + Draft Auto-Save   │
├─────────────────────────────────────────────────────────────────────────┤
│ backend/services/ (Core Engines — Zero Qt Dependency)                   │
│  ├─ polars_engine.py, data_engine.py (DuckDB), data_source.py (SQL/FS)  │
│  ├─ relationship_model.py, derived_table_service.py, semantic_model.py  │
│  ├─ metric_engine.py, expression_engine.py, transform_service.py        │
│  ├─ polars_chart_service.py, polars_map_chart_service.py                │
│  ├─ filter_service.py, slicer_service.py, chart_display.py              │
│  ├─ export_service.py, session_bundle.py, session_refresh_service.py    │
│  └─ cloud_connectors/ (Google Drive, OneDrive/SharePoint, DPAPI Store)  │
├─────────────────────────────────────────────────────────────────────────┤
│ backend/modules/ & backend/assets/echarts/ (Rendering & Persistence)    │
│  ├─ database.py (SQLite WAL), echarts_export.py, report_editor.py       │
│  ├─ report_data.py, chartspec.py, chart_builders/                       │
│  └─ lytrize_adapter.js, lytrize_live_filter.js, lytrize_map_gl.js/3d.js │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Local Development Setup

### Prerequisites
- **Python 3.11+**
- **Node.js 18+** (for JS syntax validation and headless `lytrize_live_filter.js` / `lytrize_adapter.js` tests)

### Environment Setup & Launch
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate   |   Linux: source .venv/bin/activate
pip install -r requirements.txt
python -m desktop.app
```

### Key Environment Variables
| Variable | Purpose |
| :--- | :--- |
| `LYTRIZE_DUCKDB_MEMORY_LIMIT` | Override dynamic DuckDB memory cap (e.g., `2GB`). Default auto-scales to `<=1024MB` on ≤8 GB RAM systems. |
| `LYTRIZE_DUCKDB_THREADS` | Override DuckDB thread count (default `min(4, cpu_count)`). |
| `LYTRIZE_MAX_CLOUD_DOWNLOAD_MB` | Cap cloud file download size in MB (default `500`). |
| `LYTRIZE_GOOGLE_CLIENT_ID` / `LYTRIZE_MS_CLIENT_ID` | Optional env overrides for OAuth client IDs (never hardcode secrets in tracked files; clean checkouts automatically fall back to `_credentials_fallback.py`). |
| `LYTRIZE_ALLOW_CUSTOM_PLUGINS` | Set to `1` to opt in to loading external database plugins from `$LYTRIZE_PLUGINS_DIR` (POSIX permission checks still apply). |
| `LYTRIZE_ENABLE_EXPERIMENTAL_CONNECTORS` | Set to `1` to reveal connectors marked `experimental=True` in Data Studio → Database. |

> **Security Rule**: Never read, log, commit, or package `backend/services/cloud_connectors/app_credentials.py` in public patches or delta archives.

---

## 3. Core Module Map

### `desktop/`
| File / Directory | Responsibility |
| :--- | :--- |
| `desktop/app.py`, `main_window.py` | Application bootstrap, theme manager, sidebar navigation, draft recovery prompt. |
| `desktop/session_bridge.py` | Central Qt signal bus wrapping `SessionManager`: holds active `df`, `PolarsDataset`, `RelationshipModel`, `TransformationPipeline`, charts, KPIs, slicers, pages, and SQLite draft auto-save/restore. |
| `desktop/workers.py` | Background `QThread` workers for file import, chart generation, pushdown filtering, and `ReportInputsWorker` (builds single-table & multi-table `report_payload` including `semantic_metrics`). |
| `desktop/pages/home_page.py` | Lytrize Hub: session list (up to 200 recent sessions), strict ID-only rename/delete, and session launch. |
| `desktop/pages/upload_page.py` | Data Studio shell: local/DB/cloud import, **New Table / Edit Definition** derived table actions, Cloud Sync bar, opt-in Auto-Sync controller, Unify/Relationship dialog, preview grid, and 6 prep tabs. |
| `desktop/widgets/new_table_dialog.py` | Power BI–style **New / Edit Derived Table** dialog (`NewTableDialog`, `_PreviewWorker(QThread)`, `_UniqueValuesPickerDialog`, `_FilterValueCell`) supporting all 7 derivation modes, searchable unique-values filter picker, live preview, and auto-linking. |
| `desktop/widgets/combine_dialog.py` | Multi-table Unify/Combine dialog with async `_ModelTableLoadWorker(QThread)` so large file reads never block the Qt UI thread. |
| `desktop/pages/column_manager_panel.py` | Add Column (Formula + Guided Builders), Remove Column, Rename Column with live Preview & Relationship/Metric impact check. |
| `desktop/pages/data_cleaner_panel.py` | 7-tab Data Cleaner UI (Text Clean, Find & Replace, Validate, String Ops, Numeric Clean, Profile, Duplicates & Rows). |
| `desktop/pages/metrics_panel.py` | Semantic Metrics Studio UI (formula editor, folders, formatting, live validation, portable pack export/import). |
| `desktop/pages/analysis_page.py` | Visual Lab: **19 analysis types** (including **Data Table** via `analysis_settings/data_table.py`), linked-table column toggle (`chk_include_lookups`), dynamic tooltip field sync, hidden WebView pruner (`max_alive=2`). |
| `desktop/pages/dashboard_page.py` & `desktop/widgets/page_tab_bar.py` | Board Canvas: free/grid layout, extracted 6-zone resizable page tab bar (`_ResizableTabButton`, `_PageTabBar`), cached slicer bounds/distinct values, KPIs, story cards, save/restore (`_semantic_catalog` persisted in `source_spec_json`), and HTML/PDF/PNG exports. |
| `desktop/widgets/report_exporter.py` | Offscreen `QWebEngineView` PDF/PNG capture using active-page `SETTLE_JS` (with MapLibre/3D map canvas detection) and `PRE_PRINT_REVEAL_JS` to reveal and resize pages `2..N` before `printToPdf`. |
| `desktop/pages/profile_page.py` | Vault & Sync: atomic `.lybackup` temp-dir staging before DB commit (`_stage_backup` / `_commit_staged_backup`), Dashboard Blueprints (No Data), and multi-table session dataset refresh. |

### `backend/services/`
| Module | Responsibility |
| :--- | :--- |
| `polars_engine.py` | `PolarsDataset` lazy wrapper, row-ID tagging (`__ly_row_id`), bounded 64-entry `_CSV_ENC_CACHE` for non-UTF-8 CSV detection. |
| `data_engine.py` | DuckDB analytical engine with 8 GB RAM-aware `_default_duckdb_memory_limit()`, thread capping, and temp spill cleanup on close. |
| `data_source.py` & `connector_plugins.py` | Pluggable source registry (`parquet`, `csv`, `sql`), structured `build_safe_where(filters)` + DDL/DML `where` guard, best-effort `_enforce_readonly_connection()`, `$LYTRIZE_PLUGINS_DIR` opt-in (`LYTRIZE_ALLOW_CUSTOM_PLUGINS=1`), and POSIX `_check_plugin_permissions()`. |
| `relationship_model.py` | Star/snowflake schema graph (`ModelTable.is_derived` & `derivation_recipe`), cardinality/direction validation, `deduplicate_lookups()` (preserving `extra_hop_keys` via `.drop_nulls().first()`), `resolve_query_frame()` (separating `semi_joined_tables` from `joined_tables`), and rename/delete propagation. |
| `derived_table_service.py` | Power BI–style Derived / Calculated Table engine: 7 modes (`summarize`, `distinct`, `filter_project`, `join`, `union`, `calendar`, read-only `sql`), conditional aggregations (`count_if`, `pct_if`, `sum_if`, `avg_if`), 10 table-wide macros (`MIN_MAX_SCALE`, `PCT_OF_TOTAL`, `COL_*`, `RANK*`), topological dependency sort & auto-refresh, and `apply_derived_table()` with `N:1` auto-linking. |
| `semantic_model.py` | `MetricSpec` (including `folder` serialization), `SemanticCatalog`, and portable metric pack JSON serialization. |
| `metric_engine.py` | Safe AST parser & DAG compiler (zero `eval()`). Compiles measures into deduplicated `LeafAggregate` specs + post-aggregation AST, forwarding filter/time-intel context (`**ctx_kw`) through `POST_AGG_FUNCTIONS`. |
| `expression_engine.py` | Safe Polars expression compiler for calculated columns (42 whitelisted functions, `RELATED()`, `DIVIDE()`, standalone `[Column Name]` & backtick identifier rewriting, math/text/date/logic functions, currency coercion). |
| `polars_chart_service.py` & `polars_map_chart_service.py` | Builders for all **19 visual types** returning `ChartModel` JSON v1 (including `build_data_table_chart` for flat multi-column scorecards), with all 9 geographic/choropleth/GeoJSON/flow/route map builders modularized into `polars_map_chart_service.py`. |
| `filter_service.py` & `slicer_service.py` | Polars row-mask evaluation (`dtype.is_temporal()`, boolean coercion, null-safe `not_in`), 32-entry LRU `OrderedDict` `_DISTINCT_CACHE`, serialized slicer cache keys, and bounded mask cache (`_MASK_CACHE_MAX_ENTRIES = 4`, `192 MiB`). |
| `transform_service.py` & `pipeline_service.py` | Vectorized Polars cleaning/dtype ops (including Excel `Datetime` → `time`/`timedelta64[ns]`, `dtype.is_temporal()`), `TransformationPipeline` with versioned `lytrize_recipe_v1` envelope (25 MB cap + legacy bare-list compat), `verify_steps_against_state()`, and bounded checkpoints (`5` / `256 MiB`). |
| `chart_display.py` | 33 curated `COLOR_PALETTES`, `extract_tooltip_fields()`, clean display-name stripping, and tooltip label overrides. |
| `export_service.py` | Orchestrates board construction, single-pass font embedding (skipped for `editor=True` preview), and single/multi-page HTML generation. |
| `session_service.py`, `session_bundle.py`, `session_refresh_service.py`, `blueprint_service.py` | Serialized `_snapshot_lock` + atomic `os.replace()` Parquet snapshots, `weakref`-backed `_LAST_SAVE` memoization, zero-data Dashboard Blueprints, and multi-table `TransformationPipeline` + `data_model`/`semantic_catalog` + topological derived-table refresh replay. |
| `dataset_composer.py` | Multi-file Union & Star-Schema Join engine (single-pass `df.group_by().len()` union counts, untruncated dimension lookups in preview joins, DuckDB out-of-core union). |
| `cloud_connectors/` | `gdrive_provider.py`, `msgraph_provider.py` (with `force_refresh=True` on 401 retry), `auth_store.py` (DPAPI with `.key.bak` fallback), `_credentials_fallback.py` (clean-checkout env fallback), `sync_engine.py`. |

### `backend/modules/` & `backend/assets/echarts/`
| File | Responsibility |
| :--- | :--- |
| `backend/modules/database.py` | SQLite WAL persistence (`timeout=30.0`, `PRAGMA busy_timeout=30000`, `PRAGMA foreign_keys=ON`), `CURRENT_SCHEMA_VERSION = 2` via `PRAGMA user_version` with downgrade protection, `0o700` fallback tempdir, and atomic counter reset on failed imports. |
| `backend/modules/echarts_export.py` | Standalone HTML builder: contrast-aware page tabs (`_hex_luminance`), `_safe_color()` CSS sanitization on story/KPI/slicer styles, dark/light dropdown options, disabled static slicers (`live=False`), delegated table sorting, and multi-table `_iter_payload_columns()`. |
| `backend/modules/report_editor.py` | Live interactive Board Canvas editor JS (drag/resize tiles, hover-faded card toolbars, numeric vs date slider end boxes, live style patching). |
| `backend/assets/echarts/lytrize_live_filter.js` | Offline Web Worker engine: `filterRowIndexes` (`sameBound` with `1e-9` numeric vs `86400000ms` date tolerance), `evalSemanticMetric` (scalar & grouped Time Intelligence using `allIdxByTable`), `rebuildModel` (including dedicated `waterfall` and `funnel` rebuilders + dual-axis semantic metrics). |
| `backend/assets/echarts/lytrize_adapter.js` | ECharts 6 option builder: Power BI–grade responsive engine (progressive hiding, `30°/45°/60°` X-axis auto-tilt, bar gap compression, Min/Max/First/Last collision labels, vertical/horizontal arrow-pager legends, pixel-proportional donuts), palettes, typography, dynamic tooltips, dual-axis layout. |
| `backend/assets/echarts/lytrize_map_gl.js` & `lytrize_map_3d.js` | MapLibre GL & 3D globe/extruded map renderers with dynamic tooltip labels and click cross-filtering. |

---

## 4. Memory & Performance Architecture (8 GB RAM Target)

1. **Bounded Polars Filter Mask Cache** (`filter_service.py`): Capped at **4 entries / 192 MiB** with lock-protected eviction and `clear_mask_cache()`.
2. **Dynamic DuckDB Memory Cap** (`data_engine.py`): Automatically detects host RAM; caps DuckDB to `<= 1024 MB` on ≤8 GB hosts, caps threads to `min(4, cpu_count)`, and unlinks `duckdb_temp_*` spill files on close.
3. **Bounded Undo/Redo Checkpoints** (`pipeline_service.py`): Enforces `MAX_CHECKPOINTS = 5` AND `MAX_CHECKPOINT_BYTES = 256 MiB` via `df.estimated_size()`.
4. **Chromium WebView Pruning** (`analysis_page.py`, `chart_card.py`): Limits live off-screen `QWebEngineView` instances to `max_alive = 2` and explicitly calls `clear()` / `dispose_webview()` / `close()` before `deleteLater()`.
5. **QThread Lifecycle Hygiene** (`analysis_page.py`, `new_table_dialog.py`, `combine_dialog.py`): Worker threads connect `finished.connect(worker.deleteLater)` to prevent leaked C++ thread objects.
6. **Leaf Aggregation Deduplication** (`metric_engine.py`): Identical `LeafAggregate` specs within a composite formula (e.g., `SUM(Sales.Revenue)` referenced multiple times) are compiled once and shared by alias, reducing Polars/JS aggregation work by 33–40% on ratio/YoY measures.
7. **CSV Encoding Cache** (`polars_engine.py`): 64-entry cache keyed by `(resolved_path, st_size, st_mtime_ns)` eliminates repeated full-file scans.

---

## 5. Verification & Testing Workflow

Run these checks after every code change (also automated in `.github/workflows/ci.yml` on Windows & Linux):

```bash
# 1. Python bytecode compilation across the entire repository
python3 -m compileall -q backend desktop plugins tests

# 2. JavaScript syntax checks across all ECharts / Map / Filter assets
node --check backend/assets/echarts/lytrize_live_filter.js
node --check backend/assets/echarts/lytrize_adapter.js
node --check backend/assets/echarts/lytrize_map_gl.js
node --check backend/assets/echarts/lytrize_map_3d.js

# 3. Full headless unit, SQLite, AST, real-dataset, and live Node.js suite (124 tests)
python3 -m unittest tests/test_packaging_and_contracts.py tests/test_full_audit_hardening_r27.py -v
```

### Packaging (PyInstaller)
- Use `Lytrize.spec` to bundle Python, PySide6, QtWebEngine, Polars, DuckDB, MSAL, and all `backend/assets/` static JS/CSS/icon files.
- Always verify `tests/test_packaging_and_contracts.py` passes before cutting a release build.
