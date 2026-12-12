"""Building height / level / material rules from OSM tags.

All fallback numbers here are ASSUMPTIONS to tune; later they can be replaced by
heights measured from a DSM or from shadow lengths in the satellite imagery.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

LEVEL_HEIGHT_M = 3.0          # ASSUMPTION: storey height when only levels are tagged
ROOF_LEVEL_HEIGHT_M = 2.5

# ASSUMPTION: storeys by building=* type when nothing else is tagged
FALLBACK_LEVELS = {
    "house": 2, "detached": 2, "semidetached_house": 2, "terrace": 2, "residential": 2,
    "apartments": 4, "dormitory": 4, "hotel": 5, "office": 4, "commercial": 2, "retail": 1,
    "industrial": 1, "warehouse": 1, "garage": 1, "garages": 1, "shed": 1, "carport": 1,
    "hut": 1, "roof": 1, "church": 2, "school": 2, "university": 3, "hospital": 4,
}
DEFAULT_LEVELS = 2

# kg/m^3 for the solid volume of a piece (walls/slabs are modelled solid)
DENSITY = {"concrete": 2400.0, "brick": 1900.0, "stone": 2500.0, "wood": 600.0,
           "steel": 7850.0, "glass": 2500.0, "metal": 7850.0}


def parse_length(v: str | None) -> float | None:
    """'12', '12 m', '12.5m', "40'", "40 ft", "12'6\"" -> metres."""
    if not v:
        return None
    v = v.strip().lower().replace(",", ".")
    m = re.match(r"^(\d+(?:\.\d+)?)\s*'\s*(?:(\d+(?:\.\d+)?)\s*\")?$", v)
    if m:
        return float(m.group(1)) * 0.3048 + float(m.group(2) or 0) * 0.0254
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(m|meters?|metres?|ft|feet)?$", v)
    if not m:
        return None
    x = float(m.group(1))
    return x * 0.3048 if m.group(2) in ("ft", "feet") else x


def parse_int(v: str | None) -> int | None:
    try:
        return max(0, int(round(float(v)))) if v is not None else None
    except ValueError:
        return None


@dataclass
class HeightInfo:
    base: float          # metres above ground where the extrusion starts (min_height)
    wall_top: float      # metres above ground of the top of the walls (roof base)
    roof_height: float   # extra height of a pitched roof above wall_top
    levels: int          # storeys between base and wall_top
    level_height: float
    roof_shape: str
    source: str          # which tag drove the height ("height", "levels", "fallback:<type>")


def resolve(tags: dict) -> HeightInfo:
    btype = tags.get("building") or tags.get("building:part") or "yes"
    height = parse_length(tags.get("height") or tags.get("building:height"))
    min_height = parse_length(tags.get("min_height")) or 0.0
    levels = parse_int(tags.get("building:levels"))
    min_level = parse_int(tags.get("building:min_level")) or 0
    roof_levels = parse_int(tags.get("roof:levels")) or 0
    roof_shape = tags.get("roof:shape", "flat")
    roof_h = parse_length(tags.get("roof:height"))
    if roof_h is None:
        roof_h = 0.0 if roof_shape == "flat" else (roof_levels * ROOF_LEVEL_HEIGHT_M or 2.5)

    if min_height == 0.0 and min_level:
        min_height = min_level * LEVEL_HEIGHT_M

    if height is not None:
        source = "height"
        wall_top = max(min_height + 2.0, height - roof_h)
        n = (levels - min_level) if levels else max(1, round((wall_top - min_height) / LEVEL_HEIGHT_M))
    elif levels is not None and levels > 0:
        source = "levels"
        n = max(1, levels - min_level)
        wall_top = min_height + n * LEVEL_HEIGHT_M
    else:
        source = f"fallback:{btype}"
        n = FALLBACK_LEVELS.get(btype, DEFAULT_LEVELS)
        wall_top = min_height + n * LEVEL_HEIGHT_M
    n = max(1, n)
    return HeightInfo(min_height, wall_top, roof_h, n, (wall_top - min_height) / n, roof_shape, source)


def material(tags: dict) -> str:
    m = (tags.get("building:material") or "").lower()
    if m in DENSITY:
        return m
    btype = tags.get("building", "")
    if btype in ("shed", "hut", "garage", "carport", "cabin"):
        return "wood"       # ASSUMPTION
    if btype in ("house", "detached", "terrace", "semidetached_house", "residential"):
        return "brick"      # ASSUMPTION
    return "concrete"       # ASSUMPTION
