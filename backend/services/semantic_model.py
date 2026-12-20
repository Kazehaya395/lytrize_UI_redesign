"""backend/services/semantic_model.py -- Reusable Semantic Layer & Metric Catalog.

Defines Lytrize's lightweight semantic objects:
- ``MetricSpec``: a reusable, filter-context-aware dynamic calculation (ratio,
  conditional sum/count, % of total, cross-table/multi-fact aggregate) stored
  on the model (or session) and consumable by any Chart, Pivot Table, KPI card,
  or exported HTML report.
- ``SemanticCatalog``: container for saved ``MetricSpec`` definitions with
  JSON serialization, lookup by ID or display name, and backward compatibility
  with v1 sessions.
"""

from __future__ import annotations

import re

import datetime as _dt
import math
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


METRIC_REF_PREFIX = "metric:"
VALID_FORMAT_TYPES = ("auto", "number", "integer", "percent", "currency")
VALID_UNITS = ("auto", "none", "thousands", "millions", "billions", "trillions")
_UNIT_ALIASES = {
    "k": "thousands",
    "thousand": "thousands",
    "m": "millions",
    "million": "millions",
    "b": "billions",
    "billion": "billions",
    "t": "trillions",
    "trillion": "trillions",
    "raw": "none",
}


def new_metric_id() -> str:
    """Return a short collision-resistant Metric identifier."""
    return f"m_{uuid.uuid4().hex[:8]}"


def is_metric_ref(value: Any) -> bool:
    """Return True if *value* is an explicit ``metric:<id>`` reference string."""
    return isinstance(value, str) and value.startswith(METRIC_REF_PREFIX) and len(value) > len(METRIC_REF_PREFIX)


def metric_id_from_ref(value: str) -> str:
    """Extract the bare metric ID from a ``metric:<id>`` reference string."""
    if is_metric_ref(value):
        return value[len(METRIC_REF_PREFIX):]
    return str(value or "").strip()


def make_metric_ref(metric_id: str) -> str:
    """Build a canonical ``metric:<id>`` reference string."""
    mid = str(metric_id or "").strip()
    return mid if mid.startswith(METRIC_REF_PREFIX) else f"{METRIC_REF_PREFIX}{mid}"


@dataclass
class MetricSpec:
    """A reusable, filter-context-aware analytical calculation."""

    name: str
    formula: str
    id: str = field(default_factory=new_metric_id)
    format_type: str = "auto"          # "auto" | "number" | "percent" | "currency"
    units: str = "auto"                # "auto" | "none" | "thousands" | "millions" | "billions" | "trillions"
    decimals: Any = "auto"             # "auto" or int 0..6
    prefix: str = ""
    suffix: str = ""
    description: str = ""
    table_hint: str = ""               # optional default table for bare column resolution
    folder: str = ""
    created_at: str = field(default_factory=lambda: _dt.datetime.now().isoformat(timespec="seconds"))
    number_format: Optional[str] = field(default=None, repr=False)
    unit: Optional[str] = field(default=None, repr=False)
    grain_table: Optional[str] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.number_format is not None and self.format_type == "auto":
            self.format_type = str(self.number_format)
        self.number_format = self.format_type
        if self.unit is not None and self.units == "auto":
            self.units = str(self.unit)
        self.unit = self.units
        if self.grain_table is not None and not self.table_hint:
            self.table_hint = str(self.grain_table)
        self.grain_table = self.table_hint

    def normalized_format_type(self) -> str:
        """Return a validated format_type string."""
        ft = str(self.format_type or "auto").strip().lower()
        return ft if ft in VALID_FORMAT_TYPES else "auto"

    def normalized_units(self) -> str:
        """Return a validated units string (accepts K/M/B/T aliases)."""
        u = str(self.units or "auto").strip().lower()
        u = _UNIT_ALIASES.get(u, u)
        return u if u in VALID_UNITS else "auto"

    def normalized_decimals(self) -> Any:
        """Return 'auto' or an integer in 0..6."""
        if self.decimals in (None, "", "auto"):
            return "auto"
        try:
            return max(0, min(6, int(self.decimals)))
        except (TypeError, ValueError):
            return "auto"

    def number_format_dict(self) -> dict:
        """Return a chart-compatible ``number_format`` dict."""
        return {
            "units": self.normalized_units(),
            "decimals": self.normalized_decimals(),
        }

    def format_scalar(self, value: Any) -> str:
        """Format a single scalar metric output for KPI cards or previews."""
        if value is None:
            return "--"
        try:
            num = float(value)
        except (TypeError, ValueError):
            return str(value)
        if not math.isfinite(num):
            return "--"

        ft = self.normalized_format_type()
        dec = self.normalized_decimals()
        if ft == "percent":
            pct = num * 100.0
            places = 2 if dec == "auto" else dec
            return f"{self.prefix}{pct:,.{places}f}%{self.suffix}"
        if ft == "integer":
            dec = 0

        units = self.normalized_units()
        av = abs(num)
        div, suf = 1.0, ""
        if units == "auto":
            if av >= 1e12:
                div, suf = 1e12, "T"
            elif av >= 1e9:
                div, suf = 1e9, "B"
            elif av >= 1e6:
                div, suf = 1e6, "M"
            elif av >= 1e3:
                div, suf = 1e3, "K"
        elif units == "trillions" and av >= 1e10:
            div, suf = 1e12, "T"
        elif units == "billions" and av >= 1e7:
            div, suf = (1e12, "T") if av >= 1e12 else (1e9, "B")
        elif units == "millions" and av >= 1e4:
            if av >= 1e12:
                div, suf = 1e12, "T"
            elif av >= 1e9:
                div, suf = 1e9, "B"
            else:
                div, suf = 1e6, "M"
        elif units == "thousands" and av >= 1e1:
            if av >= 1e12:
                div, suf = 1e12, "T"
            elif av >= 1e9:
                div, suf = 1e9, "B"
            elif av >= 1e6:
                div, suf = 1e6, "M"
            else:
                div, suf = 1e3, "K"

        scaled = num / div
        places = (0 if (not suf and float(scaled).is_integer()) else 2) if dec == "auto" else dec
        core = f"{scaled:,.{places}f}{suf}"
        pref = self.prefix or ("$" if ft == "currency" else "")
        return f"{pref}{core}{self.suffix}"

    def to_dict(self) -> dict:
        """Serialize to a JSON-safe dict."""
        return {
            "id": str(self.id),
            "name": str(self.name),
            "formula": str(self.formula),
            "format_type": self.normalized_format_type(),
            "units": self.normalized_units(),
            "decimals": self.normalized_decimals(),
            "prefix": str(self.prefix or ""),
            "suffix": str(self.suffix or ""),
            "description": str(self.description or ""),
            "folder": str(self.folder or ""),
            "table_hint": str(self.table_hint or ""),
            "created_at": str(self.created_at or ""),
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "MetricSpec":
        """Deserialize a ``MetricSpec`` from a dict."""
        return cls(
            id=str(raw.get("id") or new_metric_id()),
            name=str(raw.get("name") or "").strip() or "Unnamed Metric",
            formula=str(raw.get("formula") or "").strip(),
            format_type=str(raw.get("format_type") or "auto"),
            units=str(raw.get("units") or "auto"),
            decimals=raw.get("decimals", "auto"),
            prefix=str(raw.get("prefix") or ""),
            suffix=str(raw.get("suffix") or ""),
            description=str(raw.get("description") or ""),
            folder=str(raw.get("folder") or ""),
            table_hint=str(raw.get("table_hint") or ""),
            created_at=str(raw.get("created_at") or ""),
        )


class SemanticCatalog:
    """Model-wide or session-wide registry of reusable Metrics."""

    def __init__(self, metrics: Optional[List[MetricSpec]] = None) -> None:
        """Initialize the catalog with an optional list of MetricSpecs."""
        self._metrics: Dict[str, MetricSpec] = {}
        for m in (metrics or []):
            if isinstance(m, MetricSpec) and m.id:
                self._metrics[m.id] = m

    def list_metrics(self) -> List[MetricSpec]:
        """Return all registered Metrics in insertion order."""
        return list(self._metrics.values())

    def get(self, metric_id: str) -> Optional[MetricSpec]:
        """Return the MetricSpec with exact *metric_id*, or None."""
        mid = metric_id_from_ref(metric_id)
        return self._metrics.get(mid)

    def get_by_name(self, name: str) -> Optional[MetricSpec]:
        """Case-insensitive lookup by Metric display name."""
        want = str(name or "").strip().lower()
        if not want:
            return None
        for m in self._metrics.values():
            if m.name.strip().lower() == want:
                return m
        return None

    def resolve(self, ref_or_name: str) -> Optional[MetricSpec]:
        """Resolve a ``metric:<id>``, bare metric ID, ``[Metric Name]``, or plain Metric name."""
        raw = str(ref_or_name or "").strip()
        if not raw:
            return None
        if is_metric_ref(raw):
            return self.get(raw)
        if raw.startswith("[") and raw.endswith("]") and len(raw) > 2:
            hit = self.get_by_name(raw[1:-1])
            if hit is not None:
                return hit
        hit = self._metrics.get(raw)
        if hit is not None:
            return hit
        return self.get_by_name(raw)

    def upsert(self, spec: MetricSpec) -> MetricSpec:
        """Add or update a MetricSpec in the catalog."""
        if not spec.id:
            spec.id = new_metric_id()
        self._metrics[spec.id] = spec
        return spec

    def remove(self, metric_id: str) -> bool:
        """Remove a Metric by ID. Returns True if it existed."""
        mid = metric_id_from_ref(metric_id)
        return self._metrics.pop(mid, None) is not None

    def __len__(self) -> int:
        return len(self._metrics)

    def add_metric(self, spec: MetricSpec) -> MetricSpec:
        """Alias for ``upsert``."""
        return self.upsert(spec)

    def remove_metric(self, metric_id: str) -> bool:
        """Alias for ``remove``."""
        return self.remove(metric_id)

    def get_metric(self, ref_or_name: str) -> Optional[MetricSpec]:
        """Alias for ``resolve``."""
        return self.resolve(ref_or_name)

    def is_empty(self) -> bool:
        """Return True when the catalog has no registered metrics."""
        return not bool(self._metrics)

    def __bool__(self) -> bool:
        return bool(self._metrics)

    def rename_column(self, table_name: str, old_name: str, new_name: str) -> int:
        """Propagate a column rename on *table_name* into metric formulas."""
        t = str(table_name or "").strip()
        old_c = str(old_name or "").strip()
        new_c = str(new_name or "").strip()
        if not t or not old_c or not new_c or old_c == new_c:
            return 0
        updated = 0
        esc_t = re.escape(t)
        esc_old = re.escape(old_c)
        # Qualified forms: table[col] or table.col
        pat_q_bracket = re.compile(rf"(?<![A-Za-z0-9_]){esc_t}\[{esc_old}\]")
        pat_q_dot = re.compile(rf"(?<![A-Za-z0-9_]){esc_t}\.{esc_old}(?![A-Za-z0-9_])")
        # Bare bracket form [col] when metric belongs to table_name or has no table_hint
        pat_bare_bracket = re.compile(rf"(?<![A-Za-z0-9_])\[{esc_old}\]")
        for spec in self._metrics.values():
            f0 = str(spec.formula or "")
            if not f0:
                continue
            f1 = pat_q_bracket.sub(f"{t}[{new_c}]", f0)
            f1 = pat_q_dot.sub(f"{t}.{new_c}", f1)
            hint = str(spec.table_hint or "").strip()
            if not hint or hint == t:
                f1 = pat_bare_bracket.sub(f"[{new_c}]", f1)
            if f1 != f0:
                spec.formula = f1
                updated += 1
        return updated

    def to_dict(self) -> dict:
        """Serialize the catalog to a JSON-safe dict."""
        return {
            "metrics": [m.to_dict() for m in self._metrics.values()],
        }

    @classmethod
    def from_dict(cls, raw: Optional[dict]) -> "SemanticCatalog":
        """Deserialize a SemanticCatalog from a dict (tolerates None/empty)."""
        if not isinstance(raw, dict):
            return cls()
        items = [
            MetricSpec.from_dict(m)
            for m in (raw.get("metrics") or [])
            if isinstance(m, dict) and m.get("formula")
        ]
        return cls(items)

    # ── Portable Semantic Metric Packs (.lysemantic.json) ────────────────

    PACK_FORMAT = "lytrize-semantic-pack"
    PACK_VERSION = 1

    def export_pack_dict(self, *, name: str = "", description: str = "") -> dict:
        """Export metrics as a portable, data-free JSON pack for cross-workbook reuse."""
        return {
            "format": self.PACK_FORMAT,
            "version": self.PACK_VERSION,
            "exported_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            "name": str(name or "Lytrize Metrics Pack").strip(),
            "description": str(description or "").strip(),
            "metrics": [m.to_dict() for m in self._metrics.values()],
        }

    @classmethod
    def from_pack_dict(cls, raw: Any) -> tuple["SemanticCatalog", List[str]]:
        """Validate and load a ``.lysemantic.json`` pack dict. Returns ``(catalog, warnings)``."""
        warnings: List[str] = []
        if not isinstance(raw, dict):
            raise ValueError("Invalid semantic pack: expected a JSON object.")
        fmt = raw.get("format")
        if fmt and fmt != cls.PACK_FORMAT:
            warnings.append(f"Unexpected pack format '{fmt}'; attempting best-effort import.")
        raw_metrics = raw.get("metrics")
        if not isinstance(raw_metrics, list):
            raise ValueError("Invalid semantic pack: missing 'metrics' list.")
        specs: List[MetricSpec] = []
        for idx, item in enumerate(raw_metrics):
            if not isinstance(item, dict):
                warnings.append(f"Skipped entry #{idx + 1}: not an object.")
                continue
            if not str(item.get("name") or "").strip() or not str(item.get("formula") or "").strip():
                warnings.append(f"Skipped entry #{idx + 1}: missing 'name' or 'formula'.")
                continue
            specs.append(MetricSpec.from_dict(item))
        return cls(specs), warnings

    def export_pack_file(self, path: Any, *, name: str = "", description: str = "") -> str:
        """Write a portable ``.lysemantic.json`` metrics pack to disk."""
        import json
        from pathlib import Path

        dest = Path(path)
        dest.write_text(
            json.dumps(self.export_pack_dict(name=name, description=description), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        return str(dest)

    def import_pack_file(self, path: Any, *, merge: bool = True) -> tuple[int, List[str]]:
        """Import metrics from a ``.lysemantic.json`` file. Returns ``(imported_count, warnings)``."""
        import json
        from pathlib import Path

        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        incoming, warnings = self.from_pack_dict(raw)
        if not merge:
            self._metrics.clear()
        count = 0
        for spec in incoming.list_metrics():
            existing = self.get_by_name(spec.name)
            if existing is not None:
                spec.id = existing.id
            self.upsert(spec)
            count += 1
        return count, warnings


def format_scalar(
    value: Any,
    *,
    fmt: str = "auto",
    decimals: Any = 2,
    unit: str = "auto",
    prefix: str = "",
    suffix: str = "",
) -> str:
    """Format a scalar metric value using the canonical ``MetricSpec`` formatter.

    Delegating directly to ``MetricSpec.format_scalar`` guarantees 1-to-1 parity
    between Metrics Studio previews, KPI cards, and exported HTML reports.
    """
    return MetricSpec(
        name="",
        formula="",
        format_type=str(fmt or "auto"),
        units=str(unit or "auto"),
        decimals=decimals,
        prefix=str(prefix or ""),
        suffix=str(suffix or ""),
    ).format_scalar(value)
