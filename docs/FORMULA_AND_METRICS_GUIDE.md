# Lytrize Formula, Derived Tables & Semantic Metrics Reference Guide (v2.0.0)

This guide is the complete, verified reference for all three calculation layers in Lytrize Analytics Desktop:
1. **Calculated Columns** (`Data Studio -> Column Manager` — `backend/services/expression_engine.py`)
2. **Derived / Calculated Tables** (`Data Studio -> New Table` — `backend/services/derived_table_service.py`)
3. **Semantic Metric Measures** (`Data Studio -> Metrics` — `backend/services/metric_engine.py`)

All three engines use safe AST / Polars expression compilation with **zero `eval()` or arbitrary Python execution**.

---

## 1. Choosing the Right Calculation Layer

| Aspect | Calculated Column (`Column Manager`) | Derived / Calculated Table (`New Table`) | Semantic Metric Measure (`Metrics`) |
| :--- | :--- | :--- | :--- |
| **Evaluation Time** | Computed once per row and materialized as a column on an existing table | Materialized as a new `ModelTable` (auto-recomputed in dependency order on data refresh) | Computed dynamically at query/render time whenever slicers, cross-filters, or chart axes change |
| **Granularity** | Row-level on a single table (can look up parent dimensions via `RELATED()`) | Any target grain — summarized entity table (e.g., 1 row per `City`), distinct lookup table, filtered subset, join, union, calendar, or read-only SQL | Aggregate-level across one or multiple tables (zero fan-out multi-grain evaluation) |
| **Best Use Cases** | Row-level profit (`Revenue - Cost`), bucketing/tiers, text parsing, date parts | Executive scorecards (`EU Energy Insights`), normalized lookup dimensions (`Customers`), multi-stage KPI tables with hidden helper metrics, Calendar tables | Ratios (`Margin %`, `Churn Rate`), YoY/YTD comparisons, `% of Total`, weighted averages |
| **Where Used** | Slicers, chart axes, filters, and inside Metrics | Displayed directly via **Data Table** / **Pivot Table** / charts, auto-linked to source tables for slicer cross-filtering | Chart metrics (Y/value/dual-axis), KPI cards, Pivot values, and exported HTML |

---

## 2. Calculated Column & Row Formula Language (`expression_engine.py`)

Used in **Column Manager** (Calculated Columns) and inside **New Table** (pre-group helpers, conditional aggregation predicates, and chained post-aggregation formulas).

### 2.1 Column References & Literals
- **Simple identifier column:** `Revenue`, `mean_temp_c`, `avg_solar`
- **Columns with spaces or special characters:** wrap in **square brackets** `[Generation Capacity Score]` (Power BI / DAX style) or **backticks** `` `Generation Capacity Score` ``. Bracketed text inside quoted string literals (e.g., `"[High]"`) is preserved verbatim.
- **Cross-table lookup:** `RELATED(Customers.Region)` or `RELATED(Products[Category Name])` (follows active `N:1` / `1:1` relationships in the `RelationshipModel`).
- **Literals:**
  - Numbers: `42`, `3.14`, `-10.5`
  - Strings: `"High Viability"` or `'High Viability'` (supports emoji/Unicode badges like `"🟢 High Viability"`)
  - Booleans: `TRUE`, `FALSE`
  - Null: `NULL` / `NONE`

### 2.2 Operators & Precedence
1. Parentheses: `( ... )`
2. Unary: `-x`, `+x`, `NOT(x)`
3. Multiplicative: `*`, `/`, `%`
4. Additive: `+`, `-`
5. Comparison: `==`, `!=`, `<`, `<=`, `>`, `>=`
6. Logical functions: `AND(c1, c2, ...)`, `OR(c1, c2, ...)`, `NOT(c)`

> **Currency Auto-Coercion:** String columns formatted with currency symbols and thousands separators (e.g. `$1,250.50`, `€99.00`, `₹12,000`) are automatically parsed to numeric values when used in arithmetic or numeric functions.

### 2.3 Complete Function Reference (All 42 Verified Functions)

#### Math & Numeric (13 functions)
| Function | Signature | Description & Example |
| :--- | :--- | :--- |
| `ABS` | `ABS(x)` | Absolute value. `ABS(Profit)` |
| `ROUND` | `ROUND(x, decimals=0)` | Round to `decimals` places. `ROUND(Score, 2)` |
| `CEIL` | `CEIL(x)` | Smallest integer `>= x`. `CEIL(Units / 12)` |
| `FLOOR` | `FLOOR(x)` | Largest integer `<= x`. `FLOOR(Age / 10) * 10` |
| `MIN` | `MIN(a, b, ...)` | Row-wise minimum across 2+ arguments. `MIN(Budget, Actual)` |
| `MAX` | `MAX(a, b, ...)` | Row-wise maximum across 2+ arguments. `MAX(0, 18 - mean_temp_c)` |
| `CLAMP` | `CLAMP(x, low, high)` | Bound `x` within `[low, high]`. `CLAMP(raw_score, 0, 100)` |
| `POWER` | `POWER(x, exp)` | Raise `x` to `exp`. `POWER(wind_speed, 3)` |
| `SQRT` | `SQRT(x)` | Square root (`NULL` if `x < 0`). `SQRT(Variance)` |
| `LOG` | `LOG(x, base=e)` | Logarithm (`NULL` if `x <= 0`). `LOG(Revenue, 10)` |
| `EXP` | `EXP(x)` | Natural exponential $e^x$. `EXP(GrowthRate)` |
| `MOD` | `MOD(a, b)` | Remainder (`NULL` if `b == 0`). `MOD(RowNum, 7)` |
| `DIVIDE` | `DIVIDE(num, den, fallback=0)` | Safe division returning `fallback` when `den` is `0` or `NULL`. `DIVIDE(Profit, Revenue, 0)` |

#### Conditional, Logical & Relational (7 functions)
| Function | Signature | Description & Example |
| :--- | :--- | :--- |
| `IF` | `IF(cond, then_val, else_val)` | Conditional branch (nestable). `IF(Score >= 75, "High", "Moderate")` |
| `AND` | `AND(c1, c2, ...)` | `TRUE` only if all conditions are `TRUE`. `AND(Solar < 5, Wind < 8)` |
| `OR` | `OR(c1, c2, ...)` | `TRUE` if any condition is `TRUE`. `OR(Rain > 20, Snow > 5)` |
| `NOT` | `NOT(cond)` | Logical negation. `NOT(IsCancelled)` |
| `SWITCH` | `SWITCH(val, k1, r1, ..., default)` | Exact-match mapping with optional trailing default. `SWITCH(Tier, "A", 100, "B", 75, 50)` |
| `COALESCE` | `COALESCE(a, b, ...)` | First non-null value across arguments. `COALESCE(DiscountedPrice, ListPrice, 0)` |
| `RELATED` | `RELATED(Table.Col)` | Look up a column from a linked parent table. `RELATED(Products.Category)` |

#### Text & String (12 functions)
| Function | Signature | Description & Example |
| :--- | :--- | :--- |
| `CONCAT` | `CONCAT(a, b, ...)` | Concatenate values as text. `CONCAT(City, ", ", Country)` |
| `LOWER` | `LOWER(s)` | Lowercase text. `LOWER(Email)` |
| `UPPER` | `UPPER(s)` | Uppercase text. `UPPER(CountryCode)` |
| `TRIM` | `TRIM(s)` | Strip leading/trailing whitespace. `TRIM(CustomerName)` |
| `LENGTH` | `LENGTH(s)` | Character length of string. `LENGTH(SKU)` |
| `LEFT` | `LEFT(s, n)` | First `n` characters. `LEFT(PostalCode, 3)` |
| `RIGHT` | `RIGHT(s, n)` | Last `n` characters. `RIGHT(OrderID, 4)` |
| `MID` | `MID(s, start, length)` | Substring starting at 0-based index `start`. `MID(Code, 2, 4)` |
| `REPLACE` | `REPLACE(s, old, new)` | Literal substring replacement. `REPLACE(Phone, "-", "")` |
| `CONTAINS` | `CONTAINS(s, sub)` | `TRUE` if `sub` appears inside `s`. `CONTAINS(Notes, "urgent")` |
| `STARTS_WITH` | `STARTS_WITH(s, prefix)` | `TRUE` if `s` starts with `prefix`. `STARTS_WITH(SKU, "EU-")` |
| `ENDS_WITH` | `ENDS_WITH(s, suffix)` | `TRUE` if `s` ends with `suffix`. `ENDS_WITH(Email, ".org")` |

#### Date & Time (10 functions)
| Function | Signature | Description & Example |
| :--- | :--- | :--- |
| `YEAR` | `YEAR(d)` | Calendar year (integer). `YEAR(OrderDate)` |
| `QUARTER` | `QUARTER(d)` | Calendar quarter (`1`–`4`). `QUARTER(OrderDate)` |
| `MONTH` | `MONTH(d)` | Month number (`1`–`12`). `MONTH(OrderDate)` |
| `DAY` | `DAY(d)` | Day of month (`1`–`31`). `DAY(OrderDate)` |
| `WEEK` | `WEEK(d)` | ISO week number (`1`–`53`). `WEEK(OrderDate)` |
| `WEEKDAY` | `WEEKDAY(d)` | Weekday (`1` = Monday … `7` = Sunday). `WEEKDAY(OrderDate)` |
| `HOUR` | `HOUR(dt)` | Hour of day (`0`–`23`). `HOUR(Timestamp)` |
| `DATE_DIFF` | `DATE_DIFF(start, end, unit='days')` | Elapsed time between two dates (`'days'`, `'hours'`, `'minutes'`, `'seconds'`, `'weeks'`). `DATE_DIFF(OrderDate, ShipDate, "days")` |
| `DATE_ADD` | `DATE_ADD(d, amount, unit='days')` | Shift date by `amount` (`'days'`, `'weeks'`, `'months'`, `'years'`). `DATE_ADD(InvoiceDate, 30, "days")` |
| `DATE_TRUNC` | `DATE_TRUNC(d, every='1mo')` | Truncate date/timestamp to bucket (`'1d'`, `'1w'`, `'1mo'`, `'1q'`, `'1y'`). `DATE_TRUNC(OrderDate, "1mo")` |

### 2.4 Guided Builders in Column Manager
For no-code authoring, Column Manager also provides guided builders for:
- **Conditional Rules** (`IF / ELSE IF / ELSE`)
- **SWITCH Mapping**
- **Numeric Binning / Bucketing** (equal-width or custom thresholds)
- **Date Difference** (compared against Today or another date column)
- **Window / Grouped Calculations** (`SUM`, `AVG`, `MIN`, `MAX`, `COUNT`, `RANK`, `% of Group` partitioned by one or more columns)

---

## 3. Derived / Calculated Tables (`derived_table_service.py`)

Accessible via **Data Studio -> New Table** (and **Edit Definition** on any derived table in the model bar). Works on both a **single imported dataset** (automatically promoting the session into a 2-table `RelationshipModel`) and existing **multi-table relational models**.

### 3.1 Supported Modes (7)
1. **Summarize & Score (`summarize`):** Multi-stage analytical rollup: Pre-Filter → Group By → Standard & Conditional Aggregations → Chained Post-Agg Formulas (with table-wide macros) → Post-Filter (`HAVING`) → Sort/Limit → Output Column Selection (hide intermediate helper metrics).
2. **Distinct / Lookup (`distinct`):** Extract unique keys + optional lookup attributes (Power BI `VALUES`/`DISTINCT` equivalent) to normalize a flat dataset into a star schema.
3. **Filter & Computed (`filter_project`):** Filter rows, attach `RELATED()` columns, compute sequential formula columns, and project/rename the final schema.
4. **Relational Join (`join`):** Materialize a denormalized table across 2+ linked tables via `RelationshipModel.resolve_query_frame()` or explicit join keys (`left`, `inner`, `full`).
5. **Union / Append (`union`):** Vertically stack 2+ compatible model tables with optional deduplication.
6. **Date / Calendar (`calendar`):** Generate a complete Date dimension table (`CALENDARAUTO` equivalent) inferred from a source date column or explicit start/end dates.
7. **SQL Query (`sql`):** Sandboxed, **read-only** Polars `SQLContext` `SELECT` / `WITH ... SELECT` query across all loaded model tables. Write/DDL keywords (`INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `CREATE`, `PRAGMA`, `COPY`, `ATTACH`, etc.) and multi-statement `;` queries are strictly blocked.

### 3.2 Filter Operators (with Searchable `Pick…` Unique-Values Selector)
Supported operators in Pre-Filters and Post-Filters:
`==`, `!=`, `>`, `>=`, `<`, `<=`, `in`, `not_in`, `contains`, `not_contains`, `between`, `is_not_null`, `is_null`.

Every filter row includes a **Pick…** button that loads up to 500 sorted unique values for the chosen column into a searchable checklist. Selecting 2 or more values automatically fills the comma-separated list and upgrades `==` → `in` (or `!=` → `not_in`).

### 3.3 Aggregations in Summarize & Score
- **Standard Aggregations:** `sum`, `avg` (or `mean`), `median`, `min`, `max`, `count`, `count_distinct`, `stddev`, `first`, `last`.
- **Conditional Aggregations** (evaluate a boolean `Condition Formula` per row before aggregating):
  - `count_if` — count of rows in the group where `condition` is `TRUE`
  - `pct_if` — percentage (`0.0`–`100.0`) of rows in the group where `condition` is `TRUE`
  - `sum_if` — sum of `column` for rows where `condition` is `TRUE`
  - `avg_if` — mean of `column` for rows where `condition` is `TRUE`

### 3.4 Table-Wide / Window Macros (Post-Aggregation Formulas)
Inside **Chained Post-Agg Formulas** (and **Filter & Computed**), all 42 functions in Section 2.3 are available **plus** these 10 table-wide macros:

| Macro | Signature | Description & Example |
| :--- | :--- | :--- |
| `COL_MIN` | `COL_MIN(col)` | Minimum value of `col` across the entire derived table |
| `COL_MAX` | `COL_MAX(col)` | Maximum value of `col` across the entire derived table |
| `COL_AVG` | `COL_AVG(col)` | Mean value of `col` across the entire derived table |
| `COL_SUM` | `COL_SUM(col)` | Sum of `col` across the entire derived table |
| `COL_MEDIAN` | `COL_MEDIAN(col)` | Median of `col` across the entire derived table |
| `PCT_OF_TOTAL` | `PCT_OF_TOTAL(col)` | `100 * col / COL_SUM(col)` (returns `0` if total is `0`) |
| `MIN_MAX_SCALE` | `MIN_MAX_SCALE(col, lo=0, hi=100)` | Linearly rescales `col` across rows into `[lo, hi]` (returns `lo` if constant) |
| `RANK` / `RANK_DESC` | `RANK(col)` | Dense rank descending (`1` = highest value) |
| `RANK_ASC` | `RANK_ASC(col)` | Dense rank ascending (`1` = lowest value) |

> **Auto-Refresh & Dependency Order:** Derived table recipes are saved on `ModelTable.derivation_recipe` inside `.lyt` sessions. When you refresh upstream source data (`Vault & Sync` / Refresh Data), derived tables automatically recompute in topological dependency order (with cycle detection) before dashboard visuals regenerate.

---

## 4. Semantic Metric Measures (`metric_engine.py`)

### 4.1 References & Syntax
- **Qualified column:** `Sales.Revenue` or ``Sales.`Net Revenue` `` (recommended in multi-table models)
- **Unqualified column:** `Revenue` (resolves against the model's default fact table)
- **Saved Measure Composition:** Reference another saved metric by `[Metric Name]` (e.g. `DIVIDE([Gross Profit], [Total Revenue])`). Circular references are automatically detected and blocked at compile time.

### 4.2 Base Aggregate Functions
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

### 4.3 Row-Iterator Functions (Power BI-Compatible)
Evaluate a row-level expression (including `RELATED(Dim.Col)`) over a table before aggregating:
- `SUMX(Table, expr)` — e.g. `SUMX(Sales, Sales.Qty * RELATED(Products.UnitCost))`
- `AVERAGEX(Table, expr)`
- `MINX(Table, expr)`
- `MAXX(Table, expr)`
- `COUNTX(Table, expr)`

### 4.4 Filter Context Control
- `CALCULATE(expr, filter1, filter2, ...)` — Evaluates `expr` under modified filter context (overrides conflicting slicer filters on the same column).
- `KEEPFILTERS(cond)` — Inside `CALCULATE`, intersects `cond` with active slicers instead of overriding them.
- `ALL(Table)` / `ALL(Table.Col)` — Removes all filters from a table or column (ideal for `% of Grand Total`).
- `ALLSELECTED(Table.Col)` — Removes visual axis grouping while preserving external slicer selections (ideal for `% of Selected Total`).
- `USERELATIONSHIP(From.Col, To.Col)` — Temporarily activates an inactive relationship for the duration of a `CALCULATE` expression (e.g., Ship Date vs. Order Date).

### 4.5 Time Intelligence Functions
Requires a marked Date Table (or auto-detected date column):
- `TOTALYTD(expr, DateCol)` / `TOTALQTD(expr, DateCol)` / `TOTALMTD(expr, DateCol)`
- `SAMEPERIODLASTYEAR(expr, DateCol)`
- `PREVIOUSMONTH(expr, DateCol)` / `PREVIOUSQUARTER(expr, DateCol)` / `PREVIOUSYEAR(expr, DateCol)`
- `DATEADD(expr, DateCol, offset, unit)` (`"day"`, `"month"`, `"quarter"`, `"year"`)
- `ROLLING_AVG(expr, DateCol, window)` / `ROLLING_SUM(expr, DateCol, window)`

### 4.6 Post-Aggregation Scalar Functions
Any aggregate or measure result can be combined using:
`+`, `-`, `*`, `/`, `DIVIDE(a, b, fallback)`, `IF(cond, a, b)`, `ABS(x)`, `ROUND(x, n)`, `CLAMP(x, lo, hi)`, `COALESCE(a, b)`.

---

## 5. Worked Examples

### 5.1 EU Energy Insights Scorecard Table (Derived Table — Summarize & Score)
From `historical_weather_data.csv`, build an 8-city executive scorecard table:
- **Group By:** `city`
- **Pre-Filter:** `city` `in` `Athens, Berlin, London, Madrid, Oslo, Paris, Rome, Warsaw` *(use **Pick…**)*
- **Aggregations:**
  - `avg_solar` = `avg(shortwave_radiation_sum_mj_m2)`
  - `avg_wind` = `avg(mean_wind_speed_10m_kmh)`
  - `doldrums_pct` = `pct_if` where `AND(shortwave_radiation_sum_mj_m2 < 5, mean_wind_speed_10m_kmh < 8)`
- **Chained Post-Agg Formulas:**
  1. `Generation Capacity Score`:
     ```text
     ROUND(CLAMP(MIN_MAX_SCALE(avg_solar, 40, 90) * 0.7 + MIN_MAX_SCALE(avg_wind, 40, 90) * 0.3, 0, 100), 2)
     ```
  2. `Reliability Score`:
     ```text
     ROUND(CLAMP(100 - doldrums_pct * 2, 0, 100), 2)
     ```
  3. `Investment Viability Score`:
     ```text
     IF(AND([Generation Capacity Score] >= 70, [Reliability Score] >= 85), "🟢 High Viability", IF([Generation Capacity Score] >= 55, "🟡 Moderate Viability", "🔴 Low Viability"))
     ```
- **Keep only columns:** `city, Generation Capacity Score, Reliability Score, Investment Viability Score`
- **Auto-link to source table:** Checked → links `city` to `historical_weather_data.city` so Board Canvas slicers filter both the weather charts and the **Data Table** visual together.

### 5.2 Gross Margin % (Cross-Table Semantic Metric)
```text
DIVIDE(
    SUM(Sales.Revenue) - SUMX(Sales, Sales.Qty * RELATED(Products.UnitCost)),
    SUM(Sales.Revenue),
    0
)
```

### 5.3 Year-over-Year Revenue Growth %
```text
DIVIDE(
    SUM(Sales.Revenue) - SAMEPERIODLASTYEAR(SUM(Sales.Revenue), Calendar.date),
    SAMEPERIODLASTYEAR(SUM(Sales.Revenue), Calendar.date),
    0
)
```

### 5.4 Share of Selected Market (% of Visual Total)
```text
DIVIDE(
    SUM(Sales.Revenue),
    CALCULATE(SUM(Sales.Revenue), ALLSELECTED(Products.Category)),
    0
)
```

### 5.5 Customer Churn Rate (Conditional Count / Distinct Customers)
```text
DIVIDE(
    COUNT_IF(Customers.Status == "Churned"),
    COUNT_DISTINCT(Customers.CustomerID),
    0
)
```

---

## 6. Known Limitations & In-App vs. HTML Export Notes
- **Standalone HTML Export:** Interactive slicers in exported HTML dashboards dynamically re-aggregate standard metrics, Data Tables, and Pivot Tables in-browser. Complex multi-table `USERELATIONSHIP` or Time Intelligence measures export with their current computed values and respond to single-table filters.
- **SQL Mode Scope:** Derived Table SQL queries execute strictly in-memory against loaded model tables via Polars `SQLContext`; they cannot read external files or mutate database connections.
