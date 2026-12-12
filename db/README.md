# WorldEngine raster cache (PostGIS)

First working version of the terrain raster pipeline:

1. **Cache** ASTER GDEM (or any DEM) and satellite imagery tiles in PostGIS at native resolution.
2. **Interpolate** them in the database to 1 m on a metric grid laid out as Unreal Landscape tiles.
3. **Export** 16-bit heightmaps (PNG and RAW `.r16`), matching 1 m imagery, and the Landscape scale settings.

```
db/
  sql/001_schema.sql        tables: raster_source, dem_tile, imagery_tile, terrain_grid, *_1m_cache
  sql/002_functions.sql     resampling, caching, heightmap encoding, Unreal parameters
  ingest/ingest.py          load files/URLs for a bbox (gdal_translate + raster2pgsql + psql)
  export/export_tiles.py    write heightmap_x{tx}_y{ty}.png/.r16, imagery_x{tx}_y{ty}.png, landscape.json
  scripts/sample_grand_canyon.sh  end-to-end run on the sample area
  docker-compose.yml        local PostGIS 16 / 3.4
```

## Quick start

```bash
cd db
docker compose up -d            # or any PostgreSQL with PostGIS 3 + postgis_raster
export PGHOST=localhost PGUSER=worldengine PGPASSWORD=worldengine PGDATABASE=worldengine
./scripts/sample_grand_canyon.sh   # ~2 minutes, writes out/grand_canyon/
```

Needs `psql`, `raster2pgsql`, `gdal_translate`, `gdalinfo`, `gdaltransform` and Python 3 (stdlib only) on the
machine running the scripts. Tested with PostgreSQL 16, PostGIS 3.4.2, GDAL 3.8.4.

## How it works

**Ingest.** Each input is cut to the bbox plus a margin (default 0.01°, about 1 km) using whole source pixels, so
the cached data is the untouched original. It is split into 256×256 tiles and stored with a 4326 footprint for
indexing. Every source gets a row in `we.raster_source` with product name, date, and a `priority` used where
products overlap. Re-ingesting the same file replaces its tiles and invalidates any cached 1 m tiles it touches.

**Grid.** `we.create_grid(name, bbox)` or `we.create_grid_centered(name, lon, lat, tiles_x, tiles_y)` lays out Unreal tiles on the local UTM zone. A tile has 2016×2016 quads
(2017×2017 samples, the Epic-recommended 63 quads/section × 2×2 sections × 16×16 components). Neighbouring tiles
share their edge row/column. `tx` grows east and `ty` grows south, matching Unreal +X/+Y.

**Interpolation.** `we.dem_1m(grid, tx, ty, method)` mosaics the native tiles (per product, before warping, so there
are no seams at native tile edges), promotes DEM data to float32, warps onto the tile's 1 m grid with GDAL's kernel
via `ST_Transform(rast, alignto, method)`, crops to exactly 2017×2017, and memoises the result in
`we.dem_1m_cache`. Imagery works the same way through `we.imagery_1m`. For a one-off area use
`we.dem_bbox(bbox, srid, cell_m, method)`.

**Heightmap encoding.** `we.fit_grid_z(grid)` picks one `z_base`/`z_span` for the whole grid so all tiles share the
same scale and the seams match. `value = (elevation − z_base) / z_span × 65535`. `landscape.json` gives the Landscape
Scale (X = Y = 100 for 1 m, Z computed) and Location Z so that `z_base` sits at world Z = 0.

## Choosing an interpolation method

PostGIS exposes GDAL's warp kernels. All of them are local kernels over the 30 m posts, so none adds detail.

| Method | Behaviour at 30 m → 1 m | Use |
|---|---|---|
| `NearestNeighbor` | 30 m flat-topped steps | Debugging only |
| `Bilinear` | Continuous height, but slope jumps at every 30 m post; creases show under low sun | Cheap previews |
| `Cubic` (default) | Smooth slopes (Catmull-Rom-like, interpolating); slight overshoot on sharp ridges | Default for terrain and imagery |
| `CubicSpline` | B-spline: smoothest, but *approximating*, so it rounds peaks and valleys by a metre or two | Rolling terrain where smoothness matters more than exact posts |
| `Lanczos` | Sharpest, most ringing | Imagery; avoid for terrain |

On a Boulder test tile all five gave the same overall range within about 1 m.
`fit_grid_z` adds 10 m of headroom so Cubic/Lanczos overshoot does not clip.

True thin-plate or regularised splines (GRASS `v.surf.rst`, SAGA) are not available inside PostGIS. If they are
needed later, run them on the cached native tiles and load the result back as another product with a higher priority.

## Limits of upsampling ASTER to 1 m

- **No new information.** ASTER GDEM v3 posts every 1 arcsecond (about 30 m) and its effective resolution is
  coarser (validation studies put it around 70 m), with vertical error on the order of 10 m RMSE. At 1 m the grid is
  smooth; any detail you see below ~30 m in the game has to come from procedural noise or from imagery-driven
  displacement, not from the DEM.
- **It is a surface model, not bare earth.** ASTER (and Copernicus) heights include buildings and tree canopy.
  Buildings and tree stands show as bumps of several metres (very visible in Boulder, an earlier test area). Before placing OSM buildings the footprints should
  be flattened (for example, clip OSM footprints out and fill from the surrounding ground, or level to the footprint's
  minimum). This affects the destructible buildings work.
- **Artifacts.** ASTER has stripe and pit artifacts and voids filled from other DEMs. Cubic interpolation turns
  single-post spikes into smooth bumps; a median or low-pass filter on the native tiles before resampling may help in
  mountains.
- **Float matters.** The DEM is converted to float32 before warping. Warping ASTER's Int16 directly would round every
  1 m sample to whole metres and produce visible 1 m terraces on gentle slopes.
- **Imagery at 1 m.** Sentinel-2 is 10 m, so 1 m imagery is a smooth upscale, fine as a terrain colour/mask source
  but not for building facades. Facade textures will need higher-resolution imagery (NAIP 0.6 m in the US, or
  commercial) loaded as another imagery product with a higher priority.

## Data sources

| Data | Status here | How to load |
|---|---|---|
| ASTER GDEM v3 | Code written, **not tested**: LP DAAC (`e4ftl01.cr.usgs.gov`) was not reachable from the build environment and needs a NASA Earthdata login | `--source aster` with `EARTHDATA_TOKEN`, or download `ASTGTMV003_*_dem.tif` yourself and pass `--files` |
| Copernicus GLO-30 | Tested, used as the sample DEM stand-in. Same 1 arcsecond grid as ASTER, public on AWS, generally more accurate | `--source copernicus` |
| Sentinel-2 L2A true colour (`TCI.tif`) | Tested | `--files <COG URL>`; COGs are read remotely, only the bbox window is downloaded |

## Sample area

The project sample area is a 4×4 km square centred on the Grand Canyon Visitor Center, South Rim
(36.0590, −112.1090; WGS84 bbox S 36.04103, W −112.13122, N 36.07697, E −112.08678). The grid `grand_canyon` is
built with `we.create_grid_centered`, so it is a 4032 m square (2×2 tiles) on UTM 12N (EPSG:32612) centred on the
visitor centre, origin (north-west vertex) at E 398105, N 3993077. **This grid is the reference grid that the
buildings and imagery pipelines align to.** Elevations run from about 1050 m in the canyon to 2200 m on the rim.
Imagery is Sentinel-2 tile 12SUE, 2024-10-03 (0% cloud).

On the canyon walls the 30 m DEM posts show through as a faint grid pattern with `Cubic`. `CubicSpline` hides it
better at the cost of rounding the rim edge by a metre or two; try both on cliffs.

## Importing into Unreal

1. Create a Landscape, *Import from file*, choose the tile set (`heightmap_x0_y0.png` etc.). The `_x{n}_y{n}` suffix
   is the tiled-import naming Unreal recognises.
2. Set Scale and Location Z from `landscape.json` (`landscape_scale.x/y/z`, `landscape_location_z_cm`).
3. Section size 63×63 quads, 2×2 sections per component (2017-sample tiles).
4. The `imagery_*.png` files are on the same pixel grid as the heightmaps.

## Assumptions

- Default tile size 2016 quads at 1 m. Change with `we.create_grid(name, bbox, tile_quads)`.
- Grid CRS is the UTM zone of the bbox centre. Areas that straddle zones should pass an explicit SRID.
- Heightmap Z range is per grid. Re-running `fit_grid_z` after loading more DEM can change it, so re-export all
  tiles of the grid together.
- `postgis.gdal_enabled_drivers` is set per session by the export script; the docker image also enables PNG and GTiff.
