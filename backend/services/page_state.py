"""services/page_state.py -- The multi-page dashboard model.

One dashboard, many pages (a company board pack: Sales / Finance /
Operations...). The state is split deliberately between what every widget
already persists today and one new ``pages_json`` blob on the session row:

* ``pages``         ordered ``[{id, name}]`` -- identity and tab order.
* ``active_page``   which page the in-memory bridge is currently editing.
* ``chart_pages``   ``{chart_uid: page_id}`` -- which page owns each chart.
* ``page_geometry`` ``{page_id: tile_geometry blob}`` -- per-page placement.
                    Each blob uses the page's own LOCAL KPI/slicer indices,
                    exactly the format the single-page canvas always wrote.
* ``page_kpis``     ``{page_id: [kpi dict, ...]}`` -- KPI lists per page.
* ``page_slicers``  ``{page_id: [local slicer dict, ...],
                       "__global__": [report-wide slicers]}`` -- slicer
                    dicts carry ``page`` (the owning page, or ``"__global__"``).
* ``page_themes``   ``{page_id: {ex_*: value}}`` -- independent per-page theme
                    overrides so each page (and its tab button) can carry its
                    own theme.

Design rule that keeps this safe: the bridge always holds the ACTIVE page in
its legacy keys (``tile_geometry``, ``kpis``, ``slicers``, ``ex_*``) so every
existing widget, handler and export path keeps working unchanged. ``assemble()``
recomputes the persisted maps from the bridge at save/switch time, so the
maps are never the source of drift -- the bridge is.

Legacy sessions have no ``pages_json`` at all. Every ``normalize_*`` helper
falls back to a single "Overview" page carrying the entire current state,
which is byte-for-byte the pre-pages behaviour.
"""

from __future__ import annotations

import copy
import json
import uuid
from typing import Optional

PAGES_VERSION = 1
DEFAULT_PAGE_ID = "overview"
DEFAULT_PAGE_NAME = "Overview"
GLOBAL_SLICER_KEY = "__global__"

MAX_PAGE_NAME = 80

# Theme keys persisted independently per page so each page can have its own
# look (inheriting the previous page's theme when first created or duplicated).
PAGE_THEME_KEYS: tuple[str, ...] = (
    "ex_bg", "ex_bg_image", "ex_bg_image_opacity", "ex_bg_blend",
    "ex_card", "ex_kpi", "ex_accent", "ex_border", "ex_text",
    "ex_not_bg", "ex_not_bg_opacity", "ex_not_bd",
    "ex_title_color", "ex_notes_color",
    "ex_kpi_text_color", "ex_kpi_val_color", "ex_kpi_pos_color", "ex_kpi_neg_color",
    "ex_slicer_bg", "ex_slicer_bd", "ex_slicer_text", "ex_slicer_accent",
    "ex_slicer_label_color", "ex_slicer_value_color",
    # Strip placement/style/size/font/align stay universal across all pages;
    # tab theme colors AND per-button background image/opacity follow each page.
    "ex_tab_text", "ex_tab_active_text", "ex_tab_active_bg",
    "ex_tab_image", "ex_tab_image_name", "ex_tab_image_opacity",
    "ex_preset", "ex_chart_themes",
)

_PAGE_THEME_KEY_SET = frozenset(PAGE_THEME_KEYS)


def new_page_id() -> str:
    """Perform new page id."""
    return "p" + uuid.uuid4().hex[:10]


def _clean_name(value) -> str:
    """Clean name; preserve intentional whitespace-only labels (e.g. ' ')."""
    if value is None:
        return DEFAULT_PAGE_NAME
    raw = str(value)
    if raw == "":
        return DEFAULT_PAGE_NAME
    if raw.strip() == "":
        return raw[:MAX_PAGE_NAME]
    return raw.strip()[:MAX_PAGE_NAME]


def _copy_theme_dict(raw) -> dict:
    """Return a clean shallow/deep copy containing only valid PAGE_THEME_KEYS."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for k, v in raw.items():
        if k in _PAGE_THEME_KEY_SET:
            out[k] = copy.deepcopy(v)
    return out


def extract_theme_from_bridge(get) -> dict:
    """Snapshot the active page's live theme keys from ``bridge.get``."""
    out: dict = {}
    _sentinel = object()
    for k in PAGE_THEME_KEYS:
        val = get(k, _sentinel)
        if val is not _sentinel:
            out[k] = copy.deepcopy(val)
    return out


def page_excludes_globals(pages: list[dict], pid: str) -> bool:
    """True when *pid* was created as a blank page that opts out of global slicers."""
    pid = str(pid)
    for pg in pages or []:
        if str(pg.get("id")) == pid:
            return bool(pg.get("exclude_globals"))
    return False


def normalize_pages(raw) -> list[dict]:
    """Validate the ordered page list; always returns at least one page."""
    pages: list[dict] = []
    seen = set()
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            pid = str(entry.get("id") or "").strip()
            # Legacy "__global__" is a reserved key, never a page.
            if not pid or pid == GLOBAL_SLICER_KEY:
                pid = new_page_id()
            if pid in seen:
                pid = new_page_id()
            seen.add(pid)
            page_entry: dict = {"id": pid, "name": _clean_name(entry.get("name"))}
            if entry.get("show_title") is False:
                page_entry["show_title"] = False
            if entry.get("exclude_globals") is True:
                page_entry["exclude_globals"] = True
            pages.append(page_entry)
    if not pages:
        pages = [{"id": DEFAULT_PAGE_ID, "name": DEFAULT_PAGE_NAME}]
    return pages


def _valid_page_ids(pages: list[dict]) -> set[str]:
    """Perform valid page ids."""
    return {p["id"] for p in pages}


def normalize_page_state(raw) -> dict:
    """Validate/repair a persisted ``pages_json`` blob.

    Tolerates anything: missing keys, wrong types, charts pointing at dead
    pages. Whatever cannot be attributed to a page lands on the first page,
    so a torn write never loses objects.
    """
    raw = raw or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}

    pages = normalize_pages(raw.get("pages"))
    ids = _valid_page_ids(pages)
    first = pages[0]["id"]

    active = str(raw.get("active") or first)
    if active not in ids:
        active = first

    chart_pages = {}
    raw_cp = raw.get("chart_pages")
    if isinstance(raw_cp, dict):
        for uid, pid in raw_cp.items():
            pid = str(pid)
            chart_pages[str(uid)] = pid if pid in ids else first

    def _geom(raw_map):
        out = {}
        if isinstance(raw_map, dict):
            for pid, blob in raw_map.items():
                pid = str(pid)
                if pid in ids and isinstance(blob, dict):
                    out[pid] = dict(blob)
        return out

    def _list_map(raw_map, key=None):
        out = {}
        if isinstance(raw_map, dict):
            for pid, items in raw_map.items():
                pid = str(pid)
                if not isinstance(items, list):
                    continue
                if pid not in ids and pid != GLOBAL_SLICER_KEY:
                    # A page id that no longer exists (a renamed/rebuilt page,
                    # or a blob written before the page ids stabilised) used to
                    # DROP its objects silently -- a saved board reopened with
                    # its slicers and KPIs simply gone. Re-home them onto the
                    # first page instead, the same rule the chart map already
                    # follows, so a torn write never loses a control.
                    out[first] = out.get(first, []) + [
                        dict(i) for i in items if isinstance(i, dict)]
                    continue
                out.setdefault(pid, []).extend(
                    dict(i) for i in items if isinstance(i, dict))
        return out

    page_geometry = _geom(raw.get("page_geometry"))
    page_kpis = _list_map(raw.get("page_kpis"))
    page_slicers = _list_map(raw.get("page_slicers"))
    page_cards = _list_map(raw.get("page_cards"))
    page_themes: dict[str, dict] = {}
    raw_themes = raw.get("page_themes")
    if isinstance(raw_themes, dict):
        for pid, blob in raw_themes.items():
            pid = str(pid)
            if pid in ids and isinstance(blob, dict):
                page_themes[pid] = _copy_theme_dict(blob)
    for pid in [p["id"] for p in pages]:
        page_geometry.setdefault(pid, {})
        page_kpis.setdefault(pid, [])
        page_slicers.setdefault(pid, [])
        page_cards.setdefault(pid, [])
        page_themes.setdefault(pid, {})
    page_slicers.setdefault(GLOBAL_SLICER_KEY, [])

    return {
        "version": PAGES_VERSION,
        "active": active,
        "pages": pages,
        "chart_pages": chart_pages,
        "page_geometry": page_geometry,
        "page_kpis": page_kpis,
        "page_slicers": page_slicers,
        "page_cards": page_cards,
        "page_themes": page_themes,
    }


def assemble_from_bridge(get) -> dict:
    """Recompute the full page state from live bridge values.

    ``get`` is ``bridge.get``. The active page's slices are always taken from
    the live bridge keys -- the persisted maps may be stale everywhere else.
    """
    pages = normalize_pages(get("pages"))
    ids = _valid_page_ids(pages)
    first = pages[0]["id"]
    active = str(get("active_page") or first)
    if active not in ids:
        active = first

    chart_pages = {}
    raw_cp = get("chart_pages")
    if isinstance(raw_cp, dict):
        for uid, pid in raw_cp.items():
            if uid:
                chart_pages[str(uid)] = str(pid) if str(pid) in ids else first

    page_geometry = {}
    raw_geom = get("page_geometry")
    if isinstance(raw_geom, dict):
        for pid, blob in raw_geom.items():
            if str(pid) in ids and isinstance(blob, dict):
                page_geometry[str(pid)] = dict(blob)
    page_geometry[active] = dict(get("tile_geometry") or {})

    page_kpis = {}
    raw_kpis = get("page_kpis")
    if isinstance(raw_kpis, dict):
        for pid, items in raw_kpis.items():
            if str(pid) in ids and isinstance(items, list):
                page_kpis[str(pid)] = [dict(i) for i in items if isinstance(i, dict)]
    page_kpis[active] = [dict(k) for k in (get("kpis") or []) if isinstance(k, dict)]

    page_slicers = {}
    raw_slicers = get("page_slicers")
    if isinstance(raw_slicers, dict):
        for pid, items in raw_slicers.items():
            pid = str(pid)
            if (pid in ids or pid == GLOBAL_SLICER_KEY) and isinstance(items, list):
                page_slicers[pid] = [dict(i) for i in items if isinstance(i, dict)]
    live = [dict(s) for s in (get("slicers") or []) if isinstance(s, dict)]
    # A blank page created with "+" opts out of legacy global slicers; when
    # saving from such a page we must NOT overwrite stored globals with [].
    if not page_excludes_globals(pages, active):
        page_slicers[GLOBAL_SLICER_KEY] = [s for s in live if slicer_page_id(s) is None]
    else:
        page_slicers.setdefault(GLOBAL_SLICER_KEY, [])
        # If the user explicitly added a new global slicer while on this page,
        # keep it under GLOBAL_SLICER_KEY only if it wasn't empty.
        live_globals = [s for s in live if slicer_page_id(s) is None]
        if live_globals:
            page_slicers[GLOBAL_SLICER_KEY] = live_globals
    active_locals = [s for s in live if slicer_page_id(s) == active]
    adopted = []
    for s in live:
        pid = slicer_page_id(s)
        if pid and pid != active and pid not in ids:
            # Adopted by the active page rather than dropped on the floor.
            s["page"] = active
            adopted.append(s)
    page_slicers[active] = active_locals + adopted

    page_cards = {}
    raw_cards = get("page_cards")
    if isinstance(raw_cards, dict):
        for pid, items in raw_cards.items():
            if str(pid) in ids and isinstance(items, list):
                page_cards[str(pid)] = [dict(i) for i in items if isinstance(i, dict)]
    page_cards[active] = [dict(c) for c in (get("story_cards") or []) if isinstance(c, dict)]

    page_themes: dict[str, dict] = {}
    raw_themes = get("page_themes")
    if isinstance(raw_themes, dict):
        for pid, blob in raw_themes.items():
            if str(pid) in ids and isinstance(blob, dict):
                page_themes[str(pid)] = _copy_theme_dict(blob)
    live_theme = extract_theme_from_bridge(get)
    if live_theme:
        page_themes[active] = live_theme
    else:
        page_themes.setdefault(active, {})

    return {
        "version": PAGES_VERSION,
        "active": active,
        "pages": pages,
        "chart_pages": chart_pages,
        "page_geometry": page_geometry,
        "page_kpis": page_kpis,
        "page_slicers": page_slicers,
        "page_cards": page_cards,
        "page_themes": page_themes,
    }


def page_state_json(state: dict) -> str:
    """Serialise the page state for pages_json (bounded, single-line)."""
    st = normalize_page_state(state)
    return json.dumps(st, ensure_ascii=False, sort_keys=False,
                      separators=(",", ":"), allow_nan=False)


def _informationless(st: dict) -> bool:
    """True when the persisted state carries no page organisation at all
    (a legacy single-Overview default produced from an absent/empty blob).

    In that case the live bridge keys are the only surviving description of
    the layout, so the mirror step must NOT blank them.
    """
    pages = st["pages"]
    if len(pages) != 1 or st["active"] != pages[0]["id"]:
        return False
    if pages[0].get("show_title") is False:
        return False
    if pages[0].get("exclude_globals") is True:
        return False
    pid = pages[0]["id"]
    if st["chart_pages"]:
        return False
    if st["page_geometry"].get(pid):
        return False
    for items in st["page_kpis"].values():
        if items:
            return False
    for items in st["page_slicers"].values():
        if items:
            return False
    for items in st.get("page_cards", {}).values():
        if items:
            return False
    for blob in st.get("page_themes", {}).values():
        if blob:
            return False
    return True


def apply_to_bridge(set_fn, state_raw) -> dict:
    """Push a persisted page state into the live bridge.

    ``set_fn`` is ``bridge.set``. The mirrored maps are written first so a
    reader that snapshots mid-restore never observes half-applied pages.

    A legacy blob with no page organisation at all (the default single
    Overview) never wipes the live ``tile_geometry``/``kpis``/``slicers`` --
    it only installs the page bookkeeping around them. Real multi-page (or
    real single-page, post-pages) blobs apply fully.
    """
    st = normalize_page_state(state_raw)
    if _informationless(st):
        set_fn("pages", st["pages"])
        set_fn("active_page", st["active"])
        set_fn("chart_pages", st["chart_pages"])
        set_fn("page_geometry", st["page_geometry"])
        set_fn("page_kpis", st["page_kpis"])
        set_fn("page_slicers", st["page_slicers"])
        set_fn("page_cards", st["page_cards"])
        set_fn("page_themes", st["page_themes"])
        return st
    pid = st["active"]
    set_fn("page_geometry", st["page_geometry"])
    set_fn("page_kpis", st["page_kpis"])
    set_fn("page_slicers", st["page_slicers"])
    set_fn("page_cards", st["page_cards"])
    set_fn("page_themes", st["page_themes"])
    set_fn("pages", st["pages"])
    set_fn("active_page", st["active"])
    set_fn("chart_pages", st["chart_pages"])
    set_fn("tile_geometry", st["page_geometry"].get(pid, {}))
    set_fn("kpis", st["page_kpis"].get(pid, []))
    set_fn("story_cards", st["page_cards"].get(pid, []))
    if page_excludes_globals(st["pages"], pid):
        set_fn("slicers", list(st["page_slicers"].get(pid, [])))
    else:
        set_fn("slicers", list(st["page_slicers"].get(GLOBAL_SLICER_KEY, []))
                         + list(st["page_slicers"].get(pid, [])))
    theme = st["page_themes"].get(pid) or {}
    if isinstance(theme, dict) and theme:
        for k, v in theme.items():
            if k in _PAGE_THEME_KEY_SET:
                set_fn(k, copy.deepcopy(v))
    return st


def _is_global(slicer: dict) -> bool:
    """Return whether global."""
    page = slicer.get("page")
    return not page or page == GLOBAL_SLICER_KEY


def slicer_page_id(slicer: dict) -> Optional[str]:
    """The page a slicer belongs to, or None for report-wide."""
    page = slicer.get("page")
    if not page or page == GLOBAL_SLICER_KEY:
        return None
    return str(page)


def with_page_assignment(charts, chart_pages, first_page_id):
    """Partition charts by page, unassigned ones land on the first page."""
    pages_map: dict[str, list] = {}
    for chart in charts or []:
        uid = chart[0] if chart else None
        pid = (chart_pages or {}).get(str(uid)) if uid else first_page_id
        pages_map.setdefault(pid or first_page_id, []).append(chart)
    return pages_map
