"""模块 D（数据库性能实验室）单元测试。"""

from __future__ import annotations

import py_compile
import sys
import threading
import types
from contextlib import contextmanager
from datetime import datetime, timezone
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
from src.benchmark.hot_cold import (
    _prepare_hot_copy_payloads,
    build_hot_partition_ddls,
    build_monolithic_query_sql,
    build_unified_hot_cold_query_params,
    build_unified_hot_cold_query_sql,
)
from src.benchmark.index_bench import build_index_query_sql, normalize_polygon_wkt
from src.benchmark.models import INDEX_PROFILES, WRITE_PROFILE_BY_KEY, WriteBenchConfig
from src.benchmark.run_report import (
    SYNC_END_MARKER,
    SYNC_START_MARKER,
    render_benchmark_markdown,
    sync_taskd_markdown,
)
from src.benchmark.setup_tables import setup_benchmark_tables
from src.benchmark.snapshot import (
    extract_snapshot_brin_ppr,
    is_snapshot_downgrade,
    load_benchmark_snapshot,
    resolve_snapshot_save_target,
    save_benchmark_snapshot,
)
from src.benchmark.write_bench import (
    _build_worker_batches,
    _build_worker_copy_payloads,
    _profile_index_ddls,
    _run_worker_inserts,
    _serialize_batch_to_copy_bytes,
)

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


def test_write_copy_payload_serialization_and_escaping():
    ts = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    batch = [
        (300000001, ts, -90.5, 29.5, 10.25, 90.0, "9vrf0000"),
        (300000002, ts, -90.4, 29.6, None, float("nan"), "ab\tc\\d\n"),
    ]
    raw = _serialize_batch_to_copy_bytes(batch)
    assert isinstance(raw, bytes)
    lines = raw.decode("utf-8").splitlines()
    assert len(lines) == 2

    cols0 = lines[0].split("\t")
    assert len(cols0) == 8
    assert cols0[0] == "300000001"
    assert cols0[1] == "2026-01-01T00:00:00+00:00"
    assert cols0[6] == "SRID=4326;POINT(-90.500000 29.500000)"
    assert cols0[7] == "9vrf0000"

    cols1 = lines[1].split("\t")
    assert len(cols1) == 8
    assert cols1[4] == r"\N"
    assert cols1[5] == r"\N"
    assert cols1[7] == r"ab\tc\\d\n"

    payloads = _build_worker_copy_payloads([[batch], []])
    assert len(payloads) == 1
    assert payloads[0] == [raw]


def test_write_worker_uses_bulk_copy_write_and_barrier_before_timing(monkeypatch):
    events: list[str] = []
    written_chunks: list[bytes] = []

    class FakeCopy:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def write(self, data: bytes):
            assert isinstance(data, bytes)
            written_chunks.append(data)
            events.append("copy.write")

        def write_row(self, row):
            raise AssertionError("Should use bulk copy.write(bytes), not row-by-row copy.write_row()")

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql: str):
            events.append(f"execute:{sql}")

        def copy(self, sql: str):
            assert "COPY bench_write_target" in sql
            return FakeCopy()

    class FakeConn:
        def __enter__(self):
            events.append("connect")
            return self

        def __exit__(self, exc_type, exc, tb):
            events.append("close")
            return False

        def cursor(self):
            return FakeCursor()

        def commit(self):
            events.append("commit")

    class RecordingBarrier:
        def wait(self, timeout=None):
            events.append("barrier.wait")
            return 0

        def abort(self):
            events.append("barrier.abort")

    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.connect = lambda dsn, autocommit=False: FakeConn()
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)

    lats, w_start, w_end = _run_worker_inserts(
        "postgresql://fake",
        [b"row1\n", b"row2\n"],
        synchronous_commit=False,
        start_barrier=RecordingBarrier(),  # type: ignore[arg-type]
    )
    assert len(lats) == 2
    assert w_end >= w_start
    assert written_chunks == [b"row1\n", b"row2\n"]
    # 建连与 SET synchronous_commit 必须在 barrier.wait 之前，copy.write 必须在之后
    assert events.index("connect") < events.index("barrier.wait")
    assert events.index("execute:SET synchronous_commit = off") < events.index("barrier.wait")
    assert events.index("barrier.wait") < events.index("copy.write")
    assert "barrier.abort" not in events


def test_write_profile_labels_and_unified_brin_defaults():
    assert WRITE_PROFILE_BY_KEY["none"]["label"] == "无空间索引（仅主键）"
    cfg = WriteBenchConfig()
    assert cfg.brin_pages_per_range == 64
    ddls = _profile_index_ddls("brin_time")
    assert len(ddls) == 1
    assert "pages_per_range = 64" in ddls[0]


def test_setup_benchmark_tables_uses_independent_transactions_per_table():
    tx_count = 0
    executed_sql: list[str] = []

    class FakeResult:
        def __init__(self, scalar_val=100, mapping_val=None):
            self._scalar = scalar_val
            self._mapping = mapping_val or {"row_count": 100, "table_bytes": 8192, "index_bytes": 4096}

        def scalar(self):
            return self._scalar

        def mappings(self):
            return self

        def one(self):
            return self._mapping

    class FakeConn:
        def execute(self, stmt, params=None):
            sql = str(stmt)
            executed_sql.append(sql)
            return FakeResult()

    class FakeEngine:
        @contextmanager
        def begin(self):
            nonlocal tx_count
            tx_count += 1
            yield FakeConn()

    records = setup_benchmark_tables(engine=FakeEngine(), include_segments=True)  # type: ignore[arg-type]
    assert len(records) == 9
    # 1 次前置检查建元表 + 7 张点表 + 2 张轨迹段表 = 10 次独立事务提交
    assert tx_count == 10
    # 默认 BRIN pages_per_range 统一为 64
    brin_ddls = [s for s in executed_sql if "USING BRIN" in s]
    assert len(brin_ddls) == 2
    assert all("pages_per_range = 64" in s for s in brin_ddls)


def test_snapshot_downgrade_guard_and_brin_metadata(tmp_path: Path):
    formal = tmp_path / "benchmark_snapshot.json"
    local = tmp_path / "benchmark_snapshot_local.json"
    existing_1m = {
        "dataset_rows": 1_000_000,
        "dataset_metadata": {"brin_pages_per_range": 64},
    }

    assert extract_snapshot_brin_ppr(existing_1m) == 64
    assert is_snapshot_downgrade(10_000, existing_1m) == (True, 1_000_000)
    # 百万数据清洗后小幅减少（如 995,000 行）不应被误判为降级
    assert is_snapshot_downgrade(995_000, existing_1m) == (False, 1_000_000)

    target, redirected, msg = resolve_snapshot_save_target(
        10_000, existing_1m, default_path=formal, local_path=local, force_overwrite=False
    )
    assert redirected is True
    assert target == local
    assert "benchmark_snapshot_local.json" in msg

    target_forced, redirected_forced, _ = resolve_snapshot_save_target(
        10_000, existing_1m, default_path=formal, local_path=local, force_overwrite=True
    )
    assert redirected_forced is False
    assert target_forced == formal


def test_render_and_sync_taskd_markdown(tmp_path: Path):
    payload = {
        "scenario_name": "港口极高密区",
        "storage_rows": [
            {
                "variant": "points",
                "label": "原始散点表",
                "table_name": "bench_pts_gist",
                "row_count": 1000,
                "total_bytes": 1024 * 1024,
                "median_ms": 10.0,
                "total_buffer_blocks": 100,
                "coarse_candidates": 55,
                "exact_hits": 50,
                "distinct_vessels": 12,
                "false_positive_rate": 0.0909,
                "avg_mbr_area_km2": 0.0,
            },
            {
                "variant": "adaptive",
                "label": "自适应轨迹段",
                "table_name": "bench_seg_adaptive_gist",
                "row_count": 80,
                "total_bytes": 128 * 1024,
                "median_ms": 1.0,
                "total_buffer_blocks": 10,
                "coarse_candidates": 15,
                "exact_hits": 14,
                "distinct_vessels": 12,
                "false_positive_rate": 0.0667,
                "avg_mbr_area_km2": 1.25,
            },
        ],
        "skew_port_rows": [
            {
                "index_key": "gist",
                "label": "GiST (R-Tree)",
                "exact_hits": 50,
                "median_ms": 1.25,
                "total_buffer_blocks": 20,
                "index_bytes": 512 * 1024,
                "build_ms": 120.0,
                "scan_summary": "Bitmap Heap Scan + Bitmap Index Scan",
            }
        ],
        "skew_ocean_rows": [
            {"index_key": "gist", "exact_hits": 5, "median_ms": 0.15, "total_buffer_blocks": 4}
        ],
        "wide_region_rows": [
            {"index_key": "gist", "exact_hits": 400, "median_ms": 8.5, "total_buffer_blocks": 90}
        ],
        "write_rows": [
            {
                "profile_key": "none",
                "label": "无空间索引（仅主键）",
                "total_rows": 150000,
                "concurrency": 8,
                "batch_size": 2000,
                "synchronous_commit": False,
                "throughput_rps": 300000.0,
                "p50_batch_ms": 40.0,
                "p95_batch_ms": 60.0,
                "wal_bytes": 20 * 1024 * 1024,
                "index_bytes": 3 * 1024 * 1024,
                "index_overhead_ratio": 0.2,
            }
        ],
    }

    md = render_benchmark_markdown(payload)
    assert "bench_seg_adaptive_gist" in md
    assert "300,000.0" in md
    assert "Bitmap Heap Scan + Bitmap Index Scan" in md

    doc = tmp_path / "TaskD.md"
    doc.write_text(f"Header\n{SYNC_START_MARKER}\nold\n{SYNC_END_MARKER}\nFooter\n", encoding="utf-8")
    assert sync_taskd_markdown(payload, doc) is True
    updated = doc.read_text(encoding="utf-8")
    assert "Header" in updated and "Footer" in updated
    assert "300,000.0" in updated
    assert "\nold\n" not in updated


def test_hot_cold_partition_ddls_and_unified_query_sql():
    t_min = datetime(2023, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    retire_ts = datetime(2023, 1, 1, 3, 0, 0, tzinfo=timezone.utc)
    cutoff_ts = datetime(2023, 1, 1, 17, 0, 0, tzinfo=timezone.utc)

    ddls = build_hot_partition_ddls(
        t_min=t_min, retire_ts=retire_ts, cutoff_ts=cutoff_ts, brin_pages_per_range=64
    )
    assert len(ddls) == 4
    assert "PARTITION BY RANGE (base_datetime)" in ddls[0]
    assert "PARTITION OF bench_hc_hot" in ddls[1]
    assert "TO (MAXVALUE)" in ddls[2]
    assert "USING BRIN (base_datetime)" in ddls[3]
    assert "pages_per_range = 64" in ddls[3]

    uni_sql = build_unified_hot_cold_query_sql()
    assert "bench_hc_cold" in uni_sql
    assert "bench_hc_hot" in uni_sql
    assert "base_datetime >= :cutoff_ts" in uni_sql
    assert "lon BETWEEN :xmin AND :xmax" in uni_sql
    assert "lat BETWEEN :ymin AND :ymax" in uni_sql
    assert "UNION ALL" in uni_sql

    uni_params = build_unified_hot_cold_query_params(
        "POLYGON((-122.5 47.5, -122.2 47.5, -122.2 47.8, -122.5 47.8, -122.5 47.5))",
        cutoff_ts,
    )
    assert uni_params["xmin"] < -122.5 and uni_params["xmax"] > -122.2
    assert uni_params["ymin"] < 47.5 and uni_params["ymax"] > 47.8

    mono_sql = build_monolithic_query_sql()
    assert "bench_hc_mono" in mono_sql

    sample_rows = [
        (300000001 + i, cutoff_ts, -122.37, 47.64, 5.0, 90.0, "c23nb62w")
        for i in range(25)
    ]
    payloads = _prepare_hot_copy_payloads(sample_rows, concurrency=4, batch_size=3)
    total_lines = sum(
        len(chunk.decode("utf-8").splitlines()) for worker in payloads for chunk in worker
    )
    assert len(payloads) == 4
    assert total_lines == 25
