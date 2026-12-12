"""Roads and water from OpenStreetMap (Overpass), rasterised onto the grid.

Spectral classification confuses roads with roofs, parking lots and bare
rock, so road and water layers lean on OSM vectors and use imagery only to
fill gaps.
"""
from __future__ import annotations

import numpy as np
import requests
from rasterio.features import rasterize
from rasterio.warp import transform as warp_transform
from scipy import ndimage

from grid import Grid

OVERPASS = "https://overpass-api.de/api/interpreter"

# Paved width in metres by OSM highway class (assumption; override per project).
ROAD_WIDTH_M = {
    "motorway": 14, "trunk": 12, "primary": 10, "secondary": 9, "tertiary": 8,
    "motorway_link": 6, "trunk_link": 6, "primary_link": 6, "secondary_link": 6,
    "residential": 7, "unclassified": 6, "living_street": 6, "service": 4,
    "track": 3, "path": 1.5, "footway": 2, "cycleway": 2, "bridleway": 2,
    "pedestrian": 4, "steps": 2,
}
# Unpaved classes are drawn into the dirt layer instead of the road layer.
UNPAVED = {"track", "path", "bridleway"}


def fetch(grid: Grid, timeout=120) -> dict:
    w, s, e, n = grid.lonlat_bbox(pad_m=30)
    q = f"""[out:json][timeout:{timeout}];
(
  way["highway"]({s},{w},{n},{e});
  way["natural"="water"]({s},{w},{n},{e});
  way["waterway"~"river|stream|canal|riverbank"]({s},{w},{n},{e});
  relation["natural"="water"]({s},{w},{n},{e});
);
out geom;"""
    r = requests.post(OVERPASS, data={"data": q}, timeout=timeout + 30,
                      headers={"User-Agent": "WorldEngine-terrain/0.1"})
    r.raise_for_status()
    return r.json()


def _width(tags, default):
    try:
        return float(str(tags.get("width", "")).split()[0])
    except (ValueError, IndexError):
        return default


def _project(coords, grid):
    lons = [c["lon"] for c in coords]
    lats = [c["lat"] for c in coords]
    xs, ys = warp_transform("EPSG:4326", grid.crs, lons, lats)
    return list(zip(xs, ys))


def _band(lines, grid, width_m):
    """Rasterise centre lines then grow them to the given width (soft edge)."""
    if not lines:
        return np.zeros((grid.height, grid.width), np.float32)
    centre = rasterize(((g, 1) for g in lines), out_shape=(grid.height, grid.width),
                       transform=grid.transform, all_touched=True, dtype="uint8")
    dist = ndimage.distance_transform_edt(centre == 0) * grid.res
    half = width_m / 2.0
    # 1 inside the paved width, linear falloff over 1 m for anti-aliasing.
    return np.clip(half + 0.5 - dist, 0, 1).astype(np.float32)


def rasterize_osm(osm: dict, grid: Grid):
    """Return (paved, unpaved, water) float32 masks in [0, 1]."""
    paved = np.zeros((grid.height, grid.width), np.float32)
    unpaved = np.zeros_like(paved)
    by_width: dict[tuple[float, bool], list] = {}
    water_polys, water_lines = [], []
    for el in osm.get("elements", []):
        tags = el.get("tags", {})
        if el["type"] == "way" and "geometry" in el:
            pts = _project(el["geometry"], grid)
            if len(pts) < 2:
                continue
            hw = tags.get("highway")
            if hw:
                if tags.get("tunnel") in ("yes", "building_passage") or hw in ("proposed", "construction"):
                    continue
                width = _width(tags, ROAD_WIDTH_M.get(hw, 4))
                is_unpaved = hw in UNPAVED or tags.get("surface") in ("dirt", "gravel", "ground", "unpaved", "compacted", "earth", "grass", "sand", "fine_gravel")
                by_width.setdefault((width, is_unpaved), []).append({"type": "LineString", "coordinates": pts})
            elif tags.get("natural") == "water" and pts[0] == pts[-1] and len(pts) >= 4:
                water_polys.append({"type": "Polygon", "coordinates": [pts]})
            elif "waterway" in tags:
                w = {"river": 15, "canal": 8, "stream": 3}.get(tags["waterway"], 3)
                water_lines.append((w, {"type": "LineString", "coordinates": pts}))
        elif el["type"] == "relation":
            for m in el.get("members", []):
                if m.get("role") == "outer" and m.get("geometry"):
                    pts = _project(m["geometry"], grid)
                    if len(pts) >= 4 and pts[0] == pts[-1]:
                        water_polys.append({"type": "Polygon", "coordinates": [pts]})
    for (width, is_unpaved), lines in by_width.items():
        m = _band(lines, grid, width)
        tgt = unpaved if is_unpaved else paved
        np.maximum(tgt, m, out=tgt)
    water = np.zeros_like(paved)
    if water_polys:
        water = rasterize(((g, 1) for g in water_polys), out_shape=paved.shape,
                          transform=grid.transform, dtype="uint8").astype(np.float32)
    for w, g in water_lines:
        np.maximum(water, _band([g], grid, w), out=water)
    unpaved = np.where(paved > 0, 0, unpaved)
    return paved, unpaved, water
