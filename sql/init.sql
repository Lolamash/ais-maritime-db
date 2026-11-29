-- Shared PostGIS schema for Task A. Field names follow
-- docs/SCHEMA_AND_CONTRACT.md.
CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS ais_points (
    id                BIGSERIAL PRIMARY KEY,
    mmsi              BIGINT NOT NULL,
    base_datetime     TIMESTAMPTZ NOT NULL,
    lon               DOUBLE PRECISION NOT NULL CHECK (lon BETWEEN -180 AND 180),
    lat               DOUBLE PRECISION NOT NULL CHECK (lat BETWEEN -90 AND 90),
    sog               REAL,
    cog               REAL,
    heading           REAL,
    vessel_name       TEXT,
    imo               TEXT,
    call_sign         TEXT,
    vessel_type       INTEGER,
    status            INTEGER,
    "length"          REAL,
    width             REAL,
    draft             REAL,
    cargo             TEXT,
    transceiver_class TEXT,
    geom              GEOMETRY(Point, 4326) NOT NULL,
    geohash           TEXT,
    CONSTRAINT uq_ais_point_vessel_time UNIQUE (mmsi, base_datetime)
);

-- These two relational indexes are part of the shared data baseline.
-- Spatial experiment indexes are owned by Task B/Task D.
CREATE INDEX IF NOT EXISTS idx_ais_points_vessel_time
    ON ais_points (mmsi, base_datetime);
CREATE INDEX IF NOT EXISTS idx_ais_points_time
    ON ais_points (base_datetime);

CREATE TABLE IF NOT EXISTS ais_segments_fixed (
    seg_id      BIGSERIAL PRIMARY KEY,
    mmsi        BIGINT NOT NULL,
    start_time  TIMESTAMPTZ NOT NULL,
    end_time    TIMESTAMPTZ NOT NULL,
    point_count INTEGER NOT NULL CHECK (point_count >= 1),
    avg_sog     REAL,
    geom        GEOMETRY(LineStringM, 4326) NOT NULL,
    CONSTRAINT uq_segment_fixed_vessel_start UNIQUE (mmsi, start_time)
);

CREATE TABLE IF NOT EXISTS ais_segments_adaptive (
    seg_id      BIGSERIAL PRIMARY KEY,
    mmsi        BIGINT NOT NULL,
    start_time  TIMESTAMPTZ NOT NULL,
    end_time    TIMESTAMPTZ NOT NULL,
    point_count INTEGER NOT NULL CHECK (point_count >= 1),
    avg_sog     REAL,
    geom        GEOMETRY(LineStringM, 4326) NOT NULL,
    CONSTRAINT uq_segment_adaptive_vessel_start UNIQUE (mmsi, start_time)
);

CREATE INDEX IF NOT EXISTS idx_ais_segments_fixed_vessel_time
    ON ais_segments_fixed (mmsi, start_time);
CREATE INDEX IF NOT EXISTS idx_ais_segments_adaptive_vessel_time
    ON ais_segments_adaptive (mmsi, start_time);

CREATE TABLE IF NOT EXISTS geofence_zones (
    zone_id    SERIAL PRIMARY KEY,
    zone_name  TEXT NOT NULL,
    zone_type  TEXT,
    geom       GEOMETRY(Polygon, 4326) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE OR REPLACE VIEW data_overview_stats AS
SELECT
    (SELECT count(*) FROM ais_points) AS raw_point_count,
    (SELECT count(DISTINCT mmsi) FROM ais_points) AS vessel_count,
    (SELECT min(base_datetime) FROM ais_points) AS first_observed_at,
    (SELECT max(base_datetime) FROM ais_points) AS last_observed_at,
    (SELECT pg_total_relation_size('ais_points')) AS raw_relation_bytes,
    (SELECT pg_total_relation_size('ais_segments_fixed')) AS fixed_relation_bytes,
    (SELECT pg_total_relation_size('ais_segments_adaptive')) AS adaptive_relation_bytes;
