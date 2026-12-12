"""Split an extruded building into structural pieces and build their connection graph.

Per building:
  level 0 (root)     the building
  level 1            one cluster per storey (+ one for the roof)
  level 2 (leaves)   wall panels, corner/interior columns, floor-slab chunks, roof chunks

Each leaf is a closed, convex-ish solid so Chaos can make simple convex collision for it.
Units: metres, Z up, building-local coordinates (origin at footprint centroid, z=0 at ground).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import shapely
from shapely import affinity
from shapely.geometry import MultiPolygon, Point, Polygon, box

from .heights import DENSITY, HeightInfo, material, resolve
from .parse import Footprint


@dataclass
class Params:
    wall_thickness: float = 0.30       # ASSUMPTION
    slab_thickness: float = 0.25       # ASSUMPTION
    max_panel_width: float = 4.0       # wall panels are cut no wider than this
    slab_cell: float = 6.0             # slab / roof chunk grid size
    column_spacing: float = 6.0        # interior column grid
    column_size: float = 0.40
    min_span_for_columns: float = 10.0  # footprints narrower than this rely on walls only
    foundation_depth: float = 1.0      # ground-floor walls/columns extend this far below ground
    contact_eps: float = 0.05


@dataclass
class Piece:
    name: str
    kind: str                 # wall | column | slab | roof
    level: int                # storey index (roof = n_levels)
    footprint: Polygon        # 2D outline in building-local metres (convex-ish)
    z0: float
    z1: float
    verts: np.ndarray         # (N,3) float32, building-local, Z up
    tris: np.ndarray          # (M,3) uint32
    material: str = "concrete"
    anchored: bool = False
    volume: float = 0.0
    mass: float = 0.0
    meta: dict = field(default_factory=dict)


@dataclass
class Building:
    osm_id: str
    tags: dict
    origin_xy: tuple[float, float]     # in the area's projection (east, north metres; see cli/terrain)
    heights: HeightInfo
    pieces: list[Piece]
    edges: list[dict]                  # {"a": i, "b": j, "kind": "side"|"bearing", "area": m2}
    carried_load: list[float]          # N, static gravity load each piece transmits downward


# ------------------------------------------------------------------ geometry helpers

def _triangulate(poly: Polygon) -> list[np.ndarray]:
    tris = shapely.constrained_delaunay_triangles(poly)
    return [np.asarray(t.exterior.coords)[:3, :2] for t in tris.geoms]


def extrude(poly: Polygon, z0: float, z1: float) -> tuple[np.ndarray, np.ndarray]:
    """Closed prism. Returns (verts, tris) with unshared vertices per triangle (flat shading)."""
    poly = shapely.geometry.polygon.orient(poly, 1.0)
    tri_list: list[np.ndarray] = []
    for t in _triangulate(poly):
        a, b, c = t
        if (b - a)[0] * (c - a)[1] - (b - a)[1] * (c - a)[0] < 0:
            b, c = c, b
        tri_list.append(np.array([[*a, z1], [*b, z1], [*c, z1]]))   # top, CCW from above
        tri_list.append(np.array([[*a, z0], [*c, z0], [*b, z0]]))   # bottom
    rings = [poly.exterior, *poly.interiors]
    for ring in rings:
        pts = np.asarray(ring.coords)[:, :2]
        for p, q in zip(pts[:-1], pts[1:]):
            if np.allclose(p, q):
                continue
            # exterior CCW, holes CW -> outward normal is to the right of p->q
            tri_list.append(np.array([[*p, z0], [*q, z0], [*q, z1]]))
            tri_list.append(np.array([[*p, z0], [*q, z1], [*p, z1]]))
    v = np.concatenate(tri_list).astype(np.float32)
    return v, np.arange(len(v), dtype=np.uint32).reshape(-1, 3)


def wedge(rect_len: float, half_w: float, rise: float, x0: float, x1: float, side: int,
          frame: tuple[float, float, float]) -> tuple[Polygon, np.ndarray, np.ndarray]:
    """One half of a gabled roof segment between x0..x1 in the roof frame (x along ridge).
    side=+1 for the y>0 half. frame=(cx, cy, angle) maps roof frame -> building-local."""
    ys = [0.0, side * half_w]
    # cross-section in (y,z): eave at |y|=half_w z=0, ridge at y=0 z=rise
    sec = [(0.0, 0.0), (side * half_w, 0.0), (0.0, rise)]
    tris = []
    for x in (x0, x1):
        a, b, c = [np.array([x, y, z]) for y, z in sec]
        tris.append([a, b, c] if (x == x1) == (side > 0) else [a, c, b])
    for (ya, za), (yb, zb) in zip(sec, sec[1:] + sec[:1]):
        p0, p1 = np.array([x0, ya, za]), np.array([x1, ya, za])
        q0, q1 = np.array([x0, yb, zb]), np.array([x1, yb, zb])
        quad = [p0, q0, q1, p1] if side > 0 else [p0, p1, q1, q0]
        tris += [[quad[0], quad[1], quad[2]], [quad[0], quad[2], quad[3]]]
    v = np.array(tris, dtype=np.float64).reshape(-1, 3)
    cx, cy, ang = frame
    ca, sa = math.cos(ang), math.sin(ang)
    x, y = v[:, 0].copy(), v[:, 1].copy()
    v[:, 0], v[:, 1] = cx + ca * x - sa * y, cy + sa * x + ca * y
    fp = Polygon([(x0, min(ys)), (x1, min(ys)), (x1, max(ys)), (x0, max(ys))])
    fp = affinity.translate(affinity.rotate(fp, ang, origin=(0, 0), use_radians=True), cx, cy)
    return fp, v.astype(np.float32), np.arange(len(v), dtype=np.uint32).reshape(-1, 3)


def _fix_winding(v: np.ndarray, tris: np.ndarray) -> None:
    """Make every triangle face away from the piece centroid (pieces are convex-ish)."""
    c = v.mean(axis=0)
    for t in tris:
        a, b, cc = v[t]
        n = np.cross(b - a, cc - a)
        if np.dot(n, (a + b + cc) / 3 - c) < 0:
            t[[1, 2]] = t[[2, 1]]


def mesh_volume(v: np.ndarray, tris: np.ndarray) -> float:
    a, b, c = v[tris[:, 0]], v[tris[:, 1]], v[tris[:, 2]]
    return float(abs(np.einsum("ij,ij->i", a, np.cross(b, c)).sum()) / 6.0)


def _principal_frame(poly: Polygon) -> tuple[float, float, float, float, float]:
    """Minimum rotated rectangle -> (cx, cy, angle of long axis, length, width)."""
    r = poly.minimum_rotated_rectangle
    pts = np.asarray(r.exterior.coords)[:4]
    e1, e2 = pts[1] - pts[0], pts[2] - pts[1]
    if np.linalg.norm(e2) > np.linalg.norm(e1):
        e1, e2 = e2, e1
    c = pts.mean(axis=0)
    return float(c[0]), float(c[1]), math.atan2(e1[1], e1[0]), float(np.linalg.norm(e1)), float(np.linalg.norm(e2))


def _grid_cells(poly: Polygon, cell: float, ang: float) -> list[Polygon]:
    """Cut poly by a grid aligned to its long axis."""
    rp = affinity.rotate(poly, -ang, origin=(0, 0), use_radians=True)
    minx, miny, maxx, maxy = rp.bounds
    nx = max(1, math.ceil((maxx - minx) / cell))
    ny = max(1, math.ceil((maxy - miny) / cell))
    sx, sy = (maxx - minx) / nx, (maxy - miny) / ny
    out = []
    for i in range(nx):
        for j in range(ny):
            g = rp.intersection(box(minx + i * sx, miny + j * sy, minx + (i + 1) * sx, miny + (j + 1) * sy))
            for p in (g.geoms if isinstance(g, MultiPolygon) else [g]):
                if isinstance(p, Polygon) and p.area > 0.25:
                    out.append(affinity.rotate(p, ang, origin=(0, 0), use_radians=True))
    return out


def _column_points(slab: Polygon, spacing: float, ang: float, inset: float) -> list[tuple[float, float]]:
    inner = slab.buffer(-inset)
    if inner.is_empty:
        return []
    rp = affinity.rotate(inner, -ang, origin=(0, 0), use_radians=True)
    minx, miny, maxx, maxy = rp.bounds
    pts = []
    for x in np.arange(minx + spacing, maxx, spacing):
        for y in np.arange(miny + spacing, maxy, spacing):
            if rp.contains(Point(x, y)):
                q = affinity.rotate(Point(x, y), ang, origin=(0, 0), use_radians=True)
                pts.append((q.x, q.y))
    return pts


# ------------------------------------------------------------------ decomposition

def build(fp: Footprint, prm: Params = Params(), ground_z: float = 0.0) -> Building:
    """ground_z: terrain height under the footprint (lowest DEM sample), in metres. Pieces are
    emitted relative to it; the Unreal importer places the building at origin + ground_z."""
    h = resolve(fp.tags)
    mat = material(fp.tags)
    c = fp.polygon.centroid
    poly = affinity.translate(fp.polygon, -c.x, -c.y)
    poly = shapely.geometry.polygon.orient(poly, 1.0)
    pieces: list[Piece] = []
    on_ground = h.base <= 0.01
    t, ts = prm.wall_thickness, prm.slab_thickness
    cx, cy, ang, length, width = _principal_frame(poly)

    def add(name, kind, level, footprint, z0, z1, v=None, tris=None, **meta):
        if v is None:
            v, tris = extrude(footprint, z0, z1)
        else:
            _fix_winding(v, tris)
        vol = mesh_volume(v, tris)
        pieces.append(Piece(name, kind, level, footprint, z0, z1, v, tris, mat,
                            volume=vol, mass=vol * DENSITY[mat], meta=meta))
        return pieces[-1]

    slab_poly = poly.buffer(-t, join_style="mitre")
    if slab_poly.is_empty or isinstance(slab_poly, MultiPolygon):
        slab_poly = poly.buffer(-min(t, 0.25 * width), join_style="mitre")
    slab_poly = max(getattr(slab_poly, "geoms", [slab_poly]), key=lambda g: g.area)
    slab_cells = _grid_cells(slab_poly, prm.slab_cell, ang)
    columns = (_column_points(slab_poly, prm.column_spacing, ang, 1.0)
               if width >= prm.min_span_for_columns else [])

    rings = [poly.exterior, *poly.interiors]
    for lvl in range(h.levels):
        z0 = h.base + lvl * h.level_height
        z1 = z0 + h.level_height
        zb = z0 - prm.foundation_depth if (lvl == 0 and on_ground) else z0
        # ---- wall panels: each ring edge cut into <= max_panel_width pieces, extruded inward
        for ri, ring in enumerate(rings):
            pts = np.asarray(ring.coords)[:, :2]
            for ei, (p, q) in enumerate(zip(pts[:-1], pts[1:])):
                L = float(np.linalg.norm(q - p))
                if L < 0.05:
                    continue
                d = (q - p) / L
                inward = np.array([-d[1], d[0]])     # interior is left of every ring edge
                n = max(1, math.ceil(L / prm.max_panel_width))
                for k in range(n):
                    a, b = p + d * (L * k / n), p + d * (L * (k + 1) / n)
                    quad = Polygon([a, b, b + inward * t, a + inward * t])
                    add(f"L{lvl:02d}_W_r{ri}_e{ei:03d}_p{k}", "wall", lvl, quad, zb, z1,
                        ring=ri, edge=ei, panel=k, facade_u0=float(L * k / n), edge_len=L,
                        outward=[float(-inward[0]), float(-inward[1])])
        # ---- interior columns
        s = prm.column_size / 2
        for ci, (x, y) in enumerate(columns):
            add(f"L{lvl:02d}_C{ci:03d}", "column", lvl, box(x - s, y - s, x + s, y + s),
                zb, z1 - ts)
        # ---- slab at the bottom of this storey (ground slab for storey 0)
        if lvl > 0 or on_ground:
            for si, cell in enumerate(slab_cells):
                add(f"L{lvl:02d}_S{si:03d}", "slab", lvl, cell, z0 - ts, z0)

    top = h.wall_top
    nl = h.levels
    rectangularity = poly.area / max(1e-6, length * width)
    pitched = h.roof_shape in ("gabled", "hipped", "pyramidal", "half-hipped", "gambrel", "saltbox") \
        and h.roof_height > 0.2 and rectangularity > 0.85
    # roof slab (always: it ties the walls together and carries the pitched roof)
    for si, cell in enumerate(slab_cells):
        add(f"L{nl:02d}_R_S{si:03d}", "roof", nl, cell, top - ts, top)
    if pitched:
        # ASSUMPTION: every pitched shape is approximated as a gable over the rotated bounding rect
        nseg = max(1, math.ceil(length / prm.slab_cell))
        for k in range(nseg):
            x0 = -length / 2 + length * k / nseg
            x1 = -length / 2 + length * (k + 1) / nseg
            for side in (+1, -1):
                fpw, v, tri = wedge(length, width / 2, h.roof_height, x0, x1, side, (cx, cy, ang))
                v[:, 2] += top
                add(f"L{nl:02d}_R_G{k:02d}{'a' if side > 0 else 'b'}", "roof", nl, fpw,
                    top, top + h.roof_height, v, tri, approx_shape=h.roof_shape)

    for p in pieces:
        p.anchored = on_ground and p.level == 0 and p.kind in ("wall", "column", "slab")
    edges = connection_graph(pieces, prm.contact_eps)
    load = carried_loads(pieces, edges)
    return Building(fp.osm_id, fp.tags, (c.x, c.y), h, pieces, edges, load)


# ------------------------------------------------------------------ connectivity + loads

def connection_graph(pieces: list[Piece], eps: float) -> list[dict]:
    fps = [p.footprint for p in pieces]
    tree = shapely.STRtree(fps)
    edges = []
    for i, p in enumerate(pieces):
        grown = p.footprint.buffer(eps)
        for j in tree.query(grown, predicate="intersects"):
            if j <= i:
                continue
            q = pieces[j]
            z_overlap = min(p.z1, q.z1) - max(p.z0, q.z0)
            inter = grown.intersection(q.footprint.buffer(eps))
            if z_overlap > eps:                 # side by side (e.g. two panels, wall-slab edge)
                area = inter.area / (2 * eps) * z_overlap
                kind = "side"
            elif z_overlap > -eps:              # stacked: one rests on the other
                area = p.footprint.intersection(q.footprint).area
                if area < 0.01:                 # slab edge resting in a wall ring: count the edge strip
                    area = inter.area / 2
                kind = "bearing"
            else:
                continue
            if area > 0.01:
                lower, upper = (i, int(j)) if p.z0 < q.z0 else (int(j), i)
                edges.append({"a": i, "b": int(j), "kind": kind, "area": round(float(area), 3),
                              "lower": lower, "upper": upper})
    return edges


def carried_loads(pieces: list[Piece], edges: list[dict], g: float = 9.81) -> list[float]:
    """Static load path: process pieces top-down; each passes its own weight plus what it
    carries to the pieces under it, split by contact area. Bearing contacts carry load;
    side contacts with something lower carry a share too (slabs hang on walls). This is the
    number the Unreal component compares to capacity for progressive collapse."""
    below: dict[int, list[tuple[int, float]]] = {i: [] for i in range(len(pieces))}
    for e in edges:
        lo, up = e["lower"], e["upper"]
        if pieces[lo].z0 < pieces[up].z0 - 1e-3 or e["kind"] == "bearing":
            w = e["area"] * (1.0 if e["kind"] == "bearing" else 0.5)
            below[up].append((lo, w))
    load = [p.mass * g for p in pieces]
    for i in sorted(range(len(pieces)), key=lambda k: -pieces[k].z0):
        sup = below[i]
        tot = sum(w for _, w in sup)
        if tot <= 0 or pieces[i].anchored:
            continue
        for j, w in sup:
            load[j] += load[i] * w / tot
    return [round(x, 1) for x in load]
