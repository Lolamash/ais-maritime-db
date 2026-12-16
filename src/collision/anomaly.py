"""异常低速徘徊 / 绕圈滞留检测（支持 PostGIS 窗口函数 SQL 与本地样例降级）。"""

from __future__ import annotations

import numpy as np
import pandas as pd
from sqlalchemy import text

from src.collision.models import LoiteringConfig
from src.common.db import get_engine

EARTH_RADIUS_M = 6_371_008.8

ANOMALY_COLUMNS = [
    "mmsi",
    "vessel_name",
    "anomaly_type",
    "risk_score",
    "point_count",
    "duration_min",
    "mean_sog",
    "max_sog",
    "low_speed_ratio",
    "path_length_m",
    "net_displacement_m",
    "tortuosity",
    "cumulative_turn_deg",
    "stay_radius_m",
    "center_lat",
    "center_lon",
]


def classify_anomaly(
    *,
    mean_sog: float,
    tortuosity: float,
    cumulative_turn_deg: float,
    low_speed_ratio: float,
    config: LoiteringConfig,
) -> tuple[str | None, float]:
    """根据曲折度、累计航向转角和低速占比判定异常行为并打分（0~100）。"""
    is_circling = (
        cumulative_turn_deg >= config.min_cumulative_turn_deg
        and tortuosity >= config.min_tortuosity
    )
    is_tight_loop = (
        mean_sog <= config.max_sog
        and tortuosity >= max(config.min_tortuosity * 1.5, 3.0)
    )
    is_slow_loiter = (
        config.min_sog <= mean_sog <= config.max_sog
        and low_speed_ratio >= 0.5
        and (
            cumulative_turn_deg >= config.min_cumulative_turn_deg * 0.6
            or tortuosity >= config.min_tortuosity
        )
    )

    if not (is_circling or is_tight_loop or is_slow_loiter):
        return None, 0.0

    if is_circling and mean_sog <= config.max_sog:
        label = "低速绕圈徘徊"
    elif is_circling:
        label = "异常绕圈机动"
    elif is_tight_loop:
        label = "折返原地兜圈"
    else:
        label = "低速异常滞留"

    turn_score = min(cumulative_turn_deg / 720.0, 1.0) * 45.0
    tort_score = min(np.log1p(max(tortuosity - 1.0, 0.0)) / np.log1p(10.0), 1.0) * 35.0
    speed_score = min(max(low_speed_ratio, 0.0), 1.0) * 20.0
    return label, round(float(turn_score + tort_score + speed_score), 1)


def _filter_and_rank_anomalies(
    metrics_df: pd.DataFrame,
    config: LoiteringConfig,
) -> pd.DataFrame:
    if metrics_df.empty:
        return pd.DataFrame(columns=ANOMALY_COLUMNS)

    rows: list[dict[str, object]] = []
    for row in metrics_df.itertuples(index=False):
        mean_sog = float(row.mean_sog or 0.0)
        max_sog = float(row.max_sog or 0.0)
        path_m = float(row.path_length_m or 0.0)
        net_m = float(row.net_displacement_m or 0.0)
        duration_min = float(row.duration_min or 0.0)
        point_count = int(row.point_count or 0)
        low_ratio = float(row.low_speed_ratio or 0.0)
        cum_turn = float(row.cumulative_turn_deg or 0.0)
        stay_radius = float(row.stay_radius_m or 0.0)

        if point_count < config.min_points or duration_min < config.min_duration_min:
            continue
        if path_m < config.min_path_m:
            continue
        # 过滤完全静止的锚泊船（防止 GPS 静态漂移造成假阳性）
        if mean_sog < config.min_sog and max_sog < max(config.min_sog * 2.0, 0.8):
            continue

        tortuosity = path_m / max(net_m, 1.0)
        label, score = classify_anomaly(
            mean_sog=mean_sog,
            tortuosity=tortuosity,
            cumulative_turn_deg=cum_turn,
            low_speed_ratio=low_ratio,
            config=config,
        )
        if label is None:
            continue

        rows.append(
            {
                "mmsi": int(row.mmsi),
                "vessel_name": str(row.vessel_name or row.mmsi),
                "anomaly_type": label,
                "risk_score": score,
                "point_count": point_count,
                "duration_min": round(duration_min, 1),
                "mean_sog": round(mean_sog, 2),
                "max_sog": round(max_sog, 2),
                "low_speed_ratio": round(low_ratio, 2),
                "path_length_m": round(path_m, 1),
                "net_displacement_m": round(net_m, 1),
                "tortuosity": round(tortuosity, 2),
                "cumulative_turn_deg": round(cum_turn, 1),
                "stay_radius_m": round(stay_radius, 1),
                "center_lat": float(row.center_lat),
                "center_lon": float(row.center_lon),
            }
        )

    if not rows:
        return pd.DataFrame(columns=ANOMALY_COLUMNS)
    out = pd.DataFrame(rows).sort_values(
        ["risk_score", "cumulative_turn_deg", "tortuosity"],
        ascending=[False, False, False],
    )
    return out.head(config.max_vessels)[ANOMALY_COLUMNS].reset_index(drop=True)


def _to_utc_timestamp(dt: object) -> pd.Timestamp:
    ts = pd.Timestamp(dt)
    return ts.tz_convert("UTC") if ts.tzinfo is not None else ts.tz_localize("UTC")


def detect_loitering_postgis(config: LoiteringConfig) -> pd.DataFrame:
    """使用 PostGIS 窗口函数（LAG / ST_Distance / ST_Azimuth）计算单船运动学特征并识别异常徘徊。"""
    where_clauses: list[str] = []
    params: dict[str, object] = {
        "step_min_m": float(config.step_min_m),
        "min_sog": float(config.min_sog),
        "max_sog": float(config.max_sog),
        "min_points": int(config.min_points),
        "min_path_m": float(config.min_path_m),
    }
    if config.start_time is not None:
        where_clauses.append("base_datetime >= :start_time")
        params["start_time"] = config.start_time
    if config.end_time is not None:
        where_clauses.append("base_datetime <= :end_time")
        params["end_time"] = config.end_time
    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    sql = f"""
    WITH ordered AS (
        SELECT
            mmsi,
            COALESCE(vessel_name, mmsi::text) AS vessel_name,
            base_datetime,
            lat,
            lon,
            CASE WHEN sog IS NOT NULL AND sog < 102.0 THEN sog ELSE NULL END AS sog,
            geom,
            LAG(geom) OVER (PARTITION BY mmsi ORDER BY base_datetime) AS prev_geom,
            FIRST_VALUE(geom) OVER (PARTITION BY mmsi ORDER BY base_datetime) AS first_geom,
            FIRST_VALUE(geom) OVER (PARTITION BY mmsi ORDER BY base_datetime DESC) AS last_geom
        FROM ais_points
        {where_sql}
    ),
    steps AS (
        SELECT
            mmsi,
            vessel_name,
            base_datetime,
            lat,
            lon,
            sog,
            first_geom,
            last_geom,
            CASE
                WHEN prev_geom IS NULL THEN 0.0
                ELSE ST_Distance(prev_geom::geography, geom::geography)
            END AS step_m,
            CASE
                WHEN prev_geom IS NOT NULL AND NOT ST_Equals(prev_geom, geom)
                THEN degrees(ST_Azimuth(prev_geom, geom))
                ELSE NULL
            END AS bearing_deg
        FROM ordered
    ),
    moving_bearings AS (
        SELECT
            mmsi,
            base_datetime,
            bearing_deg,
            LAG(bearing_deg) OVER (PARTITION BY mmsi ORDER BY base_datetime) AS prev_bearing_deg
        FROM steps
        WHERE step_m >= :step_min_m
          AND bearing_deg IS NOT NULL
    ),
    turn_agg AS (
        SELECT
            mmsi,
            COALESCE(
                SUM(
                    LEAST(
                        ABS(bearing_deg - prev_bearing_deg),
                        360.0 - ABS(bearing_deg - prev_bearing_deg)
                    )
                ),
                0.0
            ) AS cumulative_turn_deg
        FROM moving_bearings
        WHERE prev_bearing_deg IS NOT NULL
        GROUP BY mmsi
    ),
    vessel_agg AS (
        SELECT
            mmsi,
            MAX(vessel_name) AS vessel_name,
            COUNT(*) AS point_count,
            EXTRACT(EPOCH FROM (MAX(base_datetime) - MIN(base_datetime))) / 60.0 AS duration_min,
            AVG(sog) AS mean_sog,
            MAX(sog) AS max_sog,
            AVG(
                CASE
                    WHEN sog BETWEEN :min_sog AND :max_sog THEN 1.0
                    WHEN sog IS NOT NULL THEN 0.0
                END
            ) AS low_speed_ratio,
            SUM(step_m) AS path_length_m,
            ST_Distance(
                (ARRAY_AGG(first_geom))[1]::geography,
                (ARRAY_AGG(last_geom))[1]::geography
            ) AS net_displacement_m,
            ST_Distance(
                ST_SetSRID(ST_MakePoint(MIN(lon), MIN(lat)), 4326)::geography,
                ST_SetSRID(ST_MakePoint(MAX(lon), MAX(lat)), 4326)::geography
            ) / 2.0 AS stay_radius_m,
            AVG(lat) AS center_lat,
            AVG(lon) AS center_lon
        FROM steps
        GROUP BY mmsi
        HAVING COUNT(*) >= :min_points
           AND SUM(step_m) >= :min_path_m
    )
    SELECT
        v.*,
        COALESCE(t.cumulative_turn_deg, 0.0) AS cumulative_turn_deg
    FROM vessel_agg v
    LEFT JOIN turn_agg t ON t.mmsi = v.mmsi
    """
    with get_engine().connect() as conn:
        metrics_df = pd.read_sql_query(text(sql), conn, params=params)
    return _filter_and_rank_anomalies(metrics_df, config)


def detect_loitering_local(
    frame: pd.DataFrame,
    config: LoiteringConfig,
) -> pd.DataFrame:
    """本地 Pandas/NumPy 实现（与 PostGIS 窗口函数 SQL 逻辑等价，用于离线预览和单元测试）。"""
    if frame.empty:
        return pd.DataFrame(columns=ANOMALY_COLUMNS)

    data = frame.copy()
    data["base_datetime"] = pd.to_datetime(data["base_datetime"], utc=True)
    if config.start_time is not None:
        data = data[data["base_datetime"] >= _to_utc_timestamp(config.start_time)]
    if config.end_time is not None:
        data = data[data["base_datetime"] <= _to_utc_timestamp(config.end_time)]
    if data.empty:
        return pd.DataFrame(columns=ANOMALY_COLUMNS)
    records: list[dict[str, object]] = []

    for mmsi, group in data.sort_values("base_datetime").groupby("mmsi", sort=False):
        if len(group) < config.min_points:
            continue
        lats = group["lat"].to_numpy(dtype=float)
        lons = group["lon"].to_numpy(dtype=float)
        lat_r = np.radians(lats)
        lon_r = np.radians(lons)
        dlat = np.diff(lat_r)
        dlon = np.diff(lon_r)

        a = np.sin(dlat / 2.0) ** 2 + np.cos(lat_r[:-1]) * np.cos(lat_r[1:]) * np.sin(dlon / 2.0) ** 2
        step_m = 2.0 * EARTH_RADIUS_M * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))
        path_m = float(step_m.sum())
        if path_m < config.min_path_m:
            continue

        a0 = (
            np.sin((lat_r[-1] - lat_r[0]) / 2.0) ** 2
            + np.cos(lat_r[0]) * np.cos(lat_r[-1]) * np.sin((lon_r[-1] - lon_r[0]) / 2.0) ** 2
        )
        net_m = float(2.0 * EARTH_RADIUS_M * np.arcsin(np.sqrt(np.clip(a0, 0.0, 1.0))))

        min_lat_r, max_lat_r = float(lat_r.min()), float(lat_r.max())
        min_lon_r, max_lon_r = float(lon_r.min()), float(lon_r.max())
        a_box = (
            np.sin((max_lat_r - min_lat_r) / 2.0) ** 2
            + np.cos(min_lat_r) * np.cos(max_lat_r) * np.sin((max_lon_r - min_lon_r) / 2.0) ** 2
        )
        stay_radius_m = float(EARTH_RADIUS_M * np.arcsin(np.sqrt(np.clip(a_box, 0.0, 1.0))))

        y = np.sin(dlon) * np.cos(lat_r[1:])
        x = np.cos(lat_r[:-1]) * np.sin(lat_r[1:]) - np.sin(lat_r[:-1]) * np.cos(lat_r[1:]) * np.cos(dlon)
        bearings = (np.degrees(np.arctan2(y, x)) + 360.0) % 360.0
        moving_brg = bearings[step_m >= config.step_min_m]
        cum_turn = 0.0
        if len(moving_brg) >= 2:
            diff = np.abs(np.diff(moving_brg))
            cum_turn = float(np.minimum(diff, 360.0 - diff).sum())

        sogs = group["sog"].dropna()
        sogs = sogs[sogs < 102.0]
        mean_sog = float(sogs.mean()) if not sogs.empty else 0.0
        max_sog = float(sogs.max()) if not sogs.empty else 0.0
        low_ratio = (
            float(((sogs >= config.min_sog) & (sogs <= config.max_sog)).mean())
            if not sogs.empty
            else 0.0
        )
        duration_min = float(
            (group["base_datetime"].iloc[-1] - group["base_datetime"].iloc[0]).total_seconds() / 60.0
        )
        names = group["vessel_name"].dropna()
        vessel_name = str(names.iloc[0]) if not names.empty else str(mmsi)

        records.append(
            {
                "mmsi": int(mmsi),
                "vessel_name": vessel_name,
                "point_count": len(group),
                "duration_min": duration_min,
                "mean_sog": mean_sog,
                "max_sog": max_sog,
                "low_speed_ratio": low_ratio,
                "path_length_m": path_m,
                "net_displacement_m": net_m,
                "stay_radius_m": stay_radius_m,
                "cumulative_turn_deg": cum_turn,
                "center_lat": float(lats.mean()),
                "center_lon": float(lons.mean()),
            }
        )

    return _filter_and_rank_anomalies(pd.DataFrame(records), config)


def load_vessel_track_postgis(
    mmsi: int,
    *,
    start_time: object | None = None,
    end_time: object | None = None,
) -> pd.DataFrame:
    """从 PostGIS 读取单艘异常船舶的轨迹（用于地图定位与航速/航向曲线）。"""
    clauses = ["mmsi = :mmsi"]
    params: dict[str, object] = {"mmsi": int(mmsi)}
    if start_time is not None:
        clauses.append("base_datetime >= :start_time")
        params["start_time"] = start_time
    if end_time is not None:
        clauses.append("base_datetime <= :end_time")
        params["end_time"] = end_time
    sql = f"""
    SELECT
        mmsi,
        COALESCE(vessel_name, mmsi::text) AS vessel_name,
        base_datetime,
        lat,
        lon,
        sog,
        cog
    FROM ais_points
    WHERE {' AND '.join(clauses)}
    ORDER BY base_datetime
    """
    with get_engine().connect() as conn:
        df = pd.read_sql_query(text(sql), conn, params=params)
    if not df.empty:
        df["base_datetime"] = pd.to_datetime(df["base_datetime"], utc=True)
    return df
