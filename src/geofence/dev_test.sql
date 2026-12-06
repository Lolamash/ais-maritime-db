WITH zone AS (
  SELECT ST_GeomFromText(
    'POLYGON((-91.5 29.0, -90.5 29.0, -90.5 30.0, -91.5 30.0, -91.5 29.0))',
    4326
  ) AS geom
)
SELECT
  count(*) AS hits,
  count(DISTINCT p.mmsi) AS vessels
FROM ais_points p, zone z
WHERE p.geom && z.geom
  AND ST_Intersects(p.geom, z.geom);
