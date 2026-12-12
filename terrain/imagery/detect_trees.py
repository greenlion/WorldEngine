#!/usr/bin/env python3
"""Detect tree crowns in imagery and export a point list for Unreal.

1. Canopy mask: vegetated (NDVI) AND darker or rougher than lawn/meadow
   (crowns self-shadow, grass is smooth and bright). With a canopy height
   model (--chm, e.g. 3DEP lidar DSM minus DTM) the mask is simply CHM > 2 m.
2. Crowns: local maxima of a smoothed "tree-ness" surface, then watershed
   segmentation inside the mask; one tree per segment.
3. Per tree: crown diameter from segment area, height from the CHM or a
   crown-diameter allometry (a guess without lidar), conifer/broadleaf from
   NIR brightness (conifers are darker in NIR; a rough cue).

Outputs (in the area folder):
  canopy.tif           canopy mask on the grid (also used for forest_floor)
  trees.csv            Unreal DataTable / PCG import (cm, landscape-local)
  trees.geojson        same points in the grid CRS, for QA or PostGIS

Unreal coordinates: origin at the grid's top-left (north-west) corner, which
is where the Landscape import places pixel (0,0). +X = east, +Y = south
(image rows), units centimetres. Z is from --dem if given, else 0 (snap to
the landscape with a PCG projection or a line trace).

Usage:
  python detect_trees.py data/boulder [--dem dem_1m.tif] [--chm chm_1m.tif]
"""
from __future__ import annotations

import argparse
import csv
import json
import os

import numpy as np
import rasterio
from scipy import ndimage
from skimage.feature import peak_local_max
from skimage.segmentation import watershed

from classify_landcover import features, ramp
from grid import Grid


def canopy_mask(f, chm=None, min_area_m2=4.0, res=1.0):
    if chm is not None:
        m = chm > 2.0
    else:
        ndvi, bright = f["ndvi"], f["bright"]
        # (a) absolute rule: green and dark/rough. Works for lush areas.
        rough = ramp(f["tex"], 0.02, 0.06)
        dark = ramp(bright, 0.40, 0.22)
        score = ramp(ndvi, 0.15, 0.35) * np.clip(0.6 * dark + 0.6 * rough, 0, 1)
        m = ndimage.gaussian_filter(score, 1.0) > 0.45
        # (b) relative rule: greener and darker than the local open ground
        # (~25 m window). Catches juniper/pinyon on bare soil, where NDVI
        # is only 0.2-0.35.
        win = max(3, int(round(25 / res)))
        bg_bright = ndimage.gaussian_filter(
            ndimage.maximum_filter(ndimage.gaussian_filter(bright, 1.5), win), 8)
        bg_ndvi = ndimage.gaussian_filter(
            ndimage.minimum_filter(ndimage.gaussian_filter(ndvi, 1.5), win), 8)
        rel = ramp(ndvi - bg_ndvi, 0.05, 0.15) * ramp(bright / (bg_bright + 1e-6), 0.78, 0.58)
        rel *= ramp(bg_bright, 0.18, 0.28)  # inside big shadows NDVI is noise
        m |= ndimage.gaussian_filter(rel, 0.8) > 0.35
        if "wc" in f:  # trust WorldCover "tree" to lower the bar a little
            m |= (score > 0.35) & (f["wc"] == 10)
    m = ndimage.binary_opening(m, iterations=1)
    m = ndimage.binary_closing(m, iterations=1)
    lab, n = ndimage.label(m)
    sizes = ndimage.sum(m, lab, range(1, n + 1)) * res * res
    keep = np.zeros(n + 1, bool)
    keep[1:] = sizes >= min_area_m2
    return keep[lab]


def segment_crowns(f, mask, chm=None, res=1.0, min_crown_m=2.5):
    if chm is not None:
        surf = ndimage.gaussian_filter(chm, 1.0)
    else:
        # Crown centres are the brightest NIR, greenest pixels; shadowed gaps sit between.
        surf = ndimage.gaussian_filter(f["nir"] * np.clip(f["ndvi"], 0, 1), 1.5)
        surf = surf + 0.15 * ndimage.distance_transform_edt(mask) * res / 10.0
    surf = np.where(mask, surf, 0)
    min_dist = max(1, int(round(min_crown_m / res)))
    peaks = peak_local_max(surf, min_distance=min_dist, labels=mask.astype(np.int32), exclude_border=False)
    markers = np.zeros(mask.shape, np.int32)
    markers[peaks[:, 0], peaks[:, 1]] = np.arange(1, len(peaks) + 1)
    seg = watershed(-surf, markers, mask=mask)
    return seg, peaks


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir")
    ap.add_argument("--dem", help="1 m DEM on the grid, for Z")
    ap.add_argument("--chm", help="canopy height model (m) on the grid; much better heights")
    ap.add_argument("--type", help="give every tree this Type instead of the NIR guess "
                    "(e.g. Conifer for pinyon-juniper / ponderosa country)")
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()

    grid = Grid.load(os.path.join(args.dir, "grid.json"))
    f = features(args.dir, grid)
    chm = rasterio.open(args.chm).read(1).astype(np.float32) if args.chm else None
    dem = rasterio.open(args.dem).read(1).astype(np.float32) if args.dem else None
    mask = canopy_mask(f, chm, res=grid.res)
    with rasterio.open(os.path.join(args.dir, "canopy.tif"), "w", **grid.profile(1, "uint8")) as dst:
        dst.write(mask.astype(np.uint8)[None])

    seg, peaks = segment_crowns(f, mask, chm, res=grid.res)
    n = len(peaks)
    idx = np.arange(1, n + 1)
    area = ndimage.sum(np.ones_like(seg), seg, idx) * grid.res ** 2
    nir = ndimage.mean(f["nir"], seg, idx)
    hmax = ndimage.maximum(chm, seg, idx) if chm is not None else None
    rng = np.random.default_rng(args.seed)
    nir_cut = np.percentile(nir, 35) if n else 0  # darkest third ~ conifers (guess)

    # Big segments are merged crowns in dense forest: split them into several
    # trees placed at random canopy pixels of that segment.
    MAX_CROWN_M = 14.0
    objs = ndimage.find_objects(seg)
    points = []  # (row, col, diameter, segment index)
    for i, (r, c) in enumerate(peaks):
        if area[i] < 3.0:  # smaller blobs are mostly shrubs or noise
            continue
        k = int(np.ceil(area[i] / (np.pi * (MAX_CROWN_M / 2) ** 2)))
        diam = 2 * np.sqrt(area[i] / k / np.pi)
        points.append((r, c, diam, i))
        if k > 1 and objs[i] is not None:
            sl = objs[i]
            rr, cc = np.nonzero(seg[sl] == i + 1)
            pick = rng.choice(len(rr), size=min(k - 1, len(rr)), replace=False)
            points += [(rr[j] + sl[0].start, cc[j] + sl[1].start, diam, i) for j in pick]

    rows, feats = [], []
    for n_out, (r, c, diam, i) in enumerate(points):
        conifer = bool(nir[i] < nir_cut)
        if hmax is not None:
            h = float(hmax[i])
        else:
            # Rough allometry: conifers taller for their crown width. Guess, replace with lidar.
            h = float(np.clip((1.6 * diam + 1.0) if conifer else (1.1 * diam + 1.5), 2, 40))
        x_m, y_m = (c + 0.5) * grid.res, (r + 0.5) * grid.res
        z_m = float(dem[r, c]) if dem is not None else 0.0
        easting, northing = grid.west + x_m, grid.north - y_m
        rows.append({
            "Name": f"T{n_out:06d}", "X": round(x_m * 100, 1), "Y": round(y_m * 100, 1),
            "Z": round(z_m * 100, 1), "Yaw": round(float(rng.uniform(0, 360)), 1),
            "CrownDiameterM": round(float(diam), 2), "HeightM": round(h, 2),
            "Type": args.type or ("Conifer" if conifer else "Broadleaf"),
        })
        feats.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [round(easting, 2), round(northing, 2)]},
                      "properties": {k: v for k, v in rows[-1].items() if k not in ("X", "Y", "Z")}})

    with open(os.path.join(args.dir, "trees.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["Name"])
        w.writeheader()
        w.writerows(rows)
    with open(os.path.join(args.dir, "trees.geojson"), "w") as fh:
        json.dump({"type": "FeatureCollection", "crs": {"type": "name", "properties": {"name": grid.crs}},
                   "features": feats}, fh)
    km2 = grid.width * grid.height * grid.res ** 2 / 1e6
    print(f"canopy {mask.mean():.1%}, {len(rows)} trees ({len(rows) / km2:.0f}/km2), "
          f"{sum(r['Type'] == 'Conifer' for r in rows)} conifer")


if __name__ == "__main__":
    main()
