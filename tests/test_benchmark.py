"""模块 D（数据库性能实验室）单元测试。"""

from __future__ import annotations

import py_compile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from shapely import wkt as shapely_wkt
from shapely.geometry import Point

from src.benchmark.explain import parse_explain_json
from src.benchmark.geohash_cover import (
    decode_geohash_bbox,
    encode_geohash,
    merge_prefixes_to_ranges,
    polygon_wkt_to_geohash_ranges,
)
from src.benchmark.index_bench import build_index_query_sql, normalize_polygon_wkt
from src.benchmark.models import INDEX_PROFILES
from src.benchmark.snapshot import load_benchmark_snapshot, save_benchmark_snapshot
from src.benchmark.write_bench import _build_worker_batches

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CSV = PROJECT_ROOT / "data" / "sample" / "ais_sample_10k.csv"


def test_geohash_encode_decode_known_points():
    # 旧金山附近标准 Geohash 前缀应为 9q8yy
    gh_sf = encode_geohash(-122.4194, 37.7749, precision=8)
    assert gh_sf.startswith("9q8yy")
    min_lon, min_lat, max_lon, max_lat = decode_geohash_bbox(gh_sf)
    assert min_lon <= -122.4194 <= max_lon
    assert min_lat <= 37.7749 <= max_lat

    # 原点 (0, 0) 对应标准 Geohash 为 s0000000
    assert encode_geohash(0.0, 0.0, precision=8) == "s0000000"


def test_merge_prefixes_collapses_adjacent_base32_ranges():
    # '8', '9', 'b', 'c' 在 Base32 字符表中连续（跳过 'a'）且 ASCII 严格递增
    ranges = merge_prefixes_to_ranges(["9v68", "9v69", "9v6b", "9v6c", "9v6z"])
    assert ranges == (("9v68", "9v6c{"), ("9v6z", "9v6z{"))

    # 校验合并区间满足：所有前缀内 8 位串均落入对应区间，外部串不误入
    for p in ("9v680000", "9v69zzzz", "9v6b1234", "9v6czzzz", "9v6z9999"):
        assert any(lo <= p < hi for lo, hi in ranges)
    for outside in ("9v67zzzz", "9v6d0000", "9v6yzzzz", "9v700000"):
        assert not any(lo <= outside < hi for lo, hi in ranges)


@pytest.mark.parametrize(
    "wkt_poly",
    [
        # 墨西哥湾不规则多边形
        "POLYGON((-91.4 29.1, -90.6 29.05, -90.45 29.75, -91.05 30.05, -91.55 29.6, -91.4 29.1))",
        # 跨越 0° 经线与赤道（检验 Geohash 顶层大跳变边界）
        "POLYGON((-0.4 -0.3, 0.5 -0.25, 0.45 0.4, -0.35 0.35, -0.4 -0.3))",
        # 极小港区围栏（触发高精度前缀）
        "POLYGON((-90.12 29.92, -90.04 29.92, -90.04 29.98, -90.12 29.98, -90.12 29.92))",
        # 跨州大围栏（触发低精度前缀）
        "POLYGON((-125.0 32.0, -115.0 32.0, -115.0 42.0, -125.0 42.0, -125.0 32.0))",
    ],
)
def test_geohash_cover_has_zero_false_negatives(wkt_poly: str):
    poly = shapely_wkt.loads(wkt_poly)
    cover = polygon_wkt_to_geohash_ranges(wkt_poly, max_cells=48)
    assert cover.cell_count >= 1
    assert len(cover.ranges) >= 1
    assert len(cover.ranges) <= cover.cell_count

    min_x, min_y, max_x, max_y = poly.bounds
    rng = np.random.default_rng(2026)
    lons = rng.uniform(min_x, max_x, size=2_500)
    lats = rng.uniform(min_y, max_y, size=2_500)

    inside_checked = 0
    for lon, lat in zip(lons, lats):
        if poly.intersects(Point(float(lon), float(lat))):
            inside_checked += 1
            gh = encode_geohash(float(lon), float(lat), precision=8)
            assert any(lo <= gh < hi for lo, hi in cover.ranges), (
                f"Missed point ({lon}, {lat}) with geohash {gh}"
            )
    assert inside_checked > 100


@pytest.mark.skipif(not SAMPLE_CSV.exists(), reason="Sample CSV missing")
def test_geohash_cover_matches_exact_hits_on_real_10k_sample():
    df = pd.read_csv(SAMPLE_CSV, usecols=["LON", "LAT"])
    wkt_poly = "POLYGON((-91.5 29.0, -90.5 29.0, -90.5 30.0, -91.5 30.0, -91.5 29.0))"
    poly = shapely_wkt.loads(wkt_poly)
    cover = polygon_wkt_to_geohash_ranges(wkt_poly, max_cells=48)

    exact_hits = 0
    for lon, lat in zip(df["LON"], df["LAT"]):
        if poly.intersects(Point(float(lon), float(lat))):
            exact_hits += 1
            gh = encode_geohash(float(lon), float(lat), precision=8)
            assert any(lo <= gh < hi for lo, hi in cover.ranges)
    assert exact_hits > 0


def test_build_all_seven_index_sql_queries():
    wkt_poly = "POLYGON((-91.5 29.0, -90.5 29.0, -90.5 30.0, -91.5 30.0, -91.5 29.0))"
    for profile in INDEX_PROFILES:
        key = profile["key"]
        exact_sql, coarse_sql, params, note = build_index_query_sql(key, wkt_poly)
        assert profile["table"] in exact_sql
        assert "ST_Intersects" in exact_sql
        assert "SELECT count(*)" in coarse_sql
        assert "zone_wkt" in params
        assert note

        if key == "btree":
            assert "lon BETWEEN :xmin AND :xmax" in exact_sql
            assert "lat BETWEEN :ymin AND :ymax" in exact_sql
            assert params["xmin"] < -91.5 and params["xmax"] > -90.5
        elif key == "geohash":
            assert 'COLLATE "C"' in exact_sql
            assert any(k.startswith("gh_lo_") for k in params)
        elif key in ("gist", "spgist", "brin_raw", "brin_clustered"):
            assert "geom &&" in exact_sql


def test_normalize_self_intersecting_bowtie_polygon():
    # 蝴蝶结自相交多边形经 buffer(0) 修复后应变为合法几何体
    bowtie = "POLYGON((0 0, 1 1, 1 0, 0 1, 0 0))"
    normalized = normalize_polygon_wkt(bowtie)
    repaired = shapely_wkt.loads(normalized)
    assert repaired.is_valid
    assert not repaired.is_empty


def test_parse_explain_json_extracts_buffers_and_nested_filters():
    mock_payload = [
        {
            "Planning Time": 0.42,
            "Execution Time": 12.85,
            "Plan": {
                "Node Type": "Aggregate",
                "Actual Rows": 1,
                "Shared Hit Blocks": 185,
                "Shared Read Blocks": 15,
                "Shared Dirtied Blocks": 0,
                "Shared Written Blocks": 0,
                "Temp Read Blocks": 0,
                "Temp Written Blocks": 0,
                "Plans": [
                    {
                        "Node Type": "Bitmap Heap Scan",
                        "Relation Name": "bench_pts_geohash",
                        "Rows Removed by Filter": 240,
                        "Rows Removed by Index Recheck": 12,
                        "Plans": [
                            {
                                "Node Type": "BitmapOr",
                                "Plans": [
                                    {
                                        "Node Type": "Bitmap Index Scan",
                                        "Index Name": "idx_bench_pts_geohash",
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
        }
    ]
    metrics = parse_explain_json(mock_payload)
    assert metrics.execution_ms == 12.85
    assert metrics.planning_ms == 0.42
    assert metrics.shared_hit_blocks == 185
    assert metrics.shared_read_blocks == 15
    assert metrics.total_buffer_blocks == 200
    assert metrics.rows_removed_by_filter == 240
    assert metrics.rows_removed_by_recheck == 12
    assert "idx_bench_pts_geohash" in metrics.index_names
    assert "Bitmap Heap Scan(bench_pts_geohash)" in metrics.scan_nodes
    assert "Bitmap Index Scan(idx_bench_pts_geohash)" in metrics.scan_nodes


def test_write_worker_batches_preserve_exact_row_count():
    templates = [
        (300000001, -90.5, 29.5, 10.0, 90.0, "9vrf0000"),
        (300000002, -90.4, 29.6, 8.5, 180.0, "9vrf1111"),
    ]
    batches = _build_worker_batches(
        templates, total_rows=1_007, concurrency=6, batch_size=100
    )
    assert len(batches) == 6
    total_built = sum(len(batch) for worker in batches for batch in worker)
    assert total_built == 1_007
    for worker in batches:
        for batch in worker:
            assert 1 <= len(batch) <= 100


def test_snapshot_save_and_load_roundtrip(tmp_path: Path):
    snap_file = tmp_path / "bench_snap.json"
    payload = {
        "dataset_rows": 10_000,
        "scenario_name": "港口极高密区",
        "index_consistent": True,
        "index_rows": [{"index_key": "gist", "median_ms": 1.23}],
    }
    saved = save_benchmark_snapshot(payload, snap_file)
    assert saved.exists()
    loaded = load_benchmark_snapshot(snap_file)
    assert loaded is not None
    assert loaded["dataset_rows"] == 10_000
    assert "saved_at_utc" in loaded
    assert loaded["index_rows"][0]["index_key"] == "gist"


def test_streamlit_pages_compile_cleanly():
    py_compile.compile(str(PROJECT_ROOT / "app.py"), doraise=True)
    py_compile.compile(str(PROJECT_ROOT / "pages" / "4_benchmark.py"), doraise=True)
