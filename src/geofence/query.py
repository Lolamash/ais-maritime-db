"""电子围栏业务查询（模块 B）。"""
from __future__ import annotations

from sqlalchemy import text

from src.common.db import get_engine, query_df

# 相邻两条围栏内点的时间间隔超过这个秒数，就认为船离开后又重新进入，
# 拆成两段独立停留分别计时，避免把离区时间算成停留。
DEFAULT_GAP_SECONDS = 1800  # 30 分钟

SQL_ZONE_HITS = """
WITH zone AS (
  SELECT ST_MakeValid(ST_GeomFromText(:zone_wkt, 4326)) AS geom
)
SELECT
  count(*) AS hits,
  count(DISTINCT p.mmsi) AS vessels
FROM ais_points p, zone z
WHERE p.geom && z.geom
  AND ST_Intersects(p.geom, z.geom)
"""

# 停留时长：先用 LAG 找每艘船相邻两点的间隔，超过阈值就开一个新航次，
# 对每个航次单独算 (末点 - 首点)，再按船把各航次时长求和。
SQL_VIOLATIONS = """
WITH zone AS (
  SELECT ST_MakeValid(ST_GeomFromText(:zone_wkt, 4326)) AS geom
),
hits AS (
  SELECT p.mmsi, p.base_datetime, p.vessel_name, p.vessel_type, p.sog,
         CASE
           WHEN extract(epoch FROM (
                  p.base_datetime - LAG(p.base_datetime) OVER (
                    PARTITION BY p.mmsi ORDER BY p.base_datetime
                  )
                )) > :gap_seconds
           THEN 1 ELSE 0
         END AS new_visit
  FROM ais_points p, zone z
  WHERE p.geom && z.geom
    AND ST_Intersects(p.geom, z.geom)
),
marked AS (
  SELECT *, sum(new_visit) OVER (
    PARTITION BY mmsi ORDER BY base_datetime ROWS UNBOUNDED PRECEDING
  ) AS visit_id
  FROM hits
),
visits AS (
  SELECT mmsi, visit_id,
         max(vessel_name) AS vessel_name,
         max(vessel_type) AS vessel_type,
         max(sog) AS sog,
         min(base_datetime) AS first_seen,
         max(base_datetime) AS last_seen,
         count(*) AS point_count,
         extract(epoch FROM (max(base_datetime) - min(base_datetime))) / 60.0
           AS minutes
  FROM marked
  GROUP BY mmsi, visit_id
)
SELECT
  mmsi,
  max(vessel_name) AS vessel_name,
  max(vessel_type) AS vessel_type,
  round(max(sog)::numeric, 1) AS max_sog,
  sum(point_count)::int AS point_count,
  count(*) AS visit_count,
  min(first_seen) AS first_seen,
  max(last_seen) AS last_seen,
  round(sum(minutes), 2) AS dwell_minutes
FROM visits
GROUP BY mmsi
ORDER BY dwell_minutes DESC
"""


def query_zone_hits(zone_wkt: str):
    """统计落在围栏内的点位数与船舶数。"""
    return query_df(SQL_ZONE_HITS, {"zone_wkt": zone_wkt})


def query_violations(zone_wkt: str, gap_seconds: int = DEFAULT_GAP_SECONDS):
    """列出围栏内每条船的点数、进出次数与累计停留分钟数。

    gap_seconds：相邻两点间隔超过它就算一次新的进入，默认 30 分钟。
    """
    return query_df(
        SQL_VIOLATIONS, {"zone_wkt": zone_wkt, "gap_seconds": gap_seconds}
    )


def query_vessel_tracks(mmsis, limit: int = 5000):
    """取这些船的完整轨迹点，供地图画红色航迹线。"""
    ids = [int(m) for m in mmsis]
    if not ids:
        import pandas as pd

        return pd.DataFrame(columns=["mmsi", "base_datetime", "lon", "lat"])
    # mmsi/limit 都是强制转过的整数，拼进 SQL 无注入风险，
    # 也避开 pandas 把 Python list 适配给 PG 数组的不确定性。
    id_list = ", ".join(str(i) for i in ids)
    return query_df(
        f"""
        SELECT mmsi, base_datetime, lon, lat
        FROM ais_points
        WHERE mmsi IN ({id_list})
        ORDER BY mmsi, base_datetime
        LIMIT {int(limit)}
        """
    )


# ---- 三数据源：两阶段查询效果对比（验收报告 3.4 节点名要求）----
# 点表用点几何；两个轨迹段表用 LineStringM。三者都先 && 粗筛、再 ST_Intersects 精算，
# 输出"粗筛候选数 vs 精算命中数"，用来量化两阶段过滤到底筛掉了多少。
def query_stage_comparison(zone_wkt: str):
    """并列展示 ais_points / fixed / adaptive 三张表的两阶段过滤效果。"""
    sql = """
    WITH zone AS (
      SELECT ST_MakeValid(ST_GeomFromText(:zone_wkt, 4326)) AS geom
    )
    SELECT 'ais_points（点）' AS 数据源,
           count(*)::int AS 总行数,
           count(*) FILTER (WHERE p.geom && z.geom)::int AS 粗筛候选,
           count(*) FILTER (
             WHERE p.geom && z.geom AND ST_Intersects(p.geom, z.geom)
           )::int AS 精算命中
    FROM ais_points p, zone z
    UNION ALL
    SELECT 'ais_segments_fixed（固定段）',
           count(*)::int,
           count(*) FILTER (WHERE s.geom && z.geom)::int,
           count(*) FILTER (
             WHERE s.geom && z.geom AND ST_Intersects(s.geom, z.geom)
           )::int
    FROM ais_segments_fixed s, zone z
    UNION ALL
    SELECT 'ais_segments_adaptive（自适应段）',
           count(*)::int,
           count(*) FILTER (WHERE s.geom && z.geom)::int,
           count(*) FILTER (
             WHERE s.geom && z.geom AND ST_Intersects(s.geom, z.geom)
           )::int
    FROM ais_segments_adaptive s, zone z
    """
    return query_df(sql, {"zone_wkt": zone_wkt})


# ---- 跨围栏穿行船：两个端点一头一尾跨过小围栏，点查会漏，用轨迹段补抓 ----
def query_crossing_segments(zone_wkt: str):
    """找轨迹线段本身穿过围栏、但起止端点可能都不在围栏内的船。

    这正是验收报告说的"只查 ais_points 会漏掉高速穿行船"——线段和围栏相交，
    但采样点恰好都落在围栏外，只有查 LineStringM 段表才能抓到。
    """
    sql = """
    WITH zone AS (
      SELECT ST_MakeValid(ST_GeomFromText(:zone_wkt, 4326)) AS geom
    )
    SELECT s.seg_id, s.mmsi, s.start_time, s.end_time,
           round(s.avg_sog::numeric, 1) AS avg_sog,
           ST_NPoints(s.geom) AS point_count
    FROM ais_segments_adaptive s, zone z
    WHERE s.geom && z.geom
      AND ST_Intersects(s.geom, z.geom)
      -- 起止端点在外还不够：段中间的落点也可能在圈内、点查询已抓到。
      -- 用 NOT EXISTS 排除"这段时间内已有任一落点在围栏内"的船，
      -- 只留真正纯点查询会漏的穿行船（验收报告 P1-2）。
      AND NOT ST_Intersects(ST_StartPoint(s.geom), z.geom)
      AND NOT ST_Intersects(ST_EndPoint(s.geom), z.geom)
      AND NOT EXISTS (
        SELECT 1 FROM ais_points p
        WHERE p.mmsi = s.mmsi
          AND p.base_datetime BETWEEN s.start_time AND s.end_time
          AND p.geom && z.geom
          AND ST_Intersects(p.geom, z.geom)
      )
    ORDER BY s.avg_sog DESC NULLS LAST
    LIMIT 100
    """
    return query_df(sql, {"zone_wkt": zone_wkt})


# ---- 常用禁航区持久化（geofence_zones 表，验收报告 3.3 节点名要求）----
def list_zones():
    """列出库里保存的禁航区。"""
    return query_df(
        """
        SELECT zone_id, zone_name, zone_type, created_at,
               ST_AsText(geom) AS zone_wkt
        FROM geofence_zones
        ORDER BY created_at DESC
        """
    )


def save_zone(zone_name: str, zone_wkt: str, zone_type: str = "禁航区") -> int:
    """把当前围栏存库，返回新记录的 zone_id。"""
    sql = text(
        """
        INSERT INTO geofence_zones (zone_name, zone_type, geom)
        SELECT :name, :type, g.geom
        FROM (
          SELECT (ST_Dump(ST_MakeValid(ST_GeomFromText(:wkt, 4326)))).geom AS geom
        ) g
        WHERE ST_GeometryType(g.geom) = 'ST_Polygon'
        ORDER BY ST_Area(g.geom) DESC
        LIMIT 1
        RETURNING zone_id
        """
    )
    with get_engine().begin() as conn:
        return int(conn.execute(
            sql, {"name": zone_name, "type": zone_type, "wkt": zone_wkt}
        ).scalar_one())


def delete_zone(zone_id: int) -> None:
    """按 id 删除一个已存禁航区。"""
    with get_engine().begin() as conn:
        conn.execute(text("DELETE FROM geofence_zones WHERE zone_id = :id"),
                     {"id": int(zone_id)})


def query_reference_points(limit: int = 400):
    """抽样一部分船位点，作为地图上"哪里船多"的参考底图。"""
    return query_df(
        f"""
        SELECT mmsi, lon, lat
        FROM ais_points
        TABLESAMPLE SYSTEM (5) REPEATABLE (42)
        LIMIT {int(limit)}
        """
    )
