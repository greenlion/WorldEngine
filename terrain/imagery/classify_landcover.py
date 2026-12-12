#!/usr/bin/env python3
"""Turn imagery into Unreal Landscape paint-layer weightmaps.

Layers: grass, rock, dirt, road, water (plus forest_floor under tree canopy,
which can be merged into dirt with --no-forest-floor).

Each pixel gets a soft membership per layer from simple, explainable rules
(NDVI, brightness, water index, SWIR, slope, OSM vectors, WorldCover prior).
Memberships are normalised to sum to 1 and written as 8-bit PNGs whose
values sum to 255, the format the Landscape "Import from file" layer
weightmaps expect. Sizes match the grid (and so the 1 m heightmap).

Usage:
  python classify_landcover.py data/boulder [--dem dem_1m.tif] [--no-osm]
"""
from __future__ import annotations

import argparse
import json
import os

import numpy as np
import rasterio
from PIL import Image
from scipy import ndimage

from grid import Grid

LAYERS = ["grass", "rock", "dirt", "road", "water", "forest_floor"]
PREVIEW = {  # RGB colours for the QA preview image
    "grass": (96, 160, 64), "rock": (150, 150, 150), "dirt": (150, 110, 70),
    "road": (40, 40, 40), "water": (40, 90, 200), "forest_floor": (40, 90, 30),
}
# ESA WorldCover classes
WC_TREE, WC_SHRUB, WC_GRASS, WC_CROP, WC_BUILT, WC_BARE, WC_SNOW, WC_WATER, WC_WETLAND = 10, 20, 30, 40, 50, 60, 70, 80, 90


def ramp(x, lo, hi):
    """0 below lo, 1 above hi, linear in between (works for lo > hi too)."""
    return np.clip((x - lo) / (hi - lo), 0, 1)


def read(path):
    with rasterio.open(path) as s:
        return s.read().astype(np.float32)


def local_std(a, size):
    m = ndimage.uniform_filter(a, size)
    m2 = ndimage.uniform_filter(a * a, size)
    return np.sqrt(np.maximum(m2 - m * m, 0))


def slope_deg(dem, res):
    gy, gx = np.gradient(dem, res)
    return np.degrees(np.arctan(np.hypot(gx, gy)))


def features(d: str, grid: Grid, dem_path=None):
    f = {}
    naip_p, s2_p, wc_p = (os.path.join(d, n) for n in ("naip_rgbn.tif", "s2_bgrn_swir.tif", "worldcover.tif"))
    if os.path.exists(naip_p):
        r, g, b, n = read(naip_p)
        f["src"] = "naip"
    else:
        b, g, r, n, _, _ = read(s2_p)
        # S2 reflectance is darker than NAIP DN/255; stretch so thresholds carry over.
        r, g, b, n = (np.clip(x * 3.0, 0, 1) for x in (r, g, b, n))
        f["src"] = "s2"
    eps = 1e-6
    f["ndvi"] = (n - r) / (n + r + eps)
    f["ndwi"] = (g - n) / (g + n + eps)           # McFeeters water index
    f["bright"] = (r + g + b) / 3
    mx, mn = np.maximum(np.maximum(r, g), b), np.minimum(np.minimum(r, g), b)
    f["sat"] = (mx - mn) / (mx + eps)
    f["redness"] = (r - b) / (r + b + eps)         # dirt/soil is redder than rock/concrete
    f["nir"] = n
    f["tex"] = local_std(f["bright"], 5)           # roughness at ~5 m
    f["tex15"] = local_std(f["bright"], 15)        # cliffs/ledges: strong variance at ~15 m
    f["valid"] = ~np.isnan(r)
    f["res"] = grid.res
    if os.path.exists(s2_p):
        sb, sg, sr, sn, s11, s12 = read(s2_p)
        f["mndwi"] = (sg - s11) / (sg + s11 + eps)  # water vs everything at 20 m
        f["ndbi"] = (s11 - sn) / (s11 + sn + eps)   # bare/built vs vegetation
    if os.path.exists(wc_p):
        f["wc"] = read(wc_p)[0].astype(np.uint8)
    if dem_path:
        with rasterio.open(dem_path) as s:
            if (s.width, s.height) != (grid.width, grid.height):
                raise SystemExit("--dem must be on the same grid (use fetch_imagery --grid-from)")
            f["slope"] = slope_deg(s.read(1).astype(np.float32), grid.res)
    for k, v in f.items():
        if isinstance(v, np.ndarray) and v.dtype.kind == "f" and v.ndim:
            f[k] = np.nan_to_num(v)
    return f


def classify(f, osm_masks=None, canopy=None, spectral_water=False):
    ndvi, bright = f["ndvi"], f["bright"]
    shape = ndvi.shape
    wc = f.get("wc", np.zeros(shape, np.uint8))
    zeros = np.zeros(shape, np.float32)

    veg = ramp(ndvi, 0.10, 0.30)                    # any vegetation
    bare = 1 - veg

    # Water. Deep shadows (canyons, north faces) look exactly like water
    # spectrally, so spectral water only counts near a known water body
    # (WorldCover or OSM) unless spectral_water=True.
    spectral = np.maximum(ramp(f["ndwi"], 0.0, 0.15) * ramp(bright, 0.45, 0.25),
                          ramp(f.get("mndwi", zeros - 1), 0.1, 0.3))
    spectral *= ramp(ndvi, 0.15, 0.0)               # vegetated pixels are never water
    # WorldCover also mislabels canyon shadow as water; keep only patches >= 1 ha.
    known = wc == WC_WATER
    if known.any():
        lab, n = ndimage.label(known)
        big = np.zeros(n + 1, bool)
        big[1:] = ndimage.sum(known, lab, range(1, n + 1)) >= 10000 / (f["res"] ** 2)
        known = big[lab]
    if osm_masks is not None:
        known = known | (osm_masks[2] > 0.5)
    if not spectral_water:
        spectral *= ndimage.binary_dilation(known, iterations=30)
    water = np.maximum(spectral, known * 0.8)

    # Rock vs dirt among bare pixels: rock is greyer, more textured, steeper.
    # Rock if ANY cue says so: grey/bluish (limestone, and shadowed faces lit
    # by blue skylight), rough at 5 or 15 m (ledges, cliffs), WorldCover bare,
    # or steep (--dem, the strongest cue). Reddish smooth ground stays dirt.
    rockiness = np.maximum.reduce([
        ramp(f["redness"], 0.06, -0.04),
        ramp(f["tex"], 0.04, 0.09),
        ramp(f["tex15"], 0.05, 0.11),
        0.6 * (wc == WC_BARE),
        ramp(bright, 0.18, 0.10),
    ])
    if "slope" in f:
        rockiness = np.maximum(rockiness, ramp(f["slope"], 30, 45))
    rock = bare * np.clip(rockiness, 0, 1)
    dirt = bare * (1 - np.clip(rockiness, 0, 1))
    # Sparse / dry vegetation reads as dirt-grass mix.
    sparse = ramp(ndvi, 0.10, 0.20) * ramp(ndvi, 0.35, 0.22)
    grass = veg * (1 - 0.3 * sparse)
    dirt = dirt + veg * 0.3 * sparse

    road = zeros.copy()
    if osm_masks is not None:
        paved, unpaved, osm_water = osm_masks
        road = paved
        dirt = np.maximum(dirt * (1 - unpaved), unpaved)
        water = np.maximum(water, osm_water)
    else:
        # No vectors: flat grey low-texture built-up pixels become road.
        road = bare * (wc == WC_BUILT) * ramp(f["sat"], 0.25, 0.10) * ramp(f["tex"], 0.06, 0.03)

    forest = zeros.copy()
    if canopy is not None:
        forest = canopy.astype(np.float32) * (1 - road) * (1 - water)

    # Higher-priority layers suppress lower ones.
    keep = (1 - water) * (1 - road)
    grass, rock, dirt = grass * keep * (1 - forest), rock * keep, dirt * keep * (1 - forest)
    rock = rock * (1 - forest)
    stack = np.stack([grass, rock, dirt, road * (1 - water), water, forest]).astype(np.float32)
    # Slight blur so layer edges blend instead of stair-stepping at 1 m.
    stack = ndimage.gaussian_filter(stack, sigma=(0, 0.7, 0.7))
    s = stack.sum(0)
    stack[0][s < 1e-3] = 1.0                        # nothing claimed -> grass
    stack /= stack.sum(0, keepdims=True)
    return stack


def to_uint8_weights(stack):
    """Quantise so every pixel's layer weights sum to exactly 255."""
    w = np.floor(stack * 255).astype(np.int32)
    rem = 255 - w.sum(0)
    frac = stack * 255 - w
    order = np.argsort(-frac, axis=0)
    for k in range(stack.shape[0]):
        idx = order[k]
        add = (rem > k).astype(np.int32)
        np.put_along_axis(w, idx[None], np.take_along_axis(w, idx[None], 0) + add[None], 0)
    return w.astype(np.uint8)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", help="output folder of fetch_imagery.py")
    ap.add_argument("--dem", help="1 m DEM on the same grid (adds slope -> rock)")
    ap.add_argument("--no-osm", action="store_true", help="skip Overpass roads/water")
    ap.add_argument("--canopy", help="canopy mask GeoTIFF from detect_trees.py (adds forest_floor)")
    ap.add_argument("--spectral-water", action="store_true",
                    help="allow water from imagery anywhere (off: shadows get mistaken for water)")
    ap.add_argument("--no-forest-floor", action="store_true", help="merge forest_floor into dirt")
    args = ap.parse_args()

    grid = Grid.load(os.path.join(args.dir, "grid.json"))
    f = features(args.dir, grid, args.dem)
    osm_masks = None
    if not args.no_osm:
        import osm
        cache = os.path.join(args.dir, "osm.json")
        data = None
        if os.path.exists(cache):
            data = json.load(open(cache))
        else:
            try:
                data = osm.fetch(grid)
                json.dump(data, open(cache, "w"))
            except Exception as e:  # Overpass is often busy; spectral fallback still works
                print(f"WARNING: Overpass failed ({e}); roads from imagery only. "
                      f"Put an Overpass JSON at {cache} to use OSM.")
        if data is not None:
            osm_masks = osm.rasterize_osm(data, grid)
    canopy = None
    cpath = args.canopy or os.path.join(args.dir, "canopy.tif")
    if os.path.exists(cpath):
        canopy = read(cpath)[0] > 0
    stack = classify(f, osm_masks, canopy, args.spectral_water)
    layers = list(LAYERS)
    if args.no_forest_floor or canopy is None:
        stack[2] += stack[5]
        stack, layers = stack[:5], layers[:5]
    w = to_uint8_weights(stack)

    out = os.path.join(args.dir, "weightmaps")
    os.makedirs(out, exist_ok=True)
    for name, layer in zip(layers, w):
        Image.fromarray(layer, "L").save(os.path.join(out, f"{name}.png"))
    with rasterio.open(os.path.join(out, "weights.tif"), "w",
                       **grid.profile(len(layers), "uint8")) as dst:
        dst.write(w)
        dst.descriptions = tuple(layers)
    # QA preview: weighted blend of layer colours.
    rgb = np.tensordot(stack.transpose(1, 2, 0), np.array([PREVIEW[n] for n in layers], np.float32), 1)
    Image.fromarray(np.clip(rgb, 0, 255).astype(np.uint8)).save(os.path.join(out, "preview.png"))
    share = {n: round(float(stack[i].mean()), 3) for i, n in enumerate(layers)}
    print(f"source={f['src']} layer coverage: {share}")
    json.dump({"layers": layers, "coverage": share, "source": f["src"]},
              open(os.path.join(out, "summary.json"), "w"), indent=2)


if __name__ == "__main__":
    main()
