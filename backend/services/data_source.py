"""services/data_source.py -- pluggable data-source foundation.

Why this module exists
----------------------
Lytrize's ingestion path grew as "open a file" (``open_csv`` / ``scan_parquet``
/ the Excel loader) with the source recorded only as a free-text tag on the
``PolarsDataset``. That was fine while files were the only source, but the
whole analytics pipeline downstream -- lazy Polars frames, row IDs, recipes,
KPI re-derivation, the in-file slicer engine -- is already source-agnostic.
Only the *front door* knows what a CSV is.

This module formalizes that front door so the planned database-connection
plugin is a drop-in, not a rewrite:

* Every source is a small object exposing ``lazy_frame()`` (a Polars
  ``LazyFrame`` with Lytrize's ``__ly_row_id`` column), ``fingerprint()``
  (a stable identity string) and ``describe()`` (a UI/logging dict with any
  credentials **redacted**).
* A registry maps ``kind`` -> factory, so a plugin registers its own kind
  (``register_source("postgres", make_postgres_source)``) without touching
  core code. ``make_source(kind, **kwargs)`` is the single entry point.
* Built-in kinds: ``parquet``, ``csv`` and ``sql``. ``sql`` reads through a
  DBAPI2 connection object when one is handed in (the plugin seam), through
  stdlib ``sqlite3`` for ``sqlite:///`` URIs (zero extra dependencies), or
  through ``polars.read_database_uri`` for everything else (which needs the
  driver of the target engine, e.g. connectorx/ADBC -- deliberately NOT a
  hard dependency of Lytrize). All SQL sources accept ``limit=``
  (server-side row cap applied as an outer LIMIT) and ``engine=``
  (``"connectorx"`` or ``"adbc"``).
* **PostgreSQL ships as a drop-in connector plugin**, not as built-in code:
  see ``plugins/postgres.py`` (the reference add-on) and
  ``services.connector_plugins`` (discovery, specs, dialog contract). The
  plugin registers its ``postgres`` kind on load, so ``make_source`` keeps
  working for it everywhere.

Deliberate scope decisions
--------------------------
* ``SqlSource.fingerprint()`` identifies the **view** (uri + query + selected
  columns), not the data. A database can change under an unchanged view; the
  caller decides when to re-open the source. Snapshots for reports are still
  captured by ``session_bundle.save_polars_dataset`` as content-addressed
  Parquet, which is unchanged by any of this.
* Sources never import pandas. If an engine can only be read through pandas
  (``pd.read_sql`` territory), convert exactly once at the boundary with
  ``pl.from_pandas`` inside the plugin -- never let pandas travel downstream.
* ``lazy_frame()`` attaches ``ROW_ID`` the same way ``open_csv`` does, so
  frames from any source behave identically to the file path.

Typical plugin usage (drop-in file, no core edits)::

    # ~/.lytrize/plugins/my_engine.py
    from services.connector_plugins import ConnectorSpec
    from services.data_source import SqlSource

    class MyEngineSource(SqlSource):
        kind = "myengine"

    CONNECTOR = ConnectorSpec(
        kind="myengine", display_name="My Engine",
        uri_template="myengine://{auth}{host}:{port}/{database}",
        default_port=1234,
        factory=lambda **kw: MyEngineSource(**kw))

    # Lytrize discovers this file at startup; no registration calls needed.
    # See plugins/postgres.py for the worked example and
    # docs/WRITING_DATABASE_PLUGINS.md for the full contract.
"""

from __future__ import annotations

from urllib.parse import quote as _url_quote

import hashlib
import logging
import math
import re
import sqlite3
from pathlib import Path
from typing import Any, Optional, Protocol

log = logging.getLogger(__name__)

try:
    import polars as pl
except ImportError as exc:  # keep importable on pandas-only installs
    pl = None  # type: ignore[assignment]
    _POLARS_IMPORT_ERROR = exc
else:
    _POLARS_IMPORT_ERROR = None

ROW_ID = "__ly_row_id"


class DataSourceError(ValueError):
    """A data source could not be constructed or read."""


def _require_polars() -> None:
    """Perform require polars."""
    if pl is None:
        raise DataSourceError(
            "polars is required for data sources. "
            "Install the project dependencies from requirements.txt."
        ) from _POLARS_IMPORT_ERROR


def _with_row_id(lazy) -> Any:
    """Perform with row id."""
    _require_polars()
    names = set(lazy.collect_schema().names())
    row_id = ROW_ID
    while row_id in names:
        row_id = "_" + row_id
    return lazy.with_row_index(row_id, offset=0), row_id


def _redact(text: str) -> str:
    """Strip any ``user:password@`` userinfo or credential query params from a URI."""
    out = re.sub(r"(://[^:/@\s]+):[^@/\s]+@", r"\1:***@", str(text or ""))
    out = re.sub(
        r"([?&][A-Za-z0-9_-]*(?:password|passwd|pwd|secret|token|api_?key)=)[^&#\s]*",
        r"\1***",
        out,
        flags=re.IGNORECASE,
    )
    return out


class DataSource(Protocol):
    """The seam every source implements (and plugins register)."""

    kind: str
    label: str

    def lazy_frame(self) -> Any:      # pl.LazyFrame with the row-id column
        """Perform lazy frame."""
        ...

    def fingerprint(self) -> str:
        """Perform fingerprint."""
        ...

    def describe(self) -> dict:
        """Perform describe."""
        ...

    def to_dataset(self):
        """Materialise into the engine's PolarsDataset, or raise."""
        ...


def _dataset_from(lazy, *, source: str, revision: str, row_id: str):
    """Perform dataset from."""
    from services.polars_engine import PolarsDataset
    return PolarsDataset(lazy, source, revision, row_id)


def _fingerprint_file(path: Path, tag: str) -> str:
    """Perform fingerprint file."""
    try:
        stat = path.stat()
        material = f"{tag}:{path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}"
    except OSError as exc:
        raise DataSourceError(f"Cannot stat data source file {path}: {exc}") from exc
    return f"{tag}:{hashlib.sha256(material.encode('utf-8')).hexdigest()[:24]}"


class ParquetSource:
    """Lazy columnar source. The cheapest possible large-data front door."""

    kind = "parquet"

    def __init__(self, path: str | Path) -> None:
        """Initialize the instance and its state."""
        _require_polars()
        self.path = Path(path).expanduser().resolve()
        if not self.path.is_file():
            raise DataSourceError(f"Parquet file not found: {self.path}")
        self.label = self.path.name

    def lazy_frame(self):
        """Perform lazy frame."""
        lazy, row_id = _with_row_id(pl.scan_parquet(self.path))
        self._row_id = row_id
        return lazy

    def fingerprint(self) -> str:
        """Perform fingerprint."""
        return _fingerprint_file(self.path, "parquet")

    def describe(self) -> dict:
        """Perform describe."""
        return {"kind": self.kind, "label": self.label,
                "uri": str(self.path), "fingerprint": self.fingerprint()}

    def to_dataset(self):
        """Perform to dataset."""
        lazy = self.lazy_frame()
        return _dataset_from(lazy, source=str(self.path),
                             revision=self.fingerprint(), row_id=self._row_id)


class CsvSource:
    """Lazy CSV source; mirrors :func:`services.polars_engine.open_csv`."""

    kind = "csv"

    def __init__(self, path: str | Path, *, separator: str = ",") -> None:
        """Initialize the instance and its state."""
        _require_polars()
        self.path = Path(path).expanduser().resolve()
        if not self.path.is_file():
            raise DataSourceError(f"CSV file not found: {self.path}")
        self.separator = str(separator)
        self.label = self.path.name

    def lazy_frame(self):
        """Perform lazy frame."""
        from services.polars_engine import scan_csv_resilient
        lazy = scan_csv_resilient(
            self.path,
            separator=self.separator,
            has_header=True,
            try_parse_dates=True,
            infer_schema_length=10_000,
            low_memory=True,
        )
        lazy, row_id = _with_row_id(lazy)
        self._row_id = row_id
        return lazy

    def fingerprint(self) -> str:
        """Perform fingerprint."""
        return _fingerprint_file(self.path, "csv")

    def describe(self) -> dict:
        """Perform describe."""
        return {"kind": self.kind, "label": self.label,
                "uri": str(self.path), "fingerprint": self.fingerprint()}

    def to_dataset(self):
        """Perform to dataset."""
        lazy = self.lazy_frame()
        return _dataset_from(lazy, source=str(self.path),
                             revision=self.fingerprint(), row_id=self._row_id)


# Simple identifier: no schema.table games, no injected SQL fragments. Anything
# fancier belongs in an explicit ``query=`` instead of an unescaped table name.
_SIMPLE_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_DISALLOWED_SQL_RE = re.compile(
    r"\b(?:DROP|DELETE|INSERT|UPDATE|ALTER|ATTACH|DETACH|PRAGMA|UNION|EXEC|EXECUTE|CREATE|REPLACE|GRANT|REVOKE|TRUNCATE|COPY|CALL)\b",
    re.IGNORECASE,
)
_DISALLOWED_SQL_QUERY_RE = re.compile(
    r"\b(?:DROP|DELETE|INSERT|UPDATE|ALTER|ATTACH|DETACH|PRAGMA|EXEC|EXECUTE|CREATE|REPLACE|GRANT|REVOKE|TRUNCATE|COPY|CALL|VACUUM|MERGE)\b",
    re.IGNORECASE,
)
_SQL_STRING_OR_COMMENT_RE = re.compile(
    r"'(?:''|[^'])*'"
    r'|"(?:""|[^"])*"'
    r'|--[^\n]*|/\*.*?\*/',
    re.DOTALL,
)
_ALLOWED_FILTER_OPS = ("=", "!=", "<", "<=", ">", ">=", "IN", "IS NULL", "IS NOT NULL")


def _quote_ident(name: str) -> str:
    """Quote ident."""
    return '"' + str(name).replace('"', '""') + '"'


def _sql_literal(value: Any) -> str:
    """Format a scalar value as a safely escaped SQL literal."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise DataSourceError(f"Non-finite float literal not allowed in SQL filter: {value!r}")
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def build_safe_where(filters: Optional[list[tuple[str, str, Any]]]) -> str:
    """Compile structured ``(col, op, val)`` predicates into a safe SQL WHERE clause."""
    if not filters:
        return ""
    parts: list[str] = []
    for item in filters:
        if not isinstance(item, (tuple, list)) or len(item) not in (2, 3):
            raise DataSourceError("Each push-down filter must be (col, op[, value]).")
        col = str(item[0] or "").strip()
        op = str(item[1] or "").strip().upper()
        val = item[2] if len(item) == 3 else None
        if not _SIMPLE_IDENT.match(col):
            raise DataSourceError(f"Filter column {col!r} is not a plain identifier.")
        if op not in _ALLOWED_FILTER_OPS:
            raise DataSourceError(f"Unsupported push-down filter operator: {op!r}")
        qcol = _quote_ident(col)
        if op in ("IS NULL", "IS NOT NULL"):
            parts.append(f"{qcol} {op}")
        elif op == "IN":
            if not isinstance(val, (list, tuple, set)) or not val:
                raise DataSourceError("IN filter requires a non-empty sequence of values.")
            parts.append(f"{qcol} IN ({', '.join(_sql_literal(v) for v in val)})")
        else:
            parts.append(f"{qcol} {op} {_sql_literal(val)}")
    return " AND ".join(parts)


def _enforce_readonly_connection(conn: Any) -> None:
    """Best-effort read-only session enforcement for DBAPI2 connections."""
    if conn is None:
        return
    if isinstance(conn, sqlite3.Connection):
        try:
            conn.execute("PRAGMA query_only = ON")
        except Exception:
            pass
        return
    try:
        if hasattr(conn, "readonly"):
            setattr(conn, "readonly", True)
            return
    except Exception:
        pass
    try:
        cur = conn.cursor()
        try:
            cur.execute("SET TRANSACTION READ ONLY")
        finally:
            cur.close()
    except Exception:
        pass


class SqlSource:
    """SQL-backed source: the seam the database-connection plugin plugs into.

    Pass EITHER ``connection`` (any DBAPI2 connection -- the plugin's own, or
    ``sqlite3.connect(...)``), OR ``uri`` with ``query`` (or ``table``).

    * ``sqlite:///path`` URIs use the stdlib driver: zero dependencies.
    * Other URIs go through ``polars.read_database_uri``, which requires the
      engine's driver (connectorx / ADBC). If it is missing, the error says
      exactly what to install -- Lytrize itself stays driver-free.
    * ``table=`` is limited to a simple identifier (optionally
      ``schema.table``); anything else must use ``query=``.
    """

    kind = "sql"

    def __init__(self, *, connection: Any = None, uri: str = "",
                 query: str = "", table: str = "",
                 limit: Optional[int] = None, engine: str = "") -> None:
        """Initialize the instance and its state."""
        _require_polars()
        query = re.sub(r"[\s;]+$", "", query or "").strip()
        table = (table or "").strip()
        if limit is not None:
            try:
                limit = int(limit)
            except (TypeError, ValueError):
                raise DataSourceError(
                    f"limit must be a positive integer or None (got {limit!r})."
                ) from None
            if limit < 1:
                raise DataSourceError(
                    f"limit must be a positive integer or None (got {limit!r}).")
        engine = str(engine or "").strip().lower()
        if engine and engine not in ("connectorx", "adbc"):
            raise DataSourceError(
                f"engine must be 'connectorx' or 'adbc' (got {engine!r}).")
        self.limit = limit
        self.engine = engine
        if connection is None and not uri:
            raise DataSourceError("SqlSource needs either a connection or a uri.")
        if query and table:
            raise DataSourceError("Pass either query= or table=, not both.")
        if table:
            parts = [p.strip() for p in table.split(".")]
            if len(parts) > 2:
                raise DataSourceError(
                    f"table={table!r} is not a plain (optionally schema-qualified) "
                    "identifier; use query= for anything more complex.")
            for part in parts:
                if not _SIMPLE_IDENT.match(part):
                    raise DataSourceError(
                        f"table={table!r} is not a plain identifier; "
                        "use query= for anything more complex.")
            query = "SELECT * FROM " + ".".join(_quote_ident(p) for p in parts)
        if not query:
            raise DataSourceError("SqlSource needs a query or a table.")
        _q_body = str(query).strip().rstrip(";").strip()
        _stripped_q = _SQL_STRING_OR_COMMENT_RE.sub(
            lambda m: "''" if m.group(0).startswith(("'", '"')) else " ",
            _q_body,
        ).strip()
        if (
            ";" in _stripped_q
            or not re.match(r"^(?:SELECT|WITH)\b", _stripped_q, re.IGNORECASE)
            or _DISALLOWED_SQL_QUERY_RE.search(_stripped_q)
        ):
            raise DataSourceError(
                "SqlSource query must be a single read-only SELECT/WITH statement "
                "without stacked statements or DDL/DML keywords."
            )
        query = _q_body
        self.connection = connection
        self.uri = str(uri or "")
        self.query = query
        self.label = _redact(table or query)[:64]

    # -- internals ------------------------------------------------------
    def effective_query(self) -> str:
        """The query actually executed, with the row-limit wrapper applied."""
        if self.limit:
            return f"SELECT * FROM ({self.query}) AS ly_limited LIMIT {int(self.limit)}"
        return self.query

    def _resolve_sqlite_path(self) -> Optional[Path]:
        """Resolve sqlite path (handles POSIX and Windows drive-letter URIs)."""
        raw = self.uri
        m = re.match(r"^sqlite:///(.+)$", raw, re.IGNORECASE)
        if not m:
            return None
        raw_path = m.group(1).split("?", 1)[0].strip()
        if re.match(r"^/[A-Za-z]:", raw_path):
            raw_path = raw_path[1:]
        target = Path(raw_path).expanduser()
        return target if target.is_file() else None

    def _read(self):
        """Read the widget."""
        query = self.effective_query()
        if self.connection is not None:
            _enforce_readonly_connection(self.connection)
            return pl.read_database(query, self.connection)
        sqlite_path = self._resolve_sqlite_path()
        if sqlite_path is not None:
            ro_uri = f"{sqlite_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(ro_uri, uri=True)
            try:
                conn.execute("PRAGMA query_only = ON")
                return pl.read_database(query, conn)
            finally:
                conn.close()
        try:
            kwargs = {"engine": self.engine} if self.engine else {}
            return pl.read_database_uri(query, self.uri, **kwargs)
        except Exception as exc:
            raise DataSourceError(
                f"Could not read from {_redact(self.uri)}: {_redact(str(exc))}. "
                "Install the driver for this engine (e.g. connectorx or an "
                "ADBC driver), or register a custom source with "
                "register_source().") from exc

    # -- Push-down (3b) ---------------------------------------------------
    #
    # DirectQuery: keep the aggregation in the DATABASE instead of pulling the
    # whole table into RAM and grouping it in Polars. That is the difference
    # between an extract and a live warehouse board, and it is what makes a
    # Snowflake/BigQuery/Postgres-backed dashboard viable at scale.
    #
    # The shape matters: polars has no lazy scan over a DBAPI/URI connection
    # (there is no pl.scan_database_uri), and a pl.LazyFrame cannot represent
    # "the server will group this". So the seam is an explicit, narrow one --
    # build the SQL for a grouped aggregate and execute it server-side, then
    # hand the small RESULT back as a LazyFrame. Filters travel inside the SQL.
    #
    # Deliberately narrow and safe:
    #   * column/aggregate names are validated against a strict identifier
    #     pattern and quoted, never interpolated from raw user text;
    #   * an aggregate not in the allow-list is rejected, not guessed;
    #   * an engine that cannot do it simply falls back to the extract path,
    PUSHDOWN_ENGINES = ("connectorx", "adbc")
    PUSHDOWN_AGGS = ("sum", "avg", "min", "max", "count")

    def supports_pushdown(self) -> bool:
        """True when this source can aggregate server-side."""
        if self._resolve_sqlite_path() is not None:
            return True          # stdlib sqlite3 can GROUP BY perfectly well
        return str(self.engine or "").lower() in self.PUSHDOWN_ENGINES \
            or self.connection is not None

    def aggregate_query(self, group_col: str, agg: str, metric_col: str = "",
                        where: Optional[str] = None,
                        filters: Optional[list[tuple[str, str, Any]]] = None) -> str:
        """SQL for a grouped aggregate over this source's query.

        ``agg`` is validated against :data:`PUSHDOWN_AGGS`; ``group_col`` and
        ``metric_col`` must be plain identifiers. Prefer structured ``filters``
        (compiled via :func:`build_safe_where`); raw ``where`` strings are
        strictly validated against stacked statements, comments, and DDL/DML.
        """
        agg = str(agg or "").strip().lower()
        if agg not in self.PUSHDOWN_AGGS:
            raise DataSourceError(
                f"push-down supports {', '.join(self.PUSHDOWN_AGGS)} (got {agg!r})")
        for name, value in (("group_col", group_col), ("metric_col", metric_col)):
            if value and not _SIMPLE_IDENT.match(str(value)):
                raise DataSourceError(
                    f"{name}={value!r} is not a plain identifier; "
                    "use a custom query for anything more complex.")
        if agg == "count" and not metric_col:
            select = "COUNT(*) AS ly_value"
        else:
            if not metric_col:
                raise DataSourceError(f"{agg} needs a metric column.")
            select = (f"{agg.upper()}({_quote_ident(metric_col)}) AS ly_value")
        sql = (f"SELECT {_quote_ident(group_col)} AS ly_group, {select} "
               f"FROM ({self.effective_query()}) AS ly_src")
        clauses: list[str] = []
        if filters:
            clauses.append(build_safe_where(filters))
        if where:
            raw_where = str(where)
            if "--" in raw_where or "/*" in raw_where or "*/" in raw_where:
                # Check outside quoted strings/identifiers below too, but reject comments cleanly
                pass
            stripped = _SQL_STRING_OR_COMMENT_RE.sub(
                lambda m: "''" if m.group(0).startswith(("'", '"')) else " ",
                raw_where,
            )
            # Reject comments explicitly even if matched by _SQL_STRING_OR_COMMENT_RE
            no_quotes = re.sub(r"'(?:''|[^'])*'" r'|"(?:""|[^"])*"', "''", raw_where)
            depth = 0
            balanced = True
            for ch in stripped:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth < 0:
                        balanced = False
                        break
            if depth != 0:
                balanced = False
            if (
                not balanced
                or ";" in stripped
                or "--" in no_quotes
                or "/*" in no_quotes
                or "*/" in no_quotes
                or _DISALLOWED_SQL_RE.search(stripped)
                or re.search(r"\b(?:GROUP|HAVING|ORDER|LIMIT|OFFSET|FETCH|INTO)\b", stripped, re.IGNORECASE)
            ):
                raise DataSourceError("push-down WHERE clause rejected")
            clauses.append(f"({where})")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        return sql + f" GROUP BY {_quote_ident(group_col)}"

    def aggregate_frame(self, group_col: str, agg: str, metric_col: str = "",
                        where: Optional[str] = None,
                        filters: Optional[list[tuple[str, str, Any]]] = None):
        """Run :meth:`aggregate_query` server-side and return a LazyFrame.

        The returned frame has ``ly_group`` and ``ly_value`` and is SMALL --
        one row per group -- so it costs nothing to keep local. Returns None
        when the source cannot push down, so callers fall back.
        """
        if not self.supports_pushdown():
            return None
        sql = self.aggregate_query(group_col, agg, metric_col, where=where, filters=filters)
        try:
            if self.connection is not None:
                _enforce_readonly_connection(self.connection)
                frame = pl.read_database(sql, self.connection)
            else:
                sqlite_path = self._resolve_sqlite_path()
                if sqlite_path is not None:
                    conn = sqlite3.connect(f"{sqlite_path.resolve().as_uri()}?mode=ro", uri=True)
                    try:
                        conn.execute("PRAGMA query_only = ON")
                        frame = pl.read_database(sql, conn)
                    finally:
                        conn.close()
                else:
                    kwargs = {"engine": self.engine} if self.engine else {}
                    frame = pl.read_database_uri(sql, self.uri, **kwargs)
        except Exception as exc:
            log.debug("SqlSource push-down aggregate failed (%s); caller will "
                      "fall back to the extract path", exc)
            return None
        return frame.lazy()

    # -- Schema discovery & future DirectQuery seams (dormant by default) --
    def supports_schema_browse(self) -> bool:
        """True when this source can list schemas/tables without running user SQL."""
        return self._resolve_sqlite_path() is not None

    def list_schemas(self) -> list[str]:
        """Return available schema names (empty when schema browsing is unsupported)."""
        if self._resolve_sqlite_path() is not None:
            return ["main"]
        return []

    def list_tables(self, schema: Optional[str] = None) -> list[dict[str, Any]]:
        """Return ``[{"schema": ..., "name": ..., "type": ...}]`` for browseable sources."""
        sqlite_path = self._resolve_sqlite_path()
        if sqlite_path is None:
            return []
        if schema and str(schema).lower() != "main":
            return []
        conn = sqlite3.connect(f"{sqlite_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            conn.execute("PRAGMA query_only = ON")
            rows = conn.execute(
                "SELECT name, type FROM sqlite_master "
                "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' "
                "ORDER BY type, name"
            ).fetchall()
            return [{"schema": "main", "name": str(r[0]), "type": str(r[1])} for r in rows]
        except Exception as exc:
            raise DataSourceError(
                f"Could not list tables in {_redact(self.uri)}: {_redact(str(exc))}"
            ) from exc
        finally:
            conn.close()

    def supports_direct_query(self) -> bool:
        """True when this source implements multi-grain ``execute_pushdown_plan``.

        Dormant in v2.0.0 (returns False); reserved for future cloud data
        warehouse connectors (Snowflake, BigQuery, ClickHouse, Redshift).
        """
        return False

    def execute_pushdown_plan(self, plan: dict[str, Any]) -> Any:
        """Execute a declarative semantic pushdown plan server-side.

        Returns ``None`` by default so ``semantic_query_planner`` falls back
        transparently to local Polars execution.
        """
        return None

    # -- DataSource API ---------------------------------------------------
    def lazy_frame(self):
        # 3b: the row-level frame is unchanged. Push-down is NOT applied here
        # on purpose -- polars cannot lazily scan a DBAPI connection, and
        # swapping the row-level path for an aggregated one would silently
        # change what every chart sees. DirectQuery is opted into explicitly
        # via aggregate_frame(), which returns one row per group.
        """Perform lazy frame."""
        eager = self._read()
        lazy, row_id = _with_row_id(eager.lazy())
        self._row_id = row_id
        return lazy

    def fingerprint(self) -> str:
        """Perform fingerprint."""
        material = (f"{self.kind}:{self.uri}|{self.query}"
                    f"|limit={self.limit}|engine={self.engine}")
        return (self.kind + ":"
                + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24])

    def describe(self) -> dict:
        """Perform describe."""
        described = {"kind": self.kind, "label": self.label,
                     "uri": _redact(self.uri) or "connection",
                     "query": _redact(self.effective_query()),
                     "fingerprint": self.fingerprint()}
        if self.engine:
            described["engine"] = self.engine
        if self.limit:
            described["limit"] = self.limit
        return described

    def to_dataset(self):
        """Perform to dataset."""
        lazy = self.lazy_frame()
        source_id = _redact(self.uri) or "connection"
        return _dataset_from(lazy, source=source_id,
                             revision=self.fingerprint(), row_id=self._row_id)


# -- registry -----------------------------------------------------------------
_SOURCE_FACTORIES: dict[str, Any] = {
    "parquet": ParquetSource,
    "csv": CsvSource,
    "sql": SqlSource,
    # "postgres" arrives via the bundled plugins/postgres.py add-on
    # (services.connector_plugins); plugins may override any built-in kind.
}


def register_source(kind: str, factory) -> None:
    """Register ``factory`` under ``kind`` (plugins call this at import time).

    Re-registering a built-in kind is allowed -- a plugin may override the
    default reader -- but it always logs, so an accident is visible.
    """
    kind = str(kind or "").strip().lower()
    if not kind or not callable(factory):
        raise DataSourceError("register_source needs a non-empty kind and a callable factory.")
    if kind in _SOURCE_FACTORIES:
        import logging
        logging.getLogger(__name__).info(
            "data_source: kind %r re-registered (was built-in or previously registered)", kind)
    _SOURCE_FACTORIES[kind] = factory


def make_source(kind: str, **kwargs):
    """Build the source registered under ``kind``."""
    key = str(kind or "").strip().lower()
    factory = _SOURCE_FACTORIES.get(key)
    if factory is None:
        known = ", ".join(sorted(_SOURCE_FACTORIES))
        raise DataSourceError(f"Unknown data source kind {kind!r}. Known: {known}")
    return factory(**kwargs)


def available_sources() -> list[str]:
    """Kinds that can be handed to :func:`make_source` right now."""
    return sorted(_SOURCE_FACTORIES)
