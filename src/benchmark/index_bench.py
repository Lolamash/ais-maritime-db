"""实验一（存储模型与分段假阳性对照）与实验二（偏斜海域 7 档多维索引全景对决）。"""

from __future__ import annotations

import math
from typing import Any

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from src.benchmark.explain import measure_query_median
from src.benchmark.geohash_cover import _parse_wkt_bbox, polygon_wkt_to_geohash_ranges
from src.benchmark.models import (
    INDEX_PROFILE_BY_KEY,
    INDEX_PROFILES,
    STORAGE_VARIANTS,
    IndexBenchRow,
    QueryScenario,
    StorageCompareRow,
)
from src.benchmark.setup_tables import load_index_meta_map
from src.common.db import get_engine


def normalize_polygon_wkt(zone_wkt: str) -> str:
    """规范化用户或场景传入的 WKT 多边形（自动修复自相交），确保 PostGIS 常量折叠走索引。"""
    cleaned = str(zone_wkt).strip()
    if not cleaned:
        raise ValueError("围栏 WKT 不能为空")
    try:
        from shapely import wkt as shapely_wkt

        geom = shapely_wkt.loads(cleaned)
        if not geom.is_valid:
            geom = geom.buffer(0)
        if geom.is_empty:
            raise ValueError("围栏几何体为空")
        return geom.wkt
    except ImportError:
        return cleaned


def _make_octagonal_wkt(center_lon: float, center_lat: float, rx: float, ry: float) -> str:
    """围绕中心点生成不规则八边形围栏 WKT（测试真正的多边形精算而非矩形框）。"""
    # 略微错开半轴比例形成非对称港口禁航区形状
    angles_scales = [
        (0.0, 1.00),
        (45.0, 0.88),
        (90.0, 0.96),
        (135.0, 0.82),
        (180.0, 1.02),
        (225.0, 0.86),
        (270.0, 0.94),
        (315.0, 0.90),
    ]
    coords: list[tuple[float, float]] = []
    for deg, scale in angles_scales:
        rad = math.radians(deg)
        lon = max(-179.9, min(179.9, center_lon + rx * scale * math.cos(rad)))
        lat = max(-89.9, min(89.9, center_lat + ry * scale * math.sin(rad)))
        coords.append((lon, lat))
    coords.append(coords[0])
    ring = ", ".join(f"{lon:.5f} {lat:.5f}" for lon, lat in coords)
    return f"POLYGON(({ring}))"


def _make_rect_wkt(min_lon: float, min_lat: float, max_lon: float, max_lat: float) -> str:
    ring = (
        f"{min_lon:.5f} {min_lat:.5f}, "
        f"{max_lon:.5f} {min_lat:.5f}, "
        f"{max_lon:.5f} {max_lat:.5f}, "
        f"{min_lon:.5f} {max_lat:.5f}, "
        f"{min_lon:.5f} {min_lat:.5f}"
    )
    return f"POLYGON(({ring}))"


def discover_query_scenarios(
    engine: Engine | None = None,
    *,
    source_table: str = "bench_pts_noidx",
    page2_wkt: str | None = None,
) -> list[QueryScenario]:
    """根据当前数据库真实数据分布，自动生成港口高密 / 远洋稀疏 / 跨海大区等测试场景。"""
    eng = engine or get_engine()
    scenarios: list[QueryScenario] = []

    if page2_wkt:
        try:
            norm = normalize_polygon_wkt(page2_wkt)
            scenarios.append(
                QueryScenario(
                    key="page2_drawn",
                    name="页面 2 实时手画围栏",
                    description="直接沿用同学 B 页面刚画出的禁航区多边形（答辩无缝联动）",
                    wkt=norm,
                )
            )
        except Exception:
            pass

    with eng.connect() as conn:
        exists = conn.execute(
            text("SELECT to_regclass(:tbl) IS NOT NULL"), {"tbl": f"public.{source_table}"}
        ).scalar()
        table = source_table if exists else "ais_points"

        total_pts = int(conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() or 0)
        if total_pts <= 0:
            return scenarios

        # 按 0.25° x 0.25° 网格统计点密度，自动定位最密港口与稀疏外海
        cells = conn.execute(
            text(
                f"""
                SELECT
                    floor(lon * 4.0) / 4.0 AS g_lon,
                    floor(lat * 4.0) / 4.0 AS g_lat,
                    avg(lon) AS c_lon,
                    avg(lat) AS c_lat,
                    count(*)::bigint AS pts
                FROM {table}
                GROUP BY 1, 2
                ORDER BY pts DESC
                """
            )
        ).mappings().all()

        if cells:
            top = cells[0]
            port_wkt = _make_octagonal_wkt(float(top["c_lon"]), float(top["c_lat"]), rx=0.18, ry=0.15)
            port_pts = int(top["pts"])
            scenarios.append(
                QueryScenario(
                    key="port_dense",
                    name="港口极高密区（自动热点）",
                    description=(
                        f"数据最密集港口水域中心 ({float(top['c_lon']):.2f}, {float(top['c_lat']):.2f})，"
                        "检验高聚集倾斜分布下的索引剪枝与树深表现"
                    ),
                    wkt=port_wkt,
                    point_estimate=port_pts,
                    selectivity_pct=round(port_pts / total_pts * 100.0, 2),
                )
            )

            # 远洋/低密度区：选点数在 [3, max(20, total*0.5%)] 之间且靠后的网格
            sparse_candidates = [
                c for c in cells if 3 <= int(c["pts"]) <= max(25, int(total_pts * 0.005))
            ]
            sparse = sparse_candidates[len(sparse_candidates) // 2] if sparse_candidates else cells[-1]
            sparse_wkt = _make_octagonal_wkt(float(sparse["c_lon"]), float(sparse["c_lat"]), rx=0.22, ry=0.18)
            sparse_pts = int(sparse["pts"])
            scenarios.append(
                QueryScenario(
                    key="ocean_sparse",
                    name="远洋稀疏区（高选择度）",
                    description=(
                        f"低密度外海水域中心 ({float(sparse['c_lon']):.2f}, {float(sparse['c_lat']):.2f})，"
                        "检验极少数命中点下的最小页访问量"
                    ),
                    wkt=sparse_wkt,
                    point_estimate=sparse_pts,
                    selectivity_pct=round(sparse_pts / total_pts * 100.0, 3),
                )
            )

        # 大范围跨海区：覆盖约 25%~45% 点，触发 PostgreSQL 优化器主动回退 Seq Scan
        quantiles = conn.execute(
            text(
                f"""
                SELECT
                    percentile_cont(0.20) WITHIN GROUP (ORDER BY lon) AS lon_lo,
                    percentile_cont(0.75) WITHIN GROUP (ORDER BY lon) AS lon_hi,
                    percentile_cont(0.20) WITHIN GROUP (ORDER BY lat) AS lat_lo,
                    percentile_cont(0.75) WITHIN GROUP (ORDER BY lat) AS lat_hi
                FROM {table}
                """
            )
        ).mappings().one()
        if quantiles["lon_lo"] is not None:
            lon_lo, lon_hi = float(quantiles["lon_lo"]), float(quantiles["lon_hi"])
            lat_lo, lat_hi = float(quantiles["lat_lo"]), float(quantiles["lat_hi"])
            if lon_hi <= lon_lo:
                lon_lo, lon_hi = lon_lo - 1.0, lon_hi + 1.0
            if lat_hi <= lat_lo:
                lat_lo, lat_hi = lat_lo - 1.0, lat_hi + 1.0
            wide_wkt = _make_rect_wkt(lon_lo, lat_lo, lon_hi, lat_hi)
            scenarios.append(
                QueryScenario(
                    key="wide_region",
                    name="跨海大围栏（低选择度）",
                    description="覆盖 20%~75% 经纬度分位区间，验证代价优化器何时放弃索引改用 Seq Scan",
                    wkt=wide_wkt,
                    point_estimate=int(total_pts * 0.35),
                    selectivity_pct=35.0,
                )
            )

    return scenarios


def build_index_query_sql(
    index_key: str,
    zone_wkt: str,
    *,
    max_geohash_cells: int = 48,
) -> tuple[str, str, dict[str, Any], str]:
    """为指定索引档位生成 (精算 SQL, 粗筛计数 SQL, 绑定参数, 说明备注)。

    纯函数设计，便于单元测试验证所有 7 档谓词构造正确性。
    """
    if index_key not in INDEX_PROFILE_BY_KEY:
        raise ValueError(f"Unsupported index_key: {index_key}")

    norm_wkt = normalize_polygon_wkt(zone_wkt)
    table = INDEX_PROFILE_BY_KEY[index_key]["table"]
    params: dict[str, Any] = {"zone_wkt": norm_wkt}
    note = ""

    if index_key == "noidx":
        exact_sql = f"""
        SELECT count(*) AS exact_hits, count(DISTINCT mmsi) AS distinct_vessels
        FROM {table}
        WHERE ST_Intersects(geom, ST_GeomFromText(:zone_wkt, 4326))
        """
        coarse_sql = f"SELECT count(*) FROM {table}"
        note = "无索引基线：全表逐行判定 ST_Intersects"

    elif index_key == "btree":
        min_lon, min_lat, max_lon, max_lat = _parse_wkt_bbox(norm_wkt)
        eps = 1e-7
        params.update(
            {
                "xmin": min_lon - eps,
                "xmax": max_lon + eps,
                "ymin": min_lat - eps,
                "ymax": max_lat + eps,
            }
        )
        exact_sql = f"""
        SELECT count(*) AS exact_hits, count(DISTINCT mmsi) AS distinct_vessels
        FROM {table}
        WHERE lon BETWEEN :xmin AND :xmax
          AND lat BETWEEN :ymin AND :ymax
          AND ST_Intersects(geom, ST_GeomFromText(:zone_wkt, 4326))
        """
        coarse_sql = f"""
        SELECT count(*)
        FROM {table}
        WHERE lon BETWEEN :xmin AND :xmax
          AND lat BETWEEN :ymin AND :ymax
        """
        note = "标量 lon/lat 区间走复合 B-tree (lon, lat)，lat 仅作为索引二次过滤"

    elif index_key == "geohash":
        cover = polygon_wkt_to_geohash_ranges(norm_wkt, max_cells=max_geohash_cells)
        or_clauses: list[str] = []
        for idx, (lo, hi) in enumerate(cover.ranges):
            params[f"gh_lo_{idx}"] = lo
            params[f"gh_hi_{idx}"] = hi
            or_clauses.append(
                f'(geohash COLLATE "C" >= :gh_lo_{idx} AND geohash COLLATE "C" < :gh_hi_{idx})'
            )
        range_expr = " OR ".join(or_clauses)
        exact_sql = f"""
        SELECT count(*) AS exact_hits, count(DISTINCT mmsi) AS distinct_vessels
        FROM {table}
        WHERE ({range_expr})
          AND ST_Intersects(geom, ST_GeomFromText(:zone_wkt, 4326))
        """
        coarse_sql = f"""
        SELECT count(*)
        FROM {table}
        WHERE ({range_expr})
        """
        note = f"自适应精度 P={cover.precision}（{cover.cell_count} 网格 → 合并 {len(cover.ranges)} 段 Z-Curve 区间）"

    else:
        # gist / spgist / brin_raw / brin_clustered
        exact_sql = f"""
        SELECT count(*) AS exact_hits, count(DISTINCT mmsi) AS distinct_vessels
        FROM {table}
        WHERE geom && ST_GeomFromText(:zone_wkt, 4326)
          AND ST_Intersects(geom, ST_GeomFromText(:zone_wkt, 4326))
        """
        coarse_sql = f"""
        SELECT count(*)
        FROM {table}
        WHERE geom && ST_GeomFromText(:zone_wkt, 4326)
        """
        if index_key == "brin_raw":
            note = "时间写入序物理分散，块包围盒重叠严重"
        elif index_key == "brin_clustered":
            note = "按 Geohash 物理聚簇，块包围盒紧凑"
        elif index_key == "spgist":
            note = "4D 包围盒空间划分树（spgist_geometry_ops_2d）"
        else:
            note = "平衡 R-Tree 空间索引（gist_geometry_ops_2d）"

    return exact_sql, coarse_sql, params, note


def _table_size_info(conn: Connection, table_name: str) -> tuple[int, int, int]:
    row = conn.execute(
        text(
            f"""
            SELECT
                count(*)::bigint AS row_count,
                pg_table_size(:tbl)::bigint AS table_bytes,
                pg_indexes_size(:tbl)::bigint AS index_bytes
            FROM {table_name}
            """
        ),
        {"tbl": table_name},
    ).mappings().one()
    return int(row["row_count"]), int(row["table_bytes"]), int(row["index_bytes"])


def run_storage_comparison(
    zone_wkt: str,
    *,
    engine: Engine | None = None,
    repeats: int = 5,
    warmup: int = 1,
) -> list[StorageCompareRow]:
    """实验一：在同一围栏下对比 原始散点 vs 固定 30min 轨迹段 vs 自适应轨迹段。"""
    eng = engine or get_engine()
    norm_wkt = normalize_polygon_wkt(zone_wkt)
    params = {"zone_wkt": norm_wkt}
    results: list[StorageCompareRow] = []

    with eng.connect() as conn:
        for variant in STORAGE_VARIANTS:
            tbl = variant["table"]
            exists = conn.execute(
                text("SELECT to_regclass(:tbl) IS NOT NULL"), {"tbl": f"public.{tbl}"}
            ).scalar()
            if not exists:
                continue

            row_count, table_bytes, index_bytes = _table_size_info(conn, tbl)
            if row_count == 0:
                continue

            exact_sql = f"""
            SELECT count(*) AS exact_hits, count(DISTINCT mmsi) AS distinct_vessels
            FROM {tbl}
            WHERE geom && ST_GeomFromText(:zone_wkt, 4326)
              AND ST_Intersects(geom, ST_GeomFromText(:zone_wkt, 4326))
            """
            coarse_sql = f"""
            SELECT count(*)
            FROM {tbl}
            WHERE geom && ST_GeomFromText(:zone_wkt, 4326)
            """

            exact_row = conn.execute(text(exact_sql), params).mappings().one()
            exact_hits = int(exact_row["exact_hits"] or 0)
            distinct_vessels = int(exact_row["distinct_vessels"] or 0)
            coarse_candidates = int(conn.execute(text(coarse_sql), params).scalar() or 0)

            fp_rate = (
                max(coarse_candidates - exact_hits, 0) / coarse_candidates
                if coarse_candidates > 0
                else 0.0
            )

            if variant["geom_kind"] == "segment":
                avg_mbr = float(
                    conn.execute(
                        text(
                            f"""
                            SELECT COALESCE(
                                AVG(ST_Area(ST_Envelope(geom)::geography) / 1000000.0),
                                0.0
                            )
                            FROM {tbl}
                            """
                        )
                    ).scalar()
                    or 0.0
                )
            else:
                avg_mbr = 0.0

            median_ms, min_ms, max_ms, explain = measure_query_median(
                conn, exact_sql, params, repeats=repeats, warmup=warmup
            )

            results.append(
                StorageCompareRow(
                    variant=variant["key"],
                    label=variant["label"],
                    table_name=tbl,
                    row_count=row_count,
                    table_bytes=table_bytes,
                    index_bytes=index_bytes,
                    total_bytes=table_bytes + index_bytes,
                    coarse_candidates=coarse_candidates,
                    exact_hits=exact_hits,
                    distinct_vessels=distinct_vessels,
                    false_positive_rate=round(fp_rate, 4),
                    avg_mbr_area_km2=round(avg_mbr, 4),
                    median_ms=median_ms,
                    min_ms=min_ms,
                    max_ms=max_ms,
                    shared_hit_blocks=explain.shared_hit_blocks,
                    shared_read_blocks=explain.shared_read_blocks,
                    total_buffer_blocks=explain.total_buffer_blocks,
                    scan_summary=explain.primary_scan_type,
                    plan_summary=explain.plan_summary,
                    raw_plan=explain.raw_plan,
                )
            )

    return results


def run_index_panorama(
    zone_wkt: str,
    *,
    engine: Engine | None = None,
    index_keys: tuple[str, ...] | None = None,
    repeats: int = 5,
    warmup: int = 1,
    max_geohash_cells: int = 48,
) -> tuple[list[IndexBenchRow], bool]:
    """实验二：在隔离镜像表上跑全套 7 档多维索引对决，返回 (结果列表, 召回是否 100% 一致)。"""
    eng = engine or get_engine()
    keys = index_keys or tuple(item["key"] for item in INDEX_PROFILES)
    meta_map = load_index_meta_map(eng)
    rows: list[IndexBenchRow] = []

    with eng.connect() as conn:
        for key in keys:
            profile = INDEX_PROFILE_BY_KEY[key]
            tbl = profile["table"]
            exists = conn.execute(
                text("SELECT to_regclass(:tbl) IS NOT NULL"), {"tbl": f"public.{tbl}"}
            ).scalar()
            if not exists:
                raise RuntimeError(f"缺少实验表 {tbl}，请先点击“初始化实验镜像表”或运行 setup_tables.py。")

            exact_sql, coarse_sql, params, note = build_index_query_sql(
                key, zone_wkt, max_geohash_cells=max_geohash_cells
            )

            exact_row = conn.execute(text(exact_sql), params).mappings().one()
            exact_hits = int(exact_row["exact_hits"] or 0)
            distinct_vessels = int(exact_row["distinct_vessels"] or 0)
            coarse_candidates = int(conn.execute(text(coarse_sql), params).scalar() or 0)

            median_ms, min_ms, max_ms, explain = measure_query_median(
                conn, exact_sql, params, repeats=repeats, warmup=warmup
            )

            meta = meta_map.get(tbl, {})
            if meta:
                table_bytes = int(meta.get("table_bytes", 0))
                index_bytes = int(meta.get("index_bytes", 0))
                build_ms = float(meta.get("build_ms", 0.0))
            else:
                _, table_bytes, index_bytes = _table_size_info(conn, tbl)
                build_ms = 0.0

            rows.append(
                IndexBenchRow(
                    index_key=key,
                    label=profile["label"],
                    table_name=tbl,
                    exact_hits=exact_hits,
                    distinct_vessels=distinct_vessels,
                    coarse_candidates=coarse_candidates,
                    median_ms=median_ms,
                    min_ms=min_ms,
                    max_ms=max_ms,
                    planning_ms=explain.planning_ms,
                    shared_hit_blocks=explain.shared_hit_blocks,
                    shared_read_blocks=explain.shared_read_blocks,
                    total_buffer_blocks=explain.total_buffer_blocks,
                    rows_removed_by_filter=explain.rows_removed_by_filter,
                    rows_removed_by_recheck=explain.rows_removed_by_recheck,
                    table_bytes=table_bytes,
                    index_bytes=index_bytes,
                    build_ms=round(build_ms, 2),
                    scan_summary=explain.primary_scan_type,
                    used_indexes=", ".join(explain.index_names) if explain.index_names else "无",
                    plan_summary=explain.plan_summary,
                    note=note,
                    raw_plan=explain.raw_plan,
                )
            )

    hit_set = {r.exact_hits for r in rows}
    consistent = len(hit_set) <= 1
    return rows, consistent


def index_rows_to_df(rows: list[IndexBenchRow]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame([r.to_dict() for r in rows])


def storage_rows_to_df(rows: list[StorageCompareRow]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame([r.to_dict() for r in rows])
