"""Common 1 m analysis grid shared by every imagery step.

The grid is either built from a lon/lat bbox (UTM zone of the bbox centre,
snapped to whole metres) or copied from an existing raster such as the 1 m
DEM produced by the PostGIS cache, so that weightmaps, trees and heightmap
line up pixel for pixel.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, asdict

import rasterio
from rasterio.crs import CRS
from rasterio.transform import Affine, from_origin
from rasterio.warp import transform_bounds


@dataclass
class Grid:
    crs: str          # e.g. "EPSG:32613"
    west: float       # projected metres, top-left corner
    north: float
    res: float        # metres per pixel
    width: int
    height: int

    @property
    def transform(self) -> Affine:
        return from_origin(self.west, self.north, self.res, self.res)

    @property
    def bounds(self):
        return (self.west, self.north - self.height * self.res,
                self.west + self.width * self.res, self.north)

    def lonlat_bbox(self, pad_m: float = 0.0):
        w, s, e, n = self.bounds
        return transform_bounds(CRS.from_string(self.crs), "EPSG:4326",
                                w - pad_m, s - pad_m, e + pad_m, n + pad_m)

    def profile(self, count=1, dtype="float32", nodata=None):
        p = dict(driver="GTiff", crs=self.crs, transform=self.transform,
                 width=self.width, height=self.height, count=count, dtype=dtype,
                 compress="deflate", tiled=True, blockxsize=256, blockysize=256)
        if nodata is not None:
            p["nodata"] = nodata
        return p

    def save(self, path):
        with open(path, "w") as f:
            json.dump(asdict(self), f, indent=2)

    @classmethod
    def load(cls, path) -> "Grid":
        with open(path) as f:
            return cls(**json.load(f))


def utm_epsg(lon: float, lat: float) -> int:
    zone = int(math.floor((lon + 180) / 6)) + 1
    return (32600 if lat >= 0 else 32700) + zone


def grid_from_bbox(west, south, east, north, res=1.0) -> Grid:
    epsg = utm_epsg((west + east) / 2, (south + north) / 2)
    w, s, e, n = transform_bounds("EPSG:4326", f"EPSG:{epsg}", west, south, east, north)
    w = math.floor(w / res) * res
    n = math.ceil(n / res) * res
    width = int(math.ceil((e - w) / res))
    height = int(math.ceil((n - s) / res))
    return Grid(f"EPSG:{epsg}", w, n, res, width, height)


def grid_from_center(lon, lat, size_m, res=1.0) -> Grid:
    """Square of size_m x size_m metres in the local UTM zone, centred on lon/lat."""
    from rasterio.warp import transform as warp_transform
    epsg = utm_epsg(lon, lat)
    (x,), (y,) = warp_transform("EPSG:4326", f"EPSG:{epsg}", [lon], [lat])
    n = int(round(size_m / res))
    west = round((x - size_m / 2) / res) * res
    north = round((y + size_m / 2) / res) * res
    return Grid(f"EPSG:{epsg}", west, north, res, n, n)


def grid_from_raster(path) -> Grid:
    with rasterio.open(path) as src:
        t = src.transform
        if abs(abs(t.a) - abs(t.e)) > 1e-9 or t.b or t.d:
            raise ValueError("reference raster must be north-up with square pixels")
        return Grid(src.crs.to_string(), t.c, t.f, t.a, src.width, src.height)
