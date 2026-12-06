"""modules/analysis/data_quality.py

Headless module: every function is pure (DataFrame in, results/new
DataFrame out). No Streamlit, no session state. Summary chart generation
(``run_data_quality``) matches the standard ``(title, fig)`` contract
used by every other analysis runner. Cleaning actions (drop NA, drop
duplicates, delete specific rows) are exposed as separate pure functions
so the Qt data-cleaning UI can call them directly and push the result
through ``SessionBridge.set_df()`` itself.
"""


import pandas as pd
from services.polars_engine import PolarsDataset, ensure_dataset, pl
from services.polars_chart_service import build_data_quality_charts


# ── Pure summary/detection helpers ──────────────────────────────────────

def missing_summary(df) -> pd.DataFrame:
    """Return a table of (Column, Missing Count, Missing %) for columns with NAs."""
    if isinstance(df, pl.DataFrame):
        total = df.height
        rows = []
        for col in df.columns:
            mc = int(df[col].null_count())
            if mc > 0:
                rows.append({
                    "Column": col,
                    "Missing Count": mc,
                    "Missing %": round(mc / total * 100, 2) if total else 0.0,
                })
        rows.sort(key=lambda r: r["Missing Count"], reverse=True)
        return pd.DataFrame(rows, columns=["Column", "Missing Count", "Missing %"])
    mc = df.isnull().sum().reset_index()
    mc.columns = ["Column", "Missing Count"]
    mc["Missing %"] = (mc["Missing Count"] / len(df) * 100).round(2) if len(df) else 0.0
    mc = mc[mc["Missing Count"] > 0].sort_values("Missing Count", ascending=False)
    return mc.reset_index(drop=True)


def missing_row_mask(df):
    """Return a boolean mask of rows that contain at least one missing value."""
    if isinstance(df, pl.DataFrame):
        if not df.columns:
            return pl.Series("__missing__", [], dtype=pl.Boolean)
        return df.select(pl.any_horizontal(pl.all().is_null()).alias("__missing__")).to_series()
    return df.isnull().any(axis=1)


def duplicate_count(df, pk_col: str = None) -> int:
    """Return the number of duplicate rows, optionally scoped to *pk_col*."""
    if isinstance(df, pl.DataFrame):
        sub = df.select([pk_col]) if pk_col else df
        return int(sub.is_duplicated().sum()) if sub.height else 0
    subset = [pk_col] if pk_col else None
    return int(df.duplicated(subset=subset).sum())


def duplicate_rows(df, pk_col: str = None):
    """Return all rows involved in a duplicate group, optionally scoped to *pk_col*."""
    if isinstance(df, pl.DataFrame):
        sub = df.select([pk_col]) if pk_col else df
        return df.filter(sub.is_duplicated()).sort(list(df.columns))
    subset = [pk_col] if pk_col else None
    mask = df.duplicated(subset=subset, keep=False)
    return df[mask].sort_values(by=list(df.columns))


# ── Pure cleaning actions (return a NEW DataFrame; caller applies it) ──

def clean_dropna(df, subset: list = None):
    """Return a copy of *df* with rows containing NA dropped (optionally scoped to *subset*)."""
    if isinstance(df, pl.DataFrame):
        return df.drop_nulls(subset=subset)
    return df.dropna(subset=subset).reset_index(drop=True)


def drop_duplicate_rows(df, subset: list = None, keep: str = "first"):
    """Return a copy of *df* with duplicate rows removed."""
    if isinstance(df, pl.DataFrame):
        pl_keep = "none" if keep is False else keep
        return df.unique(subset=subset, keep=pl_keep, maintain_order=True)
    return df.drop_duplicates(subset=subset, keep=keep).reset_index(drop=True)


def delete_rows(df, indices: list):
    """Return a copy of *df* with the given row indices removed."""
    if isinstance(df, pl.DataFrame):
        idx_list = [int(i) for i in indices]
        return (
            df.with_row_index("__ly_drop_idx")
            .filter(~pl.col("__ly_drop_idx").is_in(idx_list))
            .drop("__ly_drop_idx")
        )
    return df.drop(index=list(indices)).reset_index(drop=True)


# ── Standard runner entry point (used by services/analysis_service.py) ──

def run_data_quality(df, **kwargs) -> list:
    """Return summary charts for missing values and duplicate rows.

    Pure: no rendering, no cleaning actions -- this only returns
    ``(title, fig)`` summary charts. Interactive cleaning (dropping NA,
    deleting duplicates/rows) is handled by the standalone functions
    above, called directly from the Qt data-cleaning page.
    """
    dataset = (df if isinstance(df, PolarsDataset)
               else ensure_dataset(df, source="data-quality"))
    return [(model["title"], model)
            for model in build_data_quality_charts(dataset)]
