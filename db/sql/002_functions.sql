-- WorldEngine raster cache: functions
--
-- Main entry points
--   we.create_grid(name, bbox_4326, tile_quads, srid)  -> grid_id
--   we.fit_grid_z(grid_id)                             -> sets heightmap encoding range
--   we.dem_1m(grid_id, tx, ty, method)                 -> 1 m float32 DEM tile (cached)
--   we.imagery_1m(grid_id, tx, ty, method)             -> 1 m imagery tile (cached)
--   we.dem_heightmap_u16(grid_id, tx, ty, method)      -> 16-bit heightmap tile for Unreal
--   we.dem_bbox(bbox, srid, cell_m, method)            -> ad hoc resample of any box (not cached)
--   we.unreal_landscape_params(grid_id)                -> Landscape scale/location as JSON
--
-- Resampling methods are the GDAL warp kernels PostGIS exposes:
--   'NearestNeighbor', 'Bilinear', 'Cubic', 'CubicSpline', 'Lanczos'
-- See db/README.md for how they behave when upsampling 30 m ASTER data to 1 m.

-- UTM zone EPSG code for a lon/lat (WGS84). Ignores the Norway/Svalbard exceptions.
CREATE OR REPLACE FUNCTION we.utm_srid(lon double precision, lat double precision)
RETURNS integer LANGUAGE sql IMMUTABLE AS $$
    SELECT (CASE WHEN lat >= 0 THEN 32600 ELSE 32700 END)
           + LEAST(60, GREATEST(1, floor((lon + 180) / 6)::int + 1));
$$;

-- Lay out a grid of Unreal tiles covering bbox (any polygon in EPSG:4326).
-- The origin is snapped to whole metres so every tile's vertices sit on integer
-- coordinates of the projected CRS.
CREATE OR REPLACE FUNCTION we.create_grid(
    p_name       text,
    p_bbox       geometry,
    p_tile_quads integer DEFAULT 2016,
    p_srid       integer DEFAULT NULL,
    p_cell_m     double precision DEFAULT 1.0)
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE
    v_srid integer;
    v_env  geometry;
    v_ox   double precision;
    v_oy   double precision;
    v_tile double precision := p_tile_quads * p_cell_m;
    v_id   integer;
BEGIN
    IF ST_SRID(p_bbox) <> 4326 THEN
        RAISE EXCEPTION 'bbox must be EPSG:4326, got %', ST_SRID(p_bbox);
    END IF;
    v_srid := COALESCE(p_srid, we.utm_srid(ST_X(ST_Centroid(p_bbox)), ST_Y(ST_Centroid(p_bbox))));
    v_env  := ST_Envelope(ST_Transform(ST_Segmentize(ST_Envelope(p_bbox), 0.001), v_srid));
    v_ox   := floor(ST_XMin(v_env));
    v_oy   := ceil(ST_YMax(v_env));

    INSERT INTO we.terrain_grid (name, srid, origin_x, origin_y, tile_quads, cell_m, tiles_x, tiles_y)
    VALUES (p_name, v_srid, v_ox, v_oy, p_tile_quads, p_cell_m,
            GREATEST(1, ceil((ST_XMax(v_env) - v_ox) / v_tile)::int),
            GREATEST(1, ceil((v_oy - ST_YMin(v_env)) / v_tile)::int))
    RETURNING grid_id INTO v_id;
    RETURN v_id;
END $$;

-- Empty raster whose pixel centres are the height samples of tile (tx, ty).
-- Pixel centres fall on the vertices, so the raster's outer edge sits half a
-- cell outside the tile's quad area.
CREATE OR REPLACE FUNCTION we.tile_ref(p_grid_id integer, p_tx integer, p_ty integer)
RETURNS raster LANGUAGE sql STABLE AS $$
    SELECT ST_MakeEmptyRaster(
               g.tile_quads + 1, g.tile_quads + 1,
               g.origin_x + p_tx * g.tile_quads * g.cell_m - g.cell_m / 2,
               g.origin_y - p_ty * g.tile_quads * g.cell_m + g.cell_m / 2,
               g.cell_m, -g.cell_m, 0, 0, g.srid)
    FROM we.terrain_grid g WHERE g.grid_id = p_grid_id;
$$;

CREATE OR REPLACE FUNCTION we.tile_envelope(p_grid_id integer, p_tx integer, p_ty integer)
RETURNS geometry LANGUAGE sql STABLE AS $$
    SELECT ST_Envelope(we.tile_ref(p_grid_id, p_tx, p_ty));
$$;

-- Reference raster for an arbitrary box (any SRID) at cell_m in p_srid.
CREATE OR REPLACE FUNCTION we.bbox_ref(p_bbox geometry, p_srid integer, p_cell_m double precision DEFAULT 1.0)
RETURNS raster LANGUAGE sql IMMUTABLE AS $$
    WITH e AS (SELECT ST_Envelope(ST_Transform(ST_Segmentize(ST_Envelope(p_bbox),
                       CASE WHEN ST_SRID(p_bbox) = 4326 THEN 0.001 ELSE 100 END), p_srid)) AS g)
    SELECT ST_MakeEmptyRaster(
               ceil((ST_XMax(g) - floor(ST_XMin(g) / p_cell_m) * p_cell_m) / p_cell_m)::int,
               ceil((ceil(ST_YMax(g) / p_cell_m) * p_cell_m - ST_YMin(g)) / p_cell_m)::int,
               floor(ST_XMin(g) / p_cell_m) * p_cell_m,
               ceil(ST_YMax(g) / p_cell_m) * p_cell_m,
               p_cell_m, -p_cell_m, 0, 0, p_srid)
    FROM e;
$$;

-- Core: mosaic every native tile of one kind that touches ref (plus a margin so
-- the interpolation kernel has neighbours at the edges), warp it onto ref's
-- grid with the chosen kernel, and crop to exactly ref's extent.
--
-- Tiles are mosaicked per (product, srid) *before* warping, so there are no
-- seams at native tile boundaries. Where products overlap, the one with the
-- highest raster_source.priority wins.
--
-- DEM data is promoted to 32-bit float before warping. ASTER is Int16, and
-- warping in Int16 would round every interpolated sample to whole metres and
-- turn smooth slopes into 1 m terraces.
CREATE OR REPLACE FUNCTION we.resample_to_ref(
    p_kind     text,
    p_ref      raster,
    p_method   text DEFAULT 'Cubic',
    p_margin_m double precision DEFAULT 150)
RETURNS raster LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_table text;
    v_out   raster;
BEGIN
    v_table := CASE p_kind WHEN 'dem' THEN 'dem_tile' WHEN 'imagery' THEN 'imagery_tile'
               ELSE NULL END;
    IF v_table IS NULL THEN
        RAISE EXCEPTION 'kind must be dem or imagery, got %', p_kind;
    END IF;

    EXECUTE format($q$
        WITH env AS (
            SELECT ST_Transform(ST_Segmentize(ST_Expand(ST_Envelope($1), $3), 50), 4326) AS g4326
        ), per_product AS (
            SELECT s.product, ST_SRID(t.rast) AS srid, max(s.priority) AS pri,
                   ST_Union(t.rast) AS u
            FROM we.%I t
            JOIN we.raster_source s USING (source_id)
            CROSS JOIN env
            WHERE t.footprint && env.g4326
              AND ST_Intersects(t.footprint, env.g4326)
            GROUP BY s.product, ST_SRID(t.rast)
        ), clipped AS (
            SELECT p.pri,
                   ST_Clip(p.u, ST_Transform(env.g4326, p.srid), true) AS c
            FROM per_product p CROSS JOIN env
        ), typed AS (
            SELECT pri,
                   CASE WHEN $4 = 'dem' AND ST_BandPixelType(c, 1) <> '32BF'
                        THEN ST_MapAlgebra(c, 1, '32BF', '[rast]')
                        ELSE c END AS c
            FROM clipped WHERE c IS NOT NULL
        ), warped AS (
            SELECT pri, ST_Transform(c, $1, $2, 0.125) AS w FROM typed
        )
        SELECT ST_Clip(ST_Union(w, 'LAST' ORDER BY pri),
                       ST_Buffer(ST_Envelope($1), -0.45 * abs(ST_ScaleX($1)), 'join=mitre'),
                       true)
        FROM warped
    $q$, v_table)
    INTO v_out
    USING p_ref, p_method, p_margin_m, p_kind;

    IF v_out IS NULL THEN
        RETURN NULL;
    END IF;
    IF ST_Width(v_out) <> ST_Width(p_ref) OR ST_Height(v_out) <> ST_Height(p_ref) THEN
        RAISE WARNING 'resample_to_ref: got %x%, expected %x% (source data does not cover the whole tile?)',
            ST_Width(v_out), ST_Height(v_out), ST_Width(p_ref), ST_Height(p_ref);
    END IF;
    RETURN v_out;
END $$;

-- Ad hoc resample of an arbitrary box. Not cached.
CREATE OR REPLACE FUNCTION we.dem_bbox(
    p_bbox geometry, p_srid integer, p_cell_m double precision DEFAULT 1.0, p_method text DEFAULT 'Cubic')
RETURNS raster LANGUAGE sql STABLE AS $$
    SELECT we.resample_to_ref('dem', we.bbox_ref(p_bbox, p_srid, p_cell_m), p_method);
$$;

CREATE OR REPLACE FUNCTION we.imagery_bbox(
    p_bbox geometry, p_srid integer, p_cell_m double precision DEFAULT 1.0, p_method text DEFAULT 'Cubic')
RETURNS raster LANGUAGE sql STABLE AS $$
    SELECT we.resample_to_ref('imagery', we.bbox_ref(p_bbox, p_srid, p_cell_m), p_method);
$$;

-- Cached 1 m DEM for one Unreal tile (float32 metres).
CREATE OR REPLACE FUNCTION we.dem_1m(
    p_grid_id integer, p_tx integer, p_ty integer, p_method text DEFAULT 'Cubic')
RETURNS raster LANGUAGE plpgsql VOLATILE AS $$
DECLARE v raster;
BEGIN
    SELECT rast INTO v FROM we.dem_1m_cache
    WHERE grid_id = p_grid_id AND tx = p_tx AND ty = p_ty AND method = p_method;
    IF FOUND THEN RETURN v; END IF;

    v := we.resample_to_ref('dem', we.tile_ref(p_grid_id, p_tx, p_ty), p_method);
    IF v IS NOT NULL THEN
        INSERT INTO we.dem_1m_cache (grid_id, tx, ty, method, rast)
        VALUES (p_grid_id, p_tx, p_ty, p_method, v)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN v;
END $$;

-- Cached 1 m imagery for one Unreal tile (same pixel grid as the heightmap).
CREATE OR REPLACE FUNCTION we.imagery_1m(
    p_grid_id integer, p_tx integer, p_ty integer, p_method text DEFAULT 'Cubic')
RETURNS raster LANGUAGE plpgsql VOLATILE AS $$
DECLARE v raster;
BEGIN
    SELECT rast INTO v FROM we.imagery_1m_cache
    WHERE grid_id = p_grid_id AND tx = p_tx AND ty = p_ty AND method = p_method;
    IF FOUND THEN RETURN v; END IF;

    v := we.resample_to_ref('imagery', we.tile_ref(p_grid_id, p_tx, p_ty), p_method);
    IF v IS NOT NULL THEN
        INSERT INTO we.imagery_1m_cache (grid_id, tx, ty, method, rast)
        VALUES (p_grid_id, p_tx, p_ty, p_method, v)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN v;
END $$;

-- Drop cached 1 m tiles that overlap a footprint (EPSG:4326). The ingest script
-- calls this after loading new native data.
CREATE OR REPLACE FUNCTION we.invalidate_1m_cache(p_footprint geometry, p_kind text DEFAULT NULL)
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE n integer := 0; m integer;
BEGIN
    IF p_kind IS NULL OR p_kind = 'dem' THEN
        DELETE FROM we.dem_1m_cache c USING we.terrain_grid g
        WHERE c.grid_id = g.grid_id
          AND ST_Intersects(ST_Transform(we.tile_envelope(c.grid_id, c.tx, c.ty), 4326), p_footprint);
        GET DIAGNOSTICS m = ROW_COUNT; n := n + m;
    END IF;
    IF p_kind IS NULL OR p_kind = 'imagery' THEN
        DELETE FROM we.imagery_1m_cache c USING we.terrain_grid g
        WHERE c.grid_id = g.grid_id
          AND ST_Intersects(ST_Transform(we.tile_envelope(c.grid_id, c.tx, c.ty), 4326), p_footprint);
        GET DIAGNOSTICS m = ROW_COUNT; n := n + m;
    END IF;
    RETURN n;
END $$;

-- Choose the heightmap encoding range for a whole grid from the native DEM, so
-- every tile uses the same base and scale and the seams line up in Unreal.
-- Headroom covers kernel overshoot (Cubic/Lanczos can ring past the native
-- min/max by a few metres on steep terrain).
CREATE OR REPLACE FUNCTION we.fit_grid_z(p_grid_id integer, p_headroom_m double precision DEFAULT 10)
RETURNS TABLE (z_base_m double precision, z_span_m double precision)
LANGUAGE plpgsql AS $$
DECLARE
    v_min double precision;
    v_max double precision;
    g     we.terrain_grid;
BEGIN
    SELECT * INTO g FROM we.terrain_grid WHERE grid_id = p_grid_id;
    WITH area AS (
        SELECT ST_Transform(ST_Segmentize(ST_MakeEnvelope(
                   g.origin_x, g.origin_y - g.tiles_y * g.tile_quads * g.cell_m,
                   g.origin_x + g.tiles_x * g.tile_quads * g.cell_m, g.origin_y, g.srid), 50), 4326) AS a
    )
    SELECT min((s).min), max((s).max) INTO v_min, v_max
    FROM (SELECT ST_SummaryStats(ST_Clip(t.rast, ST_Transform(area.a, ST_SRID(t.rast)), true)) AS s
          FROM we.dem_tile t CROSS JOIN area
          WHERE t.footprint && area.a AND ST_Intersects(t.footprint, area.a)) q;

    IF v_min IS NULL THEN
        RAISE EXCEPTION 'no DEM data inside grid %', p_grid_id;
    END IF;

    UPDATE we.terrain_grid
       SET z_base_m = floor(v_min - p_headroom_m),
           z_span_m = ceil(v_max + p_headroom_m) - floor(v_min - p_headroom_m)
     WHERE grid_id = p_grid_id
    RETURNING terrain_grid.z_base_m, terrain_grid.z_span_m INTO z_base_m, z_span_m;
    RETURN NEXT;
END $$;

-- 16-bit heightmap for one tile: value = (elevation - z_base) / z_span * 65535.
CREATE OR REPLACE FUNCTION we.dem_heightmap_u16(
    p_grid_id integer, p_tx integer, p_ty integer, p_method text DEFAULT 'Cubic')
RETURNS raster LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    g   we.terrain_grid;
    dem raster;
BEGIN
    SELECT * INTO g FROM we.terrain_grid WHERE grid_id = p_grid_id;
    IF g.z_base_m IS NULL OR g.z_span_m IS NULL THEN
        RAISE EXCEPTION 'grid % has no z range; run we.fit_grid_z(%) first', p_grid_id, p_grid_id;
    END IF;
    dem := we.dem_1m(p_grid_id, p_tx, p_ty, p_method);
    IF dem IS NULL THEN RETURN NULL; END IF;
    RETURN ST_SetBandNoDataValue(
        ST_MapAlgebra(dem, 1, '16BUI',
            format('LEAST(65535, GREATEST(0, round(([rast] - %s) / %s * 65535)))',
                   g.z_base_m, g.z_span_m),
            0),
        NULL);
END $$;

-- Unreal Landscape settings that reproduce real elevations for this grid.
-- Unreal: world_z_cm = location_z + (value - 32768) * scale_z / 128, 1 uu = 1 cm.
-- We want world_z_cm = (elevation - z_base) * 100, i.e. z_base sits at Z = 0.
CREATE OR REPLACE FUNCTION we.unreal_landscape_params(p_grid_id integer)
RETURNS jsonb LANGUAGE sql STABLE AS $$
    SELECT jsonb_build_object(
        'grid', g.name,
        'srid', g.srid,
        'origin_x', g.origin_x,
        'origin_y', g.origin_y,
        'tile_quads', g.tile_quads,
        'tile_samples', g.tile_quads + 1,
        'tiles_x', g.tiles_x,
        'tiles_y', g.tiles_y,
        'z_base_m', g.z_base_m,
        'z_span_m', g.z_span_m,
        'landscape_scale', jsonb_build_object(
            'x', g.cell_m * 100,
            'y', g.cell_m * 100,
            'z', g.z_span_m * 100 * 128 / 65535),
        'landscape_location_z_cm', 32768 * (g.z_span_m * 100 / 65535),
        'tile_offset_cm', g.tile_quads * g.cell_m * 100,
        'height_step_cm', g.z_span_m * 100 / 65535)
    FROM we.terrain_grid g WHERE g.grid_id = p_grid_id;
$$;

-- Lay out tiles_x x tiles_y tiles centred on a lon/lat point, with the centre
-- snapped to a whole metre. Preferred over create_grid when a square area
-- around a landmark is wanted: a lon/lat box is slightly rotated in UTM, so
-- create_grid can need an extra row and column of tiles.
CREATE OR REPLACE FUNCTION we.create_grid_centered(
    p_name       text,
    p_lon        double precision,
    p_lat        double precision,
    p_tiles_x    integer DEFAULT 2,
    p_tiles_y    integer DEFAULT 2,
    p_tile_quads integer DEFAULT 2016,
    p_srid       integer DEFAULT NULL,
    p_cell_m     double precision DEFAULT 1.0)
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE
    v_srid integer := COALESCE(p_srid, we.utm_srid(p_lon, p_lat));
    v_c    geometry := ST_Transform(ST_SetSRID(ST_MakePoint(p_lon, p_lat), 4326), v_srid);
    v_tile double precision := p_tile_quads * p_cell_m;
    v_id   integer;
BEGIN
    INSERT INTO we.terrain_grid (name, srid, origin_x, origin_y, tile_quads, cell_m, tiles_x, tiles_y)
    VALUES (p_name, v_srid,
            round(ST_X(v_c)) - p_tiles_x * v_tile / 2,
            round(ST_Y(v_c)) + p_tiles_y * v_tile / 2,
            p_tile_quads, p_cell_m, p_tiles_x, p_tiles_y)
    RETURNING grid_id INTO v_id;
    RETURN v_id;
END $$;
