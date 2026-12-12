"""模块 B 单元测试：两阶段查询、B-tree 修复、多次进出停留时长、隔离实验。

这些测试只做静态断言与纯函数验证，不依赖活库，CI/无 Docker 环境也能跑。
"""
from __future__ import annotations

import inspect

from src.geofence import query
from src.geofence import benchmark as bm

ZONE_WKT = "POLYGON((-91.5 29.0, -90.5 29.0, -90.5 30.0, -91.5 30.0, -91.5 29.0))"


# --- 两阶段查询 ---
def test_zone_hits_uses_bbox_and_exact_filter():
    sql = query.SQL_ZONE_HITS
    assert "p.geom && z.geom" in sql, "缺 MBR 粗筛算子 &&"
    assert "ST_Intersects(p.geom, z.geom)" in sql, "缺精确相交 ST_Intersects"


def test_zone_wkt_is_parameterized():
    assert ":zone_wkt" in query.SQL_ZONE_HITS
    assert ":zone_wkt" in query.SQL_VIOLATIONS


# --- 停留时长：多次进出切段 ---
def test_violations_uses_lag_to_split_visits():
    sql = query.SQL_VIOLATIONS
    assert "LAG(p.base_datetime)" in sql, "没有用 LAG 找相邻点间隔"
    assert ":gap_seconds" in sql, "拆段阈值没有参数化"
    assert "visit_id" in sql, "没有给每个航次编号"


def test_violations_sums_per_visit_not_span():
    sql = query.SQL_VIOLATIONS
    assert "round(sum(minutes), 2)" in sql, "停留时长没有按航次累加"
    assert "count(*) AS visit_count" in sql, "缺闯入次数统计"


def test_violations_has_vessel_fields():
    sql = query.SQL_VIOLATIONS
    for field in ("vessel_name", "vessel_type", "max_sog"):
        assert field in sql, f"缺展示字段 {field}"


# --- 索引实验：B-tree 修复 + 隔离 ---
def test_explain_sql_has_scalar_bbox_for_btree():
    sql = bm.SQL_EXPLAIN
    assert "p.lon BETWEEN :min_lon AND :max_lon" in sql, "B-tree 无法命中，缺 lon 标量条件"
    assert "p.lat BETWEEN :min_lat AND :max_lat" in sql, "B-tree 无法命中，缺 lat 标量条件"
    assert "p.geom && z.geom" in sql, "缺 GiST 可用的空间粗筛"


def test_benchmark_never_touches_shared_table_index():
    src = inspect.getsource(bm.benchmark)
    assert "CREATE TEMP TABLE bench_tmp" in src, "实验必须建在私有临时表上"
    assert "COMMIT DROP" in src, "临时表应随事务结束销毁"
    dangerous = [
        "DROP INDEX idx_ais_points",
        "CREATE INDEX idx_ais_points",
        "DROP INDEX IF EXISTS idx_ais_points",
    ]
    for ddl in dangerous:
        assert ddl not in src, f"不得对共享表执行 {ddl}"
    # 建索引只能落在临时表上
    assert "ON bench_tmp" in src, "索引必须建在临时表 bench_tmp 上"


def test_benchmark_analyzes_after_index():
    src = inspect.getsource(bm.benchmark)
    assert src.count("ANALYZE bench_tmp") >= 3, "每档建索引后都应 ANALYZE"


def test_parse_wkt_bbox():
    assert bm.parse_wkt_bbox(ZONE_WKT) == (-91.5, -90.5, 29.0, 30.0)


def test_parse_plan_detects_index_and_seq_scan():
    idx_plan = [
        ("Index Scan using idx on t",),
        ("Buffers: shared hit=3 read=4",),
        ("Execution Time: 0.123 ms",),
    ]
    ms, scan, pages = bm._parse_plan(idx_plan)
    assert scan == "Index Scan"
    assert pages == 7
    assert ms == 0.123

    seq_plan = [
        ("Seq Scan on t",),
        ("Execution Time: 4.500 ms",),
    ]
    _, scan, pages = bm._parse_plan(seq_plan)
    assert scan == "Seq Scan"
    assert pages is None


def test_parse_plan_hit_only_without_read():
    hit_only = [
        ("Aggregate  (actual time=1.0..1.0 rows=1 loops=1)",),
        ("Buffers: local hit=216",),  # 临时表走 local buffer
        ("Planning:",),
        ("Buffers: shared hit=156",),  # 规划阶段，不能算进来
        ("Execution Time: 1.042 ms",),
    ]
    _, _, pages = bm._parse_plan(hit_only)
    assert pages == 216, "应取执行阶段的 local hit=216，不能取 Planning 的 shared=156"


# --- 三数据源两阶段对比 ---
def test_stage_comparison_covers_all_three_sources():
    src = inspect.getsource(query.query_stage_comparison)
    for table in ("ais_points", "ais_segments_fixed", "ais_segments_adaptive"):
        assert f"FROM {table}" in src, f"对比实验漏了数据源 {table}"
    assert "粗筛候选" in src and "精算命中" in src, "缺粗筛/精算对照列"
    assert src.count("ST_Intersects") >= 3, "每个数据源都应做精算"


# --- 跨围栏穿行船：查段表 + 排除端点在内 ---
def test_crossing_segments_uses_segment_table_and_excludes_endpoints():
    src = inspect.getsource(query.query_crossing_segments)
    assert "ais_segments_adaptive" in src, "穿行船必须查轨迹段表"
    assert "ST_StartPoint" in src and "ST_EndPoint" in src, "应排除端点在内的船"
    assert "NOT ST_Intersects" in src, "端点在内不应算穿行船"


# --- 禁航区持久化：CRUD 齐全且参数化 ---
def test_zone_crud_functions_exist():
    for fn in (query.list_zones, query.save_zone, query.delete_zone):
        assert callable(fn), f"缺少禁航区函数 {fn.__name__}"


def test_save_zone_is_parameterized():
    src = inspect.getsource(query.save_zone)
    assert "INSERT INTO geofence_zones" in src
    assert ":wkt" in src and ":name" in src, "存库必须参数化，防注入"
    assert "ST_GeomFromText" in src, "WKT 应转成几何对象"
