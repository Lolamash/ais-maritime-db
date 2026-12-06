CREATE INDEX IF NOT EXISTS idx_ais_points_gist ON ais_points USING GIST (geom);
