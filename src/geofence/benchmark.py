"""索引对比实验（模块 B）：无索引 / B-tree / GiST 三档对比。

设计要点（对应验收报告的两处硬伤）：
1. 实验在会话私有临时表 bench_tmp 上进行，不对共享业务表 ais_points
   做任何 DROP/CREATE INDEX，零锁表、零污染，不拖慢其他页面。
2. 三档跑同一条两阶段 SQL：标量 bbox 粗筛（B-tree 可命中）+ 空间 &&
   粗筛（GiST 可命中）+ ST_Intersects 精算。谁有对应索引谁走索引，
   这样对比才公平，也修好了原先用 geom && 导致 B-tree 完全失效的问题。
"""
from __future__ import annotations

import re
import statistics

import pandas as pd
from sqlalchemy import text

from src.common.db import get_engine

DEFAULT_ZONE_WKT = (
    "POLYGON((-91.5 29.0, -90.5 29.0, -90.5 30.0, -91.5 30.0, -91.5 29.0))"
)

# 标量 bbox + 空间 && 双粗筛 + 精算：B-tree 与 GiST 各自都能命中自己的部分
SQL_EXPLAIN = """
EXPLAIN (ANALYZE, BUFFERS)
WITH zone AS (
  SELECT ST_MakeValid(ST_GeomFromText(:zone_wkt, 4326)) AS geom
)
SELECT count(*)
FROM bench_tmp p, zone z
WHERE p.lon BETWEEN :min_lon AND :max_lon
  AND p.lat BETWEEN :min_lat AND :max_lat
  AND p.geom && z.geom
  AND ST_Intersects(p.geom, z.geom)
"""


def parse_wkt_bbox(zone_wkt: str):
    """从 POLYGON WKT 里解析出 (min_lon, max_lon, min_lat, max_lat)。"""
    nums = re.findall(r"-?\d+(?:\.\d+)?", zone_wkt)
    if len(nums) < 8:
        raise ValueError("WKT 坐标点不足，无法构成多边形")
    xs = [float(nums[i]) for i in range(0, len(nums), 2)]
    ys = [float(nums[i]) for i in range(1, len(nums), 2)]
    return min(xs), max(xs), min(ys), max(ys)


def _parse_plan(rows) -> tuple[float, str, int | None]:
    """从 EXPLAIN (ANALYZE, BUFFERS) 结果抠出耗时、算子、逻辑读页数。"""
    plan = "\n".join(str(row[0]) for row in rows)
    m = re.search(r"Execution Time:\s*([\d.]+)\s*ms", plan)
    if m is None:
        raise RuntimeError("执行计划里没找到 Execution Time")
    if "Index Scan" in plan or "Index Only Scan" in plan or "Bitmap" in plan:
        scan = "Index Scan"
    else:
        scan = "Seq Scan"
    # 取第一个 Buffers 行（执行阶段根节点汇总，位于 Planning 行之前）。
    # 临时表用 local buffer、正式表用 shared buffer，两者都要认。
    # hit= 与 read= 互不依赖：数据全在内存时只有 hit=，超出 temp_buffers
    # 时可能出现纯 read=，分别匹配再相加，缺任一也不返回 None（报告 P2）。
    m_buf = re.search(r"Buffers:\s+(?:shared|local)[^\n]*", plan)
    if m_buf:
        buf_line = m_buf.group(0)
        hit = re.search(r"\bhit=(\d+)", buf_line)
        read = re.search(r"\bread=(\d+)", buf_line)
        pages = (int(hit.group(1)) if hit else 0) + (int(read.group(1)) if read else 0)
    else:
        pages = None
    return float(m.group(1)), scan, pages


def measure_once(conn, params: dict) -> tuple[float, str, int | None]:
    """在当前连接跑一次 EXPLAIN ANALYZE，返回 (耗时ms, 算子, 逻辑读页数)。"""
    rows = conn.execute(text(SQL_EXPLAIN), params).fetchall()
    return _parse_plan(rows)


def measure_many(conn, params: dict, times: int = 5):
    """先热身一次丢弃，再测多次取中位数，规避单次抖动。"""
    measure_once(conn, params)
    results = [measure_once(conn, params) for _ in range(times)]
    ms = round(statistics.median([r[0] for r in results]), 3)
    return ms, results[-1][1], results[-1][2]


def benchmark(zone_wkt: str = DEFAULT_ZONE_WKT, times: int = 5) -> pd.DataFrame:
    """跑三档索引对比，返回对比表。

    全程在一个事务内的私有临时表上完成，事务结束临时表自动销毁，
    共享表 ais_points 的索引一个都不会被动到。
    """
    min_lon, max_lon, min_lat, max_lat = parse_wkt_bbox(zone_wkt)
    params = {
        "zone_wkt": zone_wkt,
        "min_lon": min_lon,
        "max_lon": max_lon,
        "min_lat": min_lat,
        "max_lat": max_lat,
    }
    rows: list[dict] = []

    with get_engine().begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS pg_temp.bench_tmp"))
        conn.execute(
            text(
                "CREATE TEMP TABLE bench_tmp ON COMMIT DROP AS "
                "SELECT mmsi, base_datetime, lon, lat, geom FROM ais_points"
            )
        )
        conn.execute(text("ANALYZE bench_tmp"))

        ms, scan, pages = measure_many(conn, params, times)
        rows.append({"索引": "无索引", "耗时ms": ms, "扫描方式": scan, "逻辑读页数": pages})

        conn.execute(text("CREATE INDEX idx_bench_tmp_lonlat ON bench_tmp (lon, lat)"))
        conn.execute(text("ANALYZE bench_tmp"))
        ms, scan, pages = measure_many(conn, params, times)
        rows.append({"索引": "B-tree", "耗时ms": ms, "扫描方式": scan, "逻辑读页数": pages})
        conn.execute(text("DROP INDEX idx_bench_tmp_lonlat"))

        conn.execute(
            text("CREATE INDEX idx_bench_tmp_gist ON bench_tmp USING GIST (geom)")
        )
        conn.execute(text("ANALYZE bench_tmp"))
        ms, scan, pages = measure_many(conn, params, times)
        rows.append({"索引": "GiST", "耗时ms": ms, "扫描方式": scan, "逻辑读页数": pages})

    return pd.DataFrame(rows)


if __name__ == "__main__":
    print(benchmark().to_string(index=False))
