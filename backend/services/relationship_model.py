"""services/relationship_model.py -- logical Logical Relationship Model (Star Schema).

Keeps multiple related tables (fact tables + lookup dimensions) as independent
Polars frames linked by declarative relationship edges, and resolves minimal
lazy joins / semi-joins at query time.

Why this exists
---------------
Denormalizing everything into One Big Table (OBT) breaks on two real-world
business intelligence cases:
  1. Mixed-grain fan-out: joining ``Orders`` (shipping cost per order) to
     ``Order_Items`` (5 rows per order) multiplies shipping cost by 5x.
  2. Multi-fact analysis: plotting ``Sales`` (daily/product/store) alongside
     ``Targets`` (monthly/store) with a shared ``Region`` or ``Date`` slicer.

This module implements a lightweight logical layer inspired by the logical
Relationships ("Noodles") on top of Polars LazyFrame:
  * Every table retains its own native grain and content-addressed Parquet
    snapshot (``session_bundle``).
  * Relationships declare ``from_table.from_col <-> to_table.to_col`` with
    cardinality (``N:1``, ``1:1``, ``1:N``, ``M:N``) and active state.
  * ``resolve_query_frame(base_table, required_columns, filters)`` executes
    filter pushdown + semi-joins (for filter-only tables) + deduplicated
    left/inner joins (for projected lookup columns) lazily on only the needed
    columns — preventing fan-out and avoiding eager wide-table memory bloat.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

log = logging.getLogger(__name__)

VALID_CARDINALITIES = ("N:1", "1:1", "1:N", "M:N")
VALID_ROLES = ("fact", "dim")
VALID_CROSS_FILTERS = ("single", "both")


def _new_rel_id() -> str:
    """Perform new rel id."""
    return f"rel_{uuid.uuid4().hex[:8]}"


def _dtype_family(dtype: Any) -> str:
    """Perform dtype family."""
    text = str(dtype or "").strip().lower()
    if any(t in text for t in ("int", "uint", "float", "decimal")):
        return "numeric"
    if any(t in text for t in ("date", "datetime", "time", "duration")):
        return "datetime"
    if "bool" in text:
        return "boolean"
    if any(t in text for t in ("utf8", "string", "str", "categorical", "enum", "object")):
        return "string"
    return "other"


def _strip_internal_cols(df: Any) -> Any:
    """Strip internal cols."""
    cols = list(getattr(df, "columns", []))
    drop = [c for c in cols if c == "__ly_row_id" or str(c).endswith("__ly_row_id")]
    if drop:
        return df.drop(drop)
    return df


def _is_date_col_name(col: str, dtype: Any = "") -> bool:
    """Return True when *col* has a temporal dtype or a date-like column name."""
    dt_str = str(dtype or "").lower()
    if "date" in dt_str or "datetime" in dt_str:
        return True
    cl = str(col or "").strip().lower()
    if cl in ("dayofweek", "daynum", "weekday", "day_of_week", "day_num", "isweekend", "days"):
        return False
    if any(k in cl for k in ("date", "order_dt", "created_at", "timestamp", "activityday", "sleepday")):
        return True
    if cl.endswith("day") and cl not in ("weekday", "birthday_month", "holiday"):
        return True
    return False


def _is_calendar_table_name(name: str, columns: Sequence[str] = ()) -> bool:
    """Return True when a table looks like a conformed Date/Calendar dimension."""
    nl = str(name or "").strip().lower()
    cols_l = {str(c).strip().lower() for c in (columns or ())}
    if nl in ("calendar", "dimdate", "dim_date", "date_table", "datetable", "dates"):
        return True
    if "date" in cols_l and len(cols_l & {"year", "quarter", "month", "monthnum", "yearmonth", "dayofweek"}) >= 2:
        return True
    return False


def _detect_day_first_values(values: Sequence[Any]) -> bool:
    """Detect EU DD/MM/YYYY vs US MM/DD/YYYY at column level from sampled string values."""
    for raw in values:
        if raw is None:
            continue
        s = str(raw).strip().split("T")[0].split(" ")[0]
        parts = s.split("/") if "/" in s else (s.split("-") if "-" in s else [])
        if len(parts) == 3 and len(parts[2]) == 4 and parts[0].isdigit() and parts[1].isdigit():
            p0, p1 = int(parts[0]), int(parts[1])
            if p0 > 12 and 1 <= p1 <= 12:
                return True
            if p1 > 12 and 1 <= p0 <= 12:
                return False
    return False


def _parse_date_expr_polars_ordered(col_name: str, *, day_first: bool = False):
    """Return a Polars expression that parses common ISO/US/EU date strings to ``pl.Date``."""
    import polars as pl

    cleaned = (
        pl.col(col_name)
        .cast(pl.String)
        .str.strip_chars()
        .str.replace(r"[T ].*$", "")
    )
    slash_fmt = "%d/%m/%Y" if day_first else "%m/%d/%Y"
    dash_fmt = "%d-%m-%Y" if day_first else "%m-%d-%Y"
    return pl.coalesce([
        cleaned.str.to_date("%Y-%m-%d", strict=False),
        cleaned.str.to_date(slash_fmt, strict=False),
        cleaned.str.to_date("%Y/%m/%d", strict=False),
        cleaned.str.to_date(dash_fmt, strict=False),
    ])


def _parse_date_expr_polars(col_name: str):
    """Return a Polars expression that parses common ISO/US/EU date strings to ``pl.Date``."""
    return _parse_date_expr_polars_ordered(col_name, day_first=False)


def _normalize_date_series_polars(series: Any) -> Any:
    """Normalize a Polars Date/Datetime/date-string Series to ``pl.Date`` when parseable."""
    import polars as pl

    fam = _dtype_family(getattr(series, "dtype", ""))
    if fam == "datetime":
        if series.dtype == pl.Date:
            return series
        if hasattr(series, "dt"):
            return series.dt.date()
        return series.cast(pl.Date, strict=False)
    if fam == "string":
        _nn = series.drop_nulls()
        _n_len = int(_nn.len())
        if _n_len <= 300:
            _sample_vals = _nn.to_list()
        else:
            _step = max(1, _n_len // 200)
            _sample_vals = pl.concat([_nn.head(100), _nn.gather_every(_step).head(100), _nn.tail(100)]).to_list()
        _day_first = _detect_day_first_values(_sample_vals)
        tmp_df = pl.DataFrame({"__d": series})
        parsed = tmp_df.select(_parse_date_expr_polars_ordered("__d", day_first=_day_first).alias("__d"))["__d"]
        nn_orig = int(series.drop_nulls().len())
        nn_parsed = int(parsed.drop_nulls().len())
        if nn_orig > 0 and nn_parsed >= max(1, int(nn_orig * 0.5)):
            return parsed
    return series


@dataclass
class ModelTable:
    """Metadata for one logical table in a RelationshipModel."""

    name: str
    role: str = "fact"                    # "fact" | "dim"
    source_path: str = ""
    sheet_name: Optional[str] = None
    separator: Optional[str] = None
    cloud_ref: Optional[dict] = None
    dataset_uri: str = ""
    dataset_hash: str = ""
    rows: int = 0
    cols: int = 0
    columns: List[str] = field(default_factory=list)
    dtypes: Dict[str, str] = field(default_factory=dict)
    position: Tuple[float, float] = (0.0, 0.0)
    display_name: str = ""
    is_date_table: bool = False
    date_column: str = ""
    sort_by: Dict[str, str] = field(default_factory=dict)
    is_derived: bool = False
    derivation_recipe: Dict[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return (self.display_name or "").strip() or self.name

    def to_dict(self) -> dict:
        """Perform to dict."""
        out = {
            "name": self.name,
            "role": self.role if self.role in VALID_ROLES else "fact",
            "source_path": self.source_path,
            "sheet_name": self.sheet_name,
            "separator": self.separator,
            "dataset_uri": self.dataset_uri,
            "dataset_hash": self.dataset_hash,
            "rows": int(self.rows),
            "cols": int(self.cols),
            "columns": list(self.columns),
            "dtypes": dict(self.dtypes),
            "position": [float(self.position[0]), float(self.position[1])],
        }
        if (self.display_name or "").strip():
            out["display_name"] = self.display_name.strip()
        if self.is_date_table:
            out["is_date_table"] = True
            if (self.date_column or "").strip():
                out["date_column"] = self.date_column.strip()
        if self.sort_by:
            out["sort_by"] = {str(k): str(v) for k, v in self.sort_by.items() if k and v}
        if self.is_derived:
            out["is_derived"] = True
        if self.derivation_recipe:
            out["derivation_recipe"] = dict(self.derivation_recipe)
        if isinstance(self.cloud_ref, dict) and self.cloud_ref:
            out["cloud_ref"] = dict(self.cloud_ref)
        return out

    @classmethod
    def from_dict(cls, raw: dict) -> "ModelTable":
        """Perform from dict."""
        pos = raw.get("position") or [0.0, 0.0]
        px = float(pos[0]) if isinstance(pos, (list, tuple)) and len(pos) >= 2 else 0.0
        py = float(pos[1]) if isinstance(pos, (list, tuple)) and len(pos) >= 2 else 0.0
        return cls(
            name=str(raw.get("name") or ""),
            role=str(raw.get("role") or "fact"),
            source_path=str(raw.get("source_path") or ""),
            sheet_name=raw.get("sheet_name"),
            separator=raw.get("separator"),
            cloud_ref=dict(raw["cloud_ref"]) if isinstance(raw.get("cloud_ref"), dict) else None,
            dataset_uri=str(raw.get("dataset_uri") or ""),
            dataset_hash=str(raw.get("dataset_hash") or ""),
            rows=int(raw.get("rows") or 0),
            cols=int(raw.get("cols") or 0),
            columns=[str(c) for c in (raw.get("columns") or [])],
            dtypes={str(k): str(v) for k, v in (raw.get("dtypes") or {}).items()},
            position=(px, py),
            display_name=str(raw.get("display_name") or ""),
            is_date_table=bool(raw.get("is_date_table", False)),
            date_column=str(raw.get("date_column") or ""),
            sort_by={str(k): str(v) for k, v in (raw.get("sort_by") or {}).items() if k and v},
            is_derived=bool(raw.get("is_derived", False)),
            derivation_recipe=dict(raw.get("derivation_recipe") or {}) if isinstance(raw.get("derivation_recipe"), dict) else {},
        )


@dataclass
class Relationship:
    """Directed relationship edge linking two logical tables on a key pair."""

    from_table: str
    from_col: str
    to_table: str
    to_col: str
    cardinality: str = "N:1"              # "N:1" | "1:1" | "1:N" | "M:N"
    active: bool = True
    cross_filter: str = "single"          # "single" | "both"
    id: str = field(default_factory=_new_rel_id)

    def to_dict(self) -> dict:
        """Perform to dict."""
        return {
            "id": self.id,
            "from_table": self.from_table,
            "from_col": self.from_col,
            "to_table": self.to_table,
            "to_col": self.to_col,
            "cardinality": self.cardinality if self.cardinality in VALID_CARDINALITIES else "N:1",
            "active": bool(self.active),
            "cross_filter": self.cross_filter if self.cross_filter in VALID_CROSS_FILTERS else "single",
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Relationship":
        """Perform from dict."""
        cf = str(raw.get("cross_filter") or "single").strip().lower()
        if cf not in VALID_CROSS_FILTERS:
            cf = "single"
        return cls(
            id=str(raw.get("id") or _new_rel_id()),
            from_table=str(raw.get("from_table") or ""),
            from_col=str(raw.get("from_col") or ""),
            to_table=str(raw.get("to_table") or ""),
            to_col=str(raw.get("to_col") or ""),
            cardinality=str(raw.get("cardinality") or "N:1"),
            active=bool(raw.get("active", True)),
            cross_filter=cf,
        )


@dataclass
class RelationshipDiagnostics:
    """Cardinality, key match rate, and fan-out risk assessment for one edge."""

    relationship_id: str
    detected_cardinality: str
    match_rate_from: float                # 0.0 .. 1.0
    match_rate_to: float                  # 0.0 .. 1.0
    fanout_risk: bool
    null_keys_from: int = 0
    null_keys_to: int = 0
    message: str = ""

    def to_dict(self) -> dict:
        """Perform to dict."""
        return {
            "relationship_id": self.relationship_id,
            "detected_cardinality": self.detected_cardinality,
            "match_rate_from": round(self.match_rate_from, 4),
            "match_rate_to": round(self.match_rate_to, 4),
            "fanout_risk": self.fanout_risk,
            "null_keys_from": int(self.null_keys_from),
            "null_keys_to": int(self.null_keys_to),
            "message": self.message,
        }


class RelationshipModel:
    """Container for logical tables, relationship edges, and lazy query resolution."""

    VERSION = 1

    def __init__(
        self,
        *,
        tables: Optional[Dict[str, ModelTable]] = None,
        relationships: Optional[List[Relationship]] = None,
        default_table: str = "",
        frames: Optional[Dict[str, Any]] = None,
        semantic_catalog: Any = None,
    ) -> None:
        """Initialize the instance and its state."""
        from services.semantic_model import SemanticCatalog

        self.version: int = 0
        self.tables: Dict[str, ModelTable] = dict(tables or {})
        self.relationships: List[Relationship] = list(relationships or [])
        self.frames: Dict[str, Any] = {}
        if frames:
            for name, df in frames.items():
                self.set_frame(name, df)
        self.default_table: str = (
            default_table
            if default_table in self.tables
            else (next(iter(self.tables), "") if self.tables else "")
        )
        if isinstance(semantic_catalog, SemanticCatalog):
            self.semantic_catalog: SemanticCatalog = semantic_catalog
        elif isinstance(semantic_catalog, dict):
            self.semantic_catalog = SemanticCatalog.from_dict(semantic_catalog)
        else:
            self.semantic_catalog = SemanticCatalog()
        self.last_dedup_warnings: List[str] = []

    # -- Table & frame accessors --------------------------------------------

    def add_table(
        self,
        name: str,
        df: Any = None,
        *,
        role: str = "fact",
        source_path: str = "",
        sheet_name: Any = None,
        separator: Optional[str] = None,
        cloud_ref: Optional[dict] = None,
        position: Tuple[float, float] = (0.0, 0.0),
        display_name: str = "",
        is_date_table: bool = False,
        date_column: str = "",
        sort_by: Optional[Dict[str, str]] = None,
        is_derived: bool = False,
        derivation_recipe: Optional[Dict[str, Any]] = None,
    ) -> ModelTable:
        """Add table."""
        meta = ModelTable(
            name=name,
            role=role if role in VALID_ROLES else "fact",
            source_path=source_path,
            sheet_name=sheet_name,
            separator=separator,
            cloud_ref=dict(cloud_ref) if isinstance(cloud_ref, dict) else None,
            position=position,
            display_name=display_name,
            is_date_table=bool(is_date_table),
            date_column=str(date_column or ""),
            sort_by=dict(sort_by) if isinstance(sort_by, dict) else {},
            is_derived=bool(is_derived),
            derivation_recipe=dict(derivation_recipe) if isinstance(derivation_recipe, dict) else {},
        )
        self.tables[name] = meta
        self.version += 1
        if df is not None:
            self.set_frame(name, df)
        if not self.default_table:
            self.default_table = name
        return meta

    def set_frame(self, name: str, df: Any) -> None:
        """Set frame."""
        cleaned = _strip_internal_cols(df)
        self.frames[name] = cleaned
        if name not in self.tables:
            self.tables[name] = ModelTable(name=name)
        t = self.tables[name]
        t.rows = int(getattr(cleaned, "height", len(cleaned)))
        t.cols = int(getattr(cleaned, "width", len(getattr(cleaned, "columns", []))))
        t.columns = [str(c) for c in getattr(cleaned, "columns", [])]
        schema = getattr(cleaned, "schema", {}) or {}
        t.dtypes = {str(k): str(v) for k, v in schema.items()}
        self.version += 1

    def get_frame(self, name: str) -> Any:
        """Return eager Polars DataFrame for *name*, loading lazily from Parquet URI if needed."""
        if name in self.frames and self.frames[name] is not None:
            return self.frames[name]
        tbl = self.tables.get(name)
        if tbl and tbl.dataset_uri:
            from services.session_bundle import load_frame
            loaded = load_frame(tbl.dataset_uri)
            if loaded is not None:
                cleaned = _strip_internal_cols(loaded)
                self.frames[name] = cleaned
                return cleaned
        return None

    def default_frame(self) -> Any:
        """Perform default frame."""
        if not self.default_table and self.tables:
            self.default_table = next(iter(self.tables))
        return self.get_frame(self.default_table) if self.default_table else None

    def add_relationship(self, rel: Relationship) -> None:
        """Add relationship."""
        self.relationships.append(rel)
        self.version += 1

    def remove_relationship(self, rel_id: str) -> bool:
        """Remove relationship."""
        before = len(self.relationships)
        self.relationships = [r for r in self.relationships if r.id != rel_id]
        removed = len(self.relationships) < before
        if removed:
            self.version += 1
        return removed

    def remove_table(self, name: str) -> bool:
        """Remove a table (including a generated Calendar dimension) and all its links."""
        if name not in self.tables:
            return False
        self.tables.pop(name, None)
        self.frames.pop(name, None)
        self.relationships = [
            r for r in self.relationships
            if r.from_table != name and r.to_table != name
        ]
        if self.default_table == name:
            facts = [t for t, mt in self.tables.items() if mt.role == "fact"]
            self.default_table = facts[0] if facts else (next(iter(self.tables.keys()), ""))
        self.version += 1
        return True

    def relationships_using_column(self, table_name: str, column_name: str) -> List[Relationship]:
        """Return relationships where *(table_name, column_name)* is a join key."""
        t = str(table_name or "").strip()
        c = str(column_name or "").strip()
        if not t or not c:
            return []
        return [
            r for r in self.relationships
            if (r.from_table == t and r.from_col == c)
            or (r.to_table == t and r.to_col == c)
        ]

    def rename_column_in_relationships(
        self,
        table_name: str,
        old_name: str,
        new_name: str,
    ) -> int:
        """Propagate a column rename on *table_name* into relationship join keys and table metadata."""
        t = str(table_name or "").strip()
        old_c = str(old_name or "").strip()
        new_c = str(new_name or "").strip()
        if not t or not old_c or not new_c or old_c == new_c:
            return 0
        updated = 0
        for r in self.relationships:
            if r.from_table == t and r.from_col == old_c:
                r.from_col = new_c
                updated += 1
            if r.to_table == t and r.to_col == old_c:
                r.to_col = new_c
                updated += 1
        meta = self.tables.get(t)
        if meta is not None:
            if meta.columns:
                meta.columns = [new_c if c == old_c else c for c in meta.columns]
            if isinstance(getattr(meta, "dtypes", None), dict) and old_c in meta.dtypes:
                meta.dtypes[new_c] = meta.dtypes.pop(old_c)
            if meta.date_column == old_c:
                meta.date_column = new_c
                updated += 1
            if meta.sort_by:
                new_sort_by: Dict[str, str] = {}
                changed_sb = False
                for k, v in meta.sort_by.items():
                    nk = new_c if k == old_c else k
                    nv = new_c if v == old_c else v
                    if nk != k or nv != v:
                        changed_sb = True
                    new_sort_by[nk] = nv
                if changed_sb:
                    meta.sort_by = new_sort_by
                    updated += 1
        if getattr(self, "semantic_catalog", None) is not None and hasattr(self.semantic_catalog, "rename_column"):
            updated += int(self.semantic_catalog.rename_column(t, old_c, new_c) or 0)
        if updated > 0 or (meta is not None and new_c in meta.columns):
            self.version += 1
        return updated

    def remove_column_metadata(self, table_name: str, removed_cols: Sequence[str]) -> int:
        """Clean up ``dtypes``, relationships, ``sort_by``, and ``date_column`` when columns are removed."""
        t = str(table_name or "").strip()
        meta = self.tables.get(t)
        drop_set = {str(c).strip() for c in (removed_cols or []) if str(c).strip()}
        if meta is None or not drop_set:
            return 0
        changed = 0
        mutated = False
        if meta.columns:
            new_cols = [c for c in meta.columns if c not in drop_set]
            if len(new_cols) != len(meta.columns):
                meta.columns = new_cols
                mutated = True
        if isinstance(getattr(meta, "dtypes", None), dict):
            for c in drop_set:
                if c in meta.dtypes:
                    meta.dtypes.pop(c, None)
                    mutated = True
        if meta.date_column in drop_set:
            meta.date_column = ""
            meta.is_date_table = False
            changed += 1
            mutated = True
        if meta.sort_by:
            kept = {
                k: v for k, v in meta.sort_by.items()
                if k not in drop_set and v not in drop_set
            }
            if len(kept) != len(meta.sort_by):
                meta.sort_by = kept
                changed += 1
                mutated = True
        before_rels = len(self.relationships)
        self.relationships = [
            r for r in self.relationships
            if not (
                (r.from_table == t and r.from_col in drop_set)
                or (r.to_table == t and r.to_col in drop_set)
            )
        ]
        removed_rels = before_rels - len(self.relationships)
        if removed_rels > 0:
            changed += removed_rels
            mutated = True
        if mutated:
            self.version += 1
        return changed

    def active_relationships(self) -> List[Relationship]:
        """Perform active relationships."""
        return [r for r in self.relationships if r.active]

    # -- Persistence --------------------------------------------------------

    def persist_tables(self) -> Dict[str, Tuple[str, str]]:
        """Persist every loaded table by delegating to ``persist_all_tables``."""
        uris = self.persist_all_tables()
        return {
            name: (self.tables[name].dataset_hash, uri)
            for name, uri in uris.items()
            if name in self.tables
        }

    # -- Semantic Layer (Reusable Metrics & Display Aliases) ----------------

    def add_metric(self, metric: Any) -> Any:
        """Add or update a ``MetricSpec`` in this model's semantic catalog."""
        return self.semantic_catalog.add_metric(metric)

    def remove_metric(self, metric_id: str) -> bool:
        """Remove a metric by id from this model's semantic catalog."""
        return self.semantic_catalog.remove_metric(metric_id)

    def get_metric(self, metric_id_or_name: str) -> Any:
        """Lookup a metric by id, ``metric:<id>`` ref, or case-insensitive name."""
        return self.semantic_catalog.get_metric(metric_id_or_name)

    def list_metrics(self) -> List[Any]:
        """Return all registered ``MetricSpec`` objects in insertion order."""
        return self.semantic_catalog.list_metrics()

    def display_name_for_table(self, table_name: str) -> str:
        """Return the user-facing alias for *table_name* (or the raw name)."""
        tbl = self.tables.get(table_name)
        return tbl.label if tbl is not None else str(table_name or "")

    def display_label_for_column(self, col_name: str) -> str:
        """Format a qualified ``Table.Column`` using the table's display alias."""
        text = str(col_name or "")
        if "." in text:
            t, c = text.split(".", 1)
            if t in self.tables:
                return f"{self.display_name_for_table(t)} › {c}"
        return text

    # ── Date Table, Sort-by-Column & Inactive Relationship Helpers ────────

    def mark_date_table(self, table_name: str, date_col: str) -> None:
        """Mark one table as the model's canonical Date Table for Time Intelligence."""
        if table_name not in self.tables:
            raise ValueError(f"Unknown table '{table_name}'")
        mt = self.tables[table_name]
        if date_col and mt.columns and date_col not in mt.columns:
            raise ValueError(f"Column '{date_col}' not found in table '{table_name}'")
        for t in self.tables.values():
            t.is_date_table = False
            t.date_column = ""
        mt.is_date_table = True
        mt.date_column = str(date_col or "")
        mt.role = "dim"

    def get_date_table(self) -> Optional[Tuple[str, str]]:
        """Return ``(table_name, date_column)`` for the marked Date Table, if any."""
        for name, mt in self.tables.items():
            if mt.is_date_table and mt.date_column:
                return (name, mt.date_column)
        return None

    def set_sort_by(self, table_name: str, col: str, sort_col: Optional[str]) -> None:
        """Configure model-level Sort-by-Column (e.g. sort MonthName by MonthNum)."""
        if table_name not in self.tables:
            raise ValueError(f"Unknown table '{table_name}'")
        mt = self.tables[table_name]
        if not sort_col or sort_col == col:
            mt.sort_by.pop(col, None)
            return
        if mt.columns and sort_col not in mt.columns:
            raise ValueError(f"Sort column '{sort_col}' not found in table '{table_name}'")
        mt.sort_by[col] = sort_col

    def get_sort_by(self, table_name: str, col: str) -> Optional[str]:
        """Return the configured sort-order column for ``table_name.col``, or None."""
        mt = self.tables.get(table_name)
        if mt is None:
            return None
        return mt.sort_by.get(col)

    def with_active_relationship(self, from_ref: str, to_ref: str) -> "RelationshipModel":
        """Return a lightweight view with the specified relationship activated (for USERELATIONSHIP).

        Competes only with active relationships connecting the same pair of tables;
        the original ``RelationshipModel`` is never mutated.
        """
        def _split(ref: str) -> Tuple[str, str]:
            r = str(ref or "").strip()
            if "." in r:
                t, c = r.split(".", 1)
                return t.strip(), c.strip()
            return "", r

        ft, fc = _split(from_ref)
        tt, tc = _split(to_ref)
        target_pair = {ft.lower(), tt.lower()}
        cloned_rels: List[Relationship] = []
        matched = False
        for r in self.relationships:
            is_match = (
                (r.from_table.lower() == ft.lower() and r.from_col.lower() == fc.lower()
                 and r.to_table.lower() == tt.lower() and r.to_col.lower() == tc.lower())
                or (r.from_table.lower() == tt.lower() and r.from_col.lower() == tc.lower()
                    and r.to_table.lower() == ft.lower() and r.to_col.lower() == fc.lower())
            )
            same_pair = {r.from_table.lower(), r.to_table.lower()} == target_pair
            new_active = True if is_match else (False if same_pair else r.active)
            if is_match:
                matched = True
            cloned_rels.append(
                Relationship(
                    id=r.id,
                    from_table=r.from_table,
                    from_col=r.from_col,
                    to_table=r.to_table,
                    to_col=r.to_col,
                    cardinality=r.cardinality,
                    active=new_active,
                    cross_filter=r.cross_filter,
                )
            )
        if not matched and ft and fc and tt and tc and ft in self.tables and tt in self.tables:
            cloned_rels.append(
                Relationship(
                    from_table=ft,
                    from_col=fc,
                    to_table=tt,
                    to_col=tc,
                    cardinality="N:1",
                    active=True,
                )
            )
        clone = RelationshipModel(
            tables=self.tables,
            relationships=cloned_rels,
            default_table=self.default_table,
            semantic_catalog=self.semantic_catalog,
        )
        clone.frames = self.frames
        return clone

    def generate_calendar_table(
        self,
        name: str = "Calendar",
        *,
        table_name: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        auto_link: bool = True,
        register: bool = True,
    ) -> Any:
        """Generate a ready-to-use Calendar / Date Table covering the model's date span.

        Populates ``Date``, ``Year``, ``Quarter``, ``QuarterNum``, ``Month``,
        ``MonthNum``, ``MonthShort``, ``YearMonth``, ``Week``, ``DayOfWeek``,
        ``DayNum``, and ``IsWeekend``, configures ``sort_by`` automatically,
        marks the table as the model's Date Table, and optionally creates an
        ``N:1`` link from the primary fact table's first date column.
        """
        import datetime as _dt

        if table_name:
            name = str(table_name)

        def _parse_iso(val: Any) -> Optional[_dt.date]:
            if isinstance(val, _dt.datetime):
                return val.date()
            if isinstance(val, _dt.date):
                return val
            s = str(val or "").strip()
            if not s:
                return None
            head = s.split(" ")[0].split("T")[0].strip()
            if len(head) == 10:
                try:
                    return _dt.date.fromisoformat(head)
                except ValueError:
                    pass
            for fmt in ("%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d", "%m-%d-%Y", "%d-%m-%Y"):
                try:
                    return _dt.datetime.strptime(head, fmt).date()
                except ValueError:
                    continue
            return None

        explicit_start = _parse_iso(start_date) if start_date else None
        explicit_end = _parse_iso(end_date) if end_date else None
        d_start = explicit_start
        d_end = explicit_end
        fact_date_targets: List[Tuple[str, str]] = []
        seen_fact_tables: set[str] = set()

        # Scan existing tables to infer date range & all fact date keys (conformed Star Schema)
        for tname, mt in self.tables.items():
            if tname == name:
                continue
            df = self.frames.get(tname)
            for col in mt.columns:
                dt_str = str(mt.dtypes.get(col) or "").lower()
                if not _is_date_col_name(col, dt_str):
                    continue
                if tname not in seen_fact_tables and (mt.role == "fact" or tname == self.default_table):
                    fact_date_targets.append((tname, col))
                    seen_fact_tables.add(tname)
                if (explicit_start is None or explicit_end is None) and df is not None and col in getattr(df, "columns", []):
                    try:
                        s_non_null = _normalize_date_series_polars(df[col]).drop_nulls()
                        if len(s_non_null) > 0:
                            lo = _parse_iso(s_non_null.min())
                            hi = _parse_iso(s_non_null.max())
                            if explicit_start is None and lo and (d_start is None or lo < d_start):
                                d_start = lo
                            if explicit_end is None and hi and (d_end is None or hi > d_end):
                                d_end = hi
                    except Exception:
                        pass

        today = _dt.date.today()
        if d_start is None:
            d_start = _dt.date(today.year - 1, 1, 1)
        if d_end is None or d_end < d_start:
            d_end = _dt.date(max(today.year, d_start.year), 12, 31)
        # Snap to full calendar year boundaries only when bounds were auto-inferred
        if explicit_start is None:
            d_start = _dt.date(d_start.year, 1, 1)
        if explicit_end is None:
            d_end = _dt.date(d_end.year, 12, 31)
        # Safety cap: max 40 years (~14,610 rows)
        if (d_end - d_start).days > 14610:
            d_end = d_start + _dt.timedelta(days=14610)

        month_names = [
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        ]
        month_short = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        dow_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

        dates: List[_dt.date] = []
        years: List[int] = []
        quarters: List[str] = []
        q_nums: List[int] = []
        months: List[str] = []
        m_nums: List[int] = []
        m_shorts: List[str] = []
        ym_strs: List[str] = []
        weeks: List[int] = []
        dows: List[str] = []
        day_nums: List[int] = []
        weekends: List[bool] = []

        cur = d_start
        one_day = _dt.timedelta(days=1)
        while cur <= d_end:
            dates.append(cur)
            years.append(cur.year)
            qn = (cur.month - 1) // 3 + 1
            quarters.append(f"Q{qn}")
            q_nums.append(qn)
            months.append(month_names[cur.month - 1])
            m_nums.append(cur.month)
            m_shorts.append(month_short[cur.month - 1])
            ym_strs.append(f"{cur.year:04d}-{cur.month:02d}")
            weeks.append(int(cur.isocalendar()[1]))
            wd = cur.weekday()
            dows.append(dow_names[wd])
            day_nums.append(wd + 1)
            weekends.append(wd >= 5)
            cur += one_day

        cal_cols = [
            "Date", "Year", "Quarter", "QuarterNum", "Month", "MonthNum",
            "MonthShort", "YearMonth", "Week", "DayOfWeek", "DayNum", "IsWeekend",
        ]
        cal_dtypes = {
            "Date": "Date", "Year": "Int64", "Quarter": "Utf8", "QuarterNum": "Int64",
            "Month": "Utf8", "MonthNum": "Int64", "MonthShort": "Utf8", "YearMonth": "Utf8",
            "Week": "Int64", "DayOfWeek": "Utf8", "DayNum": "Int64", "IsWeekend": "Boolean",
        }
        cal_sort_by = {
            "Month": "MonthNum",
            "MonthShort": "MonthNum",
            "Quarter": "QuarterNum",
            "DayOfWeek": "DayNum",
        }

        try:
            import polars as pl
            df = pl.DataFrame({
                "Date": dates,
                "Year": years,
                "Quarter": quarters,
                "QuarterNum": q_nums,
                "Month": months,
                "MonthNum": m_nums,
                "MonthShort": m_shorts,
                "YearMonth": ym_strs,
                "Week": weeks,
                "DayOfWeek": dows,
                "DayNum": day_nums,
                "IsWeekend": weekends,
            })
            if not register:
                return df
            self.set_frame(name, df)
        except Exception:
            if not register:
                raise

        mt = self.tables.get(name) or ModelTable(name=name)
        mt.role = "dim"
        mt.rows = len(dates)
        mt.cols = len(cal_cols)
        mt.columns = cal_cols
        mt.dtypes = cal_dtypes
        mt.sort_by = cal_sort_by
        mt.is_derived = True
        mt.derivation_recipe = {"mode": "calendar", "table_name": name, "auto_span": True}
        self.tables[name] = mt
        self.mark_date_table(name, "Date")

        if auto_link and fact_date_targets:
            for ft, fc in fact_date_targets:
                exists = any(
                    (r.from_table == ft and r.to_table == name)
                    or (r.from_table == name and r.to_table == ft)
                    for r in self.relationships
                )
                if not exists:
                    self.add_relationship(
                        Relationship(
                            from_table=ft,
                            from_col=fc,
                            to_table=name,
                            to_col="Date",
                            cardinality="N:1",
                            active=True,
                        )
                    )
        return mt

    def to_dict(self) -> dict:
        """Perform to dict."""
        out = {
            "version": self.VERSION,
            "default_table": self.default_table,
            "tables": {name: tbl.to_dict() for name, tbl in self.tables.items()},
            "relationships": [r.to_dict() for r in self.relationships],
        }
        if self.semantic_catalog and not self.semantic_catalog.is_empty():
            out["semantic"] = self.semantic_catalog.to_dict()
        return out

    def persist_all_tables(self) -> Dict[str, str]:
        """Persist every loaded table frame to ``session_bundle`` as content-addressed Parquet.

        Updates each ``ModelTable.dataset_uri`` and ``dataset_hash`` in-place so
        saved sessions and ``.lybackup`` archives stay 100% self-contained.
        Returns ``{table_name: dataset_uri}``.
        """
        from services.session_bundle import save_dataset

        saved: Dict[str, str] = {}
        for name, meta in self.tables.items():
            df = self.frames.get(name)
            if df is None and meta.dataset_uri:
                saved[name] = meta.dataset_uri
                continue
            if df is not None:
                try:
                    h, uri = save_dataset(df)
                    if uri:
                        meta.dataset_uri = uri
                        meta.dataset_hash = h
                        saved[name] = uri
                except Exception as exc:
                    log.warning("RelationshipModel: failed to persist table '%s': %s", name, exc)
        return saved

    def to_json(self) -> str:
        """Perform to json."""
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_dict(cls, raw: Optional[dict]) -> Optional["RelationshipModel"]:
        """Perform from dict."""
        if not isinstance(raw, dict) or not raw.get("tables"):
            return None
        tables = {
            str(k): ModelTable.from_dict(v)
            for k, v in (raw.get("tables") or {}).items()
            if isinstance(v, dict)
        }
        rels = [
            Relationship.from_dict(r)
            for r in (raw.get("relationships") or [])
            if isinstance(r, dict)
        ]
        default_table = str(raw.get("default_table") or "")
        semantic_raw = raw.get("semantic") if isinstance(raw.get("semantic"), dict) else None
        return cls(
            tables=tables,
            relationships=rels,
            default_table=default_table,
            semantic_catalog=semantic_raw,
        )

    @classmethod
    def from_json(cls, text: Optional[str]) -> Optional["RelationshipModel"]:
        """Perform from json."""
        if not text:
            return None
        try:
            raw = json.loads(text) if isinstance(text, str) else text
        except Exception:
            return None
        return cls.from_dict(raw)

    # -- Graph traversal ----------------------------------------------------

    def structural_signature(self) -> str:
        """Deterministic SHA-256 fingerprint of model tables, schemas, relationships, and version."""
        payload = {
            "version": int(getattr(self, "version", 0) or 0),
            "default_table": str(getattr(self, "default_table", "") or ""),
            "tables": [
                {
                    "name": k,
                    "role": str(getattr(v, "role", "") or ""),
                    "rows": int(getattr(v, "rows", 0) or 0),
                    "cols": int(getattr(v, "cols", 0) or 0),
                    "columns": list(getattr(v, "columns", []) or []),
                    "date_column": str(getattr(v, "date_column", "") or ""),
                }
                for k, v in sorted(self.tables.items())
            ],
            "relationships": sorted(
                [
                    (
                        str(r.from_table),
                        str(r.from_col),
                        str(r.to_table),
                        str(r.to_col),
                        str(r.cardinality),
                        bool(r.active),
                        str(getattr(r, "cross_filter", "single") or "single"),
                    )
                    for r in (self.relationships or [])
                ]
            ),
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def shortest_path(
        self, start_table: str, target_table: str, *, respect_cross_filter: bool = False
    ) -> Optional[List[Tuple[Relationship, str]]]:
        """BFS shortest active path from *start_table* to *target_table*.

        Returns a list of ``(relationship, direction)`` hops where direction is
        ``"forward"`` (moving ``from_table -> to_table``) or ``"reverse"``
        (moving ``to_table -> from_table``). Returns ``[]`` if start == target,
        or ``None`` if unreachable.
        """
        if start_table == target_table:
            return []
        if start_table not in self.tables or target_table not in self.tables:
            return None

        adj: Dict[str, List[Tuple[str, Relationship, str]]] = {t: [] for t in self.tables}
        for rel in self.active_relationships():
            if rel.from_table in adj and rel.to_table in adj:
                cf_mode = str(getattr(rel, "cross_filter", "single") or "single").lower()
                if not respect_cross_filter or cf_mode == "both" or rel.cardinality in ("N:1", "1:1"):
                    adj[rel.from_table].append((rel.to_table, rel, "forward"))
                if not respect_cross_filter or cf_mode == "both" or rel.cardinality in ("1:N", "1:1"):
                    adj[rel.to_table].append((rel.from_table, rel, "reverse"))

        visited = {start_table}
        q: deque[Tuple[str, List[Tuple[Relationship, str]]]] = deque([(start_table, [])])
        while q:
            cur, path = q.popleft()
            for nxt, rel, direction in adj.get(cur, []):
                if nxt in visited:
                    continue
                new_path = path + [(rel, direction)]
                if nxt == target_table:
                    return new_path
                visited.add(nxt)
                q.append((nxt, new_path))
        return None

    def reachable_tables(self, start_table: str) -> List[str]:
        """All tables reachable from *start_table* through active relationships."""
        out: List[str] = []
        for t in self.tables:
            if t != start_table and self.shortest_path(start_table, t) is not None:
                out.append(t)
        return out

    # -- Diagnostics & validation -------------------------------------------

    def diagnose_relationship(
        self, rel: Relationship, *, sample_limit: int = 50_000
    ) -> RelationshipDiagnostics:
        """Inspect key uniqueness, match percentage, and fan-out risk for one edge."""
        f_from = self.get_frame(rel.from_table)
        f_to = self.get_frame(rel.to_table)
        if f_from is None or f_to is None:
            return RelationshipDiagnostics(
                relationship_id=rel.id,
                detected_cardinality=rel.cardinality,
                match_rate_from=0.0,
                match_rate_to=0.0,
                fanout_risk=False,
                message="Table frame not loaded for diagnostics.",
            )
        if rel.from_col not in f_from.columns or rel.to_col not in f_to.columns:
            return RelationshipDiagnostics(
                relationship_id=rel.id,
                detected_cardinality="invalid",
                match_rate_from=0.0,
                match_rate_to=0.0,
                fanout_risk=True,
                message="Join key column missing from one of the tables.",
            )

        _sampled = (f_from.height > sample_limit) or (f_to.height > sample_limit)
        s_from = f_from[rel.from_col].head(sample_limit)
        s_to = f_to[rel.to_col].head(sample_limit)

        null_from = int(s_from.null_count())
        null_to = int(s_to.null_count())
        nn_from = s_from.drop_nulls()
        nn_to = s_to.drop_nulls()

        n_from = len(nn_from)
        n_to = len(nn_to)
        u_from = int(nn_from.n_unique()) if n_from else 0
        u_to = int(nn_to.n_unique()) if n_to else 0

        from_unique = (n_from > 0 and u_from == n_from)
        to_unique = (n_to > 0 and u_to == n_to)

        if from_unique and to_unique:
            detected = "1:1"
        elif (not from_unique) and to_unique:
            detected = "N:1"
        elif from_unique and (not to_unique):
            detected = "1:N"
        else:
            detected = "M:N"

        # Match rate: normalize Date vs Datetime and Int vs Float before comparing
        import polars as pl

        _f_cmp, _t_cmp = nn_from, nn_to
        if n_from and n_to:
            _fl, _tl = _dtype_family(_f_cmp.dtype), _dtype_family(_t_cmp.dtype)
            if "datetime" in (_fl, _tl):
                _f_cmp = _normalize_date_series_polars(_f_cmp)
                _t_cmp = _normalize_date_series_polars(_t_cmp)
            elif _fl == "string" and _tl == "string" and (_is_date_col_name(rel.from_col) or _is_date_col_name(rel.to_col)):
                _f_cmp = _normalize_date_series_polars(_f_cmp)
                _t_cmp = _normalize_date_series_polars(_t_cmp)
            elif _fl == "numeric" and _tl == "numeric" and _f_cmp.dtype != _t_cmp.dtype:
                # Precision-safe normalized string key avoids Float64 rounding on Int64 > 2^53
                _f_cmp = _f_cmp.cast(pl.String).str.strip_chars().str.replace(r"\.0+$", "")
                _t_cmp = _t_cmp.cast(pl.String).str.strip_chars().str.replace(r"\.0+$", "")
        set_from = set(_f_cmp.drop_nulls().cast(str).unique().to_list()) if n_from else set()
        set_to = set(_t_cmp.drop_nulls().cast(str).unique().to_list()) if n_to else set()
        inter = len(set_from & set_to)
        rate_from = (inter / len(set_from)) if set_from else 0.0
        rate_to = (inter / len(set_to)) if set_to else 0.0

        # Only flag a warning when keys have 0% overlap OR the user declared 1:1 / N:1
        # on a non-unique target key. Valid M:N / 1:N edges are already guarded by
        # lookup deduplication + semi-join filtering and should not alarm the user.
        if rate_from == 0.0:
            fanout_risk = True
            msg = (
                f"0.0% keys matched between '{rel.from_table}.{rel.from_col}' "
                f"and '{rel.to_table}.{rel.to_col}' — verify join columns."
            )
        elif (not to_unique) and rel.cardinality in ("N:1", "1:1"):
            fanout_risk = True
            msg = (
                f"{rate_from * 100:.1f}% keys matched · Detected {detected} "
                f"(non-unique '{rel.to_table}.{rel.to_col}' — lookup deduplication will guard against fan-out)"
            )
        elif not to_unique:
            fanout_risk = False
            msg = (
                f"{rate_from * 100:.1f}% keys matched · {detected} "
                f"(lookup deduplication active)"
            )
        else:
            fanout_risk = False
            msg = f"{rate_from * 100:.1f}% keys matched · Safe {detected} lookup · 0 fan-out risk"

        if _sampled:
            msg = f"{msg} (sampled first {sample_limit:,} rows)"

        return RelationshipDiagnostics(
            relationship_id=rel.id,
            detected_cardinality=detected,
            match_rate_from=rate_from,
            match_rate_to=rate_to,
            fanout_risk=fanout_risk,
            null_keys_from=null_from,
            null_keys_to=null_to,
            message=msg,
        )

    def validate_model(self) -> dict:
        """Validate graph structure, key existence, dtype compatibility, and fan-out risks."""
        errors: List[str] = []
        warnings: List[str] = []
        diagnostics: Dict[str, dict] = {}

        if not self.tables:
            errors.append("Relationship model has no tables.")
            return {"ok": False, "errors": errors, "warnings": warnings, "diagnostics": diagnostics}

        for rel in self.relationships:
            if rel.from_table == rel.to_table:
                errors.append(f"Self-referencing relationship on '{rel.from_table}' is not supported.")
                continue
            if rel.from_table not in self.tables:
                errors.append(f"Relationship references unknown table '{rel.from_table}'.")
                continue
            if rel.to_table not in self.tables:
                errors.append(f"Relationship references unknown table '{rel.to_table}'.")
                continue
            t_from = self.tables[rel.from_table]
            t_to = self.tables[rel.to_table]
            if t_from.columns and rel.from_col not in t_from.columns:
                errors.append(f"Column '{rel.from_col}' not found in '{rel.from_table}'.")
                continue
            if t_to.columns and rel.to_col not in t_to.columns:
                errors.append(f"Column '{rel.to_col}' not found in '{rel.to_table}'.")
                continue

            # Dtype family check
            f1 = _dtype_family(t_from.dtypes.get(rel.from_col, ""))
            f2 = _dtype_family(t_to.dtypes.get(rel.to_col, ""))
            if f1 != "other" and f2 != "other" and f1 != f2:
                warnings.append(
                    f"Key type mismatch on {rel.from_table}.{rel.from_col} ({f1}) = "
                    f"{rel.to_table}.{rel.to_col} ({f2}); keys will be cast to String at query time."
                )

            diag = self.diagnose_relationship(rel)
            diagnostics[rel.id] = diag.to_dict()
            if diag.fanout_risk and rel.active:
                warnings.append(
                    f"{rel.from_table}.{rel.from_col} ↔ {rel.to_table}.{rel.to_col}: {diag.message}"
                )

        # Detect duplicate active edges between the same table pair & active cycles
        active_pairs: Dict[Tuple[str, str], Relationship] = {}
        parent: Dict[str, str] = {t: t for t in self.tables}

        def _uf_find(x: str) -> str:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for rel in self.active_relationships():
            if (
                rel.from_table == rel.to_table
                or rel.from_table not in self.tables
                or rel.to_table not in self.tables
            ):
                continue
            pair = (rel.from_table, rel.to_table) if rel.from_table < rel.to_table else (rel.to_table, rel.from_table)
            if pair in active_pairs:
                errors.append(
                    f"Duplicate active relationship between '{pair[0]}' and '{pair[1]}' — "
                    "deactivate secondary/role-playing links."
                )
                continue
            active_pairs[pair] = rel
            ra, rb = _uf_find(pair[0]), _uf_find(pair[1])
            if ra == rb:
                errors.append(
                    f"Circular active relationship path detected involving '{pair[0]}' and '{pair[1]}' — "
                    "deactivate one edge to break the cycle."
                )
            else:
                parent[ra] = rb

        # Check disconnected tables
        if len(self.tables) > 1 and self.default_table in self.tables:
            reached = set(self.reachable_tables(self.default_table)) | {self.default_table}
            isolated = sorted(set(self.tables.keys()) - reached)
            if isolated:
                warnings.append(
                    f"Unlinked table(s) not connected to '{self.default_table}': {', '.join(isolated)}."
                )

        return {
            "ok": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "diagnostics": diagnostics,
        }

    # -- Lazy Query-Time Resolution (Lytrize "Noodles" Engine) --------------

    def resolve_query_frame(
        self,
        base_table: str,
        *,
        required_columns: Optional[Dict[str, Sequence[str]]] = None,
        filters: Optional[Dict[str, List[dict]]] = None,
        deduplicate_lookups: bool = True,
        qualify_linked_columns: bool = False,
    ) -> Any:
        """Build a minimal Polars DataFrame at *base_table*'s native grain.

        Parameters
        ----------
        base_table:
            The primary (grain) table for the chart or KPI (e.g. ``"Sales"`` or ``"Targets"``).
        required_columns:
            Optional mapping ``{table_name: [col, ...]}`` of columns to project.
            If ``base_table`` is omitted from ``required_columns``, all of
            ``base_table``'s columns are kept.
        filters:
            Optional mapping ``{table_name: [filter_spec_dict, ...]}`` compatible
            with ``services.filter_service.apply_specs``. Filters on lookup/dimension
            tables are pushed down BEFORE joining and applied via semi-join (if no
            columns from that table are projected) or inner-join (if columns are projected).
        deduplicate_lookups:
            When True (default), lookup tables are deduplicated on their join key
            before a left/inner join so ``base_table``'s row count and measures can
            NEVER fan out or double-count.
        """
        import polars as pl
        from services.filter_service import apply_specs

        if base_table not in self.tables:
            raise ValueError(f"Unknown base_table '{base_table}'.")

        base_df = self.get_frame(base_table)
        if base_df is None:
            raise ValueError(f"Frame for table '{base_table}' is not loaded.")

        req_map: Dict[str, List[str]] = {
            t: [str(c) for c in cols]
            for t, cols in (required_columns or {}).items()
            if cols
        }
        filt_map: Dict[str, List[dict]] = {
            t: list(specs)
            for t, specs in (filters or {}).items()
            if specs
        }

        # 1. Apply direct filters on base_table first
        if base_table in filt_map:
            base_df = apply_specs(base_df, filt_map[base_table])

        # Determine which other tables are touched by projections or filters
        other_tables = sorted(
            (set(req_map.keys()) | set(filt_map.keys())) - {base_table}
        )
        if not other_tables:
            if base_table in req_map:
                keep = [c for c in req_map[base_table] if c in base_df.columns]
                return base_df.select(keep) if keep else base_df
            return base_df

        # Build a lazy execution plan rooted at base_table
        # Track which tables have been joined into `cur_lf` and which join-key column represents them
        cur_lf = base_df.lazy()
        cur_cols = set(base_df.columns)
        # Map (table_name, col_name) -> actual column name in cur_lf
        col_alias: Dict[Tuple[str, str], str] = {(base_table, c): c for c in base_df.columns}
        joined_tables = {base_table}
        semi_joined_tables: set[str] = set()

        def _cast_key_pair(
            left_lf: pl.LazyFrame,
            left_col: str,
            right_lf: pl.LazyFrame,
            right_col: str,
            left_dtype: Any,
            right_dtype: Any,
        ) -> Tuple[pl.LazyFrame, pl.LazyFrame, str, str, bool]:
            """Cast mismatched join keys onto temporary ``__ly_jk_l`` / ``__ly_jk_r`` columns.

            Never mutates ``base_table``'s original key column dtype in place.
            Returns ``(left_lf, right_lf, join_l_col, join_r_col, used_temp)``.
            """
            lfam = _dtype_family(left_dtype)
            rfam = _dtype_family(right_dtype)
            l_expr = None
            r_expr = None

            if lfam != rfam:
                # Date/Datetime joined to a date-formatted String (e.g. Calendar.Date <-> "4/12/2016")
                if lfam == "datetime" and rfam == "string":
                    l_expr = pl.col(left_col) if left_dtype == pl.Date else pl.col(left_col).dt.date()
                    r_expr = _parse_date_expr_polars(right_col)
                elif rfam == "datetime" and lfam == "string":
                    l_expr = _parse_date_expr_polars(left_col)
                    r_expr = pl.col(right_col) if right_dtype == pl.Date else pl.col(right_col).dt.date()
                else:
                    def _norm_str_key(c: str, fam: str):
                        if fam == "numeric":
                            return pl.col(c).cast(pl.String).str.strip_chars().str.replace(r"\.0+$", "")
                        return pl.col(c).cast(pl.String).str.strip_chars()
                    l_expr = _norm_str_key(left_col, lfam)
                    r_expr = _norm_str_key(right_col, rfam)
            elif lfam == "string" and rfam == "string" and (_is_date_col_name(left_col) or _is_date_col_name(right_col)):
                l_expr = pl.coalesce([_parse_date_expr_polars(left_col).cast(pl.String), pl.col(left_col)])
                r_expr = pl.coalesce([_parse_date_expr_polars(right_col).cast(pl.String), pl.col(right_col)])
            elif left_dtype != right_dtype:
                # Align cross-subtype temporal keys (e.g. Date vs Datetime) and numeric keys (Int* vs Float*)
                if lfam == "datetime":
                    l_is_date = left_dtype == pl.Date
                    r_is_date = right_dtype == pl.Date
                    if l_is_date and not r_is_date:
                        l_expr = pl.col(left_col)
                        right_lf = right_lf.with_columns(pl.col(right_col).dt.date())
                        r_expr = pl.col(right_col)
                    elif r_is_date and not l_is_date:
                        l_expr = pl.col(left_col).dt.date()
                        r_expr = pl.col(right_col)
                    else:
                        l_expr = pl.col(left_col).cast(pl.Datetime("us"))
                        r_expr = pl.col(right_col).cast(pl.Datetime("us"))
                elif lfam == "numeric":
                    # Precision-safe normalized string key avoids Float64 rounding on Int64 > 2^53
                    l_expr = pl.col(left_col).cast(pl.String).str.strip_chars().str.replace(r"\.0+$", "")
                    r_expr = pl.col(right_col).cast(pl.String).str.strip_chars().str.replace(r"\.0+$", "")

            if l_expr is not None and r_expr is not None:
                return (
                    left_lf.with_columns(l_expr.alias("__ly_jk_l")),
                    right_lf.with_columns(r_expr.alias("__ly_jk_r")),
                    "__ly_jk_l",
                    "__ly_jk_r",
                    True,
                )
            return left_lf, right_lf, left_col, right_col, False

        self.last_dedup_warnings = []
        # Order other_tables by path length from base_table so intermediate hops join first.
        # Keep lookup resolution (req_map) independent from cross-filter propagation (filter-only).
        paths: Dict[str, List[Tuple[Relationship, str]]] = {}
        for target in other_tables:
            is_filter_only = (target in filt_map) and not bool(req_map.get(target))
            p = self.shortest_path(base_table, target, respect_cross_filter=is_filter_only)
            if p is None:
                log.warning(
                    "RelationshipModel: table '%s' is unreachable from '%s'; skipping.",
                    target, base_table,
                )
                continue
            paths[target] = p

        ordered_targets = sorted(paths.keys(), key=lambda t: len(paths[t]))

        # Pre-compute outgoing hop keys for every intermediate table across ALL paths
        # BEFORE the join loop so snowflake chains (Fact -> Dim1 -> Dim2) always project
        # Dim1's outgoing join key on its very first join.
        required_hop_keys: Dict[str, List[str]] = {}
        intermediate_tables: set[str] = set()
        for _p in paths.values():
            for _h_idx in range(len(_p) - 1):
                _r_cur, _d_cur = _p[_h_idx]
                _r_nxt, _d_nxt = _p[_h_idx + 1]
                _mid_tbl = _r_cur.to_table if _d_cur == "forward" else _r_cur.from_table
                _out_key = _r_nxt.from_col if _d_nxt == "forward" else _r_nxt.to_col
                intermediate_tables.add(_mid_tbl)
                if _out_key:
                    _klist = required_hop_keys.setdefault(_mid_tbl, [])
                    if _out_key not in _klist:
                        _klist.append(_out_key)

        # Pre-count how many tables in this query expose each non-key column name.
        # If a column name (e.g. "ActivityDate" or "Calories") appears in 2+ tables
        # being joined, qualify it on EVERY linked table ("daily_data.ActivityDate",
        # "hourly_data.ActivityDate") instead of leaving the first linked table
        # unqualified and only qualifying the second — which looked like a duplicate.
        col_table_counts: Dict[str, int] = {}
        for c in base_df.columns:
            col_table_counts[c] = col_table_counts.get(c, 0) + 1
        seen_count_tables = {base_table}
        for target in ordered_targets:
            for hop_idx, (rel, direction) in enumerate(paths[target]):
                dst_tbl = rel.to_table if direction == "forward" else rel.from_table
                dst_key = rel.to_col if direction == "forward" else rel.from_col
                if dst_tbl in seen_count_tables:
                    continue
                seen_count_tables.add(dst_tbl)
                dst_df_preview = self.get_frame(dst_tbl)
                if dst_df_preview is None:
                    continue
                wanted_preview = list(req_map.get(dst_tbl) or [])
                for c in wanted_preview:
                    if c != dst_key and c in dst_df_preview.columns:
                        col_table_counts[c] = col_table_counts.get(c, 0) + 1

        for target in ordered_targets:
            path = paths[target]
            # Walk each hop in the path, ensuring intermediate tables are joined if needed
            for hop_idx, (rel, direction) in enumerate(path):
                src_tbl = rel.from_table if direction == "forward" else rel.to_table
                src_key = rel.from_col if direction == "forward" else rel.to_col
                dst_tbl = rel.to_table if direction == "forward" else rel.from_table
                dst_key = rel.to_col if direction == "forward" else rel.from_col

                if dst_tbl in joined_tables:
                    continue

                dst_df = self.get_frame(dst_tbl)
                if dst_df is None:
                    raise ValueError(f"Frame for related table '{dst_tbl}' is not loaded.")

                # Push filters down into dst_df BEFORE joining
                has_filter = dst_tbl in filt_map
                if has_filter:
                    dst_df = apply_specs(dst_df, filt_map[dst_tbl])

                is_final_hop = (hop_idx == len(path) - 1)
                wanted_cols = list(req_map.get(dst_tbl) or [])

                # Keep all outgoing hop keys required by ANY path traversing through dst_tbl
                extra_hop_keys: List[str] = [
                    k for k in required_hop_keys.get(dst_tbl, [])
                    if k != dst_key
                ]

                left_key_col = col_alias.get((src_tbl, src_key), src_key)
                left_schema = cur_lf.collect_schema()
                left_dtype = left_schema.get(left_key_col)
                right_dtype = dst_df.schema.get(dst_key)

                # Case A: Filter-only final hop (no columns projected -> fast semi-join, zero fan-out!)
                # Do NOT mark dst_tbl in joined_tables so a subsequent target needing columns
                # or traversing through dst_tbl can still project/join it.
                if (
                    is_final_hop
                    and has_filter
                    and not wanted_cols
                    and not extra_hop_keys
                    and dst_tbl not in intermediate_tables
                ):
                    if dst_tbl not in semi_joined_tables:
                        right_lf = dst_df.select([dst_key]).unique().lazy()
                        cur_lf, right_lf, join_l, join_r, used_tmp = _cast_key_pair(
                            cur_lf, left_key_col, right_lf, dst_key, left_dtype, right_dtype
                        )
                        cur_lf = cur_lf.join(
                            right_lf,
                            left_on=join_l,
                            right_on=join_r,
                            how="semi",
                        )
                        if used_tmp:
                            cur_lf = cur_lf.drop([join_l])
                        semi_joined_tables.add(dst_tbl)
                    continue

                # Case B: Need columns (or intermediate hop) -> project minimal columns + dedupe lookup
                proj = [dst_key]
                for c in wanted_cols + extra_hop_keys:
                    if c in dst_df.columns and c not in proj:
                        proj.append(c)

                right_lf = dst_df.select(proj).lazy()
                if deduplicate_lookups:
                    # Check if right key has duplicate values (e.g. linked FACT / M:N table)
                    non_key_cols = [c for c in proj if c != dst_key]
                    is_non_unique = (
                        bool(non_key_cols)
                        and dst_df.height > 0
                        and int(dst_df[dst_key].n_unique()) < dst_df.height
                    )
                    if is_non_unique:
                        self.last_dedup_warnings.append(
                            f"Deduplicated '{dst_tbl}' on '{dst_key}' ({dst_df.height} rows -> {int(dst_df[dst_key].n_unique())} unique keys) to prevent fan-out"
                        )
                        hop_key_set = set(extra_hop_keys)
                        agg_exprs = []
                        for c in non_key_cols:
                            if c in hop_key_set:
                                # Preserve exact foreign/hop key value (never average IDs)
                                agg_exprs.append(pl.col(c).drop_nulls().first().alias(c))
                            else:
                                dt = dst_df.schema.get(c)
                                if dt is not None and (
                                    (hasattr(dt, "is_numeric") and dt.is_numeric())
                                    or str(dt) in ("Int8", "Int16", "Int32", "Int64", "UInt8", "UInt16", "UInt32", "UInt64", "Float32", "Float64")
                                ):
                                    base_meta = self.tables.get(base_table)
                                    dst_meta = self.tables.get(dst_tbl)
                                    _low_c = c.strip().lower()
                                    _is_id_attr = (
                                        _low_c in ("id", "year", "month", "day", "quarter", "zip", "zipcode", "postal", "postal_code", "code", "tier", "rank", "index", "key")
                                        or _low_c.endswith(("_id", "_code", "_key", "_zip", "_postal", "_year", "_num", "_number", "_tier", "_rank", "_idx"))
                                    )
                                    if _is_id_attr:
                                        agg_exprs.append(pl.col(c).drop_nulls().first().alias(c))
                                    elif (base_meta is not None and base_meta.role == "dim") or (dst_meta is not None and dst_meta.role == "fact"):
                                        agg_exprs.append(pl.col(c).sum().alias(c))
                                    else:
                                        agg_exprs.append(pl.col(c).mean().alias(c))
                                else:
                                    agg_exprs.append(pl.col(c).drop_nulls().first().alias(c))
                        right_lf = right_lf.group_by(dst_key).agg(agg_exprs)
                    else:
                        right_lf = right_lf.unique(subset=[dst_key], keep="first")

                # Rename non-key columns consistently when qualify_linked_columns is True,
                # or when they collide with cur_cols / appear in 2+ joined tables.
                rename_map: Dict[str, str] = {}
                for c in proj:
                    if c == dst_key:
                        continue
                    needs_qual = bool(qualify_linked_columns) or (c in cur_cols) or (col_table_counts.get(c, 0) > 1)
                    target_name = f"{dst_tbl}.{c}" if needs_qual else c
                    if target_name != c:
                        rename_map[c] = target_name
                    col_alias[(dst_tbl, c)] = target_name
                    cur_cols.add(target_name)

                # Ensure right join key doesn't collide with an unrelated column
                right_join_col = dst_key
                if dst_key in cur_cols and dst_key != left_key_col:
                    right_join_col = f"__rel_key_{dst_tbl}_{dst_key}"
                    rename_map[dst_key] = right_join_col

                if rename_map:
                    right_lf = right_lf.rename(rename_map)

                # Always preserve Calendar.Date (cast to pl.Date) when dst_tbl is a marked
                # Date Table, or preserve dst_key when explicitly requested.
                dst_meta_obj = self.tables.get(dst_tbl)
                is_date_tbl = bool(dst_meta_obj is not None and dst_meta_obj.is_date_table)
                dst_key_requested = dst_key in wanted_cols
                if is_date_tbl:
                    proj_key_name = f"{dst_tbl}.{dst_key}"
                    if proj_key_name not in cur_cols:
                        if right_dtype == pl.Date:
                            date_expr = pl.col(right_join_col)
                        elif isinstance(right_dtype, pl.Datetime) or right_dtype == pl.Datetime:
                            date_expr = pl.col(right_join_col).dt.date()
                        elif _dtype_family(right_dtype) == "string":
                            date_expr = _parse_date_expr_polars(right_join_col)
                        else:
                            date_expr = pl.col(right_join_col).cast(pl.Date, strict=False)
                        right_lf = right_lf.with_columns(date_expr.alias(proj_key_name))
                        col_alias[(dst_tbl, dst_key)] = proj_key_name
                        cur_cols.add(proj_key_name)
                elif dst_key_requested:
                    needs_qual_k = bool(qualify_linked_columns) or (dst_key in cur_cols) or (col_table_counts.get(dst_key, 0) > 1)
                    proj_key_name = f"{dst_tbl}.{dst_key}" if needs_qual_k else dst_key
                    if proj_key_name not in cur_cols:
                        right_lf = right_lf.with_columns(pl.col(right_join_col).alias(proj_key_name))
                        col_alias[(dst_tbl, dst_key)] = proj_key_name
                        cur_cols.add(proj_key_name)

                cur_lf, right_lf, join_l, join_r, used_tmp = _cast_key_pair(
                    cur_lf, left_key_col, right_lf, right_join_col, left_dtype, right_dtype
                )
                if used_tmp:
                    # Drop the uncast right key column so it cannot collide with cur_cols
                    right_lf = right_lf.drop([right_join_col])

                join_how = "inner" if has_filter else "left"
                cur_lf = cur_lf.join(
                    right_lf,
                    left_on=join_l,
                    right_on=join_r,
                    how=join_how,
                )
                if used_tmp:
                    cur_lf = cur_lf.drop([join_l])
                elif right_join_col.startswith("__rel_key_"):
                    cur_lf = cur_lf.drop(right_join_col)
                if (dst_tbl, dst_key) not in col_alias:
                    col_alias[(dst_tbl, dst_key)] = left_key_col
                joined_tables.add(dst_tbl)

        # Final column selection when base_table explicitly listed required columns
        if base_table in req_map:
            final_cols: List[str] = []
            for t, cols in req_map.items():
                for c in cols:
                    actual = col_alias.get((t, c), c)
                    if actual not in final_cols:
                        final_cols.append(actual)
            avail = set(cur_lf.collect_schema().names())
            final_cols = [c for c in final_cols if c in avail]
            if final_cols:
                cur_lf = cur_lf.select(final_cols)

        return cur_lf.collect()

    # ------------------------------------------------------------------
    # Analysis-frame, cross-table slicer & multi-fact KPI helpers
    # ------------------------------------------------------------------

    def lookup_tables_for(self, base_table: str) -> List[str]:
        """Return reachable lookup DIM tables along N:1 / 1:1 chains from *base_table*.

        Strictly traverses only N:1 / 1:1 lookup hops (or reverse 1:N / 1:1 hops)
        into ``dim`` tables — NEVER traversing across 1:N / M:N edges into sibling
        ``fact`` tables so multi-fact models cannot fan out. Cross-fact filtering
        is handled by ``propagate_filters()`` and ``semantic_query_planner``.
        """
        if base_table not in self.tables:
            return []

        adj: Dict[str, List[str]] = {t: [] for t in self.tables}
        for rel in self.active_relationships():
            if rel.from_table not in self.tables or rel.to_table not in self.tables:
                continue
            to_meta = self.tables[rel.to_table]
            from_meta = self.tables[rel.from_table]
            # Forward N:1 or 1:1 into a DIM lookup table
            if rel.cardinality in ("N:1", "1:1") and to_meta.role == "dim":
                adj[rel.from_table].append(rel.to_table)
            # Reverse 1:N (equivalent to N:1) or 1:1 into a DIM lookup table
            if rel.cardinality in ("1:N", "1:1") and from_meta.role == "dim":
                adj[rel.to_table].append(rel.from_table)

        visited = {base_table}
        q: deque[Tuple[str, int]] = deque([(base_table, 0)])
        out: List[Tuple[int, str]] = []
        while q:
            cur, depth = q.popleft()
            for nxt in adj.get(cur, []):
                if nxt in visited:
                    continue
                visited.add(nxt)
                out.append((depth + 1, nxt))
                q.append((nxt, depth + 1))

        out.sort(key=lambda tup: (tup[0], tup[1]))
        return [name for _, name in out]

    def build_analysis_frame(
        self,
        base_table: Optional[str] = None,
        *,
        include_lookup_dims: bool = True,
        filters: Optional[Dict[str, List[dict]]] = None,
        qualify_linked_columns: bool = True,
    ) -> Any:
        """Build a Polars DataFrame at *base_table*'s native grain.

        When *include_lookup_dims* is True, non-key columns from reachable
        dimension tables are lazily left-joined (deduplicated on the lookup
        key, guaranteeing zero fan-out) so existing single-frame chart
        builders, KPIs, and slicers can reference dimension attributes
        directly alongside *base_table*'s measures.
        """
        target = base_table if (base_table and base_table in self.tables) else self.default_table
        if not target or target not in self.tables:
            raise ValueError(f"Unknown base_table '{base_table}'.")

        req_cols: Dict[str, List[str]] = {}
        if include_lookup_dims:
            for dim_name in self.lookup_tables_for(target):
                dim_df = self.get_frame(dim_name)
                if dim_df is None:
                    continue
                # Collect non-internal columns from the lookup dimension table
                cols = [
                    str(c) for c in dim_df.columns
                    if str(c) != "__ly_row_id"
                ]
                if cols:
                    req_cols[dim_name] = cols

        return self.resolve_query_frame(
            target,
            required_columns=req_cols or None,
            filters=filters or None,
            deduplicate_lookups=True,
            qualify_linked_columns=qualify_linked_columns,
        )

    def find_column_table(
        self,
        column: str,
        preferred_table: str = "",
    ) -> Tuple[Optional[str], str]:
        """Resolve which table owns *column*, returning ``(table_name, raw_col)``.

        Handles qualified ``"TableName.col_name"`` names created when columns
        collide across tables, then prefers conformed dimension tables so a
        dashboard slicer on a shared dimension (e.g. ``region_name`` or
        ``category``) pushes filters to every linked fact table.
        """
        col = str(column or "").strip()
        if not col:
            return None, ""

        # 1. Explicit "TableName.col" qualification
        if "." in col:
            prefix, rest = col.split(".", 1)
            if prefix in self.tables:
                meta = self.tables[prefix]
                if rest in meta.columns:
                    return prefix, rest

        # 2. Explicit preferred table
        if preferred_table and preferred_table in self.tables:
            if col in self.tables[preferred_table].columns:
                return preferred_table, col

        # 3. Prefer conformed dimension tables first so cross-fact filtering works
        for name, meta in self.tables.items():
            if meta.role == "dim" and col in meta.columns:
                return name, col

        # 4. Default table next
        if self.default_table in self.tables and col in self.tables[self.default_table].columns:
            return self.default_table, col

        # 5. Any remaining table
        for name, meta in self.tables.items():
            if col in meta.columns:
                return name, col

        return None, col

    def slicers_to_model_filters(
        self,
        slicers: Optional[List[dict]],
        *,
        preferred_table: str = "",
    ) -> Dict[str, List[dict]]:
        """Translate active dashboard slicers into ``{table_name: [filter_spec]}``."""
        from services.slicer_service import active_slicers

        filt_map: Dict[str, List[dict]] = {}
        for s in active_slicers(slicers or []):
            if not isinstance(s, dict):
                continue
            spec = dict(s.get("spec") or {})
            col = str(spec.get("column") or s.get("column") or "").strip()
            if not col:
                continue
            explicit_tbl = str(s.get("table") or "").strip()
            if explicit_tbl and explicit_tbl in self.tables and col in self.tables[explicit_tbl].columns:
                tbl, raw_col = explicit_tbl, col
            else:
                tbl, raw_col = self.find_column_table(col, preferred_table=preferred_table)
            if not tbl:
                continue
            spec["column"] = raw_col
            filt_map.setdefault(tbl, []).append(spec)
        return filt_map

    def resolve_slicers_for_table(
        self,
        base_table: Optional[str],
        slicers: Optional[List[dict]],
        *,
        include_lookup_dims: bool = True,
    ) -> Any:
        """Return *base_table* filtered by *slicers* across star-schema edges."""
        target = base_table if (base_table and base_table in self.tables) else self.default_table
        filt_map = self.slicers_to_model_filters(slicers or [])
        return self.build_analysis_frame(
            target,
            include_lookup_dims=include_lookup_dims,
            filters=filt_map or None,
        )

    def filter_frames_for_charts(
        self,
        charts_meta_map: Dict[str, dict],
        slicers: Optional[List[dict]],
        chart_uids: List[str],
    ) -> Dict[str, Any]:
        """Compute filtered Polars frames per chart UID, grouped by ``(grain, filter_set)``.

        Charts built on different fact tables (e.g. ``Sales`` vs ``Targets``)
        each stay at their own native grain while receiving filter pushdown
        from shared conformed dimensions.
        """
        from services.slicer_service import slicers_for_chart

        cache: Dict[Tuple[str, bool, str], Any] = {}
        out: Dict[str, Any] = {}
        all_slicers = list(slicers or [])

        for uid in chart_uids:
            meta = charts_meta_map.get(uid) or {}
            base_tbl = str(meta.get("base_table") or "").strip()
            if not base_tbl or base_tbl not in self.tables:
                base_tbl = self.default_table
            inc_dims = bool(meta.get("include_lookup_dims", True))
            eff = slicers_for_chart(all_slicers, uid)
            sig = json.dumps(
                [
                    (
                        str(s.get("table") or ""),
                        str(s.get("column") or ""),
                        s.get("spec") or {},
                    )
                    for s in eff
                    if isinstance(s, dict)
                ],
                sort_keys=True,
                default=str,
            )
            key = (base_tbl, inc_dims, sig)
            if key not in cache:
                cache[key] = self.resolve_slicers_for_table(
                    base_tbl, eff, include_lookup_dims=inc_dims
                )
            out[uid] = cache[key]
        return out

    def recompute_kpis_for_model(
        self,
        kpis: List[dict],
        slicers: Optional[List[dict]] = None,
    ) -> List[dict]:
        """Recompute KPIs against each KPI's own ``base_table`` with model filter pushdown."""
        if not kpis:
            return []
        from services import kpi_service as kpi_svc
        from services.slicer_service import active_slicers, slicers_for_kpi

        kpi_slicers = slicers_for_kpi(slicers or []) if active_slicers(slicers or []) else []
        grouped: Dict[str, List[Tuple[int, dict]]] = {}
        for idx, k in enumerate(kpis):
            if not isinstance(k, dict):
                grouped.setdefault(self.default_table, []).append((idx, k))
                continue
            rec = k.get("_recipe") if isinstance(k.get("_recipe"), dict) else {}
            tbl = str(rec.get("base_table") or k.get("base_table") or "").strip()
            if not tbl or tbl not in self.tables:
                tbl = self.default_table
            grouped.setdefault(tbl, []).append((idx, k))

        results: List[Optional[dict]] = [None] * len(kpis)
        for tbl, items in grouped.items():
            sub_kpis = [k for _, k in items]
            frame = self.resolve_slicers_for_table(
                tbl, kpi_slicers, include_lookup_dims=True
            )
            recomputed = kpi_svc.recompute_all(
                sub_kpis,
                frame,
                data_model=self,
                semantic_catalog=self.semantic_catalog,
                active_filters=kpi_slicers,
            )
            for (orig_idx, _), updated in zip(items, recomputed):
                results[orig_idx] = updated

        return [r if r is not None else k for r, k in zip(results, kpis)]


    def _attach_set_valued_slicer_column(
        self,
        base_df: Any,
        base_table: str,
        src_table: str,
        raw_col: str,
        alias_col: str,
    ) -> Any:
        """Attach *src_table.raw_col* onto *base_df* as a list of unique values per row.

        Used when a slicer lives across a 1:N or M:N relationship hop so the
        exported HTML keeps *base_table*'s exact native grain with zero fan-out.
        """
        import polars as pl

        path = self.shortest_path(base_table, src_table)
        if not path:
            return base_df

        # Walk backwards from src_table toward base_table, carrying the join key
        # at each hop and aggregating raw_col into a unique non-null list.
        src_frame = self.get_frame(src_table)
        if src_frame is None or raw_col not in src_frame.columns:
            return base_df

        # Determine the join column on src_table for the final hop
        last_rel, last_dir = path[-1]
        last_fwd = (last_dir == "forward")
        cur_join_col = last_rel.to_col if last_fwd else last_rel.from_col
        if cur_join_col not in src_frame.columns:
            return base_df

        work = (
            src_frame.lazy()
            .select([pl.col(cur_join_col), pl.col(raw_col)])
            .group_by(cur_join_col)
            .agg(pl.col(raw_col).drop_nulls().unique().alias("__ly_set_vals"))
        )

        # Walk intermediate hops (if multi-hop) back to base_table
        for hop_idx in range(len(path) - 1, 0, -1):
            rel, hop_dir = path[hop_idx]
            fwd = (hop_dir == "forward")
            prev_tbl = rel.from_table if fwd else rel.to_table
            prev_key = rel.from_col if fwd else rel.to_col
            cur_key = rel.to_col if fwd else rel.from_col

            prev_rel, prev_dir = path[hop_idx - 1]
            prev_fwd = (prev_dir == "forward")
            next_key = prev_rel.to_col if prev_fwd else prev_rel.from_col

            prev_frame = self.get_frame(prev_tbl)
            if prev_frame is None or prev_key not in prev_frame.columns or next_key not in prev_frame.columns:
                return base_df

            prev_lf = prev_frame.lazy().select([pl.col(next_key), pl.col(prev_key)]).unique()
            work_df = work.collect()
            prev_df = prev_lf.collect()
            if prev_df[prev_key].dtype != work_df[cur_key].dtype:
                prev_df = prev_df.with_columns(pl.col(prev_key).cast(pl.String))
                work_df = work_df.with_columns(pl.col(cur_key).cast(pl.String))
            joined = prev_df.join(work_df, left_on=prev_key, right_on=cur_key, how="inner")
            work = (
                joined.lazy()
                .explode("__ly_set_vals")
                .group_by(next_key)
                .agg(pl.col("__ly_set_vals").drop_nulls().unique())
            )
            cur_join_col = next_key

        # Final left join onto base_df (strictly 1 row per base key -> zero fan-out)
        first_rel, first_dir = path[0]
        first_fwd = (first_dir == "forward")
        base_key = first_rel.from_col if first_fwd else first_rel.to_col
        right_key = first_rel.to_col if first_fwd else first_rel.from_col
        if base_key not in base_df.columns:
            return base_df

        agg_df = work.collect()
        if right_key not in agg_df.columns:
            return base_df

        agg_df = agg_df.rename({"__ly_set_vals": alias_col})
        left_dt = base_df[base_key].dtype
        right_dt = agg_df[right_key].dtype
        if left_dt != right_dt:
            tmp_key = "__ly_tmp_join_key"
            base_with_k = base_df.with_columns(pl.col(base_key).cast(pl.String).alias(tmp_key))
            agg_with_k = agg_df.with_columns(pl.col(right_key).cast(pl.String).alias(tmp_key)).select([tmp_key, alias_col])
            return base_with_k.join(agg_with_k, on=tmp_key, how="left").drop(tmp_key)

        if right_key == base_key:
            return base_df.join(agg_df.select([right_key, alias_col]), on=base_key, how="left")
        return base_df.join(
            agg_df.select([right_key, alias_col]),
            left_on=base_key,
            right_on=right_key,
            how="left",
        )

    def build_export_grain_tables(
        self,
        recipes: Optional[dict],
        slicers: Optional[List[dict]],
        kpis: Optional[List[dict]] = None,
        *,
        meta_map: Optional[Dict[str, dict]] = None,
    ) -> dict:
        """Build one fan-out-free flat table per distinct base grain for HTML export.

        Each grain table retains its native row count: N:1 / 1:1 lookup columns
        are left-joined via ``build_analysis_frame()``, and any slicer column
        reachable only across a 1:N / M:N edge is attached as a set-valued
        Polars ``List`` column so exported HTML slicers work live with zero
        duplicate-row distortion.
        """
        import polars as pl

        meta_map = meta_map or {}
        chart_tables: Dict[str, str] = {}
        kpi_tables: Dict[str, str] = {}
        needed: List[str] = []

        def _add_needed(tbl_name: str) -> str:
            t = tbl_name if (tbl_name and tbl_name in self.tables) else self.default_table
            if t and t not in needed:
                needed.append(t)
            return t

        _add_needed(self.default_table)

        for uid, rec in (recipes or {}).items():
            meta = meta_map.get(uid) or {}
            rec_dict = rec if isinstance(rec, dict) else {}
            tbl = str(meta.get("base_table") or rec_dict.get("base_table") or "").strip()
            chart_tables[str(uid)] = _add_needed(tbl)

        for idx, k in enumerate(kpis or []):
            if not isinstance(k, dict):
                kpi_tables[str(idx)] = self.default_table
                continue
            rec = k.get("_recipe") if isinstance(k.get("_recipe"), dict) else {}
            tbl = str(rec.get("base_table") or k.get("base_table") or "").strip()
            kpi_tables[str(idx)] = _add_needed(tbl)

        # Ensure all tables & columns referenced by Semantic Metrics are included
        # so multi-grain metrics (e.g. Sales / Targets) work 100% offline in HTML.
        metric_columns: Dict[str, List[str]] = {}
        catalog = getattr(self, "semantic_catalog", None)
        if catalog is not None and hasattr(catalog, "list_metrics") and catalog.list_metrics():
            try:
                from services.metric_engine import compile_metric
                from services.semantic_query_planner import _collect_condition_cols

                _tbl_cols = {t: list(m.columns or []) for t, m in self.tables.items()}
                _tbl_aliases = {
                    m.display_name: t
                    for t, m in self.tables.items()
                    if (getattr(m, "display_name", "") or "").strip()
                }
                for m_spec in catalog.list_metrics():
                    try:
                        cm = compile_metric(
                            m_spec.formula,
                            catalog=catalog,
                            table_columns=_tbl_cols,
                            default_table=self.default_table,
                            table_aliases=_tbl_aliases,
                            metric_id=m_spec.id,
                            metric_name=m_spec.name,
                        )
                    except Exception:
                        continue
                    for la in cm.leaf_aggs:
                        lt = _add_needed(la.table or self.default_table)
                        if lt and la.column:
                            metric_columns.setdefault(lt, [])
                            if la.column not in metric_columns[lt]:
                                metric_columns[lt].append(la.column)
                        if la.condition_ast:
                            _collect_condition_cols(la.condition_ast, metric_columns, lt or self.default_table)
                        if getattr(la, "value_ast", None):
                            _collect_condition_cols(la.value_ast, metric_columns, lt or self.default_table)
                            for ct in list(metric_columns.keys()):
                                if ct in self.tables:
                                    _add_needed(ct)
            except Exception:
                log.debug("Could not inspect semantic_catalog during export grain build", exc_info=True)

        frames: Dict[str, Any] = {}
        for base_tbl in needed:
            base_df = self.build_analysis_frame(base_tbl, include_lookup_dims=True)
            if base_df is None:
                continue

            for s in (slicers or []):
                if not isinstance(s, dict):
                    continue
                s_col = str(s.get("column") or "").strip()
                if not s_col or s_col in base_df.columns:
                    continue

                explicit_tbl = str(s.get("table") or "").strip()
                if explicit_tbl and explicit_tbl in self.tables and s_col in self.tables[explicit_tbl].columns:
                    src_tbl, raw_col = explicit_tbl, s_col
                else:
                    src_tbl, raw_col = self.find_column_table(s_col, preferred_table=base_tbl)

                if not src_tbl:
                    continue

                # Alias if already present under qualified or unqualified name
                qual_name = f"{src_tbl}.{raw_col}"
                if raw_col in base_df.columns:
                    base_df = base_df.with_columns(pl.col(raw_col).alias(s_col))
                elif qual_name in base_df.columns:
                    base_df = base_df.with_columns(pl.col(qual_name).alias(s_col))
                elif src_tbl != base_tbl:
                    try:
                        base_df = self._attach_set_valued_slicer_column(
                            base_df, base_tbl, src_tbl, raw_col, s_col
                        )
                    except Exception:
                        log.debug(
                            "Could not attach set-valued slicer %s.%s onto %s",
                            src_tbl, raw_col, base_tbl, exc_info=True,
                        )

            frames[base_tbl] = base_df

        return {
            "frames": frames,
            "default_table": self.default_table,
            "chart_tables": chart_tables,
            "kpi_tables": kpi_tables,
            "metric_columns": metric_columns,
        }

    def distinct_values_for_slicer(
        self,
        slicer: dict,
        other_slicers: Optional[List[dict]] = None,
        limit: int = 500,
    ) -> List[str]:
        """Return distinct values for a slicer column across the model (with cascading)."""
        import polars as pl

        if not isinstance(slicer, dict):
            return []
        col = str(slicer.get("column") or "").strip()
        if not col:
            return []
        explicit_tbl = str(slicer.get("table") or "").strip()
        if explicit_tbl and explicit_tbl in self.tables and col in self.tables[explicit_tbl].columns:
            tbl, raw_col = explicit_tbl, col
        else:
            tbl, raw_col = self.find_column_table(col)
        if not tbl:
            return []

        from services.slicer_service import active_slicers

        if other_slicers and active_slicers(other_slicers):
            sub_df = self.resolve_slicers_for_table(
                tbl, other_slicers, include_lookup_dims=False
            )
        else:
            sub_df = self.get_frame(tbl)
        if sub_df is None or raw_col not in sub_df.columns:
            return []
        sort_col = self.get_sort_by(tbl, raw_col)
        if sort_col and sort_col in sub_df.columns and sort_col != raw_col:
            vals = (
                sub_df.lazy()
                .select([pl.col(raw_col), pl.col(sort_col)])
                .drop_nulls(subset=[raw_col])
                .unique(subset=[raw_col], keep="first")
                .sort(sort_col, nulls_last=True)
                .head(limit)
                .collect()[raw_col]
                .to_list()
            )
        else:
            vals = (
                sub_df.lazy()
                .select(pl.col(raw_col).drop_nulls().unique(maintain_order=True).head(limit))
                .collect()[raw_col]
                .to_list()
            )
        return [str(v) for v in vals]


# ---------------------------------------------------------------------------
# Auto-detection & builder from ComposeSources
# ---------------------------------------------------------------------------

def auto_detect_relationships(
    frames: Dict[str, Any],
    *,
    default_table: str = "",
) -> Tuple[List[Relationship], Dict[str, str]]:
    """executive Star Schema auto-detection of table roles (FACT/DIM) and relationships.

    1. Classifies Date/Calendar dimensions first and links every Fact table's
       primary date column to ``Calendar.Date`` as ``N:1`` (verifying normalized
       date overlap across ISO, US ``M/D/YYYY``, and EU ``D/M/YYYY`` formats).
    2. Scores candidate key pairs across all tables by column name similarity,
       key uniqueness, and actual sampled value overlap — always orienting
       ``N:1`` so the unique (``1``) side is the ``to_table`` (``DIM``).
    3. Avoids redundant ``M:N`` Fact↔Fact links when tables are already
       connected through a shared conformed dimension, while still linking
       otherwise isolated tables via their highest-overlap shared key.

    Returns ``(relationships, roles_map)``.
    """
    from services.dataset_composer import suggest_join_keys

    names = list(frames.keys())
    if len(names) < 2:
        return [], {
            n: ("dim" if _is_calendar_table_name(n, getattr(frames[n], "columns", [])) else "fact")
            for n in names
        }

    heights = {n: int(getattr(frames[n], "height", len(frames[n]))) for n in names}
    cols_map = {n: [str(c) for c in getattr(frames[n], "columns", [])] for n in names}
    dtypes_map = {
        n: {str(c): str(dt) for c, dt in getattr(frames[n], "schema", {}).items()}
        for n in names
    }

    def _is_unique_col(df: Any, col: str) -> bool:
        if col not in getattr(df, "columns", []) or int(getattr(df, "height", 0)) == 0:
            return False
        s = df[col].head(25_000).drop_nulls()
        return len(s) > 0 and int(s.n_unique()) == len(s)

    def _sample_key_set(df: Any, col: str, *, as_date: bool = False) -> set:
        if col not in getattr(df, "columns", []) or int(getattr(df, "height", 0)) == 0:
            return set()
        s = df[col].head(5_000).drop_nulls()
        if len(s) == 0:
            return set()
        if as_date:
            try:
                s = _normalize_date_series_polars(s)
            except Exception:
                pass
        try:
            return set(s.drop_nulls().cast(str).unique().to_list())
        except Exception:
            return {str(v) for v in s.to_list() if v is not None}

    def _overlap_ratio(t1: str, c1: str, t2: str, c2: str, *, as_date: bool = False) -> float:
        s1 = _sample_key_set(frames[t1], c1, as_date=as_date)
        s2 = _sample_key_set(frames[t2], c2, as_date=as_date)
        if not s1 or not s2:
            return 0.0
        inter = len(s1 & s2)
        denom = min(len(s1), len(s2))
        return (inter / denom) if denom else 0.0

    # 1. Identify Date / Calendar dimension tables first
    cal_tables = [n for n in names if _is_calendar_table_name(n, cols_map[n])]
    roles: Dict[str, str] = {n: ("dim" if n in cal_tables else "fact") for n in names}
    non_cal = [n for n in names if n not in cal_tables]
    primary = (
        default_table
        if (default_table in frames and default_table not in cal_tables)
        else (max(non_cal, key=lambda n: heights[n]) if non_cal else names[0])
    )

    rels: List[Relationship] = []
    linked_pairs: set[Tuple[str, str]] = set()
    dims: List[str] = list(cal_tables)

    # Pass 1: Link every non-calendar table's date column to Calendar.Date (N:1)
    for cal_tbl in cal_tables:
        cal_date_col = next(
            (c for c in cols_map[cal_tbl] if c.lower() == "date"),
            next((c for c in cols_map[cal_tbl] if _is_date_col_name(c, dtypes_map[cal_tbl].get(c, ""))), None),
        )
        if not cal_date_col:
            continue
        cal_unique = _is_unique_col(frames[cal_tbl], cal_date_col)
        for tbl in non_cal:
            best_col = None
            best_ov = -1.0
            for c in cols_map[tbl]:
                if not _is_date_col_name(c, dtypes_map[tbl].get(c, "")):
                    continue
                ov = _overlap_ratio(tbl, c, cal_tbl, cal_date_col, as_date=True)
                if ov > best_ov:
                    best_ov = ov
                    best_col = c
            if best_col is not None and (best_ov > 0.0 or len(cal_tables) == 1):
                tbl_unique = _is_unique_col(frames[tbl], best_col)
                card = "1:1" if (tbl_unique and cal_unique) else ("N:1" if cal_unique else "M:N")
                rels.append(Relationship(
                    from_table=tbl, from_col=best_col,
                    to_table=cal_tbl, to_col=cal_date_col,
                    cardinality=card, active=True,
                ))
                linked_pairs.add(tuple(sorted((tbl, cal_tbl))))

    # Helper to find the best matching key pair between two non-calendar tables
    def _best_key_pair(t_a: str, t_b: str) -> Optional[Tuple[str, str, float]]:
        candidates: List[Tuple[float, str, str, float]] = []
        fk, dk = suggest_join_keys(cols_map[t_a], cols_map[t_b])
        pair_pool: List[Tuple[str, str]] = []
        if fk and dk:
            pair_pool.append((fk, dk))
        for ca in cols_map[t_a]:
            na = ca.lower().replace("_", "")
            for cb in cols_map[t_b]:
                nb = cb.lower().replace("_", "")
                if (ca, cb) in pair_pool:
                    continue
                if na == nb or (na.endswith("id") and nb.endswith("id") and (na in nb or nb in na)):
                    pair_pool.append((ca, cb))
        for ca, cb in pair_pool:
            na = ca.lower().replace("_", "")
            nb = cb.lower().replace("_", "")
            if na != nb and not (
                (na.endswith("id") and nb.endswith("id"))
                or (na in nb or nb in na)
            ):
                continue
            as_dt = _is_date_col_name(ca, dtypes_map[t_a].get(ca, "")) or _is_date_col_name(cb, dtypes_map[t_b].get(cb, ""))
            ov = _overlap_ratio(t_a, ca, t_b, cb, as_date=as_dt)
            if ov <= 0.0:
                continue
            name_bonus = 0.25 if na == nb else 0.05
            uniq_bonus = 0.20 if (_is_unique_col(frames[t_a], ca) or _is_unique_col(frames[t_b], cb)) else 0.0
            candidates.append((ov + name_bonus + uniq_bonus, ca, cb, ov))
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0], reverse=True)
        _, best_ca, best_cb, best_ov = candidates[0]
        return best_ca, best_cb, best_ov

    # Pass 2: Discover true Lookup Dimensions (unique keys) and link to Fact tables (N:1 / 1:1)
    ordered_non_cal = sorted(non_cal, key=lambda x: heights[x])
    for i, t_a in enumerate(ordered_non_cal):
        for t_b in ordered_non_cal[i + 1:]:
            pair_key = tuple(sorted((t_a, t_b)))
            if pair_key in linked_pairs:
                continue
            best = _best_key_pair(t_a, t_b)
            if best is None:
                continue
            ca, cb, _ov = best
            a_uniq = _is_unique_col(frames[t_a], ca)
            b_uniq = _is_unique_col(frames[t_b], cb)
            if a_uniq and not b_uniq:
                roles[t_a] = "dim"
                if t_a not in dims:
                    dims.append(t_a)
                rels.append(Relationship(from_table=t_b, from_col=cb, to_table=t_a, to_col=ca, cardinality="N:1"))
                linked_pairs.add(pair_key)
            elif b_uniq and not a_uniq:
                roles[t_b] = "dim"
                if t_b not in dims:
                    dims.append(t_b)
                rels.append(Relationship(from_table=t_a, from_col=ca, to_table=t_b, to_col=cb, cardinality="N:1"))
                linked_pairs.add(pair_key)
            elif a_uniq and b_uniq:
                dim_side = t_a if heights[t_a] <= heights[t_b] else t_b
                fact_side = t_b if dim_side == t_a else t_a
                fc = cb if fact_side == t_b else ca
                dc = ca if dim_side == t_a else cb
                roles[dim_side] = "dim"
                if dim_side not in dims:
                    dims.append(dim_side)
                rels.append(Relationship(from_table=fact_side, from_col=fc, to_table=dim_side, to_col=dc, cardinality="1:1"))
                linked_pairs.add(pair_key)

    # Pass 3: Connect any still-disconnected components (e.g. multi-fact tables without a shared dim) via best M:N key
    def _connected_set(start: str) -> set[str]:
        adj: Dict[str, List[str]] = {n: [] for n in names}
        for r in rels:
            adj[r.from_table].append(r.to_table)
            adj[r.to_table].append(r.from_table)
        seen = {start}
        q = [start]
        while q:
            cur = q.pop(0)
            for nxt in adj.get(cur, []):
                if nxt not in seen:
                    seen.add(nxt)
                    q.append(nxt)
        return seen

    reached = _connected_set(primary)
    for other in ordered_non_cal:
        if other in reached:
            continue
        best_edge = None
        for anchor in sorted(reached):
            if anchor in cal_tables:
                continue
            best = _best_key_pair(anchor, other)
            if best is not None:
                ca, cb, ov = best
                if best_edge is None or ov > best_edge[0]:
                    best_edge = (ov, anchor, ca, other, cb)
        if best_edge is not None:
            _, anchor, ca, other_tbl, cb = best_edge
            rels.append(Relationship(from_table=anchor, from_col=ca, to_table=other_tbl, to_col=cb, cardinality="M:N"))
            linked_pairs.add(tuple(sorted((anchor, other_tbl))))
            reached = _connected_set(primary)

    return rels, roles


def build_model_from_sources(
    sources: Sequence[Any],
    relationships: Sequence[dict | Relationship],
    *,
    default_table: str = "",
    roles: Optional[Dict[str, str]] = None,
    positions: Optional[Dict[str, Tuple[float, float]]] = None,
    cloud_sources: Optional[Dict[str, dict]] = None,
    preloaded_frames: Optional[Dict[str, Any]] = None,
    persist: bool = True,
) -> Tuple[RelationshipModel, List[str]]:
    """Load multiple ``ComposeSource`` inputs into a ``RelationshipModel``."""
    from services.dataset_composer import coerce_source, load_source_lazy

    model = RelationshipModel()
    log_lines: List[str] = []
    roles = dict(roles or {})
    positions = dict(positions or {})
    cloud_sources = dict(cloud_sources or {})
    preloaded_frames = dict(preloaded_frames or {})

    for raw_src in sources:
        src = coerce_source(raw_src)
        if src.name in preloaded_frames and preloaded_frames[src.name] is not None:
            df = preloaded_frames[src.name]
        else:
            df = load_source_lazy(src).collect()
        df = _strip_internal_cols(df)
        role = roles.get(src.name, "fact")
        pos = positions.get(src.name, (0.0, 0.0))
        cref = cloud_sources.get(src.name)
        model.add_table(
            src.name,
            df,
            role=role,
            source_path=str(src.path or ""),
            sheet_name=src.sheet_name,
            separator=getattr(src, "separator", None),
            cloud_ref=dict(cref) if isinstance(cref, dict) else None,
            position=pos,
        )
        log_lines.append(
            f"Loaded table '{src.name}' ({role.upper()}): {df.height:,} rows × {df.width} cols"
        )

    if default_table and default_table in model.tables:
        model.default_table = default_table

    for r in relationships:
        rel = r if isinstance(r, Relationship) else Relationship.from_dict(r)
        if rel.from_table in model.tables and rel.to_table in model.tables:
            model.add_relationship(rel)
            diag = model.diagnose_relationship(rel)
            log_lines.append(
                f"Linked {rel.from_table}.{rel.from_col} ↔ {rel.to_table}.{rel.to_col} "
                f"[{rel.cardinality}]: {diag.message}"
            )

    if persist:
        try:
            model.persist_tables()
        except Exception as exc:
            log.warning("RelationshipModel.persist_tables failed: %s", exc)

    return model, log_lines
