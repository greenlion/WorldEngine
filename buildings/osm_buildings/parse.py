"""Turn raw Overpass JSON into projected building footprints with OSM tags.

Coordinates: a local east/north tangent plane in metres around an origin (lat0, lon0).
ASSUMPTION: fine for areas up to ~10 km. If the PostGIS raster cache settles on a projected
SRID (e.g. a UTM zone), swap `LocalProjection` for a pyproj transformer with the same interface.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import shapely
from shapely.geometry import LineString, MultiPolygon, Polygon
from shapely.ops import linemerge, polygonize, unary_union

R_EARTH = 6378137.0


@dataclass
class LocalProjection:
    lat0: float
    lon0: float

    def fwd(self, lon: float, lat: float) -> tuple[float, float]:
        x = math.radians(lon - self.lon0) * R_EARTH * math.cos(math.radians(self.lat0))
        y = math.radians(lat - self.lat0) * R_EARTH
        return x, y

    def inv(self, x: float, y: float) -> tuple[float, float]:
        lat = self.lat0 + math.degrees(y / R_EARTH)
        lon = self.lon0 + math.degrees(x / (R_EARTH * math.cos(math.radians(self.lat0))))
        return lon, lat


@dataclass
class Footprint:
    osm_id: str                 # "w123" / "r456"
    polygon: Polygon            # projected, metres, exterior CCW
    tags: dict = field(default_factory=dict)
    is_part: bool = False       # building:part


def _ways_to_polys(ways: list[list[tuple[float, float]]]) -> list[Polygon]:
    lines = [LineString(w) for w in ways if len(w) >= 2]
    merged = linemerge(lines) if lines else None
    if merged is None or merged.is_empty:
        return []
    return list(polygonize(merged))


def parse(data: dict, proj: LocalProjection, min_area: float = 4.0) -> list[Footprint]:
    nodes = {e["id"]: proj.fwd(e["lon"], e["lat"]) for e in data["elements"] if e["type"] == "node"}
    ways = {e["id"]: e for e in data["elements"] if e["type"] == "way"}

    def coords(way) -> list[tuple[float, float]]:
        return [nodes[n] for n in way.get("nodes", []) if n in nodes]

    out: list[Footprint] = []
    for e in data["elements"]:
        tags = e.get("tags") or {}
        is_bldg = "building" in tags
        is_part = "building:part" in tags
        if not (is_bldg or is_part):
            continue
        if e["type"] == "way":
            c = coords(e)
            if len(c) < 4 or c[0] != c[-1]:
                continue
            geom = Polygon(c)
        elif e["type"] == "relation":
            outers = [coords(ways[m["ref"]]) for m in e.get("members", [])
                      if m["type"] == "way" and m["ref"] in ways and m.get("role") in ("outer", "")]
            inners = [coords(ways[m["ref"]]) for m in e.get("members", [])
                      if m["type"] == "way" and m["ref"] in ways and m.get("role") == "inner"]
            op = unary_union(_ways_to_polys(outers))
            ip = unary_union(_ways_to_polys(inners)) if inners else None
            geom = op.difference(ip) if ip is not None and not ip.is_empty else op
        else:
            continue
        geom = shapely.make_valid(geom).buffer(0)
        polys = list(geom.geoms) if isinstance(geom, MultiPolygon) else [geom]
        for i, p in enumerate(polys):
            if not isinstance(p, Polygon) or p.area < min_area:
                continue
            p = shapely.geometry.polygon.orient(p.simplify(0.05), 1.0)
            oid = f"{e['type'][0]}{e['id']}" + (f"_{i}" if len(polys) > 1 else "")
            out.append(Footprint(oid, p, tags, is_part=is_part and not is_bldg))
    return drop_outlines_with_parts(out)


def drop_outlines_with_parts(fps: list[Footprint]) -> list[Footprint]:
    """Simple-3D-buildings rule: when building:part polygons cover an outline, render the parts only."""
    parts = [f for f in fps if f.is_part]
    if not parts:
        return fps
    tree = shapely.STRtree([f.polygon for f in parts])
    keep = []
    for f in fps:
        if not f.is_part:
            idx = tree.query(f.polygon, predicate="intersects")
            covered = sum(parts[i].polygon.intersection(f.polygon).area for i in idx)
            if covered > 0.5 * f.polygon.area:
                continue
        keep.append(f)
    return keep
