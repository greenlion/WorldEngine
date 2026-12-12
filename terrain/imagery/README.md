# Satellite imagery → terrain layers and trees (v1)

Turns free imagery into two things Unreal can import:

* **Landscape paint-layer weightmaps** (`weightmaps/*.png`): grass, rock, dirt,
  road, water, forest_floor. 8-bit, one PNG per layer, weights sum to 255 per
  pixel, same size as the 1 m grid (so the same size as the 1 m heightmap).
* **Tree points** (`trees.csv`, `trees.geojson`): one row per detected crown
  with position, yaw, crown diameter, height and Conifer/Broadleaf.

## Imagery sources (all free, through Microsoft Planetary Computer)

| Source | Where | Resolution | Used for |
|---|---|---|---|
| NAIP | USA only | 0.3–1 m RGB + NIR, every 2–3 yrs | Primary: NDVI, texture, crowns |
| Sentinel-2 L2A | Global | 10 m (SWIR 20 m), ~5 days | Water (MNDWI), fallback outside the US |
| ESA WorldCover 2021 | Global | 10 m classes | Prior for water, bare rock, trees, built-up |
| OpenStreetMap (Overpass) | Global | vectors | Roads, paths, water bodies |

Tradeoff: at 1 m the weightmaps and individual trees only really work with
NAIP (or another sub-metre source). Outside the US the pipeline falls back
to Sentinel-2, which gives plausible 10 m layer patches but cannot separate
individual crowns; treat its tree output as density, not real trees.

## Run

```bash
pip install -r requirements.txt
# Project sample area: 4x4 km around the Grand Canyon Visitor Center (shared bbox).
# 1. imagery on a 1 m UTM grid (prefer --grid-from the 1 m DEM from the PostGIS cache)
python fetch_imagery.py --bbox -112.13122 36.04103 -112.08678 36.07697 --out data/grand_canyon
# 2. trees first, so the canopy mask can drive the forest_floor layer
python detect_trees.py data/grand_canyon --type Conifer [--dem dem_1m.tif] [--chm chm_1m.tif]
# 3. weightmaps
python classify_landcover.py data/grand_canyon [--dem dem_1m.tif]
```

`--grid-from dem.tif` makes every output line up pixel for pixel with the
heightmap. `--dem` adds slope (steep → rock) and tree Z values.

## Unreal import

* **Weightmaps:** create the Landscape from the heightmap, add Landscape
  Layer Info objects named `grass`, `rock`, `dirt`, `road`, `water`,
  `forest_floor`, and import each PNG in the layer's "Import from file".
  Heightmap and weightmaps must be the same size; use a valid Landscape size
  (e.g. 1009, 2017, 4033) by choosing the bbox or cropping.
* **Trees:** `trees.csv` is landscape-local, in centimetres, with origin at
  the north-west corner of the grid (where the Landscape puts pixel 0,0),
  +X east, +Y south. Import it as a DataTable (row struct with X, Y, Z, Yaw,
  CrownDiameterM, HeightM, Type) and feed it to PCG, or read it with an
  editor Python script that adds foliage instances. Scale meshes by
  `HeightM / mesh height`. Z is 0 without `--dem`, so project points onto the
  landscape in PCG. *Exact PCG node setup not yet tested in the editor.*

## How it decides (assumptions, all tunable in code)

* Vegetation = NDVI ramp 0.10–0.30. Sparse/dry vegetation is a grass/dirt mix.
* Bare ground is rock if any cue says so: grey/bluish colour, roughness at
  5 m or 15 m, deep shadow, WorldCover bare, or slope > 30–45° (`--dem`).
  Otherwise dirt (reddish, smooth). Red sandstone slopes can still land in
  dirt until a DEM supplies slope.
* Water = OSM water or WorldCover water patches ≥ 1 ha, plus imagery water
  near those. Canyon shadows look exactly like water in imagery, so imagery
  alone never creates water unless `--spectral-water` is set.
* Roads come from OSM with widths per highway class (`osm.py`). Without OSM
  the imagery fallback is weak: asphalt often lands in dirt/rock.
* Canopy = vegetated and darker or rougher than lawn, OR greener and darker
  than the open ground within ~25 m (catches pinyon/juniper on bare soil,
  NDVI only 0.2–0.35); crowns by watershed. Merged crowns over 14 m are split.
  Without lidar, tree height is a crown-width guess and Conifer/Broadleaf is
  a NIR-brightness guess (relative within the area, so use `--type Conifer`
  where everything is conifer, as at the Grand Canyon). A canopy height model (`--chm`, e.g. USGS 3DEP lidar
  DSM − DTM) fixes both. ASTER (30 m) cannot resolve tree height.
* Roofs read as rock/dirt; the building meshes cover them.

## Not done yet

* Reading/writing rasters straight from the PostGIS cache (currently GeoTIFF
  in/out; `--grid-from` is the hand-off).
* Seasonal compositing (NAIP date decides how green the meadows look).
* Shrub and grass-clump scatter, per-species mesh choice.
