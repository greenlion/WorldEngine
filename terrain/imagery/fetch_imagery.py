#!/usr/bin/env python3
"""Download free imagery for an area and resample it onto the 1 m grid.

Sources (all free, via Microsoft Planetary Computer, no account needed):
  * NAIP      - US only, 0.3-1 m, RGB + NIR, every 2-3 years. Primary source.
  * Sentinel-2 L2A - global, 10 m (20 m SWIR), every ~5 days. Used for SWIR
                (bare soil vs rock, water) and as the fallback outside the US.
  * ESA WorldCover 2021 - global 10 m land-cover map, used as a prior.

Usage:
  python fetch_imagery.py --bbox -105.295 39.995 -105.277 40.008 --out data/boulder
  python fetch_imagery.py --bbox -112.13122 36.04103 -112.08678 36.07697 --out data/grand_canyon
  python fetch_imagery.py --grid-from dem_1m.tif --out data/area   # match the DEM grid
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
from collections import defaultdict

import numpy as np
import planetary_computer as pc
import pystac_client
import rasterio
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT

from grid import Grid, grid_from_bbox, grid_from_center, grid_from_raster

STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
os.environ.setdefault("CPL_VSIL_CURL_ALLOWED_EXTENSIONS", ".tif,.TIF,.tiff")
os.environ.setdefault("GDAL_HTTP_MULTIRANGE", "YES")
os.environ.setdefault("GDAL_HTTP_MERGE_CONSECUTIVE_RANGES", "YES")


def warp_to_grid(href, grid: Grid, bands, resampling, dtype="float32", src_nodata=None):
    """Read `bands` of a (remote) raster reprojected onto the grid. NaN = no data."""
    with rasterio.open(href) as src:
        nod = src_nodata if src_nodata is not None else src.nodata
        with WarpedVRT(src, crs=grid.crs, transform=grid.transform, width=grid.width,
                       height=grid.height, resampling=resampling,
                       src_nodata=nod if nod is not None else 0, nodata=0,
                       add_alpha=False) as vrt:
            data = vrt.read(bands).astype(dtype)
            valid = vrt.read_masks(bands[0]) > 0
    data[:, ~valid] = np.nan
    return data


def mosaic(items, asset, grid, bands, resampling):
    out = None
    for it in items:
        d = warp_to_grid(it.assets[asset].href, grid, bands, resampling)
        if out is None:
            out = d
        else:
            hole = np.isnan(out[0])
            out[:, hole] = d[:, hole]
    return out


def fetch_naip(client, grid, bbox):
    items = list(client.search(collections=["naip"], bbox=bbox).items())
    if not items:
        return None, None
    by_year = defaultdict(list)
    for it in items:
        by_year[it.datetime.year].append(it)
    for year in sorted(by_year, reverse=True):
        # Finest tiles first; later tiles only fill holes.
        its = sorted(by_year[year], key=lambda i: i.properties.get("gsd", 1))
        img = mosaic(its, "image", grid, [1, 2, 3, 4], Resampling.average)
        cover = np.mean(~np.isnan(img[0]))
        if cover > 0.98:
            return img / 255.0, f"NAIP {year} ({', '.join(i.id for i in its)})"
        print(f"  NAIP {year} covers only {cover:.0%}, trying older year")
    return None, None


def fetch_s2(client, grid, bbox, months=(6, 9), years_back=2):
    """Least-cloudy growing-season Sentinel-2 scene(s) covering the grid."""
    now = dt.date.today()
    cands = []
    for y in range(now.year - years_back, now.year + 1):
        rng = f"{y}-{months[0]:02d}-01/{y}-{months[1]:02d}-30"
        cands += list(client.search(collections=["sentinel-2-l2a"], bbox=bbox, datetime=rng,
                                    query={"eo:cloud_cover": {"lt": 20}}).items())
    if not cands:
        return None, None
    cands.sort(key=lambda i: i.properties["eo:cloud_cover"])
    bands = {}
    for it in cands[:5]:
        scl = warp_to_grid(it.assets["SCL"].href, grid, [1], Resampling.nearest)[0]
        # SCL: 4 veg, 5 bare, 6 water, 7 unclassified, 11 snow are usable.
        ok = np.isin(scl, [4, 5, 6, 7, 11])
        if ok.mean() < 0.95:
            continue
        for b in ["B02", "B03", "B04", "B08", "B11", "B12"]:
            d = warp_to_grid(it.assets[b].href, grid, [1], Resampling.bilinear)[0]
            # L2A reflectance = (DN - 1000) / 10000 since processing baseline 04.00.
            off = 1000 if it.properties.get("s2:processing_baseline", "04.00") >= "04.00" else 0
            bands[b] = np.clip((d - off) / 10000.0, 0, 1)
        return np.stack([bands[b] for b in ["B02", "B03", "B04", "B08", "B11", "B12"]]), \
            f"Sentinel-2 {it.id} (cloud {it.properties['eo:cloud_cover']:.1f}%)"
    return None, None


def fetch_worldcover(client, grid, bbox):
    items = sorted(client.search(collections=["esa-worldcover"], bbox=bbox).items(),
                   key=lambda i: i.properties.get("esa_worldcover:product_version", ""), reverse=True)
    if not items:
        return None, None
    latest = [i for i in items if i.properties.get("esa_worldcover:product_version") ==
              items[0].properties.get("esa_worldcover:product_version")]
    wc = mosaic(latest, "map", grid, [1], Resampling.nearest)[0]
    return np.nan_to_num(wc).astype(np.uint8), f"ESA WorldCover {latest[0].id}"


def write(path, arr, grid, dtype="float32", nodata=None):
    arr = np.atleast_3d(arr) if arr.ndim == 2 else arr
    if arr.ndim == 3 and arr.shape[-1] == 1 and arr.shape[0] == grid.height:
        arr = arr.transpose(2, 0, 1)
    with rasterio.open(path, "w", **grid.profile(arr.shape[0], dtype, nodata)) as dst:
        dst.write(arr.astype(dtype))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--bbox", nargs=4, type=float, metavar=("W", "S", "E", "N"), help="lon/lat")
    g.add_argument("--center", nargs=2, type=float, metavar=("LON", "LAT"),
                   help="centre of a square area (use with --size)")
    g.add_argument("--grid-from", help="reference raster (e.g. the 1 m DEM) to copy the grid from")
    ap.add_argument("--size", type=float, default=4000, help="square side in metres with --center")
    ap.add_argument("--res", type=float, default=1.0, help="metres per pixel with --bbox")
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-naip", action="store_true")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    if args.grid_from:
        grid = grid_from_raster(args.grid_from)
    elif args.center:
        grid = grid_from_center(*args.center, args.size, res=args.res)
    else:
        grid = grid_from_bbox(*args.bbox, res=args.res)
    grid.save(os.path.join(args.out, "grid.json"))
    print(f"grid {grid.crs} {grid.width}x{grid.height} @ {grid.res} m")
    bbox = list(grid.lonlat_bbox())
    client = pystac_client.Client.open(STAC, modifier=pc.sign_inplace)
    sources = []

    if not args.no_naip:
        naip, src = fetch_naip(client, grid, bbox)
        if naip is not None:
            write(os.path.join(args.out, "naip_rgbn.tif"), naip, grid, nodata=np.nan)
            sources.append(src)
            print("  " + src)
    s2, src = fetch_s2(client, grid, bbox)
    if s2 is not None:
        write(os.path.join(args.out, "s2_bgrn_swir.tif"), s2, grid, nodata=np.nan)
        sources.append(src)
        print("  " + src)
    wc, src = fetch_worldcover(client, grid, bbox)
    if wc is not None:
        write(os.path.join(args.out, "worldcover.tif"), wc, grid, dtype="uint8")
        sources.append(src)
        print("  " + src)
    with open(os.path.join(args.out, "sources.txt"), "w") as f:
        f.write("\n".join(sources) + "\n")


if __name__ == "__main__":
    main()
