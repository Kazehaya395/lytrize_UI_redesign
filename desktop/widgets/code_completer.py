"""desktop/widgets/code_completer.py -- Schema-aware autocomplete for Formula & SQL editors.

Provides a lightweight, zero-dependency autocomplete popup for QPlainTextEdit
plus pure-Python completion engines that can be unit-tested headlessly without
a Qt event loop:

* ``suggest_formula_completions`` -- context-aware suggestions for Lytrize
  Semantic Metrics formulas (functions with signatures, dataset columns with
  dtype badges, linked ``Table.Column`` tokens, and saved ``[Metric]`` refs).
* ``suggest_sql_completions`` -- clause-aware suggestions for read-only Polars
  SQL (loaded tables after ``FROM``/``JOIN``, table-qualified or active columns
  with dtypes after ``SELECT``/``WHERE``/``GROUP BY``/``ORDER BY``/``table.``,
  plus common SQL keywords and aggregates).
* ``build_sql_starter_snippet`` -- 1-click starter SQL templates pre-filled
  with the active table's real columns.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple


@dataclass(frozen=True)
class CompletionItem:
    """One autocomplete candidate displayed in the popup list."""

    label: str
    insert_text: str
    category: str
    detail: str = ""
    cursor_back: int = 0


# ── Pure-Python Tokenization & Suggestion Engines ────────────────────────────

_SQL_KEYWORDS: Tuple[Tuple[str, str, int], ...] = (
    ("SELECT ", "Choose columns or expressions", 0),
    ("FROM ", "Source table", 0),
    ("WHERE ", "Filter rows by condition", 0),
    ("GROUP BY ", "Group rows for aggregation", 0),
    ("HAVING ", "Filter aggregated groups", 0),
    ("ORDER BY ", "Sort result rows", 0),
    ("LIMIT ", "Cap number of returned rows", 0),
    ("DISTINCT ", "Return unique values", 0),
    ("AS ", "Alias a column or table", 0),
    ("AND ", "Combine filter conditions", 0),
    ("OR ", "Match either condition", 0),
    ("NOT ", "Negate condition", 0),
    ("IN ()", "Match list of values", 1),
    ("BETWEEN ", "Match inclusive range", 0),
    ("LIKE ''", "Wildcard text match (%)", 1),
    ("IS NULL", "Check missing value", 0),
    ("IS NOT NULL", "Check non-missing value", 0),
    ("LEFT JOIN ", "Keep all left rows", 0),
    ("INNER JOIN ", "Keep matching rows only", 0),
    ("ON ", "Join key condition", 0),
    ("UNION ALL ", "Stack query results", 0),
    ("WITH cte AS ()", "Common table expression", 1),
    ("CASE WHEN  THEN  ELSE  END", "Conditional expression", 17),
    ("DESC", "Sort descending", 0),
    ("ASC", "Sort ascending", 0),
)

_SQL_FUNCTIONS: Tuple[Tuple[str, str, int], ...] = (
    ("COUNT(*)", "Count all rows", 0),
    ("COUNT()", "Count non-null values", 1),
    ("COUNT(DISTINCT )", "Count unique values", 1),
    ("SUM()", "Sum numeric column", 1),
    ("AVG()", "Average numeric column", 1),
    ("MIN()", "Minimum value", 1),
    ("MAX()", "Maximum value", 1),
    ("ROUND(, 2)", "Round to decimals", 4),
    ("COALESCE(, 0)", "Fallback when null", 4),
    ("LOWER()", "Lowercase text", 1),
    ("UPPER()", "Uppercase text", 1),
    ("LENGTH()", "String character length", 1),
    ("CAST( AS DOUBLE)", "Convert column type", 11),
)

_TABLE_CLAUSE_RE = re.compile(
    r"(?is)\b(?:FROM|JOIN)\s+(?:[A-Za-z0-9_\"`]+\s*,\s*)*([A-Za-z0-9_\"`]*)$"
)
_QUALIFIED_DOT_RE = re.compile(
    r"([A-Za-z_\"`][A-Za-z0-9_\"`]*)\.([A-Za-z0-9_\"`]*)$"
)


def _quote_sql_ident(name: str) -> str:
    """Double-quote a SQL identifier only when it contains special characters."""
    s = str(name or "").strip()
    if not s:
        return s
    if s[0].isdigit() or not all(ch.isalnum() or ch == "_" for ch in s):
        escaped = s.replace('"', '""')
        return f'"{escaped}"'
    return s


def extract_token_at_cursor(text_before_cursor: str, mode: str = "formula") -> Tuple[str, int]:
    """Return ``(prefix, replace_len)`` for the identifier currently being typed."""
    s = text_before_cursor or ""
    if mode == "formula":
        # Inside a saved metric reference: `[Net Rev`
        m_metric = re.search(r"(\[[^\[\]]*)$", s)
        if m_metric:
            tok = m_metric.group(1)
            return tok, len(tok)
        # Backtick-quoted column: `` `Total Sales ``
        m_bt = re.search(r"(`[^`]*)$", s)
        if m_bt:
            tok = m_bt.group(1)
            return tok, len(tok)
        # Standard identifier or Table.Column fragment
        m_id = re.search(r"([A-Za-z_][A-Za-z0-9_.]*)$", s)
        if m_id:
            tok = m_id.group(1)
            return tok, len(tok)
        return "", 0

    # SQL mode: after `table.` replace only the column fragment after the dot
    m_dot = re.search(r"([A-Za-z0-9_\"`]+)\.([A-Za-z0-9_\"`]*)$", s)
    if m_dot:
        col_part = m_dot.group(2)
        return col_part, len(col_part)
    m_word = re.search(r"([A-Za-z0-9_\"`]+)$", s)
    if m_word:
        tok = m_word.group(1)
        return tok, len(tok)
    return "", 0


def _score_match(query_low: str, candidate: str) -> Optional[int]:
    """Return match rank (0=exact prefix, 1=word-boundary/substring) or None."""
    if not query_low:
        return 0
    cand_low = candidate.lower()
    if cand_low.startswith(query_low):
        return 0
    if query_low in cand_low:
        return 1
    return None


def suggest_formula_completions(
    text_before_cursor: str,
    *,
    columns: Sequence[Tuple[str, str, str]] = (),
    metrics: Sequence[str] = (),
    functions: Sequence[Tuple[str, str]] = (),
    limit: int = 24,
) -> List[CompletionItem]:
    """Build ranked completion candidates for the Semantic Metrics Formula Editor.

    Parameters
    ----------
    columns:
        Sequence of ``(display_label, formula_token, kind)`` tuples.
    metrics:
        Sequence of saved metric display names (with or without ``[...]``).
    functions:
        Sequence of ``(template_text, doc_summary)`` pairs (e.g. ``("SUM()", "...")``).
    """
    prefix, _ = extract_token_at_cursor(text_before_cursor, mode="formula")
    q = prefix.strip("`[]").lower()
    want_metric_only = prefix.startswith("[")
    want_col_only = prefix.startswith("`") or ("." in prefix)

    scored: List[Tuple[int, int, str, CompletionItem]] = []

    # 1. Saved metrics
    if not want_col_only:
        for m in metrics:
            raw = str(m or "").strip()
            if not raw:
                continue
            bracketed = raw if (raw.startswith("[") and raw.endswith("]")) else f"[{raw}]"
            rank = _score_match(q, bracketed.strip("[]"))
            if rank is not None:
                scored.append(
                    (
                        rank,
                        0 if want_metric_only else 1,
                        bracketed.lower(),
                        CompletionItem(
                            label=bracketed,
                            insert_text=bracketed,
                            category="Metric",
                            detail="Saved metric",
                            cursor_back=0,
                        ),
                    )
                )

    # 2. Dataset / model columns
    if not want_metric_only:
        for disp, tok, kind in columns:
            tok_s = str(tok or "").strip()
            disp_s = str(disp or "").strip()
            if not tok_s or tok_s == "``":
                continue
            rank = _score_match(q, tok_s.strip("`"))
            if rank is None and disp_s:
                rank = _score_match(q, disp_s)
            if rank is not None:
                kind_tag = f"Col · {kind}" if kind and kind != "other" else "Col"
                scored.append(
                    (
                        rank,
                        0 if want_col_only else 1,
                        tok_s.lower(),
                        CompletionItem(
                            label=disp_s or tok_s,
                            insert_text=tok_s,
                            category=kind_tag,
                            detail=tok_s if disp_s and disp_s != tok_s else "",
                            cursor_back=0,
                        ),
                    )
                )

    # 3. Functions
    if not want_metric_only and not want_col_only:
        for fn_tpl, doc in functions:
            tpl = str(fn_tpl or "").strip()
            if not tpl:
                continue
            fn_name = tpl.split("(", 1)[0].strip()
            rank = _score_match(q, fn_name)
            if rank is not None:
                # Place cursor right inside `(` when template ends with `)`
                back = (len(tpl) - tpl.index("(") - 1) if "(" in tpl and tpl.endswith(")") else 0
                if tpl.endswith("()"):
                    back = 1
                elif ", )" in tpl:
                    back = len(tpl) - tpl.index("(") - 1
                scored.append(
                    (
                        rank,
                        2,
                        fn_name.lower(),
                        CompletionItem(
                            label=tpl,
                            insert_text=tpl,
                            category="Func",
                            detail=(doc or "")[:80],
                            cursor_back=back,
                        ),
                    )
                )

    scored.sort(key=lambda row: (row[0], row[1], row[2]))
    return [item for _, _, _, item in scored[:limit]]


_SQL_ALIAS_STOPWORDS = frozenset({
    "where", "on", "using", "left", "right", "inner", "outer", "full", "cross",
    "join", "group", "order", "limit", "having", "union", "except", "intersect",
    "set", "values", "into", "select", "from", "and", "or", "as",
})
_SQL_FROM_JOIN_ALIAS_RE = re.compile(
    r'\b(?:FROM|JOIN)\s+("[^"]+"|`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)'
    r"(?:\s+(?:AS\s+)?([A-Za-z_][A-Za-z0-9_]*))?",
    re.IGNORECASE,
)


def extract_sql_table_aliases(sql_text: str, tables: Sequence[str]) -> Dict[str, str]:
    """Map lowercased table aliases (e.g. ``d`` -> ``daily_data``) found in FROM/JOIN clauses."""
    tbl_by_low = {str(t).strip().lower(): str(t).strip() for t in tables if str(t or "").strip()}
    aliases: Dict[str, str] = {}
    for m in _SQL_FROM_JOIN_ALIAS_RE.finditer(sql_text or ""):
        raw_tbl = (m.group(1) or "").strip().strip('"`')
        real_tbl = tbl_by_low.get(raw_tbl.lower())
        if not real_tbl:
            continue
        raw_alias = (m.group(2) or "").strip()
        if raw_alias and raw_alias.lower() not in _SQL_ALIAS_STOPWORDS:
            aliases[raw_alias.lower()] = real_tbl
    return aliases


def build_sql_join_starter(
    left_table: str,
    right_table: str,
    left_key: str = "",
    right_key: str = "",
) -> str:
    """Return a clean, ready-to-run LEFT JOIN SQL template between two tables."""
    lt = _quote_sql_ident(left_table or "TableA")
    rt = _quote_sql_ident(right_table or "TableB")
    la = (re.sub(r"[^A-Za-z]", "", left_table or "a")[:1] or "a").lower()
    ra = (re.sub(r"[^A-Za-z]", "", right_table or "b")[:1] or "b").lower()
    if ra == la:
        ra = f"{ra}2"
    lk = _quote_sql_ident(left_key or "Id")
    rk = _quote_sql_ident(right_key or left_key or "Id")
    return (
        f"SELECT {la}.*, {ra}.*\n"
        f"FROM {lt} AS {la}\n"
        f"LEFT JOIN {rt} AS {ra}\n"
        f"  ON {la}.{lk} = {ra}.{rk}\n"
        f"LIMIT 100"
    )


def suggest_sql_completions(
    text_before_cursor: str,
    *,
    tables: Sequence[str] = (),
    table_columns: Optional[Dict[str, Sequence[Tuple[str, str]]]] = None,
    limit: int = 28,
) -> List[CompletionItem]:
    """Build clause-aware SQL suggestions using loaded tables and schemas."""
    table_columns = table_columns or {}
    before = text_before_cursor or ""
    prefix, _ = extract_token_at_cursor(before, mode="sql")
    q = prefix.strip('"`').lower()

    scored: List[Tuple[int, int, str, CompletionItem]] = []

    # Extract table aliases like `FROM daily_data d` / `LEFT JOIN hourly_data AS h`
    alias_map = extract_sql_table_aliases(before, tables)

    # Case A: Qualified `TableName.<col>` or `alias.<col>`
    m_dot = _QUALIFIED_DOT_RE.search(before)
    if m_dot:
        raw_tbl = m_dot.group(1).strip().strip('"`')
        matched_tbl = alias_map.get(raw_tbl.lower()) or next(
            (t for t in tables if t.lower() == raw_tbl.lower()), None
        )
        if matched_tbl is not None:
            for col_name, dtype in table_columns.get(matched_tbl, ()):
                if not col_name:
                    continue
                rank = _score_match(q, col_name)
                if rank is not None:
                    scored.append(
                        (
                            rank,
                            0,
                            col_name.lower(),
                            CompletionItem(
                                label=col_name,
                                insert_text=_quote_sql_ident(col_name),
                                category=f"Col · {dtype}" if dtype else "Col",
                                detail=matched_tbl,
                                cursor_back=0,
                            ),
                        )
                    )
            scored.sort(key=lambda row: (row[0], row[1], row[2]))
            return [item for _, _, _, item in scored[:limit]]

    # Case B: After FROM / JOIN -> prioritize table names
    in_table_clause = bool(_TABLE_CLAUSE_RE.search(before))

    for tbl in tables:
        if not tbl:
            continue
        rank = _score_match(q, tbl)
        if rank is not None:
            n_cols = len(table_columns.get(tbl, ()))
            scored.append(
                (
                    rank,
                    0 if in_table_clause else 2,
                    tbl.lower(),
                    CompletionItem(
                        label=tbl,
                        insert_text=_quote_sql_ident(tbl),
                        category="Table",
                        detail=f"{n_cols} cols" if n_cols else "Loaded table",
                        cursor_back=0,
                    ),
                )
            )

    if in_table_clause:
        scored.sort(key=lambda row: (row[0], row[1], row[2]))
        return [item for _, _, _, item in scored[:limit]]

    # Case C: Columns from referenced tables first, then remaining tables
    low_before = before.lower()
    ordered_tables = sorted(
        tables,
        key=lambda t: (0 if t.lower() in low_before else 1, t.lower()),
    )
    seen_cols: set[str] = set()
    for tbl in ordered_tables:
        for col_name, dtype in table_columns.get(tbl, ()):
            if not col_name:
                continue
            key = col_name.lower()
            if key in seen_cols:
                continue
            rank = _score_match(q, col_name)
            if rank is not None:
                seen_cols.add(key)
                scored.append(
                    (
                        rank,
                        0,
                        key,
                        CompletionItem(
                            label=col_name,
                            insert_text=_quote_sql_ident(col_name),
                            category=f"Col · {dtype}" if dtype else "Col",
                            detail=tbl,
                            cursor_back=0,
                        ),
                    )
                )

    # SQL aggregate / scalar functions
    for tpl, detail, back in _SQL_FUNCTIONS:
        rank = _score_match(q, tpl)
        if rank is not None:
            scored.append(
                (
                    rank,
                    1,
                    tpl.lower(),
                    CompletionItem(
                        label=tpl,
                        insert_text=tpl,
                        category="Func",
                        detail=detail,
                        cursor_back=back,
                    ),
                )
            )

    # SQL keywords
    for kw, detail, back in _SQL_KEYWORDS:
        rank = _score_match(q, kw.strip())
        if rank is not None:
            scored.append(
                (
                    rank,
                    3,
                    kw.lower(),
                    CompletionItem(
                        label=kw.strip(),
                        insert_text=kw,
                        category="SQL",
                        detail=detail,
                        cursor_back=back,
                    ),
                )
            )

    scored.sort(key=lambda row: (row[0], row[1], row[2]))
    return [item for _, _, _, item in scored[:limit]]


def build_sql_starter_snippet(
    kind: str,
    table: str,
    columns: Sequence[Tuple[str, str]] = (),
) -> str:
    """Build a ready-to-run Polars SQL starter snippet using real table columns."""
    tbl = _quote_sql_ident(table or "Dataset")
    named = [(c, d) for c, d in columns if str(c or "").strip()]
    dim_col = next(
        (c for c, d in named if any(k in d.lower() for k in ("utf8", "str", "cat", "string", "text"))),
        named[0][0] if named else "category",
    )
    num_col = next(
        (
            c
            for c, d in named
            if any(k in d.lower() for k in ("float", "int", "uint", "dec"))
            and c.lower() not in {"id", "index", "unnamed: 0"}
        ),
        named[1][0] if len(named) > 1 else (named[0][0] if named else "amount"),
    )
    dim_q = _quote_sql_ident(dim_col)
    num_q = _quote_sql_ident(num_col)

    if kind == "group_sum":
        return (
            f"SELECT {dim_q},\n"
            f"       COUNT(*) AS row_count,\n"
            f"       SUM({num_q}) AS total_{re.sub(r'[^A-Za-z0-9_]', '_', num_col)}\n"
            f"FROM {tbl}\n"
            f"GROUP BY {dim_q}\n"
            f"ORDER BY 3 DESC\n"
            f"LIMIT 25"
        )
    if kind == "top_n":
        return f"SELECT *\nFROM {tbl}\nORDER BY {num_q} DESC\nLIMIT 20"
    if kind == "filter":
        return f"SELECT *\nFROM {tbl}\nWHERE {num_q} > 0\nLIMIT 100"
    if kind == "distinct":
        return f"SELECT DISTINCT {dim_q}\nFROM {tbl}\nORDER BY {dim_q}\nLIMIT 100"
    return f"SELECT *\nFROM {tbl}\nLIMIT 100"


# ── Qt Popup Widget (lazy-imported so pure helpers work headless) ────────────

try:
    from PySide6.QtCore import QEvent, QObject, QPoint, Qt
    from PySide6.QtGui import QTextCursor
    from PySide6.QtWidgets import QListWidget, QListWidgetItem, QPlainTextEdit

    class SchemaCodeCompleter(QObject):
        """Attach context-aware popup autocomplete to any ``QPlainTextEdit``."""

        def __init__(
            self,
            editor: QPlainTextEdit,
            provider: Callable[[str], List[CompletionItem]],
            *,
            mode: str = "formula",
            parent: Optional[QObject] = None,
        ) -> None:
            super().__init__(parent or editor)
            self._editor = editor
            self._provider = provider
            self._mode = mode

            self._popup = QListWidget(editor)
            self._popup.setWindowFlags(Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
            self._popup.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._popup.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._popup.setMinimumWidth(320)
            self._popup.setMaximumHeight(220)
            self._popup.setStyleSheet(
                "QListWidget { border: 1px solid palette(mid); border-radius: 6px; "
                "background: palette(base); color: palette(window-text); padding: 2px; }"
                "QListWidget::item { padding: 4px 8px; border-radius: 4px; }"
                "QListWidget::item:selected { background: #3d8ca8; color: #ffffff; }"
            )
            self._popup.itemClicked.connect(self._accept_item)

            self._editor.installEventFilter(self)

        def hide_popup(self) -> None:
            if self._popup.isVisible():
                self._popup.hide()

        def trigger(self, *, force: bool = False) -> None:
            """Refresh and display suggestions at the current editor cursor."""
            cursor = self._editor.textCursor()
            text_before = self._editor.toPlainText()[: cursor.position()]
            prefix, _ = extract_token_at_cursor(text_before, mode=self._mode)
            auto_trigger = bool(
                prefix
                or (self._mode == "sql" and bool(_TABLE_CLAUSE_RE.search(text_before)))
                or text_before.endswith((".", "`", "["))
            )
            if not force and not auto_trigger:
                self.hide_popup()
                return

            items = self._provider(text_before)
            if not items:
                self.hide_popup()
                return

            self._popup.clear()
            for it in items:
                detail_part = f"  —  {it.detail}" if it.detail else ""
                row_text = f"[{it.category}]  {it.label}{detail_part}"
                li = QListWidgetItem(row_text)
                li.setData(Qt.ItemDataRole.UserRole, it)
                self._popup.addItem(li)
            self._popup.setCurrentRow(0)

            rect = self._editor.cursorRect()
            pos = self._editor.viewport().mapToGlobal(
                QPoint(rect.left(), rect.bottom() + 4)
            )
            cursor_top = self._editor.viewport().mapToGlobal(
                QPoint(rect.left(), rect.top())
            )
            row_h = max(24, self._popup.sizeHintForRow(0) + 4)
            pop_h = min(220, row_h * min(len(items), 8) + 8)
            pop_w = min(460, max(320, self._editor.width() - 24))
            screen = self._editor.screen()
            if screen is not None:
                avail = screen.availableGeometry()
                cx, cy = clamp_popup_position(
                    pos.x(),
                    pos.y(),
                    cursor_top.y(),
                    pop_w,
                    pop_h,
                    avail.left(),
                    avail.top(),
                    avail.right(),
                    avail.bottom(),
                )
                pos = QPoint(cx, cy)
            self._popup.resize(pop_w, pop_h)
            self._popup.move(pos)
            self._popup.show()

        def _accept_item(self, list_item: Optional[QListWidgetItem]) -> None:
            if list_item is None:
                return
            comp: Optional[CompletionItem] = list_item.data(Qt.ItemDataRole.UserRole)
            if comp is None:
                return
            cursor = self._editor.textCursor()
            text_before = self._editor.toPlainText()[: cursor.position()]
            _prefix, replace_len = extract_token_at_cursor(text_before, mode=self._mode)
            if replace_len > 0:
                cursor.movePosition(
                    QTextCursor.MoveOperation.Left,
                    QTextCursor.MoveMode.KeepAnchor,
                    replace_len,
                )
            cursor.insertText(comp.insert_text)
            if comp.cursor_back > 0:
                cursor.movePosition(
                    QTextCursor.MoveOperation.Left,
                    QTextCursor.MoveMode.MoveAnchor,
                    comp.cursor_back,
                )
            self._editor.setTextCursor(cursor)
            self.hide_popup()
            self._editor.setFocus()

        def eventFilter(self, obj: QObject, event: QEvent) -> bool:
            if obj is not self._editor:
                return False
            etype = event.type()
            if etype == QEvent.Type.FocusOut:
                self.hide_popup()
                return False
            if etype == QEvent.Type.KeyPress:
                key = event.key()
                mods = event.modifiers()
                # Manual trigger: Ctrl+Space
                if key == Qt.Key.Key_Space and (mods & Qt.KeyboardModifier.ControlModifier):
                    self.trigger(force=True)
                    return True
                # Let Ctrl+Enter / Ctrl+Return pass through to execute query/preview
                if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and (mods & Qt.KeyboardModifier.ControlModifier):
                    self.hide_popup()
                    return False
                if self._popup.isVisible():
                    if key in (Qt.Key.Key_Down,):
                        nxt = (self._popup.currentRow() + 1) % self._popup.count()
                        self._popup.setCurrentRow(nxt)
                        return True
                    if key in (Qt.Key.Key_Up,):
                        prv = (self._popup.currentRow() - 1) % self._popup.count()
                        self._popup.setCurrentRow(prv)
                        return True
                    if key in (Qt.Key.Key_Tab, Qt.Key.Key_Return, Qt.Key.Key_Enter):
                        self._accept_item(self._popup.currentItem())
                        return True
                    if key == Qt.Key.Key_Escape:
                        self.hide_popup()
                        return True
                # Let editor process the key first, then update popup
                return False
            if etype == QEvent.Type.KeyRelease:
                key = event.key()
                if key in (
                    Qt.Key.Key_Up,
                    Qt.Key.Key_Down,
                    Qt.Key.Key_Tab,
                    Qt.Key.Key_Return,
                    Qt.Key.Key_Enter,
                    Qt.Key.Key_Escape,
                    Qt.Key.Key_Control,
                    Qt.Key.Key_Shift,
                    Qt.Key.Key_Alt,
                ):
                    return False
                if key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Home, Qt.Key.Key_End):
                    self.hide_popup()
                    return False
                self.trigger(force=False)
            return False

except ImportError:
    SchemaCodeCompleter = None  # type: ignore[assignment,misc]


def clamp_popup_position(
    pos_x: int,
    pos_y: int,
    cursor_top_y: int,
    pop_w: int,
    pop_h: int,
    avail_left: int,
    avail_top: int,
    avail_right: int,
    avail_bottom: int,
) -> Tuple[int, int]:
    """Clamp autocomplete popup coordinates within available screen bounds.

    Flips the popup above the cursor if placing it below would overflow the
    bottom edge of the screen.
    """
    x = min(max(pos_x, avail_left), max(avail_left, avail_right - pop_w))
    y = pos_y
    if y + pop_h > avail_bottom:
        above_y = cursor_top_y - pop_h - 4
        if above_y >= avail_top:
            y = above_y
        else:
            y = max(avail_top, avail_bottom - pop_h)
    y = max(avail_top, y)
    return int(x), int(y)
