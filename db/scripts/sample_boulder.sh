#!/usr/bin/env bash
# End-to-end run on the sample area: downtown Boulder, Colorado plus the
# Flatirons foothills (a guess; no target area has been chosen yet).
# 2 x 2 Unreal tiles of 2017 x 2017 samples at 1 m, about 4 x 4 km.
#
# Uses Copernicus GLO-30 as a stand-in DEM because ASTER GDEM downloads need a
# NASA Earthdata login. Swap the DEM line for one of these once you have it:
#   EARTHDATA_TOKEN=... python3 ingest/ingest.py dem --bbox $BBOX --source aster
#   python3 ingest/ingest.py dem --bbox $BBOX --product ASTGTM_v3 --files ASTGTMV003_N40W106_dem.tif
set -euo pipefail
cd "$(dirname "$0")/.."
: "${PGDATABASE:=worldengine}"; export PGDATABASE
BBOX="-105.31 39.997 -105.263 40.033"
OUT="${1:-out/boulder_sample}"

psql -X -q -v ON_ERROR_STOP=1 -f sql/001_schema.sql -f sql/002_functions.sql

python3 ingest/ingest.py dem --bbox $BBOX --source copernicus --priority 50 \
    --notes "stand-in for ASTER GDEM v3"
python3 ingest/ingest.py imagery --bbox $BBOX --product S2_L2A_TCI --acquired 2024-08-28 \
    --files https://sentinel-cogs.s3.us-west-2.amazonaws.com/sentinel-s2-l2a-cogs/13/T/DE/2024/8/S2B_13TDE_20240828_0_L2A/TCI.tif

psql -X -q -v ON_ERROR_STOP=1 -c "
  SELECT we.create_grid('boulder_sample', ST_MakeEnvelope(${BBOX// /,}, 4326))
  WHERE NOT EXISTS (SELECT 1 FROM we.terrain_grid WHERE name = 'boulder_sample');"

python3 export/export_tiles.py --grid boulder_sample --out "$OUT" --refit-z
