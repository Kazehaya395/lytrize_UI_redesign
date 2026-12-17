# Lytrize Analytics Desktop

**Local-first, offline Business Intelligence desktop application** (Windows & Linux) powered by **PySide6**, **Polars**, **DuckDB**, **FastExcel (Calamine)**, and **Apache ECharts 6**.

## Quick Start

```bash
# 1. Create / activate virtual environment and sync dependencies (uv recommended)
uv venv
uv pip install -r requirements.txt

# 2. Launch the desktop application
.venv/bin/python desktop/app.py
```

## Documentation

- **[User Guide](docs/USER_GUIDE.md)** — End-to-end workflows for Data Studio (including **Derived / Calculated Tables**), Visual Lab (**20 analysis types** including **Data Table** and **Radial Gauge**), Board Canvas, Dashboard Blueprints, and Vault & Sync.
- **[Formula & Metrics Guide](docs/FORMULA_AND_METRICS_GUIDE.md)** — Complete reference for all **42 Calculated Column functions**, **Derived / Calculated Tables** (7 modes, conditional aggregations, and 10 table-wide macros), and **Semantic Metric Measures**.
- **[Developer Guide & Extension Handbook](docs/DEVELOPER_GUIDE.md)** — Full architecture, module map, and step-by-step guides to adding **new charts**, **KPIs**, **Slicers**, and **Database Connector Plugins**.
- **[Writing Database Connector Plugins](docs/WRITING_DATABASE_PLUGINS.md)** — Plugin contract, discovery paths, URI templates, and `SqlSource` guide.
- **[Map Boundaries](docs/MAP_BOUNDARIES.md)** — Offline Natural Earth GeoJSON assets.
