#!/usr/bin/env python3
"""Load DEM and imagery rasters for a bounding box into the WorldEngine PostGIS cache.

Every input (local file, URL, or a source resolved from --source) is cut to
the bounding box plus a margin with gdal_translate (whole source pixels, no
resampling), cut into 256x256 tiles by
raster2pgsql, and appended to we.dem_tile or we.imagery_tile. Cached 1 m tiles
that overlap the new data are invalidated.

Requires: gdal_translate, gdalinfo, raster2pgsql, psql on PATH. Python stdlib only.
Database connection comes from the usual libpq variables (PGHOST, PGPORT,
PGDATABASE, PGUSER, PGPASSWORD) or --dsn.

Examples
  # ASTER GDEM v3 tiles you downloaded from NASA Earthdata
  ingest.py dem --bbox -105.30 40.00 -105.25 40.03 --product ASTGTM_v3 \
      --files ASTGTMV003_N40W106_dem.tif

  # ASTER GDEM v3 fetched from LP DAAC (needs an Earthdata token)
  EARTHDATA_TOKEN=... ingest.py dem --bbox ... --source aster

  # Copernicus GLO-30 from the public AWS bucket (no login; stand-in for ASTER)
  ingest.py dem --bbox ... --source copernicus

  # Sentinel-2 L2A true-colour from the public AWS bucket
  ingest.py imagery --bbox ... --product S2_L2A_TCI --acquired 2024-08-28 \
      --files https://sentinel-cogs.s3.us-west-2.amazonaws.com/sentinel-s2-l2a-cogs/13/T/DE/2024/8/S2B_13TDE_20240828_0_L2A/TCI.tif
"""
import argparse
import json
import re
import math
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

ASTER_URL = "https://e4ftl01.cr.usgs.gov/ASTT/ASTGTM.003/2000.03.01/ASTGTMV003_{tile}.zip"
COP30_URL = ("https://copernicus-dem-30m.s3.amazonaws.com/"
             "Copernicus_DSM_COG_10_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM/"
             "Copernicus_DSM_COG_10_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM.tif")

DEFAULT_RES_M = {"ASTGTM_v3": 30.0, "COP_GLO30": 30.0, "S2_L2A_TCI": 10.0}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def run(cmd, **kw):
    log("+", " ".join(cmd) if isinstance(cmd, list) else cmd)
    return subprocess.run(cmd, check=True, **kw)


def psql(args, sql, capture=False):
    cmd = ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-q", "-At"]
    if args.dsn:
        cmd.append(args.dsn)
    r = subprocess.run(cmd, input=sql, text=True, check=True,
                       stdout=subprocess.PIPE if capture else None)
    return r.stdout.strip() if capture else None


def sql_lit(s):
    return "NULL" if s is None else "'" + str(s).replace("'", "''") + "'"


def degree_tiles(bbox):
    """1x1 degree tiles (lower-left corner) touching bbox."""
    minx, miny, maxx, maxy = bbox
    for lat in range(math.floor(miny), math.ceil(maxy)):
        for lon in range(math.floor(minx), math.ceil(maxx)):
            yield lat, lon


def aster_tile_name(lat, lon):
    return "{}{:02d}{}{:03d}".format("N" if lat >= 0 else "S", abs(lat),
                                      "E" if lon >= 0 else "W", abs(lon))


def resolve_source(args, workdir):
    """Turn --source into a list of local paths or GDAL-readable URLs."""
    out = []
    if args.source == "copernicus":
        args.product = args.product or "COP_GLO30"
        for lat, lon in degree_tiles(args.bbox):
            out.append("/vsicurl/" + COP30_URL.format(
                ns="N" if lat >= 0 else "S", lat=abs(lat),
                ew="E" if lon >= 0 else "W", lon=abs(lon)))
    elif args.source == "aster":
        # UNTESTED: LP DAAC was not reachable from the build environment.
        args.product = args.product or "ASTGTM_v3"
        token = os.environ.get("EARTHDATA_TOKEN")
        if not token:
            sys.exit("--source aster needs EARTHDATA_TOKEN (create one at urs.earthdata.nasa.gov)")
        for lat, lon in degree_tiles(args.bbox):
            name = aster_tile_name(lat, lon)
            url = ASTER_URL.format(tile=name)
            zpath = os.path.join(workdir, name + ".zip")
            log("download", url)
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
            with urllib.request.urlopen(req) as r, open(zpath, "wb") as f:
                shutil.copyfileobj(r, f)
            with zipfile.ZipFile(zpath) as z:
                dem = [n for n in z.namelist() if n.endswith("_dem.tif")]
                z.extract(dem[0], workdir)
                out.append(os.path.join(workdir, dem[0]))
    return out


def gdal_input(path):
    if path.startswith(("http://", "https://")):
        return "/vsicurl/" + path
    return path


def raster_srid(path):
    info = json.loads(subprocess.run(["gdalinfo", "-json", path], check=True,
                                     stdout=subprocess.PIPE, text=True).stdout)
    wkt = info.get("coordinateSystem", {}).get("wkt", "")
    # The last ID["EPSG",n] in the WKT is the CRS's own code.
    ids = re.findall(r'ID\["EPSG",(\d+)\]', wkt)
    if not ids:
        sys.exit(f"{path}: cannot determine EPSG code; reproject it first")
    return int(ids[-1]), info


def pixel_window(gsrc, info, srid, bbox4326):
    """Source pixel window (xoff, yoff, xsize, ysize) covering a lon/lat box,
    rounded outwards to whole pixels and clamped to the file."""
    minx, miny, maxx, maxy = bbox4326
    corners = [(minx, miny), (minx, maxy), (maxx, miny), (maxx, maxy),
               ((minx + maxx) / 2, miny), ((minx + maxx) / 2, maxy),
               (minx, (miny + maxy) / 2), (maxx, (miny + maxy) / 2)]
    if srid != 4326:
        out = subprocess.run(["gdaltransform", "-s_srs", "EPSG:4326", "-t_srs", f"EPSG:{srid}",
                              "-output_xy"],
                             input="\n".join(f"{x} {y}" for x, y in corners),
                             text=True, check=True, stdout=subprocess.PIPE).stdout
        corners = [tuple(map(float, line.split()[:2])) for line in out.strip().splitlines()]
    gt = info["geoTransform"]
    if gt[2] or gt[4]:
        sys.exit("rotated rasters are not supported")
    w, h = info["size"]
    cols = [(x - gt[0]) / gt[1] for x, _ in corners]
    rows = [(y - gt[3]) / gt[5] for _, y in corners]
    x0, x1 = max(0, math.floor(min(cols))), min(w, math.ceil(max(cols)))
    y0, y1 = max(0, math.floor(min(rows))), min(h, math.ceil(max(rows)))
    if x0 >= x1 or y0 >= y1:
        return None
    return x0, y0, x1 - x0, y1 - y0


def ingest_one(args, src, workdir, n):
    gsrc = gdal_input(src)
    srid, info = raster_srid(gsrc)
    minx, miny, maxx, maxy = args.bbox
    m = args.margin_deg
    clip = os.path.join(workdir, f"clip_{n}.tif")
    # Cut a window of whole source pixels with gdal_translate -srcwin. Using
    # gdalwarp -te here would silently pick a new pixel size and resample the
    # "native" data (striping in the 1 m output), and -projwin can round away
    # the edge row of a file (a nodata seam where two 1x1 degree tiles meet).
    win = pixel_window(gsrc, info, srid, (minx - m, miny - m, maxx + m, maxy + m))
    if win is None:
        log(f"{src}: does not overlap the bbox, skipped")
        return
    # Always store an explicit nodata value. Some products (e.g. Copernicus DEM)
    # have none.
    src_nodata = info["bands"][0].get("noDataValue")
    nodata = src_nodata if src_nodata is not None else (-9999 if args.kind == "dem" else 0)
    run(["gdal_translate", "-q", "-srcwin", *map(str, win),
         "-a_nodata", str(nodata), "-co", "COMPRESS=DEFLATE", "-co", "TILED=YES", gsrc, clip])

    stage = f"we_stage.load_{os.getpid()}_{n}"
    r2p = ["raster2pgsql", "-e", "-s", str(srid), "-t", "256x256", "-c", "-N", str(nodata), clip, stage]
    sql = subprocess.run(r2p, check=True, stdout=subprocess.PIPE, text=True).stdout

    table = "we.dem_tile" if args.kind == "dem" else "we.imagery_tile"
    res = args.native_res or DEFAULT_RES_M.get(args.product)
    psql(args, f"""
BEGIN;
{sql}
WITH src AS (
    INSERT INTO we.raster_source (kind, product, uri, acquired, native_res_m, srid, priority, footprint, notes)
    SELECT {sql_lit(args.kind)}, {sql_lit(args.product)}, {sql_lit(src)}, {sql_lit(args.acquired)}::date,
           {sql_lit(res)}::real, {srid}, {args.priority},
           ST_Transform(ST_Envelope(ST_Union(ST_Envelope(rast))), 4326), {sql_lit(args.notes)}
    FROM {stage}
    ON CONFLICT (product, uri) DO UPDATE SET loaded_at = now(), footprint = EXCLUDED.footprint
    RETURNING source_id, footprint
), old AS (
    DELETE FROM {table} t USING src WHERE t.source_id = src.source_id
)
INSERT INTO {table} (source_id, footprint, rast)
SELECT src.source_id, ST_Transform(ST_Envelope(s.rast), 4326), s.rast
FROM {stage} s CROSS JOIN src;
SELECT we.invalidate_1m_cache(
    ST_MakeEnvelope({minx - m}, {miny - m}, {maxx + m}, {maxy + m}, 4326), {sql_lit(args.kind)});
DROP TABLE {stage};
COMMIT;
""")
    log(f"loaded {src} -> {table}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("kind", choices=["dem", "imagery"])
    p.add_argument("--bbox", nargs=4, type=float, required=True,
                   metavar=("MINLON", "MINLAT", "MAXLON", "MAXLAT"))
    p.add_argument("--files", nargs="*", default=[], help="local paths or http(s) URLs (COGs are read remotely)")
    p.add_argument("--source", choices=["aster", "copernicus"], help="fetch DEM tiles for the bbox")
    p.add_argument("--product", help="product name stored with the data, e.g. ASTGTM_v3, S2_L2A_TCI")
    p.add_argument("--acquired", help="acquisition date YYYY-MM-DD (imagery)")
    p.add_argument("--native-res", type=float, help="native ground resolution in metres")
    p.add_argument("--priority", type=int, default=100, help="higher wins where products overlap")
    p.add_argument("--margin-deg", type=float, default=0.01,
                   help="extra border loaded around bbox so interpolation has neighbours (default 0.01 deg ~1 km)")
    p.add_argument("--notes")
    p.add_argument("--dsn", help="libpq connection string; default uses PG* environment variables")
    args = p.parse_args()

    if args.source and args.kind != "dem":
        sys.exit("--source is only for dem")
    with tempfile.TemporaryDirectory(prefix="we_ingest_") as workdir:
        inputs = list(args.files) + resolve_source(args, workdir)
        if not inputs:
            sys.exit("nothing to load: give --files or --source")
        if not args.product:
            sys.exit("--product is required with --files")
        for n, src in enumerate(inputs):
            ingest_one(args, src, workdir, n)


if __name__ == "__main__":
    main()
