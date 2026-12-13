"""backend/services/metric_engine.py -- Safe Metric AST parser, validator & DAG compiler.

Compiles dynamic, filter-context-aware Metric formulas (e.g.
``DIVIDE(COUNT_IF(Bank_Churn.Exited == 1), COUNT_DISTINCT(Customer.CustomerId))``,
``DIVIDE(SUM(Sales.Revenue), ALL(SUM(Sales.Revenue)))``, or composed metrics
``[Net Revenue] / [Total Orders]``) into:
1. A list of ``LeafAggregate`` definitions grouped by native table grain.
2. A pure post-aggregation AST combining those leaf results.
3. A JSON-serializable spec for offline HTML Web Worker evaluation.

Zero ``eval()`` or arbitrary Python execution is ever performed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from services.semantic_model import MetricSpec, SemanticCatalog


MAX_METRIC_FORMULA_LEN = 4096
MAX_METRIC_NODES = 256
MAX_METRIC_DEPTH = 24

AGGREGATE_FUNCTIONS = {
    "SUM": "sum",
    "AVG": "mean",
    "MEAN": "mean",
    "MIN": "min",
    "MAX": "max",
    "MEDIAN": "median",
    "COUNT": "count",
    "COUNT_ROWS": "count_rows",
    "COUNT_DISTINCT": "n_unique",
    "NUNIQUE": "n_unique",
    "SUM_IF": "sum_if",
    "AVG_IF": "mean_if",
    "MEAN_IF": "mean_if",
    "COUNT_IF": "count_if",
}

SCOPE_FUNCTIONS = {"FILTER", "ALL"}

POST_AGG_FUNCTIONS = {
    "DIVIDE", "IF", "COALESCE", "ABS", "ROUND", "CEIL", "FLOOR",
    "MIN", "MAX", "POWER", "SQRT", "AND", "OR", "NOT",
}

METRIC_FUNCTION_DOCS: Dict[str, str] = {
    "SUM": "SUM(col) — total of a numeric column",
    "AVG": "AVG(col) — average (mean) of a numeric column",
    "MEDIAN": "MEDIAN(col) — median value of a numeric column",
    "MIN": "MIN(col) — minimum value",
    "MAX": "MAX(col) — maximum value",
    "COUNT": "COUNT(col) — count of non-empty values",
    "COUNT_ROWS": "COUNT_ROWS(Table) — total row count",
    "COUNT_DISTINCT": "COUNT_DISTINCT(col) — count of unique values",
    "SUM_IF": "SUM_IF(col, condition) — conditional sum (e.g. SUM_IF(Balance, Exited == 1))",
    "AVG_IF": "AVG_IF(col, condition) — conditional average",
    "COUNT_IF": "COUNT_IF(condition) — count of rows matching condition",
    "DIVIDE": "DIVIDE(num, den, fallback=0) — safe division avoiding divide-by-zero",
    "FILTER": "FILTER(expr, condition) — evaluate an aggregate under an extra filter",
    "ALL": "ALL(expr) — ignore chart grouping for % of Total calculations",
    "IF": "IF(cond, then_val, else_val) — conditional post-aggregation value",
    "ROUND": "ROUND(x, decimals=2) — round numeric result",
    "ABS": "ABS(x) — absolute value",
    "COALESCE": "COALESCE(a, b) — first non-null value",
}


class MetricSyntaxError(ValueError):
    """Raised when a Metric formula has invalid syntax, unknown columns, or cycles."""


@dataclass(frozen=True)
class LeafAggregate:
    """One grain-scoped leaf aggregation to execute on a single native table."""

    alias: str
    func: str                                   # sum | mean | min | max | median | count | count_rows | n_unique
    table: str                                  # canonical table name ("" for single-table mode)
    column: Optional[str]                       # raw column name on `table` (None for count_rows)
    condition_ast: Optional[dict] = None        # optional row-level filter AST (from SUM_IF/COUNT_IF/FILTER)
    ignore_all: bool = False                    # True when wrapped in ALL(expr)
    ignore_dims: Tuple[str, ...] = ()           # specific dims ignored in ALL(expr, dim1, ...)

    def to_js_dict(self) -> dict:
        """Serialize for offline HTML Web Worker evaluation."""
        return {
            "alias": self.alias,
            "func": self.func,
            "table": self.table,
            "column": self.column,
            "condition": self.condition_ast,
            "ignore_all": self.ignore_all,
            "ignore_dims": list(self.ignore_dims),
        }


@dataclass
class CompiledMetric:
    """Executable representation of a Metric formula."""

    name: str
    formula: str
    leaf_aggs: List[LeafAggregate]
    post_ast: dict
    referenced_tables: Set[str] = field(default_factory=set)
    referenced_metrics: List[str] = field(default_factory=list)

    @property
    def leaves(self) -> List[LeafAggregate]:
        return self.leaf_aggs

    @property
    def grain_tables(self) -> Set[str]:
        return set(self.referenced_tables)

    def to_js_spec(self, metric_id: str = "", format_type: str = "auto") -> dict:
        """Export a compact JSON spec for ``lytrize_live_filter.js``."""
        return {
            "id": metric_id,
            "name": self.name,
            "formula": self.formula,
            "format_type": format_type,
            "leaves": [la.to_js_dict() for la in self.leaf_aggs],
            "post_ast": self.post_ast,
            "tables": sorted(t for t in self.referenced_tables if t),
        }


# ---------------------------------------------------------------------------
# Tokenizer & Recursive-Descent Parser
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(
    r"""
    (?P<WS>\s+)
    | (?P<NUM>(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?)
    | (?P<STR>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")
    | (?P<BT>`[^`]+`)
    | (?P<BRACKET>\[[^\]]+\])
    | (?P<OP>==|!=|<>|<=|>=|&&|\|\||[+\-*/(),.<>=!])
    | (?P<IDENT>[A-Za-z_][A-Za-z0-9_ ]*?)
      (?=\s*(?:==|!=|<>|<=|>=|&&|\|\||[+\-*/(),.<>=!]|$))
    """,
    re.VERBOSE,
)

# Simpler strict identifier token when followed immediately by whitespace or symbols
_SIMPLE_TOKEN_RE = re.compile(
    r"""
    (?P<WS>\s+)
    | (?P<NUM>(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?)
    | (?P<STR>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")
    | (?P<BT>`[^`]+`)
    | (?P<BRACKET>\[[^\]]+\])
    | (?P<OP>==|!=|<>|<=|>=|&&|\|\||[+\-*/(),.<>=!])
    | (?P<IDENT>[A-Za-z_][A-Za-z0-9_]*)
    """,
    re.VERBOSE,
)


def _tokenize(formula: str) -> List[Tuple[str, str]]:
    """Tokenize *formula* into ``(kind, text)`` pairs."""
    if not isinstance(formula, str) or not formula.strip():
        raise MetricSyntaxError("Metric formula cannot be empty.")
    if len(formula) > MAX_METRIC_FORMULA_LEN:
        raise MetricSyntaxError(f"Formula exceeds maximum length ({MAX_METRIC_FORMULA_LEN} chars).")
    tokens: List[Tuple[str, str]] = []
    pos = 0
    n = len(formula)
    while pos < n:
        m = _SIMPLE_TOKEN_RE.match(formula, pos)
        if not m:
            snippet = formula[pos:pos + 20]
            raise MetricSyntaxError(f"Unexpected character near '{snippet}'.")
        kind = m.lastgroup
        text = m.group(0)
        pos = m.end()
        if kind == "WS":
            continue
        tokens.append((kind, text))
    tokens.append(("EOF", ""))
    return tokens


class _Parser:
    """Recursive-descent parser producing a clean JSON-serializable AST."""

    def __init__(self, tokens: List[Tuple[str, str]]) -> None:
        self.tokens = tokens
        self.pos = 0
        self.nodes = 0

    def _peek(self, offset: int = 0) -> Tuple[str, str]:
        idx = self.pos + offset
        return self.tokens[idx] if idx < len(self.tokens) else ("EOF", "")

    def _eat(self, expected_kind: Optional[str] = None, expected_text: Optional[str] = None) -> Tuple[str, str]:
        tok = self._peek()
        if expected_kind and tok[0] != expected_kind:
            raise MetricSyntaxError(f"Expected {expected_kind}, got '{tok[1]}'.")
        if expected_text and tok[1] != expected_text:
            raise MetricSyntaxError(f"Expected '{expected_text}', got '{tok[1]}'.")
        self.pos += 1
        return tok

    def _node(self, payload: dict) -> dict:
        self.nodes += 1
        if self.nodes > MAX_METRIC_NODES:
            raise MetricSyntaxError(f"Formula is too complex (exceeds {MAX_METRIC_NODES} nodes).")
        return payload

    def parse(self) -> dict:
        ast = self._parse_or(0)
        if self._peek()[0] != "EOF":
            raise MetricSyntaxError(f"Unexpected token '{self._peek()[1]}' at end of formula.")
        return ast

    def _parse_or(self, depth: int) -> dict:
        if depth > MAX_METRIC_DEPTH:
            raise MetricSyntaxError("Formula nesting is too deep.")
        left = self._parse_and(depth + 1)
        while self._peek()[1] == "||" or (self._peek()[0] == "IDENT" and self._peek()[1].upper() == "OR"):
            self._eat()
            right = self._parse_and(depth + 1)
            left = self._node({"op": "logic", "func": "or", "args": [left, right]})
        return left

    def _parse_and(self, depth: int) -> dict:
        left = self._parse_cmp(depth + 1)
        while self._peek()[1] == "&&" or (self._peek()[0] == "IDENT" and self._peek()[1].upper() == "AND"):
            self._eat()
            right = self._parse_cmp(depth + 1)
            left = self._node({"op": "logic", "func": "and", "args": [left, right]})
        return left

    def _parse_cmp(self, depth: int) -> dict:
        left = self._parse_add(depth + 1)
        while self._peek()[0] == "OP" and self._peek()[1] in ("==", "!=", "<>", "<=", ">=", "<", ">", "="):
            op = self._eat()[1]
            if op == "=":
                op = "=="
            elif op == "<>":
                op = "!="
            right = self._parse_add(depth + 1)
            left = self._node({"op": "cmp", "cmp": op, "left": left, "right": right})
        return left

    def _parse_add(self, depth: int) -> dict:
        left = self._parse_mul(depth + 1)
        while self._peek()[0] == "OP" and self._peek()[1] in ("+", "-"):
            op = self._eat()[1]
            right = self._parse_mul(depth + 1)
            left = self._node({"op": "bin", "arith": op, "left": left, "right": right})
        return left

    def _parse_mul(self, depth: int) -> dict:
        left = self._parse_unary(depth + 1)
        while self._peek()[0] == "OP" and self._peek()[1] in ("*", "/"):
            op = self._eat()[1]
            right = self._parse_unary(depth + 1)
            left = self._node({"op": "bin", "arith": op, "left": left, "right": right})
        return left

    def _parse_unary(self, depth: int) -> dict:
        kind, text = self._peek()
        if kind == "OP" and text in ("-", "+"):
            self._eat()
            val = self._parse_unary(depth + 1)
            return self._node({"op": "neg", "expr": val}) if text == "-" else val
        if (kind == "OP" and text == "!") or (kind == "IDENT" and text.upper() == "NOT" and self._peek(1)[1] != "("):
            self._eat()
            val = self._parse_unary(depth + 1)
            return self._node({"op": "not", "expr": val})
        return self._parse_primary(depth + 1)

    def _parse_primary(self, depth: int) -> dict:
        kind, text = self._peek()
        if kind == "OP" and text == "(":
            self._eat("OP", "(")
            inner = self._parse_or(depth + 1)
            self._eat("OP", ")")
            return inner
        if kind == "NUM":
            self._eat()
            val = float(text) if ("." in text or "e" in text.lower()) else int(text)
            return self._node({"op": "lit", "value": val})
        if kind == "STR":
            self._eat()
            inner = text[1:-1].replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\")
            return self._node({"op": "lit", "value": inner})
        if kind == "BT":
            self._eat()
            raw = text[1:-1].strip()
            if self._peek() == ("OP", "."):
                self._eat("OP", ".")
                nxt_kind, nxt_text = self._peek()
                if nxt_kind == "IDENT":
                    self._eat("IDENT")
                    raw = f"{raw}.{nxt_text}"
                elif nxt_kind == "BT":
                    self._eat("BT")
                    raw = f"{raw}.{nxt_text[1:-1].strip()}"
            return self._node({"op": "ref", "raw": raw, "quoted": True})
        if kind == "BRACKET":
            self._eat()
            first = text[1:-1].strip()
            # Support [Table].[Column] syntax as well as [Metric Name]
            if self._peek()[1] == "." and self._peek(1)[0] == "BRACKET":
                self._eat("OP", ".")
                second = self._eat("BRACKET")[1][1:-1].strip()
                return self._node({"op": "ref", "raw": f"{first}.{second}", "quoted": True})
            return self._node({"op": "bracket", "name": first})
        if kind == "IDENT":
            upper = text.upper()
            if upper == "TRUE" and self._peek(1)[1] != "(":
                self._eat()
                return self._node({"op": "lit", "value": True})
            if upper == "FALSE" and self._peek(1)[1] != "(":
                self._eat()
                return self._node({"op": "lit", "value": False})
            if upper == "NULL" and self._peek(1)[1] != "(":
                self._eat()
                return self._node({"op": "lit", "value": None})
            # Function call: IDENT(...)
            if self._peek(1) == ("OP", "("):
                fn_name = self._eat("IDENT")[1].upper()
                self._eat("OP", "(")
                args: List[dict] = []
                if self._peek() != ("OP", ")"):
                    args.append(self._parse_or(depth + 1))
                    while self._peek() == ("OP", ","):
                        self._eat("OP", ",")
                        args.append(self._parse_or(depth + 1))
                self._eat("OP", ")")
                return self._node({"op": "call", "func": fn_name, "args": args})
            # Bare or dotted column reference: Table.Col or Col
            parts = [self._eat("IDENT")[1]]
            while self._peek() == ("OP", "."):
                self._eat("OP", ".")
                nxt_kind, nxt_txt = self._peek()
                if nxt_kind == "IDENT":
                    parts.append(self._eat("IDENT")[1])
                elif nxt_kind == "BT":
                    parts.append(self._eat("BT")[1][1:-1].strip())
                elif nxt_kind == "BRACKET":
                    parts.append(self._eat("BRACKET")[1][1:-1].strip())
                else:
                    raise MetricSyntaxError(f"Expected column name after '{'.'.join(parts)}.'")
            return self._node({"op": "ref", "raw": ".".join(parts), "quoted": False})
        raise MetricSyntaxError(f"Unexpected token '{text}' in metric formula.")


# ---------------------------------------------------------------------------
# Schema / Column Resolution & Compilation
# ---------------------------------------------------------------------------

def has_aggregate_syntax(formula: str) -> bool:
    """Return True if *formula* contains Metric aggregate functions or ``[Metric]`` refs."""
    if not isinstance(formula, str) or not formula.strip():
        return False
    upper = formula.upper()
    if any(re.search(rf"\b{fn}\s*\(", upper) for fn in list(AGGREGATE_FUNCTIONS) + list(SCOPE_FUNCTIONS) + ["DIVIDE"]):
        return True
    if re.search(r"\[[^\]]+\]", formula):
        return True
    return False


def _build_schema_index(
    model_or_columns: Any,
    default_table: str = "",
) -> Tuple[Dict[str, Set[str]], Dict[str, str], str]:
    """Return ``(table_to_cols, alias_to_table, default_table)`` from a RelationshipModel, DataFrame, or column list."""
    table_cols: Dict[str, Set[str]] = {}
    alias_map: Dict[str, str] = {}
    resolved_default = str(default_table or "")

    # RelationshipModel duck-typing (avoids circular import)
    if hasattr(model_or_columns, "tables") and isinstance(getattr(model_or_columns, "tables"), dict):
        for tname, meta in model_or_columns.tables.items():
            cols = set(str(c) for c in (getattr(meta, "columns", None) or []))
            if not cols and hasattr(model_or_columns, "get_frame"):
                try:
                    fr = model_or_columns.get_frame(tname)
                    if fr is not None:
                        cols = set(str(c) for c in fr.columns)
                except Exception:
                    pass
            table_cols[str(tname)] = cols
            alias_map[str(tname).lower()] = str(tname)
            disp = str(getattr(meta, "display_name", "") or "").strip()
            if disp:
                alias_map[disp.lower()] = str(tname)
        if not resolved_default:
            resolved_default = str(getattr(model_or_columns, "default_table", "") or "")
        return table_cols, alias_map, resolved_default

    # Polars / pandas DataFrame or PolarsDataset
    if hasattr(model_or_columns, "columns"):
        cols = set(str(c) for c in model_or_columns.columns)
        table_cols[""] = cols
        return table_cols, alias_map, ""

    # Dict mapping table_name -> list[col]
    if isinstance(model_or_columns, dict):
        for tname, cols in model_or_columns.items():
            tn = str(tname)
            table_cols[tn] = set(str(c) for c in (cols or []))
            if tn:
                alias_map[tn.lower()] = tn
        if not resolved_default and table_cols:
            resolved_default = next(iter(table_cols))
        return table_cols, alias_map, resolved_default

    # Plain sequence of column names
    if isinstance(model_or_columns, (list, tuple, set)):
        table_cols[""] = set(str(c) for c in model_or_columns)
        return table_cols, alias_map, ""

    return table_cols, alias_map, resolved_default


def _resolve_table_column(
    raw: str,
    table_cols: Dict[str, Set[str]],
    alias_map: Dict[str, str],
    default_table: str,
) -> Tuple[str, str]:
    """Resolve *raw* (e.g. ``Table.Col`` or ``Col``) into ``(canonical_table, col_name)``."""
    raw = str(raw or "").strip()
    if not raw:
        raise MetricSyntaxError("Empty column reference.")

    # Single-table mode
    if "" in table_cols and len(table_cols) == 1:
        cols = table_cols[""]
        if raw in cols:
            return ("", raw)
        # Case-insensitive fallback
        low = raw.lower()
        for c in cols:
            if c.lower() == low:
                return ("", c)
        raise MetricSyntaxError(f"Unknown column '{raw}'.")

    # 1. Exact qualified Table.Column match (supporting aliases)
    if "." in raw:
        left, right = raw.split(".", 1)
        canon_tbl = alias_map.get(left.strip().lower())
        if canon_tbl and canon_tbl in table_cols:
            cols = table_cols[canon_tbl]
            if right in cols:
                return (canon_tbl, right)
            low_r = right.lower()
            for c in cols:
                if c.lower() == low_r:
                    return (canon_tbl, c)
            raise MetricSyntaxError(f"Column '{right}' not found in table '{canon_tbl}'.")

    # 2. Bare column: check default_table first, then unique match across all tables
    if default_table and default_table in table_cols:
        if raw in table_cols[default_table]:
            return (default_table, raw)
        low = raw.lower()
        for c in table_cols[default_table]:
            if c.lower() == low:
                return (default_table, c)

    matches: List[Tuple[str, str]] = []
    low = raw.lower()
    for tname, cols in table_cols.items():
        if raw in cols:
            matches.append((tname, raw))
        else:
            for c in cols:
                if c.lower() == low:
                    matches.append((tname, c))
                    break

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        tbls = ", ".join(t for t, _ in matches)
        raise MetricSyntaxError(
            f"Column '{raw}' exists in multiple tables ({tbls}). "
            f"Qualify it as TableName.{raw}."
        )
    raise MetricSyntaxError(f"Unknown column '{raw}'.")


def _resolve_table_only(
    raw: str,
    table_cols: Dict[str, Set[str]],
    alias_map: Dict[str, str],
    default_table: str,
) -> str:
    """Resolve a table name or alias for ``COUNT_ROWS(Table)``."""
    r = str(raw or "").strip()
    if not r:
        return default_table
    if "" in table_cols and len(table_cols) == 1:
        return ""
    canon = alias_map.get(r.lower())
    if canon and canon in table_cols:
        return canon
    raise MetricSyntaxError(f"Unknown table '{r}'.")


def _rewrite_condition_ast(
    node: dict,
    grain_table: str,
    table_cols: Dict[str, Set[str]],
    alias_map: Dict[str, str],
    default_table: str,
) -> dict:
    """Validate and resolve column references inside a row-level condition AST."""
    op = node.get("op")
    if op == "lit":
        return node
    if op == "ref":
        tbl, col = _resolve_table_column(node["raw"], table_cols, alias_map, grain_table or default_table)
        return {"op": "col", "table": tbl, "column": col}
    if op == "bracket":
        tbl, col = _resolve_table_column(node["name"], table_cols, alias_map, grain_table or default_table)
        return {"op": "col", "table": tbl, "column": col}
    if op == "cmp":
        return {
            "op": "cmp",
            "cmp": node["cmp"],
            "left": _rewrite_condition_ast(node["left"], grain_table, table_cols, alias_map, default_table),
            "right": _rewrite_condition_ast(node["right"], grain_table, table_cols, alias_map, default_table),
        }
    if op == "logic":
        return {
            "op": "logic",
            "func": node["func"],
            "args": [_rewrite_condition_ast(a, grain_table, table_cols, alias_map, default_table) for a in node["args"]],
        }
    if op == "not":
        return {"op": "not", "expr": _rewrite_condition_ast(node["expr"], grain_table, table_cols, alias_map, default_table)}
    if op == "bin":
        return {
            "op": "bin",
            "arith": node["arith"],
            "left": _rewrite_condition_ast(node["left"], grain_table, table_cols, alias_map, default_table),
            "right": _rewrite_condition_ast(node["right"], grain_table, table_cols, alias_map, default_table),
        }
    if op == "neg":
        return {"op": "neg", "expr": _rewrite_condition_ast(node["expr"], grain_table, table_cols, alias_map, default_table)}
    raise MetricSyntaxError(f"Unsupported expression '{op}' inside filter condition.")


def _and_conditions(c1: Optional[dict], c2: Optional[dict]) -> Optional[dict]:
    if c1 is None:
        return c2
    if c2 is None:
        return c1
    return {"op": "logic", "func": "and", "args": [c1, c2]}


def compile_metric(
    formula_or_spec: str | MetricSpec,
    model_or_columns: Any = None,
    *,
    catalog: Optional[SemanticCatalog] = None,
    default_table: str = "",
    name: str = "",
    table_columns: Optional[Dict[str, Sequence[str]]] = None,
    table_aliases: Optional[Dict[str, str]] = None,
    metric_id: str = "",
    metric_name: str = "",
    _stack: Optional[Tuple[str, ...]] = None,
) -> CompiledMetric:
    """Parse, validate, and compile a Metric formula into leaf aggregates + post-agg AST."""
    if isinstance(formula_or_spec, MetricSpec):
        formula = formula_or_spec.formula
        resolved_name = name or metric_name or formula_or_spec.name
        tbl_hint = default_table or formula_or_spec.table_hint
    else:
        formula = str(formula_or_spec or "").strip()
        resolved_name = name or metric_name or formula
        tbl_hint = default_table
    metric_name = resolved_name

    schema_src = model_or_columns if model_or_columns is not None else table_columns
    table_cols, alias_map, resolved_default = _build_schema_index(schema_src, tbl_hint)
    if table_aliases:
        for disp, canon in table_aliases.items():
            if str(disp).strip() and str(canon).strip():
                alias_map[str(disp).strip().lower()] = str(canon).strip()
    tokens = _tokenize(formula)
    raw_ast = _Parser(tokens).parse()

    leaves: List[LeafAggregate] = []
    ref_tables: Set[str] = set()
    ref_metrics: List[str] = []
    call_stack = _stack or ((metric_name.lower(),) if metric_name else ())

    def _add_leaf(
        func: str,
        table: str,
        column: Optional[str],
        cond: Optional[dict],
        ignore_all: bool,
        ignore_dims: Tuple[str, ...],
    ) -> dict:
        alias = f"__leaf_{len(leaves)}"
        leaves.append(
            LeafAggregate(
                alias=alias,
                func=func,
                table=table,
                column=column,
                condition_ast=cond,
                ignore_all=ignore_all,
                ignore_dims=ignore_dims,
            )
        )
        if table:
            ref_tables.add(table)
        return {"op": "leaf", "alias": alias}

    def _compile_node(
        node: dict,
        *,
        extra_cond: Optional[dict] = None,
        ignore_all: bool = False,
        ignore_dims: Tuple[str, ...] = (),
    ) -> dict:
        op = node.get("op")
        if op == "lit":
            return node

        if op == "bracket":
            # Resolve [Metric Name] first; if not a saved metric, try column name
            bname = node["name"]
            if catalog is not None:
                sub_metric = catalog.get_by_name(bname)
                if sub_metric is not None:
                    key = sub_metric.name.strip().lower()
                    if key in call_stack:
                        cycle = " -> ".join(list(call_stack) + [key])
                        raise MetricSyntaxError(f"Circular metric dependency detected: {cycle}")
                    if sub_metric.name not in ref_metrics:
                        ref_metrics.append(sub_metric.name)
                    sub_compiled = compile_metric(
                        sub_metric,
                        schema_src,
                        catalog=catalog,
                        default_table=resolved_default,
                        table_aliases=table_aliases,
                        _stack=call_stack + (key,),
                    )
                    # Re-alias sub-metric leaves cleanly into current metric
                    remap: Dict[str, str] = {}
                    for sla in sub_compiled.leaf_aggs:
                        merged_cond = _and_conditions(sla.condition_ast, extra_cond)
                        merged_dims = tuple(sorted(set(sla.ignore_dims) | set(ignore_dims)))
                        ref_node = _add_leaf(
                            sla.func,
                            sla.table,
                            sla.column,
                            merged_cond,
                            sla.ignore_all or ignore_all,
                            merged_dims,
                        )
                        remap[sla.alias] = ref_node["alias"]
                    for rm in sub_compiled.referenced_metrics:
                        if rm not in ref_metrics:
                            ref_metrics.append(rm)
                    return _remap_leaf_aliases(sub_compiled.post_ast, remap)
            raise MetricSyntaxError(
                f"Metric '[{bname}]' not found. Define it in Metrics first, "
                f"or wrap raw column names in an aggregate like SUM(`{bname}`)."
            )

        if op == "ref":
            raise MetricSyntaxError(
                f"Column '{node['raw']}' must be wrapped in an aggregate function "
                f"(for example SUM({node['raw']}), AVG({node['raw']}), or COUNT({node['raw']}))."
            )

        if op == "neg":
            return {"op": "neg", "expr": _compile_node(node["expr"], extra_cond=extra_cond, ignore_all=ignore_all, ignore_dims=ignore_dims)}
        if op == "not":
            return {"op": "not", "expr": _compile_node(node["expr"], extra_cond=extra_cond, ignore_all=ignore_all, ignore_dims=ignore_dims)}
        if op == "bin":
            return {
                "op": "bin",
                "arith": node["arith"],
                "left": _compile_node(node["left"], extra_cond=extra_cond, ignore_all=ignore_all, ignore_dims=ignore_dims),
                "right": _compile_node(node["right"], extra_cond=extra_cond, ignore_all=ignore_all, ignore_dims=ignore_dims),
            }
        if op == "cmp":
            return {
                "op": "cmp",
                "cmp": node["cmp"],
                "left": _compile_node(node["left"], extra_cond=extra_cond, ignore_all=ignore_all, ignore_dims=ignore_dims),
                "right": _compile_node(node["right"], extra_cond=extra_cond, ignore_all=ignore_all, ignore_dims=ignore_dims),
            }
        if op == "logic":
            return {
                "op": "logic",
                "func": node["func"],
                "args": [_compile_node(a, extra_cond=extra_cond, ignore_all=ignore_all, ignore_dims=ignore_dims) for a in node["args"]],
            }

        if op == "call":
            fn = node["func"]
            args = node["args"]

            # 1. Scope modifiers: FILTER(expr, cond) and ALL(expr[, dim1, ...])
            if fn == "FILTER":
                if len(args) != 2:
                    raise MetricSyntaxError("FILTER(expr, condition) requires exactly 2 arguments.")
                cond_ast = _rewrite_condition_ast(args[1], resolved_default, table_cols, alias_map, resolved_default)
                return _compile_node(
                    args[0],
                    extra_cond=_and_conditions(extra_cond, cond_ast),
                    ignore_all=ignore_all,
                    ignore_dims=ignore_dims,
                )

            if fn == "ALL":
                if len(args) < 1:
                    raise MetricSyntaxError("ALL(expr[, dim_col...]) requires at least 1 argument.")
                if len(args) == 1:
                    return _compile_node(args[0], extra_cond=extra_cond, ignore_all=True, ignore_dims=ignore_dims)
                dims_to_ignore: List[str] = list(ignore_dims)
                for da in args[1:]:
                    if da.get("op") not in ("ref", "bracket"):
                        raise MetricSyntaxError("Extra arguments to ALL() must be column names.")
                    raw_d = da["raw"] if da["op"] == "ref" else da["name"]
                    t, c = _resolve_table_column(raw_d, table_cols, alias_map, resolved_default)
                    dims_to_ignore.append(f"{t}.{c}" if t else c)
                return _compile_node(
                    args[0],
                    extra_cond=extra_cond,
                    ignore_all=ignore_all,
                    ignore_dims=tuple(sorted(set(dims_to_ignore))),
                )

            # 2. Leaf aggregate functions
            if fn in AGGREGATE_FUNCTIONS:
                agg_key = AGGREGATE_FUNCTIONS[fn]
                if agg_key == "count_rows":
                    if len(args) == 0:
                        tbl = resolved_default
                    elif len(args) == 1 and args[0].get("op") in ("ref", "bracket"):
                        raw_t = args[0]["raw"] if args[0]["op"] == "ref" else args[0]["name"]
                        tbl = _resolve_table_only(raw_t, table_cols, alias_map, resolved_default)
                    else:
                        raise MetricSyntaxError("COUNT_ROWS() takes 0 arguments or a single Table name.")
                    return _add_leaf("count_rows", tbl, None, extra_cond, ignore_all, ignore_dims)

                if agg_key == "count_if":
                    if len(args) != 1:
                        raise MetricSyntaxError("COUNT_IF(condition) requires exactly 1 argument.")
                    cond_ast = _rewrite_condition_ast(args[0], resolved_default, table_cols, alias_map, resolved_default)
                    # Infer grain table from condition columns
                    cond_tables = _collect_condition_tables(cond_ast)
                    tbl = next(iter(cond_tables)) if len(cond_tables) == 1 else resolved_default
                    return _add_leaf("count_rows", tbl, None, _and_conditions(extra_cond, cond_ast), ignore_all, ignore_dims)

                if agg_key in ("sum_if", "mean_if"):
                    if len(args) != 2:
                        raise MetricSyntaxError(f"{fn}(column, condition) requires exactly 2 arguments.")
                    if args[0].get("op") not in ("ref", "bracket"):
                        raise MetricSyntaxError(f"First argument to {fn}() must be a column name.")
                    raw_c = args[0]["raw"] if args[0]["op"] == "ref" else args[0]["name"]
                    tbl, col = _resolve_table_column(raw_c, table_cols, alias_map, resolved_default)
                    cond_ast = _rewrite_condition_ast(args[1], tbl, table_cols, alias_map, resolved_default)
                    base_fn = "sum" if agg_key == "sum_if" else "mean"
                    return _add_leaf(base_fn, tbl, col, _and_conditions(extra_cond, cond_ast), ignore_all, ignore_dims)

                # Standard 1-arg aggregate: SUM/AVG/MIN/MAX/MEDIAN/COUNT/COUNT_DISTINCT
                # Note: MIN/MAX with 2+ args are treated as post-aggregation row-wise MIN/MAX!
                if fn in ("MIN", "MAX") and len(args) >= 2:
                    return {
                        "op": "call",
                        "func": fn,
                        "args": [_compile_node(a, extra_cond=extra_cond, ignore_all=ignore_all, ignore_dims=ignore_dims) for a in args],
                    }
                if len(args) != 1 or args[0].get("op") not in ("ref", "bracket"):
                    raise MetricSyntaxError(f"{fn}(column) requires a single column name.")
                raw_c = args[0]["raw"] if args[0]["op"] == "ref" else args[0]["name"]
                tbl, col = _resolve_table_column(raw_c, table_cols, alias_map, resolved_default)
                return _add_leaf(agg_key, tbl, col, extra_cond, ignore_all, ignore_dims)

            # 3. Post-aggregation functions
            if fn in POST_AGG_FUNCTIONS:
                compiled_args = [
                    _compile_node(a, extra_cond=extra_cond, ignore_all=ignore_all, ignore_dims=ignore_dims)
                    for a in args
                ]
                return {"op": "call", "func": fn, "args": compiled_args}

            raise MetricSyntaxError(
                f"Unsupported function '{fn}()'. Allowed functions: "
                f"{', '.join(sorted(METRIC_FUNCTION_DOCS))}."
            )

        raise MetricSyntaxError(f"Unsupported AST node '{op}'.")

    post_ast = _compile_node(raw_ast)
    if not leaves:
        raise MetricSyntaxError(
            "Metric formula must include at least one aggregate function "
            "(such as SUM, AVG, COUNT, COUNT_DISTINCT, SUM_IF, or COUNT_IF) or [Metric] reference."
        )
    return CompiledMetric(
        name=metric_name,
        formula=formula,
        leaf_aggs=leaves,
        post_ast=post_ast,
        referenced_tables=ref_tables,
        referenced_metrics=ref_metrics,
    )


def _remap_leaf_aliases(node: dict, remap: Dict[str, str]) -> dict:
    """Rewrite leaf aliases when inlining a referenced sub-metric."""
    op = node.get("op")
    if op == "leaf":
        return {"op": "leaf", "alias": remap.get(node["alias"], node["alias"])}
    out = dict(node)
    for key in ("expr", "left", "right"):
        if key in out and isinstance(out[key], dict):
            out[key] = _remap_leaf_aliases(out[key], remap)
    if "args" in out and isinstance(out["args"], list):
        out["args"] = [_remap_leaf_aliases(a, remap) for a in out["args"]]
    return out


def _collect_condition_tables(node: Optional[dict]) -> Set[str]:
    """Return all non-empty table names referenced inside a condition AST."""
    if not isinstance(node, dict):
        return set()
    out: Set[str] = set()
    if node.get("op") == "col" and node.get("table"):
        out.add(str(node["table"]))
    for key in ("expr", "left", "right"):
        if isinstance(node.get(key), dict):
            out |= _collect_condition_tables(node[key])
    for a in (node.get("args") or []):
        if isinstance(a, dict):
            out |= _collect_condition_tables(a)
    return out


def validate_metric_formula(
    formula: str,
    model_or_columns: Any,
    *,
    catalog: Optional[SemanticCatalog] = None,
    default_table: str = "",
    metric_name: str = "",
) -> Tuple[Optional[CompiledMetric], Optional[str]]:
    """Validate *formula* and return ``(CompiledMetric, None)`` or ``(None, error_message)``."""
    try:
        compiled = compile_metric(
            formula,
            model_or_columns,
            catalog=catalog,
            default_table=default_table,
            name=metric_name,
        )
        return compiled, None
    except Exception as exc:
        return None, str(exc)

MetricCompileError = MetricSyntaxError
AGG_FUNCTIONS = AGGREGATE_FUNCTIONS
SCALAR_FUNCTIONS = POST_AGG_FUNCTIONS
