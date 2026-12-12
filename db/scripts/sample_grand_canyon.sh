#!/usr/bin/env bash
# End-to-end run on the project sample area: a 4 x 4 km square centred on the
# Grand Canyon Visitor Center, South Rim (36.0590, -112.1090), UTM 12N.
# This grid is the reference grid the buildings and imagery pipelines align to.
# 2 x 2 Unreal tiles of 2017 x 2017 samples at 1 m (4032 m square).
#
# Uses Copernicus GLO-30 as a stand-in DEM because ASTER GDEM downloads need a
# NASA Earthdata login. Swap the DEM line for one of these once you have it:
#   EARTHDATA_TOKEN=... python3 ingest/ingest.py dem --bbox $BBOX --source aster
#   python3 ingest/ingest.py dem --bbox $BBOX --product ASTGTM_v3 --files ASTGTMV003_N36W113_dem.tif
set -euo pipefail
cd "$(dirname "$0")/.."
: "${PGDATABASE:=worldengine}"; export PGDATABASE
BBOX="-112.13122 36.04103 -112.08678 36.07697"
OUT="${1:-out/grand_canyon}"

psql -X -q -v ON_ERROR_STOP=1 -f sql/001_schema.sql -f sql/002_functions.sql

python3 ingest/ingest.py dem --bbox $BBOX --source copernicus --priority 50 \
    --notes "stand-in for ASTER GDEM v3"
python3 ingest/ingest.py imagery --bbox $BBOX --product S2_L2A_TCI --acquired 2024-10-03 \
    --files https://sentinel-cogs.s3.us-west-2.amazonaws.com/sentinel-s2-l2a-cogs/12/S/UE/2024/10/S2B_12SUE_20241003_0_L2A/TCI.tif

# Grid centred on the visitor centre: 2 x 2 tiles = 4032 m square, which
# covers the 4 km square above.
psql -X -q -v ON_ERROR_STOP=1 -c "
  SELECT we.create_grid_centered('grand_canyon', -112.1090, 36.0590, 2, 2)
  WHERE NOT EXISTS (SELECT 1 FROM we.terrain_grid WHERE name = 'grand_canyon');"

python3 export/export_tiles.py --grid grand_canyon --out "$OUT" --refit-z
