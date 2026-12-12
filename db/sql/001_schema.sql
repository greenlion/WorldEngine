-- WorldEngine raster cache: schema
--
-- Native rasters (ASTER GDEM tiles, satellite imagery) are cached here in their
-- native resolution and CRS. 1 m terrain and imagery for Unreal tiles are
-- produced on demand by the functions in 002_functions.sql and memoised in the
-- *_1m_cache tables.
--
-- Requires: PostGIS 3.x with postgis_raster.

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS postgis_raster;

CREATE SCHEMA IF NOT EXISTS we;
CREATE SCHEMA IF NOT EXISTS we_stage;   -- scratch tables written by raster2pgsql

-- One row per ingested file (or per clipped extract of a remote file).
CREATE TABLE IF NOT EXISTS we.raster_source (
    source_id    serial PRIMARY KEY,
    kind         text NOT NULL CHECK (kind IN ('dem', 'imagery')),
    product      text NOT NULL,          -- e.g. 'ASTGTM_v3', 'S2_L2A_TCI', 'COP_GLO30'
    uri          text NOT NULL,          -- original file path or URL
    acquired     date,                   -- imagery acquisition date (NULL for DEM)
    native_res_m real,                   -- approximate ground resolution in metres
    srid         integer NOT NULL,
    priority     integer NOT NULL DEFAULT 100,  -- higher wins where products overlap
    footprint    geometry(Polygon, 4326),
    loaded_at    timestamptz NOT NULL DEFAULT now(),
    notes        text,
    UNIQUE (product, uri)
);

-- Native-resolution tiles. SRIDs may differ between products (ASTER is
-- EPSG:4326, Sentinel-2 is UTM), so the spatial index is on a 4326 footprint
-- column rather than on the raster itself.
CREATE TABLE IF NOT EXISTS we.dem_tile (
    rid        bigserial PRIMARY KEY,
    source_id  integer NOT NULL REFERENCES we.raster_source ON DELETE CASCADE,
    footprint  geometry(Polygon, 4326) NOT NULL,
    rast       raster NOT NULL
);
CREATE INDEX IF NOT EXISTS dem_tile_footprint_gix ON we.dem_tile USING gist (footprint);
CREATE INDEX IF NOT EXISTS dem_tile_source_ix ON we.dem_tile (source_id);

CREATE TABLE IF NOT EXISTS we.imagery_tile (
    rid        bigserial PRIMARY KEY,
    source_id  integer NOT NULL REFERENCES we.raster_source ON DELETE CASCADE,
    footprint  geometry(Polygon, 4326) NOT NULL,
    rast       raster NOT NULL
);
CREATE INDEX IF NOT EXISTS imagery_tile_footprint_gix ON we.imagery_tile USING gist (footprint);
CREATE INDEX IF NOT EXISTS imagery_tile_source_ix ON we.imagery_tile (source_id);

-- A terrain grid is the layout of Unreal Landscape tiles on a projected (metric)
-- CRS. Tile (tx, ty) covers tile_quads x tile_quads metres and has
-- tile_quads + 1 height samples per side, so neighbouring tiles share their
-- edge row/column, which is what Unreal expects for tiled landscape import.
-- tx grows east, ty grows south (Unreal +X / +Y when X is mapped to east).
CREATE TABLE IF NOT EXISTS we.terrain_grid (
    grid_id     serial PRIMARY KEY,
    name        text NOT NULL UNIQUE,
    srid        integer NOT NULL,           -- projected CRS, normally UTM
    origin_x    double precision NOT NULL,  -- vertex (0,0) of tile (0,0): north-west corner
    origin_y    double precision NOT NULL,
    tile_quads  integer NOT NULL DEFAULT 2016,  -- 2017x2017 samples: 63 quads/section, 2x2 sections, 16x16 components
    cell_m      double precision NOT NULL DEFAULT 1.0,
    tiles_x     integer NOT NULL DEFAULT 1,
    tiles_y     integer NOT NULL DEFAULT 1,
    -- Heightmap encoding, shared by every tile of the grid so seams match:
    --   elevation_m = z_base_m + value / 65535 * z_span_m
    z_base_m    double precision,
    z_span_m    double precision,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Memoised 1 m rasters. Elevation is stored as 32-bit float metres; the 16-bit
-- heightmap encoding is applied at export time so changing z_base/z_span does
-- not invalidate the cache.
CREATE TABLE IF NOT EXISTS we.dem_1m_cache (
    grid_id    integer NOT NULL REFERENCES we.terrain_grid ON DELETE CASCADE,
    tx         integer NOT NULL,
    ty         integer NOT NULL,
    method     text NOT NULL,
    rast       raster NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (grid_id, tx, ty, method)
);

CREATE TABLE IF NOT EXISTS we.imagery_1m_cache (
    grid_id    integer NOT NULL REFERENCES we.terrain_grid ON DELETE CASCADE,
    tx         integer NOT NULL,
    ty         integer NOT NULL,
    method     text NOT NULL,
    rast       raster NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (grid_id, tx, ty, method)
);
