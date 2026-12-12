"""Place buildings on the shared terrain grid exported by db/export/export_tiles.py.

The export directory holds landscape.json and heightmap_x{tx}_y{ty}.png. Using it gives:

* GridProjection: lon/lat -> metres east/north of the grid's north-west vertex, in the grid's
  UTM SRID (so building axes follow the grid, not true north).
* HeightmapGround: ground elevation for a footprint, read from the same 16-bit heightmaps the
  Unreal Landscape is built from, so buildings sit exactly on the rendered terrain.

Unreal frame (same as the Landscape and the imagery pipeline's trees.csv): landscape-local
centimetres, origin at the grid's north-west vertex, +X east, +Y south, Z = 0 at z_base_m.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import shapely
from shapely.geometry import Polygon


@dataclass
class Landscape:
    grid: str
    srid: int
    origin_x: float          # easting of the north-west vertex
    origin_y: float          # northing of the north-west vertex
    z_base_m: float
    z_span_m: float
    tiles_x: int
    tiles_y: int
    tile_quads: int
    tile_samples: int
    cell_m: float
    path: Path

    @classmethod
    def load(cls, path: str | Path) -> "Landscape":
        p = Path(path)
        d = p if p.is_dir() else p.parent
        j = json.loads((d / "landscape.json").read_text())
        return cls(grid=j["grid"], srid=int(j["srid"]), origin_x=j["origin_x"], origin_y=j["origin_y"],
                   z_base_m=j["z_base_m"], z_span_m=j["z_span_m"], tiles_x=j["tiles_x"],
                   tiles_y=j["tiles_y"], tile_quads=j["tile_quads"], tile_samples=j["tile_samples"],
                   cell_m=j["landscape_scale"]["x"] / 100.0, path=d)

    @property
    def size_m(self) -> tuple[float, float]:
        return (self.tiles_x * self.tile_quads * self.cell_m, self.tiles_y * self.tile_quads * self.cell_m)

    def extent_local(self) -> Polygon:
        """Grid square in grid-local metres (east, north; north is negative going south)."""
        w, h = self.size_m
        return shapely.box(0.0, -h, w, 0.0)

    def to_unreal_cm(self, x: float, y: float, z_m: float) -> list[float]:
        """Grid-local east/north metres + absolute elevation -> landscape-local cm."""
        return [round(x * 100.0, 1), round(-y * 100.0, 1), round((z_m - self.z_base_m) * 100.0, 1)]


class GridProjection:
    """Same interface as parse.LocalProjection: fwd(lon, lat) -> (east, north) metres from the NW vertex."""

    def __init__(self, land: Landscape):
        from pyproj import Transformer
        self.land = land
        self._fwd = Transformer.from_crs(4326, land.srid, always_xy=True)
        self._inv = Transformer.from_crs(land.srid, 4326, always_xy=True)

    def fwd(self, lon: float, lat: float) -> tuple[float, float]:
        e, n = self._fwd.transform(lon, lat)
        return e - self.land.origin_x, n - self.land.origin_y

    def inv(self, x: float, y: float) -> tuple[float, float]:
        return self._inv.transform(x + self.land.origin_x, y + self.land.origin_y)

    def bbox_swne(self, margin_m: float = 0.0) -> tuple[float, float, float, float]:
        """Lat/lon bounds of the grid square (for the Overpass query)."""
        w, h = self.land.size_m
        pts = [self.inv(x, y) for x in (-margin_m, w + margin_m) for y in (margin_m, -h - margin_m)]
        lons, lats = zip(*pts)
        return min(lats), min(lons), max(lats), max(lons)


class HeightmapGround:
    """Ground height from the exported heightmap tiles (vertex-registered, 1 sample per quad corner)."""

    def __init__(self, land: Landscape, ring_inner_m: float = 3.0, ring_outer_m: float = 15.0,
                 percentile: float = 10.0):
        from PIL import Image
        q, n = land.tile_quads, land.tile_samples
        h = np.zeros((land.tiles_y * q + 1, land.tiles_x * q + 1), np.float32)
        for ty in range(land.tiles_y):
            for tx in range(land.tiles_x):
                a = np.asarray(Image.open(land.path / f"heightmap_x{tx}_y{ty}.png"), dtype=np.float32)
                if a.shape != (n, n):
                    raise ValueError(f"heightmap_x{tx}_y{ty}.png is {a.shape}, expected {(n, n)}")
                h[ty * q:ty * q + n, tx * q:tx * q + n] = a
        self.elev = h / 65535.0 * land.z_span_m + land.z_base_m
        self.land = land
        self.ring = (ring_inner_m, ring_outer_m)
        self.percentile = percentile

    def _samples(self, poly: Polygon) -> np.ndarray:
        c = self.land.cell_m
        x0, y0, x1, y1 = poly.bounds
        cols = np.arange(max(0, int(np.floor(x0 / c))), min(self.elev.shape[1] - 1, int(np.ceil(x1 / c))) + 1)
        rows = np.arange(max(0, int(np.floor(-y1 / c))), min(self.elev.shape[0] - 1, int(np.ceil(-y0 / c))) + 1)
        if not len(cols) or not len(rows):
            return np.empty(0, np.float32)
        cc, rr = np.meshgrid(cols, rows)
        inside = shapely.contains_xy(poly, cc * c, -rr * c)
        return self.elev[rr[inside], cc[inside]]

    def __call__(self, polygon: Polygon, proj=None) -> float:
        """DEMs are surface models (roofs and canopy included), so sample a ring around the
        footprint and take a low percentile as the ground. Falls back to the footprint itself."""
        inner, outer = self.ring
        ring = polygon.buffer(outer).difference(polygon.buffer(inner))
        v = self._samples(ring)
        if not v.size:
            v = self._samples(polygon.buffer(1.0))
        return float(np.percentile(v, self.percentile)) if v.size else self.land.z_base_m
