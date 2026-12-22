"""backend/services/blueprint_service.py -- Zero-data reusable Dashboard Blueprints.

A Dashboard Blueprint (``lytrize_blueprint_v1``) packages the **logic** of an
analytics workspace with **zero raw data rows**:

1. Ordered ETL recipe (``Applied Steps`` / ``pipeline_steps``)
2. Column classifications (``table_classifications``, ``num_cols``, ``cat_cols``, ``dt_cols``)
3. Relationship model metadata (relationships, roles, Date Tables, Sort-by-Column)
4. Semantic metrics (``SemanticCatalog``)
5. Visual Lab chart recipes & Board Canvas layout (pages, KPIs, slicers, notes)

Another analyst can load a brand-new dataset with the same schema and apply the
Blueprint in one click to replay cleaning steps and regenerate the finished
dashboard without touching Session Save / Vault packages.
"""

from __future__ import annotations

import copy
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

log = logging.getLogger(__name__)

BLUEPRINT_FORMAT = "lytrize_blueprint_v1"
BLUEPRINT_SCHEMA_VERSION = 2
BLUEPRINT_APP_VERSION = "2.0.0"


def _frame_columns(frame: Any) -> List[str]:
    """Return column names from a Polars or Pandas DataFrame safely."""
    if frame is None:
        return []
    cols = getattr(frame, "columns", None)
    if cols is None:
        return []
    return [str(c) for c in list(cols)]


def _extract_model_meta(data_model: Any) -> Optional[Dict[str, Any]]:
    """Extract strictly data-less schema/relationship metadata from RelationshipModel."""
    if data_model is None:
        return None
    tables = getattr(data_model, "tables", None) or {}
    if not tables:
        return None
    table_roles: Dict[str, str] = {}
    date_tables: Dict[str, Dict[str, Any]] = {}
    sort_by: Dict[str, Dict[str, str]] = {}
    derived_tables: Dict[str, Dict[str, Any]] = {}
    for tname, entry in tables.items():
        table_roles[str(tname)] = str(getattr(entry, "role", "fact") or "fact")
        if bool(getattr(entry, "is_date_table", False)):
            date_tables[str(tname)] = {
                "is_date_table": True,
                "date_column": str(getattr(entry, "date_column", "") or ""),
            }
        sb_map = getattr(entry, "sort_by", None) or {}
        if isinstance(sb_map, dict) and sb_map:
            sort_by[str(tname)] = {str(k): str(v) for k, v in sb_map.items()}
        if bool(getattr(entry, "is_derived", False)):
            recipe = getattr(entry, "derivation_recipe", None)
            derived_tables[str(tname)] = {
                "is_derived": True,
                "derivation_recipe": copy.deepcopy(recipe) if isinstance(recipe, dict) else {},
            }
    rels = []
    for r in getattr(data_model, "relationships", None) or []:
        if hasattr(r, "to_dict"):
            rels.append(r.to_dict())
        elif isinstance(r, dict):
            rels.append(copy.deepcopy(r))
    return {
        "default_table": str(getattr(data_model, "default_table", "") or ""),
        "relationships": rels,
        "table_roles": table_roles,
        "date_tables": date_tables,
        "sort_by": sort_by,
        "derived_tables": derived_tables,
    }


def _extract_expected_schema(bridge: Any) -> Dict[str, Any]:
    """Capture expected table names and column names (zero row data)."""
    dm = getattr(bridge, "data_model", None)
    tables_map: Dict[str, List[str]] = {}
    is_multi = False
    if dm is not None and getattr(dm, "tables", None):
        is_multi = len(dm.tables) > 1
        for tname, entry in dm.tables.items():
            t_frame = dm.get_frame(tname) if hasattr(dm, "get_frame") else getattr(entry, "df", None)
            tables_map[str(tname)] = _frame_columns(t_frame) if t_frame is not None else list(getattr(entry, "columns", None) or [])
    elif getattr(bridge, "df", None) is not None:
        tkey = str(bridge.get("active_model_table", "") or "default")
        tables_map[tkey] = _frame_columns(bridge.df)
    return {
        "is_multi_table": is_multi,
        "tables": tables_map,
    }


def _strip_chart_meta_data(meta: Optional[dict]) -> dict:
    """Return a clean copy of chart metadata with no raw row payloads."""
    if not isinstance(meta, dict):
        return {}
    clean = copy.deepcopy(meta)
    for bad_key in ("df", "rows", "raw_data", "dataset_uri", "dataset_hash"):
        clean.pop(bad_key, None)
    return clean


def export_blueprint_from_bridge(bridge: Any, *, name: str = "") -> Dict[str, Any]:
    """Build a zero-data ``lytrize_blueprint_v1`` dict from the active workspace."""
    from services.session_refresh_service import build_chart_recipe

    bp_name = str(
        name
        or bridge.get("editing_session_name")
        or bridge.get("view_session_name")
        or bridge.get("dash_title")
        or "Lytrize Dashboard Blueprint"
    ).strip()

    # 1. Ordered Applied Steps (ETL)
    pipeline = getattr(bridge, "pipeline", None)
    pipeline_steps = [s.to_dict() for s in getattr(pipeline, "steps", []) or []]

    # 2. Column classifications
    table_cls = copy.deepcopy(bridge.get("table_classifications") or {})
    num_cols = list(bridge.get("num_cols") or [])
    cat_cols = list(bridge.get("cat_cols") or [])
    dt_cols = list(bridge.get("dt_cols") or [])

    # 3. Relationship model metadata (no frames)
    model_meta = _extract_model_meta(getattr(bridge, "data_model", None))

    # 4. Semantic metrics catalog
    sem_cat = getattr(bridge, "semantic_catalog", None)
    sem_dict: Dict[str, Any] = {}
    if sem_cat is not None and hasattr(sem_cat, "to_dict"):
        try:
            sem_dict = copy.deepcopy(sem_cat.to_dict())
        except Exception as exc:
            log.debug("blueprint export: semantic_catalog.to_dict failed: %s", exc)

    # 5. Zero-data chart recipes
    chart_recipes: List[Dict[str, Any]] = []
    for item in list(bridge.get("charts", []) or []):
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            continue
        uid, title, fig = item[0], item[1], item[2]
        cmeta = bridge.get_chart_meta(uid) if hasattr(bridge, "get_chart_meta") else {}
        note = bridge.get_note(uid) if hasattr(bridge, "get_note") else ""
        ctype = str(
            bridge.get(f"chart_type_{uid}", "")
            or (cmeta.get("chart_type") if isinstance(cmeta, dict) else "")
            or (fig.get("chart_type") if isinstance(fig, dict) else "")
            or ""
        )
        recipe = build_chart_recipe(uid, fig, ctype, cmeta)
        chart_recipes.append(
            {
                "uid": str(uid),
                "title": str(title or ""),
                "chart_type": ctype,
                "note": str(note or ""),
                "meta": _strip_chart_meta_data(cmeta),
                "recipe": recipe,
            }
        )

    # 6. Dashboard layout, pages, KPIs, and slicers
    pages_state: Dict[str, Any] = {}
    try:
        from services import page_state
        pages_state = copy.deepcopy(page_state.assemble_from_bridge(bridge.get))
    except Exception as exc:
        log.debug("blueprint export: page_state assembly skipped: %s", exc)

    dashboard = {
        "title": str(bridge.get("dash_title") or bp_name),
        "grid_cols_n": int(bridge.get("grid_cols_n", 2) or 2),
        "kpis": copy.deepcopy(list(bridge.get("kpis", []) or [])),
        "slicers": copy.deepcopy(list(bridge.get("slicers", []) or [])),
        "pages": pages_state,
    }

    return {
        "format": BLUEPRINT_FORMAT,
        "schema_version": BLUEPRINT_SCHEMA_VERSION,
        "app_version": BLUEPRINT_APP_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "name": bp_name,
        "contains_data": False,
        "expected_schema": _extract_expected_schema(bridge),
        "pipeline_steps": pipeline_steps,
        "table_classifications": table_cls,
        "num_cols": num_cols,
        "cat_cols": cat_cols,
        "dt_cols": dt_cols,
        "data_model_meta": model_meta,
        "semantic_catalog": sem_dict,
        "chart_recipes": chart_recipes,
        "dashboard": dashboard,
    }


def write_blueprint_file(blueprint: Dict[str, Any], path: str | Path) -> Path:
    """Persist a validated zero-data blueprint dict to JSON."""
    if not isinstance(blueprint, dict) or blueprint.get("format") != BLUEPRINT_FORMAT:
        raise ValueError("Invalid Lytrize Blueprint object.")
    if blueprint.get("contains_data") is not False:
        raise ValueError("Blueprints must not contain raw dataset rows.")
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(blueprint, indent=2, ensure_ascii=False), encoding="utf-8")
    return out


def migrate_blueprint(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Upgrade older blueprint schemas (v1 -> v2) and reject unsupported future versions."""
    if not isinstance(raw, dict) or raw.get("format") != BLUEPRINT_FORMAT:
        raise ValueError(
            "Selected file is not a valid Lytrize Dashboard Blueprint "
            f"(expected format '{BLUEPRINT_FORMAT}')."
        )
    ver = raw.get("schema_version", 1)
    if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
        raise ValueError(f"Invalid Lytrize Blueprint schema_version: {ver!r}.")
    if ver > BLUEPRINT_SCHEMA_VERSION:
        raise ValueError(
            f"This Lytrize Blueprint was created by a newer version of Lytrize Analytics Desktop "
            f"(schema v{ver}, supported up to v{BLUEPRINT_SCHEMA_VERSION}). "
            f"Please update Lytrize and try again."
        )
    out = copy.deepcopy(raw)
    if ver < 2:
        meta = out.get("data_model_meta")
        if isinstance(meta, dict) and "derived_tables" not in meta:
            meta["derived_tables"] = {}
    out["schema_version"] = BLUEPRINT_SCHEMA_VERSION
    return out


def read_blueprint_file(path: str | Path) -> Dict[str, Any]:
    """Read, validate, and migrate a Lytrize Blueprint JSON file."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return migrate_blueprint(raw)


def validate_blueprint_against_bridge(blueprint: Dict[str, Any], bridge: Any) -> Dict[str, Any]:
    """Check whether the currently loaded dataset(s) satisfy the blueprint schema."""
    from services.session_refresh_service import _pipeline_column_effects

    dm = getattr(bridge, "data_model", None)
    loaded_tables: Dict[str, Set[str]] = {}
    if dm is not None and getattr(dm, "tables", None):
        for tname, entry in dm.tables.items():
            t_frame = dm.get_frame(tname) if hasattr(dm, "get_frame") else getattr(entry, "df", None)
            t_cols = _frame_columns(t_frame) if t_frame is not None else list(getattr(entry, "columns", None) or [])
            loaded_tables[str(tname)] = set(t_cols)
    elif getattr(bridge, "df", None) is not None:
        tkey = str(bridge.get("active_model_table", "") or "default")
        loaded_tables[tkey] = set(_frame_columns(bridge.df))

    if not loaded_tables:
        return {
            "ok": False,
            "has_data": False,
            "missing_tables": [],
            "missing_columns": {},
            "warnings": ["Load a dataset in Data Studio before applying a Blueprint."],
            "summary": "No dataset loaded.",
        }

    exp = blueprint.get("expected_schema") or {}
    exp_tables: Dict[str, List[str]] = exp.get("tables") or {}
    steps = blueprint.get("pipeline_steps") or []
    _needed_by_steps, created_by_steps, _removed = _pipeline_column_effects(steps)

    missing_tables: List[str] = []
    missing_columns: Dict[str, List[str]] = {}
    warnings: List[str] = []

    _bp_model_meta = blueprint.get("data_model_meta") or blueprint.get("model") or {}
    _auto_derived_names = set((_bp_model_meta.get("derived_tables") or {}).keys()) | set((_bp_model_meta.get("date_tables") or {}).keys())
    if exp.get("is_multi_table") and len(exp_tables) > 1:
        for tname, exp_cols in exp_tables.items():
            if tname not in loaded_tables:
                if tname in _auto_derived_names:
                    continue
                missing_tables.append(tname)
                continue
            miss = [
                c for c in exp_cols
                if c not in loaded_tables[tname] and c not in created_by_steps
            ]
            if miss:
                missing_columns[tname] = miss
    else:
        # Single-table blueprint maps onto whatever active table is currently loaded
        active_cols = next(iter(loaded_tables.values()))
        exp_cols = next(iter(exp_tables.values()), []) if exp_tables else []
        miss = [
            c for c in exp_cols
            if c not in active_cols and c not in created_by_steps
        ]
        if miss:
            missing_columns[next(iter(loaded_tables.keys()))] = miss

    if missing_tables:
        warnings.append(f"Missing tables: {', '.join(missing_tables)}")
    for tbl, cols in missing_columns.items():
        warnings.append(f"Table '{tbl}' missing columns: {', '.join(cols)}")

    ok = (not missing_tables) and (not missing_columns)
    summary = (
        "Schema matches cleanly."
        if ok
        else "Schema has differences; partial apply will still run matching steps and charts."
    )
    return {
        "ok": ok,
        "has_data": True,
        "missing_tables": missing_tables,
        "missing_columns": missing_columns,
        "warnings": warnings,
        "summary": summary,
    }


def apply_blueprint_to_bridge(
    blueprint: Dict[str, Any],
    bridge: Any,
    *,
    allow_partial: bool = True,
) -> Dict[str, Any]:
    """Apply a zero-data Blueprint onto the currently loaded dataset(s) in *bridge*.

    Executes in deterministic order:
    1. Replay Applied Steps per table on the loaded dataset(s)
    2. Apply column classifications
    3. Apply RelationshipModel metadata (relationships, Date Tables, Sort-by)
    4. Restore Semantic Metrics catalog
    5. Rebuild Visual Lab charts, recompute KPIs, refresh slicers, and restore pages
    """
    from services.kpi_service import recompute_all
    from services.chart_service import run_chart_recipe
    from services.session_refresh_service import _refresh_slicers

    validation = validate_blueprint_against_bridge(blueprint, bridge)
    if not validation["has_data"]:
        raise ValueError("Load a dataset in Data Studio before applying a Blueprint.")
    if not validation["ok"] and not allow_partial:
        raise ValueError("; ".join(validation["warnings"]))

    warnings: List[str] = list(validation["warnings"])
    errors: List[str] = []

    dm = getattr(bridge, "data_model", None)
    act_tbl = str(
        bridge.get("active_model_table", "")
        or (getattr(dm, "default_table", "") if dm else "")
        or ""
    )

    # 1. Replay Applied Steps on the loaded dataset(s)
    raw_steps = blueprint.get("pipeline_steps") or []
    steps_replayed = 0
    pipeline = getattr(bridge, "pipeline", None)
    if pipeline is not None:
        pipeline.reset(bridge.df)
        if dm is not None and getattr(dm, "tables", None):
            for tname, entry in dm.tables.items():
                t_frame = dm.get_frame(tname) if hasattr(dm, "get_frame") else getattr(entry, "df", None)
                if t_frame is not None:
                    pipeline.base_dfs[str(tname)] = t_frame
        if raw_steps:
            pipeline.load_json(json.dumps(raw_steps), replace=True)
            if dm is not None and getattr(dm, "tables", None) and len(dm.tables) > 1:
                for tname, entry in list(dm.tables.items()):
                    t_frame = dm.get_frame(tname) if hasattr(dm, "get_frame") else getattr(entry, "df", None)
                    base_frame = pipeline.base_dfs.get(str(tname), t_frame)
                    if base_frame is None:
                        continue
                    out_df, step_errs = pipeline.replay(
                        base_frame,
                        data_model=dm,
                        active_table=str(tname),
                        target_table=str(tname),
                    )
                    if out_df is not None:
                        dm.set_frame(str(tname), out_df)
                        if str(tname) == act_tbl:
                            bridge._manager.set_df(out_df)
                    for e in step_errs:
                        errors.append(f"[{tname}] {e.get('label', 'Step')}: {e.get('error', '')}")
                steps_replayed = sum(1 for s in pipeline.steps if s.enabled)
            elif bridge.df is not None:
                out_df, step_errs = pipeline.replay(
                    bridge.df, data_model=dm, active_table=act_tbl
                )
                if out_df is not None:
                    if dm is not None and act_tbl and act_tbl in getattr(dm, "tables", {}):
                        dm.set_frame(act_tbl, out_df)
                    bridge._manager.set_df(out_df)
                for e in step_errs:
                    errors.append(f"{e.get('label', 'Step')}: {e.get('error', '')}")
                steps_replayed = sum(1 for s in pipeline.steps if s.enabled)

    # 2. Apply column classifications (filtered to existing post-ETL columns)
    active_df = bridge.df
    active_cols = set(_frame_columns(active_df))
    bp_table_cls = blueprint.get("table_classifications") or {}
    applied_cls: Dict[str, Dict[str, List[str]]] = {}
    if isinstance(bp_table_cls, dict):
        for tkey, cls_map in bp_table_cls.items():
            if not isinstance(cls_map, dict):
                continue
            t_cols = (
                set(_frame_columns(dm.get_frame(tkey)) if hasattr(dm, "get_frame") else list(getattr(dm.tables[tkey], "columns", None) or []))
                if (dm is not None and tkey in getattr(dm, "tables", {}))
                else active_cols
            )
            filtered = {
                "numeric": [c for c in (cls_map.get("numeric") or []) if c in t_cols],
                "categorical": [c for c in (cls_map.get("categorical") or []) if c in t_cols],
                "datetime": [c for c in (cls_map.get("datetime") or []) if c in t_cols],
            }
            applied_cls[str(tkey)] = filtered
            if pipeline is not None:
                pipeline.base_classifications[str(tkey)] = copy.deepcopy(filtered)
    if applied_cls:
        bridge.set("table_classifications", applied_cls)
    for key in ("num_cols", "cat_cols", "dt_cols"):
        vals = [c for c in (blueprint.get(key) or []) if c in active_cols]
        if vals:
            bridge.set(key, vals)

    # Normalize / migrate in-memory blueprints too
    blueprint = migrate_blueprint(blueprint)

    # 3. Apply RelationshipModel metadata (relationships, roles, Date Tables, Sort-by, Derived Tables)
    relationships_applied = 0
    model_meta = blueprint.get("data_model_meta")
    if isinstance(model_meta, dict) and dm is not None and getattr(dm, "tables", None):
        try:
            from services.relationship_model import Relationship, _is_calendar_table_name

            for tname, role in (model_meta.get("table_roles") or {}).items():
                if tname in dm.tables:
                    dm.tables[tname].role = str(role)

            # Rebuild missing derived tables (including Calendar) before applying date_tables / sort_by / relationships
            for tname, dinfo in (model_meta.get("derived_tables") or {}).items():
                if not isinstance(dinfo, dict):
                    continue
                recipe = dinfo.get("derivation_recipe")
                if tname in dm.tables:
                    dm.tables[tname].is_derived = bool(dinfo.get("is_derived", True))
                    if isinstance(recipe, dict) and recipe:
                        dm.tables[tname].derivation_recipe = copy.deepcopy(recipe)
                elif isinstance(recipe, dict) and recipe:
                    try:
                        from services.derived_table_service import apply_derived_table, execute_derived_table

                        role = str(
                            (model_meta.get("table_roles") or {}).get(tname)
                            or ("dim" if str(recipe.get("mode") or "").lower() == "calendar" else "fact")
                        )
                        apply_derived_table(dm, tname, copy.deepcopy(recipe), role=role, auto_link=False)
                        _ = execute_derived_table  # imported for derived-table execution parity
                    except Exception as exc:
                        warnings.append(
                            f"Could not rebuild derived table '{tname}' from blueprint recipe: {exc}"
                        )

            # Auto-recreate derived Calendar table when blueprint date_tables references it
            for tname, dt_info in (model_meta.get("date_tables") or {}).items():
                if not isinstance(dt_info, dict):
                    continue
                if (
                    tname not in dm.tables
                    and bool(dt_info.get("is_date_table", False))
                    and _is_calendar_table_name(tname)
                    and hasattr(dm, "generate_calendar_table")
                ):
                    try:
                        dm.generate_calendar_table(name=tname, auto_link=False)
                    except Exception as exc:
                        warnings.append(
                            f"Could not auto-recreate Calendar date table '{tname}' from blueprint: {exc}"
                        )
                if tname in dm.tables:
                    dm.tables[tname].is_date_table = bool(dt_info.get("is_date_table", False))
                    dcol = str(dt_info.get("date_column") or "")
                    if dcol and dcol in (_frame_columns(dm.get_frame(tname)) if hasattr(dm, "get_frame") else list(getattr(dm.tables[tname], "columns", None) or [])):
                        dm.tables[tname].date_column = dcol

            for tname, sb_map in (model_meta.get("sort_by") or {}).items():
                if tname in dm.tables and isinstance(sb_map, dict):
                    tcols = set((_frame_columns(dm.get_frame(tname)) if hasattr(dm, "get_frame") else list(getattr(dm.tables[tname], "columns", None) or [])))
                    for col, scol in sb_map.items():
                        if col in tcols and scol in tcols:
                            dm.set_sort_by(tname, col, scol)

            existing_sig = {
                (r.from_table, r.from_col, r.to_table, r.to_col)
                for r in (getattr(dm, "relationships", None) or [])
            }
            for raw_rel in model_meta.get("relationships") or []:
                if not isinstance(raw_rel, dict):
                    continue
                rel = Relationship.from_dict(raw_rel)
                if rel.from_table not in dm.tables or rel.to_table not in dm.tables:
                    warnings.append(
                        f"Skipped relationship {rel.from_table}.{rel.from_col} -> "
                        f"{rel.to_table}.{rel.to_col}: table not loaded."
                    )
                    continue
                sig = (rel.from_table, rel.from_col, rel.to_table, rel.to_col)
                if sig not in existing_sig:
                    dm.add_relationship(rel)
                    existing_sig.add(sig)
                    relationships_applied += 1
            if hasattr(bridge, "data_model_changed"):
                bridge.data_model_changed.emit(dm)
        except Exception as exc:
            warnings.append(f"Model metadata partially applied: {exc}")

    # 4. Restore Semantic Metrics catalog
    metrics_loaded = 0
    sem_dict = blueprint.get("semantic_catalog")
    if isinstance(sem_dict, dict) and sem_dict:
        try:
            sem_cat = getattr(bridge, "semantic_catalog", None)
            if sem_cat is not None and hasattr(sem_cat, "from_dict"):
                loaded_cat = type(sem_cat).from_dict(sem_dict)
                if dm is not None and hasattr(dm, "semantic_catalog"):
                    dm.semantic_catalog = loaded_cat
                else:
                    bridge._semantic_catalog = loaded_cat
                metrics_loaded = len(loaded_cat.list_metrics()) if hasattr(loaded_cat, "list_metrics") else len(getattr(loaded_cat, "_metrics", {}) or {})
                if hasattr(bridge, "notify_semantic_catalog_changed"):
                    bridge.notify_semantic_catalog_changed()
        except Exception as exc:
            warnings.append(f"Semantic metrics could not be fully restored: {exc}")

    # 5. Rebuild Visual Lab charts, KPIs, slicers, and Board Canvas pages
    rebuilt_charts: List[Tuple[str, str, dict]] = []
    charts_failed: List[str] = []
    for entry in blueprint.get("chart_recipes") or []:
        if not isinstance(entry, dict):
            continue
        uid = str(entry.get("uid") or "")
        orig_title = str(entry.get("title") or "")
        ctype = str(entry.get("chart_type") or "")
        note = str(entry.get("note") or "")
        cmeta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        recipe = entry.get("recipe") if isinstance(entry.get("recipe"), dict) else {}
        if not uid or not recipe or active_df is None:
            continue
        rebuilt = None
        try:
            _sem_cat = getattr(dm, "semantic_catalog", None) if dm is not None else getattr(bridge, "semantic_catalog", None)
            _chart_df = active_df
            if dm is not None:
                _ctbl = str(recipe.get("model_table") or cmeta.get("model_table") or dm.default_table or "")
                if _ctbl in dm.tables:
                    try:
                        _chart_df = dm.build_analysis_frame(_ctbl, include_lookup_dims=True)
                    except Exception:
                        _chart_df = dm.get_frame(_ctbl) or active_df
            if dm is not None or _sem_cat is not None:
                try:
                    rebuilt = run_chart_recipe(recipe, _chart_df, data_model=dm, semantic_catalog=_sem_cat)
                except TypeError:
                    rebuilt = run_chart_recipe(recipe, _chart_df)
            else:
                rebuilt = run_chart_recipe(recipe, _chart_df)
        except Exception as exc:
            log.warning("apply_blueprint: chart %r rebuild failed: %s", uid, exc)
            rebuilt = None
        if rebuilt is not None:
            _new_uid, rebuilt_title, rebuilt_fig = rebuilt
            if isinstance(rebuilt_fig, dict):
                rebuilt_fig["uid"] = uid
                final_title = orig_title or rebuilt_title
                if final_title:
                    rebuilt_fig["title"] = final_title
                if cmeta.get("display_options"):
                    try:
                        from services.polars_chart_service import apply_chart_model_display_options
                        rebuilt_fig = apply_chart_model_display_options(
                            rebuilt_fig,
                            cmeta.get("layout") or {},
                            cmeta.get("typography") or {},
                        )
                    except Exception:
                        pass
            else:
                final_title = orig_title or rebuilt_title
            rebuilt_charts.append((uid, final_title, rebuilt_fig))
            if hasattr(bridge, "set_chart_meta") and cmeta:
                bridge.set_chart_meta(uid, **cmeta)
            if hasattr(bridge, "set_note") and note:
                bridge.set_note(uid, note)
            if ctype:
                bridge.set(f"chart_type_{uid}", ctype)
        else:
            charts_failed.append(orig_title or uid)
            warnings.append(f"Chart '{orig_title or uid}' could not be rebuilt on the new dataset.")

    if rebuilt_charts:
        bridge._manager.set("charts", rebuilt_charts)
        if hasattr(bridge, "charts_changed"):
            bridge.charts_changed.emit(rebuilt_charts)

    dashboard = blueprint.get("dashboard") or {}
    if dashboard.get("title"):
        bridge.set("dash_title", str(dashboard["title"]))
    if dashboard.get("grid_cols_n"):
        bridge.set("grid_cols_n", int(dashboard["grid_cols_n"]))

    kpis_recomputed = 0
    raw_kpis = dashboard.get("kpis") or []
    if raw_kpis and active_df is not None:
        try:
            _sem_cat_k = getattr(dm, "semantic_catalog", None) if dm is not None else getattr(bridge, "semantic_catalog", None)
            if dm is not None or _sem_cat_k is not None:
                try:
                    recomp = recompute_all(raw_kpis, active_df, data_model=dm, semantic_catalog=_sem_cat_k)
                except TypeError:
                    recomp = recompute_all(raw_kpis, active_df)
            else:
                recomp = recompute_all(raw_kpis, active_df)
            bridge.set("kpis", recomp)
            kpis_recomputed = len(recomp)
        except Exception as exc:
            warnings.append(f"KPIs could not be recomputed: {exc}")

    slicers_refreshed = 0
    raw_slicers = dashboard.get("slicers") or []
    if raw_slicers and active_df is not None:
        try:
            _sl_df = dm.build_analysis_frame(dm.default_table, include_lookup_dims=True) if (dm is not None and dm.default_table in dm.tables) else active_df
            ref_slicers, s_warns = _refresh_slicers(raw_slicers, _sl_df)
            bridge.set("slicers", ref_slicers)
            slicers_refreshed = len(ref_slicers)
            warnings.extend(s_warns)
        except Exception as exc:
            warnings.append(f"Slicers could not be refreshed: {exc}")

    pages_state = dashboard.get("pages")
    if isinstance(pages_state, dict) and pages_state:
        try:
            from services import page_state
            pages_copy = copy.deepcopy(pages_state)
            _sem_cat_p = getattr(dm, "semantic_catalog", None) if dm is not None else getattr(bridge, "semantic_catalog", None)
            _sl_df_p = dm.build_analysis_frame(dm.default_table, include_lookup_dims=True) if (dm is not None and dm.default_table in dm.tables) else active_df
            if isinstance(pages_copy.get("page_kpis"), dict) and active_df is not None:
                pages_copy["page_kpis"] = {
                    pid: recompute_all(plist, active_df, data_model=dm, semantic_catalog=_sem_cat_p) if isinstance(plist, list) else plist
                    for pid, plist in pages_copy["page_kpis"].items()
                }
            if isinstance(pages_copy.get("page_slicers"), dict) and active_df is not None:
                new_ps = {}
                for pid, slist in pages_copy["page_slicers"].items():
                    if isinstance(slist, list):
                        rs, sw = _refresh_slicers(slist, _sl_df_p)
                        new_ps[pid] = rs
                        warnings.extend(sw)
                    else:
                        new_ps[pid] = slist
                pages_copy["page_slicers"] = new_ps
            page_state.apply_to_bridge(bridge.set, pages_copy)
        except Exception as exc:
            warnings.append(f"Dashboard pages could not be fully restored: {exc}")

    if hasattr(bridge, "pipeline_changed"):
        bridge.pipeline_changed.emit()
    if hasattr(bridge, "state_changed"):
        bridge.state_changed.emit("blueprint_applied", blueprint.get("name") or "")

    return {
        "ok": len(errors) == 0,
        "name": blueprint.get("name") or "Blueprint",
        "steps_replayed": steps_replayed,
        "charts_rebuilt": len(rebuilt_charts),
        "charts_failed": charts_failed,
        "kpis_recomputed": kpis_recomputed,
        "slicers_refreshed": slicers_refreshed,
        "metrics_loaded": metrics_loaded,
        "relationships_applied": relationships_applied,
        "warnings": warnings,
        "errors": errors,
    }
