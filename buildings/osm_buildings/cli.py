"""python -m osm_buildings.cli --landscape db/out/grand_canyon --out out_dir [--osm-json file]
python -m osm_buildings.cli --bbox S W N E --out out_dir [--osm-json file]

Writes per building: <id>.glb (pieces as nodes) + <id>.json (manifest), and area.json.

With --landscape (the db/export output: landscape.json + heightmap tiles) buildings are placed
on the shared terrain grid: footprints are projected to the grid's UTM SRID, ground heights are
read from the same heightmaps the Unreal Landscape uses, and each manifest's `unreal_location_cm`
is landscape-local (origin at the grid's NW vertex, +X east, +Y south, Z = 0 at z_base_m), the
same frame as the imagery pipeline's trees.csv. Buildings whose centroid is off the grid are
skipped. --bbox is optional then (defaults to the grid square).

Without --landscape it falls back to a local tangent plane at the bbox centre, ground at z = 0.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import manifest, overpass
from .gltf import write_glb
from .parse import LocalProjection, parse
from .structure import Params, build
from .terrain import GridProjection, HeightmapGround, Landscape


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--bbox", nargs=4, type=float, metavar=("S", "W", "N", "E"),
                    help="area to fetch; required without --landscape")
    ap.add_argument("--landscape", help="db/export output dir (landscape.json + heightmap tiles)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--osm-json", help="use a saved Overpass response instead of fetching")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args(argv)
    if not a.bbox and not a.landscape:
        ap.error("give --bbox or --landscape")

    land = Landscape.load(a.landscape) if a.landscape else None
    if land:
        proj = GridProjection(land)
        bbox = tuple(a.bbox) if a.bbox else proj.bbox_swne(margin_m=50.0)
        ground = HeightmapGround(land)
        extent = land.extent_local()
    else:
        s, w, n, e = a.bbox
        bbox = tuple(a.bbox)
        proj = LocalProjection((s + n) / 2, (w + e) / 2)
        ground = None
        extent = None

    data = json.loads(Path(a.osm_json).read_text()) if a.osm_json else overpass.fetch(bbox)
    fps = parse(data, proj)
    if extent is not None:
        fps = [fp for fp in fps if extent.contains(fp.polygon.centroid)]
    if a.limit:
        fps = fps[: a.limit]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    prm = Params()
    index = []
    for fp in fps:
        gz = ground(fp.polygon) if ground else 0.0
        b = build(fp, prm, gz)
        c = fp.polygon.centroid
        loc = land.to_unreal_cm(c.x, c.y, gz) if land else [round(c.x * 100, 1), round(-c.y * 100, 1), 0.0]
        write_glb(b, str(out / f"{b.osm_id}.glb"))
        manifest.write(b, str(out / f"{b.osm_id}.json"), lonlat=proj.inv(c.x, c.y),
                       ground_z=gz, glb_name=f"{b.osm_id}.glb", unreal_location_cm=loc)
        index.append({"osm_id": b.osm_id, "pieces": len(b.pieces), "edges": len(b.edges),
                      "levels": b.heights.levels, "height_source": b.heights.source,
                      "origin_local_m": [round(c.x, 2), round(c.y, 2)], "unreal_location_cm": loc})
    if land:
        frame = {"type": "grid", "grid": land.grid, "srid": land.srid, "origin_x": land.origin_x,
                 "origin_y": land.origin_y, "z_base_m": land.z_base_m,
                 "local": "metres east/north of the grid NW vertex",
                 "unreal": "landscape-local cm, +X east, +Y south, Z = 0 at z_base_m"}
    else:
        frame = {"type": "local_tangent", "lat0": proj.lat0, "lon0": proj.lon0,
                 "local": "metres east/north of the bbox centre",
                 "unreal": "cm, +X east, +Y south, Z = 0 (no terrain)"}
    (out / "area.json").write_text(json.dumps({"bbox_swne": list(bbox), "projection": frame,
                                               "buildings": index}, indent=1))
    print(f"{len(index)} buildings, {sum(i['pieces'] for i in index)} pieces -> {out}")


if __name__ == "__main__":
    main()
