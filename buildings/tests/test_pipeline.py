"""Synthetic-geometry tests (no network). Run: python -m pytest tests  (from buildings/)."""
import json
import struct

import numpy as np
import pytest
from shapely.geometry import Polygon

from osm_buildings.gltf import write_glb
from osm_buildings.heights import parse_length, resolve
from osm_buildings.parse import LocalProjection, parse
from osm_buildings.structure import Params, build, mesh_volume
from osm_buildings.parse import Footprint


def fp(coords, **tags):
    return Footprint("w1", Polygon(coords), {"building": "yes", **tags})


def test_lengths():
    assert parse_length("12") == 12
    assert parse_length("12.5 m") == 12.5
    assert parse_length("40'") == pytest.approx(12.192)
    assert parse_length("10 ft") == pytest.approx(3.048)
    assert parse_length("tall") is None


def test_height_rules():
    assert resolve({"building": "yes", "height": "12"}).levels == 4
    h = resolve({"building": "yes", "building:levels": "5"})
    assert (h.levels, h.wall_top, h.source) == (5, 15.0, "levels")
    h = resolve({"building": "house"})
    assert h.source == "fallback:house" and h.levels == 2
    h = resolve({"building": "yes", "height": "10", "roof:shape": "gabled", "roof:height": "3"})
    assert h.wall_top == 7 and h.roof_height == 3


def _closed(piece):
    """Every edge shared by exactly two triangles (after welding) and positive volume."""
    v = np.round(piece.verts.astype(np.float64), 4)
    keys = {tuple(x): i for i, x in enumerate(map(tuple, v))}
    idx = np.array([[keys[tuple(v[k])] for k in t] for t in piece.tris])
    edges = {}
    for t in idx:
        for a, b in ((t[0], t[1]), (t[1], t[2]), (t[2], t[0])):
            edges[(a, b)] = edges.get((a, b), 0) + 1
    return all(edges.get((b, a), 0) == c for (a, b), c in edges.items())


def test_box_building_pieces_closed_and_connected():
    b = build(fp([(0, 0), (20, 0), (20, 12), (0, 12)], **{"building:levels": "3"}))
    kinds = {k: sum(p.kind == k for p in b.pieces) for k in ("wall", "slab", "roof", "column")}
    # 64 m perimeter / 4 m panels = 16 panels per storey
    assert kinds["wall"] == 16 * 3
    assert kinds["column"] > 0 and kinds["slab"] > 0 and kinds["roof"] > 0
    assert all(_closed(p) for p in b.pieces)
    assert all(p.volume > 0 for p in b.pieces)
    # graph is connected
    adj = {i: set() for i in range(len(b.pieces))}
    for e in b.edges:
        adj[e["a"]].add(e["b"]); adj[e["b"]].add(e["a"])
    seen, stack = {0}, [0]
    while stack:
        for j in adj[stack.pop()] - seen:
            seen.add(j); stack.append(j)
    assert len(seen) == len(b.pieces)
    # anchors only on the ground storey; top storey loads reach the ground
    assert all(p.level == 0 for p in b.pieces if p.anchored)
    ground_load = sum(b.carried_load[i] for i, p in enumerate(b.pieces) if p.anchored)
    total = sum(p.mass for p in b.pieces) * 9.81
    assert ground_load == pytest.approx(total, rel=0.05)


def test_l_shape_and_courtyard():
    L = fp([(0, 0), (15, 0), (15, 5), (5, 5), (5, 15), (0, 15)])
    court = Footprint("w2", Polygon([(0, 0), (30, 0), (30, 30), (0, 30)],
                                    [[(10, 10), (10, 20), (20, 20), (20, 10)]]),
                      {"building": "apartments"})
    for f in (L, court):
        b = build(f)
        assert all(_closed(p) for p in b.pieces)
    assert any(p.name.startswith("L00_W_r1") for p in build(court).pieces)


def test_gabled_roof():
    b = build(fp([(0, 0), (12, 0), (12, 8), (0, 8)], height="9", **{"roof:shape": "gabled", "roof:height": "3"}))
    g = [p for p in b.pieces if "_R_G" in p.name]
    assert g and all(_closed(p) for p in g)
    assert sum(p.volume for p in g) == pytest.approx(12 * 8 * 3 / 2, rel=0.01)


def test_glb_roundtrip(tmp_path):
    b = build(fp([(0, 0), (10, 0), (10, 10), (0, 10)]))
    path = tmp_path / "b.glb"
    write_glb(b, str(path))
    data = path.read_bytes()
    magic, ver, length = struct.unpack("<III", data[:12])
    assert magic == 0x46546C67 and ver == 2 and length == len(data)
    jlen = struct.unpack("<I", data[12:16])[0]
    g = json.loads(data[20:20 + jlen])
    assert len([n for n in g["nodes"] if "mesh" in n]) == len(b.pieces)


def test_parse_overpass_json():
    data = {"elements": [
        {"type": "node", "id": i, "lat": 40.0 + dy * 1e-4, "lon": -105.0 + dx * 1e-4}
        for i, (dx, dy) in enumerate([(0, 0), (2, 0), (2, 2), (0, 2)], start=1)] + [
        {"type": "way", "id": 10, "nodes": [1, 2, 3, 4, 1], "tags": {"building": "yes"}}]}
    fps = parse(data, LocalProjection(40.0, -105.0))
    assert len(fps) == 1 and 300 < fps[0].polygon.area < 400   # ~17 m x 22 m


def test_cli_end_to_end(tmp_path):
    from osm_buildings import cli
    nodes = [(1, 0, 0), (2, 3, 0), (3, 3, 2), (4, 0, 2)]
    data = {"elements": [{"type": "node", "id": i, "lat": 40.0 + y * 1e-4, "lon": -105.0 + x * 1e-4}
                         for i, x, y in nodes] +
            [{"type": "way", "id": 7, "nodes": [1, 2, 3, 4, 1], "tags": {"building": "commercial", "height": "11"}}]}
    src = tmp_path / "osm.json"
    src.write_text(json.dumps(data))
    cli.main(["--bbox", "39.99", "-105.01", "40.01", "-104.99", "--out", str(tmp_path / "out"), "--osm-json", str(src)])
    m = json.loads((tmp_path / "out" / "w7.json").read_text())
    assert m["height"]["source"] == "height" and m["pieces"] and m["edges"]
    assert (tmp_path / "out" / "w7.glb").exists()


def _landscape(tmp_path, elev_fn, quads=200):
    """1x1-tile synthetic export on the grand_canyon grid origin (UTM 12N), 1 m cells."""
    from PIL import Image
    z_base, z_span = 1000.0, 200.0
    n = quads + 1
    rr, cc = np.mgrid[0:n, 0:n]
    elev = elev_fn(cc.astype(float), -rr.astype(float))           # (east, north) metres
    v = np.round((elev - z_base) / z_span * 65535).astype(np.uint16)
    d = tmp_path / "land"
    d.mkdir()
    Image.fromarray(v).save(d / "heightmap_x0_y0.png")
    (d / "landscape.json").write_text(json.dumps({
        "grid": "t", "srid": 32612, "tiles_x": 1, "tiles_y": 1, "origin_x": 398105, "origin_y": 3993077,
        "z_base_m": z_base, "z_span_m": z_span, "tile_quads": quads, "tile_samples": n,
        "landscape_scale": {"x": 100, "y": 100, "z": z_span * 100 / 512}}))
    return d


def _square_osm(proj, x0, y0, size, way_id=7):
    pts = [(x0, y0), (x0 + size, y0), (x0 + size, y0 + size), (x0, y0 + size)]
    nodes = [{"type": "node", "id": i + 1, "lon": proj.inv(x, y)[0], "lat": proj.inv(x, y)[1]}
             for i, (x, y) in enumerate(pts)]
    return {"elements": nodes + [{"type": "way", "id": way_id, "nodes": [1, 2, 3, 4, 1],
                                  "tags": {"building": "yes", "height": "6"}}]}


def test_grid_projection_roundtrip(tmp_path):
    from osm_buildings.terrain import GridProjection, Landscape
    land = Landscape.load(_landscape(tmp_path, lambda x, y: 1100 + 0 * x))
    p = GridProjection(land)
    lon, lat = p.inv(123.0, -45.0)
    x, y = p.fwd(lon, lat)
    assert abs(x - 123.0) < 1e-3 and abs(y + 45.0) < 1e-3
    # grid NW vertex is E 398105 N 3993077 on UTM 12N, near the Grand Canyon visitor centre
    lon0, lat0 = p.inv(0, 0)
    assert -112.14 < lon0 < -112.12 and 36.07 < lat0 < 36.08


def test_cli_landscape_places_building_on_terrain(tmp_path):
    from osm_buildings import cli
    from osm_buildings.terrain import GridProjection, Landscape
    # terrain rises 0.1 m per metre east; a 10 m bump (roof in the surface model) under the footprint
    def elev(x, y):
        bump = ((x >= 100) & (x <= 120) & (y <= -80) & (y >= -100)) * 10.0
        return 1050.0 + 0.1 * x + bump
    d = _landscape(tmp_path, elev)
    proj = GridProjection(Landscape.load(d))
    src = tmp_path / "osm.json"
    data = _square_osm(proj, 100.0, -100.0, 20.0)
    off = _square_osm(proj, 500.0, -100.0, 20.0, way_id=8)          # off the 200 m grid: skipped
    for e in off["elements"]:
        if e["type"] == "node":
            e["id"] += 100
        else:
            e["nodes"] = [n + 100 for n in e["nodes"]]
    data["elements"] += off["elements"]
    src.write_text(json.dumps(data))
    cli.main(["--landscape", str(d), "--out", str(tmp_path / "out"), "--osm-json", str(src)])
    area = json.loads((tmp_path / "out" / "area.json").read_text())
    assert [b["osm_id"] for b in area["buildings"]] == ["w7"]
    assert area["projection"]["type"] == "grid" and area["projection"]["srid"] == 32612
    m = json.loads((tmp_path / "out" / "w7.json").read_text())
    x, y, z = m["unreal_location_cm"]
    assert abs(x - 11000) < 5 and abs(y - 9000) < 5                  # centroid (110 E, 90 S) in cm
    # ground from the ring around the footprint (bump ignored): low percentile of 1050 + 0.1 * x
    assert 1057.0 < m["ground_z_m"] < 1061.0
    assert abs(z - (m["ground_z_m"] - 1000.0) * 100) < 0.2
