"""电子围栏查询（模块 B）。"""
from src.common.db import query_df

SQL_ZONE_HITS = """
WITH zone AS (
  SELECT ST_GeomFromText(:zone_wkt, 4326) AS geom
)
SELECT
  count(*) AS hits,
  count(DISTINCT p.mmsi) AS vessels
FROM ais_points p, zone z
WHERE p.geom && z.geom
  AND ST_Intersects(p.geom, z.geom)
"""

def query_zone_hits(zone_wkt: str):
    """统计落在围栏内的点位数与船舶数。"""
    return query_df(SQL_ZONE_HITS, {"zone_wkt": zone_wkt})

SQL_VIOLATIONS = """
WITH zone AS (
  SELECT ST_GeomFromText(:zone_wkt, 4326) AS geom
),
hits AS (
  SELECT p.mmsi, p.base_datetime
  FROM ais_points p, zone z
  WHERE p.geom && z.geom
    AND ST_Intersects(p.geom, z.geom)
)
SELECT
  mmsi,
  count(*) AS point_count,
  min(base_datetime) AS first_seen,
  max(base_datetime) AS last_seen,
  round(extract(epoch FROM (max(base_datetime) - min(base_datetime))) / 60.0, 2) AS dwell_minutes
FROM hits
GROUP BY mmsi
ORDER BY dwell_minutes DESC
"""


def query_violations(zone_wkt: str):
    """列出围栏内每条船的点数、首末时间与停留分钟数。"""
    return query_df(SQL_VIOLATIONS, {"zone_wkt": zone_wkt})

