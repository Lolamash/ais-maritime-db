"""索引对比实验（模块 B）：自动测无索引 / B-tree / GiST 三档。"""
from __future__ import annotations

import re
import statistics
import pandas as pd

from sqlalchemy import text
from src.common.db import get_engine, query_df

ZONE_WKT = "POLYGON((-91.5 29.0, -90.5 29.0, -90.5 30.0, -91.5 30.0, -91.5 29.0))"

SQL_EXPLAIN = """
EXPLAIN ANALYZE
WITH zone AS (
  SELECT ST_GeomFromText(:zone_wkt, 4326) AS geom
)
SELECT count(*)
FROM ais_points p, zone z
WHERE p.geom && z.geom
  AND ST_Intersects(p.geom, z.geom)
"""


def measure_once():
    """跑一次 EXPLAIN ANALYZE，返回 (耗时毫秒, 扫描方式)。"""
    plan = query_df(SQL_EXPLAIN, {"zone_wkt": ZONE_WKT})["QUERY PLAN"].tolist()
    text = "\n".join(str(row) for row in plan)
    m = re.search(r"Execution Time:\s*([\d.]+)\s*ms", text)
    if m is None:
        raise RuntimeError("执行计划里没找到 Execution Time")
    scan = "Index Scan" if "Index Scan" in text else "Seq Scan"
    return float(m.group(1)), scan

def exec_ddl(sql):
    """执行建索引/删索引这类写操作（query_df 只能读）。"""
    with get_engine().begin() as conn:
        conn.execute(text(sql))


def measure_many(times=5):
    """测多次取中位数，第一次热身丢弃。"""
    measure_once()
    results = [measure_once() for _ in range(times)]
    ms = [r[0] for r in results]
    scan = results[-1][1]
    return round(statistics.median(ms), 3), scan


def benchmark():
    """自动跑无索引 / B-tree / GiST 三档，返回对比表。"""
    rows = []

    exec_ddl("DROP INDEX IF EXISTS idx_ais_points_lonlat")
    exec_ddl("DROP INDEX IF EXISTS idx_ais_points_gist")
    ms, scan = measure_many()
    rows.append({"索引": "无索引", "耗时ms": ms, "扫描方式": scan})

    exec_ddl("CREATE INDEX idx_ais_points_lonlat ON ais_points (lon, lat)")
    ms, scan = measure_many()
    rows.append({"索引": "B-tree", "耗时ms": ms, "扫描方式": scan})
    exec_ddl("DROP INDEX idx_ais_points_lonlat")

    exec_ddl("CREATE INDEX idx_ais_points_gist ON ais_points USING GIST (geom)")
    ms, scan = measure_many()
    rows.append({"索引": "GiST", "耗时ms": ms, "扫描方式": scan})
    exec_ddl("DROP INDEX idx_ais_points_gist")

    return pd.DataFrame(rows)


if __name__ == "__main__":
    print(benchmark())
