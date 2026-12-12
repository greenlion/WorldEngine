"""python -m osm_buildings.cli --bbox S W N E --out out_dir [--osm-json file]

Writes per building: <id>.glb (pieces as nodes) + <id>.json (manifest), and area.json.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import manifest, overpass
from .gltf import write_glb
from .parse import LocalProjection, parse
from .structure import Params, build


def ground_sampler(dsn: str | None):
    """Terrain height under a footprint. Without a DSN everything sits at z=0.
    With one, asks the PostGIS raster cache (table/column names are ASSUMPTIONS until the
    raster-cache work settles them): low percentile of the DEM in a ring around the footprint."""
    if not dsn:
        return lambda fp, proj: 0.0
    import psycopg  # optional dependency

    conn = psycopg.connect(dsn)

    def sample(fp, proj):
        # ASTER/Copernicus are surface models: buildings and trees show up as 5-15 m bumps, so
        # the DEM under the footprint is roof height, not ground. Sample a ring 3-15 m outside
        # the footprint instead and take a low percentile (ASSUMPTION: 10th) as the ground.
        ring_poly = fp.polygon.buffer(15.0).difference(fp.polygon.buffer(3.0))
        ring = [proj.inv(x, y) for x, y in ring_poly.exterior.coords]
        holes = [[proj.inv(x, y) for x, y in r.coords] for r in ring_poly.interiors]
        wkt = "POLYGON(" + ",".join("(" + ",".join(f"{lo} {la}" for lo, la in r) + ")"
                                    for r in [ring, *holes]) + ")"
        row = conn.execute(
            "SELECT percentile_cont(0.1) WITHIN GROUP (ORDER BY (pv).val) FROM ("
            " SELECT ST_PixelAsPoints(ST_Clip(rast, g)) pv FROM dem_1m,"
            " ST_Transform(ST_GeomFromText(%s, 4326), ST_SRID(rast)) g WHERE ST_Intersects(rast, g)) s",
            (wkt,)).fetchone()
        return float(row[0]) if row and row[0] is not None else 0.0
    return sample


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--bbox", nargs=4, type=float, metavar=("S", "W", "N", "E"), required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--osm-json", help="use a saved Overpass response instead of fetching")
    ap.add_argument("--pg-dsn", help="PostGIS DSN for terrain heights (optional)")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args(argv)

    s, w, n, e = a.bbox
    proj = LocalProjection((s + n) / 2, (w + e) / 2)
    data = json.loads(Path(a.osm_json).read_text()) if a.osm_json else overpass.fetch((s, w, n, e))
    fps = parse(data, proj)
    if a.limit:
        fps = fps[: a.limit]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    ground = ground_sampler(a.pg_dsn)
    prm = Params()
    index = []
    for fp in fps:
        gz = ground(fp, proj)
        b = build(fp, prm, gz)
        c = fp.polygon.centroid
        write_glb(b, str(out / f"{b.osm_id}.glb"))
        manifest.write(b, str(out / f"{b.osm_id}.json"), lonlat=proj.inv(c.x, c.y),
                       ground_z=gz, glb_name=f"{b.osm_id}.glb")
        index.append({"osm_id": b.osm_id, "pieces": len(b.pieces), "edges": len(b.edges),
                      "levels": b.heights.levels, "height_source": b.heights.source,
                      "origin_local_m": [round(c.x, 2), round(c.y, 2)]})
    (out / "area.json").write_text(json.dumps({
        "bbox_swne": a.bbox, "projection": {"type": "local_tangent", "lat0": proj.lat0, "lon0": proj.lon0},
        "buildings": index}, indent=1))
    print(f"{len(index)} buildings, {sum(i['pieces'] for i in index)} pieces -> {out}")


if __name__ == "__main__":
    main()
