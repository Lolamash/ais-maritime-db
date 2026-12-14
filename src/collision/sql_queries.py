"""任务 C 的 PostGIS 时空 SQL 构造与 EXPLAIN (ANALYZE, BUFFERS) 解析。

提供 3 套逐级优化的近距会遇（CPA）SQL 策略，用于展示不同连接与剪枝算法在
执行耗时、缓冲页读写量与执行计划上的差异：
1. naive:          ais_points 朴素时间窗口 + ST_DWithin(geography) 自连接
2. bucket_bbox:    时间桶 + 空间网格哈希键（含 3x3 邻域防跨格漏检）+ 经纬度外接框初筛 + 球面精算
3. segment_coarse: 复用任务 A 的 LineStringM 轨迹段做时空 MBR (&&) 粗筛，再回表精算候选船对
"""

from __future__ import annotations

import json
import math
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from src.collision.models import CollisionConfig, ExplainMetrics

METERS_PER_LAT_DEG = 111_320.0


def _time_filter_clause(alias: str, config: CollisionConfig) -> tuple[str, dict[str, Any]]:
    clauses = ["(sog IS NULL OR sog < 102.0)"]
    params: dict[str, Any] = {}
    if config.min_sog > 0:
        clauses.append(f"{alias}.sog >= :min_sog")
        params["min_sog"] = float(config.min_sog)
    if config.start_time is not None:
        clauses.append(f"{alias}.base_datetime >= :start_time")
        params["start_time"] = config.start_time
    if config.end_time is not None:
        clauses.append(f"{alias}.base_datetime <= :end_time")
        params["end_time"] = config.end_time
    return " AND ".join(clauses), params


def build_naive_collision_sql(
    config: CollisionConfig,
    *,
    apply_row_cap: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Baseline：直接在 ais_points 上做时间窗口 + ST_DWithin(geography) 自连接。"""
    where_sql, params = _time_filter_clause("p", config)
    limit_sql = f"LIMIT {int(config.naive_row_cap)}" if apply_row_cap and config.naive_row_cap else ""
    params.update(
        {
            "time_window_sec": int(config.time_window_sec),
            "distance_m": float(config.distance_m),
            "max_pairs": int(config.max_pairs),
        }
    )
    sql = f"""
    WITH filtered AS (
        SELECT
            p.mmsi,
            p.vessel_name,
            p.vessel_type,
            p."length" AS vessel_length,
            p.base_datetime,
            p.lat,
            p.lon,
            p.sog,
            p.cog,
            p.geom
        FROM ais_points p
        WHERE {where_sql}
        ORDER BY p.base_datetime
        {limit_sql}
    ),
    raw_hits AS (
        SELECT
            p1.mmsi AS mmsi_1,
            COALESCE(p1.vessel_name, p1.mmsi::text) AS vessel_name_1,
            p1.vessel_type AS vessel_type_1,
            p1.vessel_length AS length_1,
            p2.mmsi AS mmsi_2,
            COALESCE(p2.vessel_name, p2.mmsi::text) AS vessel_name_2,
            p2.vessel_type AS vessel_type_2,
            p2.vessel_length AS length_2,
            ST_Distance(p1.geom::geography, p2.geom::geography) AS distance_m,
            p1.base_datetime AS cpa_time,
            p1.lat AS lat_1,
            p1.lon AS lon_1,
            p1.sog AS sog_1,
            p1.cog AS cog_1,
            p2.lat AS lat_2,
            p2.lon AS lon_2,
            p2.sog AS sog_2,
            p2.cog AS cog_2,
            ABS(EXTRACT(EPOCH FROM (p2.base_datetime - p1.base_datetime))) AS time_diff_sec
        FROM filtered p1
        JOIN filtered p2
          ON p1.mmsi < p2.mmsi
         AND p2.base_datetime >= p1.base_datetime - make_interval(secs => :time_window_sec)
         AND p2.base_datetime <= p1.base_datetime + make_interval(secs => :time_window_sec)
         AND ST_DWithin(p1.geom::geography, p2.geom::geography, :distance_m)
    ),
    nearest_time_hits AS (
        SELECT DISTINCT ON (mmsi_1, mmsi_2, cpa_time)
            *
        FROM raw_hits
        ORDER BY mmsi_1, mmsi_2, cpa_time, time_diff_sec ASC, distance_m ASC
    ),
    pair_counts AS (
        SELECT mmsi_1, mmsi_2, count(*) AS encounter_points
        FROM nearest_time_hits
        GROUP BY mmsi_1, mmsi_2
    ),
    closest_per_pair AS (
        SELECT DISTINCT ON (mmsi_1, mmsi_2)
            mmsi_1,
            vessel_name_1,
            vessel_type_1,
            length_1,
            mmsi_2,
            vessel_name_2,
            vessel_type_2,
            length_2,
            distance_m AS min_distance_m,
            cpa_time,
            lat_1, lon_1, sog_1, cog_1,
            lat_2, lon_2, sog_2, cog_2,
            (lat_1 + lat_2) / 2.0 AS mid_lat,
            (lon_1 + lon_2) / 2.0 AS mid_lon,
            time_diff_sec
        FROM nearest_time_hits
        ORDER BY mmsi_1, mmsi_2, distance_m ASC, time_diff_sec ASC
    )
    SELECT
        c.*,
        pc.encounter_points
    FROM closest_per_pair c
    JOIN pair_counts pc
      ON c.mmsi_1 = pc.mmsi_1 AND c.mmsi_2 = pc.mmsi_2
    ORDER BY c.min_distance_m ASC
    LIMIT :max_pairs
    """
    return sql, params


def build_bucket_bbox_collision_sql(config: CollisionConfig) -> tuple[str, dict[str, Any]]:
    """优化 V1：时空网格哈希等值连接（含时间 ±1 桶与空间 3x3 邻域，零边界漏检）+ 球面精算。

    设计要点：
    - 保留全部满足过滤条件的船位点，按 (time_bucket, gx, gy) 划分离散时空网格；
    - 通过时间邻域 dt ∈ {-1, 0, 1} 与空间 3×3 邻域偏移把范围连接转为整数等值连接，
      数学上保证 |t2 - t1| <= time_window_sec 且距离 <= distance_m 的船对零漏检；
    - 先用廉价经纬度外接框初筛（按 cos(lat) 精确换算经度跨度），再调用 ST_DWithin(geography) 精算，
      保证结果集与朴素全表自连接 100% 等价。
    """
    where_sql, params = _time_filter_clause("p", config)
    bucket_sec = max(int(config.time_window_sec), 10)
    # 纬度 1 度约 111.32 km；经度按最高航区纬度 75°（cos 75° ≈ 0.25）保守定网格宽，确保零跨格漏检
    lat_deg = max(float(config.distance_m) / METERS_PER_LAT_DEG, 1e-4)
    lon_deg_conservative = max(lat_deg / 0.25, 4e-4)
    cell_lat_deg = max(lat_deg * 1.1, 0.002)
    cell_lon_deg = max(lon_deg_conservative * 1.1, 0.005)

    params.update(
        {
            "time_window_sec": int(config.time_window_sec),
            "bucket_sec": bucket_sec,
            "cell_lat_deg": cell_lat_deg,
            "cell_lon_deg": cell_lon_deg,
            "lat_deg": lat_deg * 1.05,
            "distance_m": float(config.distance_m),
            "max_pairs": int(config.max_pairs),
        }
    )

    sql = f"""
    WITH gridded AS (
        SELECT
            p.mmsi,
            COALESCE(p.vessel_name, p.mmsi::text) AS vessel_name,
            p.vessel_type,
            p."length" AS vessel_length,
            p.base_datetime,
            floor(EXTRACT(EPOCH FROM p.base_datetime) / :bucket_sec)::bigint AS time_bucket,
            floor(p.lat / :cell_lat_deg)::integer AS gx,
            floor(p.lon / :cell_lon_deg)::integer AS gy,
            p.lat,
            p.lon,
            p.sog,
            p.cog,
            p.geom
        FROM ais_points p
        WHERE {where_sql}
    ),
    t_offsets(dt) AS (
        VALUES (-1), (0), (1)
    ),
    s_offsets(dx, dy) AS (
        VALUES (-1, -1), (-1, 0), (-1, 1),
               ( 0, -1), ( 0, 0), ( 0, 1),
               ( 1, -1), ( 1, 0), ( 1, 1)
    ),
    coarse_candidates AS (
        SELECT
            b1.mmsi AS mmsi_1,
            b1.vessel_name AS vessel_name_1,
            b1.vessel_type AS vessel_type_1,
            b1.vessel_length AS length_1,
            b2.mmsi AS mmsi_2,
            b2.vessel_name AS vessel_name_2,
            b2.vessel_type AS vessel_type_2,
            b2.vessel_length AS length_2,
            b1.base_datetime AS cpa_time,
            b1.lat AS lat_1,
            b1.lon AS lon_1,
            b1.sog AS sog_1,
            b1.cog AS cog_1,
            b1.geom AS geom_1,
            b2.lat AS lat_2,
            b2.lon AS lon_2,
            b2.sog AS sog_2,
            b2.cog AS cog_2,
            b2.geom AS geom_2,
            ABS(EXTRACT(EPOCH FROM (b2.base_datetime - b1.base_datetime))) AS time_diff_sec
        FROM gridded b1
        CROSS JOIN t_offsets t
        CROSS JOIN s_offsets s
        JOIN gridded b2
          ON b2.time_bucket = b1.time_bucket + t.dt
         AND b2.gx = b1.gx + s.dx
         AND b2.gy = b1.gy + s.dy
         AND b1.mmsi < b2.mmsi
        WHERE b2.base_datetime >= b1.base_datetime - make_interval(secs => :time_window_sec)
          AND b2.base_datetime <= b1.base_datetime + make_interval(secs => :time_window_sec)
          AND ABS(b1.lat - b2.lat) <= :lat_deg
          AND ABS(b1.lon - b2.lon) <= (:lat_deg / GREATEST(COS(RADIANS(b1.lat)), 0.2))
    ),
    exact_hits AS (
        SELECT
            mmsi_1, vessel_name_1, vessel_type_1, length_1,
            mmsi_2, vessel_name_2, vessel_type_2, length_2,
            ST_Distance(geom_1::geography, geom_2::geography) AS distance_m,
            cpa_time,
            lat_1, lon_1, sog_1, cog_1,
            lat_2, lon_2, sog_2, cog_2,
            time_diff_sec
        FROM coarse_candidates
        WHERE ST_DWithin(geom_1::geography, geom_2::geography, :distance_m)
    ),
    nearest_time_hits AS (
        SELECT DISTINCT ON (mmsi_1, mmsi_2, cpa_time)
            *
        FROM exact_hits
        ORDER BY mmsi_1, mmsi_2, cpa_time, time_diff_sec ASC, distance_m ASC
    ),
    pair_counts AS (
        SELECT mmsi_1, mmsi_2, count(*) AS encounter_points
        FROM nearest_time_hits
        GROUP BY mmsi_1, mmsi_2
    ),
    closest_per_pair AS (
        SELECT DISTINCT ON (mmsi_1, mmsi_2)
            mmsi_1,
            vessel_name_1,
            vessel_type_1,
            length_1,
            mmsi_2,
            vessel_name_2,
            vessel_type_2,
            length_2,
            distance_m AS min_distance_m,
            cpa_time,
            lat_1, lon_1, sog_1, cog_1,
            lat_2, lon_2, sog_2, cog_2,
            (lat_1 + lat_2) / 2.0 AS mid_lat,
            (lon_1 + lon_2) / 2.0 AS mid_lon,
            time_diff_sec
        FROM nearest_time_hits
        ORDER BY mmsi_1, mmsi_2, distance_m ASC, time_diff_sec ASC
    )
    SELECT
        c.*,
        pc.encounter_points
    FROM closest_per_pair c
    JOIN pair_counts pc
      ON c.mmsi_1 = pc.mmsi_1 AND c.mmsi_2 = pc.mmsi_2
    ORDER BY c.min_distance_m ASC
    LIMIT :max_pairs
    """
    return sql, params


def build_segment_coarse_collision_sql(
    config: CollisionConfig,
    *,
    segment_table: str = "ais_segments_adaptive",
) -> tuple[str, dict[str, Any]]:
    """优化 V2：先在轨迹段表上用 ST_Expand + && 做时空 MBR 粗筛，再回 ais_points 精算候选船对。

    设计要点：
    - ST_Expand 缓冲计入高纬度经度伸缩（按 cos 75° = 0.25）及 20m RDP 简化容差，确保零漏检；
    - 回表阶段对候选船对保留全部原始船位并做精确滑动时间窗 + ST_DWithin 校验，
      结果集与朴素全表自连接 100% 等价。
    """
    if segment_table not in ("ais_segments_adaptive", "ais_segments_fixed"):
        raise ValueError(f"Unsupported segment table: {segment_table}")

    where_sql, params = _time_filter_clause("p", config)
    # 计入 50m 安全余量（覆盖 20m RDP 简化误差）与高纬度经度缩放，保证外接框粗筛零漏检
    deg_buf = max(((float(config.distance_m) + 50.0) / METERS_PER_LAT_DEG) / 0.25, 0.005)
    lat_deg = max((float(config.distance_m) / METERS_PER_LAT_DEG) * 1.05, 1e-4)

    seg_clauses = ["TRUE"]
    if config.start_time is not None:
        seg_clauses.append("s.end_time >= :start_time")
    if config.end_time is not None:
        seg_clauses.append("s.start_time <= :end_time")
    seg_where = " AND ".join(seg_clauses)

    params.update(
        {
            "time_window_sec": int(config.time_window_sec),
            "deg_buf": deg_buf,
            "lat_deg": lat_deg,
            "distance_m": float(config.distance_m),
            "max_pairs": int(config.max_pairs),
        }
    )

    sql = f"""
    WITH active_segments AS NOT MATERIALIZED (
        SELECT
            s.mmsi,
            s.start_time,
            s.end_time,
            s.geom
        FROM {segment_table} s
        WHERE {seg_where}
    ),
    candidate_pairs AS (
        SELECT
            s1.mmsi AS mmsi_1,
            s2.mmsi AS mmsi_2,
            MIN(GREATEST(s1.start_time, s2.start_time)) - make_interval(secs => :time_window_sec) AS win_start,
            MAX(LEAST(s1.end_time, s2.end_time)) + make_interval(secs => :time_window_sec) AS win_end
        FROM active_segments s1
        JOIN active_segments s2
          ON s1.mmsi < s2.mmsi
         AND s1.start_time <= s2.end_time + make_interval(secs => :time_window_sec)
         AND s2.start_time <= s1.end_time + make_interval(secs => :time_window_sec)
         AND ST_Expand(s1.geom, :deg_buf) && s2.geom
        GROUP BY s1.mmsi, s2.mmsi
    ),
    candidate_vessels AS (
        SELECT mmsi_1 AS mmsi FROM candidate_pairs
        UNION
        SELECT mmsi_2 AS mmsi FROM candidate_pairs
    ),
    candidate_points AS (
        SELECT
            p.mmsi,
            COALESCE(p.vessel_name, p.mmsi::text) AS vessel_name,
            p.vessel_type,
            p."length" AS vessel_length,
            p.base_datetime,
            p.lat,
            p.lon,
            p.sog,
            p.cog,
            p.geom
        FROM ais_points p
        JOIN candidate_vessels cv ON cv.mmsi = p.mmsi
        WHERE {where_sql}
    ),
    exact_hits AS (
        SELECT
            cp.mmsi_1,
            p1.vessel_name AS vessel_name_1,
            p1.vessel_type AS vessel_type_1,
            p1.vessel_length AS length_1,
            cp.mmsi_2,
            p2.vessel_name AS vessel_name_2,
            p2.vessel_type AS vessel_type_2,
            p2.vessel_length AS length_2,
            ST_Distance(p1.geom::geography, p2.geom::geography) AS distance_m,
            p1.base_datetime AS cpa_time,
            p1.lat AS lat_1,
            p1.lon AS lon_1,
            p1.sog AS sog_1,
            p1.cog AS cog_1,
            p2.lat AS lat_2,
            p2.lon AS lon_2,
            p2.sog AS sog_2,
            p2.cog AS cog_2,
            ABS(EXTRACT(EPOCH FROM (p2.base_datetime - p1.base_datetime))) AS time_diff_sec
        FROM candidate_pairs cp
        JOIN candidate_points p1
          ON p1.mmsi = cp.mmsi_1
         AND p1.base_datetime BETWEEN cp.win_start AND cp.win_end
        JOIN candidate_points p2
          ON p2.mmsi = cp.mmsi_2
         AND p2.base_datetime >= p1.base_datetime - make_interval(secs => :time_window_sec)
         AND p2.base_datetime <= p1.base_datetime + make_interval(secs => :time_window_sec)
         AND ABS(p1.lat - p2.lat) <= :lat_deg
         AND ABS(p1.lon - p2.lon) <= (:lat_deg / GREATEST(COS(RADIANS(p1.lat)), 0.2))
        WHERE ST_DWithin(p1.geom::geography, p2.geom::geography, :distance_m)
    ),
    nearest_time_hits AS (
        SELECT DISTINCT ON (mmsi_1, mmsi_2, cpa_time)
            *
        FROM exact_hits
        ORDER BY mmsi_1, mmsi_2, cpa_time, time_diff_sec ASC, distance_m ASC
    ),
    pair_counts AS (
        SELECT mmsi_1, mmsi_2, count(*) AS encounter_points
        FROM nearest_time_hits
        GROUP BY mmsi_1, mmsi_2
    ),
    closest_per_pair AS (
        SELECT DISTINCT ON (mmsi_1, mmsi_2)
            mmsi_1,
            vessel_name_1,
            vessel_type_1,
            length_1,
            mmsi_2,
            vessel_name_2,
            vessel_type_2,
            length_2,
            distance_m AS min_distance_m,
            cpa_time,
            lat_1, lon_1, sog_1, cog_1,
            lat_2, lon_2, sog_2, cog_2,
            (lat_1 + lat_2) / 2.0 AS mid_lat,
            (lon_1 + lon_2) / 2.0 AS mid_lon,
            time_diff_sec
        FROM nearest_time_hits
        ORDER BY mmsi_1, mmsi_2, distance_m ASC, time_diff_sec ASC
    )
    SELECT
        c.*,
        pc.encounter_points
    FROM closest_per_pair c
    JOIN pair_counts pc
      ON c.mmsi_1 = pc.mmsi_1 AND c.mmsi_2 = pc.mmsi_2
    ORDER BY c.min_distance_m ASC
    LIMIT :max_pairs
    """
    return sql, params


def parse_explain_json(payload: Any) -> ExplainMetrics:
    """解析 PostgreSQL EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) 输出。"""
    if isinstance(payload, str):
        parsed = json.loads(payload)
    else:
        parsed = payload
    root = parsed[0] if isinstance(parsed, list) else parsed
    plan = root.get("Plan", {})

    shared_hit = int(plan.get("Shared Hit Blocks", 0))
    shared_read = int(plan.get("Shared Read Blocks", 0))
    temp_read = int(plan.get("Temp Read Blocks", 0))
    temp_written = int(plan.get("Temp Written Blocks", 0))

    # 汇总执行计划的关键算子路径（最多取前 5 个核心算子，便于页面直观展示）
    node_types: list[str] = []

    def _walk(node: dict[str, Any], depth: int = 0) -> None:
        node_type = node.get("Node Type")
        if node_type and len(node_types) < 6:
            relation = node.get("Relation Name")
            label = f"{node_type}({relation})" if relation else str(node_type)
            if label not in node_types:
                node_types.append(label)
        for child in node.get("Plans", []):
            _walk(child, depth + 1)

    _walk(plan)

    exec_ms = float(root.get("Execution Time", plan.get("Actual Total Time", 0.0)))
    plan_ms = float(root.get("Planning Time", 0.0))
    if math.isnan(exec_ms):
        exec_ms = 0.0

    return ExplainMetrics(
        execution_ms=round(exec_ms, 2),
        planning_ms=round(plan_ms, 2),
        shared_hit_blocks=shared_hit,
        shared_read_blocks=shared_read,
        temp_read_blocks=temp_read,
        temp_written_blocks=temp_written,
        plan_summary=" -> ".join(node_types) if node_types else "Unknown",
        raw_plan=root,
    )


def run_explain_analyze(
    conn: Connection,
    sql: str,
    params: dict[str, Any],
) -> ExplainMetrics:
    """对任意只读 SELECT 执行 EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)。"""
    explain_sql = f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}"
    row = conn.execute(text(explain_sql), params).scalar()
    return parse_explain_json(row)
