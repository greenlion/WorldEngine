"""Unreal Editor Python (tested on UE 5.9): build a playable WorldEngine level in one go.

    import build_level
    build_level.run(landscape_json=".../db/out/grand_canyon/landscape.json",
                    heightmap=".../heightmap_full.png",     # stitched 16-bit heightmap, same values as the tiles
                    color=".../naip_4096.png",              # RGB image covering exactly the grid square
                    buildings_dir=".../buildings/out/grand_canyon",
                    level="/Game/Maps/GrandCanyon")

Creates a new (non World Partition) level with:
  * a Landscape at X = Y = 0, Z location and scale from landscape.json (2 x 63-quad sections per
    component), heights from `heightmap`
  * a terrain material that drapes `color` over the grid square by world position
  * every building from `buildings_dir` (import_buildings.run), already in landscape-local cm
  * sun, sky atmosphere, sky light, height fog
  * a PlayerStart above the grid centre and the WEGameMode (fly with WASD/QE, click to blast)
then saves the level. The C++ module WEBuildings must be compiled.
"""
import json
import os

import unreal

import import_buildings

TERRAIN_DIR = "/Game/WorldEngine/Terrain"


def _import_texture(path, dest, name):
    task = unreal.AssetImportTask()
    task.filename = path
    task.destination_path = dest
    task.destination_name = name
    task.automated = True
    task.replace_existing = True
    task.save = True
    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])
    tex = unreal.load_asset(f"{dest}/{name}")
    tex.set_editor_property("srgb", True)
    tex.set_editor_property("lod_group", unreal.TextureGroup.TEXTUREGROUP_WORLD)
    unreal.EditorAssetLibrary.save_loaded_asset(tex)
    return tex


def _terrain_material(tex, size_cm):
    """Base colour = tex sampled at (world X, world Y) / size, so the image covers the grid square."""
    mel = unreal.MaterialEditingLibrary
    path = f"{TERRAIN_DIR}/M_TerrainColor"
    if unreal.EditorAssetLibrary.does_asset_exist(path):
        unreal.EditorAssetLibrary.delete_asset(path)
    mat = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
        "M_TerrainColor", TERRAIN_DIR, unreal.Material, unreal.MaterialFactoryNew())
    wp = mel.create_material_expression(mat, unreal.MaterialExpressionWorldPosition, -900, 0)
    mask = mel.create_material_expression(mat, unreal.MaterialExpressionComponentMask, -700, 0)
    mask.set_editor_property("r", True)
    mask.set_editor_property("g", True)
    div = mel.create_material_expression(mat, unreal.MaterialExpressionDivide, -500, 0)
    div.set_editor_property("const_b", float(size_cm))
    sample = mel.create_material_expression(mat, unreal.MaterialExpressionTextureSample, -300, 0)
    sample.set_editor_property("texture", tex)
    rough = mel.create_material_expression(mat, unreal.MaterialExpressionConstant, -300, 250)
    rough.set_editor_property("r", 0.9)
    mel.connect_material_expressions(wp, "", mask, "")
    mel.connect_material_expressions(mask, "", div, "A")
    mel.connect_material_expressions(div, "", sample, "UVs")
    mel.connect_material_property(sample, "RGB", unreal.MaterialProperty.MP_BASE_COLOR)
    mel.connect_material_property(rough, "", unreal.MaterialProperty.MP_ROUGHNESS)
    mel.recompile_material(mat)
    unreal.EditorAssetLibrary.save_loaded_asset(mat)
    return mat


def _spawn(cls, loc=(0, 0, 0), rot=(0, 0, 0), label=None):
    sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    a = sub.spawn_actor_from_class(cls, unreal.Vector(*loc), unreal.Rotator(*rot))
    if label:
        a.set_actor_label(label)
    return a


def _lighting(center_xy_cm, top_z_cm):
    x, y = center_xy_cm
    sun = _spawn(unreal.DirectionalLight, (x, y, top_z_cm), (0, -40, -60), "Sun")   # roll, pitch, yaw
    sun.light_component.set_editor_property("atmosphere_sun_light", True)
    sun.light_component.set_editor_property("intensity", 10.0)
    sun.light_component.set_mobility(unreal.ComponentMobility.MOVABLE)
    _spawn(unreal.SkyAtmosphere, (x, y, 0), label="SkyAtmosphere")
    sky = _spawn(unreal.SkyLight, (x, y, top_z_cm), label="SkyLight")
    sky.light_component.set_editor_property("real_time_capture", True)
    sky.light_component.set_mobility(unreal.ComponentMobility.MOVABLE)
    _spawn(unreal.ExponentialHeightFog, (x, y, 0), label="HeightFog")


def run(landscape_json, heightmap, color, buildings_dir, level="/Game/Maps/GrandCanyon", building_limit=0,
        reimport_buildings=True):
    land = json.load(open(landscape_json))
    quads = land["tile_quads"] * land["tiles_x"]
    if land["tile_quads"] * land["tiles_y"] != quads:
        raise ValueError("square grids only")
    sections, section_quads = 2, 63
    components = quads // (sections * section_quads)
    if components * sections * section_quads != quads:
        raise ValueError(f"{quads} quads is not a multiple of {sections * section_quads}")
    sx, sz = land["landscape_scale"]["x"], land["landscape_scale"]["z"]
    size_cm = quads * sx
    z_loc = land["landscape_location_z_cm"]

    les = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    if unreal.EditorAssetLibrary.does_asset_exist(level):   # rebuild from scratch
        unreal.EditorAssetLibrary.delete_asset(level)
    if not les.new_level(level, False):
        raise RuntimeError(f"could not create {level}")

    tex = _import_texture(color, TERRAIN_DIR, "T_TerrainColor")
    mat = _terrain_material(tex, size_cm)

    lsub = unreal.get_editor_subsystem(unreal.LandscapeEditorSubsystem)
    ls = lsub.create_landscape(unreal.Vector(size_cm / 2, size_cm / 2, z_loc), unreal.Rotator(0, 0, 0),
                               unreal.Vector(sx, sx, sz), unreal.IntPoint(components, components),
                               sections, section_quads, mat)
    ls.set_actor_label("Terrain")
    res = lsub.get_landscape_resolution(ls)
    unreal.log(f"WE landscape {res.x}x{res.y} at {ls.get_actor_location()}")
    for layer in ("Layer", "Base", "Layer 1"):
        try:
            lsub.import_heightmap_from_file(ls, layer, heightmap)
            unreal.log(f"WE heightmap imported into edit layer {layer!r}")
            break
        except Exception as e:  # noqa: BLE001 - try the next default layer name
            last = e
    else:
        raise RuntimeError(f"heightmap import failed: {last}")

    _lighting((size_cm / 2, size_cm / 2), z_loc * 2)

    import_buildings.run(buildings_dir, limit=building_limit, reimport=reimport_buildings)

    # Start 40 m above the grid centre (the sample's centre is the visitor centre).
    centre_z = 0.0
    centre = os.path.join(buildings_dir, "area.json")
    if os.path.exists(centre):
        near = sorted(json.load(open(centre))["buildings"],
                      key=lambda b: (b["unreal_location_cm"][0] - size_cm / 2) ** 2 + (b["unreal_location_cm"][1] - size_cm / 2) ** 2)
        if near:
            centre_z = near[0]["unreal_location_cm"][2]
    _spawn(unreal.PlayerStart, (size_cm / 2, size_cm / 2, centre_z + 4000), (0, -15, 90), "PlayerStart")

    world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
    world.get_world_settings().set_editor_property("default_game_mode", unreal.WEGameMode)

    unreal.EditorLoadingAndSavingUtils.save_dirty_packages(True, True)   # level, GCs, materials
    les.save_current_level()
    unreal.log(f"WE level saved: {level}")
