"""services/derived_table_service.py -- executive Derived / Calculated Tables.

Builds new tables from either a single imported dataset or multi-table
``RelationshipModel`` tables using lazy Polars pipelines and zero-``eval``
expressions. Supports 7 modes:

1. ``summarize``       -- Pre-filter -> pre-group row helpers -> Group By +
                          standard & conditional aggregations (COUNT_IF, SUM_IF,
                          AVG_IF, PCT_IF) -> chained post-agg formulas & table-
                          wide normalization (COL_MIN/MAX/AVG/SUM, PCT_OF_TOTAL,
                          MIN_MAX_SCALE, RANK) -> HAVING -> Sort/Top-N ->
                          Output column selection (hide intermediate helpers).
2. ``distinct``        -- Extract unique dimension/lookup table (VALUES/DISTINCT).
3. ``filter_project``  -- Filtered & computed subset (FILTER/SELECTCOLUMNS +
                          sequential calculated columns including RELATED()).
4. ``join``            -- Materialize a flat table across 2+ relational tables.
5. ``union``           -- Vertically append 2+ compatible model tables.
6. ``calendar``        -- Generate a rich Date/Calendar table (CALENDARAUTO).
7. ``sql``             -- Sandboxed read-only Polars SQLContext SELECT query.

All recipes are JSON-serializable dicts stored on ``ModelTable.derivation_recipe``
so derived tables persist cleanly in ``.lyt`` sessions and recompute in
topological dependency order whenever upstream source tables refresh.
"""
from __future__ import annotations

import logging
import re
from collections import deque
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import polars as pl
except Exception:  # pragma: no cover - optional in lightweight test envs
    pl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

VALID_DERIVED_MODES = (
    "summarize",
    "distinct",
    "filter_project",
    "join",
    "union",
    "calendar",
    "sql",
)

STANDARD_AGG_OPS = {
    "sum", "avg", "mean", "median", "min", "max",
    "count", "count_distinct", "stddev", "first", "last",
}
CONDITIONAL_AGG_OPS = {"count_if", "sum_if", "avg_if", "pct_if"}
ALL_AGG_OPS = STANDARD_AGG_OPS | CONDITIONAL_AGG_OPS

_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|COPY|"
    r"ATTACH|DETACH|PRAGMA|MERGE|GRANT|REVOKE|EXECUTE|EXEC|CALL|VACUUM)\b"
    r"|\bREPLACE\s+INTO\b",
    re.IGNORECASE,
)

_FORBIDDEN_SQL_FILE_FN_RE = re.compile(
    r"\b(READ_CSV_AUTO|READ_CSV|READ_PARQUET|READ_NDJSON_AUTO|READ_NDJSON|"
    r"READ_JSON_AUTO|READ_JSON|READ_IPC|READ_AVRO|READ_EXCEL|READ_XLSX|READ_TEXT|READ_BLOB|"
    r"ST_READ|PARQUET_SCAN|PARQUET_METADATA|PARQUET_SCHEMA|ICEBERG_SCAN|DELTA_SCAN|"
    r"SQLITE_SCAN|POSTGRES_SCAN|MYSQL_SCAN|SNIFF_CSV|"
    r"SCAN_CSV_AUTO|SCAN_CSV|SCAN_PARQUET|SCAN_NDJSON|SCAN_IPC|GLOB|INSTALL|LOAD)\b",
    re.IGNORECASE,
)

_SQL_STRING_OR_COMMENT_RE = re.compile(
    r"'(?:''|[^'])*'"
    r'|"(?:""|[^"])*"'
    r'|--[^\n]*|/\*.*?\*/',
    re.DOTALL,
)

# Table-wide / window helper macros supported inside post-aggregation formulas.
# Each macro is safely materialized as a temporary scalar/window column on the
# grouped DataFrame before handing the rewritten formula to expression_engine.
_TABLE_MACRO_RE = re.compile(
    r"\b(COL_MIN|COL_MAX|COL_AVG|COL_SUM|COL_MEDIAN|PCT_OF_TOTAL|"
    r"MIN_MAX_SCALE|RANK_DESC|RANK_ASC|RANK)\s*\(([^()]*)\)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Recipe Validation & Dependency Graph
# ---------------------------------------------------------------------------

def validate_derived_recipe(recipe: Optional[dict]) -> dict:
    """Validate and normalize a derived-table recipe dict."""
    if not isinstance(recipe, dict):
        raise ValueError("Derived table recipe must be a dictionary.")
    mode = str(recipe.get("mode") or "summarize").strip().lower()
    if mode not in VALID_DERIVED_MODES:
        raise ValueError(
            f"Unsupported derived table mode '{mode}'. "
            f"Expected one of: {', '.join(VALID_DERIVED_MODES)}."
        )
    out = dict(recipe)
    out["mode"] = mode

    if mode in ("summarize", "distinct", "filter_project"):
        if not str(out.get("source_table") or "").strip():
            raise ValueError(f"Mode '{mode}' requires a non-empty 'source_table'.")
    elif mode == "join":
        tables = [str(t).strip() for t in (out.get("tables") or []) if str(t).strip()]
        left_t = str(out.get("left_table") or out.get("source_table") or "").strip()
        right_t = str(out.get("right_table") or "").strip()
        if len(tables) < 2 and not (left_t and right_t) and not left_t:
            raise ValueError("Mode 'join' requires at least two tables or a base 'source_table'.")
    elif mode == "union":
        tables = [str(t).strip() for t in (out.get("tables") or []) if str(t).strip()]
        if len(tables) < 2:
            raise ValueError("Mode 'union' requires at least two source tables.")
    elif mode == "sql":
        sql_text = validate_readonly_sql(str(out.get("sql") or ""))
        out["sql"] = sql_text

    raw_limit = out.get("limit")
    if raw_limit not in (None, ""):
        if isinstance(raw_limit, bool):
            raise ValueError("Derived table 'limit' must be a positive integer.")
        try:
            lim_val = int(raw_limit)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Derived table 'limit' must be an integer, got {raw_limit!r}.") from exc
        if str(raw_limit).strip() != str(lim_val) and not isinstance(raw_limit, int):
            raise ValueError(f"Derived table 'limit' must be an integer, got {raw_limit!r}.")
        if lim_val < 0:
            raise ValueError("Derived table 'limit' cannot be negative.")
        out["limit"] = lim_val
    return out


def validate_readonly_sql(sql_text: str) -> str:
    """Ensure SQL query is a single read-only SELECT / WITH ... SELECT statement."""
    cleaned = str(sql_text or "").strip()
    if not cleaned:
        raise ValueError("SQL query cannot be empty.")
    # Strip trailing semicolon only; mask quoted string literals & comments before validation.
    body = cleaned.rstrip(";").strip()

    def _mask_token(m: re.Match) -> str:
        tok = m.group(0)
        if tok.startswith("'") or tok.startswith('"'):
            return "''"
        return " "

    sanitized = _SQL_STRING_OR_COMMENT_RE.sub(_mask_token, body).strip()
    if ";" in sanitized:
        raise ValueError("Only a single read-only SELECT statement is allowed (no embedded ';').")
    if not re.match(r"^(SELECT|WITH)\b", sanitized, re.IGNORECASE):
        raise ValueError("SQL query must start with SELECT or WITH (read-only queries only).")
    m = _FORBIDDEN_SQL_RE.search(sanitized)
    if m:
        kw = (m.group(1) or m.group(0)).strip().upper()
        raise ValueError(f"Disallowed SQL keyword '{kw}' in read-only query.")
    fm = _FORBIDDEN_SQL_FILE_FN_RE.search(sanitized)
    if fm:
        raise ValueError(
            f"External file-reading function '{fm.group(1).upper()}()' is disallowed in read-only SQL mode."
        )
    return body


_SQL_VALUE_PREDECESSORS = frozenset({
    "=", "==", "!=", "<>", "<", "<=", ">", ">=",
    "LIKE", "ILIKE", "NOT", "IN", "BETWEEN", "AND", "OR",
    "THEN", "ELSE", "WHEN", "CASE", "(",
})


def normalize_polars_sql(
    sql_text: str,
    known_identifiers: Optional[set] = None,
) -> str:
    """Normalize user-friendly SQL quirks into ANSI / Polars SQL safely.

    * Converts ``==`` outside strings/comments into ``=``.
    * Converts backtick identifiers (`` `col` ``) into double-quoted ``"col"``.
    * Converts double-quoted tokens (``"misc_net"``) into single-quoted string
      literals (``'misc_net'``) ONLY when the token is NOT a known table/column
      identifier, does NOT follow ``AS``, and appears in a value-expecting
      position (after ``=``, ``!=``, ``IN (``, ``LIKE``, ``THEN``, etc.).
    """
    known_low = {str(x).strip().lower() for x in (known_identifiers or ()) if str(x or "").strip()}
    s = str(sql_text or "")
    n = len(s)
    out: List[str] = []
    i = 0
    prev_tok = ""
    # Track whether an open parenthesis expects a value list (e.g. IN (...), VALUES (...))
    # so commas inside IN ("A", "B") allow string conversion without mutating SELECT a, "typo".
    paren_value_stack: List[bool] = []

    while i < n:
        ch = s[i]

        # Line comment: -- ...
        if ch == "-" and i + 1 < n and s[i + 1] == "-":
            end = s.find("\n", i)
            if end < 0:
                end = n
            out.append(s[i:end])
            i = end
            continue

        # Block comment: /* ... */
        if ch == "/" and i + 1 < n and s[i + 1] == "*":
            end = s.find("*/", i + 2)
            end = n if end < 0 else end + 2
            out.append(s[i:end])
            i = end
            continue

        # Single-quoted string literal: preserve verbatim (with '' escapes)
        if ch == "'":
            j = i + 1
            while j < n:
                if s[j] == "'":
                    if j + 1 < n and s[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(s[i:j])
            prev_tok = "LITERAL"
            i = j
            continue

        # Backtick identifier: `col` -> "col"
        if ch == "`":
            j = i + 1
            while j < n and s[j] != "`":
                j += 1
            ident = s[i + 1 : j].replace('"', '""')
            out.append(f'"{ident}"')
            prev_tok = "IDENT"
            i = j + 1 if j < n else n
            continue

        # Double-quoted token: keep as identifier if known or alias; else convert to 'literal' in value positions
        if ch == '"':
            j = i + 1
            while j < n:
                if s[j] == '"':
                    if j + 1 < n and s[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            raw_tok = s[i:j]
            inner = raw_tok[1:-1].replace('""', '"') if raw_tok.endswith('"') and len(raw_tok) >= 2 else raw_tok[1:]
            is_known = inner.strip().lower() in known_low
            is_alias = prev_tok == "AS"
            in_value_list = prev_tok == "," and bool(paren_value_stack and paren_value_stack[-1])
            if (not is_known) and (not is_alias) and (prev_tok in _SQL_VALUE_PREDECESSORS or in_value_list):
                escaped = inner.replace("'", "''")
                out.append(f"'{escaped}'")
                prev_tok = "LITERAL"
            else:
                out.append(raw_tok)
                prev_tok = "IDENT"
            i = j
            continue

        # Two-char operators (convert == -> =)
        two = s[i : i + 2]
        if two == "==":
            out.append("=")
            prev_tok = "="
            i += 2
            continue
        if two in ("!=", "<>", "<=", ">="):
            out.append(two)
            prev_tok = two
            i += 2
            continue

        # Single-char operators / delimiters
        if ch in ("=", "<", ">", "(", ")", ","):
            if ch == "(":
                paren_value_stack.append(prev_tok in ("IN", "VALUES"))
            elif ch == ")" and paren_value_stack:
                paren_value_stack.pop()
            out.append(ch)
            prev_tok = ch
            i += 1
            continue

        # Whitespace
        if ch.isspace():
            out.append(ch)
            i += 1
            continue

        # Word / number token
        if ch.isalnum() or ch == "_":
            j = i + 1
            while j < n and (s[j].isalnum() or s[j] == "_"):
                j += 1
            word = s[i:j]
            out.append(word)
            prev_tok = word.upper()
            i = j
            continue

        out.append(ch)
        prev_tok = ch
        i += 1

    return "".join(out)


def format_sql_error(exc: Exception) -> str:
    """Return a concise, human-readable SQL error without raw Polars query-plan dumps."""
    raw = str(exc or "").strip()
    if not raw:
        return "SQL query execution failed."
    # Strip Polars multi-line logical plan tracebacks
    for marker in ("Resolved plan until failure:", "---> FAILED HERE", "\n\n\t"):
        pos = raw.find(marker)
        if pos > 0:
            raw = raw[:pos].strip()
    first_line = " ".join(raw.splitlines()[:2]).strip()
    if len(first_line) > 260:
        first_line = first_line[:257].rstrip() + "..."
    return first_line


def extract_recipe_dependencies(recipe: Optional[dict]) -> List[str]:
    """Return deduplicated list of upstream table names referenced by *recipe*."""
    if not isinstance(recipe, dict):
        return []
    deps: List[str] = []

    def _add(name: Any) -> None:
        s = str(name or "").strip()
        if s and s not in deps:
            deps.append(s)

    _add(recipe.get("source_table"))
    _add(recipe.get("base_table"))
    _add(recipe.get("left_table"))
    _add(recipe.get("right_table"))
    for tbl in (recipe.get("tables") or []):
        _add(tbl)
    for ref in (recipe.get("related_columns") or []):
        if isinstance(ref, str) and "." in ref:
            _add(ref.split(".", 1)[0])
        elif isinstance(ref, dict):
            _add(ref.get("table"))
    for tbl in (recipe.get("referenced_tables") or []):
        _add(tbl)
    return deps


def topological_derived_order(model: Any) -> List[str]:
    """Return derived table names in dependency-safe recomputation order.

    Raises ``ValueError`` if derived tables form a dependency cycle.
    """
    tables = getattr(model, "tables", None) or {}
    derived_names = [
        name for name, meta in tables.items()
        if getattr(meta, "is_derived", False) and getattr(meta, "derivation_recipe", None)
    ]
    if not derived_names:
        return []

    derived_set = set(derived_names)
    in_deg: Dict[str, int] = {name: 0 for name in derived_names}
    children: Dict[str, List[str]] = {name: [] for name in derived_names}

    for name in derived_names:
        recipe = getattr(tables[name], "derivation_recipe", None) or {}
        deps = extract_recipe_dependencies(recipe)
        # Also detect table names referenced in SQL mode against known derived tables.
        if str(recipe.get("mode") or "").lower() == "sql":
            # Strip single-quoted string literals and SQL comments, but preserve
            # double-quoted identifiers (unquoted) so names like "Base Calc" stay detectable.
            def _unquote_ident(m):
                tok = m.group(0)
                if tok.startswith('"'):
                    return " " + tok[1:-1].replace('""', '"') + " "
                return " "
            sql_txt = _SQL_STRING_OR_COMMENT_RE.sub(_unquote_ident, str(recipe.get("sql") or ""))
            for candidate in derived_names:
                if candidate != name and re.search(rf"(?<!\w){re.escape(candidate)}(?!\w)", sql_txt):
                    if candidate not in deps:
                        deps.append(candidate)
        for dep in deps:
            if dep == name:
                raise ValueError(f"Derived table '{name}' cannot depend on itself.")
            if dep in derived_set:
                children[dep].append(name)
                in_deg[name] += 1

    queue = deque([n for n in derived_names if in_deg[n] == 0])
    ordered: List[str] = []
    while queue:
        cur = queue.popleft()
        ordered.append(cur)
        for nxt in children[cur]:
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                queue.append(nxt)

    if len(ordered) != len(derived_names):
        cycle_nodes = sorted(derived_set - set(ordered))
        raise ValueError(
            f"Cyclic dependency detected among derived tables: {', '.join(cycle_nodes)}."
        )
    return ordered


# ---------------------------------------------------------------------------
# Filter & Expression Helpers (Polars)
# ---------------------------------------------------------------------------

def _require_polars() -> None:
    if pl is None:
        raise RuntimeError("Polars is required to execute derived table recipes.")


def _coerce_df(frame: Any) -> "pl.DataFrame":
    _require_polars()
    if isinstance(frame, pl.LazyFrame):
        return frame.collect()
    if isinstance(frame, pl.DataFrame):
        return frame
    return pl.DataFrame(frame)


def _apply_filters(df: "pl.DataFrame", filters: Sequence[dict]) -> "pl.DataFrame":
    """Apply structured row filters to *df* safely."""
    if not filters:
        return df
    out = df
    for flt in filters:
        if not isinstance(flt, dict):
            continue
        col = str(flt.get("column") or "").strip()
        op = str(flt.get("op") or "==").strip().lower()
        val = flt.get("value")
        if not col or col not in out.columns:
            continue
        expr_col = pl.col(col)
        dtype = out.schema[col]
        is_num = dtype.is_numeric()
        is_str = dtype in (pl.String, pl.Utf8, pl.Categorical)

        def _cast_val(v: Any) -> Any:
            if v is None:
                return None
            if is_num and isinstance(v, str):
                try:
                    return float(v) if "." in v else int(v)
                except ValueError:
                    return v
            if is_str and not isinstance(v, str):
                return str(v)
            return v

        if op in ("is_null", "null", "empty"):
            cond = expr_col.is_null()
        elif op in ("is_not_null", "not_null", "non_empty"):
            cond = expr_col.is_not_null()
        elif op in ("==", "=", "eq"):
            cond = expr_col == _cast_val(val)
        elif op in ("!=", "<>", "ne"):
            cond = ~(expr_col == _cast_val(val)).fill_null(False)
        elif op in (">", "gt"):
            cond = expr_col > _cast_val(val)
        elif op in (">=", "gte"):
            cond = expr_col >= _cast_val(val)
        elif op in ("<", "lt"):
            cond = expr_col < _cast_val(val)
        elif op in ("<=", "lte"):
            cond = expr_col <= _cast_val(val)
        elif op in ("in", "one_of"):
            items = val if isinstance(val, (list, tuple, set)) else [
                s.strip() for s in str(val or "").split(",") if s.strip()
            ]
            items = [_cast_val(x) for x in items]
            cond = expr_col.is_in(items)
        elif op in ("not_in", "not_one_of"):
            items = val if isinstance(val, (list, tuple, set)) else [
                s.strip() for s in str(val or "").split(",") if s.strip()
            ]
            items = [_cast_val(x) for x in items]
            cond = ~expr_col.is_in(items).fill_null(False)
        elif op == "contains":
            cond = expr_col.cast(pl.String).str.to_lowercase().str.contains(
                str(val or "").lower(), literal=True
            )
        elif op == "not_contains":
            cond = ~expr_col.cast(pl.String).str.to_lowercase().str.contains(
                str(val or "").lower(), literal=True
            ).fill_null(False)
        elif op == "between":
            if isinstance(val, (list, tuple)) and len(val) >= 2:
                lo, hi = _cast_val(val[0]), _cast_val(val[1])
            else:
                parts = [s.strip() for s in str(val or "").split(",")]
                if len(parts) < 2:
                    continue
                lo, hi = _cast_val(parts[0]), _cast_val(parts[1])
            cond = (expr_col >= lo) & (expr_col <= hi)
        else:
            continue
        out = out.filter(cond.fill_null(False))
    return out


def _strip_brackets(name: str) -> str:
    s = name.strip()
    if len(s) >= 2 and ((s[0] == "[" and s[-1] == "]") or (s[0] == '"' and s[-1] == '"')):
        return s[1:-1].strip()
    return s


def _expand_table_macros(df: "pl.DataFrame", formula: str) -> Tuple["pl.DataFrame", str, List[str]]:
    """Materialize table-wide / window helper macros as temporary columns.

    Supports:
      - COL_MIN(col), COL_MAX(col), COL_AVG(col), COL_SUM(col), COL_MEDIAN(col)
      - PCT_OF_TOTAL(col)
      - MIN_MAX_SCALE(col) or MIN_MAX_SCALE(col, lo, hi)
      - RANK(col) / RANK_DESC(col) / RANK_ASC(col)
    """
    temp_cols: List[str] = []
    work = df
    counter = 0

    def _replace(match: re.Match) -> str:
        nonlocal work, counter
        fn = match.group(1).upper()
        raw_args = [a.strip() for a in match.group(2).split(",") if a.strip()]
        if not raw_args:
            raise ValueError(f"{fn}() requires a column name argument.")
        col_name = _strip_brackets(raw_args[0])
        if col_name not in work.columns:
            raise ValueError(f"{fn}(): column '{col_name}' not found in table.")
        tmp = f"__ly_macro_{counter}"
        counter += 1
        col_expr = pl.col(col_name).cast(pl.Float64, strict=False)

        if fn == "COL_MIN":
            expr = col_expr.min()
        elif fn == "COL_MAX":
            expr = col_expr.max()
        elif fn == "COL_AVG":
            expr = col_expr.mean()
        elif fn == "COL_SUM":
            expr = col_expr.sum()
        elif fn == "COL_MEDIAN":
            expr = col_expr.median()
        elif fn == "PCT_OF_TOTAL":
            denom = col_expr.sum()
            expr = pl.when(denom.abs() > 0).then((col_expr * 100.0) / denom).otherwise(0.0)
        elif fn == "MIN_MAX_SCALE":
            lo = float(raw_args[1]) if len(raw_args) >= 2 else 0.0
            hi = float(raw_args[2]) if len(raw_args) >= 3 else 100.0
            cmin = col_expr.min()
            cmax = col_expr.max()
            span = cmax - cmin
            expr = (
                pl.when(span.abs() > 0)
                .then(lo + ((col_expr - cmin) / span) * (hi - lo))
                .otherwise(lo)
            )
        elif fn in ("RANK", "RANK_DESC"):
            expr = col_expr.rank(method="dense", descending=True).cast(pl.Int64)
        elif fn == "RANK_ASC":
            expr = col_expr.rank(method="dense", descending=False).cast(pl.Int64)
        else:
            return match.group(0)

        work = work.with_columns(expr.alias(tmp))
        temp_cols.append(tmp)
        return tmp

    rewritten = _TABLE_MACRO_RE.sub(_replace, formula)
    return work, rewritten, temp_cols


def _apply_computed_columns(
    df: "pl.DataFrame",
    columns_spec: Sequence[dict],
    *,
    allow_table_macros: bool = False,
) -> "pl.DataFrame":
    """Evaluate sequential calculated columns using ``expression_engine``."""
    if not columns_spec:
        return df
    from services.expression_engine import compile_formula

    work = df
    for item in columns_spec:
        if not isinstance(item, dict):
            continue
        col_name = str(item.get("name") or "").strip()
        formula = str(item.get("formula") or "").strip()
        if not col_name or not formula:
            continue
        temp_cols: List[str] = []
        eval_df = work
        eval_formula = formula
        if allow_table_macros and _TABLE_MACRO_RE.search(formula):
            eval_df, eval_formula, temp_cols = _expand_table_macros(work, formula)
        expr, _refs, _meta = compile_formula(eval_formula, eval_df)
        eval_df = eval_df.with_columns(expr.alias(col_name))
        if temp_cols:
            eval_df = eval_df.drop(temp_cols)
        work = eval_df
    return work


def _resolve_base_with_related(
    model: Any,
    source_table: str,
    related_columns: Sequence[Any] = (),
) -> "pl.DataFrame":
    """Load *source_table* and optionally attach lookup columns via RelationshipModel."""
    if source_table not in getattr(model, "tables", {}):
        raise ValueError(f"Source table '{source_table}' not found in model.")
    base_df = _coerce_df(model.get_frame(source_table))
    if not related_columns:
        return base_df

    req_cols: Dict[str, List[str]] = {source_table: list(base_df.columns)}
    extra_aliases: List[Tuple[str, str]] = []
    for ref in related_columns:
        if isinstance(ref, str) and "." in ref:
            tbl, col = ref.split(".", 1)
            tbl, col = tbl.strip(), col.strip()
            alias = col
        elif isinstance(ref, dict):
            tbl = str(ref.get("table") or "").strip()
            col = str(ref.get("column") or "").strip()
            alias = str(ref.get("alias") or col).strip()
        else:
            continue
        if tbl and col and tbl != source_table and tbl in model.tables:
            req_cols.setdefault(tbl, [])
            if col not in req_cols[tbl]:
                req_cols[tbl].append(col)
            extra_aliases.append((f"{tbl}.{col}", alias))

    if len(req_cols) <= 1:
        return base_df

    resolved = model.resolve_query_frame(source_table, required_columns=req_cols)
    out = _coerce_df(resolved)
    rename_map: Dict[str, str] = {}
    for qual, alias in extra_aliases:
        if qual in out.columns and alias and alias not in out.columns:
            rename_map[qual] = alias
    if rename_map:
        out = out.rename(rename_map)
    return out


# ---------------------------------------------------------------------------
# Mode Executors
# ---------------------------------------------------------------------------

_SHORTHAND_COND_RE = re.compile(r"^\s*(>=|<=|!=|==|<>|>|<|=)\s*(.+)$")


def normalize_agg_condition(cond_formula: str, column: str = "") -> str:
    """Expand operator-only shorthand (e.g. ``>559``, ``= 'Berlin'``, ``>= 100``)
    against *column* into a valid boolean formula for ``compile_formula``.

    Full boolean expressions (e.g. ``sunshine_duration_s > 559 and city == 'Berlin'``)
    are returned unchanged.
    """
    raw = str(cond_formula or "").strip()
    if not raw:
        return ""
    m = _SHORTHAND_COND_RE.match(raw)
    if not m:
        return raw
    col = str(column or "").strip()
    if not col:
        raise ValueError(
            f"Shorthand condition '{raw}' requires a Column to be selected "
            "(or enter a full formula like 'col_name > 559')."
        )
    op, rhs = m.group(1), m.group(2).strip()
    if op == "=":
        op = "=="
    elif op == "<>":
        op = "!="
    lhs = col if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", col) else f"[{col}]"
    return f"{lhs} {op} {rhs}"


def _exec_summarize(model: Any, recipe: dict) -> "pl.DataFrame":
    from services.expression_engine import compile_formula

    source_table = str(recipe["source_table"]).strip()
    df = _resolve_base_with_related(
        model, source_table, recipe.get("related_columns") or ()
    )
    # 1. Pre-aggregation filters
    df = _apply_filters(df, recipe.get("filters") or ())
    # 2. Pre-aggregation row-level helper columns (optional)
    df = _apply_computed_columns(
        df, recipe.get("pre_columns") or (), allow_table_macros=False
    )

    group_by = [
        str(c).strip() for c in (recipe.get("group_by") or [])
        if str(c).strip() in df.columns
    ]
    aggs_spec = list(recipe.get("aggregations") or [])
    if not aggs_spec and not group_by:
        raise ValueError("Summarize requires at least one Group By column or Aggregation.")

    # Pre-compile conditional aggregation predicates into boolean helper columns
    # so Polars executes COUNT_IF / SUM_IF / AVG_IF / PCT_IF in one vectorized pass.
    agg_exprs: List[Any] = []
    for idx, spec in enumerate(aggs_spec):
        if not isinstance(spec, dict):
            continue
        op = str(spec.get("agg") or "sum").strip().lower()
        if op == "average":
            op = "avg"
        col = str(spec.get("column") or "").strip()
        out_name = str(spec.get("name") or "").strip()
        if not out_name:
            out_name = f"{op}_{col}" if col else f"{op}_{idx + 1}"

        if op in CONDITIONAL_AGG_OPS:
            cond_formula = normalize_agg_condition(str(spec.get("condition") or ""), col)
            if not cond_formula:
                raise ValueError(f"Conditional aggregation '{out_name}' ({op}) requires a condition formula.")
            cond_expr, _refs, _meta = compile_formula(cond_formula, df)
            cond_col = f"__ly_cond_{idx}"
            df = df.with_columns(cond_expr.cast(pl.Boolean, strict=False).fill_null(False).alias(cond_col))

            if op == "count_if":
                agg_exprs.append(pl.col(cond_col).cast(pl.Int64).sum().alias(out_name))
            elif op == "pct_if":
                agg_exprs.append(
                    (pl.col(cond_col).cast(pl.Float64).mean() * 100.0).alias(out_name)
                )
            elif op == "sum_if":
                if not col or col not in df.columns:
                    raise ValueError(f"sum_if '{out_name}' requires a valid column.")
                agg_exprs.append(
                    pl.when(pl.col(cond_col))
                    .then(pl.col(col).cast(pl.Float64, strict=False))
                    .otherwise(None)
                    .sum()
                    .alias(out_name)
                )
            elif op == "avg_if":
                if not col or col not in df.columns:
                    raise ValueError(f"avg_if '{out_name}' requires a valid column.")
                agg_exprs.append(
                    pl.when(pl.col(cond_col))
                    .then(pl.col(col).cast(pl.Float64, strict=False))
                    .otherwise(None)
                    .mean()
                    .alias(out_name)
                )
        elif op == "count":
            if col and col in df.columns:
                agg_exprs.append(pl.col(col).count().alias(out_name))
            else:
                agg_exprs.append(pl.len().alias(out_name))
        elif op == "count_distinct":
            if not col or col not in df.columns:
                raise ValueError(f"count_distinct '{out_name}' requires a valid column.")
            agg_exprs.append(pl.col(col).drop_nulls().n_unique().alias(out_name))
        elif op in ("sum", "avg", "mean", "median", "min", "max", "stddev", "first", "last"):
            if not col or col not in df.columns:
                raise ValueError(f"Aggregation '{out_name}' ({op}) requires a valid column.")
            c_expr = pl.col(col)
            if op in ("sum", "avg", "mean", "median", "stddev") and not df.schema[col].is_numeric():
                c_expr = c_expr.cast(pl.Float64, strict=False)
            if op == "sum":
                agg_exprs.append(c_expr.sum().alias(out_name))
            elif op in ("avg", "mean"):
                agg_exprs.append(c_expr.mean().alias(out_name))
            elif op == "median":
                agg_exprs.append(c_expr.median().alias(out_name))
            elif op == "min":
                agg_exprs.append(c_expr.min().alias(out_name))
            elif op == "max":
                agg_exprs.append(c_expr.max().alias(out_name))
            elif op == "stddev":
                agg_exprs.append(c_expr.std().alias(out_name))
            elif op == "first":
                agg_exprs.append(c_expr.first().alias(out_name))
            elif op == "last":
                agg_exprs.append(c_expr.last().alias(out_name))
        else:
            raise ValueError(f"Unsupported aggregation '{op}' for '{out_name}'.")

    # 3. Group By + Aggregate
    if group_by:
        if agg_exprs:
            grouped = df.group_by(group_by, maintain_order=True).agg(agg_exprs)
        else:
            grouped = df.select(group_by).unique(maintain_order=True)
    else:
        grouped = df.select(agg_exprs)

    # 4. Chained Post-Aggregation Calculated Columns (with table-wide macros!)
    grouped = _apply_computed_columns(
        grouped, recipe.get("post_columns") or (), allow_table_macros=True
    )

    # 5. Post-aggregation filter (HAVING)
    grouped = _apply_filters(grouped, recipe.get("post_filters") or ())

    # 6. Sort & Top-N
    sort_by = str(recipe.get("sort_by") or "").strip()
    if sort_by and sort_by in grouped.columns:
        grouped = grouped.sort(sort_by, descending=bool(recipe.get("sort_desc", False)))
    elif group_by and not sort_by:
        grouped = grouped.sort(group_by[0])

    limit = recipe.get("limit")
    if limit not in (None, "") and int(limit) > 0:
        grouped = grouped.head(int(limit))

    # 7. Output column selection (hide intermediate helper metrics) + optional rename
    out_cols = [str(c).strip() for c in (recipe.get("output_columns") or []) if str(c).strip() in grouped.columns]
    if out_cols:
        grouped = grouped.select(out_cols)
    rename_map = {
        str(k): str(v) for k, v in (recipe.get("rename_map") or {}).items()
        if str(k) in grouped.columns and str(v).strip()
    }
    if rename_map:
        grouped = grouped.rename(rename_map)
    return grouped


def _exec_distinct(model: Any, recipe: dict) -> "pl.DataFrame":
    source_table = str(recipe["source_table"]).strip()
    df = _coerce_df(model.get_frame(source_table))
    df = _apply_filters(df, recipe.get("filters") or ())
    cols = [str(c).strip() for c in (recipe.get("columns") or []) if str(c).strip() in df.columns]
    if not cols:
        raise ValueError("Distinct table requires at least one valid column.")
    key_col = cols[0]
    out = df.select(cols)
    if bool(recipe.get("drop_nulls", True)):
        out = out.filter(pl.col(key_col).is_not_null())
    if len(cols) == 1:
        out = out.unique(maintain_order=True)
    else:
        # Keep 1 row per unique key_col (first non-null attributes) or full-row distinct
        if bool(recipe.get("unique_on_first_column", True)):
            out = out.group_by(key_col, maintain_order=True).agg(
                [pl.col(c).drop_nulls().first().alias(c) for c in cols[1:]]
            )
        else:
            out = out.unique(maintain_order=True)
    sort_by = str(recipe.get("sort_by") or key_col).strip()
    if sort_by in out.columns:
        out = out.sort(sort_by, descending=bool(recipe.get("sort_desc", False)))
    limit = recipe.get("limit")
    if limit not in (None, "") and int(limit) > 0:
        out = out.head(int(limit))
    return out


def _exec_filter_project(model: Any, recipe: dict) -> "pl.DataFrame":
    source_table = str(recipe["source_table"]).strip()
    df = _resolve_base_with_related(
        model, source_table, recipe.get("related_columns") or ()
    )
    df = _apply_filters(df, recipe.get("filters") or ())
    df = _apply_computed_columns(
        df, recipe.get("computed_columns") or (), allow_table_macros=True
    )
    df = _apply_filters(df, recipe.get("post_filters") or ())
    sort_by = str(recipe.get("sort_by") or "").strip()
    if sort_by and sort_by in df.columns:
        df = df.sort(sort_by, descending=bool(recipe.get("sort_desc", False)))
    limit = recipe.get("limit")
    if limit not in (None, "") and int(limit) > 0:
        df = df.head(int(limit))
    out_cols = [str(c).strip() for c in (recipe.get("output_columns") or []) if str(c).strip() in df.columns]
    if out_cols:
        df = df.select(out_cols)
    rename_map = {
        str(k): str(v) for k, v in (recipe.get("rename_map") or {}).items()
        if str(k) in df.columns and str(v).strip()
    }
    if rename_map:
        df = df.rename(rename_map)
    return df


def _exec_join(model: Any, recipe: dict) -> "pl.DataFrame":
    # Supports either model-relationship join (resolve_query_frame) or explicit join keys.
    left_tbl = str(recipe.get("left_table") or recipe.get("source_table") or "").strip()
    right_tbl = str(recipe.get("right_table") or "").strip()
    tables = [str(t).strip() for t in (recipe.get("tables") or []) if str(t).strip()]
    if not left_tbl and tables:
        left_tbl = tables[0]
    if not right_tbl and len(tables) >= 2:
        right_tbl = tables[1]

    left_key = str(recipe.get("left_key") or "").strip()
    right_key = str(recipe.get("right_key") or "").strip()
    how = str(recipe.get("how") or "left").strip().lower()

    # If explicit keys were left blank, check for an active direct RelationshipModel link
    # so inner/full joins honor the user's chosen join type instead of defaulting to left.
    if (not left_key or not right_key) and left_tbl and right_tbl and how != "left":
        for rel in (getattr(model, "relationships", None) or []):
            if not getattr(rel, "active", True):
                continue
            if rel.from_table == left_tbl and rel.to_table == right_tbl:
                left_key = left_key or str(rel.from_col or "").strip()
                right_key = right_key or str(rel.to_col or "").strip()
                break
            if rel.from_table == right_tbl and rel.to_table == left_tbl:
                left_key = left_key or str(rel.to_col or "").strip()
                right_key = right_key or str(rel.from_col or "").strip()
                break

    if left_key and right_key and left_tbl in model.tables and right_tbl in model.tables:
        from services.dataset_composer import ComposeSource, compose_join
        fact_src = ComposeSource(name=left_tbl, frame=model.get_frame(left_tbl))
        join_cfg = {
            "dim_source": ComposeSource(name=right_tbl, frame=model.get_frame(right_tbl)),
            "dim_name": right_tbl,
            "fact_key": left_key,
            "dim_key": right_key,
            "join_type": how,
            "dedupe_dim": bool(recipe.get("dedupe_dim", False)),
        }
        res = compose_join(fact_src, [join_cfg])
        out = _coerce_df(res.df)
    else:
        # Use RelationshipModel active relationships
        req_cols: Dict[str, List[str]] = {}
        selected_refs = recipe.get("columns_by_table") or {}
        if isinstance(selected_refs, dict) and selected_refs:
            for tbl, cols in selected_refs.items():
                if tbl in model.tables:
                    req_cols[tbl] = list(cols)
        else:
            for tbl in (tables or [t for t in (left_tbl, right_tbl) if t]):
                if tbl in model.tables:
                    req_cols[tbl] = list(_coerce_df(model.get_frame(tbl)).columns)
        if not left_tbl or left_tbl not in model.tables:
            raise ValueError(f"Base table '{left_tbl}' not found in model.")
        out = _coerce_df(model.resolve_query_frame(left_tbl, required_columns=req_cols))

    out = _apply_filters(out, recipe.get("filters") or ())
    out = _apply_computed_columns(
        out, recipe.get("computed_columns") or (), allow_table_macros=True
    )
    sort_by = str(recipe.get("sort_by") or "").strip()
    if sort_by and sort_by in out.columns:
        out = out.sort(sort_by, descending=bool(recipe.get("sort_desc", False)))
    limit = recipe.get("limit")
    if limit not in (None, "") and int(limit) > 0:
        out = out.head(int(limit))
    out_cols = [str(c).strip() for c in (recipe.get("output_columns") or []) if str(c).strip() in out.columns]
    if out_cols:
        out = out.select(out_cols)
    return out


def _exec_union(model: Any, recipe: dict) -> "pl.DataFrame":
    from services.dataset_composer import ComposeSource, compose_union

    tables = [str(t).strip() for t in (recipe.get("tables") or []) if str(t).strip()]
    sources = []
    for tbl in tables:
        if tbl not in model.tables:
            raise ValueError(f"Union source table '{tbl}' not found in model.")
        sources.append(ComposeSource(name=tbl, frame=model.get_frame(tbl)))
    add_src = bool(recipe.get("add_source_column", False))
    src_col = str(recipe.get("source_column") or "_source_file") if add_src else None
    res = compose_union(sources, source_column=src_col)
    out = _coerce_df(res.df)
    out = _apply_filters(out, recipe.get("filters") or ())
    if bool(recipe.get("deduplicate", False)):
        out = out.unique(maintain_order=True)
    return out


def _exec_calendar(model: Any, recipe: dict) -> "pl.DataFrame":
    start_date = recipe.get("start_date") or None
    end_date = recipe.get("end_date") or None
    source_table = str(recipe.get("source_table") or "").strip()
    date_col = str(recipe.get("date_column") or "").strip()
    if (not start_date or not end_date) and source_table in model.tables and date_col:
        src = _coerce_df(model.get_frame(source_table))
        if date_col in src.columns:
            from services.relationship_model import _normalize_date_series_polars
            s = _normalize_date_series_polars(src[date_col]).drop_nulls()
            if len(s) > 0:
                mn = s.min()
                mx = s.max()
                start_date = start_date or str(mn)[:10]
                end_date = end_date or str(mx)[:10]
    cal_df = model.generate_calendar_table(
        table_name=str(recipe.get("table_name") or "Calendar"),
        start_date=start_date,
        end_date=end_date,
        register=False,
    )
    return _coerce_df(cal_df)


def _exec_sql_duckdb_fallback(
    registered_frames: Dict[str, Any], normalized_sql: str
) -> Optional["pl.DataFrame"]:
    """Execute read-only SQL in a sandboxed in-memory DuckDB instance when Polars SQL
    cannot handle duplicate-column ``SELECT *`` joins or extended ANSI JOIN syntax.
    """
    try:
        import duckdb  # noqa: F401
        from services import data_engine
    except Exception:
        return None
    sql_low = normalized_sql.lower()
    referenced = {
        k: v for k, v in registered_frames.items()
        if re.search(rf'(?<!\w){re.escape(str(k).lower())}(?!\w)', sql_low)
    }
    target_frames = referenced or registered_frames
    with data_engine.duckdb_connection(allow_external_access=False) as con:
        for tbl_name, frame in target_frames.items():
            try:
                con.register(tbl_name, frame)
            except Exception:
                con.register(tbl_name, _coerce_df(frame))
        rel = con.execute(normalized_sql)
        return _coerce_df(rel.pl())


def _exec_sql(model: Any, recipe: dict) -> "pl.DataFrame":
    _require_polars()
    sql_text = validate_readonly_sql(str(recipe.get("sql") or ""))
    ctx = pl.SQLContext()
    known_idents: set[str] = set()
    registered_frames: Dict[str, Any] = {}
    for tbl_name in model.tables:
        known_idents.add(str(tbl_name))
        frame = model.get_frame(tbl_name)
        if frame is not None:
            registered_frames[tbl_name] = frame
            lf = frame if isinstance(frame, pl.LazyFrame) else frame.lazy()
            ctx.register(tbl_name, lf)
            try:
                cols = lf.collect_schema().names() if hasattr(lf, "collect_schema") else list(frame.columns)
                for c in cols:
                    if str(c or "").strip():
                        known_idents.add(str(c))
            except Exception:
                pass
    normalized_sql = normalize_polars_sql(sql_text, known_identifiers=known_idents)
    try:
        result = ctx.execute(normalized_sql)
        return _coerce_df(result)
    except Exception as exc:
        # Fallback to sandboxed in-memory DuckDB for full ANSI JOIN / duplicate SELECT * support
        fb_err: Optional[str] = None
        try:
            fb_df = _exec_sql_duckdb_fallback(registered_frames, normalized_sql)
            if fb_df is not None:
                return fb_df
        except Exception as fb_exc:
            fb_err = format_sql_error(fb_exc)
        polars_msg = format_sql_error(exc)
        if fb_err and fb_err != polars_msg:
            raise ValueError(f"{polars_msg} (DuckDB fallback: {fb_err})") from exc
        raise ValueError(polars_msg) from exc


# ---------------------------------------------------------------------------
# Public API: Execute, Preview, Promote, Apply & Topological Recompute
# ---------------------------------------------------------------------------

def execute_derived_table(model: Any, recipe: dict) -> "pl.DataFrame":
    """Execute a validated derived-table *recipe* against *model* and return a Polars DataFrame."""
    _require_polars()
    clean = validate_derived_recipe(recipe)
    mode = clean["mode"]
    if mode == "summarize":
        return _exec_summarize(model, clean)
    if mode == "distinct":
        return _exec_distinct(model, clean)
    if mode == "filter_project":
        return _exec_filter_project(model, clean)
    if mode == "join":
        return _exec_join(model, clean)
    if mode == "union":
        return _exec_union(model, clean)
    if mode == "calendar":
        return _exec_calendar(model, clean)
    if mode == "sql":
        return _exec_sql(model, clean)
    raise ValueError(f"Unsupported derived table mode: {mode}")


def preview_derived_table(
    model: Any, recipe: dict, *, limit: int = 100
) -> Tuple["pl.DataFrame", int]:
    """Run *recipe* and return ``(preview_df, total_row_count)``."""
    full_df = execute_derived_table(model, recipe)
    total = full_df.height
    return (full_df.head(max(1, int(limit))) if total > limit else full_df), total


def promote_single_table_to_model(
    df: Any,
    table_name: str = "Dataset",
    *,
    source_path: str = "",
    sheet_name: Optional[str] = None,
    separator: Optional[str] = None,
    cloud_ref: Optional[dict] = None,
) -> Any:
    """Wrap a single dataset in a 1-table ``RelationshipModel`` so derived tables can coexist."""
    from services.relationship_model import RelationshipModel

    clean_name = re.sub(r"[^A-Za-z0-9_ ]+", "_", str(table_name or "Dataset")).strip() or "Dataset"
    model = RelationshipModel()
    model.add_table(
        clean_name,
        df,
        role="fact",
        source_path=str(source_path or ""),
        sheet_name=sheet_name,
        separator=separator,
        cloud_ref=dict(cloud_ref) if isinstance(cloud_ref, dict) else None,
    )
    model.default_table = clean_name
    return model


def unique_table_name(existing_names: Iterable[str], raw_name: str, default: str = "Table") -> str:
    """Return a sanitized, collision-free table name against *existing_names*."""
    base = re.sub(r"[^A-Za-z0-9_ ]+", "_", str(raw_name or default)).strip() or default
    existing_lower = {str(n).strip().lower() for n in (existing_names or ())}
    if base.lower() not in existing_lower:
        return base
    suffix = 2
    while f"{base}_{suffix}".lower() in existing_lower:
        suffix += 1
    return f"{base}_{suffix}"


def append_table_to_session_model(
    *,
    existing_model: Any,
    existing_df: Any,
    existing_table_name: str = "Dataset",
    existing_source_path: str = "",
    existing_sheet_name: Optional[str] = None,
    existing_cloud_ref: Optional[dict] = None,
    existing_semantic_catalog: Any = None,
    new_df: Any,
    new_table_name: str = "Table",
    new_source_path: str = "",
    new_sheet_name: Optional[str] = None,
    new_cloud_ref: Optional[dict] = None,
    new_role: str = "fact",
) -> Tuple[Any, str, bool]:
    """Append *new_df* as a standalone table in the active session's ``RelationshipModel``.

    If the session currently holds only a single DataFrame (``existing_model is None``),
    promotes it to a 1-table ``RelationshipModel`` first (carrying over any existing
    single-table ``SemanticCatalog`` metrics) and then registers the new table with a
    collision-free name.

    Returns ``(model, added_table_name, promoted_from_single)``.
    """
    promoted = False
    model = existing_model
    if model is None or not getattr(model, "tables", None):
        if existing_df is None:
            raise ValueError("Cannot append to an empty session.")
        model = promote_single_table_to_model(
            existing_df,
            table_name=existing_table_name or "Dataset",
            source_path=str(existing_source_path or ""),
            sheet_name=existing_sheet_name,
            cloud_ref=dict(existing_cloud_ref) if isinstance(existing_cloud_ref, dict) else None,
        )
        if existing_semantic_catalog is not None and hasattr(existing_semantic_catalog, "to_dict"):
            try:
                from services.semantic_model import SemanticCatalog

                cat_dict = existing_semantic_catalog.to_dict()
                if isinstance(cat_dict, dict) and cat_dict.get("metrics"):
                    model.semantic_catalog = SemanticCatalog.from_dict(cat_dict)
            except Exception:
                pass
        promoted = True

    added_name = unique_table_name(model.tables.keys(), new_table_name)
    model.add_table(
        added_name,
        new_df,
        role=new_role if new_role in ("fact", "dim") else "fact",
        source_path=str(new_source_path or ""),
        sheet_name=new_sheet_name,
        cloud_ref=dict(new_cloud_ref) if isinstance(new_cloud_ref, dict) else None,
    )
    return model, added_name, promoted


def apply_derived_table(
    model: Any,
    table_name: str,
    recipe: dict,
    *,
    role: str = "fact",
    auto_link: bool = False,
    link_column: Optional[str] = None,
) -> Tuple[Any, "pl.DataFrame", Optional[Any]]:
    """Materialize *recipe*, register/update *table_name* in *model*, and optionally auto-link."""
    from services.relationship_model import Relationship, _is_date_col_name

    clean_name = str(table_name or "").strip()
    if not clean_name:
        raise ValueError("Table name cannot be empty.")
    clean_recipe = validate_derived_recipe(recipe)
    out_df = execute_derived_table(model, clean_recipe)

    eff_role = "dim" if clean_recipe["mode"] == "calendar" else (role if role in ("fact", "dim") else "fact")
    meta = model.add_table(
        clean_name,
        out_df,
        role=eff_role,
        source_path="",
    )
    meta.is_derived = True
    meta.derivation_recipe = dict(clean_recipe)

    cal_date_col: Optional[str] = None
    if clean_recipe["mode"] == "calendar":
        cal_date_col = next(
            (str(c) for c in out_df.columns if str(c).strip().lower() == "date"),
            None,
        )
        if cal_date_col:
            try:
                model.mark_date_table(clean_name, cal_date_col)
            except Exception:
                pass
        for disp_c, ord_c in (
            ("Month", "MonthNum"),
            ("MonthShort", "MonthNum"),
            ("Quarter", "QuarterNum"),
            ("DayOfWeek", "DayNum"),
        ):
            if disp_c in out_df.columns and ord_c in out_df.columns:
                try:
                    model.set_sort_by(clean_name, disp_c, ord_c)
                except Exception:
                    pass

    created_rel = None
    if auto_link:
        src_tbl = str(clean_recipe.get("source_table") or "").strip()
        if clean_recipe["mode"] == "calendar" and cal_date_col:
            target_tables: List[str] = []
            if src_tbl and src_tbl in model.tables and src_tbl != clean_name:
                target_tables.append(src_tbl)
            for tname, tmeta in model.tables.items():
                if tname == clean_name or tname in target_tables:
                    continue
                if tmeta.role == "fact" or tname == getattr(model, "default_table", ""):
                    target_tables.append(tname)
            for ft in target_tables:
                if any(
                    (r.from_table == ft and r.to_table == clean_name)
                    or (r.from_table == clean_name and r.to_table == ft)
                    for r in model.relationships
                ):
                    continue
                ft_meta = model.tables.get(ft)
                ft_frame = model.get_frame(ft)
                ft_cols = list(ft_frame.columns) if ft_frame is not None else list(getattr(ft_meta, "columns", []) or [])
                ft_dtypes = getattr(ft_meta, "dtypes", {}) or {}
                fc = ""
                if ft == src_tbl and link_column and str(link_column).strip() in ft_cols:
                    fc = str(link_column).strip()
                elif ft == src_tbl and clean_recipe.get("date_column") and str(clean_recipe["date_column"]).strip() in ft_cols:
                    fc = str(clean_recipe["date_column"]).strip()
                else:
                    fc = next(
                        (str(c) for c in ft_cols if _is_date_col_name(str(c), ft_dtypes.get(str(c), ""))),
                        "",
                    )
                if fc:
                    rel = Relationship(
                        from_table=ft,
                        from_col=fc,
                        to_table=clean_name,
                        to_col=cal_date_col,
                        cardinality="N:1",
                        active=True,
                    )
                    model.add_relationship(rel)
                    if created_rel is None:
                        created_rel = rel
        elif src_tbl and src_tbl in model.tables and src_tbl != clean_name:
            src_df = _coerce_df(model.get_frame(src_tbl))
            cand_col = str(link_column or "").strip()
            if not cand_col:
                # Pick first group_by / distinct column that exists in both tables
                cands = list(clean_recipe.get("group_by") or []) + list(clean_recipe.get("columns") or [])
                cand_col = next(
                    (str(c) for c in cands if str(c) in out_df.columns and str(c) in src_df.columns),
                    "",
                )
            if cand_col and cand_col in out_df.columns and cand_col in src_df.columns:
                # Avoid duplicate relationship on the same pair of columns
                existing = [
                    r for r in model.relationships
                    if {
                        (r.from_table, r.from_col),
                        (r.to_table, r.to_col),
                    } == {(src_tbl, cand_col), (clean_name, cand_col)}
                ]
                if not existing:
                    created_rel = Relationship(
                        from_table=src_tbl,
                        from_col=cand_col,
                        to_table=clean_name,
                        to_col=cand_col,
                        cardinality="N:1",
                        active=True,
                    )
                    model.add_relationship(created_rel)
    return meta, out_df, created_rel


def recompute_derived_tables(model: Any) -> List[str]:
    """Recompute all derived tables in *model* in topological dependency order."""
    if model is None or not getattr(model, "tables", None):
        return []
    order = topological_derived_order(model)
    recomputed: List[str] = []
    for tbl_name in order:
        meta = model.tables.get(tbl_name)
        if meta is None or not meta.is_derived or not meta.derivation_recipe:
            continue
        out_df = execute_derived_table(model, meta.derivation_recipe)
        model.set_frame(tbl_name, out_df)
        recomputed.append(tbl_name)
    return recomputed
