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

import re
from pathlib import Path
from typing import Any, Optional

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

    def _read(self):
        import duckdb  # lazy import so app startup stays fast

        db_path = self._resolve_duckdb_path()
        query = self.effective_query()
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            return con.execute(query).pl()
        except Exception as exc:
            raise DataSourceError(
                f"Could not read from DuckDB file {db_path}: {exc}"
            ) from exc
        finally:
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
            rows = con.execute(
                "SELECT DISTINCT table_schema FROM information_schema.tables "
                "WHERE table_schema NOT IN ('information_schema', 'pg_catalog') "
                "ORDER BY table_schema"
            ).fetchall()
            return [str(r[0]) for r in rows]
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
    ):
        """Execute a validated GROUP BY pushdown directly in DuckDB."""
        import duckdb

        db_path = self._resolve_duckdb_path()
        sql = self.aggregate_query(
            group_col, agg, metric_col=metric_col, where=where, filters=filters
        )
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            return con.execute(sql).pl().lazy()
        except Exception as exc:
            raise DataSourceError(
                f"DuckDB pushdown query failed on {db_path}: {exc}"
            ) from exc
        finally:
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
