"""DuckDB (.duckdb file) connector — bundled local analytical database plugin.

Opens local DuckDB database files in read-only mode and returns Polars
DataFrames directly via Arrow zero-copy (``con.execute(...).pl()``).
DuckDB is already included in Lytrize's ``requirements.txt``, so no extra
driver installation is required.

Copy this file to ``~/.lytrize/plugins/duckdb.py`` to customize or override
the bundled connector. See ``docs/WRITING_DATABASE_PLUGINS.md`` for the
full plugin contract.
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from typing import Any, Optional

_log = logging.getLogger(__name__)

_FORBIDDEN_DUCKDB_FN_RE = re.compile(
    r"\b(?:read_csv|read_csv_auto|read_parquet|read_json|read_json_auto|"
    r"read_ndjson|read_ndjson_auto|read_text|read_blob|read_xlsx|st_read|"
    r"parquet_scan|parquet_metadata|parquet_schema|iceberg_scan|delta_scan|"
    r"sqlite_scan|postgres_scan|mysql_scan|glob|sniff_csv|install|load)\b",
    re.IGNORECASE,
)
_SQL_MASK_RE = re.compile(
    r"'(?:''|[^'])*'" r'|"(?:""|[^"])*"' r'|--[^\n]*|/\*.*?\*/',
    re.DOTALL,
)


def _validate_duckdb_query(sql: str) -> None:
    stripped = _SQL_MASK_RE.sub(
        lambda m: "''" if m.group(0).startswith(("'", '"')) else " ",
        str(sql or ""),
    )
    if _FORBIDDEN_DUCKDB_FN_RE.search(stripped):
        raise DataSourceError(
            "DuckDB read-only query cannot invoke file-reading or extension-loading functions."
        )


def _harden_duckdb_con(con) -> None:
    try:
        con.execute("SET enable_external_access = false")
    except Exception as exc:
        raise DataSourceError(
            f"Failed to enforce DuckDB external-access lockdown: {exc}"
        ) from exc

from services.connector_plugins import ConnectorSpec
from services.data_source import DataSourceError, SqlSource


def _compose_duckdb_uri(
    host: str,
    port: int,
    database: str,
    user: str,
    password: str,
    sslmode: str,
) -> str:
    """Build a ``duckdb:///`` URI from either the Database or Host field."""
    raw = str(database or "").strip() or str(host or "").strip()
    if not raw:
        return "duckdb:///"
    if raw.lower().startswith("duckdb:///"):
        return raw
    normalized = raw.replace("\\", "/")
    return f"duckdb:///{normalized}"


class DuckDBSource(SqlSource):
    """Read-only DuckDB file connector returning Polars frames via Arrow."""

    kind = "duckdb"

    def _resolve_duckdb_path(self) -> Path:
        raw = str(self.uri or "").strip()
        m = re.match(r"^duckdb:///(.+)$", raw, flags=re.IGNORECASE)
        target_str = m.group(1) if m else raw
        target_str = target_str.strip()
        if re.match(r"^/[A-Za-z]:", target_str):
            target_str = target_str[1:]
        if not target_str:
            raise DataSourceError(
                "DuckDB connector requires a path to a .duckdb file."
            )
        target = Path(target_str).expanduser()
        if not target.is_file():
            raise DataSourceError(f"DuckDB file not found: {target}")
        return target

    def _read(self, timeout_s: Optional[float] = None):
        import duckdb  # lazy import so app startup stays fast

        db_path = self._resolve_duckdb_path()
        query = self.effective_query()
        _validate_duckdb_query(query)
        con = duckdb.connect(str(db_path), read_only=True)
        timer = None
        if timeout_s and timeout_s > 0:
            timer = threading.Timer(float(timeout_s), con.interrupt)
            timer.daemon = True
            timer.start()
        try:
            _harden_duckdb_con(con)
            return con.execute(query).pl()
        except DataSourceError:
            raise
        except Exception as exc:
            raise DataSourceError(
                f"Could not read from DuckDB file {db_path}: {exc}"
            ) from exc
        finally:
            if timer is not None:
                timer.cancel()
            try:
                con.close()
            except Exception:
                pass

    def supports_schema_browse(self) -> bool:
        """DuckDB exposes schemas and tables via ``information_schema.tables``."""
        return True

    def list_schemas(self) -> list[str]:
        """List non-internal schemas in the local ``.duckdb`` file (read-only)."""
        import duckdb

        db_path = self._resolve_duckdb_path()
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            _harden_duckdb_con(con)
            rows = con.execute(
                "SELECT DISTINCT table_schema FROM information_schema.tables "
                "WHERE table_schema NOT IN ('information_schema', 'pg_catalog') "
                "ORDER BY table_schema"
            ).fetchall()
            return [str(r[0]) for r in rows]
        except DataSourceError:
            raise
        except Exception as exc:
            raise DataSourceError(
                f"Could not list schemas in DuckDB file {db_path}: {exc}"
            ) from exc
        finally:
            try:
                con.close()
            except Exception:
                pass

    def list_tables(self, schema: Optional[str] = None) -> list[dict[str, str]]:
        """List tables and views in the local ``.duckdb`` file (read-only)."""
        import duckdb

        db_path = self._resolve_duckdb_path()
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            _harden_duckdb_con(con)
            if schema:
                rows = con.execute(
                    "SELECT table_schema, table_name, table_type "
                    "FROM information_schema.tables "
                    "WHERE table_schema = ? ORDER BY table_name",
                    [str(schema)],
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT table_schema, table_name, table_type "
                    "FROM information_schema.tables "
                    "WHERE table_schema NOT IN ('information_schema', 'pg_catalog') "
                    "ORDER BY table_schema, table_name"
                ).fetchall()
            return [
                {"schema": str(r[0]), "name": str(r[1]), "type": str(r[2]).lower()}
                for r in rows
            ]
        except DataSourceError:
            raise
        except Exception as exc:
            raise DataSourceError(
                f"Could not list tables in DuckDB file {db_path}: {exc}"
            ) from exc
        finally:
            try:
                con.close()
            except Exception:
                pass

    def supports_pushdown(self) -> bool:
        """DuckDB natively executes server-side GROUP BY pushdown queries."""
        return True

    def aggregate_frame(
        self,
        group_col: str,
        agg: str,
        metric_col: str = "",
        where: Optional[str] = None,
        filters: Optional[list[tuple[str, str, Any]]] = None,
        timeout_s: Optional[float] = None,
    ):
        """Execute a validated GROUP BY pushdown directly in DuckDB.

        Validation errors raise DataSourceError; runtime execution failures
        log a warning and return None so callers fall back cleanly (matching
        SqlSource.aggregate_frame).
        """
        import duckdb

        sql = self.aggregate_query(
            group_col, agg, metric_col=metric_col, where=where, filters=filters
        )
        _validate_duckdb_query(sql)
        db_path = self._resolve_duckdb_path()
        con = duckdb.connect(str(db_path), read_only=True)
        timer = None
        if timeout_s and timeout_s > 0:
            timer = threading.Timer(float(timeout_s), con.interrupt)
            timer.daemon = True
            timer.start()
        try:
            _harden_duckdb_con(con)
            return con.execute(sql).pl().lazy()
        except DataSourceError:
            raise
        except Exception as exc:
            _log.warning("DuckDB pushdown query failed on %s; falling back: %s", db_path, exc)
            return None
        finally:
            if timer is not None:
                timer.cancel()
            try:
                con.close()
            except Exception:
                pass


CONNECTOR = ConnectorSpec(
    kind="duckdb",
    display_name="DuckDB (.duckdb file)",
    uri_template="duckdb:///{database}",
    default_port=0,
    ssl_modes=(),
    default_ssl="",
    driver_modules=("duckdb",),
    driver_hint="pip install duckdb",
    compose_uri=_compose_duckdb_uri,
    factory=lambda **kwargs: DuckDBSource(**kwargs),
    auth_mode="none",
    capabilities=("schema_browse", "sql_pushdown"),
    notes=(
        "Opens a local .duckdb file in read-only mode via the bundled DuckDB "
        "engine (zero-copy Arrow to Polars); enter the file path in the "
        "Database field or as duckdb:///path/to/file.duckdb."
    ),
)
