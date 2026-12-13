"""backend/services/semantic_query_planner.py -- Multi-grain zero-fan-out query planner.

Executes ``AnalyticalQuery`` requests (dimensions + reusable Metrics + filters)
against either a multi-table ``RelationshipModel`` or a single ``pl.DataFrame``:

1. Expands every requested Metric into its ``LeafAggregate`` definitions.
2. Groups leaf aggregates by ``(grain_table, ignore_all, ignore_dims)`` so each
   fact/dimension table is aggregated **independently at its native grain**
   (guaranteeing zero row multiplication across 1:1, N:1, 1:N, and M:N models).
3. Pushes active filters down per grain via ``RelationshipModel.resolve_query_frame``.
4. Stitches the small per-grain aggregated tables on shared dimension keys via
   full-outer join and evaluates post-aggregation expressions (ratios, ``DIVIDE``,
   ``ALL()`` % of total, differences, conditionals).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from services.metric_engine import (
    CompiledMetric,
    LeafAggregate,
    _collect_condition_tables,
    compile_metric,
)
from services.semantic_model import MetricSpec, SemanticCatalog

log = logging.getLogger(__name__)


@dataclass
class AnalyticalQuery:
    """Declarative analytical query consumed by charts, Pivot Tables, and KPIs."""

    dimensions: List[str] = field(default_factory=list)
    metrics: List[MetricSpec | str] = field(default_factory=list)
    filters: Optional[Dict[str, List[dict]]] = None
    sort_by: Optional[str] = None
    descending: bool = True
    limit: Optional[int] = None
    default_table: str = ""


@dataclass
class QueryResult:
    """Structured result from ``execute_semantic_query``."""

    df: Any                                     # pl.DataFrame
    dimensions: List[str]
    metric_columns: List[str]
    metric_formats: Dict[str, dict]
    grains_used: List[str]


def _is_relationship_model(source: Any) -> bool:
    return (
        source is not None
        and hasattr(source, "tables")
        and hasattr(source, "resolve_query_frame")
        and isinstance(getattr(source, "tables", None), dict)
    )


def _unwrap_frame(source: Any):
    """Extract an eager Polars DataFrame from a DataFrame, LazyFrame, or PolarsDataset."""
    import polars as pl

    if isinstance(source, pl.DataFrame):
        return source
    if isinstance(source, pl.LazyFrame):
        return source.collect()
    inner = getattr(source, "frame", None)
    if inner is not None:
        return inner.collect() if isinstance(inner, pl.LazyFrame) else inner
    return pl.from_pandas(source)


def _condition_ast_to_polars(node: dict, col_resolver) -> Any:
    """Compile a row-level condition AST into a Polars boolean ``pl.Expr``."""
    import polars as pl

    op = node.get("op")
    if op == "lit":
        return pl.lit(node.get("value"))
    if op == "col":
        actual = col_resolver(node.get("table", ""), node.get("column", ""))
        return pl.col(actual)
    if op == "neg":
        return -_condition_ast_to_polars(node["expr"], col_resolver).cast(pl.Float64, strict=False)
    if op == "not":
        return ~_condition_ast_to_polars(node["expr"], col_resolver).cast(pl.Boolean, strict=False)
    if op == "bin":
        l_e = _condition_ast_to_polars(node["left"], col_resolver).cast(pl.Float64, strict=False)
        r_e = _condition_ast_to_polars(node["right"], col_resolver).cast(pl.Float64, strict=False)
        arith = node["arith"]
        if arith == "+":
            return l_e + r_e
        if arith == "-":
            return l_e - r_e
        if arith == "*":
            return l_e * r_e
        if arith == "/":
            return pl.when(r_e != 0).then(l_e / r_e).otherwise(None)
    if op == "cmp":
        left_node, right_node = node["left"], node["right"]
        l_e = _condition_ast_to_polars(left_node, col_resolver)
        r_e = _condition_ast_to_polars(right_node, col_resolver)
        # Align numeric vs string comparisons cleanly when literal is numeric/string
        if right_node.get("op") == "lit":
            rv = right_node.get("value")
            if isinstance(rv, (int, float)) and not isinstance(rv, bool):
                l_e = l_e.cast(pl.Float64, strict=False)
            elif isinstance(rv, str):
                l_e = l_e.cast(pl.String, strict=False)
        cmp_op = node["cmp"]
        if cmp_op == "==":
            return l_e == r_e
        if cmp_op == "!=":
            return l_e != r_e
        if cmp_op == "<":
            return l_e < r_e
        if cmp_op == "<=":
            return l_e <= r_e
        if cmp_op == ">":
            return l_e > r_e
        if cmp_op == ">=":
            return l_e >= r_e
    if op == "logic":
        args = [_condition_ast_to_polars(a, col_resolver).cast(pl.Boolean, strict=False) for a in node["args"]]
        acc = args[0]
        for nxt in args[1:]:
            acc = (acc & nxt) if node["func"] == "and" else (acc | nxt)
        return acc
    raise ValueError(f"Unsupported condition node '{op}'.")


def _leaf_to_polars_agg(leaf: LeafAggregate, col_resolver) -> Any:
    """Compile one ``LeafAggregate`` into a Polars aggregation expression."""
    import polars as pl

    cond_expr = _condition_ast_to_polars(leaf.condition_ast, col_resolver) if leaf.condition_ast else None

    if leaf.func == "count_rows":
        if cond_expr is not None:
            return cond_expr.fill_null(False).sum().cast(pl.Float64).alias(leaf.alias)
        return pl.len().cast(pl.Float64).alias(leaf.alias)

    actual_col = col_resolver(leaf.table, leaf.column or "")
    base = pl.col(actual_col)
    if cond_expr is not None:
        base = pl.when(cond_expr.fill_null(False)).then(base).otherwise(None)

    num_base = (
        pl.when(base.cast(pl.Float64, strict=False).is_not_null())
        .then(base.cast(pl.Float64, strict=False))
        .otherwise(
            base.cast(pl.String, strict=False)
            .str.replace_all(r"[^0-9.\-]", "")
            .cast(pl.Float64, strict=False)
        )
    )
    if leaf.func == "sum":
        return num_base.sum().alias(leaf.alias)
    if leaf.func == "mean":
        return num_base.mean().alias(leaf.alias)
    if leaf.func == "median":
        return num_base.median().alias(leaf.alias)
    if leaf.func == "min":
        return base.cast(pl.Float64, strict=False).min().alias(leaf.alias)
    if leaf.func == "max":
        return base.cast(pl.Float64, strict=False).max().alias(leaf.alias)
    if leaf.func == "count":
        return base.is_not_null().sum().cast(pl.Float64).alias(leaf.alias)
    if leaf.func == "n_unique":
        return base.drop_nulls().n_unique().cast(pl.Float64).alias(leaf.alias)
    raise ValueError(f"Unsupported aggregate function '{leaf.func}'.")


def _post_ast_to_polars(node: dict) -> Any:
    """Compile a post-aggregation AST referencing leaf aliases into a ``pl.Expr``."""
    import polars as pl

    op = node.get("op")
    if op == "lit":
        return pl.lit(node.get("value"))
    if op == "leaf":
        return pl.col(node["alias"]).cast(pl.Float64, strict=False)
    if op == "neg":
        return -_post_ast_to_polars(node["expr"])
    if op == "not":
        return ~_post_ast_to_polars(node["expr"]).cast(pl.Boolean, strict=False)
    if op == "bin":
        l_e = _post_ast_to_polars(node["left"]).cast(pl.Float64, strict=False)
        r_e = _post_ast_to_polars(node["right"]).cast(pl.Float64, strict=False)
        arith = node["arith"]
        if arith == "+":
            return l_e + r_e
        if arith == "-":
            return l_e - r_e
        if arith == "*":
            return l_e * r_e
        if arith == "/":
            return pl.when(r_e.is_not_null() & (r_e != 0)).then(l_e / r_e).otherwise(None)
    if op == "cmp":
        l_e = _post_ast_to_polars(node["left"])
        r_e = _post_ast_to_polars(node["right"])
        cmp_op = node["cmp"]
        if cmp_op == "==":
            return l_e == r_e
        if cmp_op == "!=":
            return l_e != r_e
        if cmp_op == "<":
            return l_e < r_e
        if cmp_op == "<=":
            return l_e <= r_e
        if cmp_op == ">":
            return l_e > r_e
        if cmp_op == ">=":
            return l_e >= r_e
    if op == "logic":
        args = [_post_ast_to_polars(a).cast(pl.Boolean, strict=False) for a in node["args"]]
        acc = args[0]
        for nxt in args[1:]:
            acc = (acc & nxt) if node["func"] == "and" else (acc | nxt)
        return acc
    if op == "call":
        fn = node["func"]
        args = [_post_ast_to_polars(a) for a in node["args"]]
        if fn == "DIVIDE":
            num = args[0].cast(pl.Float64, strict=False)
            den = args[1].cast(pl.Float64, strict=False)
            fb = args[2].cast(pl.Float64, strict=False) if len(args) >= 3 else pl.lit(None)
            return pl.when(den.is_not_null() & (den != 0)).then(num / den).otherwise(fb)
        if fn == "IF":
            cond = args[0].cast(pl.Boolean, strict=False).fill_null(False)
            return pl.when(cond).then(args[1]).otherwise(args[2] if len(args) >= 3 else pl.lit(None))
        if fn == "COALESCE":
            return pl.coalesce(args)
        if fn == "ABS":
            return args[0].cast(pl.Float64, strict=False).abs()
        if fn == "ROUND":
            dec = int(node["args"][1].get("value", 0)) if len(node["args"]) >= 2 and node["args"][1].get("op") == "lit" else 0
            return args[0].cast(pl.Float64, strict=False).round(dec)
        if fn == "CEIL":
            return args[0].cast(pl.Float64, strict=False).ceil()
        if fn == "FLOOR":
            return args[0].cast(pl.Float64, strict=False).floor()
        if fn == "POWER":
            return args[0].cast(pl.Float64, strict=False).pow(args[1].cast(pl.Float64, strict=False))
        if fn == "SQRT":
            v = args[0].cast(pl.Float64, strict=False)
            return pl.when(v >= 0).then(v.sqrt()).otherwise(None)
        if fn == "MIN":
            return pl.min_horizontal([a.cast(pl.Float64, strict=False) for a in args])
        if fn == "MAX":
            return pl.max_horizontal([a.cast(pl.Float64, strict=False) for a in args])
        if fn == "AND":
            acc = args[0].cast(pl.Boolean, strict=False)
            for nxt in args[1:]:
                acc = acc & nxt.cast(pl.Boolean, strict=False)
            return acc
        if fn == "OR":
            acc = args[0].cast(pl.Boolean, strict=False)
            for nxt in args[1:]:
                acc = acc | nxt.cast(pl.Boolean, strict=False)
            return acc
        if fn == "NOT":
            return ~args[0].cast(pl.Boolean, strict=False)
    raise ValueError(f"Unsupported post-aggregation node '{op}'.")


def _resolve_dim_spec(source: Any, dim: str, default_table: str) -> Tuple[str, str, str]:
    """Return ``(table, raw_col, output_dim_name)`` for a requested grouping dimension."""
    if not _is_relationship_model(source):
        return ("", dim, dim)
    t, c = source.find_column_table(dim, preferred_table=default_table)
    return (t or default_table, c, dim)


def execute_semantic_query(
    source: Any,
    query: AnalyticalQuery,
    *,
    catalog: Optional[SemanticCatalog] = None,
) -> QueryResult:
    """Execute *query* against a ``RelationshipModel`` or single ``pl.DataFrame``."""
    import polars as pl

    is_model = _is_relationship_model(source)
    eff_catalog = catalog
    if eff_catalog is None and is_model:
        eff_catalog = getattr(source, "semantic_catalog", None)
    default_tbl = query.default_table or (getattr(source, "default_table", "") if is_model else "")

    # 1. Compile all requested Metrics
    compiled_specs: List[Tuple[str, CompiledMetric, dict]] = []
    used_names: Dict[str, int] = {}
    for item in query.metrics:
        if isinstance(item, MetricSpec):
            spec = item
        else:
            raw_ref = str(item or "").strip()
            spec = eff_catalog.resolve(raw_ref) if eff_catalog is not None else None
            if spec is None:
                spec = MetricSpec(name=raw_ref, formula=raw_ref, table_hint=default_tbl)
        cm = compile_metric(
            spec,
            source,
            catalog=eff_catalog,
            default_table=spec.table_hint or default_tbl,
        )
        out_name = spec.name
        if out_name in used_names:
            used_names[out_name] += 1
            out_name = f"{out_name} ({used_names[out_name]})"
        else:
            used_names[out_name] = 1
        compiled_specs.append((out_name, cm, spec.to_dict()))

    # 2. Prefix leaf aliases per metric so multiple metrics never collide
    all_leaves: List[LeafAggregate] = []
    metric_post_asts: List[Tuple[str, dict]] = []
    for m_idx, (out_name, cm, _meta) in enumerate(compiled_specs):
        remap: Dict[str, str] = {}
        for la in cm.leaf_aggs:
            unique_alias = f"__m{m_idx}_{la.alias}"
            remap[la.alias] = unique_alias
            all_leaves.append(
                LeafAggregate(
                    alias=unique_alias,
                    func=la.func,
                    table=la.table,
                    column=la.column,
                    condition_ast=la.condition_ast,
                    ignore_all=la.ignore_all,
                    ignore_dims=la.ignore_dims,
                )
            )
        from services.metric_engine import _remap_leaf_aliases
        metric_post_asts.append((out_name, _remap_leaf_aliases(cm.post_ast, remap)))

    dim_infos = [_resolve_dim_spec(source, d, default_tbl) for d in (query.dimensions or [])]
    dim_names = [d[2] for d in dim_infos]

    # 3. Group leaves by (grain_table, ignore_all, ignore_dims)
    buckets: Dict[Tuple[str, bool, Tuple[str, ...]], List[LeafAggregate]] = {}
    for la in all_leaves:
        key = (la.table, la.ignore_all, la.ignore_dims)
        buckets.setdefault(key, []).append(la)

    stitched: Optional[pl.DataFrame] = None
    scalar_broadcasts: Dict[str, Any] = {}
    grains_used: List[str] = []

    for (grain_tbl, ignore_all, ignore_dims), bucket_leaves in buckets.items():
        if grain_tbl and grain_tbl not in grains_used:
            grains_used.append(grain_tbl)

        # Determine effective grouping dimensions for this bucket
        if ignore_all or not dim_infos:
            eff_dims: List[Tuple[str, str, str]] = []
        else:
            ignored_set = set(ignore_dims)
            eff_dims = [
                di for di in dim_infos
                if di[2] not in ignored_set and f"{di[0]}.{di[1]}" not in ignored_set and di[1] not in ignored_set
            ]

        # Build the minimal grain DataFrame (with filter pushdown & only needed columns)
        if is_model:
            req_cols: Dict[str, List[str]] = {}
            base_tbl = grain_tbl or default_tbl
            req_cols.setdefault(base_tbl, [])
            for la in bucket_leaves:
                if la.column and la.column not in req_cols[base_tbl]:
                    req_cols[base_tbl].append(la.column)
                for ct in _collect_condition_tables(la.condition_ast):
                    req_cols.setdefault(ct, [])
                _collect_condition_cols(la.condition_ast, req_cols, base_tbl)
            for dtbl, dcol, _dout in eff_dims:
                target_t = dtbl or base_tbl
                req_cols.setdefault(target_t, [])
                if dcol not in req_cols[target_t]:
                    req_cols[target_t].append(dcol)

            # Drop empty table lists for non-base tables; keep base_tbl all-cols if empty (e.g. COUNT_ROWS)
            clean_req = {t: cols for t, cols in req_cols.items() if cols}
            if base_tbl not in clean_req:
                # Ensure at least one column is projected from base_tbl
                bframe = source.get_frame(base_tbl)
                if bframe is not None and bframe.columns:
                    clean_req[base_tbl] = [bframe.columns[0]]

            eff_filters = None if ignore_all else query.filters
            if eff_filters and ignore_dims:
                # Strip filters on ignored dimensions
                eff_filters = {
                    t: [
                        sp for sp in specs
                        if str(sp.get("column") or "") not in ignore_dims
                        and f"{t}.{sp.get('column', '')}" not in ignore_dims
                    ]
                    for t, specs in eff_filters.items()
                }
                eff_filters = {t: specs for t, specs in eff_filters.items() if specs}

            grain_df = source.resolve_query_frame(
                base_tbl,
                required_columns=clean_req or None,
                filters=eff_filters or None,
                deduplicate_lookups=True,
                qualify_linked_columns=True,
            )

            def _resolve_col(t: str, c: str, _base=base_tbl, _cols=set(grain_df.columns)) -> str:
                if t and t != _base and f"{t}.{c}" in _cols:
                    return f"{t}.{c}"
                if c in _cols:
                    return c
                if t and f"{t}.{c}" in _cols:
                    return f"{t}.{c}"
                raise ValueError(f"Column '{t}.{c}' missing from resolved grain frame '{_base}'.")
        else:
            grain_df = _unwrap_frame(source)
            if query.filters and not ignore_all:
                from services.filter_service import apply_specs
                for _t, specs in query.filters.items():
                    if specs:
                        grain_df = apply_specs(grain_df, specs)

            def _resolve_col(t: str, c: str, _cols=set(grain_df.columns)) -> str:
                if c in _cols:
                    return c
                raise ValueError(f"Column '{c}' not found in dataset.")

        agg_exprs = [_leaf_to_polars_agg(la, _resolve_col) for la in bucket_leaves]

        if not eff_dims:
            # Scalar aggregation (KPI or ALL() grand total)
            if grain_df.height == 0:
                row_vals = {
                    la.alias: (0.0 if la.func in ("count", "count_rows", "n_unique") else None)
                    for la in bucket_leaves
                }
            else:
                agg_row = grain_df.select(agg_exprs)
                row_vals = {la.alias: agg_row[la.alias][0] for la in bucket_leaves}
            if not dim_names:
                # Pure scalar query (0 dimensions)
                scalar_broadcasts.update(row_vals)
            else:
                # Broadcast grand-total ALL() values onto every grouped row
                scalar_broadcasts.update(row_vals)
            continue

        # Grouped aggregation at this grain
        group_exprs = []
        group_out_names = []
        for dtbl, dcol, dout in eff_dims:
            actual_d = _resolve_col(dtbl, dcol)
            group_exprs.append(pl.col(actual_d).alias(dout))
            group_out_names.append(dout)

        grouped = grain_df.group_by(group_exprs, maintain_order=True).agg(agg_exprs)
        if stitched is None:
            stitched = grouped
        else:
            join_keys = [k for k in group_out_names if k in stitched.columns]
            if join_keys:
                stitched = stitched.join(grouped, on=join_keys, how="full", coalesce=True)
            else:
                stitched = stitched.join(grouped, how="cross")

    # 4. Assemble final frame & attach scalar/ALL broadcasts
    if stitched is None:
        # Pure scalar query (e.g. KPI card with 0 dimensions)
        stitched = pl.DataFrame({k: [v] for k, v in scalar_broadcasts.items()})
    elif scalar_broadcasts:
        stitched = stitched.with_columns([pl.lit(v).cast(pl.Float64).alias(k) for k, v in scalar_broadcasts.items()])

    # 5. Evaluate post-aggregation expressions for each Metric
    post_exprs = [_post_ast_to_polars(ast).alias(out_name) for out_name, ast in metric_post_asts]
    stitched = stitched.with_columns(post_exprs)

    metric_cols = [name for name, _ in metric_post_asts]
    final_cols = [c for c in dim_names + metric_cols if c in stitched.columns]
    result_df = stitched.select(final_cols)

    if query.sort_by and query.sort_by in result_df.columns:
        result_df = result_df.sort(query.sort_by, descending=bool(query.descending), nulls_last=True)
    if query.limit is not None and int(query.limit) > 0:
        result_df = result_df.head(int(query.limit))

    formats = {out_name: meta for out_name, _cm, meta in compiled_specs}
    return QueryResult(
        df=result_df,
        dimensions=dim_names,
        metric_columns=metric_cols,
        metric_formats=formats,
        grains_used=grains_used,
    )


def _collect_condition_cols(node: Optional[dict], req_cols: Dict[str, List[str]], fallback_table: str) -> None:
    if not isinstance(node, dict):
        return
    if node.get("op") == "col":
        t = str(node.get("table") or fallback_table)
        c = str(node.get("column") or "")
        if c:
            req_cols.setdefault(t, [])
            if c not in req_cols[t]:
                req_cols[t].append(c)
    for key in ("expr", "left", "right"):
        if isinstance(node.get(key), dict):
            _collect_condition_cols(node[key], req_cols, fallback_table)
    for a in (node.get("args") or []):
        if isinstance(a, dict):
            _collect_condition_cols(a, req_cols, fallback_table)


def evaluate_metric_scalar(
    source: Any,
    formula_or_spec: str | MetricSpec,
    *,
    catalog: Optional[SemanticCatalog] = None,
    filters: Optional[Dict[str, List[dict]]] = None,
    default_table: str = "",
) -> Any:
    """Evaluate a Metric as a single scalar value (for KPI cards)."""
    res = execute_semantic_query(
        source,
        AnalyticalQuery(
            dimensions=[],
            metrics=[formula_or_spec],
            filters=filters,
            default_table=default_table,
        ),
        catalog=catalog,
    )
    if res.df.height == 0 or not res.metric_columns:
        return None
    return res.df[res.metric_columns[0]][0]
