# Destructible OSM buildings (v1)

Turns OpenStreetMap building footprints into pre-split structural pieces that Unreal 5's Chaos
destruction can collapse floor by floor. Lines marked **ASSUMPTION** are guesses to tune.

```
pip install -r requirements.txt
# on the terrain grid (run db/scripts/sample_grand_canyon.sh first; it writes db/out/grand_canyon)
python -m osm_buildings.cli --landscape ../db/out/grand_canyon --out out/grand_canyon
# standalone, no terrain: local tangent plane, ground at z = 0
python -m osm_buildings.cli --bbox 36.04103 -112.13122 36.07697 -112.08678 --out out/
python -m pytest tests        # 10 tests, synthetic geometry, no network
```

Sample area (chosen by Justin): a 4 × 4 km square centred on the Grand Canyon Visitor
Center, South Rim. The centre is 36.0590, -112.1090 (**ASSUMPTION**: from memory, good to
about 100 m). The bbox (S W N E) is `36.04103 -112.13122 36.07697 -112.08678`. It covers
Market Plaza, Yavapai Lodge, Mather Campground, park housing and the rim. Most of the
historic village (El Tovar, Bright Angel Lodge) is just west of the box's edge. Expect
mostly 1 to 2 storey pitched-roof buildings with few height tags, so heights will mostly
come from the fallback rules.

## Pipeline

1. **Fetch** (`overpass.py`): Overpass query for `building` and `building:part` ways and
   multipolygon relations in the bbox, cached on disk.
2. **Parse** (`parse.py`): nodes are projected to east/north metres. With `--landscape`
   (`terrain.py`) that is the terrain grid's UTM SRID, measured from the grid's north-west
   vertex, so buildings share the Landscape's axes. Buildings whose centroid is off the grid
   are skipped. Without it, a local tangent plane at the bbox centre.
   Multipolygons are assembled with holes. Outlines more than half covered by
   `building:part`s are dropped, following the Simple 3D Buildings convention.
3. **Heights** (`heights.py`), in priority order: `height` / `building:height` (m, ft, or
   feet-inches) minus `roof:height`, then `building:levels` × 3.0 m, then a fallback by
   `building=*` type (house 2, apartments 4, shed 1, default 2). `min_height` and
   `building:min_level` lift overhangs and bridges. The tag that decided the height is
   recorded so fallback buildings can later be corrected from a DSM or from shadow lengths.
4. **Structure** (`structure.py`): each building becomes:
   - **wall panels**: every outline edge (courtyard rings too) is cut into panels at most 4 m
     wide and one storey tall, extruded 0.30 m inward. Ground-storey panels extend 1 m below
     grade so they hide terrain slope.
   - **floor slabs**: the footprint inset by the wall thickness and cut on a 6 m grid aligned to
     the building's long axis, 0.25 m thick, one set per storey.
   - **interior columns** on a 6 m grid when the footprint is at least 10 m wide, so big floor
     plates have mid-span support that can be shot out.
   - **roof**: a slab, plus gabled wedges in 6 m segments when `roof:shape` is pitched and the
     footprint is close to a rectangle. Hipped and pyramidal roofs are approximated as gables
     for now (**ASSUMPTION**).
   - every piece is a closed solid (tested), with volume and mass from a material density
     (`building:material`, else guessed by type).
5. **Connection graph**: pieces whose outlines touch within 5 cm are linked, with the kind of
   contact (`side` or `bearing`) and the contact area.
6. **Load path**: working from the top down, each piece passes its own weight plus what it
   carries to the pieces it rests on, split by contact area. A test checks that the full
   building weight reaches the anchored ground storey.
7. **Export**: `<id>.glb` (one node per piece, grouped `B_<id>/Level_NN/<piece>`) and
   `<id>.json` (pieces, anchors, mass, carried load, capacity, edges, Chaos settings).

Piece names are stable and readable, for example `L02_W_r0_e005_p1` (storey 2, wall, ring 0,
edge 5, panel 1) or `L03_R_G01a` (roof, gable segment 1, side a).

## Unreal 5 setup (Chaos) — untested, written without an engine install

`unreal/import_buildings.py` is editor Python and `unreal/Source/WEBuildings` is a C++
module. Expect small API fixes for your engine version.

**Geometry Collection per building.** `WEBuildingLibrary::BuildGeometryCollection` appends
every piece mesh with `FGeometryCollectionEngineConversion::AppendStaticMesh`, then clusters
them into a hierarchy:

| Level | Cluster | Damage threshold (concrete; scaled by material) |
|---|---|---|
| 0 | building | 500,000 |
| 1 | storey | 50,000 |
| 2 | piece (wall panel, slab chunk, column, roof chunk) | 5,000 |
| 3 | optional Voronoi chunks of each piece | 500 |

**Fracture patterns.** The pieces are the coarse, structural fracture, cut along lines where
real buildings fail (panel joints, slab bays, storeys). Level 3 is added in Fracture Mode:
select level 2 and apply Voronoi with roughly 6 sites per wall, 8 per slab and 3 per column.
The manifest carries these counts. Brick and wood can use Brick and Planar cuts instead.
Turn on an internal material for the fracture faces (rubble, rebar).

**Connection graph.** Chaos builds its own proximity graph on the asset. Because the pieces
are cut to touch exactly, contact-area proximity matches the exported `edges`. Those edges
are also used directly by the collapse component.

**Anchoring.** Ground-storey walls, columns and the ground slab are anchored with
`SetAnchoredByIndex`. Chaos already drops any island that loses every path to an anchor,
so cutting a building in two makes the loose half fall.

**Structural collapse.** Connectivity alone won't bring down a building standing on a few
remaining walls. `UWEBuildingCollapseComponent` adds the missing part. On every break
event, it re-runs the top-down load path over the intact pieces. Any piece whose carried
load exceeds its capacity (contact area × material strength, set deliberately low for
gameplay) gets `ApplyExternalStrain` past its threshold. That break re-triggers the solve,
so failures cascade: a storey buckles, then the storeys above drop onto it.

**Damage.** `EnableDamageFromCollision` is on, so falling storeys crush what is below them.
Weapons apply strain or fields as usual.

**Performance.** Expect about 85 pieces for a 3-storey L-shaped block and about 36 for a
small gabled house, before Voronoi. Use Nanite on the GC, `MaxSimulatedLevel` 2 until hit,
remove-on-sleep for rubble, and keep distant buildings as plain static meshes, swapping in
the GC within a set radius.

## Satellite imagery texturing (plan, not built yet)

Every vertex carries two UV sets:

- **UV0**: box mapping in metres. On walls, `u` runs along the facade and continues across
  panels, and `v` is height. Window and floor patterns therefore line up with the storeys.
- **UV1**: area-local east/north in metres. This is the same space the terrain imagery
  uses, so roofs can sample the orthophoto directly.

**Roofs:** the material samples the orthophoto (from the PostGIS cache, as a runtime virtual
texture or per-tile texture) at UV1. Nadir imagery sees roofs well. **ASSUMPTION:** roof
footprints are offset from the imagery by building lean in off-nadir scenes; a per-building
shift estimated by cross-correlating the roof outline with image edges fixes most of it.

**Facades:** satellites barely see walls. Facades are procedural instead: a material picked
by type and material tag, with window rows per storey from `level_height` and a tint taken
from the imagery. Candidate tint sources are the dominant colour of a ring sampled just
outside the footprint on the shadowed side, and the roof edge colour. Oblique or street-level
imagery can replace this later.

**Fracture faces** use the internal material (concrete or brick rubble).
**Height correction:** where the source is `fallback:*`, shadow length in the imagery times
tan(sun elevation) gives a height estimate.

## Ground height under buildings

ASTER and Copernicus DEMs are surface models, so towns show up as 5 to 15 m bumps where
buildings and trees are. The DEM value under a footprint is therefore roughly roof height.
`cli.py --landscape` takes the ground from a ring 3 to 15 m outside each footprint, using the
10th percentile (**ASSUMPTION**), read from the exported 16-bit heightmap tiles, so it is
exactly the height the Unreal Landscape renders there. The terrain itself also needs those bumps flattened inside
building footprints, blended to the surrounding ground, before the buildings are placed.
That is the raster-cache work's job; this pipeline only needs the corrected value back.

## Placement in Unreal

Each manifest has `unreal_location_cm`: the footprint centroid at ground level in
landscape-local centimetres, origin at the grid's north-west vertex, +X east, +Y south,
Z = 0 at `z_base_m`. That is the frame the Landscape uses when it sits at X = Y = 0 with the
Z location and scale from `landscape.json`, and the frame of the imagery pipeline's
`trees.csv`. The glTF axes come into Unreal as +X east, +Y south, +Z up (checked in 5.9), so
the importer only translates.

## Open questions

- The terrain is not yet flattened under footprints, so on the surface-model DEM a building
  can sit a few metres below the bump the DEM puts where its roof is.
- Tested on Unreal 5.9 (compile, import, Geometry Collection build). Collapse in play is not
  tested yet.
