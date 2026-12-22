"""Fast Polars-first geospatial profiling, parsing, diagnostics, and aggregation.

This module supplies Lytrize's zero-telemetry offline spatial helpers without
requiring heavy native GIS dependencies (GDAL/Fiona/Shapely). Expressions stay
inside Polars' Rust execution engine wherever possible so 1M+ row datasets
remain interactive.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

import polars as pl

_ASSETS_DIR = Path(__file__).resolve().parents[1] / "assets" / "echarts" / "maps" / "natural-earth"

# DMS / hemisphere regex: accepts forms like 40°26'46.3"N, 40 26 46 N, -74.006°W
_DMS_RE = (
    r"^\s*([+-]?\d+(?:\.\d+)?)\s*[°d\s]\s*"
    r"(?:(\d+(?:\.\d+)?)\s*['′m\s]\s*)?"
    r"(?:(\d+(?:\.\d+)?)\s*(?:\"|″|''|s)?\s*)?"
    r"([NSEWnsew])?\s*$"
)

# Signed decimal with optional degree mark and hemisphere suffix, e.g. "40.7128° N"
_HEM_DEC_RE = r"^\s*([+-]?\d+(?:\.\d+)?)\s*°?\s*([NSEWnsew])\s*$"


def is_coordinate_dtype_valid(dtype: Any) -> bool:
    """Return True only when *dtype* can carry geographic coordinates.

    Boolean columns are strictly excluded even though Python/Polars sometimes
    coerce booleans into 0/1 numerics.
    """
    if dtype is None or dtype == pl.Boolean:
        return False
    try:
        if dtype.is_numeric():
            return True
    except Exception:
        return False
    string_types = tuple(
        t for t in (getattr(pl, "String", None), getattr(pl, "Utf8", None),
                    getattr(pl, "Categorical", None))
        if t is not None
    )
    return dtype in string_types


def parse_coordinate_expr(col_name: str, dtype: Any) -> pl.Expr:
    """Return a vectorized Float64 Polars expression for a coordinate column.

    Fast path: native numeric columns (excluding Boolean) cast directly to Float64.
    String path: accepts signed decimals, trailing degree marks/hemispheres
    (``40.71° N``), and DMS coordinates (``40°26'46.3"N``) without Python UDFs.
    """
    if dtype == pl.Boolean:
        return pl.lit(None, dtype=pl.Float64)
    try:
        if dtype is not None and dtype.is_numeric():
            return pl.col(col_name).cast(pl.Float64, strict=False).fill_nan(None)
    except Exception:
        pass

    txt = pl.col(col_name).cast(pl.String, strict=False).str.strip_chars()
    plain = (
        txt.str.replace_all(r"°|\s+", "")
        .cast(pl.Float64, strict=False)
        .fill_nan(None)
    )

    hem_val = txt.str.extract(_HEM_DEC_RE, 1).cast(pl.Float64, strict=False)
    hem_dir = txt.str.extract(_HEM_DEC_RE, 2).str.to_uppercase()
    hem_signed = (
        pl.when(hem_val.is_not_null())
        .then(
            pl.when(hem_dir.is_in(["S", "W"]))
            .then(-hem_val.abs())
            .otherwise(hem_val)
        )
        .otherwise(None)
    )

    deg = txt.str.extract(_DMS_RE, 1).cast(pl.Float64, strict=False)
    mins = txt.str.extract(_DMS_RE, 2).cast(pl.Float64, strict=False).fill_null(0.0)
    secs = txt.str.extract(_DMS_RE, 3).cast(pl.Float64, strict=False).fill_null(0.0)
    dms_dir = txt.str.extract(_DMS_RE, 4).str.to_uppercase()
    dms_mag = deg.abs() + (mins / 60.0) + (secs / 3600.0)
    dms_sign = (
        pl.when(dms_dir.is_in(["S", "W"]) | (deg < 0))
        .then(-1.0)
        .otherwise(1.0)
    )
    dms_val = (
        pl.when(
            deg.is_not_null()
            & (mins >= 0.0) & (mins < 60.0)
            & (secs >= 0.0) & (secs < 60.0)
            & (dms_dir.is_in(["N", "S", "E", "W"]) | txt.str.contains(r"[°'\"′″]"))
        )
        .then(dms_mag * dms_sign)
        .otherwise(None)
    )
    return pl.coalesce([plain, hem_signed, dms_val]).fill_nan(None)


def compute_coordinate_diagnostics(
    frame: pl.LazyFrame,
    lat_expr: pl.Expr,
    lon_expr: pl.Expr,
) -> dict[str, Any]:
    """Compute coordinate validation & swap counters in one Polars scan.

    Zero coordinates ``(0, 0)`` are counted and preserved as valid records.
    """
    lat_c = lat_expr.alias("__diag_lat")
    lon_c = lon_expr.alias("__diag_lon")
    base = frame.select(lat_c, lon_c)
    finite = pl.col("__diag_lat").is_finite() & pl.col("__diag_lon").is_finite()
    in_range = (
        pl.col("__diag_lat").is_between(-90.0, 90.0)
        & pl.col("__diag_lon").is_between(-180.0, 180.0)
    )
    valid = finite & in_range
    swapped = (
        finite
        & (pl.col("__diag_lat").abs() > 90.0)
        & (pl.col("__diag_lat").abs() <= 180.0)
        & (pl.col("__diag_lon").abs() <= 90.0)
    )
    row = base.select(
        pl.len().alias("total_rows"),
        valid.cast(pl.Int64).sum().alias("valid_rows"),
        (valid & (pl.col("__diag_lat") == 0.0) & (pl.col("__diag_lon") == 0.0))
        .cast(pl.Int64).sum().alias("zero_coord_rows"),
        (finite & ~in_range).cast(pl.Int64).sum().alias("out_of_range_rows"),
        (~finite).cast(pl.Int64).sum().alias("null_or_unparseable_rows"),
        swapped.cast(pl.Int64).sum().alias("swapped_candidate_rows"),
    ).collect().to_dicts()[0]

    total = int(row.get("total_rows") or 0)
    valid_n = int(row.get("valid_rows") or 0)
    excluded = max(0, total - valid_n)
    excluded_pct = round((excluded * 100.0 / total), 2) if total > 0 else 0.0
    out_of_range = int(row.get("out_of_range_rows") or 0)
    null_unp = int(row.get("null_or_unparseable_rows") or 0)
    swapped_n = int(row.get("swapped_candidate_rows") or 0)
    zero_n = int(row.get("zero_coord_rows") or 0)

    return {
        "total_rows": total,
        "valid_rows": valid_n,
        "zero_coord_rows": zero_n,
        "out_of_range_rows": out_of_range,
        "null_or_unparseable_rows": null_unp,
        "swapped_candidate_rows": swapped_n,
        "excluded_rows": excluded,
        "excluded_pct": excluded_pct,
        "swap_likely": bool(swapped_n > 0 and (valid_n == 0 or swapped_n > valid_n * 0.2)),
    }


def _col_name_tokens(name: str) -> set[str]:
    # Split snake_case / punctuation AND camelCase boundaries ("merchLat" -> "merch", "lat")
    """Perform col name tokens."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(name))
    return {t for t in re.split(r"[^a-z0-9]+", spaced.lower()) if t}


def _matches_any(tokens: set[str], lower: str, exact: tuple[str, ...], substr: tuple[str, ...]) -> bool:
    """Perform matches any."""
    if tokens & set(exact):
        return True
    return any(s in lower for s in substr)


def _match_country_alias(norm_text: str, country_aliases: dict[str, str]) -> Optional[str]:
    """Match country alias."""
    if not norm_text or not country_aliases:
        return None
    found = country_aliases.get(norm_text)
    if found:
        return found
    words = norm_text.split()
    if len(words) > 1 and words[0] == "the":
        found = country_aliases.get(" ".join(words[1:]))
        if found:
            return found
    for size in (3, 2):
        if len(words) >= size:
            found = country_aliases.get(" ".join(words[:size]))
            if found:
                return found
    return country_aliases.get(words[-1]) if words else None


def normalize_place_text(value: Any) -> str:
    """Fold Unicode accents (München -> munchen) and strip non-alphanumeric noise."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


@lru_cache(maxsize=1)
def load_city_gazetteer() -> dict[str, Any]:
    """Load the bundled offline world cities & Admin-1 centroid gazetteer."""
    path = _ASSETS_DIR / "cities_gazetteer.json"
    if not path.is_file():
        return {
            "admin1_centers": {},
            "us_state_centers": {},
            "city_entries": {},
            "city_aliases": {},
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {
        "admin1_centers": {},
        "us_state_centers": {},
        "city_entries": {},
        "city_aliases": {},
    }


def _clean_city_candidates(raw_name: Any) -> tuple[list[str], list[str]]:
    """Extract ordered clean city candidates and any trailing comma qualifiers."""
    txt = str(raw_name or "").strip()
    if not txt:
        return [], []
    # Strip trailing parenthetical qualifiers like "London (UK)" or "Los Angeles [LAX]"
    stripped = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", txt).strip()
    comma_parts = [p.strip() for p in stripped.split(",") if p.strip()]
    base = comma_parts[0] if comma_parts else stripped
    qualifiers = [normalize_place_text(p) for p in comma_parts[1:] if normalize_place_text(p)]

    candidates: list[str] = []
    seen: set[str] = set()

    def push(val: str) -> None:
        nv = normalize_place_text(val)
        if nv and nv not in seen:
            seen.add(nv)
            candidates.append(nv)

    push(base)
    push(stripped)
    for variant in (
        re.sub(r"^(?:city\s+of|greater|municipality\s+of|metro(?:politan)?)\s+", "", base, flags=re.I),
        re.sub(r"\s+(?:city|municipality|metro|metropolitan area)$", "", base, flags=re.I),
        re.sub(r"^st\.?\s+", "Saint ", base, flags=re.I),
        re.sub(r"^saint\s+", "St ", base, flags=re.I),
        re.sub(r"^ft\.?\s+", "Fort ", base, flags=re.I),
        re.sub(r"^mt\.?\s+", "Mount ", base, flags=re.I),
    ):
        push(variant)
    return candidates, qualifiers


def _parse_coord_alias(target: Any) -> Optional[list[float]]:
    """Parse manual coordinate overrides like ``47.27, 11.40`` -> ``[lon, lat]``."""
    m = re.match(r"^\s*([+-]?\d+(?:\.\d+)?)\s*[,;\s]\s*([+-]?\d+(?:\.\d+)?)\s*$", str(target or ""))
    if not m:
        return None
    a, b = float(m.group(1)), float(m.group(2))
    if -90.0 <= a <= 90.0 and -180.0 <= b <= 180.0:
        return [round(b, 4), round(a, 4)]
    if -180.0 <= a <= 180.0 and -90.0 <= b <= 90.0:
        return [round(a, 4), round(b, 4)]
    return None


def resolve_place_coordinates(
    raw_value: Any,
    lookup: dict[str, Any],
    *,
    country_hint: Any = None,
    state_hint: Any = None,
    custom_aliases: Optional[dict[str, str]] = None,
    allow_admin1: bool = True,
    allow_country: bool = True,
) -> Optional[list[float]]:
    """Decode a city, state/province, or country string to offline ``[lon, lat]``.

    Handles Unicode accents, parentheticals, ``"City, Country/State"`` strings,
    historical/endonym aliases, Admin-1/country centroids, and disambiguation via
    sibling dataset *country_hint* / *state_hint* columns.
    """
    raw_str = str(raw_value or "").strip()
    if not raw_str:
        return None

    gaz = load_city_gazetteer()
    city_entries = gaz.get("city_entries") or {}
    city_aliases = gaz.get("city_aliases") or {}
    country_aliases = lookup.get("country_aliases") or {}
    country_centers = lookup.get("country_centers") or {}
    admin1_aliases = lookup.get("admin1_aliases") or lookup.get("us_state_aliases") or {}
    state_aliases = lookup.get("us_state_aliases") or {}
    admin1_centers = lookup.get("admin1_centers") or gaz.get("admin1_centers") or {}
    state_centers = lookup.get("us_state_centers") or gaz.get("us_state_centers") or {}

    norm_raw = normalize_place_text(raw_str)
    if custom_aliases and norm_raw in custom_aliases:
        alias_val = custom_aliases[norm_raw]
        coord = _parse_coord_alias(alias_val)
        if coord:
            return coord
        raw_str = str(alias_val)

    candidates, qualifiers = _clean_city_candidates(raw_str)

    # Resolve ISO3 country disambiguation code from sibling column or trailing qualifier
    hint_iso3: Optional[str] = None
    for q in ([country_hint] if country_hint is not None else []) + qualifiers:
        nq = normalize_place_text(q)
        if nq:
            hint_iso3 = _match_country_alias(nq, country_aliases)
            if hint_iso3:
                break
    state_norm = normalize_place_text(state_hint) if state_hint is not None else ""
    if not hint_iso3 and state_norm and state_norm in state_aliases:
        hint_iso3 = "USA"

    # 1. Exact/alias match in bundled world cities gazetteer
    for cand in candidates:
        keys_to_try = [cand]
        aliased = city_aliases.get(cand)
        if aliased and aliased not in keys_to_try:
            keys_to_try.append(aliased)
        if hint_iso3:
            for k in keys_to_try:
                entries = city_entries.get(k)
                if entries:
                    for entry in entries:
                        if len(entry) >= 3 and entry[2] == hint_iso3:
                            return [float(entry[0]), float(entry[1])]
        for k in keys_to_try:
            entries = city_entries.get(k)
            if entries:
                entry = entries[0]
                return [float(entry[0]), float(entry[1])]

    # 2. Admin-1 / city-state / state-province fallback
    if allow_admin1:
        admin_keys = []
        for cand in candidates:
            if country_hint:
                nh = normalize_place_text(country_hint)
                if nh:
                    admin_keys.append(f"{nh} {cand}")
                    admin_keys.append(f"{cand} {nh}")
            admin_keys.append(cand)
        for ak in admin_keys:
            key = admin1_aliases.get(ak) or state_aliases.get(ak)
            if key:
                center = admin1_centers.get(key) or state_centers.get(key)
                if center:
                    return [float(center[0]), float(center[1])]

    # 3. Country center fallback
    if allow_country:
        for cand in candidates:
            ck = _match_country_alias(cand, country_aliases)
            if ck and ck in country_centers:
                pt = country_centers[ck]
                return [float(pt[0]), float(pt[1])]
    return None


def profile_geo_columns(
    frame: pl.LazyFrame,
    schema: dict[str, Any],
    lookup: Optional[dict[str, Any]] = None,
    row_id: Optional[str] = None,
) -> dict[str, Any]:
    """Profile dataset columns into semantic geographic roles without blocking UI.

    Runs only bounded metadata + head(512) sampling + range checks on candidate
    numeric coordinate columns so latency stays under ~10ms even on 1M+ rows.
    """
    names = [str(c) for c in schema.keys() if c != row_id]
    head_df = frame.select(names).head(512).collect() if names else pl.DataFrame()

    country_aliases = (lookup or {}).get("country_aliases") or {}
    admin1_aliases = (lookup or {}).get("admin1_aliases") or (lookup or {}).get("us_state_aliases") or {}

    roles: dict[str, dict[str, Any]] = {}
    lat_cands: list[tuple[float, str, str]] = []
    lon_cands: list[tuple[float, str, str]] = []
    # (boundary_priority, confidence, col, role_type, reason)
    # Countries & Admin-1 states carry bundled polygons so they rank above city.
    region_cands: list[tuple[int, float, str, str, str]] = []
    geom_cands: list[tuple[float, str, str]] = []
    num_measures: list[str] = []
    date_cols: list[str] = []
    categories: list[str] = []

    range_exprs = []
    numeric_check_cols = []
    for col in names:
        dtype = schema.get(col)
        if dtype is None or dtype == pl.Boolean:
            if dtype == pl.Boolean:
                roles[col] = {"role": "category", "confidence": 0.9, "reason": "Boolean flag"}
                categories.append(col)
            continue
        try:
            is_num = bool(dtype.is_numeric())
        except Exception:
            is_num = False
        if is_num:
            num_measures.append(col)
            low = col.lower()
            tok = _col_name_tokens(col)
            if _matches_any(tok, low, ("lat", "latitude", "northing"), ("latitude",)) or _matches_any(
                tok, low, ("lon", "lng", "long", "longitude", "easting"), ("longitude",)
            ):
                numeric_check_cols.append(col)
                range_exprs.append(pl.col(col).cast(pl.Float64, strict=False).min().alias(f"__min_{col}"))
                range_exprs.append(pl.col(col).cast(pl.Float64, strict=False).max().alias(f"__max_{col}"))

    ranges: dict[str, tuple[Optional[float], Optional[float]]] = {}
    if range_exprs:
        try:
            rdict = frame.select(range_exprs).collect().to_dicts()[0]
            for col in numeric_check_cols:
                lo, hi = rdict.get(f"__min_{col}"), rdict.get(f"__max_{col}")
                ranges[col] = (
                    float(lo) if lo is not None and math.isfinite(float(lo)) else None,
                    float(hi) if hi is not None and math.isfinite(float(hi)) else None,
                )
        except Exception:
            pass

    for col in names:
        if col in roles:
            continue
        dtype = schema.get(col)
        low = col.lower()
        tok = _col_name_tokens(col)
        raw_head = (
            head_df[col].drop_nulls().to_list()
            if col in head_df.columns and head_df.height > 0
            else []
        )
        # Prefer unique sample values across the bounded 512-row window so
        # sorted datasets (e.g. first 40 rows all one city) still expose variety.
        unique_head = list(dict.fromkeys(str(v).strip() for v in raw_head if str(v).strip()))
        sample_vals = unique_head[:40] if unique_head else raw_head[:40]
        try:
            is_temporal = bool(dtype.is_temporal())
        except Exception:
            is_temporal = False
        try:
            is_num = bool(dtype.is_numeric())
        except Exception:
            is_num = False

        if is_temporal:
            roles[col] = {"role": "timestamp", "confidence": 0.95, "reason": "Temporal dtype"}
            date_cols.append(col)
            continue

        if is_num:
            lo, hi = ranges.get(col, (None, None))
            is_lat_name = _matches_any(tok, low, ("lat", "latitude"), ("latitude",))
            is_lon_name = _matches_any(tok, low, ("lon", "lng", "long", "longitude"), ("longitude",))
            if is_lat_name and (lo is None or (-90.0 <= lo <= 90.0 and -90.0 <= hi <= 90.0)):
                roles[col] = {"role": "latitude", "confidence": 0.96, "reason": "Name & range within [-90, 90]"}
                lat_cands.append((0.96, col, "Name & range within [-90, 90]"))
                continue
            if is_lon_name and (lo is None or (-180.0 <= lo <= 180.0 and -180.0 <= hi <= 180.0)):
                roles[col] = {"role": "longitude", "confidence": 0.96, "reason": "Name & range within [-180, 180]"}
                lon_cands.append((0.96, col, "Name & range within [-180, 180]"))
                continue
            if is_lat_name and lo is not None and (-180.0 <= lo <= 180.0 and -180.0 <= hi <= 180.0):
                roles[col] = {
                    "role": "latitude", "confidence": 0.72,
                    "reason": "Name suggests latitude but values exceed [-90, 90] (possible lat/lon swap)",
                }
                lat_cands.append((0.72, col, "Possible swapped lat/lon"))
                continue
            if _matches_any(tok, low, ("easting", "proj_x", "x_m"), ("easting",)):
                roles[col] = {"role": "projected_x", "confidence": 0.85, "reason": "Projected X naming"}
                continue
            if _matches_any(tok, low, ("northing", "proj_y", "y_m"), ("northing",)):
                roles[col] = {"role": "projected_y", "confidence": 0.85, "reason": "Projected Y naming"}
                continue
            roles[col] = {"role": "measure", "confidence": 0.8, "reason": "Numeric column"}
            continue

        # String / categorical inspection
        str_samples = [str(v).strip() for v in sample_vals if str(v).strip()]
        if str_samples:
            wkt_hits = sum(
                1 for s in str_samples[:15]
                if s.upper().startswith(("POINT", "LINESTRING", "POLYGON", "MULTI", "{"))
                and ("(" in s or '"type"' in s)
            )
            if wkt_hits >= max(1, len(str_samples[:15]) // 2):
                roles[col] = {"role": "geometry", "confidence": 0.92, "reason": "WKT / GeoJSON strings"}
                geom_cands.append((0.92, col, "WKT / GeoJSON values"))
                continue
            dms_hits = sum(1 for s in str_samples[:15] if re.search(r"[°'\"′″]\s*[NSEW]?$", s, re.I))
            if dms_hits >= max(1, len(str_samples[:15]) // 2):
                if _matches_any(tok, low, ("lat", "latitude"), ("lat",)):
                    roles[col] = {"role": "latitude", "confidence": 0.9, "reason": "DMS latitude text"}
                    lat_cands.append((0.9, col, "DMS latitude text"))
                    continue
                if _matches_any(tok, low, ("lon", "lng", "long", "longitude"), ("lon", "lng")):
                    roles[col] = {"role": "longitude", "confidence": 0.9, "reason": "DMS longitude text"}
                    lon_cands.append((0.9, col, "DMS longitude text"))
                    continue

        # Natural Earth & city gazetteer lookup against unique sample values
        gaz = load_city_gazetteer()
        city_entries = gaz.get("city_entries") or {}
        city_aliases = gaz.get("city_aliases") or {}
        if str_samples and (country_aliases or admin1_aliases or city_entries):
            norms = [normalize_place_text(s) for s in str_samples]
            c_hits = sum(1 for n in norms if _match_country_alias(n, country_aliases) is not None)
            a_hits = sum(1 for n in norms if n in admin1_aliases)
            city_hits = sum(
                1 for raw in str_samples
                if any(
                    (k in city_entries or city_aliases.get(k, "") in city_entries)
                    for k in _clean_city_candidates(raw)[0]
                )
            )
            denom = max(1, len(norms))
            is_city_named = _matches_any(tok, low, ("city", "town", "locality", "municipality"), ("city",))
            if c_hits / denom >= 0.4 or _matches_any(tok, low, ("country", "nation", "iso", "iso3", "iso2"), ("country",)):
                conf = round(max(0.65, c_hits / denom), 2)
                roles[col] = {"role": "country", "confidence": conf, "reason": f"{c_hits}/{len(norms)} matched countries"}
                region_cands.append((3, conf, col, "country", roles[col]["reason"]))
                categories.append(col)
                continue
            if (not is_city_named and a_hits / denom >= 0.4) or _matches_any(tok, low, ("state", "province", "admin1", "region"), ("state", "province")):
                conf = round(max(0.65, a_hits / denom), 2)
                roles[col] = {"role": "state_province", "confidence": conf, "reason": f"{a_hits}/{len(norms)} matched Admin-1"}
                region_cands.append((2, conf, col, "state_province", roles[col]["reason"]))
                categories.append(col)
                continue
            if is_city_named or (city_hits / denom >= 0.4):
                conf = round(max(0.82 if is_city_named else 0.72, city_hits / denom), 2)
                reason_txt = (
                    f"{city_hits}/{len(norms)} matched world cities"
                    if city_hits > 0
                    else "City/place naming"
                )
                roles[col] = {"role": "city", "confidence": conf, "reason": reason_txt}
                region_cands.append((1, conf, col, "city", reason_txt))
                categories.append(col)
                continue

        if _matches_any(tok, low, ("city", "town", "locality", "municipality", "place", "location"), ("city", "locality")):
            roles[col] = {"role": "city", "confidence": 0.82, "reason": "City/place naming"}
            region_cands.append((1, 0.82, col, "city", "City/place column"))
        elif _matches_any(tok, low, ("zip", "zipcode", "postal", "postcode"), ("postal", "zip")):
            roles[col] = {"role": "postal_code", "confidence": 0.8, "reason": "Postal code naming"}
        elif _matches_any(tok, low, ("origin", "src", "from", "source"), ("origin",)):
            roles[col] = {"role": "origin", "confidence": 0.78, "reason": "Origin naming"}
        elif _matches_any(tok, low, ("dest", "destination", "dst", "to", "target"), ("dest",)):
            roles[col] = {"role": "destination", "confidence": 0.78, "reason": "Destination naming"}
        elif _matches_any(tok, low, ("route", "trip", "track", "trajectory", "vehicle"), ("route", "track")):
            roles[col] = {"role": "route_id", "confidence": 0.75, "reason": "Route/track identifier"}
        else:
            roles[col] = {"role": "category", "confidence": 0.6, "reason": "Text/category column"}
        categories.append(col)

    lat_cands.sort(reverse=True)
    lon_cands.sort(reverse=True)
    region_cands.sort(reverse=True)
    geom_cands.sort(reverse=True)

    best_lat = lat_cands[0][1] if lat_cands else None
    best_lon = next((c for _, c, _ in lon_cands if c != best_lat), None)
    best_loc = region_cands[0][2] if region_cands else None
    best_geom = geom_cands[0][1] if geom_cands else None
    swap_recommended = False
    if best_lat and best_lon and best_lat in ranges and best_lon in ranges:
        la_lo, la_hi = ranges[best_lat]
        lo_lo, lo_hi = ranges[best_lon]
        if (la_lo is not None and (la_lo < -90.0 or la_hi > 90.0)
                and lo_lo is not None and -90.0 <= lo_lo <= 90.0 and -90.0 <= lo_hi <= 90.0):
            swap_recommended = True

    if best_lat and best_lon:
        rec_mode = "Scatter (Lat/Lon)"
        reason = f"Detected coordinates ({best_lat}, {best_lon})"
    elif region_cands and region_cands[0][3] in ("country", "state_province"):
        rec_mode = "Choropleth (Location Names)"
        reason = f"Detected {region_cands[0][3]} boundaries ({best_loc})"
    elif region_cands and region_cands[0][3] == "city":
        rec_mode = "Choropleth (Location Names)"
        reason = f"Detected city locations ({best_loc})"
    elif best_geom:
        rec_mode = "GeoJSON / Geometry"
        reason = f"Detected geometry column ({best_geom})"
    else:
        rec_mode = None
        reason = "No geographic coordinates, boundaries, or geometry columns detected."

    return {
        "roles": roles,
        "recommended_mode": rec_mode,
        "reason": reason,
        "best_lat": best_lat,
        "best_lon": best_lon,
        "best_location": best_loc,
        "best_geometry": best_geom,
        "best_value": next(
            (
                c for c in num_measures
                if roles.get(c, {}).get("role") not in ("latitude", "longitude", "projected_x", "projected_y", "postal_code")
                and not (_col_name_tokens(c) & {"lat", "latitude", "lon", "lng", "long", "longitude", "seq", "sequence", "id", "zip", "postal"})
            ),
            next(
                (
                    c for c in num_measures
                    if roles.get(c, {}).get("role") not in ("latitude", "longitude", "projected_x", "projected_y")
                ),
                num_measures[0] if num_measures else None,
            ),
        ),
        "swap_recommended": swap_recommended,
        "has_geography": bool(rec_mode),
        "numeric_columns": num_measures,
        "category_columns": categories,
        "date_columns": date_cols,
    }


def classify_values(values: list[float], method: str = "linear", classes: int = 5) -> list[float]:
    """Compute numeric break thresholds for Choropleth / thematic classification.

    Supported methods: ``linear``, ``equal``, ``quantile``, ``jenks``, ``stddev``.
    Uses bounded sampling when *values* is huge so Jenks stays under ~2ms.
    """
    clean = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    if not clean:
        return [0.0, 1.0]
    lo, hi = clean[0], clean[-1]
    if hi <= lo:
        return [lo, lo + 1.0]
    k = max(2, min(9, int(classes or 5)))
    m = str(method or "linear").strip().lower()
    if m in ("equal", "equal_interval", "equal interval"):
        step = (hi - lo) / k
        return [lo + i * step for i in range(k + 1)]
    if m in ("quantile", "quantiles"):
        n = len(clean)
        breaks = [clean[min(n - 1, int(round(i * (n - 1) / k)))] for i in range(k + 1)]
        return breaks
    if m in ("stddev", "std_dev", "standard deviation"):
        mean = sum(clean) / len(clean)
        var = sum((x - mean) ** 2 for x in clean) / max(1, len(clean) - 1)
        sd = math.sqrt(var) or ((hi - lo) / 4.0)
        return [mean + (i - 2) * sd for i in range(5)]
    if m in ("jenks", "natural breaks", "natural_breaks"):
        # Deterministic down-sample to <= 400 sorted values for O(n*k) Fisher-Jenks speed
        if len(clean) > 400:
            step = (len(clean) - 1) / 399.0
            sample = [clean[int(round(i * step))] for i in range(400)]
        else:
            sample = clean
        n = len(sample)
        if n <= k:
            return sample
        mat1 = [[0] * (k + 1) for _ in range(n + 1)]
        mat2 = [[0.0] * (k + 1) for _ in range(n + 1)]
        for i in range(1, k + 1):
            mat1[1][i] = 1
            mat2[1][i] = 0.0
            for j in range(2, n + 1):
                mat2[j][i] = float("inf")
        for l in range(2, n + 1):
            s1 = 0.0
            s2 = 0.0
            w = 0
            for m_idx in range(1, l + 1):
                i3 = l - m_idx + 1
                val = sample[i3 - 1]
                s2 += val * val
                s1 += val
                w += 1
                v = s2 - (s1 * s1) / w
                i4 = i3 - 1
                if i4 != 0:
                    for j in range(2, k + 1):
                        if mat2[l][j] >= (v + mat2[i4][j - 1]):
                            mat1[l][j] = i3
                            mat2[l][j] = v + mat2[i4][j - 1]
            mat1[l][1] = 1
            mat2[l][1] = s2 - (s1 * s1) / w
        kclass = [0.0] * (k + 1)
        kclass[k] = sample[-1]
        kclass[0] = sample[0]
        count = k
        idx = n
        while count >= 2:
            pos = max(1, mat1[idx][count] - 1)
            kclass[count - 1] = sample[pos]
            idx = max(1, mat1[idx][count] - 1)
            count -= 1
        return kclass
    return [lo, hi]


def aggregate_hexbin_polars(
    frame: pl.LazyFrame,
    metric_expr: Optional[pl.Expr],
    hex_deg: float = 1.5,
    extra_aggs: Optional[list[pl.Expr]] = None,
) -> list[dict[str, Any]]:
    """Aggregate points into pointy-top geographic hexagons entirely inside Polars.

    Returns compact polygon features with center coordinates, value, row count,
    and outer ring vertices ready for WebGL polygon/extrusion or GeoJSON rendering.
    """
    r = max(0.05, min(15.0, float(hex_deg or 1.5)))
    dx = math.sqrt(3.0) * r
    dy = 1.5 * r
    binned = (
        frame.with_columns(
            ((pl.col("__ly_lat") + 90.0) / dy).round(0).cast(pl.Int32).alias("__hx_row")
        )
        .with_columns(
            (
                (pl.col("__ly_lon") + 180.0 - ((pl.col("__hx_row") % 2).cast(pl.Float64) * (dx * 0.5)))
                / dx
            ).round(0).cast(pl.Int32).alias("__hx_col")
        )
    )
    aggs: list[pl.Expr] = [pl.len().alias("__ly_count")]
    if metric_expr is not None:
        aggs.append(metric_expr.alias("__ly_metric"))
    if extra_aggs:
        aggs.extend(extra_aggs)
    grouped = binned.group_by(["__hx_row", "__hx_col"]).agg(aggs).collect()

    out: list[dict[str, Any]] = []
    angles = [math.radians(60 * i + 30) for i in range(6)]
    cos_a = [r * math.cos(a) for a in angles]
    sin_a = [r * math.sin(a) for a in angles]
    for row in grouped.to_dicts():
        hr = int(row["__hx_row"])
        hc = int(row["__hx_col"])
        clat = max(-85.0, min(85.0, (hr * dy) - 90.0))
        clon = max(-180.0, min(180.0, (hc * dx) + ((hr % 2) * (dx * 0.5)) - 180.0))
        # Compensate cosine foreshortening slightly while keeping flat-grid clean
        lat_scale = 1.0 / max(0.35, math.cos(math.radians(clat)))
        ring = [
            [
                round(max(-180.0, min(180.0, clon + cos_a[i] * min(2.2, lat_scale))), 4),
                round(max(-85.0, min(85.0, clat + sin_a[i])), 4),
            ]
            for i in range(6)
        ]
        ring.append(ring[0])
        val = row.get("__ly_metric")
        if val is None:
            val = row.get("__ly_count", 0)
        try:
            fval = float(val)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(fval):
            continue
        out.append({
            "lon": round(clon, 4),
            "lat": round(clat, 4),
            "value": fval,
            "count": int(row.get("__ly_count") or 0),
            "ring": ring,
            "row": row,
        })
    return out


def parse_wkt_or_geojson_geometry(raw: Any) -> Optional[dict[str, Any]]:
    """Parse a GeoJSON geometry object/string or standard WKT string into GeoJSON."""
    if raw is None:
        return None
    if isinstance(raw, dict):
        if raw.get("type") == "Feature":
            return raw.get("geometry")
        if raw.get("type") in (
            "Point", "MultiPoint", "LineString", "MultiLineString",
            "Polygon", "MultiPolygon", "GeometryCollection",
        ):
            return raw
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            return parse_wkt_or_geojson_geometry(parsed)
        except Exception:
            return None
    up = text.upper()
    m = re.match(r"^(POINT|LINESTRING|POLYGON|MULTIPOINT|MULTILINESTRING|MULTIPOLYGON)\s*(?:Z|M|ZM)?\s*\((.*)\)$", up, re.S)
    if not m:
        return None
    kind, body = m.group(1), m.group(2)

    def _pts(seg: str) -> list[list[float]]:
        out = []
        for token in seg.split(","):
            parts = token.strip().split()
            if len(parts) >= 2:
                try:
                    out.append([float(parts[0]), float(parts[1])])
                except ValueError:
                    continue
        return out

    if kind == "POINT":
        pts = _pts(body)
        return {"type": "Point", "coordinates": pts[0]} if pts else None
    if kind == "MULTIPOINT":
        paren_groups = re.findall(r"\(([^()]+)\)", body)
        pts = []
        if paren_groups:
            for grp in paren_groups:
                pts.extend(_pts(grp))
        else:
            pts = _pts(body)
        return {"type": "MultiPoint", "coordinates": pts} if pts else None
    if kind == "LINESTRING":
        pts = _pts(body)
        return {"type": "LineString", "coordinates": pts} if len(pts) >= 2 else None
    if kind == "POLYGON":
        rings = [_pts(r) for r in re.findall(r"\(([^()]+)\)", "(" + body + ")") if r.strip()]
        rings = [r for r in rings if len(r) >= 3]
        return {"type": "Polygon", "coordinates": rings} if rings else None
    if kind == "MULTILINESTRING":
        lines = [_pts(r) for r in re.findall(r"\(([^()]+)\)", body) if r.strip()]
        lines = [ln for ln in lines if len(ln) >= 2]
        return {"type": "MultiLineString", "coordinates": lines} if lines else None
    if kind == "MULTIPOLYGON":
        polys = []
        for poly_txt in re.findall(r"\(\((.+?)\)\)", "(" + body + ")", re.S):
            rings = [_pts(r) for r in re.findall(r"\(([^()]+)\)", "(" + poly_txt + ")") if r.strip()]
            rings = [r for r in rings if len(r) >= 3]
            if rings:
                polys.append(rings)
        return {"type": "MultiPolygon", "coordinates": polys} if polys else None
    return None
