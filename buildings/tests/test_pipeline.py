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
