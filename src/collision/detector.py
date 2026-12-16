"""近距碰撞预警（CPA）执行引擎：支持 PostGIS 三级策略与本地样例降级。"""

from __future__ import annotations

import math
import time
from dataclasses import replace

import numpy as np
import pandas as pd
from sqlalchemy import text

from src.collision.colregs import decode_vessel_type, evaluate_encounter_advice
from src.collision.models import (
    STRATEGY_LABELS,
    CollisionConfig,
    CollisionRunResult,
    CollisionStrategy,
)
from src.collision.sql_queries import (
    build_bucket_bbox_collision_sql,
    build_naive_collision_sql,
    build_segment_coarse_collision_sql,
    run_explain_analyze,
)
from src.common.db import get_engine

EARTH_RADIUS_M = 6_371_008.8

EMPTY_PAIR_COLUMNS = [
    "mmsi_1",
    "vessel_name_1",
    "vessel_type_1",
    "vessel_type_label_1",
    "length_1",
    "mmsi_2",
    "vessel_name_2",
    "vessel_type_2",
    "vessel_type_label_2",
    "length_2",
    "min_distance_m",
    "cpa_time",
    "lat_1",
    "lon_1",
    "sog_1",
    "cog_1",
    "lat_2",
    "lon_2",
    "sog_2",
    "cog_2",
    "mid_lat",
    "mid_lon",
    "time_diff_sec",
    "encounter_points",
    "risk_level",
    "encounter_type",
    "rule_ref",
    "give_way_vessel",
    "action_advice",
    "priority_tag",
]


def classify_risk_level(distance_m: float) -> str:
    """按最近会遇距离分级。"""
    if distance_m <= 200.0:
        return "极高风险"
    if distance_m <= 500.0:
        return "高风险"
    if distance_m <= 1000.0:
        return "中风险"
    return "关注"


def _decorate_pairs(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=EMPTY_PAIR_COLUMNS)
    out = df.copy()
    for opt_col in ("vessel_type_1", "vessel_type_2", "length_1", "length_2"):
        if opt_col not in out.columns:
            out[opt_col] = None

    out["mmsi_1"] = out["mmsi_1"].astype("int64")
    out["mmsi_2"] = out["mmsi_2"].astype("int64")
    out["min_distance_m"] = out["min_distance_m"].astype(float).round(1)
    out["time_diff_sec"] = out["time_diff_sec"].astype(float).round(1)
    out["encounter_points"] = out["encounter_points"].astype(int)
    out["cpa_time"] = pd.to_datetime(out["cpa_time"], utc=True)
    out["risk_level"] = out["min_distance_m"].map(classify_risk_level)
    out["vessel_type_label_1"] = out["vessel_type_1"].map(lambda v: decode_vessel_type(v)[0])
    out["vessel_type_label_2"] = out["vessel_type_2"].map(lambda v: decode_vessel_type(v)[0])

    advices = [
        evaluate_encounter_advice(
            vessel_name_1=str(r.vessel_name_1),
            vessel_name_2=str(r.vessel_name_2),
            lat_1=float(r.lat_1),
            lon_1=float(r.lon_1),
            sog_1=r.sog_1,
            cog_1=r.cog_1,
            lat_2=float(r.lat_2),
            lon_2=float(r.lon_2),
            sog_2=r.sog_2,
            cog_2=r.cog_2,
            vessel_type_1=r.vessel_type_1,
            vessel_type_2=r.vessel_type_2,
            length_1=r.length_1,
            length_2=r.length_2,
            encounter_points=int(r.encounter_points),
        )
        for r in out.itertuples(index=False)
    ]
    out["encounter_type"] = [a.encounter_type for a in advices]
    out["rule_ref"] = [a.rule_ref for a in advices]
    out["give_way_vessel"] = [a.give_way_vessel for a in advices]
    out["action_advice"] = [a.action_advice for a in advices]
    out["priority_tag"] = [a.priority_tag for a in advices]
    return out[EMPTY_PAIR_COLUMNS]


def resolve_available_segment_table() -> tuple[str | None, int]:
    """优先使用 ais_segments_adaptive，若为空则回退到 ais_segments_fixed。"""
    with get_engine().connect() as conn:
        for table in ("ais_segments_adaptive", "ais_segments_fixed"):
            cnt = int(conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() or 0)
            if cnt > 0:
                return table, cnt
    return None, 0


def detect_collisions_postgis(
    config: CollisionConfig,
    *,
    with_explain: bool = True,
) -> CollisionRunResult:
    """在 PostGIS 中执行指定策略的近距碰撞预警查询。"""
    note = ""
    if config.strategy == "naive":
        with get_engine().connect() as conn:
            total_pts = int(conn.execute(text("SELECT count(*) FROM ais_points")).scalar() or 0)
        apply_cap = config.naive_row_cap > 0 and total_pts > config.naive_row_cap
        if apply_cap:
            note = (
                f"当前表共有 {total_pts:,} 条船位，为防止朴素 O(N²) 自连接超时，"
                f"已截断前 {config.naive_row_cap:,} 条船位作为基准对照。"
            )
        sql, params = build_naive_collision_sql(config, apply_row_cap=apply_cap)
    elif config.strategy == "bucket_bbox":
        sql, params = build_bucket_bbox_collision_sql(config)
    elif config.strategy == "segment_coarse":
        seg_table, seg_count = resolve_available_segment_table()
        if seg_table is None:
            note = "轨迹段表暂未构建，已自动降级为时间桶 + 空间网格策略。"
            sql, params = build_bucket_bbox_collision_sql(config)
        else:
            if seg_table == "ais_segments_fixed":
                note = (
                    f"ais_segments_adaptive 暂为空，已自动使用 ais_segments_fixed（{seg_count:,} 段）做 MBR 粗筛。"
                )
            else:
                note = f"使用 ais_segments_adaptive（{seg_count:,} 段）做时空 MBR 粗筛。"
            sql, params = build_segment_coarse_collision_sql(config, segment_table=seg_table)
    else:
        raise ValueError(f"Unknown collision strategy: {config.strategy}")

    start_perf = time.perf_counter()
    with get_engine().connect() as conn:
        df = pd.read_sql_query(text(sql), conn, params=params)
        elapsed_ms = (time.perf_counter() - start_perf) * 1000.0
        explain = run_explain_analyze(conn, sql, params) if with_explain else None

    if explain is not None:
        elapsed_ms = explain.execution_ms

    return CollisionRunResult(
        strategy=config.strategy,
        pairs=_decorate_pairs(df),
        elapsed_ms=round(elapsed_ms, 2),
        source="postgis",
        explain=explain,
        note=note,
    )


def benchmark_collision_strategies(
    base_config: CollisionConfig,
    strategies: tuple[CollisionStrategy, ...] = ("naive", "bucket_bbox", "segment_coarse"),
) -> tuple[pd.DataFrame, dict[CollisionStrategy, CollisionRunResult]]:
    """在同一参数下依次运行多种 SQL 策略并汇总 EXPLAIN (ANALYZE, BUFFERS) 指标。"""
    results: dict[CollisionStrategy, CollisionRunResult] = {}
    rows: list[dict[str, object]] = []
    naive_ms: float | None = None

    for strategy in strategies:
        cfg = replace(base_config, strategy=strategy)
        res = detect_collisions_postgis(cfg, with_explain=True)
        results[strategy] = res
        if strategy == "naive":
            naive_ms = res.elapsed_ms
        explain = res.explain
        rows.append(
            {
                "strategy": strategy,
                "策略名称": STRATEGY_LABELS[strategy],
                "检出船对数": len(res.pairs),
                "执行耗时_ms": res.elapsed_ms,
                "规划耗时_ms": explain.planning_ms if explain else 0.0,
                "缓冲命中页": explain.shared_hit_blocks if explain else 0,
                "磁盘读取页": explain.shared_read_blocks if explain else 0,
                "总读写页数": explain.total_buffer_blocks if explain else 0,
                "执行计划关键算子": explain.plan_summary if explain else "-",
                "备注": res.note,
            }
        )

    summary = pd.DataFrame(rows)
    if naive_ms and naive_ms > 0:
        summary["相对朴素加速比"] = (naive_ms / summary["执行耗时_ms"].clip(lower=0.01)).round(2)
    else:
        summary["相对朴素加速比"] = 1.0
    return summary, results


def _haversine_m_vec(
    lat1: np.ndarray, lon1: np.ndarray, lat2: np.ndarray, lon2: np.ndarray
) -> np.ndarray:
    lat1_r = np.radians(lat1)
    lon1_r = np.radians(lon1)
    lat2_r = np.radians(lat2)
    lon2_r = np.radians(lon2)
    dlat = lat2_r - lat1_r
    dlon = lon2_r - lon1_r
    a = np.sin(dlat / 2.0) ** 2 + np.cos(lat1_r) * np.cos(lat2_r) * np.sin(dlon / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def _to_utc_timestamp(dt: object) -> pd.Timestamp:
    ts = pd.Timestamp(dt)
    return ts.tz_convert("UTC") if ts.tzinfo is not None else ts.tz_localize("UTC")


def detect_collisions_local(
    frame: pd.DataFrame,
    config: CollisionConfig,
) -> CollisionRunResult:
    """本地 Pandas/NumPy 降级实现（与时间桶 + 经纬度外接框算法等价，用于离线预览与单测）。"""
    t0 = time.perf_counter()
    if frame.empty:
        return CollisionRunResult(
            strategy=config.strategy,
            pairs=pd.DataFrame(columns=EMPTY_PAIR_COLUMNS),
            elapsed_ms=0.0,
            source="local_sample",
        )

    data = frame.copy()
    data["base_datetime"] = pd.to_datetime(data["base_datetime"], utc=True)
    if config.min_sog > 0:
        data = data[data["sog"].fillna(-1.0) >= config.min_sog]
    if config.start_time is not None:
        data = data[data["base_datetime"] >= _to_utc_timestamp(config.start_time)]
    if config.end_time is not None:
        data = data[data["base_datetime"] <= _to_utc_timestamp(config.end_time)]

    if data.empty:
        return CollisionRunResult(
            strategy=config.strategy,
            pairs=pd.DataFrame(columns=EMPTY_PAIR_COLUMNS),
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            source="local_sample",
        )

    bucket_sec = max(int(config.time_window_sec), 10)
    epoch_sec = (
        np.floor(
            (data["base_datetime"] - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds()
        )
        .astype("int64")
        .to_numpy()
    )
    data["time_bucket"] = epoch_sec // bucket_sec
    data = (
        data.sort_values("base_datetime")
        .drop_duplicates(subset=["mmsi", "time_bucket"], keep="first")
        .reset_index(drop=True)
    )

    lat_deg = (config.distance_m / 111_320.0) * 1.05
    best: dict[tuple[int, int], dict[str, object]] = {}
    counts: dict[tuple[int, int], int] = {}

    for _, group in data.groupby("time_bucket", sort=False):
        if len(group) < 2:
            continue
        g = group.sort_values("lat").reset_index(drop=True)
        lats = g["lat"].to_numpy(dtype=float)
        lons = g["lon"].to_numpy(dtype=float)
        mmsis = g["mmsi"].to_numpy(dtype=np.int64)
        names = g["vessel_name"].fillna(g["mmsi"].astype(str)).to_numpy()
        times = g["base_datetime"].to_numpy()
        sogs = g["sog"].to_numpy(dtype=float)
        cogs = g["cog"].to_numpy(dtype=float)
        vtypes = g["vessel_type"].to_numpy() if "vessel_type" in g.columns else np.full(len(g), None)
        lengths = g["length"].to_numpy() if "length" in g.columns else np.full(len(g), None)

        n = len(g)
        for i in range(n - 1):
            # 已按 lat 排序，超出纬度窗后直接提前终止
            j_end = i + 1
            while j_end < n and (lats[j_end] - lats[i]) <= lat_deg:
                j_end += 1
            if j_end == i + 1:
                continue

            cos_lat = max(math.cos(math.radians(lats[i])), 0.2)
            lon_deg = lat_deg / cos_lat
            cand_idx = np.arange(i + 1, j_end)
            lon_mask = np.abs(lons[cand_idx] - lons[i]) <= lon_deg
            cand_idx = cand_idx[lon_mask]
            if len(cand_idx) == 0:
                continue

            dists = _haversine_m_vec(
                np.full(len(cand_idx), lats[i]),
                np.full(len(cand_idx), lons[i]),
                lats[cand_idx],
                lons[cand_idx],
            )
            hit_pos = np.where(dists <= config.distance_m)[0]
            for pos in hit_pos:
                j = int(cand_idx[pos])
                d_val = float(dists[pos])
                if mmsis[i] < mmsis[j]:
                    a, b = i, j
                else:
                    a, b = j, i
                key = (int(mmsis[a]), int(mmsis[b]))
                counts[key] = counts.get(key, 0) + 1
                time_diff = abs(float((pd.Timestamp(times[b]) - pd.Timestamp(times[a])).total_seconds()))
                if key not in best or d_val < float(best[key]["min_distance_m"]):
                    best[key] = {
                        "mmsi_1": key[0],
                        "vessel_name_1": str(names[a]),
                        "vessel_type_1": vtypes[a],
                        "length_1": lengths[a],
                        "mmsi_2": key[1],
                        "vessel_name_2": str(names[b]),
                        "vessel_type_2": vtypes[b],
                        "length_2": lengths[b],
                        "min_distance_m": d_val,
                        "cpa_time": pd.Timestamp(times[a]),
                        "lat_1": float(lats[a]),
                        "lon_1": float(lons[a]),
                        "sog_1": float(sogs[a]) if not np.isnan(sogs[a]) else None,
                        "cog_1": float(cogs[a]) if not np.isnan(cogs[a]) else None,
                        "lat_2": float(lats[b]),
                        "lon_2": float(lons[b]),
                        "sog_2": float(sogs[b]) if not np.isnan(sogs[b]) else None,
                        "cog_2": float(cogs[b]) if not np.isnan(cogs[b]) else None,
                        "mid_lat": (float(lats[a]) + float(lats[b])) / 2.0,
                        "mid_lon": (float(lons[a]) + float(lons[b])) / 2.0,
                        "time_diff_sec": time_diff,
                    }

    rows = []
    for key, rec in best.items():
        rec["encounter_points"] = counts[key]
        rows.append(rec)

    result_df = pd.DataFrame(rows)
    if not result_df.empty:
        result_df = result_df.sort_values("min_distance_m").head(config.max_pairs)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return CollisionRunResult(
        strategy=config.strategy,
        pairs=_decorate_pairs(result_df),
        elapsed_ms=round(elapsed_ms, 2),
        source="local_sample",
        note="当前使用本地 10k 真实样片（时间桶 + 纬度有序剪枝）计算。",
    )


def load_pair_tracks_postgis(
    mmsi_1: int,
    mmsi_2: int,
    *,
    start_time: object | None = None,
    end_time: object | None = None,
) -> pd.DataFrame:
    """从 PostGIS 读取指定船对的轨迹点（用于地图定位与距离曲线）。"""
    clauses = ["mmsi IN (:m1, :m2)"]
    params: dict[str, object] = {"m1": int(mmsi_1), "m2": int(mmsi_2)}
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
    ORDER BY mmsi, base_datetime
    """
    with get_engine().connect() as conn:
        df = pd.read_sql_query(text(sql), conn, params=params)
    if not df.empty:
        df["base_datetime"] = pd.to_datetime(df["base_datetime"], utc=True)
    return df


def _interp_vessel_at(
    track: pd.DataFrame,
    target_epochs: np.ndarray,
    *,
    max_gap_sec: float = 180.0,
) -> dict[str, np.ndarray]:
    """将单船离散轨迹按真实时间戳线性插值到目标时刻数组（超大断档不插值）。"""
    ordered = track.sort_values("base_datetime").drop_duplicates("base_datetime")
    src_t = (
        (ordered["base_datetime"] - pd.Timestamp("1970-01-01", tz="UTC"))
        .dt.total_seconds()
        .to_numpy(dtype=float)
    )
    lat = ordered["lat"].to_numpy(dtype=float)
    lon = ordered["lon"].to_numpy(dtype=float)
    sog = ordered["sog"].fillna(0.0).to_numpy(dtype=float) if "sog" in ordered.columns else np.zeros(len(ordered))
    raw_cog = ordered["cog"].to_numpy(dtype=float) if "cog" in ordered.columns else np.full(len(ordered), np.nan)

    # 有效航向用单位向量 (sin, cos) 线性插值，避免 359° -> 1° 跨零跳变
    valid_cog = np.isfinite(raw_cog) & (raw_cog >= 0.0) & (raw_cog < 360.0)
    cog_rad = np.radians(np.where(valid_cog, raw_cog, 0.0))
    sin_c = np.interp(target_epochs, src_t, np.sin(cog_rad))
    cos_c = np.interp(target_epochs, src_t, np.cos(cog_rad))
    interp_cog = (np.degrees(np.arctan2(sin_c, cos_c)) + 360.0) % 360.0

    # 检查目标时刻前后相邻真实点的间隔是否超出 max_gap_sec
    idx_right = np.searchsorted(src_t, target_epochs, side="left")
    in_range = (target_epochs >= src_t[0]) & (target_epochs <= src_t[-1])
    valid_gap = np.zeros(len(target_epochs), dtype=bool)
    for k, ep in enumerate(target_epochs):
        if not in_range[k]:
            continue
        r = int(idx_right[k])
        if r < len(src_t) and abs(src_t[r] - ep) < 1e-6:
            valid_gap[k] = True
        elif 0 < r < len(src_t):
            valid_gap[k] = (src_t[r] - src_t[r - 1]) <= max_gap_sec

    return {
        "valid": valid_gap,
        "lat": np.interp(target_epochs, src_t, lat),
        "lon": np.interp(target_epochs, src_t, lon),
        "sog": np.interp(target_epochs, src_t, sog),
        "cog": interp_cog,
    }


def compute_pair_distance_series(
    tracks: pd.DataFrame,
    mmsi_1: int,
    mmsi_2: int,
    bucket_sec: int = 30,
    min_sog: float = 0.0,
) -> pd.DataFrame:
    """按严格同一时刻线性对齐两艘船的轨迹，消除上报时间差导致的伪近距偏移。"""
    empty_cols = [
        "bucket_time",
        "distance_m",
        "lat_1",
        "lon_1",
        "sog_1",
        "cog_1",
        "lat_2",
        "lon_2",
        "sog_2",
        "cog_2",
        "both_moving",
    ]
    if tracks.empty:
        return pd.DataFrame(columns=empty_cols)

    data = tracks.copy()
    data["base_datetime"] = pd.to_datetime(data["base_datetime"], utc=True)
    t1 = data[data["mmsi"] == int(mmsi_1)].sort_values("base_datetime")
    t2 = data[data["mmsi"] == int(mmsi_2)].sort_values("base_datetime")
    if t1.empty or t2.empty:
        return pd.DataFrame(columns=empty_cols)

    ep1 = (t1["base_datetime"] - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds().to_numpy(dtype=float)
    ep2 = (t2["base_datetime"] - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds().to_numpy(dtype=float)

    t_start = max(float(ep1[0]), float(ep2[0]))
    t_end = min(float(ep1[-1]), float(ep2[-1]))

    # 如果两船轨迹完全没有严格时间重叠，但端点相差 <= bucket_sec，退回最近点对齐
    if t_end < t_start:
        if (t_start - t_end) > max(float(bucket_sec), 10.0):
            return pd.DataFrame(columns=empty_cols)
        target_epochs = np.array([(t_start + t_end) / 2.0], dtype=float)
        i1 = int(np.argmin(np.abs(ep1 - target_epochs[0])))
        i2 = int(np.argmin(np.abs(ep2 - target_epochs[0])))
        s1_val = float(t1["sog"].iloc[i1]) if "sog" in t1.columns and pd.notna(t1["sog"].iloc[i1]) else 0.0
        s2_val = float(t2["sog"].iloc[i2]) if "sog" in t2.columns and pd.notna(t2["sog"].iloc[i2]) else 0.0
        dist = float(
            _haversine_m_vec(
                np.array([float(t1["lat"].iloc[i1])]),
                np.array([float(t1["lon"].iloc[i1])]),
                np.array([float(t2["lat"].iloc[i2])]),
                np.array([float(t2["lon"].iloc[i2])]),
            )[0]
        )
        return pd.DataFrame(
            [
                {
                    "bucket_time": pd.to_datetime(target_epochs[0], unit="s", utc=True),
                    "distance_m": round(dist, 1),
                    "lat_1": float(t1["lat"].iloc[i1]),
                    "lon_1": float(t1["lon"].iloc[i1]),
                    "sog_1": s1_val,
                    "cog_1": float(t1["cog"].iloc[i1]) if "cog" in t1.columns and pd.notna(t1["cog"].iloc[i1]) else np.nan,
                    "lat_2": float(t2["lat"].iloc[i2]),
                    "lon_2": float(t2["lon"].iloc[i2]),
                    "sog_2": s2_val,
                    "cog_2": float(t2["cog"].iloc[i2]) if "cog" in t2.columns and pd.notna(t2["cog"].iloc[i2]) else np.nan,
                    "both_moving": bool(s1_val >= min_sog and s2_val >= min_sog),
                }
            ]
        )

    # 取两船在重叠区间内的全部真实上报时刻并集，确保覆盖每一个真实观测点且严格同秒对齐
    union_ep = np.unique(np.concatenate([ep1, ep2]))
    target_epochs = union_ep[(union_ep >= t_start) & (union_ep <= t_end)]
    if len(target_epochs) == 0:
        return pd.DataFrame(columns=empty_cols)

    max_gap = max(float(bucket_sec) * 4.0, 240.0)
    v1 = _interp_vessel_at(t1, target_epochs, max_gap_sec=max_gap)
    v2 = _interp_vessel_at(t2, target_epochs, max_gap_sec=max_gap)
    keep = v1["valid"] & v2["valid"]
    if not np.any(keep):
        return pd.DataFrame(columns=empty_cols)

    ep_k = target_epochs[keep]
    lat1_k, lon1_k = v1["lat"][keep], v1["lon"][keep]
    lat2_k, lon2_k = v2["lat"][keep], v2["lon"][keep]
    sog1_k, sog2_k = v1["sog"][keep], v2["sog"][keep]
    cog1_k, cog2_k = v1["cog"][keep], v2["cog"][keep]
    dists = _haversine_m_vec(lat1_k, lon1_k, lat2_k, lon2_k).round(1)

    return pd.DataFrame(
        {
            "bucket_time": pd.to_datetime(ep_k, unit="s", utc=True),
            "distance_m": dists,
            "lat_1": lat1_k,
            "lon_1": lon1_k,
            "sog_1": np.round(sog1_k, 2),
            "cog_1": np.round(cog1_k, 1),
            "lat_2": lat2_k,
            "lon_2": lon2_k,
            "sog_2": np.round(sog2_k, 2),
            "cog_2": np.round(cog2_k, 1),
            "both_moving": (sog1_k >= float(min_sog)) & (sog2_k >= float(min_sog)),
        }
    )[empty_cols].reset_index(drop=True)
