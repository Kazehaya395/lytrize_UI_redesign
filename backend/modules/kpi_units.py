"""Shorten a KPI's headline number for display (K / M / B / T).

The value a card SHOWS is formatted at render time rather than baked into the
model, so one saved report renders the same number on the live canvas and in
the exported document -- and changing the unit does not require re-evaluating
the KPI.

Kept dependency-free so both renderers can import it without dragging the
Polars service layer along.
"""

#: The unit choices offered in the KPI dialog, in display order.
UNITS = (("Auto", "auto"), ("Thousands (K)", "K"), ("Millions (M)", "M"),
         ("Billions (B)", "B"), ("Trillions (T)", "T"))

_STEPS = (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3))


def _to_number(value):
    """Parse a display value: 91222429, "73937969.98", "91,222,429", " 42 ".

    The value on a card is usually ALREADY formatted (commas and all), so a
    plain float() would reject the very strings this function exists to
    shorten. Anything unparseable -- "--", "Err: ...", "" -- raises, and the
    caller shows the value exactly as it was.
    """
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("\u00a0", "")
    if text.endswith("%"):
        text = text[:-1]
    return float(text)


def shorten(value, unit="auto") -> str:
    """Render ``value`` in ``unit``, or "" when no shortening applies.

    A unit that would mislead is corrected rather than printed:

      - too SMALL a unit (73,937,969 in "K" -> "73,938K") steps up only as far
        as readability needs, never past the unit the user asked for;
      - too LARGE a unit (73,937,969 in "B" -> "0.07B", or a loss as "-0.00B")
        steps down, because a rounded "0.00" is no longer a number;
      - anything below 1,000 keeps its digits under any unit.
    """
    unit = str(unit or "auto").strip().upper()
    if unit in ("", "AUTO"):
        return ""
    names = [n for n, _ in _STEPS]                       # T, B, M, K
    if unit not in names:
        return ""
    try:
        f = _to_number(value)
    except (TypeError, ValueError):
        return ""
    if f is None:
        return ""
    if f != f:                                           # NaN
        return ""
    scale = dict(_STEPS)[unit]
    mag = abs(f) / scale
    if mag >= 1e4:
        for name, sc in _STEPS:
            if name == unit:
                break
            if abs(f) / sc <= 9999:
                unit, scale, mag = name, sc, abs(f) / sc
                break
    if mag < 1.0:
        for name, sc in reversed(_STEPS):
            if abs(f) / sc >= 1.0:
                unit, scale, mag = name, sc, abs(f) / sc
                break
        else:
            return ""
    scaled = f / scale
    if mag >= 1000:
        return f"{scaled:,.0f}{unit}"
    if mag >= 100:
        return f"{scaled:,.1f}{unit}"
    return f"{scaled:,.2f}{unit}"


def format_value(value, unit="auto", prefix="", suffix="") -> tuple:
    """(text, exact_text). ``exact_text`` is what the card shows on hover."""
    exact = f"{prefix}{value}{suffix}"
    short = shorten(value, unit)
    if not short:
        return exact, exact
    return f"{prefix}{short}{suffix}", exact
