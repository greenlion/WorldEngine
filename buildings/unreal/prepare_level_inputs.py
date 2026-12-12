"""Make the single-file inputs for build_level.py (run with the project venv, not in Unreal):

    python prepare_level_inputs.py <db export dir> <naip_rgbn.tif on the same grid> <out dir>

  heightmap_full.png  16-bit, the exported tiles stitched (same stored values)
  naip_4096.png       8-bit RGB NAIP on the same grid, resized to 4096 for a mip-mapped texture
"""
import json, sys
from pathlib import Path
import numpy as np, rasterio
from PIL import Image
exp, naip, out = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
L = json.loads((exp / "landscape.json").read_text())
q, n = L["tile_quads"], L["tile_samples"]
H = np.zeros((L["tiles_y"] * q + 1, L["tiles_x"] * q + 1), np.uint16)
for ty in range(L["tiles_y"]):
    for tx in range(L["tiles_x"]):
        H[ty*q:ty*q+n, tx*q:tx*q+n] = np.asarray(Image.open(exp / f"heightmap_x{tx}_y{ty}.png"))
Image.fromarray(H).save(out / "heightmap_full.png")
with rasterio.open(naip) as f:
    rgb = f.read([1, 2, 3])
img = Image.fromarray((np.clip(np.moveaxis(rgb, 0, -1), 0, 1) * 255).astype(np.uint8))
assert img.size == (H.shape[1], H.shape[0]), (img.size, H.shape)
img.resize((4096, 4096), Image.LANCZOS).save(out / "naip_4096.png")
print("ok", H.shape, H.min(), H.max())
