# Lytrize Formula & Semantic Metrics Reference Guide (v2.0.0)

This guide documents the complete, verified formula language for both **Calculated Columns** (`Data Studio -> Column Manager`) and **Semantic Metric Measures** (`Data Studio -> Metrics`). Both engines use safe AST compilation with **zero `eval()` or arbitrary Python execution**.

---

## 1. Calculated Columns vs. Semantic Metric Measures

| Aspect | Calculated Column (`Column Manager`) | Semantic Metric Measure (`Metrics`) |
| :--- | :--- | :--- |
| **Evaluation Time** | Computed once per row and materialized as a new column in the table | Computed dynamically at query/render time whenever slicers, cross-filters, or chart axes change |
| **Granularity** | Row-level on a single table (can look up parent dimensions via `RELATED()`) | Aggregate-level across one or multiple tables (zero fan-out multi-grain evaluation) |
| **Use Cases** | Row-level profit (`Revenue - Cost`), bucketing/tiers, text parsing, date parts | Ratios (`Margin %`, `Churn Rate`), YoY/YTD comparisons, % of Total, weighted averages |
| **Where Used** | Slicers, chart dimensions (X/hue), filters, and inside Metrics | Chart metrics (Y/value/dual-axis), KPI cards, Pivot values, and exported HTML |

---

## 2. Calculated Column Formulas (`expression_engine.py`)

### 2.1 Column References & Literals
- **Simple column**: `Revenue`, `Unit_Price`
- **Columns with spaces or symbols**: wrap in backticks `` `Unit Price` `` or square brackets `[Unit Price]`
- **Cross-table lookup**: `RELATED(Customers.Region)` or `RELATED(Products.[Category Name])` (follows active `many_to_one` / `one_to_one` relationships)
- **Literals**: Numbers (`42`, `3.14`), Strings (`"Active"` or `'Active'`), Booleans (`TRUE`, `FALSE`), `NULL`

### 2.2 Operators & Precedence
1. Parentheses: `( ... )`
2. Unary: `-x`, `NOT x`
3. Multiplicative: `*`, `/`, `%` (modulo)
4. Additive: `+`, `-`
5. Comparison: `==` (or `=`), `!=` (or `<>`), `<`, `<=`, `>`, `>=`
6. Logical: `AND` (`&&`), `OR` (`||`)

> **Currency Auto-Coercion**: Text columns containing currency symbols and thousands separators (e.g., `$1,250.50`, `€99.00`, `₹12,000`) are automatically parsed to numeric values when used in arithmetic or numeric functions.

### 2.3 Supported Functions

#### Math & Numeric
- `ABS(x)`, `ROUND(x, n)`, `FLOOR(x)`, `CEIL(x)`, `SQRT(x)`, `POWER(x, y)` (or `POW`), `LOG(x)`, `LOG10(x)`, `EXP(x)`, `MOD(x, y)`, `SIGN(x)`
- `DIVIDE(numerator, denominator [, alternate])` — Safe division returning `alternate` (default `NULL`) when denominator is `0` or `NULL`.
- `MIN(a, b, ...)`, `MAX(a, b, ...)` — Row-wise minimum/maximum across arguments.

#### Conditional & Logical
- `IF(condition, true_val, false_val)`
- `IFS(cond1, val1, cond2, val2, ...)`
- `SWITCH(expr, match1, res1, match2, res2, ..., [default])`
- `COALESCE(a, b, ...)` — Returns the first non-null value.
- `ISNULL(x)` / `ISBLANK(x)`, `IFNULL(x, fallback)`

#### Text & String
- `UPPER(s)`, `LOWER(s)`, `TITLE(s)`, `TRIM(s)`, `LTRIM(s)`, `RTRIM(s)`
- `LEN(s)` (or `LENGTH(s)`), `LEFT(s, n)`, `RIGHT(s, n)`, `SUBSTR(s, start, len)` (or `MID`)
- `CONCAT(a, b, ...)`, `REPLACE(s, old, new)`, `CONTAINS(s, sub)`, `STARTSWITH(s, pre)`, `ENDSWITH(s, suf)`

#### Date & Time
- `YEAR(d)`, `MONTH(d)`, `DAY(d)`, `QUARTER(d)`, `WEEKDAY(d)`, `WEEK(d)`, `HOUR(d)`
- `DATEDIFF(d1, d2, unit)` (`"day"`, `"month"`, `"year"`), `DATEADD(d, n, unit)`, `TODAY()`, `NOW()`

### 2.4 Guided Builders in Column Manager
For no-code authoring, Column Manager also provides guided builders for:
- **Conditional Rules** (`IF / ELSE IF / ELSE`)
- **SWITCH Mapping**
- **Numeric Binning / Bucketing** (equal-width or custom thresholds)
- **Date Difference** (compared against Today or another date column)
- **Window / Grouped Calculations** (`SUM`, `AVG`, `MIN`, `MAX`, `COUNT`, `RANK`, `% of Group` partitioned by one or more columns)

---

## 3. Semantic Metric Measures (`metric_engine.py`)

### 3.1 References & Syntax
- **Qualified column**: `Sales.Revenue` or ``Sales.`Net Revenue` `` (recommended in multi-table models)
- **Unqualified column**: `Revenue` (resolves against the model's default fact table)
- **Saved Measure Composition**: Reference another saved metric by `[Metric Name]` (e.g., `DIVIDE([Gross Profit], [Total Revenue])`). Circular references are automatically detected and blocked at compile time.

### 3.2 Base Aggregate Functions
| Function | Description |
| :--- | :--- |
| `SUM(col)` | Sum of non-null numeric values |
| `AVG(col)` / `AVERAGE(col)` / `MEAN(col)` | Arithmetic mean |
| `MEDIAN(col)` | 50th percentile |
| `MIN(col)` / `MAX(col)` | Minimum / Maximum |
| `COUNT(col)` | Count of non-null values |
| `COUNT_ROWS(Table)` / `COUNTROWS(Table)` | Total row count of table |
| `COUNT_DISTINCT(col)` / `DISTINCTCOUNT(col)` | Unique non-null values |
| `STD(col)` / `STDEV(col)` / `VAR(col)` | Standard deviation / Variance |
| `SUM_IF(col, cond)` / `COUNT_IF(cond)` / `AVG_IF(col, cond)` | Conditional single-pass aggregates |

### 3.3 Row-Iterator Functions (Power BI-Compatible)
Evaluate a row-level expression (including `RELATED(Dim.Col)`) over a table before aggregating:
- `SUMX(Table, expr)` — e.g., `SUMX(Sales, Sales.Qty * RELATED(Products.UnitCost))`
- `AVERAGEX(Table, expr)`
- `MINX(Table, expr)`
- `MAXX(Table, expr)`
- `COUNTX(Table, expr)`

### 3.4 Filter Context Control
- **`CALCULATE(expr, filter1, filter2, ...)`**: Evaluates `expr` under modified filter context.
  - Plain equality/comparison filters (e.g., `Customers.Region == "North"`) **override** any active slicer on that same dimension (Power BI semantics).
  - Wrap a filter in **`KEEPFILTERS(cond)`** to **intersect** with active slicers rather than overriding them.
- **`FILTER(expr, cond)`**: Intersects `cond` with the current filter context.
- **`ALL(expr)`**: Ignores all slicers and chart grouping (grand total).
- **`ALL(expr, Dim.Col)`**: Removes filters only on the specified dimension(s).
- **`ALLSELECTED(expr)`**: Keeps active report/page slicers while ignoring the current chart's axis grouping (ideal for `% of Selected Total`).
- **`USERELATIONSHIP(expr, Fact.AltDate, Calendar.Date)`**: Temporarily activates an inactive relationship for that measure (desktop Polars engine).

### 3.5 Time Intelligence Functions
Require a Date column (automatically resolved from the model's marked Calendar table, or passed explicitly as the 2nd argument):
- `YTD(agg_expr [, DateCol])` — Year-to-date through the active window's max date
- `QTD(agg_expr [, DateCol])` — Quarter-to-date
- `MTD(agg_expr [, DateCol])` — Month-to-date
- `PREV_YEAR(agg_expr [, DateCol])` / `SAMEPERIODLASTYEAR(...)` — Shifts the active date window back 12 months
- `PREV_QUARTER(agg_expr [, DateCol])` — Shifts back 3 months
- `PREV_MONTH(agg_expr [, DateCol])` — Shifts back 1 month
- `ROLLING_SUM(agg_expr, periods [, DateCol])` — Rolling window sum (in days)
- `ROLLING_AVG(agg_expr, periods [, DateCol])` — Rolling window average (in days)

### 3.6 Post-Aggregation Scalar Functions
Combine one or more aggregated leaves safely (all filter and time-intelligence contexts propagate recursively through post-aggregation wrappers):
- `DIVIDE(a, b [, alt])`, `ABS(x)`, `ROUND(x, n)`, `FLOOR(x)`, `CEIL(x)`, `SQRT(x)`, `POWER(x, y)`, `LOG(x)`, `LOG10(x)`, `EXP(x)`
- `IF(cond, a, b)`, `COALESCE(a, b, ...)`, `MIN(a, b)`, `MAX(a, b)`

---

## 4. Calculation Engine Behavior & Optimizations

1. **Zero Fan-Out Multi-Grain Execution**: Each `LeafAggregate` executes on its native table grain. Combining `SUM(Sales.Revenue)` and `SUM(Targets.Quota)` in one formula never cross-joins `Sales` and `Targets`; results are stitched by the chart's grouping keys after aggregation.
2. **Automatic Leaf Deduplication (`v2.0.0`)**: If a formula references the same leaf aggregation multiple times (for example, `DIVIDE(SUM(Sales.Revenue) - PREV_YEAR(SUM(Sales.Revenue)), PREV_YEAR(SUM(Sales.Revenue)))`), the compiler deduplicates identical `LeafAggregate` specs so each unique aggregation executes only once (33–40% fewer passes on common YoY and margin ratios).
3. **Safety Limits**: Formulas are capped at `4,096` characters, `256` AST nodes, and `24` levels of nesting depth.
4. **Percent Formatting**: Metrics configured with format `percent` expect decimal ratios (e.g., `0.245` displays as `24.5%`) — do **not** multiply by `100` inside the formula when using `percent` format.

---

## 5. Worked Examples

### Gross Margin % (Cross-Table Iterator)
```text
DIVIDE(
    SUM(Sales.Revenue) - SUMX(Sales, Sales.Quantity * RELATED(Products.UnitCost)),
    SUM(Sales.Revenue),
    0
)
```

### Year-over-Year Revenue Growth %
```text
DIVIDE(
    SUM(Sales.Revenue) - PREV_YEAR(SUM(Sales.Revenue), Calendar.Date),
    PREV_YEAR(SUM(Sales.Revenue), Calendar.Date),
    0
)
```

### Share of Selected Market (% of Visual Total)
```text
DIVIDE(
    SUM(Sales.Revenue),
    ALLSELECTED(SUM(Sales.Revenue)),
    0
)
```

### Customer Churn Rate (Conditional Count / Distinct Customers)
```text
DIVIDE(
    COUNT_IF(Accounts.Exited == 1),
    COUNT_DISTINCT(Customers.CustomerId),
    0
)
```

### Filtered Override vs. Intersected Filter
```text
// Always returns North region revenue, even when a Region slicer selects South:
CALCULATE(SUM(Sales.Revenue), Customers.Region == "North")

// Returns North revenue only when North is included in the active Region slicer:
CALCULATE(SUM(Sales.Revenue), KEEPFILTERS(Customers.Region == "North"))
```

---

## 6. Known Limitations & In-App vs. HTML Export Notes

- **`USERELATIONSHIP(...)`**: Fully evaluated in the desktop Polars engine; standalone offline HTML exports evaluate only active relationships.
- **Time Intelligence Under Slicers**: Both desktop Polars and exported HTML (`lytrize_live_filter.js`) evaluate shifted periods (`PREV_YEAR`, `PREV_QUARTER`, `PREV_MONTH`, `YTD`, `QTD`, `MTD`, `ROLLING_*`) against the table's full date pool (`allIdxByTable`) anchored to the active date window, ensuring prior-period values do not return blank when a date slicer narrows the view.
- **Formatting in HTML Export**: Single-table and multi-table HTML exports both serialize the `SemanticCatalog` into `report_payload["semantic_metrics"]` so KPI cards and metric-bound charts (including dual-axis secondary metrics) recalculate dynamically offline.
