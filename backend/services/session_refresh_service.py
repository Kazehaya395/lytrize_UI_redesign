"""services/session_refresh_service.py -- Dataset replacement & full dashboard refresh.

Allows users to update an existing saved or imported session dashboard with a
new version of its dataset (CSV, Parquet, Excel, or SQL database table/query)
without rebuilding the dashboard from scratch.

Capabilities
------------
* Handles all four file-matching scenarios cleanly:
  1. Same dimensions (rows x cols), same format, different filename
  2. Same dimensions, different file format (CSV / Parquet / XLSX)
  3. Different dimensions, same file format, compatible structure
  4. Different dimensions and different file formats
* Supports database-backed dashboards by identifying and validating the
  database table name, column structure, dtype compatibility, and row/column
  dimensions before updating.
* Replays saved transformation steps (``pipeline_json``) before regenerating
  every chart, KPI (top-level and per-page), and slicer (top-level and
  per-page), while preserving dashboard title, notes, custom chart titles,
  canvas geometry, multi-page structure, and export styles.

Pure backend service (no Qt imports) so it can be exercised headlessly in
automated tests and called from background workers in the desktop UI.
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

_SUPPORTED_FILE_EXTS = {
    ".csv": "csv",
    ".tsv": "tsv",
    ".parquet": "parquet",
    ".pq": "parquet",
    ".xlsx": "xlsx",
    ".xls": "xls",
}

_DB_KINDS = {"sql", "postgres", "postgresql", "mysql", "mariadb", "sqlite",
             "duckdb", "mssql", "snowflake", "bigquery", "oracle", "database"}


# ---------------------------------------------------------------------------
# Schema & source-spec helpers
# ---------------------------------------------------------------------------

def dtype_family(dtype: Any) -> str:
    """Map a Polars dtype (or string repr) to a coarse compatibility family."""
    text = str(dtype or "").strip().lower()
    if not text:
        return "other"
    if any(tok in text for tok in (
        "int", "uint", "float", "decimal",
    )):
        return "numeric"
    if any(tok in text for tok in (
        "date", "datetime", "time", "duration",
    )):
        return "datetime"
    if "bool" in text:
        return "boolean"
    if any(tok in text for tok in (
        "utf8", "string", "str", "categorical", "enum", "object",
    )):
        return "string"
    return "other"


def is_internal_column(name: str) -> bool:
    """Return True for synthetic engine columns (e.g. ``__ly_row_id``) hidden from users."""
    col = str(name or "")
    return col == "__ly_row_id" or col.endswith("__ly_row_id")


def extract_schema_profile(df: Any) -> dict:
    """Return compact ``{rows, cols, columns: {name: dtype_family}}`` for *df*."""
    if df is None:
        return {"rows": 0, "cols": 0, "columns": {}}
    cols = [c for c in list(getattr(df, "columns", [])) if not is_internal_column(c)]
    schema = getattr(df, "schema", {}) or {}
    col_map: Dict[str, str] = {}
    for c in cols:
        col_map[str(c)] = dtype_family(schema.get(c, ""))
    height = int(getattr(df, "height", len(df)))
    return {
        "rows": height,
        "cols": len(cols),
        "columns": col_map,
    }


def infer_format_from_name(name: str, source_spec: Optional[dict] = None) -> str:
    """Return a canonical format label (``csv``, ``parquet``, ``xlsx``, ``sql``, ...)."""
    spec = source_spec if isinstance(source_spec, dict) else {}
    kind = str(spec.get("kind") or "").strip().lower()
    fmt = str(spec.get("format") or "").strip().lower()
    if fmt:
        return fmt
    if kind in _DB_KINDS or spec.get("table") or spec.get("query"):
        return kind or "sql"
    suffix = Path(str(name or "")).suffix.lower()
    if suffix in _SUPPORTED_FILE_EXTS:
        return _SUPPORTED_FILE_EXTS[suffix]
    if kind:
        return kind
    return "unknown"


def is_database_source(spec: Optional[dict]) -> bool:
    """Return True if *spec* describes a SQL/database-backed source."""
    if not isinstance(spec, dict) or not spec:
        return False
    kind = str(spec.get("kind") or "").strip().lower()
    if kind in _DB_KINDS:
        return True
    if spec.get("table") or spec.get("query"):
        return True
    uri = str(spec.get("uri") or "").strip().lower()
    if "://" in uri and not uri.startswith("file://"):
        return True
    return False


def _serialize_compose_spec(raw_compose: Any) -> Optional[dict]:
    """Return a JSON-safe, credential-free summary of a multi-file compose spec."""
    if not isinstance(raw_compose, dict) or not raw_compose:
        return None
    mode = str(raw_compose.get("mode") or "").strip().lower()
    if mode not in ("union", "join", "model"):
        return None

    def _sanitize_cloud_ref(raw_ref: Any) -> Optional[dict]:
        if raw_ref is None:
            return None
        if hasattr(raw_ref, "to_dict"):
            raw_ref = raw_ref.to_dict()
        if not isinstance(raw_ref, dict) or not raw_ref.get("file_id"):
            return None
        try:
            from services.cloud_connectors.base import CloudFileRef
            return CloudFileRef.from_dict(raw_ref).to_dict()
        except Exception:
            return {
                str(k): v
                for k, v in raw_ref.items()
                if not any(tok in str(k).lower() for tok in ("token", "secret", "password", "api_key", "private_key"))
            }

    raw_cloud_sources = raw_compose.get("cloud_sources")
    clean_cloud_sources: Dict[str, dict] = {}
    if isinstance(raw_cloud_sources, dict):
        for cname, cref in raw_cloud_sources.items():
            sref = _sanitize_cloud_ref(cref)
            if sref:
                clean_cloud_sources[str(cname)] = sref

    def _ser_source(src: Any) -> Optional[dict]:
        if isinstance(src, dict):
            p = src.get("path") or src.get("source_path")
            name = src.get("name") or (Path(str(p)).stem if p else "")
            sheet = src.get("sheet_name")
            sep = src.get("separator") or ","
            sref = _sanitize_cloud_ref(src.get("cloud_ref"))
        else:
            p = getattr(src, "path", None)
            name = getattr(src, "name", "")
            sheet = getattr(src, "sheet_name", None)
            sep = getattr(src, "separator", ",") or ","
            sref = _sanitize_cloud_ref(getattr(src, "cloud_ref", None))
        if not p:
            return None
        entry: Dict[str, Any] = {"name": str(name), "path": str(p)}
        if sheet not in (None, ""):
            entry["sheet_name"] = sheet
        if sep and sep != ",":
            entry["separator"] = str(sep)
        if sref is None and str(name) in clean_cloud_sources:
            sref = clean_cloud_sources[str(name)]
        if sref is not None:
            entry["cloud_ref"] = sref
            clean_cloud_sources[str(name)] = sref
        return entry

    out: Dict[str, Any] = {"mode": mode}
    if raw_compose.get("label"):
        out["label"] = str(raw_compose["label"])
    if mode == "union":
        sources = [_ser_source(s) for s in (raw_compose.get("sources") or [])]
        sources = [s for s in sources if s]
        if not sources:
            return None
        out["sources"] = sources
        if raw_compose.get("source_column"):
            out["source_column"] = str(raw_compose["source_column"])
        out["use_duckdb"] = bool(raw_compose.get("use_duckdb", False))
        if clean_cloud_sources:
            out["cloud_sources"] = clean_cloud_sources
        return out
    if mode == "join":
        fact = _ser_source(raw_compose.get("fact_source"))
        if not fact:
            return None
        out["fact_source"] = fact
        jcs = []
        for jc in (raw_compose.get("join_configs") or []):
            if not isinstance(jc, dict):
                continue
            dim = _ser_source(jc.get("dim_source"))
            if not dim:
                continue
            jcs.append({
                "dim_source": dim,
                "dim_name": str(jc.get("dim_name") or dim["name"]),
                "fact_key": str(jc.get("fact_key") or ""),
                "dim_key": str(jc.get("dim_key") or ""),
                "join_type": str(jc.get("join_type") or "left"),
                "cols_to_bring": [str(c) for c in (jc.get("cols_to_bring") or [])],
                "dedupe_dim": bool(jc.get("dedupe_dim", True)),
            })
        out["join_configs"] = jcs
        if clean_cloud_sources:
            out["cloud_sources"] = clean_cloud_sources
        return out
    # model
    sources = [_ser_source(s) for s in (raw_compose.get("sources") or [])]
    sources = [s for s in sources if s]
    if sources:
        out["sources"] = sources
    if isinstance(raw_compose.get("relationships"), list):
        out["relationships"] = [dict(r) for r in raw_compose["relationships"] if isinstance(r, dict)]
    if raw_compose.get("default_table"):
        out["default_table"] = str(raw_compose["default_table"])
    if isinstance(raw_compose.get("roles"), dict):
        out["roles"] = {str(k): str(v) for k, v in raw_compose["roles"].items()}
    if isinstance(raw_compose.get("positions"), dict):
        out["positions"] = {
            str(k): list(v) if isinstance(v, (list, tuple)) else v
            for k, v in raw_compose["positions"].items()
        }
    if clean_cloud_sources:
        out["cloud_sources"] = clean_cloud_sources
    return out


def redact_source_spec(spec: Optional[dict], *, df: Any = None) -> dict:
    """Build a credential-free, JSON-safe source metadata dict for persistence."""
    from services.data_source import _redact

    raw = dict(spec or {})
    out: Dict[str, Any] = {}
    for key in ("kind", "format", "label", "file_name", "table", "query",
                "engine", "limit", "fingerprint", "compose_mode"):
        val = raw.get(key)
        if val not in (None, ""):
            out[key] = val
    raw_path = raw.get("source_path") or raw.get("file_path")
    if raw_path not in (None, ""):
        out["source_path"] = str(raw_path)
    if raw.get("sheet_name") not in (None, ""):
        out["sheet_name"] = raw["sheet_name"]
    if raw.get("compose_spec"):
        ser_compose = _serialize_compose_spec(raw.get("compose_spec"))
        if ser_compose:
            out["compose_spec"] = ser_compose
    raw_cref = raw.get("cloud_ref")
    if hasattr(raw_cref, "to_dict"):
        raw_cref = raw_cref.to_dict()
    if isinstance(raw_cref, dict) and raw_cref.get("file_id"):
        try:
            from services.cloud_connectors.base import CloudFileRef
            out["cloud_ref"] = CloudFileRef.from_dict(raw_cref).to_dict()
        except Exception:
            out["cloud_ref"] = {
                str(k): v
                for k, v in raw_cref.items()
                if not any(tok in str(k).lower() for tok in ("token", "secret", "password", "api_key", "private_key"))
            }
    if isinstance(raw.get("_semantic_catalog"), dict) and raw["_semantic_catalog"]:
        out["_semantic_catalog"] = dict(raw["_semantic_catalog"])
    if raw.get("uri"):
        out["uri"] = _redact(str(raw["uri"]))
    if df is not None:
        profile = extract_schema_profile(df)
        out["rows_count"] = profile["rows"]
        out["cols_count"] = profile["cols"]
        out["columns"] = profile["columns"]
    else:
        if "rows_count" in raw:
            out["rows_count"] = int(raw["rows_count"])
        if "cols_count" in raw:
            out["cols_count"] = int(raw["cols_count"])
        if isinstance(raw.get("columns"), dict):
            out["columns"] = dict(raw["columns"])
    return out


# ---------------------------------------------------------------------------
# Replacement dataset loaders (CSV, Parquet, Excel, SQL Database)
# ---------------------------------------------------------------------------

def _drop_row_id(frame: Any, row_id: Optional[str]) -> Any:
    """Perform drop row id."""
    if row_id and row_id in getattr(frame, "columns", []):
        return frame.drop(row_id)
    return frame


def load_replacement_file(
    path: str | Path,
    *,
    sheet_name: Any = None,
) -> Tuple[Any, Any, dict]:
    """Load a replacement CSV, Parquet, or Excel file into ``(pl.DataFrame, PolarsDataset, source_spec)``."""
    import polars as pl
    from services.polars_engine import ensure_dataset, open_csv

    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Dataset file not found: {p}")

    suffix = p.suffix.lower()
    if suffix not in _SUPPORTED_FILE_EXTS:
        supported = ", ".join(sorted(_SUPPORTED_FILE_EXTS))
        raise ValueError(f"Unsupported file format {suffix!r}. Supported: {supported}")

    fmt = _SUPPORTED_FILE_EXTS[suffix]
    df_user: Optional[pl.DataFrame] = None
    polars_data = None

    if fmt in ("csv", "tsv"):
        sep = "\t" if fmt == "tsv" else ","
        try:
            from services.data_engine import import_csv_fast
            df_user, polars_data = import_csv_fast(p, separator=sep)
        except Exception:
            polars_data = open_csv(p, separator=sep)
            df_user = _drop_row_id(polars_data.frame.collect(),
                                   getattr(polars_data, "row_id", None))
    elif fmt == "parquet":
        from services.data_source import ParquetSource
        src = ParquetSource(p)
        polars_data = src.to_dataset()
        df_user = _drop_row_id(polars_data.frame.collect(),
                               getattr(polars_data, "row_id", None))
    else:  # xlsx / xls
        from services.data_engine import read_excel_fast
        target_sheet = 0 if sheet_name in (None, "") else sheet_name
        df_user = read_excel_fast(p, sheet_name=target_sheet)
        polars_data = ensure_dataset(df_user, source=str(p))

    spec_raw: Dict[str, Any] = {
        "kind": "file",
        "format": fmt,
        "file_name": p.name,
        "label": p.name,
        "source_path": str(p),
    }
    if fmt in ("xlsx", "xls") and sheet_name not in (None, ""):
        spec_raw["sheet_name"] = sheet_name
    source_spec = redact_source_spec(spec_raw, df=df_user)
    return df_user, polars_data, source_spec


def _safe_is_local_file(raw_path: Any) -> Optional[Path]:
    """Return resolved Path if *raw_path* exists as a regular file on this OS, else None."""
    if not raw_path:
        return None
    try:
        p = Path(str(raw_path)).expanduser()
        if p.is_file():
            return p.resolve()
    except OSError:
        return None
    return None


def auto_load_session_dataset(
    source_spec: Optional[dict],
    *,
    pipeline_json: str = "[]",
    session_meta: Optional[dict] = None,
    session_charts: Optional[list] = None,
    override_path: Optional[str | Path] = None,
    save_bundle: bool = True,
) -> Dict[str, Any]:
    """Silently reload a saved session's dataset from its local path or compose spec.

    Supports single CSV/Parquet/Excel files (including Excel ``sheet_name``) and
    multi-file Union/Join compositions, replays ``pipeline_json`` against the
    loaded raw frame, checks for required-column drift, and optionally persists
    a fresh Parquet bundle snapshot. Never raises into UI callers.
    """
    spec = dict(source_spec or {})
    warnings: List[str] = []

    if not override_path and is_database_source(spec):
        return {
            "ok": False,
            "reason": "database_source",
            "is_database": True,
            "expected_path": "",
            "warnings": [],
        }

    loaded_df = None
    polars_ds = None
    data_model = None
    updated_spec = dict(spec)

    try:
        if override_path:
            p = _safe_is_local_file(override_path)
            if p is None:
                return {
                    "ok": False,
                    "reason": "file_missing",
                    "is_database": False,
                    "expected_path": str(override_path),
                    "warnings": [],
                }
            loaded_df, polars_ds, new_spec = load_replacement_file(
                p, sheet_name=spec.get("sheet_name")
            )
            updated_spec = dict(spec)
            updated_spec.update(new_spec)
        elif isinstance(spec.get("cloud_ref"), dict) and spec["cloud_ref"].get("file_id"):
            from services.cloud_connectors import CloudFileRef, get_provider

            ref = CloudFileRef.from_dict(spec["cloud_ref"])
            cached_p = _safe_is_local_file(ref.local_cache_path) or _safe_is_local_file(
                spec.get("source_path") or spec.get("file_path")
            )
            if cached_p is None:
                # Local cache missing (e.g. cleared or moved PC) — re-download silently
                try:
                    provider = get_provider(ref.provider)
                    dl_path = provider.download_to_cache(ref, interactive=False)
                    cached_p = _safe_is_local_file(dl_path)
                except Exception as cloud_exc:
                    return {
                        "ok": False,
                        "reason": "cloud_unavailable",
                        "is_database": False,
                        "expected_path": ref.effective_filename(),
                        "error": str(cloud_exc),
                        "warnings": [],
                    }
            if cached_p is None:
                return {
                    "ok": False,
                    "reason": "file_missing",
                    "is_database": False,
                    "expected_path": ref.effective_filename(),
                    "warnings": [],
                }
            loaded_df, polars_ds, new_spec = load_replacement_file(
                cached_p, sheet_name=spec.get("sheet_name")
            )
            ref.local_cache_path = str(cached_p)
            updated_spec = dict(spec)
            updated_spec.update(new_spec)
            updated_spec["kind"] = "cloud"
            updated_spec["file_name"] = ref.effective_filename()
            updated_spec["label"] = ref.effective_filename()
            updated_spec["source_path"] = str(cached_p)
            updated_spec["cloud_ref"] = ref.to_dict()
        elif isinstance(spec.get("compose_spec"), dict):
            import copy
            cspec = copy.deepcopy(spec["compose_spec"])
            mode = str(cspec.get("mode") or "").lower()
            from services import dataset_composer as dc
            from services.polars_engine import ensure_dataset

            cloud_map = dict(cspec.get("cloud_sources") or {})

            def _ensure_compose_source_local(src_dict: dict) -> Optional[str]:
                """Return local file path, silently re-downloading from cloud if cached file is missing."""
                p = _safe_is_local_file(src_dict.get("path"))
                if p is not None:
                    return str(p)
                sname = str(src_dict.get("name") or "")
                raw_ref = src_dict.get("cloud_ref") or cloud_map.get(sname)
                if isinstance(raw_ref, dict) and raw_ref.get("file_id"):
                    try:
                        from services.cloud_connectors import CloudFileRef, get_provider
                        ref = CloudFileRef.from_dict(raw_ref)
                        p2 = _safe_is_local_file(ref.local_cache_path)
                        if p2 is None:
                            provider = get_provider(ref.provider)
                            dl = provider.download_to_cache(ref, interactive=False)
                            p2 = _safe_is_local_file(dl)
                        if p2 is not None:
                            ref.local_cache_path = str(p2)
                            ref_dict = ref.to_dict()
                            src_dict["path"] = str(p2)
                            src_dict["cloud_ref"] = ref_dict
                            if sname:
                                cloud_map[sname] = ref_dict
                            return str(p2)
                    except Exception as c_exc:
                        warnings.append(f"Cloud restore failed for {sname or raw_ref.get('name')}: {c_exc}")
                return None

            if mode == "union":
                raw_sources = list(cspec.get("sources") or [])
                missing = []
                for s in raw_sources:
                    if not isinstance(s, dict) or _ensure_compose_source_local(s) is None:
                        missing.append(str((s or {}).get("path") or (s or {}).get("name") or ""))
                if not raw_sources or missing:
                    return {
                        "ok": False,
                        "reason": "file_missing",
                        "is_database": False,
                        "expected_path": missing[0] if missing else "",
                        "missing_paths": missing,
                        "warnings": warnings,
                    }
                if cloud_map:
                    cspec["cloud_sources"] = cloud_map
                updated_spec["compose_spec"] = cspec
                compose_sources = [dc.coerce_source(s) for s in raw_sources]
                res = dc.compose_union(
                    compose_sources,
                    source_column=cspec.get("source_column"),
                )
                loaded_df = res.df
                polars_ds = ensure_dataset(loaded_df, source=str(cspec.get("label") or "union"))
            elif mode == "join":
                fact_raw = cspec.get("fact_source") or {}
                jcs_raw = list(cspec.get("join_configs") or [])
                missing = []
                if not isinstance(fact_raw, dict) or _ensure_compose_source_local(fact_raw) is None:
                    missing.append(str(fact_raw.get("path") or fact_raw.get("name") or ""))
                for jc in jcs_raw:
                    dim_s = jc.get("dim_source") if isinstance(jc, dict) else None
                    if not isinstance(dim_s, dict) or _ensure_compose_source_local(dim_s) is None:
                        missing.append(str((dim_s or {}).get("path") or (dim_s or {}).get("name") or ""))
                if not fact_raw.get("path") or missing:
                    return {
                        "ok": False,
                        "reason": "file_missing",
                        "is_database": False,
                        "expected_path": missing[0] if missing else "",
                        "missing_paths": missing,
                        "warnings": warnings,
                    }
                if cloud_map:
                    cspec["cloud_sources"] = cloud_map
                updated_spec["compose_spec"] = cspec
                fact_src = dc.coerce_source(fact_raw)
                join_cfgs = []
                for jc in jcs_raw:
                    join_cfgs.append({
                        **jc,
                        "dim_source": dc.coerce_source(jc["dim_source"]),
                    })
                res = dc.compose_join(fact_src, join_cfgs)
                loaded_df = res.df
                polars_ds = ensure_dataset(loaded_df, source=str(cspec.get("label") or "join"))
            elif mode == "model":
                from services.relationship_model import Relationship, RelationshipModel

                raw_sources = list(cspec.get("sources") or [])
                missing = []
                for s in raw_sources:
                    if not isinstance(s, dict) or _ensure_compose_source_local(s) is None:
                        missing.append(str((s or {}).get("path") or (s or {}).get("name") or ""))
                if not raw_sources or missing:
                    return {
                        "ok": False,
                        "reason": "file_missing",
                        "is_database": False,
                        "expected_path": missing[0] if missing else "",
                        "missing_paths": missing,
                        "warnings": warnings,
                    }
                if cloud_map:
                    cspec["cloud_sources"] = cloud_map
                updated_spec["compose_spec"] = cspec

                existing_model_json = (session_meta or {}).get("model_json") if isinstance(session_meta, dict) else None
                model = RelationshipModel.from_json(existing_model_json) if existing_model_json else None
                from_existing = model is not None
                if model is None:
                    model = RelationshipModel(semantic_catalog=spec.get("_semantic_catalog"))

                roles_map = dict(cspec.get("roles") or {})
                pos_map = dict(cspec.get("positions") or {})
                first_loaded_name = ""
                for s in raw_sources:
                    csrc = dc.coerce_source(s)
                    tname = str(s.get("name") or csrc.name)
                    tdf = dc.load_source_lazy(csrc).collect()
                    if not first_loaded_name:
                        first_loaded_name = tname
                    if tname in model.tables:
                        model.set_frame(tname, tdf)
                        tbl = model.tables[tname]
                        tbl.source_path = str(s.get("path") or tbl.source_path or "")
                        if s.get("sheet_name") not in (None, ""):
                            tbl.sheet_name = s.get("sheet_name")
                        if s.get("separator"):
                            tbl.separator = str(s.get("separator"))
                        if isinstance(s.get("cloud_ref"), dict) and s["cloud_ref"].get("file_id"):
                            tbl.cloud_ref = dict(s["cloud_ref"])
                    else:
                        role = str(roles_map.get(tname) or "fact")
                        raw_pos = pos_map.get(tname)
                        pos = (
                            (float(raw_pos[0]), float(raw_pos[1]))
                            if isinstance(raw_pos, (list, tuple)) and len(raw_pos) >= 2
                            else (0.0, 0.0)
                        )
                        model.add_table(
                            tname,
                            tdf,
                            role=role,
                            source_path=str(s.get("path") or ""),
                            sheet_name=s.get("sheet_name"),
                            separator=s.get("separator"),
                            cloud_ref=s.get("cloud_ref") if isinstance(s.get("cloud_ref"), dict) else None,
                            position=pos,
                        )

                if not from_existing:
                    for raw_rel in (cspec.get("relationships") or []):
                        if isinstance(raw_rel, dict):
                            model.add_relationship(Relationship.from_dict(raw_rel))
                    def_tbl = str(cspec.get("default_table") or "")
                    if def_tbl and def_tbl in model.tables:
                        model.default_table = def_tbl
                elif cspec.get("default_table") and str(cspec["default_table"]) in model.tables and not model.default_table:
                    model.default_table = str(cspec["default_table"])

                if isinstance(spec.get("_semantic_catalog"), dict) and spec["_semantic_catalog"]:
                    try:
                        from services.semantic_model import SemanticCatalog
                        cat = getattr(model, "semantic_catalog", None)
                        if cat is None or not (cat.list_metrics() if hasattr(cat, "list_metrics") else getattr(cat, "metrics", None)):
                            model.semantic_catalog = SemanticCatalog.from_dict(spec["_semantic_catalog"])
                    except Exception:
                        pass

                try:
                    from services.derived_table_service import recompute_derived_tables
                    recompute_derived_tables(model)
                except Exception as d_exc:
                    warnings.append(f"Derived table recompute warning: {d_exc}")

                if save_bundle:
                    model.persist_all_tables()

                data_model = model
                loaded_df = model.default_frame()
                if loaded_df is None and first_loaded_name:
                    loaded_df = model.get_frame(first_loaded_name)
                if loaded_df is not None:
                    polars_ds = ensure_dataset(
                        loaded_df,
                        source=str(cspec.get("label") or model.default_table or "model"),
                    )
            else:
                return {
                    "ok": False,
                    "reason": "unsupported_compose",
                    "is_database": False,
                    "expected_path": "",
                    "warnings": [],
                }
        else:
            raw_path = spec.get("source_path") or spec.get("file_path") or ""
            p = _safe_is_local_file(raw_path)
            if p is None:
                return {
                    "ok": False,
                    "reason": "file_missing" if raw_path else "no_source_path",
                    "is_database": False,
                    "expected_path": str(raw_path),
                    "warnings": [],
                }
            loaded_df, polars_ds, new_spec = load_replacement_file(
                p, sheet_name=spec.get("sheet_name")
            )
            updated_spec = dict(spec)
            updated_spec.update(new_spec)
    except Exception as exc:
        log.warning("auto_load_session_dataset load failed: %s", exc)
        return {
            "ok": False,
            "reason": "load_error",
            "error": str(exc),
            "is_database": False,
            "expected_path": str(override_path or spec.get("source_path") or ""),
            "warnings": [],
        }

    base_df = loaded_df
    final_df = loaded_df

    # Replay saved transformation pipeline on the freshly loaded raw frame.
    steps_raw = _safe_json_loads(pipeline_json, [])
    if isinstance(steps_raw, list) and steps_raw:
        try:
            from services.pipeline_service import TransformationPipeline
            from services.polars_engine import ensure_dataset

            pipe = TransformationPipeline()
            pipe.reset(base_df)
            pipe.load_json(pipeline_json)
            if data_model is not None and getattr(data_model, "tables", None):
                for _tn, _tm in list(data_model.tables.items()):
                    if getattr(_tm, "is_derived", False):
                        continue
                    _tf = data_model.get_frame(_tn)
                    if _tf is not None:
                        pipe.base_dfs[_tn] = _tf
                for _tn, _tm in list(data_model.tables.items()):
                    if getattr(_tm, "is_derived", False):
                        continue
                    _tbase = pipe.base_dfs.get(_tn)
                    if _tbase is None:
                        continue
                    _trep, _terr = pipe.replay(
                        _tbase,
                        data_model=data_model,
                        active_table=_tn,
                        target_table=_tn,
                    )
                    if _terr:
                        warnings.append(f"Pipeline replay warning ({_tn}): {_terr}")
                    if _trep is not None:
                        data_model.set_frame(_tn, _trep)
                        if _tn == data_model.default_table:
                            final_df = _trep
                try:
                    from services.derived_table_service import recompute_derived_tables
                    recompute_derived_tables(data_model)
                except Exception:
                    pass
                if save_bundle:
                    data_model.persist_all_tables()
                polars_ds = ensure_dataset(
                    final_df,
                    source=str(updated_spec.get("source_path") or updated_spec.get("file_name") or "session"),
                )
            else:
                replayed, err = pipe.replay(base_df)
                if err:
                    warnings.append(f"Pipeline replay warning: {err}")
                if replayed is not None:
                    final_df = replayed
                    polars_ds = ensure_dataset(
                        final_df,
                        source=str(updated_spec.get("source_path") or updated_spec.get("file_name") or "session"),
                    )
        except Exception as exc:
            log.warning("auto_load_session_dataset pipeline replay failed: %s", exc)
            warnings.append(f"Saved transformations could not be fully replayed: {exc}")

    # Schema drift check against session charts, KPIs, and slicers.
    missing_columns: List[str] = []
    if session_meta is not None or session_charts is not None:
        try:
            reqs = extract_session_requirements(session_meta or {}, session_charts or [])
            needed = list(reqs.get("post_pipeline_required_columns") or [])
            present = set(getattr(final_df, "columns", []) or [])
            if data_model is not None and getattr(data_model, "tables", None):
                for _tn, _tm in data_model.tables.items():
                    for _c in (getattr(_tm, "columns", None) or []):
                        present.add(str(_c))
                        present.add(f"{_tn}.{_c}")
            missing_columns = [c for c in needed if c not in present]
            if missing_columns:
                preview = ", ".join(missing_columns[:5])
                suffix = f" (+{len(missing_columns) - 5} more)" if len(missing_columns) > 5 else ""
                warnings.append(
                    f"Source file schema changed — missing column(s): {preview}{suffix}."
                )
        except Exception:
            log.debug("auto_load_session_dataset schema check failed", exc_info=True)

    dataset_hash, dataset_uri = "", ""
    if save_bundle and final_df is not None:
        try:
            from services.session_bundle import save_dataset
            dataset_hash, dataset_uri = save_dataset(final_df)
        except Exception:
            log.debug("auto_load_session_dataset bundle save failed", exc_info=True)

    result: Dict[str, Any] = {
        "ok": True,
        "df": final_df,
        "base_df": base_df,
        "polars_dataset": polars_ds,
        "source_spec": redact_source_spec(updated_spec, df=final_df),
        "dataset_hash": dataset_hash,
        "dataset_uri": dataset_uri,
        "missing_columns": missing_columns,
        "warnings": warnings,
    }
    if data_model is not None:
        result["data_model"] = data_model
    return result


def load_replacement_database(spec: dict) -> Tuple[Any, Any, dict]:
    """Load a replacement SQL table or query via ``services.data_source.make_source``."""
    from services import data_source as ds

    raw = dict(spec or {})
    kwargs: Dict[str, Any] = {}
    if raw.get("engine"):
        kwargs["engine"] = str(raw["engine"])
    if raw.get("limit"):
        kwargs["limit"] = int(raw["limit"])
    if raw.get("table"):
        kwargs["table"] = str(raw["table"]).strip()
    elif raw.get("query"):
        kwargs["query"] = str(raw["query"]).strip()

    kind = str(raw.get("kind") or "sql").strip().lower()
    uri = str(raw.get("uri") or "")
    source = ds.make_source(kind, uri=uri, **kwargs)
    polars_data = source.to_dataset()
    df_user = _drop_row_id(polars_data.frame.collect(),
                           getattr(polars_data, "row_id", None))

    described = source.describe()
    table_name = str(raw.get("table") or "").strip()
    label = str(raw.get("label") or "").strip()
    if not label:
        label = table_name or described.get("label") or kind

    source_spec = redact_source_spec({
        "kind": kind,
        "format": kind,
        "uri": uri,
        "table": table_name,
        "query": str(raw.get("query") or described.get("query") or ""),
        "engine": str(raw.get("engine") or ""),
        "limit": raw.get("limit"),
        "label": label,
        "file_name": label,
        "fingerprint": described.get("fingerprint", ""),
    }, df=df_user)
    return df_user, polars_data, source_spec


# ---------------------------------------------------------------------------
# Requirement extraction (pipeline, charts, KPIs, slicers)
# ---------------------------------------------------------------------------

def _safe_json_loads(raw: Any, default: Any) -> Any:
    """Perform safe json loads."""
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return copy.deepcopy(default)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, type(default)):
            return parsed
    except Exception:
        pass
    return copy.deepcopy(default)


def build_chart_recipe(uid: str, fig: Any, chart_type: str, meta: Optional[dict]) -> dict:
    """Assemble a complete ``run_chart_recipe``-compatible recipe dict."""
    recipe: Dict[str, Any] = {}
    if isinstance(meta, dict):
        recipe.update(meta)
    if isinstance(fig, dict):
        fig_recipe = fig.get("recipe")
        if isinstance(fig_recipe, dict):
            if not recipe.get("config") and fig_recipe.get("config"):
                recipe["config"] = copy.deepcopy(fig_recipe["config"])
            if not recipe.get("chart_model_recipe"):
                recipe["chart_model_recipe"] = copy.deepcopy(fig_recipe)
            if not recipe.get("layout") and fig_recipe.get("layout"):
                recipe["layout"] = copy.deepcopy(fig_recipe["layout"])
            if not recipe.get("typography") and fig_recipe.get("typography"):
                recipe["typography"] = copy.deepcopy(fig_recipe["typography"])
        source = fig.get("source")
        if isinstance(source, dict) and source.get("engine") and not recipe.get("engine"):
            recipe["engine"] = source["engine"]
    recipe["uid"] = str(uid or recipe.get("uid") or "")
    recipe["chart_type"] = str(
        chart_type
        or recipe.get("chart_type")
        or (fig.get("chart_type") if isinstance(fig, dict) else "")
        or ""
    )
    return recipe


def _pipeline_column_effects(pipeline_steps: List[dict]) -> Tuple[set, set, set]:
    """Return ``(input_cols, created_cols, removed_cols)`` across enabled pipeline steps."""
    inputs: set[str] = set()
    created: set[str] = set()
    removed: set[str] = set()

    for raw in pipeline_steps:
        if not isinstance(raw, dict) or not raw.get("enabled", True):
            continue
        st = str(raw.get("step_type") or "")
        p = raw.get("params") or {}

        if st == "rename_column":
            old_n = str(p.get("old_name") or "").strip()
            new_n = str(p.get("new_name") or "").strip()
            if old_n and old_n not in created:
                inputs.add(old_n)
            if new_n:
                created.add(new_n)
            if old_n:
                removed.add(old_n)
        elif st == "remove_columns":
            for c in p.get("cols") or []:
                cs = str(c).strip()
                if cs:
                    removed.add(cs)
        elif st == "dtype_convert":
            col = str(p.get("col") or "").strip()
            out_col = str(p.get("output_col") or "").strip()
            if col and col not in created:
                inputs.add(col)
            if out_col:
                created.add(out_col)
        elif st in ("text_clean", "find_replace", "numeric_clean",
                    "standardize_missing", "validate_replace_nan"):
            col = str(p.get("col") or "").strip()
            if col and col not in created:
                inputs.add(col)
        elif st == "validate_flag":
            col = str(p.get("col") or "").strip()
            flag_col = str(p.get("flag_col") or "").strip()
            if col and col not in created:
                inputs.add(col)
            if flag_col:
                created.add(flag_col)
        elif st == "split_column":
            col = str(p.get("col") or "").strip()
            if col and col not in created:
                inputs.add(col)
            for out_c in p.get("output_cols") or []:
                if str(out_c).strip():
                    created.add(str(out_c).strip())
        elif st in ("deduplicate", "drop_missing"):
            for c in p.get("subset") or []:
                cs = str(c).strip()
                if cs and cs not in created:
                    inputs.add(cs)
        elif st == "transformation_spec":
            out_cfg = p.get("output") or {}
            out_name = str(out_cfg.get("name") or "").strip()
            if out_name:
                created.add(out_name)
            # Collect referenced input columns from spec parameters if present
            params = p.get("params") or {}
            for key in ("col", "column", "left", "right", "date_col",
                        "target_col", "source_col"):
                val = params.get(key)
                if isinstance(val, str) and val.strip() and val.strip() not in created:
                    inputs.add(val.strip())
            for list_key in ("cols", "columns", "parts"):
                vals = params.get(list_key)
                if isinstance(vals, list):
                    for item in vals:
                        if isinstance(item, str) and item.strip() and item.strip() not in created:
                            inputs.add(item.strip())
                        elif isinstance(item, dict):
                            cname = str(item.get("column") or item.get("col") or "").strip()
                            if cname and cname not in created:
                                inputs.add(cname)

    return inputs, created, removed


def _extract_kpi_columns(kpis: list) -> set[str]:
    """Extract kpi columns."""
    cols: set[str] = set()
    for k in list(kpis or []):
        if not isinstance(k, dict):
            continue
        recipe = k.get("_recipe") if isinstance(k.get("_recipe"), dict) else {}
        for field in ("col", "group_col", "metric_col", "filter_col", "trend_date_col"):
            val = recipe.get(field) or k.get(field)
            if isinstance(val, str) and val.strip() and val.strip() != "None":
                cols.add(val.strip())
    return cols


def _extract_slicer_columns(slicers: list) -> set[str]:
    """Extract slicer columns."""
    cols: set[str] = set()
    for s in list(slicers or []):
        if not isinstance(s, dict):
            continue
        col = str(s.get("column") or "").strip()
        if col and col != "None":
            cols.add(col)
    return cols


def _extract_chart_columns(session_charts: list) -> set[str]:
    """Extract chart columns."""
    from services.chart_service import recipe_columns

    cols: set[str] = set()
    for item in list(session_charts or []):
        if not isinstance(item, (tuple, list)) or len(item) < 3:
            continue
        uid, _title, fig = item[0], item[1], item[2]
        ctype = item[4] if len(item) > 4 else ""
        meta = item[5] if len(item) > 5 else {}
        recipe = build_chart_recipe(uid, fig, ctype, meta)
        cols.update(recipe_columns(recipe))

        # Special polars-native chart recipes whose columns live in chart_model_recipe
        model_recipe = dict(recipe.get("chart_model_recipe") or {})
        mcfg = dict(model_recipe.get("config") or {})
        cfg = dict(recipe.get("config") or {})
        for candidate in (mcfg, cfg):
            for k in ("column", "lat", "lon", "location", "value", "size", "color",
                      "hover_dim_1", "hover_dim_2", "hover_val_1", "hover_val_2"):
                v = candidate.get(k)
                if isinstance(v, str) and v.strip() and v.strip() != "None":
                    cols.add(v.strip())
    return cols


def extract_session_requirements(
    session_meta: dict,
    session_charts: list,
    *,
    old_df: Any = None,
) -> dict:
    """Inspect a saved session and return all column, pipeline, KPI, slicer, and DB requirements."""
    meta = dict(session_meta or {})
    pipeline_steps = _safe_json_loads(meta.get("pipeline_json"), [])
    kpis_top = _safe_json_loads(meta.get("kpis_json"), [])
    slicers_top = _safe_json_loads(meta.get("slicers_json"), [])
    pages = _safe_json_loads(meta.get("pages_json"), {})
    old_source_spec = _safe_json_loads(meta.get("source_spec_json"), {})

    all_kpis = list(kpis_top)
    page_kpis = pages.get("page_kpis") if isinstance(pages, dict) else {}
    if isinstance(page_kpis, dict):
        for plist in page_kpis.values():
            if isinstance(plist, list):
                all_kpis.extend(plist)

    all_slicers = list(slicers_top)
    page_slicers = pages.get("page_slicers") if isinstance(pages, dict) else {}
    if isinstance(page_slicers, dict):
        for slist in page_slicers.values():
            if isinstance(slist, list):
                all_slicers.extend(slist)

    pipe_inputs, pipe_created, pipe_removed = _pipeline_column_effects(pipeline_steps)
    chart_cols = _extract_chart_columns(session_charts)
    kpi_cols = _extract_kpi_columns(all_kpis)
    slicer_cols = _extract_slicer_columns(all_slicers)

    post_pipeline_required = chart_cols | kpi_cols | slicer_cols
    raw_required = (post_pipeline_required | pipe_inputs) - pipe_created

    expected_dtypes: Dict[str, str] = {}
    if isinstance(old_source_spec.get("columns"), dict):
        expected_dtypes.update({
            str(k): str(v) for k, v in old_source_spec["columns"].items()
            if not is_internal_column(k)
        })
    if old_df is not None:
        prof = extract_schema_profile(old_df)
        expected_dtypes.update(prof["columns"])

    enabled_steps = [
        s for s in pipeline_steps
        if isinstance(s, dict) and s.get("enabled", True)
    ]

    return {
        "pipeline_steps": pipeline_steps,
        "enabled_pipeline_steps": enabled_steps,
        "pipeline_input_columns": sorted(pipe_inputs),
        "pipeline_created_columns": sorted(pipe_created),
        "pipeline_removed_columns": sorted(pipe_removed),
        "chart_columns": sorted(chart_cols),
        "kpi_columns": sorted(kpi_cols),
        "slicer_columns": sorted(slicer_cols),
        "raw_required_columns": sorted(raw_required),
        "post_pipeline_required_columns": sorted(post_pipeline_required),
        "expected_dtypes": expected_dtypes,
        "old_source_spec": old_source_spec,
        "charts_count": len(session_charts or []),
        "kpis_count": len(all_kpis),
        "slicers_count": len(all_slicers),
    }


# ---------------------------------------------------------------------------
# Validation across all 4 file scenarios + Database validation
# ---------------------------------------------------------------------------

def _classify_scenario(
    *,
    old_rows: int,
    old_cols: int,
    new_rows: int,
    new_cols: int,
    old_format: str,
    new_format: str,
    is_db: bool,
) -> str:
    """Perform classify scenario."""
    same_dims = (old_rows == new_rows and old_cols == new_cols)
    same_fmt = (old_format == new_format and old_format != "unknown")
    if is_db:
        if same_dims:
            return "Database refresh (same dimensions)"
        return "Database refresh (updated dimensions)"
    if same_dims and same_fmt:
        return f"Same dimensions, same format ({new_format.upper()})"
    if same_dims and not same_fmt:
        return f"Same dimensions, different format ({old_format.upper()} → {new_format.upper()})"
    if not same_dims and same_fmt:
        return f"Different dimensions, same format ({new_format.upper()})"
    return f"Different dimensions, different format ({old_format.upper()} → {new_format.upper()})"


def validate_replacement_dataset(
    new_df: Any,
    requirements: dict,
    *,
    old_meta: Optional[dict] = None,
    new_source_spec: Optional[dict] = None,
    old_df: Any = None,
    replay_pipeline: bool = True,
) -> dict:
    """Validate a candidate replacement dataset against a saved session's requirements.

    Returns a structured report dict with ``ok`` (bool), ``blocking_errors``,
    ``warnings``, ``info``, dimension deltas, format/scenario classification,
    database table validation, pipeline dry-run errors, and column diffs.
    """
    meta = dict(old_meta or {})
    new_spec = dict(new_source_spec or {})
    old_spec = dict(requirements.get("old_source_spec") or {})

    blocking_errors: List[str] = []
    warnings: List[str] = []
    info: List[str] = []
    pipeline_errors: List[Dict[str, str]] = []

    if new_df is None or getattr(new_df, "width", 0) == 0:
        blocking_errors.append("Replacement dataset has no columns.")
        return {
            "ok": False,
            "blocking_errors": blocking_errors,
            "warnings": warnings,
            "info": info,
            "scenario": "Invalid dataset",
            "old_rows": int(meta.get("rows_count") or 0),
            "old_cols": int(meta.get("cols_count") or 0),
            "new_rows": 0,
            "new_cols": 0,
            "old_format": infer_format_from_name(meta.get("file_name", ""), old_spec),
            "new_format": infer_format_from_name(new_spec.get("file_name", ""), new_spec),
            "missing_columns": list(requirements.get("post_pipeline_required_columns") or []),
            "dtype_mismatches": [],
            "added_columns": [],
            "dropped_columns": [],
            "pipeline_steps_count": len(requirements.get("enabled_pipeline_steps") or []),
            "pipeline_errors": pipeline_errors,
            "db_validation": {"is_db": False, "old_table": "", "new_table": "", "table_match": None},
            "charts_count": int(requirements.get("charts_count") or 0),
            "kpis_count": int(requirements.get("kpis_count") or 0),
            "slicers_count": int(requirements.get("slicers_count") or 0),
        }

    new_profile = extract_schema_profile(new_df)
    if new_profile["rows"] == 0:
        blocking_errors.append("Replacement dataset contains 0 rows.")

    old_rows = int(meta.get("rows_count") or (getattr(old_df, "height", 0) if old_df is not None else 0))
    old_cols = int(meta.get("cols_count") or (getattr(old_df, "width", 0) if old_df is not None else 0))
    old_format = infer_format_from_name(meta.get("file_name", ""), old_spec)
    new_format = infer_format_from_name(new_spec.get("file_name", "") or new_spec.get("label", ""), new_spec)

    # -- Database validation --
    old_is_db = is_database_source(old_spec)
    new_is_db = is_database_source(new_spec)
    old_table = str(old_spec.get("table") or "").strip()
    new_table = str(new_spec.get("table") or "").strip()
    table_match: Optional[bool] = None
    if old_is_db or new_is_db:
        if old_table and new_table:
            table_match = (old_table.lower() == new_table.lower())
            if table_match:
                info.append(f"Database table verified: '{new_table}'.")
            else:
                warnings.append(
                    f"Database table changed from '{old_table}' to '{new_table}'. "
                    "Column compatibility will be verified before updating."
                )
        elif new_table:
            info.append(f"Database table selected: '{new_table}'.")
        elif new_spec.get("query"):
            info.append("Custom SQL query selected for refresh.")

    db_validation = {
        "is_db": bool(old_is_db or new_is_db),
        "old_table": old_table,
        "new_table": new_table,
        "table_match": table_match,
    }

    # -- Optional pipeline dry-run replay --
    pipeline_errors: List[Dict[str, str]] = []
    enabled_steps = list(requirements.get("enabled_pipeline_steps") or [])
    effective_df = new_df
    if replay_pipeline and enabled_steps:
        try:
            from services.pipeline_service import TransformationPipeline
            pipe = TransformationPipeline()
            pipe.load_json(json.dumps(requirements.get("pipeline_steps") or []), replace=True)
            effective_df, pipeline_errors = pipe.replay(new_df)
            if pipeline_errors:
                for err in pipeline_errors:
                    warnings.append(
                        f"Applied Step '{err.get('label', 'Step')}' reported an issue: "
                        f"{err.get('error', 'unknown error')}"
                    )
        except Exception as exc:
            pipeline_errors.append({"step_id": "", "label": "Pipeline", "error": str(exc)})
            warnings.append(f"Could not dry-run saved Applied Steps: {exc}")

    effective_profile = extract_schema_profile(effective_df)
    effective_cols = set(effective_profile["columns"].keys())

    # -- Column presence validation --
    required_cols = list(requirements.get("post_pipeline_required_columns") or [])
    missing_columns = [c for c in required_cols if c not in effective_cols]
    if missing_columns:
        blocking_errors.append(
            "Missing required column(s) used by charts, KPIs, or slicers: "
            + ", ".join(missing_columns)
        )

    # -- Column dtype compatibility validation --
    expected_dtypes = dict(requirements.get("expected_dtypes") or {})
    dtype_mismatches: List[Dict[str, str]] = []
    for col in required_cols:
        if col not in effective_cols:
            continue
        exp_fam = expected_dtypes.get(col)
        got_fam = effective_profile["columns"].get(col)
        if exp_fam and got_fam and exp_fam != "other" and got_fam != "other" and exp_fam != got_fam:
            dtype_mismatches.append({
                "column": col,
                "expected": exp_fam,
                "actual": got_fam,
            })
            # Numeric -> non-numeric is a strong warning; charts/KPIs may fail or coerce
            warnings.append(
                f"Column '{col}' type changed ({exp_fam} → {got_fam}); "
                "affected charts or KPIs may coerce or degrade."
            )

    # -- Non-blocking schema diff (added / dropped columns) --
    old_col_set = set(expected_dtypes.keys())
    if not old_col_set and old_df is not None:
        old_col_set = set(
            str(c) for c in getattr(old_df, "columns", [])
            if not is_internal_column(c)
        )
    added_columns = sorted(effective_cols - old_col_set) if old_col_set else []
    dropped_columns = sorted(old_col_set - effective_cols) if old_col_set else []
    if added_columns:
        info.append(f"{len(added_columns)} new column(s) added: {', '.join(added_columns[:5])}"
                    + ("…" if len(added_columns) > 5 else ""))
    if dropped_columns:
        non_req_dropped = [c for c in dropped_columns if c not in missing_columns]
        if non_req_dropped:
            info.append(
                f"{len(non_req_dropped)} unused column(s) removed: "
                + ", ".join(non_req_dropped[:5])
                + ("…" if len(non_req_dropped) > 5 else "")
            )

    scenario = _classify_scenario(
        old_rows=old_rows,
        old_cols=old_cols,
        new_rows=effective_profile["rows"],
        new_cols=effective_profile["cols"],
        old_format=old_format,
        new_format=new_format,
        is_db=bool(old_is_db or new_is_db),
    )

    return {
        "ok": len(blocking_errors) == 0,
        "blocking_errors": blocking_errors,
        "warnings": warnings,
        "info": info,
        "scenario": scenario,
        "old_rows": old_rows,
        "old_cols": old_cols,
        "new_rows": effective_profile["rows"],
        "new_cols": effective_profile["cols"],
        "raw_new_rows": new_profile["rows"],
        "raw_new_cols": new_profile["cols"],
        "old_format": old_format,
        "new_format": new_format,
        "missing_columns": missing_columns,
        "dtype_mismatches": dtype_mismatches,
        "added_columns": added_columns,
        "dropped_columns": dropped_columns,
        "pipeline_steps_count": len(enabled_steps),
        "pipeline_errors": pipeline_errors,
        "db_validation": db_validation,
        "charts_count": int(requirements.get("charts_count") or 0),
        "kpis_count": int(requirements.get("kpis_count") or 0),
        "slicers_count": int(requirements.get("slicers_count") or 0),
    }


# ---------------------------------------------------------------------------
# Slicer refresh helper
# ---------------------------------------------------------------------------

def _refresh_slicers(slicers: list, df: Any) -> Tuple[list, List[str]]:
    """Keep slicers whose columns exist in *df* and prune stale selected values."""
    alive = set(str(c) for c in getattr(df, "columns", []))
    out = []
    warnings: List[str] = []

    for raw in list(slicers or []):
        if not isinstance(raw, dict):
            continue
        s = copy.deepcopy(raw)
        col = str(s.get("column") or "").strip()
        if not col or col not in alive:
            warnings.append(f"Removed slicer '{s.get('label') or col}' (column missing).")
            continue

        spec = s.get("spec")
        if isinstance(spec, dict):
            kind = str(s.get("kind") or spec.get("kind") or "").lower()
            if kind == "in" and isinstance(spec.get("values"), list) and spec["values"]:
                try:
                    present = set(
                        str(v) for v in df[col].drop_nulls().unique().to_list()
                    )
                    kept = [v for v in spec["values"] if str(v) in present]
                    if len(kept) != len(spec["values"]):
                        spec["values"] = kept
                        warnings.append(
                            f"Pruned stale selections on slicer '{s.get('label') or col}'."
                        )
                except Exception:
                    pass
        out.append(s)

    return out, warnings


# ---------------------------------------------------------------------------
# Full session dataset replacement & dashboard refresh
# ---------------------------------------------------------------------------

def parse_session_model_tables(meta: Optional[dict]) -> List[dict]:
    """Return metadata dicts for each table in a session's ``model_json`` (or ``[]``)."""
    if not isinstance(meta, dict):
        return []
    raw = meta.get("model_json")
    if not raw:
        return []
    data = _safe_json_loads(raw, {})
    if not isinstance(data, dict):
        return []
    tables = data.get("tables")
    if not isinstance(tables, dict) or not tables:
        return []
    default_tbl = str(data.get("default_table") or "")
    out: List[dict] = []
    for name, tinfo in tables.items():
        if not isinstance(tinfo, dict):
            continue
        out.append({
            "name": str(tinfo.get("name") or name),
            "role": str(tinfo.get("role") or "fact"),
            "rows": int(tinfo.get("rows") or 0),
            "cols": int(tinfo.get("cols") or 0),
            "columns": list(tinfo.get("columns") or []),
            "dtypes": dict(tinfo.get("dtypes") or {}),
            "dataset_uri": str(tinfo.get("dataset_uri") or ""),
            "is_default": (str(name) == default_tbl),
        })
    return out


def validate_model_table_replacement(
    new_df: Any,
    meta: dict,
    target_table: str,
    *,
    session_charts: Optional[List[tuple]] = None,
    new_source_spec: Optional[dict] = None,
) -> dict:
    """Validate replacing a single table *target_table* inside a Relationship Model session."""
    from services.relationship_model import RelationshipModel

    raw_model = meta.get("model_json") or "{}"
    model = RelationshipModel.from_json(raw_model)
    if target_table not in model.tables:
        raise ValueError(f"Table '{target_table}' was not found in this session's Relationship Model.")

    tbl_meta = model.tables[target_table]
    new_prof = extract_schema_profile(new_df)
    old_cols_map = {
        str(c): dtype_family(tbl_meta.dtypes.get(c, ""))
        for c in (tbl_meta.columns or [])
        if not is_internal_column(c)
    }
    new_cols_map = new_prof["columns"]

    old_rows = int(tbl_meta.rows or 0)
    old_cols = len(old_cols_map) or int(tbl_meta.cols or 0)
    new_rows = int(new_prof["rows"])
    new_cols = int(new_prof["cols"])

    blocking_errors: List[str] = []
    warnings: List[str] = []
    info: List[str] = []

    if new_rows == 0:
        blocking_errors.append(f"Replacement dataset for table '{target_table}' has 0 rows.")

    # 1. Verify all active relationship join keys touching target_table still exist
    for rel in model.relationships:
        if not rel.active:
            continue
        if rel.from_table == target_table and rel.from_col not in new_cols_map:
            blocking_errors.append(
                f"Missing relationship join key '{rel.from_col}' required by link "
                f"'{rel.from_table}.{rel.from_col} = {rel.to_table}.{rel.to_col}'."
            )
        if rel.to_table == target_table and rel.to_col not in new_cols_map:
            blocking_errors.append(
                f"Missing relationship join key '{rel.to_col}' required by link "
                f"'{rel.from_table}.{rel.from_col} = {rel.to_table}.{rel.to_col}'."
            )

    # 2. Check added/removed columns & dtype changes
    added = sorted(set(new_cols_map.keys()) - set(old_cols_map.keys()))
    removed = sorted(set(old_cols_map.keys()) - set(new_cols_map.keys()))
    if added:
        info.append(f"{len(added)} new column(s) in '{target_table}': {', '.join(added[:6])}")
    if removed:
        warnings.append(
            f"{len(removed)} column(s) removed from '{target_table}': {', '.join(removed[:6])}"
        )

    for col in sorted(set(old_cols_map.keys()) & set(new_cols_map.keys())):
        ofam = old_cols_map[col]
        nfam = new_cols_map[col]
        if ofam not in ("other", "") and nfam not in ("other", "") and ofam != nfam:
            warnings.append(
                f"Column '{target_table}.{col}' changed type ({ofam} → {nfam})."
            )

    same_dims = (old_rows == new_rows and old_cols == new_cols)
    new_fmt = infer_format_from_name(
        str((new_source_spec or {}).get("file_name") or ""),
        new_source_spec,
    ).upper()
    scenario = (
        f"Model table '{target_table}' — "
        + ("Same dimensions" if same_dims else "Different dimensions")
        + (f" ({new_fmt})" if new_fmt and new_fmt != "UNKNOWN" else "")
    )

    kpis_count = len(_safe_json_loads(meta.get("kpis_json"), []))
    slicers_count = len(_safe_json_loads(meta.get("slicers_json"), []))
    pages = _safe_json_loads(meta.get("pages_json"), {})
    if isinstance(pages, dict):
        for plist in (pages.get("page_kpis") or {}).values():
            if isinstance(plist, list):
                kpis_count += len(plist)
        for slist in (pages.get("page_slicers") or {}).values():
            if isinstance(slist, list):
                slicers_count += len(slist)

    return {
        "ok": len(blocking_errors) == 0,
        "scenario": scenario,
        "target_table": target_table,
        "old_rows": old_rows,
        "old_cols": old_cols,
        "new_rows": new_rows,
        "new_cols": new_cols,
        "charts_count": len(session_charts or []),
        "kpis_count": kpis_count,
        "slicers_count": slicers_count,
        "pipeline_steps_count": 0,
        "blocking_errors": blocking_errors,
        "warnings": warnings,
        "info": info,
        "db_validation": {"is_db": is_database_source(new_source_spec)},
    }


def _refresh_model_table_session(
    user_id: int,
    session_id: int,
    meta: dict,
    session_charts: List[tuple],
    new_df: Any,
    *,
    target_table: str,
    new_file_name: str,
    source_spec: Optional[dict] = None,
    replay_pipeline: bool = True,
    allow_partial: bool = False,
) -> dict:
    """Replace one table inside a multi-table Relationship Model session and refresh all artifacts."""
    from services.chart_service import charts_to_json, run_chart_recipe
    from services.database_service import invalidate_sessions_cache, update_session_db
    from services.relationship_model import RelationshipModel
    from services.session_bundle import save_dataset

    validation = validate_model_table_replacement(
        new_df,
        meta,
        target_table,
        session_charts=session_charts,
        new_source_spec=source_spec,
    )
    if not validation["ok"] and not allow_partial:
        raise ValueError("; ".join(validation["blocking_errors"]))

    model = RelationshipModel.from_json(meta.get("model_json") or "{}")
    old_tbl_rows = int(model.tables[target_table].rows or 0)
    old_tbl_cols = int(model.tables[target_table].cols or 0)

    # 1. Replay saved Applied Steps for target_table (if enabled)
    transformed_df = new_df
    pipeline_errors: List[Dict[str, str]] = []
    raw_pipe_json = meta.get("pipeline_json") or "[]"
    if replay_pipeline and raw_pipe_json and raw_pipe_json != "[]":
        try:
            from services.pipeline_service import TransformationPipeline
            pipe = TransformationPipeline()
            pipe.load_json(raw_pipe_json, replace=True)
            has_table_steps = any(
                s.enabled and (not s.table or s.table == target_table)
                for s in pipe.steps
            )
            if has_table_steps:
                transformed_df, pipeline_errors = pipe.replay(
                    new_df,
                    data_model=model,
                    active_table=target_table,
                    target_table=target_table,
                )
                if transformed_df is None:
                    transformed_df = new_df
        except Exception as exc:
            log.warning("refresh_model_table: pipeline replay failed: %s", exc)
            pipeline_errors.append({"step_id": "", "label": "Pipeline", "error": str(exc)})
            transformed_df = new_df

    # 1b. Persist transformed table snapshot and update the model in-place
    tbl_hash, tbl_uri = save_dataset(transformed_df)
    model.set_frame(target_table, transformed_df)
    tbl = model.tables[target_table]
    tbl.dataset_uri = tbl_uri
    tbl.dataset_hash = tbl_hash
    if isinstance(source_spec, dict):
        new_src_path = source_spec.get("source_path") or source_spec.get("file_path")
        if new_src_path:
            tbl.source_path = str(new_src_path)
        if source_spec.get("sheet_name") not in (None, ""):
            tbl.sheet_name = source_spec.get("sheet_name")
        elif new_src_path and Path(str(new_src_path)).suffix.lower() not in (".xlsx", ".xls", ".xlsm", ".xlsb"):
            tbl.sheet_name = None
        if source_spec.get("separator"):
            tbl.separator = str(source_spec.get("separator"))
        elif new_src_path and Path(str(new_src_path)).suffix.lower() == ".tsv":
            tbl.separator = "\t"
        raw_cref = source_spec.get("cloud_ref")
        if hasattr(raw_cref, "to_dict"):
            raw_cref = raw_cref.to_dict()
        if isinstance(raw_cref, dict) and raw_cref.get("file_id"):
            tbl.cloud_ref = dict(raw_cref)
    # 1c. Recompute any derived/calculated tables in topological dependency order
    try:
        from services.derived_table_service import recompute_derived_tables
        recomputed = recompute_derived_tables(model)
        if recomputed:
            log.info("refresh_model_table: recomputed derived tables: %s", recomputed)
    except Exception as exc:
        log.warning("refresh_model_table: derived table recompute failed: %s", exc)
    # Ensure all other tables (including recomputed derived tables) have persisted URIs
    model.persist_all_tables()

    # 2. Regenerate every chart against its own native base_table grain
    refreshed_charts: List[tuple] = []
    charts_refreshed = 0
    charts_failed: List[str] = []
    warnings: List[str] = list(validation.get("warnings") or [])
    frame_cache: Dict[Tuple[str, bool], Any] = {}

    for item in session_charts:
        uid, orig_title, orig_fig, desc, ctype, cmeta = item
        recipe = build_chart_recipe(uid, orig_fig, ctype, cmeta)
        base_tbl = str((cmeta or {}).get("base_table") or model.default_table)
        if base_tbl not in model.tables:
            base_tbl = model.default_table
        inc_dims = bool((cmeta or {}).get("include_lookup_dims", True))
        fkey = (base_tbl, inc_dims)
        if fkey not in frame_cache:
            frame_cache[fkey] = model.build_analysis_frame(
                base_tbl, include_lookup_dims=inc_dims
            )
        chart_df = frame_cache[fkey]

        rebuilt = None
        if recipe.get("chart_type") and (
            recipe.get("config") or recipe.get("engine") or recipe.get("chart_model_recipe")
        ):
            try:
                rebuilt = run_chart_recipe(recipe, chart_df, data_model=model, semantic_catalog=getattr(model, 'semantic_catalog', None))
            except Exception as exc:
                log.warning("refresh_model_table: chart %r rebuild failed: %s", uid, exc)
                rebuilt = None

        if rebuilt is not None:
            _new_uid, rebuilt_title, rebuilt_fig = rebuilt
            rebuilt_fig["uid"] = uid
            final_title = orig_title or rebuilt_title
            if isinstance(rebuilt_fig, dict) and final_title:
                rebuilt_fig["title"] = final_title
            if isinstance(cmeta, dict) and cmeta.get("display_options"):
                try:
                    from services.polars_chart_service import apply_chart_model_display_options
                    rebuilt_fig = apply_chart_model_display_options(
                        rebuilt_fig,
                        cmeta.get("layout") or {},
                        cmeta.get("typography") or {},
                    )
                except Exception:
                    pass
            refreshed_charts.append((uid, final_title, rebuilt_fig, desc, ctype, cmeta))
            charts_refreshed += 1
        else:
            charts_failed.append(orig_title or uid)
            warnings.append(
                f"Chart '{orig_title or uid}' could not be regenerated; kept previous figure."
            )
            refreshed_charts.append((uid, orig_title, orig_fig, desc, ctype, cmeta))

    charts_json = charts_to_json(refreshed_charts)

    # 3. Recompute top-level and per-page KPIs against their respective base tables
    top_kpis = _safe_json_loads(meta.get("kpis_json"), [])
    refreshed_top_kpis = model.recompute_kpis_for_model(top_kpis) if top_kpis else []
    kpis_refreshed = len(refreshed_top_kpis)

    # 4. Refresh top-level slicers against each slicer's own model table (avoiding pruning non-default table slicers)
    default_af = frame_cache.get((model.default_table, True)) or model.build_analysis_frame(model.default_table, include_lookup_dims=True)

    def _refresh_model_slicers(slist: List[dict]) -> Tuple[List[dict], List[str]]:
        out_s: List[dict] = []
        out_w: List[str] = []
        for s_item in (slist or []):
            if not isinstance(s_item, dict):
                continue
            s_tbl = str(s_item.get("table") or "").strip()
            s_col = str(s_item.get("column") or "").strip()
            s_df = default_af
            if s_tbl and s_tbl in model.tables:
                tf = model.get_frame(s_tbl)
                if tf is not None:
                    s_df = tf
            elif s_col and s_col not in getattr(default_af, "columns", []):
                found_t, _ = model.find_column_table(s_col)
                if found_t and found_t in model.tables:
                    tf = model.get_frame(found_t)
                    if tf is not None:
                        s_df = tf
            r_one, w_one = _refresh_slicers([s_item], s_df)
            out_s.extend(r_one)
            out_w.extend(w_one)
        return out_s, out_w

    top_slicers = _safe_json_loads(meta.get("slicers_json"), [])
    refreshed_top_slicers, slicer_warns = _refresh_model_slicers(top_slicers)
    warnings.extend(slicer_warns)
    slicers_refreshed = len(refreshed_top_slicers)

    # 5. Refresh per-page KPIs & slicers
    pages = _safe_json_loads(meta.get("pages_json"), {})
    if isinstance(pages, dict) and pages:
        if isinstance(pages.get("page_kpis"), dict):
            new_page_kpis = {}
            for pid, plist in pages["page_kpis"].items():
                if isinstance(plist, list):
                    recomp = model.recompute_kpis_for_model(plist)
                    new_page_kpis[pid] = recomp
                    kpis_refreshed += len(recomp)
                else:
                    new_page_kpis[pid] = plist
            pages["page_kpis"] = new_page_kpis
        if isinstance(pages.get("page_slicers"), dict):
            new_page_slicers = {}
            for pid, slist in pages["page_slicers"].items():
                if isinstance(slist, list):
                    ref_s, sw = _refresh_model_slicers(slist)
                    new_page_slicers[pid] = ref_s
                    warnings.extend(sw)
                    slicers_refreshed += len(ref_s)
                else:
                    new_page_slicers[pid] = slist
            pages["page_slicers"] = new_page_slicers
        pages_json = json.dumps(pages)
    else:
        pages_json = meta.get("pages_json") or "{}"

    # 6. Update primary session metadata if the default table was replaced
    is_default = (target_table == model.default_table)
    sess_dataset_uri = tbl_uri if is_default else (meta.get("dataset_uri") or "")
    sess_dataset_hash = tbl_hash if is_default else (meta.get("dataset_hash") or "")
    sess_file_name = new_file_name if is_default else (meta.get("file_name") or new_file_name)
    new_rows = int(getattr(transformed_df, "height", len(transformed_df)))
    new_cols = int(getattr(transformed_df, "width", len(getattr(transformed_df, "columns", []))))
    sess_rows = new_rows if is_default else int(meta.get("rows_count") or 0)
    sess_cols = new_cols if is_default else int(meta.get("cols_count") or 0)

    # Keep source_spec_json in sync with refreshed table provenance while preserving _semantic_catalog
    old_spec = _safe_json_loads(meta.get("source_spec_json"), {})
    merged_spec_dict = dict(old_spec) if isinstance(old_spec, dict) else {}
    if isinstance(merged_spec_dict.get("compose_spec"), dict):
        cspec = copy.deepcopy(merged_spec_dict["compose_spec"])
        for s in (cspec.get("sources") or []):
            if isinstance(s, dict) and str(s.get("name") or "") == target_table:
                if tbl.source_path:
                    s["path"] = tbl.source_path
                if tbl.sheet_name not in (None, ""):
                    s["sheet_name"] = tbl.sheet_name
                elif "sheet_name" in s and tbl.sheet_name is None:
                    s.pop("sheet_name", None)
                if tbl.separator and tbl.separator != ",":
                    s["separator"] = tbl.separator
                if isinstance(tbl.cloud_ref, dict) and tbl.cloud_ref.get("file_id"):
                    s["cloud_ref"] = dict(tbl.cloud_ref)
                    cspec.setdefault("cloud_sources", {})[target_table] = dict(tbl.cloud_ref)
        merged_spec_dict["compose_spec"] = cspec
    if is_default and isinstance(source_spec, dict):
        if source_spec.get("source_path"):
            merged_spec_dict["source_path"] = str(source_spec["source_path"])
        if source_spec.get("sheet_name") not in (None, ""):
            merged_spec_dict["sheet_name"] = source_spec["sheet_name"]
        raw_cref = source_spec.get("cloud_ref")
        if hasattr(raw_cref, "to_dict"):
            raw_cref = raw_cref.to_dict()
        if isinstance(raw_cref, dict) and raw_cref.get("file_id"):
            merged_spec_dict["cloud_ref"] = dict(raw_cref)
    updated_source_spec_json = json.dumps(
        redact_source_spec(merged_spec_dict, df=transformed_df if is_default else None)
    ) if merged_spec_dict else (meta.get("source_spec_json") or "{}")

    analysis_types = _safe_json_loads(meta.get("analysis_types"), [])
    if not isinstance(analysis_types, list):
        analysis_types = []

    updated_model_json = model.to_json()

    update_session_db(
        session_id=session_id,
        session_name=meta.get("session_name") or "Saved Session",
        charts_json=charts_json,
        analysis_types=analysis_types,
        user_id=user_id,
        dashboard_title=meta.get("dashboard_title") or "",
        kpis_json=json.dumps(refreshed_top_kpis),
        layout_mode=meta.get("layout_mode") or "portrait",
        grid_cols_n=int(meta.get("grid_cols_n") or 2),
        grid_order_json=meta.get("grid_order_json") or "[]",
        grid_fullwidth_json=meta.get("grid_fullwidth_json") or "{}",
        export_text_json=meta.get("export_text_json") or "{}",
        export_colours_json=meta.get("export_colours_json") or "{}",
        dataset_uri=sess_dataset_uri,
        dataset_hash=sess_dataset_hash,
        slicers_json=json.dumps(refreshed_top_slicers),
        pages_json=pages_json,
        pipeline_json=meta.get("pipeline_json") or "[]",
        file_name=sess_file_name,
        rows=sess_rows,
        cols=sess_cols,
        source_spec_json=updated_source_spec_json,
        model_json=updated_model_json,
    )
    invalidate_sessions_cache()

    return {
        "ok": True,
        "session_id": session_id,
        "session_name": meta.get("session_name") or "Saved Session",
        "target_table": target_table,
        "old_file_name": f"{target_table} (model table)",
        "new_file_name": new_file_name,
        "old_rows": old_tbl_rows,
        "old_cols": old_tbl_cols,
        "new_rows": new_rows,
        "new_cols": new_cols,
        "scenario": validation.get("scenario", ""),
        "charts_refreshed": charts_refreshed,
        "charts_total": len(session_charts),
        "charts_failed": charts_failed,
        "kpis_refreshed": kpis_refreshed,
        "slicers_refreshed": slicers_refreshed,
        "pipeline_errors": pipeline_errors,
        "dataset_uri": tbl_uri,
        "dataset_hash": tbl_hash,
        "model_json": updated_model_json,
        "warnings": warnings,
        "validation": validation,
    }


def refresh_session_with_dataset(
    user_id: int,
    session_id: int,
    new_df: Any,
    *,
    new_file_name: str,
    source_spec: Optional[dict] = None,
    replay_pipeline: bool = True,
    allow_partial: bool = False,
    target_table: Optional[str] = None,
) -> dict:
    """Replace a saved session's dataset and refresh every chart, KPI, and slicer in-place.

    Preserves session name, dashboard title, layout mode, grid/canvas geometry,
    multi-page structure, custom chart titles, notes, display options, and
    export styling.
    """
    from services.chart_service import charts_to_json, run_chart_recipe
    from services.database_service import (
        get_session_charts,
        get_session_meta,
        invalidate_sessions_cache,
        update_session_db,
    )
    from services.kpi_service import recompute_all
    from services.session_bundle import load_frame, save_dataset

    meta = get_session_meta(session_id, user_id)
    if not meta:
        raise ValueError(f"Saved session #{session_id} was not found.")

    session_charts = get_session_charts(session_id, user_id)

    if target_table and parse_session_model_tables(meta):
        return _refresh_model_table_session(
            user_id=user_id,
            session_id=session_id,
            meta=meta,
            session_charts=session_charts,
            new_df=new_df,
            target_table=target_table,
            new_file_name=new_file_name,
            source_spec=source_spec,
            replay_pipeline=replay_pipeline,
            allow_partial=allow_partial,
        )

    old_df = None
    try:
        if meta.get("dataset_uri"):
            old_df = load_frame(meta["dataset_uri"])
    except Exception:
        old_df = None

    requirements = extract_session_requirements(meta, session_charts, old_df=old_df)
    validation = validate_replacement_dataset(
        new_df,
        requirements,
        old_meta=meta,
        new_source_spec=source_spec,
        old_df=old_df,
        replay_pipeline=replay_pipeline,
    )
    if not validation["ok"] and not allow_partial:
        raise ValueError("; ".join(validation["blocking_errors"]))

    # 1. Replay saved Applied Steps (if enabled)
    transformed_df = new_df
    pipeline_errors: List[Dict[str, str]] = []
    if replay_pipeline and requirements.get("enabled_pipeline_steps"):
        from services.pipeline_service import TransformationPipeline
        pipe = TransformationPipeline()
        pipe.load_json(meta.get("pipeline_json") or "[]", replace=True)
        transformed_df, pipeline_errors = pipe.replay(new_df)

    # 2. Regenerate every chart while preserving uid, custom title, notes, meta, display options
    refreshed_charts: List[tuple] = []
    charts_refreshed = 0
    charts_failed: List[str] = []
    warnings: List[str] = list(validation.get("warnings") or [])

    _single_sem_cat = None
    _raw_meta_spec = _safe_json_loads(meta.get("source_spec_json"), {})
    if isinstance(_raw_meta_spec, dict) and isinstance(_raw_meta_spec.get("_semantic_catalog"), dict):
        try:
            from services.semantic_model import SemanticCatalog
            _single_sem_cat = SemanticCatalog.from_dict(_raw_meta_spec["_semantic_catalog"])
        except Exception:
            _single_sem_cat = None

    for item in session_charts:
        uid, orig_title, orig_fig, desc, ctype, cmeta = item
        recipe = build_chart_recipe(uid, orig_fig, ctype, cmeta)
        rebuilt = None
        if recipe.get("chart_type") and (
            recipe.get("config") or recipe.get("engine") or recipe.get("chart_model_recipe")
        ):
            try:
                if _single_sem_cat is not None:
                    try:
                        rebuilt = run_chart_recipe(recipe, transformed_df, semantic_catalog=_single_sem_cat)
                    except TypeError:
                        rebuilt = run_chart_recipe(recipe, transformed_df)
                else:
                    rebuilt = run_chart_recipe(recipe, transformed_df)
            except Exception as exc:
                log.warning("refresh_session: chart %r rebuild failed: %s", uid, exc)
                rebuilt = None

        if rebuilt is not None:
            _new_uid, rebuilt_title, rebuilt_fig = rebuilt
            rebuilt_fig["uid"] = uid
            # Preserve user-edited chart title if present, otherwise use rebuilt title
            final_title = orig_title or rebuilt_title
            if isinstance(rebuilt_fig, dict) and final_title:
                rebuilt_fig["title"] = final_title
            # Re-apply any saved per-card display_options (colors, axis overrides, etc.)
            if isinstance(cmeta, dict) and cmeta.get("display_options"):
                try:
                    from services.polars_chart_service import apply_chart_model_display_options
                    rebuilt_fig = apply_chart_model_display_options(
                        rebuilt_fig,
                        cmeta.get("layout") or {},
                        cmeta.get("typography") or {},
                    )
                except Exception:
                    pass
            refreshed_charts.append((uid, final_title, rebuilt_fig, desc, ctype, cmeta))
            charts_refreshed += 1
        else:
            charts_failed.append(orig_title or uid)
            warnings.append(
                f"Chart '{orig_title or uid}' could not be regenerated against the new dataset; "
                "kept previous figure."
            )
            refreshed_charts.append((uid, orig_title, orig_fig, desc, ctype, cmeta))

    charts_json = charts_to_json(refreshed_charts)

    # 3. Recompute top-level KPIs and multi-page KPIs
    top_kpis = _safe_json_loads(meta.get("kpis_json"), [])
    refreshed_top_kpis = recompute_all(top_kpis, transformed_df) if top_kpis else []
    kpis_refreshed = len(refreshed_top_kpis)

    # 4. Refresh top-level slicers
    top_slicers = _safe_json_loads(meta.get("slicers_json"), [])
    refreshed_top_slicers, slicer_warns = _refresh_slicers(top_slicers, transformed_df)
    warnings.extend(slicer_warns)
    slicers_refreshed = len(refreshed_top_slicers)

    # 5. Refresh per-page KPIs and per-page slicers inside pages_json while preserving layout/geometry
    pages = _safe_json_loads(meta.get("pages_json"), {})
    if isinstance(pages, dict) and pages:
        if isinstance(pages.get("page_kpis"), dict):
            new_page_kpis = {}
            for pid, plist in pages["page_kpis"].items():
                if isinstance(plist, list):
                    recomp = recompute_all(plist, transformed_df)
                    new_page_kpis[pid] = recomp
                    kpis_refreshed += len(recomp)
                else:
                    new_page_kpis[pid] = plist
            pages["page_kpis"] = new_page_kpis
        if isinstance(pages.get("page_slicers"), dict):
            new_page_slicers = {}
            for pid, slist in pages["page_slicers"].items():
                if isinstance(slist, list):
                    ref_s, sw = _refresh_slicers(slist, transformed_df)
                    new_page_slicers[pid] = ref_s
                    warnings.extend(sw)
                    slicers_refreshed += len(ref_s)
                else:
                    new_page_slicers[pid] = slist
            pages["page_slicers"] = new_page_slicers
        pages_json = json.dumps(pages)
    else:
        pages_json = meta.get("pages_json") or "{}"

    # 6. Persist transformed dataset snapshot as content-addressed parquet bundle
    dataset_hash, dataset_uri = save_dataset(transformed_df)

    # 7. Merge & redact source_spec_json (preserving sheet_name, cloud_ref, _semantic_catalog)
    old_spec = _safe_json_loads(meta.get("source_spec_json"), {})
    raw_spec = (
        dict(source_spec)
        if isinstance(source_spec, dict) and source_spec
        else {
            "kind": "file",
            "format": infer_format_from_name(new_file_name),
            "file_name": new_file_name,
            "label": new_file_name,
        }
    )
    if isinstance(old_spec, dict):
        if not raw_spec.get("_semantic_catalog") and isinstance(old_spec.get("_semantic_catalog"), dict):
            raw_spec["_semantic_catalog"] = dict(old_spec["_semantic_catalog"])
        if raw_spec.get("sheet_name") in (None, "") and old_spec.get("sheet_name") not in (None, ""):
            if infer_format_from_name(new_file_name, raw_spec) in ("xlsx", "xls"):
                raw_spec["sheet_name"] = old_spec["sheet_name"]
        if not raw_spec.get("cloud_ref") and isinstance(old_spec.get("cloud_ref"), dict) and old_spec["cloud_ref"].get("file_id"):
            if (
                raw_spec.get("kind") == "cloud"
                or not raw_spec.get("source_path")
                or raw_spec.get("source_path") == old_spec.get("source_path")
            ):
                raw_spec["cloud_ref"] = dict(old_spec["cloud_ref"])
    merged_spec = redact_source_spec(raw_spec, df=transformed_df)
    source_spec_json = json.dumps(merged_spec)

    # 8. Preserve existing analysis_types list
    analysis_types = _safe_json_loads(meta.get("analysis_types"), [])
    if not isinstance(analysis_types, list):
        analysis_types = []

    new_rows = int(getattr(transformed_df, "height", len(transformed_df)))
    new_cols = int(getattr(transformed_df, "width", len(getattr(transformed_df, "columns", []))))

    # 9. Update session row in-place (preserving name, title, layout, geometry, styles, pages)
    update_session_db(
        session_id=session_id,
        session_name=meta.get("session_name") or "Saved Session",
        charts_json=charts_json,
        analysis_types=analysis_types,
        user_id=user_id,
        dashboard_title=meta.get("dashboard_title") or "",
        kpis_json=json.dumps(refreshed_top_kpis),
        layout_mode=meta.get("layout_mode") or "portrait",
        grid_cols_n=int(meta.get("grid_cols_n") or 2),
        grid_order_json=meta.get("grid_order_json") or "[]",
        grid_fullwidth_json=meta.get("grid_fullwidth_json") or "{}",
        export_text_json=meta.get("export_text_json") or "{}",
        export_colours_json=meta.get("export_colours_json") or "{}",
        dataset_uri=dataset_uri,
        dataset_hash=dataset_hash,
        slicers_json=json.dumps(refreshed_top_slicers),
        pages_json=pages_json,
        pipeline_json=meta.get("pipeline_json") or "[]",
        file_name=new_file_name,
        rows=new_rows,
        cols=new_cols,
        source_spec_json=source_spec_json,
    )
    invalidate_sessions_cache()

    return {
        "ok": True,
        "session_id": session_id,
        "session_name": meta.get("session_name") or "Saved Session",
        "old_file_name": meta.get("file_name") or "",
        "new_file_name": new_file_name,
        "old_rows": int(meta.get("rows_count") or 0),
        "old_cols": int(meta.get("cols_count") or 0),
        "new_rows": new_rows,
        "new_cols": new_cols,
        "scenario": validation.get("scenario", ""),
        "charts_refreshed": charts_refreshed,
        "charts_total": len(session_charts),
        "charts_failed": charts_failed,
        "kpis_refreshed": kpis_refreshed,
        "slicers_refreshed": slicers_refreshed,
        "pipeline_errors": pipeline_errors,
        "dataset_uri": dataset_uri,
        "dataset_hash": dataset_hash,
        "warnings": warnings,
        "validation": validation,
    }
