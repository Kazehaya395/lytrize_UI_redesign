# Lytrize User Guide (v2.0.0)

Lytrize is an **offline-first desktop Business Intelligence (BI) application** built with PySide6, Polars, DuckDB, Apache ECharts 6, and MapLibre GL. All datasets, models, dashboards, and sessions are stored locally on your machine with no mandatory cloud server.

---

## 1. Workspaces & Navigation

Lytrize is organized into five core workspaces accessible from the left navigation rail:

1. **Lytrize Hub** — Home dashboard showing saved sessions, workspace statistics, quick-resume drafts, and session rename/delete/open actions.
2. **Data Studio** — Import local files, databases, or cloud files; combine tables into star-schema relationship models; create Power BI–style **Derived / Calculated Tables**; clean data; transform dtypes; create calculated columns and semantic metrics; and audit/replay Applied Steps.
3. **Visual Lab** — Explore data across **20 chart, table, and statistical analysis types** (including **Data Table** and **Pivot Table**) with live preview, 33 curated color palettes, dynamic per-field tooltip labels, and typography/layout customization.
4. **Board Canvas** — Assemble multi-page interactive dashboards with charts, Data Tables, KPI cards, story cards, slicers, cross-filtering, resizable 6-zone page tabs, and one-click HTML, PDF, and PNG exports.
5. **Vault & Sync** — Export and restore portable Session Packages (`.lybackup` / legacy `.json`), share zero-data **Dashboard Blueprints** (`.lytrize-blueprint.json`), refresh a saved session with a newer dataset while replaying Applied Steps, and inspect local SQLite database storage.

---

## 2. Importing & Combining Data (Data Studio)

### 2.1 Single-File Import (`Import`)
- Supported formats: **CSV**, **TSV**, **Parquet** (`.parquet`, `.pq`), and **Excel** (`.xlsx`, `.xls` with sheet picker).
- Non-UTF-8 CSV encodings are automatically detected and cached per file (`path`, `size`, `mtime`) to avoid repeated scans.
- Currency-formatted text columns (e.g., `$1,250.50`, `€99.00`, `₹12,000`) are automatically recognized by formula, metric, and slicer engines.

### 2.2 Database Import (`Database`)
- Built-in **SQLite** reader opens `.db`/`.sqlite` files in read-only mode (`mode=ro`, `PRAGMA query_only = ON`) with schema browsing and custom SQL query support.
- Additional SQL databases (PostgreSQL, MySQL, SQL Server) are supported via installed DBAPI/SQLAlchemy drivers using connection URIs (credentials are always redacted before saving session metadata).

### 2.3 Cloud File Connectors (Google Drive, OneDrive, SharePoint)
- Sign in via local loopback OAuth 2.0 + PKCE (Google Drive) or MSAL (OneDrive / SharePoint). Tokens are encrypted locally on disk (Windows DPAPI or owner-only POSIX key).
- Use **Sync Now** to pull the latest version of a linked cloud file without wiping your charts, slicers, or data model.
- **Auto-Sync** is strictly opt-in per live session and never polls automatically when restoring an old session.

### 2.4 Combining Tables & Data Modeling (`Unify` / `Edit Relationships`)
- Load multiple tables into a **Relationship Model** (star or snowflake schema).
- Define relationships specifying **From Table / Column**, **To Table / Column**, **Cardinality** (`many_to_one`, `one_to_one`, `one_to_many`, `many_to_many`), **Cross-Filter Direction** (`single` or `both`), and **Active / Inactive** status.
- Mark a **Calendar / Date Table** and assign **Sort-by-Column** rules (e.g., sort `MonthName` by `MonthNum`) so slicers and chart axes follow logical order rather than alphabetical order.
- Switch the active table in the **Inspect / Clean Table** dropdown to clean or add columns to any table in the model; changes propagate automatically to relationships, metrics, and dashboards.

### 2.5 Creating Derived / Calculated Tables (`New Table` / `Edit Definition`)
Create new in-model tables directly from existing loaded tables (analogous to Power BI's *New Table* / DAX `SUMMARIZE`, `VALUES`, `FILTER`, `CALENDAR`, or SQL CTEs) without exporting or re-importing files:

- **Launch:** Click **New Table** in Data Studio's toolbar. Once a derived table is created, select it in the table dropdown and click **Edit Definition** at any time to modify its recipe and rebuild it in place.
- **7 Derivation Modes:**
  1. **Summarize / Group By (`summarize`)** — Group by one or more key columns, optionally pre-filter rows, compute standard aggregations (`sum`, `avg`/`mean`, `median`, `min`, `max`, `stddev`, `count`, `count_distinct`, `first`, `last`) AND **conditional aggregations** (`count_if`, `pct_if`, `sum_if`, `avg_if`), then add post-aggregation calculated columns with full table-wide macros (`MIN_MAX_SCALE`, `PCT_OF_TOTAL`, `COL_MIN`, `COL_MAX`, `COL_AVG`, `COL_SUM`, `COL_MEDIAN`, `RANK`, `RANK_ASC`).
  2. **Distinct / Dimension (`distinct`)** — Extract deduplicated lookup/dimension tables (e.g., unique `City` or `Customer` master tables) with optional pre-filters.
  3. **Filter & Select Columns (`filter_project`)** — Build a filtered subset table with chosen columns and optional post-filter calculated columns.
  4. **Join / Merge (`join`)** — Combine two model tables (`left`, `inner`, `full`/`outer`, `semi`, `anti` joins) into a single materialized table.
  5. **Union / Append (`union`)** — Vertically stack two or more model tables (`diagonal_relaxed` schema alignment with optional source-table tag column).
  6. **Calendar / Date Table (`calendar`)** — Generate a complete contiguous date spine from a date range or an existing date column's min/max bounds, automatically adding `Year`, `Quarter`, `Month`, `MonthName`, `Week`, `Day`, `Weekday`, `DayName`, and `IsWeekend`.
  7. **SQL Query — DuckDB (`sql`)** — Write read-only `SELECT` / `WITH` SQL queries against any loaded model tables (write/DDL statements are strictly blocked).
- **Searchable Unique-Values Filter Picker (`Pick…`):** In every filter row, click **`Pick…`** next to the Value box to open a searchable multi-select checklist of unique values from that column (with **Select All**, **Clear**, and live match counter). Selecting multiple values automatically formats a comma-separated list and upgrades `==`/`!=` to `in`/`not_in`.
- **Auto-Link to Source Table & Automatic Topological Refresh:** Enable **Auto-link to source table** to automatically create an active `N:1` relationship between the source table and the new derived table so Board Canvas slicers cross-filter both seamlessly. Whenever upstream source data is refreshed (via **Sync Now** or **Update Session Dataset**), all derived tables rebuild automatically in topological dependency order.
- See **[Formula & Metrics Guide](FORMULA_AND_METRICS_GUIDE.md)** for complete syntax, all 42 formula functions, all 10 table-wide macros, and a step-by-step **EU Energy Insights Scorecard Table** walkthrough.

---

## 3. Data Studio Tools & Complete Data Cleaner Reference

Below the live data preview table in Data Studio, six specialized tabs provide full data preparation:

### 3.1 Column Classification
- Review and override detected semantic roles (**Numeric**, **Categorical**, **Datetime**, **Geographic**, **ID / Key**) to guide chart defaults, slicers, and aggregations.

### 3.2 Column Manager
- **Add Column**:
  - **Formula Mode**: Write safe Polars-backed expressions (`Revenue - Cost`, `DIVIDE(Profit, Revenue)`, `RELATED(Customers.Region)`, `IF(...)`, and 42 whitelisted math/logic/text/date functions). Supports both bare names and bracketed names (`[Column Name]`) for columns with spaces or special characters. See `FORMULA_AND_METRICS_GUIDE.md`.
  - **Guided Builders**: Create conditional rules (`IF / ELSE`), `SWITCH` mappings, numeric binning/bucketing, date difference calculations (vs. Today or another date column), and window/grouped calculations (`OVER (PARTITION BY ...)`).
- **Remove Column**: Safely drop unused columns with an upfront impact check showing affected metrics or relationships.
- **Rename Column**: Rename any column with a dedicated **Preview** button that displays the renamed sample rows and reports impacted semantic metrics and relationships before applying. Applying a rename automatically propagates to relationships, sort-by rules, and date table bindings.

### 3.3 Metrics Studio (`Metrics`)
- Create dynamic, filter-context-aware **Semantic Metric Measures** (DAX-inspired syntax: `SUM`, `AVG`/`MEAN`, `COUNT_DISTINCT`, `SUMX`/`AVERAGEX`/`MINX`/`MAXX`, `CALCULATE`, `FILTER`, `KEEPFILTERS`, `ALL`, `ALLSELECTED`, `USERELATIONSHIP`, and Time Intelligence: `YTD`, `QTD`, `MTD`, `PREVIOUS_YEAR`/`SAMEPERIODLASTYEAR`, `PREVIOUS_QUARTER`/`PREVIOUSQUARTER`, `PREVIOUS_MONTH`/`PREVIOUSMONTH`, `ROLLING_SUM`, `ROLLING_AVG`).
- Organize measures into **Folders**, configure display format (`auto`, `number`, `currency`, `percent`, compact units `K`/`M`/`B`/`T`, decimals), and export/import **Portable Metric Packs** (`.json`).

### 3.4 Data Cleaner (All 7 Tabs)
Every Data Cleaner operation previews its exact impact before applying, records a reversible step in **Applied Steps**, and propagates updates cleanly to the active table, relationships, calculations, and dashboards.

| Tab | Capabilities & Operations |
| :--- | :--- |
| **1. Text Clean** | Trim leading/trailing whitespace, collapse internal spaces, case conversion (UPPER, lower, Title, Sentence), strip punctuation/digits/non-ASCII/HTML tags, standardize missing tokens (`N/A`, `null`, `-`, `""` -> true `null`), and live changed-row preview. |
| **2. Find & Replace** | Literal or regex find-and-replace across a selected column with case-sensitivity toggle, whole-cell vs. substring matching, and match-count preview. |
| **3. Validate** | Rule-based validation (email, URL, phone, numeric range, regex pattern, allowed values, not-null). Actions: flag invalid rows into a new boolean column, replace invalid values with `null`, or filter/drop invalid rows. |
| **4. String Ops** | Split column by delimiter into multiple columns, extract regex capture group, concatenate/merge columns with separator, pad/truncate, and prefix/suffix insertion. |
| **5. Numeric Clean** | Round (`0–12` decimals), clamp/clip to `[min, max]` (preserving `±inf`/`NaN` safely without silent corruption), outlier handling (IQR median/mean replacement, Z-score capping), replace `NaN`/`±inf` with `null`/zero/median/mean, scale/normalize, and full-column quality counts (`null`, `NaN`, `±inf`). |
| **6. Profile** | Dataset-wide overview (rows, columns, exact duplicate count) and per-column quality profile (valid %, null count, distinct count, min/max/mean/median/std, distribution histogram). Supports **Fast Sample (20,000 rows)** or **Entire Dataset** scope. |
| **7. Duplicates & Rows** | Detect and remove exact duplicate rows or subset-key duplicates (keep first, keep last, or drop all duplicates), filter rows by condition, drop all-null rows, and slice/sample rows. |

### 3.5 Dtype Transformer
- Convert columns between `int64`, `float64`, `utf8` (`object`/`string`), `bool`, `category`, `date`, `datetime`, `time` (including extracting time-of-day from Excel `1899-12-31 HH:MM:SS` datetimes), and `timedelta64[ns]`.
- `int64` casting attempts direct 64-bit integer conversion first (preserving integers above $2^{53}$) before falling back to float-to-int parsing.
- Live conversion preview shows success rate (%) and sample failing values before committing.

### 3.6 Applied Steps (Undo / Redo, Sync & Portable Recipes)
- Every cleaning, classification, rename, dtype, and calculated-column action across all tables in a Relationship Model is logged in a single unified timeline.
- **Undo / Redo**: Instant checkpoint rollback bounded to 5 steps and a **256 MiB** RAM budget (protecting 8 GB RAM laptops).
- **Sync Verification (`Apply Sync`)**: After refreshing a dataset, Lytrize detects steps whose target column drifted back to raw types/classifications (`⚠️ Out of sync`) and lets you re-apply them cleanly.
- **Export / Import Recipe (`lytrize_recipe.json`)**: Saves steps in a versioned `lytrize_recipe_v1` envelope (backward-compatible with legacy JSON step arrays) for deterministic multi-table replay on new datasets.
- **Toggle / Delete / Replay**: Enable, disable, or delete any step to replay the pipeline cleanly from the original dataset. If deleting a step breaks a downstream dependency, the pipeline automatically rolls back instead of leaving inconsistent state.

---

## 4. Visual Lab (Charts & Styling)

### 4.1 Available Analysis Types (20)
1. **Descriptive Summary** (statistical profile table)
2. **Statistical Tests** (t-test, ANOVA, Chi-Square, Mann-Whitney, Kruskal-Wallis)
3. **Distribution** (histogram / KDE / box / violin)
4. **Correlation** (correlation matrix / scatter pair)
5. **Categorical Bar** (vertical/horizontal, grouped, stacked, dual-axis line overlay, Top-N with `Other` bucket)
6. **Pie & Donut**
7. **Time Series** (temporal aggregation by day/week/month/quarter/year, rolling window, dual-axis)
8. **Line & Area Chart** (multi-series, smooth, stacked area, dual-axis)
9. **Scatter Plot** (bubble size, color hue, trendline)
10. **Matrix Heatmap**
11. **Pivot Table** (interactive sortable pivot/cross-tab table with conditional formatting & compact units)
12. **Data Table** (flat multi-column scorecard / executive table displaying raw or derived table columns directly — preserves text, numeric, and emoji/badge columns verbatim with sort-by column, row cap, units/decimals formatting, and full Board Canvas & HTML export support)
13. **Map Plot** (Choropleth, GeoJSON, Point/Bubble, Heatmap, 3D Extruded, and 3D Globe via MapLibre GL / ECharts)
14. **Nightingale Rose**
15. **Sankey Diagram** (up to 4 stages)
16. **Sunburst Chart**
17. **Treemap**
18. **Waterfall Chart** (increase/decrease/total steps)
19. **Funnel Chart** (conversion stages)
20. **Radial Gauge** (KPI progress & target dial with `progress`, `zones`, and `speedometer` styles, configurable arc sweep `180°`–`300°`, optional target column/value marker, needle pointer, and full Board Canvas / offline HTML live-filter parity)

### 4.2 Color Palettes (33 Curated Presets)
- Choose from **33 color palettes** with live color-swatch previews across all chart panels, including **Dual-Axis High-Contrast pairs** (e.g., Navy & Amber, Indigo & Coral, Teal & Magenta), **Colorblind-Safe** palettes (Okabe-Ito, Tol Bright, IBM Colorblind, Viridis), and **Executive / Editorial** themes.

### 4.3 Number Formatting Parity, Donut Center Typography & Dynamic Tooltips
- **Units & Decimals Parity (20/20 Visuals):** All 20 Visual Lab analysis types—including **Data Table**, **Pie & Donut**, and **Time Series**—expose consistent **Units** (`Auto`, `None`, `K`, `M`, `B`, `T`, `%`) and **Decimals** controls.
- **Independent Donut Total Typography:** Pie & Donut exposes dedicated **Donut total font** and **Donut total style** controls so the center total label can be styled independently of the global chart font.
- **Dynamic Per-Field Tooltip Labels:** Under **Typography Options**, the **Tooltip text** section dynamically generates one input box per field active in the current chart (e.g., `Dimension`, `Metric 1`, `Metric 2` on dual-axis charts; `X`, `Y`, `Value` on heatmaps; `Location`, `Value` on maps). Table prefixes (`TableName.Column`) are stripped cleanly by default, and edits debounce at 450 ms without losing cursor focus.

---

## 5. Board Canvas (Dashboards & Exports)

### 5.1 Multi-Page Dashboards & 6-Zone Resizable Tabs
- Add, rename, reorder, or delete dashboard pages. Blank-space page names are supported for image-only/icon tabs.
- Position the page tab bar in any of **6 zones**: `Top Left`, `Top Center`, `Top Right`, `Bottom Left`, `Bottom Center`, `Bottom Right`.
- Customize tab **Width**, **Height**, **Horizontal & Vertical Alignment**, **Typography**, **Active Fill**, and **Image / Animated GIF** backgrounds. Active tab text automatically adapts for dark/light contrast on light pastel or translucent tab surfaces.
- Toggle **Show Title Card** independently per page.

### 5.2 KPI Cards, Story Cards & Slicers
- **KPI Cards**: Bind to any column aggregation or Semantic Metric Measure; add optional trend sparklines (line, area, column) with high/low/last markers and delta indicators.
- **Story Cards**: Rich narrative callouts with custom typography and background styling.
- **Slicers**:
  - Widgets: **Dropdown** (single or multi-select), **Checkbox List**, **Range Slider** (numeric, currency, or datetime with editable end boxes), **Date Range Picker**, **Search Box** (supports plain text, `/regex/`, and `>100` numeric comparisons), and **Top-N** filter.
  - Scopes: **Report-wide** (all pages), **Page-only**, **Selected Charts**, or **Column-scoped**.
  - **Cross-Filtering**: Click any bar, slice, time point, waterfall step, funnel stage, rose wedge, calendar day, Sankey node/edge, or map region to cross-filter the dashboard; click the pill badge (`✕ Filter: ...`) to clear.

### 5.3 Responsive Multi-Column Canvas & Card Auto-Fitting
- **3–4 Charts Per Row Without Clutter**: Charts automatically adapt to narrow or short cards using progressive element hiding (compact arrow-pager legends `◀ 1/N ▶` / `▲ 1/N ▼` → hiding axis titles on tight cards → hiding gridlines on ultra-compact cards), tight `containLabel` outer margins, bar gap compression (`28%` → `8%`), pixel-proportional donut rings with auto-scaled center totals, and collision-aware data labels prioritizing **Min, Max, First, and Last** values.
- **Dynamic X-Axis Auto-Tilt**: Squeezed category and numeric X-axes progressively tilt to `30°`, `45°`, or `60°` so month names, weekdays, products, and countries remain legible without clipping, falling back to tick skipping only under extreme density.
- **Container-Responsive KPI, Slicer & Story Cards**: Squeezing a KPI card automatically compresses padding and sparkline height (hiding the sparkline below `70px` so the value and delta stay unclipped); squeezing a Slicer suppresses phantom dropdown scrollbars and transitions short slicers (`<58px`) into a single horizontal filter bar.

### 5.4 Exporting Dashboards (HTML, PDF, PNG)
- **Interactive HTML Export**: Produces a single self-contained offline HTML file powered by an embedded Web Worker (`lytrize_live_filter.js`). Recipients can switch pages, drag numeric/currency/date sliders, pick date ranges, use search/Top-N slicers, click charts to cross-filter, sort tables, and evaluate Semantic Metrics — with **zero internet connection or installation**.
- **PDF & PNG Export**: Uses offscreen Chromium rendering (`OffscreenPdfExporter`) with print-color preservation (`-webkit-print-color-adjust: exact`), multi-column landscape layout preservation, MapLibre/3D map settle detection, and a synchronous pre-print rebuild/resize pass (`beforeprint` + `PRE_PRINT_REVEAL_JS`) so every chart across all pages `1..N` renders at full crisp width.

---

## 6. Sessions, Auto-Resume & Vault & Sync

- **Auto-Draft Recovery**: Unsaved dashboard layouts, charts, KPIs, slicers, pages, pipelines, and data models are automatically checkpointed to SQLite and offered for one-click restore on next launch.
- **Saved Sessions**: Store up to 200 recent sessions in Lytrize Hub (`lytrize.db` in SQLite WAL mode with 30-second busy timeout). Renaming or deleting a session targets only its unique session ID — duplicate-named sessions are never affected.
- **Vault & Sync — Session Packages**: Export all sessions and Parquet snapshots to a portable `.lybackup` package (SHA-256 verified and atomically staged before database commit) and restore on another machine. Conflicts are resolved by comparing UTC-normalized `updated_at` timestamps without timezone errors.
- **Vault & Sync — Dashboard Blueprints (No Data)**: Export a lightweight `.lytrize-blueprint.json` containing Applied Steps, column classifications, relationships, semantic metrics, chart recipes, and board layout with zero raw data rows, then apply it to any matching dataset in one click.
- **Vault & Sync — Update Session Dataset**: Point any saved session at a newer CSV, Parquet, Excel, or SQL table and automatically replay its saved Applied Steps pipeline and topological Derived Table recipes with schema-drift warnings.

---

## 7. Performance Tips for 8 GB RAM Laptops

Lytrize v2.0.0 includes built-in safeguards for 8 GB RAM systems:
- DuckDB automatically caps its memory limit to `<= 1,024 MB` on machines with ≤8 GB RAM and cleans temporary spill files on exit.
- Filter mask caches are bounded to 4 entries / 192 MiB; Data Cleaner Undo/Redo checkpoints are bounded to 256 MiB.
- Visual Lab automatically prunes off-screen Chromium chart views (keeping at most 2 alive) to save 160–300 MB of renderer RAM.
- **Best Practices**: Prefer **Parquet** over CSV/Excel for datasets >100 MB; use **Fast Sample (20,000 rows)** in Data Cleaner Profile before running full-dataset profiling; and avoid embedding very large uncompressed background images in dashboards.

---

## 8. Troubleshooting & Error Reference

| Symptom / Error | Cause & Fix |
| :--- | :--- |
| `Unsupported expression syntax 'List'` or column-not-found on column with spaces | Wrap column names containing spaces or symbols in `[Column Name]` brackets (or backticks `` `Column Name` ``). |
| Division returns `inf`, `NaN`, or `null` | Use `DIVIDE(numerator, denominator, 0)` instead of `/` for zero-safe division. |
| Time Intelligence (`YTD`, `PREVIOUS_YEAR`) returns error or blank | Create a Calendar / Date Table (`New Table` → `Calendar / Date Table`), link it to your fact date column, and mark it as the Date Table in `Edit Relationships`. |
| Month names sort alphabetically (`April`, `August`...) | Set a **Sort-by-Column** rule in `Edit Relationships` (e.g., sort `MonthName` by `MonthNum`). |

### Known Limitations

- **`USERELATIONSHIP` in Offline HTML**: Inactive relationship overrides (`USERELATIONSHIP(...)`) are fully supported in the desktop Polars engine; exported standalone HTML evaluates active relationships only.
- **Large Datasets in Standalone HTML**: Standalone HTML embeds column data inside the file for offline interactivity. For very large tables (>250,000 rows), consider pre-aggregating into a Derived Table in Data Studio or exporting to PDF/PNG.
- **Database Credentials**: Database passwords are never saved to `lytrize.db` or Session Packages; you will be prompted to reconnect when refreshing a SQL-backed session after restart.
- **Cloud OAuth Token Reset**: If Windows DPAPI cannot unwrap a cloud key after a Windows profile change, Lytrize backs up the old key to `.key.bak` and rotates cleanly; simply sign in again in the Cloud Import dialog.
