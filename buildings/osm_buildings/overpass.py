"""Fetch OSM buildings (outlines, building:part, multipolygons) from Overpass, with a file cache."""
from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

OVERPASS_URL = "https://overpass-api.de/api/interpreter"


def build_query(south: float, west: float, north: float, east: float, timeout: int = 90) -> str:
    bbox = f"{south},{west},{north},{east}"
    return (
        f"[out:json][timeout:{timeout}];"
        f"(way[building]({bbox});way[\"building:part\"]({bbox});"
        f"relation[building][type=multipolygon]({bbox});"
        f"relation[\"building:part\"][type=multipolygon]({bbox}););"
        "out body;>;out skel qt;"
    )


def fetch(bbox: tuple[float, float, float, float], cache_dir: str | Path = ".osm_cache",
          url: str = OVERPASS_URL, retries: int = 4) -> dict:
    """bbox = (south, west, north, east) in WGS84 degrees. Returns raw Overpass JSON."""
    q = build_query(*bbox)
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / (hashlib.sha1(q.encode()).hexdigest()[:16] + ".json")
    if path.exists():
        return json.loads(path.read_text())
    body = urllib.parse.urlencode({"data": q}).encode()
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": "worldengine-buildings/0.1"})
            with urllib.request.urlopen(req, timeout=180) as r:
                data = json.loads(r.read())
            path.write_text(json.dumps(data))
            return data
        except Exception as e:  # network / 429 / 504 from Overpass
            last = e
            time.sleep(5 * 2 ** attempt)
    raise RuntimeError(f"Overpass fetch failed after {retries} tries: {last}")
