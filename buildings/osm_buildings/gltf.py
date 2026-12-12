"""Minimal binary glTF (.glb) writer: one node per structural piece, grouped per storey.

Axis conversion: building-local (x=east, y=north, z=up, metres) -> glTF (x, y=up, z=-north).
Unreal's glTF/Interchange importer converts glTF to Unreal's Z-up centimetres; checked in UE 5.9:
Unreal +X = east, +Y = south, +Z = up, the same axes as the Landscape, so no rotation is needed.

Attributes per piece:
  NORMAL      flat per-triangle normals
  TEXCOORD_0  box-mapped, metres (walls: u along facade, v = height) -> tiling facade/roof materials
  TEXCOORD_1  area-local XY in metres (east, north; with --landscape, from the grid NW vertex,
              so north is negative) -> orthophoto lookup for roofs/ground decals
"""
from __future__ import annotations

import json
import struct

import numpy as np

from .structure import Building

MATERIALS = ["M_Wall", "M_Column", "M_Slab", "M_Roof"]
KIND_MAT = {"wall": 0, "column": 1, "slab": 2, "roof": 3}


def _uv_box(v: np.ndarray, n: np.ndarray, facade_u0: float = 0.0) -> np.ndarray:
    uv = np.empty((len(v), 2), np.float32)
    up = np.abs(n[:, 2]) > 0.7
    uv[up] = v[up][:, :2]
    side = ~up
    t = np.stack([-n[side, 1], n[side, 0]], axis=1)
    t /= np.linalg.norm(t, axis=1, keepdims=True) + 1e-9
    uv[side, 0] = np.einsum("ij,ij->i", v[side][:, :2], t) + facade_u0
    uv[side, 1] = v[side][:, 2]
    return uv


def write_glb(b: Building, path: str) -> None:
    bin_chunks: list[bytes] = []
    accessors, views, meshes, nodes = [], [], [], []
    offset = 0

    def push(arr: np.ndarray, comp: int, typ: str, target: int | None, minmax: bool = False) -> int:
        nonlocal offset
        data = arr.tobytes()
        pad = (-len(data)) % 4
        views.append({"buffer": 0, "byteOffset": offset, "byteLength": len(data),
                      **({"target": target} if target else {})})
        bin_chunks.append(data + b"\0" * pad)
        offset += len(data) + pad
        acc = {"bufferView": len(views) - 1, "componentType": comp, "count": len(arr), "type": typ}
        if minmax:
            acc["min"] = arr.min(axis=0).tolist()
            acc["max"] = arr.max(axis=0).tolist()
        accessors.append(acc)
        return len(accessors) - 1

    ox, oy = b.origin_xy
    level_children: dict[int, list[int]] = {}
    for p in b.pieces:
        v = p.verts.astype(np.float64)
        tri = v[p.tris]
        fn = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        fn /= np.linalg.norm(fn, axis=1, keepdims=True) + 1e-12
        n = np.repeat(fn, 3, axis=0)
        vv = tri.reshape(-1, 3)
        uv0 = _uv_box(vv, n, p.meta.get("facade_u0", 0.0))
        uv1 = (vv[:, :2] + [ox, oy]).astype(np.float32)
        g_pos = np.stack([vv[:, 0], vv[:, 2], -vv[:, 1]], axis=1).astype(np.float32)
        g_nrm = np.stack([n[:, 0], n[:, 2], -n[:, 1]], axis=1).astype(np.float32)
        idx = np.arange(len(vv), dtype=np.uint32)
        prim = {"attributes": {"POSITION": push(g_pos, 5126, "VEC3", 34962, True),
                               "NORMAL": push(g_nrm, 5126, "VEC3", 34962),
                               "TEXCOORD_0": push(uv0, 5126, "VEC2", 34962),
                               "TEXCOORD_1": push(uv1, 5126, "VEC2", 34962)},
                "indices": push(idx, 5125, "SCALAR", 34963),
                "material": KIND_MAT[p.kind]}
        meshes.append({"name": p.name, "primitives": [prim]})
        nodes.append({"name": p.name, "mesh": len(meshes) - 1,
                      "extras": {"kind": p.kind, "level": p.level, "anchored": p.anchored,
                                 "mass_kg": round(p.mass, 1), "material": p.material}})
        level_children.setdefault(p.level, []).append(len(nodes) - 1)

    level_nodes = []
    for lvl, ch in sorted(level_children.items()):
        nodes.append({"name": f"Level_{lvl:02d}", "children": ch})
        level_nodes.append(len(nodes) - 1)
    nodes.append({"name": f"B_{b.osm_id}", "children": level_nodes})
    gltf = {
        "asset": {"version": "2.0", "generator": "worldengine osm_buildings 0.1"},
        "scene": 0, "scenes": [{"nodes": [len(nodes) - 1]}],
        "nodes": nodes, "meshes": meshes, "accessors": accessors, "bufferViews": views,
        "buffers": [{"byteLength": offset}],
        "materials": [{"name": m, "pbrMetallicRoughness": {"metallicFactor": 0.0, "roughnessFactor": 0.9}}
                      for m in MATERIALS],
    }
    js = json.dumps(gltf, separators=(",", ":")).encode()
    js += b" " * ((-len(js)) % 4)
    binb = b"".join(bin_chunks)
    with open(path, "wb") as f:
        f.write(struct.pack("<III", 0x46546C67, 2, 12 + 8 + len(js) + 8 + len(binb)))
        f.write(struct.pack("<II", len(js), 0x4E4F534A) + js)
        f.write(struct.pack("<II", len(binb), 0x004E4942) + binb)
