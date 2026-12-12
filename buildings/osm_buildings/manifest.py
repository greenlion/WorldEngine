"""Per-building JSON manifest read by the Unreal side (import script + destruction component)."""
from __future__ import annotations

import json

from .structure import Building

# Chaos per-cluster-level damage thresholds: [building, storey, piece, voronoi chunk].
# ASSUMPTION: starting values to tune in-engine. Scaled by material below.
BASE_DAMAGE_THRESHOLD = [500000.0, 50000.0, 5000.0, 500.0]
MATERIAL_STRENGTH = {"concrete": 1.0, "stone": 1.1, "brick": 0.7, "wood": 0.35,
                     "steel": 1.6, "metal": 1.2, "glass": 0.2}
# ASSUMPTION: a piece fails when carried load exceeds capacity = factor * contact area below.
# Units N/m^2, deliberately low (game, not engineering) so knocking out ~1/3 of a storey's
# walls brings the storeys above down.
CAPACITY_PER_M2 = {"concrete": 2.0e6, "stone": 1.5e6, "brick": 8.0e5, "wood": 3.0e5,
                   "steel": 5.0e6, "metal": 3.0e6, "glass": 1.0e5}


def to_dict(b: Building, lonlat: tuple[float, float], ground_z: float, glb_name: str,
            unreal_location_cm: list[float] | None = None) -> dict:
    """unreal_location_cm: where the importer puts the building's origin (footprint centroid at
    ground level), landscape-local cm, +X east, +Y south. See terrain.py."""
    mat = b.pieces[0].material if b.pieces else "concrete"
    s = MATERIAL_STRENGTH.get(mat, 1.0)
    pieces = []
    for i, p in enumerate(b.pieces):
        support = sum(e["area"] for e in b.edges if e["upper"] == i) or p.footprint.area
        pieces.append({
            "name": p.name, "kind": p.kind, "level": p.level, "anchored": p.anchored,
            "mass_kg": round(p.mass, 1), "volume_m3": round(p.volume, 3),
            "z": [round(p.z0, 3), round(p.z1, 3)],
            "carried_load_N": b.carried_load[i],
            "capacity_N": round(CAPACITY_PER_M2.get(mat, 1e6) * support, 1),
            **{k: v for k, v in p.meta.items() if k in ("ring", "edge", "panel", "outward", "approx_shape")},
        })
    h = b.heights
    return {
        "osm_id": b.osm_id, "glb": glb_name, "lonlat": lonlat,
        "origin_local_m": [round(b.origin_xy[0], 3), round(b.origin_xy[1], 3)],
        "ground_z_m": ground_z,
        "unreal_location_cm": unreal_location_cm if unreal_location_cm is not None else
            [round(b.origin_xy[0] * 100, 1), round(-b.origin_xy[1] * 100, 1), round(ground_z * 100, 1)],
        "tags": b.tags,
        "height": {"base": h.base, "wall_top": h.wall_top, "roof_height": h.roof_height,
                   "levels": h.levels, "level_height": round(h.level_height, 3),
                   "roof_shape": h.roof_shape, "source": h.source},
        "material": mat,
        "chaos": {
            "damage_threshold": [round(x * s, 1) for x in BASE_DAMAGE_THRESHOLD],
            "cluster_levels": ["building", "storey", "piece", "voronoi"],
            "voronoi_sites": {"wall": 6, "slab": 8, "roof": 6, "column": 3},
        },
        "pieces": pieces,
        "edges": [{k: e[k] for k in ("a", "b", "kind", "area")} for e in b.edges],
    }


def write(b: Building, path: str, **kw) -> None:
    with open(path, "w") as f:
        json.dump(to_dict(b, **kw), f, indent=1)
