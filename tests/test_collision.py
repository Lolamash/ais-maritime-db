"""模块 C（近距碰撞预警与异常徘徊检测）单元测试。"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from src.collision.anomaly import detect_loitering_local
from src.collision.cli import (
    Palette,
    compute_pairs_fingerprint,
    render_explain_tree,
    summarize_key_operators,
)
from src.collision.colregs import decode_vessel_type, evaluate_encounter_advice
from src.collision.detector import compute_pair_distance_series, detect_collisions_local
from src.collision.models import CollisionConfig, LoiteringConfig
from src.collision.replay_widget import build_smooth_replay_html
from src.collision.sql_queries import (
    build_bucket_bbox_collision_sql,
    build_naive_collision_sql,
    build_segment_coarse_collision_sql,
    parse_explain_json,
)
from src.overview.cleaning import clean_ais_dataframe

SAMPLE_CSV = Path(__file__).resolve().parent.parent / "data" / "sample" / "ais_sample_10k.csv"


def _make_crossing_vessels() -> pd.DataFrame:
    """构造两艘相向靠近的运动船（最近约 111 m）+ 一对静止靠泊船（SOG=0）。"""
    t0 = datetime(2023, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    rows = []
    # 船 1 与 船 2 在 t0 + 180s 时相距约 0.001 度纬度（~111 m）
    for step in range(6):
        ts = t0 + timedelta(seconds=step * 60)
        rows.append(
            {
                "mmsi": 100000001,
                "vessel_name": "ALPHA",
                "base_datetime": ts,
                "lat": 30.000,
                "lon": -90.020 + step * 0.006,
                "sog": 10.0,
                "cog": 90.0,
            }
        )
        rows.append(
            {
                "mmsi": 100000002,
                "vessel_name": "BETA",
                "base_datetime": ts + timedelta(seconds=10),
                "lat": 30.001,
                "lon": -89.984 - step * 0.006,
                "sog": 10.0,
                "cog": 270.0,
            }
        )
        # 静止船对（相距 30m，但 SOG=0）
        rows.append(
            {
                "mmsi": 200000001,
                "vessel_name": "BERTH_A",
                "base_datetime": ts,
                "lat": 29.5000,
                "lon": -89.5000,
                "sog": 0.0,
                "cog": 0.0,
            }
        )
        rows.append(
            {
                "mmsi": 200000002,
                "vessel_name": "BERTH_B",
                "base_datetime": ts,
                "lat": 29.5002,
                "lon": -89.5000,
                "sog": 0.0,
                "cog": 0.0,
            }
        )
    return pd.DataFrame(rows)


def _make_circling_and_straight_vessels() -> pd.DataFrame:
    """构造一艘低速绕两圈的船 + 一艘直线航行的正常船。"""
    t0 = datetime(2023, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    rows = []
    center_lat, center_lon = 29.8, -90.0
    radius_deg = 0.0015  # ~166 m 半径

    # 绕圈船：24 个点绕 2 圈，持续 23 分钟，低速 2.0 节
    for i in range(24):
        angle = 2 * math.pi * (i / 12.0)
        rows.append(
            {
                "mmsi": 300000001,
                "vessel_name": "CIRCLER",
                "base_datetime": t0 + timedelta(minutes=i),
                "lat": center_lat + radius_deg * math.sin(angle),
                "lon": center_lon + radius_deg * math.cos(angle),
                "sog": 2.0,
                "cog": (math.degrees(angle) + 90) % 360,
            }
        )

    # 正常直线航行船：15 个点笔直向东
    for i in range(15):
        rows.append(
            {
                "mmsi": 300000002,
                "vessel_name": "STRAIGHT",
                "base_datetime": t0 + timedelta(minutes=i),
                "lat": 29.9,
                "lon": -90.2 + i * 0.004,
                "sog": 12.0,
                "cog": 90.0,
            }
        )
    return pd.DataFrame(rows)


def test_collision_detects_moving_pair_and_filters_stationary():
    df = _make_crossing_vessels()
    res = detect_collisions_local(
        df,
        CollisionConfig(distance_m=500.0, time_window_sec=60, min_sog=0.5),
    )
    assert len(res.pairs) == 1
    row = res.pairs.iloc[0]
    assert (int(row["mmsi_1"]), int(row["mmsi_2"])) == (100000001, 100000002)
    assert 90.0 <= float(row["min_distance_m"]) <= 150.0
    assert row["risk_level"] == "极高风险"

    # 若不过滤静止船，则靠泊船对也会被检出
    res_all = detect_collisions_local(
        df,
        CollisionConfig(distance_m=500.0, time_window_sec=60, min_sog=0.0),
    )
    assert len(res_all.pairs) == 2

    series = compute_pair_distance_series(df, 100000001, 100000002, bucket_sec=60, min_sog=0.5)
    assert len(series) >= 6
    assert series["both_moving"].all()
    assert float(series["distance_m"].min()) < 160.0


def test_loitering_detects_circling_and_ignores_straight():
    df = _make_circling_and_straight_vessels()
    anomalies = detect_loitering_local(df, LoiteringConfig())
    assert len(anomalies) == 1
    row = anomalies.iloc[0]
    assert int(row["mmsi"]) == 300000001
    assert row["anomaly_type"] == "低速绕圈徘徊"
    assert float(row["cumulative_turn_deg"]) > 500.0
    assert float(row["tortuosity"]) > 3.0


def test_sql_builders_and_explain_parser():
    cfg = CollisionConfig(distance_m=500.0, time_window_sec=60, min_sog=0.5)
    for builder in (
        build_naive_collision_sql,
        build_bucket_bbox_collision_sql,
        build_segment_coarse_collision_sql,
    ):
        sql, params = builder(cfg)
        assert "SELECT" in sql
        assert params["distance_m"] == 500.0

    seg_sql, _ = build_segment_coarse_collision_sql(cfg)
    assert "AS NOT MATERIALIZED" in seg_sql

    mock_explain = [
        {
            "Planning Time": 1.25,
            "Execution Time": 42.6,
            "Plan": {
                "Node Type": "Limit",
                "Shared Hit Blocks": 310,
                "Shared Read Blocks": 12,
                "Temp Read Blocks": 0,
                "Temp Written Blocks": 0,
                "Plans": [
                    {
                        "Node Type": "Hash Join",
                        "Plans": [{"Node Type": "Seq Scan", "Relation Name": "ais_points"}],
                    }
                ],
            },
        }
    ]
    parsed = parse_explain_json(mock_explain)
    assert parsed.execution_ms == 42.6
    assert parsed.planning_ms == 1.25
    assert parsed.total_buffer_blocks == 322
    assert "Hash Join" in parsed.plan_summary
    assert "Seq Scan(ais_points)" in parsed.plan_summary


@pytest.mark.skipif(not SAMPLE_CSV.exists(), reason="Sample CSV missing")
def test_real_sample_smoke():
    raw = pd.read_csv(SAMPLE_CSV, low_memory=False)
    cleaned, _ = clean_ais_dataframe(raw)

    col_res = detect_collisions_local(
        cleaned, CollisionConfig(distance_m=500.0, time_window_sec=60, min_sog=0.5)
    )
    assert len(col_res.pairs) >= 10
    assert "encounter_type" in col_res.pairs.columns
    assert "action_advice" in col_res.pairs.columns

    anom_df = detect_loitering_local(cleaned, LoiteringConfig())
    assert len(anom_df) >= 3


def test_colregs_and_replay_widget():
    # 对遇局面：船 A 向东 (90°)，船 B 向西 (270°)
    head_on = evaluate_encounter_advice(
        vessel_name_1="TANKER_A",
        vessel_name_2="CARGO_B",
        lat_1=30.0,
        lon_1=-90.01,
        sog_1=12.0,
        cog_1=90.0,
        lat_2=30.0,
        lon_2=-90.00,
        sog_2=11.0,
        cog_2=270.0,
        vessel_type_1=80,
        vessel_type_2=70,
        length_1=240.0,
    )
    assert head_on.encounter_type == "对遇局面"
    assert "向右" in head_on.action_advice
    assert "油轮/危化品船" in head_on.priority_tag
    assert decode_vessel_type(80) == ("油轮/危化品船", True)

    # 交叉相遇：船 A 向北 (0°)，船 B 在其右舷向西 (270°) -> 船 A 让路
    crossing = evaluate_encounter_advice(
        vessel_name_1="SHIP_A",
        vessel_name_2="SHIP_B",
        lat_1=30.0,
        lon_1=-90.0,
        sog_1=10.0,
        cog_1=0.0,
        lat_2=30.005,
        lon_2=-89.995,
        sog_2=10.0,
        cog_2=270.0,
    )
    assert crossing.encounter_type == "交叉相遇"
    assert "SHIP_A" in crossing.give_way_vessel

    # 验证 60FPS 推演组件 HTML 生成正常
    df = _make_crossing_vessels()
    res = detect_collisions_local(
        df, CollisionConfig(distance_m=500.0, time_window_sec=60, min_sog=0.5)
    )
    pair_row = res.pairs.iloc[0]
    series = compute_pair_distance_series(df, 100000001, 100000002, bucket_sec=60)
    html = build_smooth_replay_html(
        pair_row=pair_row,
        tracks=df[df["mmsi"].isin([100000001, 100000002])],
        dist_series=series,
        threshold_m=500.0,
    )
    assert "timeSlider" in html
    assert "ALPHA" in html and "BETA" in html


def test_cli_fingerprint_and_plan_tree():
    df_a = pd.DataFrame(
        [
            {"mmsi_1": 100, "mmsi_2": 200, "min_distance_m": 123.4},
            {"mmsi_1": 101, "mmsi_2": 205, "min_distance_m": 310.0},
        ]
    )
    df_b = df_a.iloc[::-1].reset_index(drop=True)
    assert compute_pairs_fingerprint(df_a) == compute_pairs_fingerprint(df_b)

    mock_plan = {
        "Planning Time": 0.9,
        "Execution Time": 35.3,
        "Plan": {
            "Node Type": "Limit",
            "Actual Total Time": 35.2,
            "Actual Rows": 30,
            "Actual Loops": 1,
            "Shared Hit Blocks": 310,
            "Shared Read Blocks": 0,
            "Plans": [
                {
                    "Node Type": "Hash Join",
                    "Actual Total Time": 34.8,
                    "Actual Rows": 30,
                    "Actual Loops": 1,
                    "Hash Cond": "(a.mmsi = b.mmsi)",
                    "Plans": [
                        {
                            "Node Type": "Index Scan",
                            "Relation Name": "ais_points",
                            "Index Name": "idx_ais_points_vessel_time",
                            "Actual Total Time": 12.1,
                            "Actual Rows": 210,
                            "Actual Loops": 1,
                        }
                    ],
                }
            ],
        },
    }
    tree = render_explain_tree(mock_plan, title="segment_coarse", p=Palette(enabled=False))
    assert "Hash Join" in tree
    assert "idx_ais_points_vessel_time" in tree
    assert "35.30 ms" in tree

    ops = summarize_key_operators(mock_plan)
    assert "Index Scan(idx_ais_points_vessel_time)" in ops
    assert "Hash Join" in ops


def test_time_window_filtering_for_collision_and_loitering():
    t0 = datetime(2023, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

    # 碰撞检测：仅保留前 2 分钟（两船尚未接近）应无预警；放宽到全程则检出 1 对
    df_col = _make_crossing_vessels()
    early = detect_collisions_local(
        df_col,
        CollisionConfig(
            distance_m=500.0,
            time_window_sec=60,
            min_sog=0.5,
            start_time=t0,
            end_time=t0 + timedelta(seconds=60),
        ),
    )
    assert early.pairs.empty

    full = detect_collisions_local(
        df_col,
        CollisionConfig(
            distance_m=500.0,
            time_window_sec=60,
            min_sog=0.5,
            start_time=t0,
            end_time=t0 + timedelta(minutes=10),
        ),
    )
    assert len(full.pairs) == 1

    # 异常徘徊：截断到仅 3 分钟（不足最小点数/时长）应过滤，完整窗口则检出绕圈船
    df_anom = _make_circling_and_straight_vessels()
    short_anom = detect_loitering_local(
        df_anom,
        LoiteringConfig(start_time=t0, end_time=t0 + timedelta(minutes=3)),
    )
    assert short_anom.empty

    full_anom = detect_loitering_local(
        df_anom,
        LoiteringConfig(start_time=t0, end_time=t0 + timedelta(minutes=30)),
    )
    assert len(full_anom) == 1
    assert int(full_anom.iloc[0]["mmsi"]) == 300000001



