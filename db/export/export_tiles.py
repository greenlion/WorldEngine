#!/usr/bin/env python3
"""Export Unreal Landscape tiles from the WorldEngine PostGIS cache.

For every tile of a terrain grid this writes
  heightmap_x{tx}_y{ty}.png   16-bit greyscale PNG
  heightmap_x{tx}_y{ty}.r16   16-bit little-endian RAW (same data)
  imagery_x{tx}_y{ty}.png     8-bit RGB, same pixel grid as the heightmap (if imagery is loaded)
plus landscape.json with the Landscape scale and Z location that reproduce
real elevations. The _x{n}_y{n} suffix is the naming Unreal's tiled landscape
import recognises.

Requires: psql and gdal_translate on PATH.

Example
  export_tiles.py --grid boulder_sample --out ./out --method Cubic
"""
import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile


def psql(args, sql):
    cmd = ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-q", "-At"]
    if args.dsn:
        cmd.append(args.dsn)
    # GDAL output drivers are disabled in PostGIS by default.
    sql = "SET postgis.gdal_enabled_drivers = 'PNG GTiff';\n" + sql
    r = subprocess.run(cmd, input=sql, text=True, check=True, stdout=subprocess.PIPE)
    return r.stdout.strip()


def fetch_bytes(args, expr):
    out = psql(args, f"SELECT encode({expr}, 'base64');")
    return base64.b64decode(out) if out else None


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--grid", required=True, help="we.terrain_grid name")
    p.add_argument("--out", required=True)
    p.add_argument("--method", default="Cubic",
                   help="NearestNeighbor, Bilinear, Cubic, CubicSpline or Lanczos (default Cubic)")
    p.add_argument("--imagery-method", default="Cubic")
    p.add_argument("--tiles", nargs="*", help="tx,ty pairs; default every tile in the grid")
    p.add_argument("--refit-z", action="store_true", help="recompute the grid's z range first")
    p.add_argument("--no-imagery", action="store_true")
    p.add_argument("--dsn")
    args = p.parse_args()

    os.makedirs(args.out, exist_ok=True)
    row = psql(args, f"SELECT grid_id, tiles_x, tiles_y, z_base_m IS NULL FROM we.terrain_grid "
                     f"WHERE name = '{args.grid.replace(chr(39), chr(39) * 2)}';")
    if not row:
        sys.exit(f"no grid named {args.grid}")
    gid, tiles_x, tiles_y, no_z = row.split("|")
    gid, tiles_x, tiles_y = int(gid), int(tiles_x), int(tiles_y)
    if args.refit_z or no_z == "t":
        print(psql(args, f"SELECT * FROM we.fit_grid_z({gid});"), file=sys.stderr)

    if args.tiles:
        tiles = [tuple(int(v) for v in t.split(",")) for t in args.tiles]
    else:
        tiles = [(x, y) for y in range(tiles_y) for x in range(tiles_x)]

    m = args.method.replace("'", "")
    im = args.imagery_method.replace("'", "")
    for tx, ty in tiles:
        stem = f"x{tx}_y{ty}"
        tif = fetch_bytes(args, f"ST_AsGDALRaster(we.dem_heightmap_u16({gid}, {tx}, {ty}, '{m}'), 'GTiff')")
        if tif is None:
            print(f"tile {stem}: no DEM coverage, skipped", file=sys.stderr)
            continue
        with tempfile.TemporaryDirectory() as td:
            tpath = os.path.join(td, "h.tif")
            with open(tpath, "wb") as f:
                f.write(tif)
            png = os.path.join(args.out, f"heightmap_{stem}.png")
            raw = os.path.join(args.out, f"heightmap_{stem}.r16")
            subprocess.run(["gdal_translate", "-q", "-of", "PNG", tpath, png], check=True)
            env_path = os.path.join(td, "h.img")
            subprocess.run(["gdal_translate", "-q", "-of", "ENVI", "-co", "INTERLEAVE=BSQ", tpath, env_path], check=True)
            # ENVI writes native byte order; Unreal wants little-endian.
            if sys.byteorder != "little":
                sys.exit("RAW export assumes a little-endian host")
            os.replace(env_path, raw)
        for ext in (".aux.xml",):
            if os.path.exists(png + ext):
                os.remove(png + ext)
        print(f"wrote {png} and {raw}", file=sys.stderr)

        if not args.no_imagery:
            img = fetch_bytes(args, f"ST_AsPNG(we.imagery_1m({gid}, {tx}, {ty}, '{im}'), ARRAY[1,2,3])")
            if img:
                ipath = os.path.join(args.out, f"imagery_{stem}.png")
                with open(ipath, "wb") as f:
                    f.write(img)
                print(f"wrote {ipath}", file=sys.stderr)

    params = json.loads(psql(args, f"SELECT we.unreal_landscape_params({gid});"))
    params["heightmap_method"] = args.method
    with open(os.path.join(args.out, "landscape.json"), "w") as f:
        json.dump(params, f, indent=2)
    print(json.dumps(params, indent=2))


if __name__ == "__main__":
    main()
