"""模块 B 单元测试：两阶段查询、B-tree 修复、多次进出停留时长、隔离实验。

这些测试只做静态断言与纯函数验证，不依赖活库，CI/无 Docker 环境也能跑。
"""
from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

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


def test_save_zone_picks_single_polygon_for_self_intersection():
    src = inspect.getsource(query.save_zone)
    assert "ST_Dump" in src and "ST_GeometryType" in src, (
        "自相交多边形 ST_MakeValid 会返回 MultiPolygon，需 ST_Dump 取单个 Polygon"
    )
    assert "ORDER BY ST_Area" in src and "LIMIT 1" in src, "应取面积最大的那一片"


def test_crossing_excludes_vessels_with_hits_in_segment():
    src = inspect.getsource(query.query_crossing_segments)
    assert "NOT EXISTS" in src, "缺 NOT EXISTS 排除段内已有落点船（报告 P1-2）"
    assert "p.base_datetime BETWEEN s.start_time AND s.end_time" in src, (
        "应按段时间判断落点，避免误排除其它时段的点"
    )


def test_benchmark_explain_makes_zone_valid():
    assert "ST_MakeValid" in bm.SQL_EXPLAIN, "手画的无效多边形需先修复再参与实验"


def test_parse_plan_read_only_buffers():
    """100 万行超出 temp_buffers 时可能只有 read=，不能返回 None（报告 P2）。"""
    read_only = [
        ("Seq Scan on bench_tmp",),
        ("Buffers: local read=512",),
        ("Execution Time: 9.000 ms",),
    ]
    _, _, pages = bm._parse_plan(read_only)
    assert pages == 512, "纯 read= 应解析出 512 页，而不是 None"


# --- 页面纯函数行为测试（用 AST 抽取，不触发 Streamlit 顶层代码）---
def _load_page_pure_functions():
    page = Path(__file__).resolve().parent.parent / "pages" / "2_geofence.py"
    tree = ast.parse(page.read_text(encoding="utf-8"))
    wanted = {"geom_to_wkt", "wkt_to_ring", "wkt_fingerprint"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    module = ast.Module(body=nodes, type_ignores=[])
    namespace = {"re": re}
    exec(compile(ast.fix_missing_locations(module), "<page-pure-fns>", "exec"), namespace)
    return namespace


def test_geom_to_wkt_closes_ring_and_uses_lon_lat():
    ns = _load_page_pure_functions()
    # GeoJSON 坐标是 [lon, lat]，与 WKT 的 "lon lat" 顺序一致
    geo = {"type": "Polygon", "coordinates": [[[-91.5, 29.0], [-90.5, 29.0], [-90.5, 30.0]]]}
    wkt = ns["geom_to_wkt"](geo)
    assert wkt == "POLYGON((-91.5 29.0, -90.5 29.0, -90.5 30.0, -91.5 29.0))"
    assert wkt.count(",") == 3, "三点多边形应补闭合为四点"


def test_wkt_to_ring_reverses_to_lat_lon():
    ns = _load_page_pure_functions()
    ring = ns["wkt_to_ring"]("POLYGON((-91.5 29.0, -90.5 29.0, -90.5 30.0, -91.5 29.0))")
    assert ring[0] == [29.0, -91.5], "folium 要 [lat, lon]，顺序不能反"
    assert len(ring) == 4


def test_fingerprint_ignores_vertex_order():
    ns = _load_page_pure_functions()
    a = ns["wkt_fingerprint"]("POLYGON((-91.5 29.0, -90.5 29.0, -90.5 30.0, -91.5 29.0))")
    b = ns["wkt_fingerprint"]("POLYGON((-90.5 30.0, -91.5 29.0, -90.5 29.0, -91.5 29.0))")
    assert a == b, "同一个圈的顶点顺序不同，指纹也应一致"
