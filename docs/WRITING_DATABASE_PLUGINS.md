# Writing a Database Connector Plugin for Lytrize

One connector = one `.py` file. Drop it into a plugin directory, restart Lytrize, and it appears automatically in **Data Studio → Database** inside the **Connector** dropdown. No core edits, no registration calls, and no rebuild required.

---

## 1. Plugin Discovery & Precedence

`backend/services/connector_plugins.py` scans plugin directories in the following order (**later directories win on `kind` conflicts**, with an info log):

1. **Bundled plugins:**
   - Source checkout: `<repo>/plugins/` (ships with `postgres.py` and `duckdb.py`).
   - Packaged / frozen build: `<bundle>/_MEIPASS/plugins/` and `<exe_dir>/plugins/`.
2. **Per-user add-ons:** `~/.lytrize/plugins/`
3. **Environment override (opt-in):** `$LYTRIZE_PLUGINS_DIR` (`os.pathsep`-separated list, e.g., `/opt/team-plugins:/opt/experimental`). Requires **`LYTRIZE_ALLOW_CUSTOM_PLUGINS=1`** to be set explicitly so untrusted environment variables cannot inject arbitrary code.

**Discovery rules:**
- Only top-level `*.py` files are scanned; subdirectories and files starting with `_` (such as `__init__.py`) are ignored.
- Each file defines **exactly one** module-level `CONNECTOR` attribute of type `services.connector_plugins.ConnectorSpec`.
- Re-registering an existing `kind` (for example, `kind="postgres"` or `kind="duckdb"`) cleanly overrides the bundled connector.
- **POSIX permission checks:** On Linux/macOS, Lytrize refuses to load plugin files or directories that are world-writable (`0o002`) or owned by another non-root user.

---

## 2. Minimal Worked Example (SQL Engine via `uri_template`)

For standard SQL databases supported by `connectorx` or ADBC (like MySQL, MariaDB, MSSQL, or PostgreSQL — see `plugins/postgres.py`), subclass `SqlSource` and export `CONNECTOR`:

```python
"""MySQL / MariaDB connector — minimal worked example."""

from __future__ import annotations

from services.connector_plugins import ConnectorSpec
from services.data_source import SqlSource


class MysqlSource(SqlSource):
    kind = "mysql"


CONNECTOR = ConnectorSpec(
    kind="mysql",                         # registry key: lowercase [a-z][a-z0-9_-]{0,31}
    display_name="MySQL / MariaDB",       # label shown in the Connector dropdown
    uri_template="mysql://{auth}{host}:{port}/{database}",
    default_port=3306,
    ssl_modes=(),                         # empty tuple hides the SSL row completely
    default_ssl="",
    driver_modules=("connectorx", "adbc_driver_mysql"),
    driver_hint="pip install connectorx   (or: pip install adbc-driver-mysql)",
    factory=lambda **kwargs: MysqlSource(**kwargs),
    notes="Reads through connectorx or ADBC; row limit is applied server-side.",
)
```

### What `SqlSource` Gives You Automatically
- Background loading via `DatabaseLoadWorker` (`desktop/workers.py`) and **Test connection** probing (`LIMIT 1`).
- Identifier quoting/validation for `table=` and server-side outer `LIMIT` wrapping (`effective_query()`).
- Automatic credential redaction in logs, error messages, `fingerprint()`, and `describe()`.
- Structured pushdown predicate compilation (`build_safe_where(filters)`), DDL/DML validation on raw `where` strings, and best-effort read-only session enforcement (`_enforce_readonly_connection()`) for DBAPI2 connections.
- Lazy `__ly_row_id` attachment and full `PolarsDataset` integration (including session refresh).

---

## 3. Custom Readers, `compose_uri` & Pushdown (File/API/DBAPI Engines)

If your engine uses a custom URI format (such as local file paths or cloud endpoints with query parameters) or a native Python/Arrow driver, provide `compose_uri` and override `_read()` — and optionally `supports_pushdown()` + `aggregate_frame()` for server-side `GROUP BY` execution.

The bundled **`plugins/duckdb.py`** is a complete reference example:

```python
"""Custom local/embedded engine example (modeled on plugins/duckdb.py)."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from services.connector_plugins import ConnectorSpec
from services.data_source import DataSourceError, SqlSource


def _compose_uri(host: str, port: int, database: str,
                 user: str, password: str, sslmode: str) -> str:
    raw = str(database or "").strip() or str(host or "").strip()
    if not raw:
        return "duckdb:///"
    return raw if raw.startswith("duckdb:///") else f"duckdb:///{raw}"


class DuckDBSource(SqlSource):
    kind = "duckdb"

    def _resolve_path(self) -> Path:
        raw = str(self.uri or "").removeprefix("duckdb:///").strip()
        target = Path(raw).expanduser()
        if not target.is_file():
            raise DataSourceError(f"DuckDB file not found: {target}")
        return target

    def _read(self):
        import duckdb  # ALWAYS lazy-import drivers inside _read(), never at module scope

        db_path = self._resolve_path()
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            return con.execute(self.effective_query()).pl()  # zero-copy Arrow -> Polars
        except Exception as exc:
            raise DataSourceError(f"Could not read {db_path}: {exc}") from exc
        finally:
            con.close()

    def supports_pushdown(self) -> bool:
        return True

    def aggregate_frame(self, group_col: str, agg: str,
                        metric_col: str = "", where: Optional[str] = None):
        import duckdb

        db_path = self._resolve_path()
        sql = self.aggregate_query(group_col, agg, metric_col=metric_col, where=where)
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            return con.execute(sql).pl()
        finally:
            con.close()


CONNECTOR = ConnectorSpec(
    kind="duckdb",
    display_name="DuckDB (.duckdb file)",
    uri_template="duckdb:///{database}",
    default_port=0,
    ssl_modes=(),
    default_ssl="",
    driver_modules=("duckdb",),
    driver_hint="pip install duckdb",
    compose_uri=_compose_uri,
    factory=lambda **kwargs: DuckDBSource(**kwargs),
    notes="Opens a local .duckdb file in read-only mode (zero-copy Arrow to Polars).",
)
```

---

## 4. `ConnectorSpec` Field Reference

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `kind` | `str` | Yes | Unique registry key matching `^[a-z][a-z0-9_-]{0,31}$`. |
| `display_name` | `str` | Yes | Human-readable label shown in the **Connector** combo. |
| `factory` | `Callable[..., DataSource]` | Yes | Called with `uri`, one of `table` or `query`, `limit` (`int \| None`), and `engine` (`""`, `"connectorx"`, or `"adbc"`). |
| `uri_template` | `str` | Unless `compose_uri` is set | Fields-mode template supporting `{auth}`, `{host}`, `{port}`, `{database}`, and `{sslmode}`. Ignored if `compose_uri` is provided. |
| `compose_uri` | `Callable` | Optional | `(host, port, database, user, password, sslmode) -> str`. Receives **plain** `user`/`password` — percent-encode them with `urllib.parse.quote`. |
| `default_port` | `int` | Optional (`0`) | Pre-filled Port spinbox value (`0` for file-based engines). |
| `ssl_modes` | `tuple[str, ...]` | Optional (`()`) | Choices for the SSL dropdown. An empty tuple hides the SSL row. |
| `default_ssl` | `str` | Optional (`""`) | Pre-selected SSL mode (must exist in `ssl_modes` when `ssl_modes` is non-empty). |
| `driver_modules` | `tuple[str, ...]` | Optional (`()`) | Importable module names checked to show driver availability. Any one present marks the connector ready; empty means self-managed. |
| `driver_hint` | `str` | Optional (`""`) | One-line `pip install ...` instruction shown when no driver in `driver_modules` is installed. |
| `notes` | `str` | Optional (`""`) | Tooltip / helper text shown in the connection dialog. |

### `uri_template` Placeholders
| Placeholder | Replaced With |
| :--- | :--- |
| `{auth}` | Percent-encoded `user[:password]@`, or `""` when no user is provided. Always write `{auth}{host}` (never `user@{host}`). |
| `{host}` | Host field verbatim. |
| `{port}` | Port spinbox integer. |
| `{database}` | Database / path field. |
| `{sslmode}` | Selected SSL mode, or `default_ssl` when SSL is hidden. |

---

## 5. Rules & Best Practices for Plugin Authors

1. **Keep imports cheap and lazy:** `load_connector_plugins()` imports every discovered plugin file. Never import heavy drivers (`psycopg2`, `duckdb`, `pyodbc`, `sqlalchemy`) or open network sockets at module scope — import them inside `_read()` or `factory`.
2. **Return Polars natively:** Prefer Arrow zero-copy (`.pl()`, `pl.from_arrow(...)`, or `pl.read_database_uri(...)`). If a DBAPI driver only yields rows or pandas, convert at a single boundary (`pl.DataFrame(...)` / `pl.from_pandas(...)`) inside `_read()`.
3. **Never leak credentials:** Never include passwords or tokens in exception messages, `describe()`, or `fingerprint()`. Wrap engine errors in `DataSourceError` with redacted details.
4. **Always close connections:** Use `try ... finally: con.close()` inside `_read()` and `aggregate_frame()` — never hold open connections at module scope.
5. **Failure isolation:** A plugin that raises at import, omits `CONNECTOR`, or fails `ConnectorSpec` validation is logged and skipped; Lytrize displays a banner in the Database dialog naming the offending file without crashing the app.

---

## 6. Testing Your Plugin

### Manual Check in Lytrize
1. Copy `plugins/postgres.py` or `plugins/duckdb.py` to `~/.lytrize/plugins/myengine.py` and edit it.
2. Restart Lytrize and open **Data Studio → Database**.
3. Select your connector from the **Connector** dropdown and verify the driver status line.
4. Click **Test connection** (executes your table/query wrapped in `LIMIT 1`), then load with the row limit spinbox (default `500,000`).

### Automated Verification (Source Checkout)
```bash
# Quick syntax check
python3 -m py_compile ~/.lytrize/plugins/myengine.py

# Headless plugin discovery, validation, redaction & round-trip suite
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_test_fixes.py
```
- Sections `[55]` and `[56]` exercise `SqlSource`, `DatabaseDialog`, plugin discovery, conflict overrides, failure isolation, and credential redaction.
- Set `LYTRIZE_TEST_PG_URI=postgresql://...` to include a live PostgreSQL round-trip test.

---

## 7. Future Cloud Warehouse Hooks (Dormant in v2.0.0)

`ConnectorSpec`, `SqlSource`, and `semantic_query_planner.py` include backward-compatible extension points so future versions can add cloud data warehouse connectors (Snowflake, BigQuery, Redshift, ClickHouse, Trino) as drop-in plugins without refactoring core code:

- **`ConnectorSpec.auth_mode`**: `"basic"` (default), `"none"`, `"oauth"`, `"token"`, or `"keypair"`.
- **`ConnectorSpec.capabilities`**: optional tuple of capability flags (e.g. `("schema_browse", "sql_pushdown", "direct_query")`).
- **`ConnectorSpec.experimental`**: set `experimental=True` to keep a connector hidden in **Data Studio → Database** until explicitly opted in via `LYTRIZE_ENABLE_EXPERIMENTAL_CONNECTORS=1`.
- **Schema browsing (`SqlSource`)**: override `supports_schema_browse() -> bool`, `list_schemas() -> list[str]`, and `list_tables(schema=None) -> list[dict]` (see `plugins/duckdb.py` and read-only SQLite in `backend/services/data_source.py` for reference implementations).
- **Multi-grain DirectQuery pushdown**: override `supports_direct_query() -> bool` and `execute_pushdown_plan(plan: dict)` on a `SqlSource` subclass. `semantic_query_planner.execute_semantic_query()` checks this seam only when `AnalyticalQuery.allow_source_pushdown=True`, falling back cleanly to local Polars otherwise.

See [CLOUD_WAREHOUSE_EXTENSION_GUIDE.md](./CLOUD_WAREHOUSE_EXTENSION_GUIDE.md) for full enablement instructions and `.gitignore` rules.
