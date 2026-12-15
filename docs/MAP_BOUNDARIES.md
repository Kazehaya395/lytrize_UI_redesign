# Offline Map Boundaries & Rendering

Lytrize renders **Map Plot** offline using the bundled **MapLibre GL 3.6.2** WebGL runtime (`backend/assets/maplibre/`, `backend/assets/echarts/lytrize_map_gl.js`), the bundled **Apache ECharts 6** runtime (for 3D Globe and fallback rendering), and local **Natural Earth GeoJSON** boundaries.

Normal chart use, Board Canvas preview, and exported HTML reports do not contact any tile server or download external geometry unless the user explicitly enables an optional online satellite basemap.

---

## Included Boundary Coverage

- **Countries:** Natural Earth Vector 1:50m, 242 country features.
- **Admin-1 (States / Provinces):** Natural Earth Vector 1:10m, 4,589 published subdivisions (Douglas-Peucker simplified to ~0.005 degrees when built with `--admin1-simplify`, giving sub-kilometre fidelity).
  - The resolver matches `adm1_code`, unique ISO 3166-2 codes, country-qualified names, unique bare names, and US state postal abbreviations.
  - Admin-1 map keys use the stable `adm1_code` because upstream ISO 3166-2 codes repeat across some shared city/province regions.
- Country and Admin-1 boundaries are generalized for cartographic visualization; they are not legal, cadastral, or survey boundaries.
- Natural Earth publishes these datasets in the public domain. Version, source paths, feature counts, attribution, and SHA-256 checksums are recorded in `backend/assets/echarts/maps/natural-earth/metadata.json`.

---

## Refreshing the Local Boundary Bundle

Refreshing boundaries is a maintainer-only step that requires internet access; everyday app usage remains completely offline. From the repository root:

```bash
scripts/update_map_boundaries.sh
```

To reproduce a specific Natural Earth release, pass its GitHub tag:

```bash
scripts/update_map_boundaries.sh v5.1.2
```

The script downloads the source GeoJSON files, normalizes and simplifies them via `scripts/build_map_boundaries.py`, and writes compact local files into `backend/assets/echarts/maps/natural-earth/`. It validates feature counts and unique map keys, rounds coordinates, rebuilds name/centroid lookups, and records SHA-256 checksums. Rebuild `.exe`/`.deb`/`.rpm` packages after refreshing so the updated `backend/` assets are included.

---

## Offline HTML Sharing

Single-chart and multi-page Board Canvas HTML exports bundle the required GeoJSON locally and register it directly in the embedded renderer with no external boundary fetch requests. Export metadata records the Natural Earth release and public-domain attribution while keeping the HTML self-contained.
