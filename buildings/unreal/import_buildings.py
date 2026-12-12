"""Unreal Editor Python (UE 5.3+, Python Editor Script Plugin + glTF/Interchange enabled).
UNTESTED: written without an Unreal install; check against your engine version.

Run from the editor's Python console:
    import importlib, import_buildings; import_buildings.run(r"C:/path/to/out_dir")

For each <id>.json manifest:
  1. imports <id>.glb into /Game/WorldEngine/Buildings/<id>/ (one static mesh per piece node)
  2. calls WEBuildingLibrary.build_geometry_collection (C++ in Source/WEBuildings) to append every
     piece into one Geometry Collection asset, clustered building -> storey -> piece
  3. spawns a GeometryCollectionActor at unreal_location_cm (landscape-local, see
     osm_buildings/terrain.py; put the Landscape at X = Y = 0) and adds a
     WEBuildingCollapseComponent pointing at the manifest
"""
import json
import os

import unreal

DEST = "/Game/WorldEngine/Buildings"


def import_glb(glb_path, dest):
    task = unreal.AssetImportTask()
    task.filename = glb_path
    task.destination_path = dest
    task.automated = True
    task.replace_existing = True
    task.save = True
    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])
    return [unreal.load_asset(p) for p in task.imported_object_paths]


def existing_assets(dest):
    lib = unreal.EditorAssetLibrary
    if not lib.does_directory_exist(dest):
        return []
    return [lib.load_asset(p) for p in lib.list_assets(dest, recursive=True, include_folder=False)]


def run(out_dir, limit=0, reimport=True):
    """reimport=False reuses piece meshes already imported under DEST/<id> (much faster)."""
    manifests = sorted(f for f in os.listdir(out_dir) if f.endswith(".json") and f != "area.json")
    if limit:
        manifests = manifests[:limit]
    subsys = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    for name in manifests:
        path = os.path.join(out_dir, name)
        m = json.load(open(path))
        dest = f"{DEST}/{m['osm_id']}"
        assets = [] if reimport else existing_assets(dest)
        if not any(isinstance(a, unreal.StaticMesh) for a in assets):
            assets = import_glb(os.path.join(out_dir, m["glb"]), dest)
        meshes = {a.get_name(): a for a in assets if isinstance(a, unreal.StaticMesh)}
        ordered = [meshes.get(p["name"]) or meshes.get("SM_" + p["name"]) for p in m["pieces"]]
        if any(x is None for x in ordered):
            unreal.log_warning(f"{m['osm_id']}: piece meshes missing after import, check importer naming")
            continue
        levels = [p["level"] for p in m["pieces"]]
        gc = unreal.WEBuildingLibrary.build_geometry_collection(
            ordered, levels, dest, f"GC_{m['osm_id']}", m["chaos"]["damage_threshold"])
        unreal.EditorAssetLibrary.save_loaded_asset(gc, only_if_is_dirty=False)   # the level references it
        # Landscape-local cm (+X east, +Y south, Z = 0 at the grid's z_base), the same frame as the
        # Landscape (placed at X = Y = 0) and trees.csv. Older manifests: origin_local_m + ground_z_m.
        if "unreal_location_cm" in m:
            loc = unreal.Vector(*m["unreal_location_cm"])
        else:
            x, y = m["origin_local_m"]
            loc = unreal.Vector(x * 100.0, -y * 100.0, m["ground_z_m"] * 100.0)
        actor = subsys.spawn_actor_from_class(unreal.GeometryCollectionActor, loc)
        actor.set_actor_label(f"B_{m['osm_id']}")
        comp = actor.get_component_by_class(unreal.GeometryCollectionComponent)
        comp.set_rest_collection(gc)
        collapse = unreal.WEBuildingLibrary.add_collapse_component(actor, path)
        unreal.log(f"{m['osm_id']}: {len(ordered)} pieces")
