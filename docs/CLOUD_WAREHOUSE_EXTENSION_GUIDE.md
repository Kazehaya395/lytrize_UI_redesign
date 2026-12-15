# Cloud Warehouse Extension Guide (Dormant in v2.0.0)

> **Status:** Dormant by design in `v2.0.0`. All seams are present, tested, and inert in production so future versions can ship big cloud data warehouse connectors (Snowflake, BigQuery, Redshift, Databricks, ClickHouse, Trino) as drop-in plugins without refactoring core Lytrize modules.

---

## 1. How to Enable Experimental Connectors

### During Development / QA
Set the environment variable before launching Lytrize:

```bash
# Linux / macOS
export LYTRIZE_ENABLE_EXPERIMENTAL_CONNECTORS=1
.venv/bin/python -m desktop.app

# Windows PowerShell
$env:LYTRIZE_ENABLE_EXPERIMENTAL_CONNECTORS = "1"
.venv\Scripts\python.exe -m desktop.app
```

When `LYTRIZE_ENABLE_EXPERIMENTAL_CONNECTORS=1` (or `true`/`yes`/`on`), `desktop/widgets/database_dialog.py` passes `filter_visible_specs(..., include_experimental=True)` and displays connectors marked `experimental=True` in **Data Studio → Database**.

### Promoting a Connector to General Release (Future Version)
1. Change `experimental=False` (or omit it) in the plugin's `CONNECTOR = ConnectorSpec(...)`.
2. Verify all unit, pushdown, and credential-redaction checks pass.

---

## 2. Implementing a Cloud Warehouse Plugin

Drop one file at `plugins/<warehouse>.py` (or `~/.lytrize/plugins/<warehouse>.py`):

```python
from __future__ import annotations

from typing import Any, Optional
from services.connector_plugins import ConnectorSpec
from services.data_source import DataSourceError, SqlSource


class SnowflakeSource(SqlSource):
    kind = "snowflake"

    # 1) Optional: Schema & Table Browsing (no raw SQL required from user)
    def supports_schema_browse(self) -> bool:
        return True

    def list_schemas(self) -> list[str]:
        # Lazy-import driver inside methods, never at module scope
        ...

    def list_tables(self, schema: Optional[str] = None) -> list[dict[str, Any]]:
        # Return [{"schema": s, "name": t, "type": "table" | "view"}, ...]
        ...

    # 2) Optional: Multi-Grain DirectQuery Pushdown
    def supports_direct_query(self) -> bool:
        return True

    def execute_pushdown_plan(self, plan: dict[str, Any]) -> Any:
        # Translate `plan` (dimensions, metrics, leaves, filters, sort_by, limit)
        # into warehouse SQL, execute server-side, and return a
        # `services.semantic_query_planner.QueryResult`.
        # Return None to fall back transparently to local Polars execution.
        ...


CONNECTOR = ConnectorSpec(
    kind="snowflake",
    display_name="Snowflake (Cloud Warehouse)",
    uri_template="snowflake://{auth}{host}/{database}",
    default_port=443,
    driver_modules=("snowflake.connector",),
    driver_hint="pip install snowflake-connector-python",
    factory=lambda **kwargs: SnowflakeSource(**kwargs),
    auth_mode="oauth",  # "basic" | "none" | "oauth" | "token" | "keypair"
    capabilities=("schema_browse", "sql_pushdown", "direct_query"),
    experimental=True,  # Hidden in v2.0.0 UI unless env flag is set
)
```

### Activating DirectQuery Pushdown in `semantic_query_planner.py`
When a future version introduces a live-query / DirectQuery toggle in the UI, pass `allow_source_pushdown=True` on `AnalyticalQuery`:

```python
from services.semantic_query_planner import AnalyticalQuery, execute_semantic_query

query = AnalyticalQuery(
    dimensions=["Region"],
    metrics=["[Total Revenue]"],
    filters=active_filters,
    allow_source_pushdown=True,  # Defaults to False in v2.0.0
)
result = execute_semantic_query(source, query, catalog=catalog)
```

If `source.supports_direct_query()` is `False` or `execute_pushdown_plan()` returns `None` (or raises), `execute_semantic_query()` automatically falls back to local Polars execution.

### Security & Privacy Rules for Warehouse Plugins
- **Lazy imports only:** Import warehouse SDKs (`snowflake.connector`, `google.cloud.bigquery`, `clickhouse_connect`, etc.) inside `_read()`, `list_tables()`, or `execute_pushdown_plan()`.
- **Redact errors:** Always wrap driver exceptions with `_redact(...)` from `services.data_source` before raising `DataSourceError`.
- **Read-only intent:** Never emit DDL/DML statements; prefer `build_safe_where(filters)` for pushdown predicates, validate identifiers before SQL interpolation, and keep connections read-only (`_enforce_readonly_connection()`).
- **External plugin opt-in:** If loading warehouse plugins from `$LYTRIZE_PLUGINS_DIR`, set `LYTRIZE_ALLOW_CUSTOM_PLUGINS=1` and ensure plugin files/directories are owner-writable only (not world-writable on POSIX).

---

## 3. Recommended `.gitignore` Entries

Add these entries to your repository `.gitignore` so local secrets, caches, test artifacts, and future cloud-warehouse credentials are never committed:

```gitignore
# --- Secrets & OAuth Credentials (CRITICAL) ---
backend/services/cloud_connectors/app_credentials.py
*.pem
*.key
*.p8
*service_account*.json
tokens.enc

# --- Local Engineering Journal & Personal Data ---
log-journal/
*.lybackup
lytrize.db*

# --- Python / Pytest / Build Artifacts ---
__pycache__/
*.py[cod]
*$py.class
.pytest_cache/
.venv/
venv/
build/
dist/
*.egg-info/
*.spec.bak

# --- OS / IDE ---
.DS_Store
Thumbs.db
.vscode/
.idea/
```
