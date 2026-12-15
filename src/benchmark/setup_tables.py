"""构建与维护同学 D 专属的隔离实验镜像表（bench_*），绝不污染共享业务表。"""

from __future__ import annotations

import argparse
import json
import os
import socket
import time
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from src.benchmark.models import INDEX_PROFILES
from src.common.db import get_database_url, get_engine

BENCH_META_TABLE = "bench_index_meta"


def probe_postgres_tcp(timeout: float = 1.5) -> tuple[bool, str]:
    """快速探测 PostgreSQL TCP 端口是否可达，避免离线/防火墙丢包时长时间阻塞页面。"""
    host = os.getenv("PGHOST", "localhost")
    port = int(os.getenv("PGPORT", "5432"))
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, ""
    except OSError as exc:
        return False, f"无法连接 PostgreSQL ({host}:{port})：{exc}"

BENCH_POINT_TABLES: tuple[str, ...] = tuple(item["table"] for item in INDEX_PROFILES)
BENCH_SEGMENT_TABLES: tuple[str, ...] = (
    "bench_seg_fixed_gist",
    "bench_seg_adaptive_gist",
)
ALL_BENCH_TABLES: tuple[str, ...] = BENCH_POINT_TABLES + BENCH_SEGMENT_TABLES


@dataclass(frozen=True)
class BenchTableStatus:
    """实验镜像表就绪状态快照。"""

    source_points: int
    source_fixed_segments: int
    source_adaptive_segments: int
    bench_points_rows: int
    ready_point_tables: tuple[str, ...]
    ready_segment_tables: tuple[str, ...]
    meta_rows: tuple[dict[str, Any], ...]

    @property
    def points_ready(self) -> bool:
        return len(self.ready_point_tables) == len(BENCH_POINT_TABLES) and self.bench_points_rows > 0

    @property
    def segments_ready(self) -> bool:
        return len(self.ready_segment_tables) == len(BENCH_SEGMENT_TABLES)

    @property
    def in_sync_with_source(self) -> bool:
        return self.points_ready and self.bench_points_rows == self.source_points

    @property
    def brin_pages_per_range(self) -> int | None:
        meta_by_tbl = {str(r.get("table_name")): r for r in self.meta_rows}
        for tbl in ("bench_pts_brin_clustered", "bench_pts_brin_raw"):
            val = meta_by_tbl.get(tbl, {}).get("pages_per_range")
            if val is not None:
                return int(val)
        return None


def _ensure_meta_table(conn) -> None:
    conn.execute(
        text(
            f"""
            CREATE TABLE IF NOT EXISTS {BENCH_META_TABLE} (
                table_name      TEXT PRIMARY KEY,
                index_key       TEXT NOT NULL,
                index_name      TEXT NOT NULL,
                row_count       BIGINT NOT NULL,
                table_bytes     BIGINT NOT NULL,
                index_bytes     BIGINT NOT NULL,
                build_ms        DOUBLE PRECISION NOT NULL,
                pages_per_range INTEGER,
                created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    )


def _record_meta(
    conn,
    *,
    table_name: str,
    index_key: str,
    index_name: str,
    build_ms: float,
    pages_per_range: int | None = None,
) -> dict[str, Any]:
    stats = conn.execute(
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

    conn.execute(
        text(
            f"""
            INSERT INTO {BENCH_META_TABLE}
                (table_name, index_key, index_name, row_count, table_bytes, index_bytes, build_ms, pages_per_range, created_at)
            VALUES
                (:table_name, :index_key, :index_name, :row_count, :table_bytes, :index_bytes, :build_ms, :pages_per_range, now())
            ON CONFLICT (table_name) DO UPDATE SET
                index_key = EXCLUDED.index_key,
                index_name = EXCLUDED.index_name,
                row_count = EXCLUDED.row_count,
                table_bytes = EXCLUDED.table_bytes,
                index_bytes = EXCLUDED.index_bytes,
                build_ms = EXCLUDED.build_ms,
                pages_per_range = EXCLUDED.pages_per_range,
                created_at = now()
            """
        ),
        {
            "table_name": table_name,
            "index_key": index_key,
            "index_name": index_name,
            "row_count": int(stats["row_count"]),
            "table_bytes": int(stats["table_bytes"]),
            "index_bytes": int(stats["index_bytes"]),
            "build_ms": round(float(build_ms), 2),
            "pages_per_range": pages_per_range,
        },
    )
    return {
        "table_name": table_name,
        "index_key": index_key,
        "index_name": index_name,
        "row_count": int(stats["row_count"]),
        "table_bytes": int(stats["table_bytes"]),
        "index_bytes": int(stats["index_bytes"]),
        "build_ms": round(float(build_ms), 2),
        "pages_per_range": pages_per_range,
    }


def get_benchmark_tables_status(engine: Engine | None = None) -> BenchTableStatus:
    """检查源业务表和 bench_* 镜像表的当前状态。"""
    eng = engine or get_engine()
    with eng.connect() as conn:
        src_pts = int(conn.execute(text("SELECT count(*) FROM ais_points")).scalar() or 0)
        src_fixed = int(conn.execute(text("SELECT count(*) FROM ais_segments_fixed")).scalar() or 0)
        src_adapt = int(conn.execute(text("SELECT count(*) FROM ais_segments_adaptive")).scalar() or 0)

        existing = {
            row[0]
            for row in conn.execute(
                text(
                    """
                    SELECT tablename
                    FROM pg_tables
                    WHERE schemaname = 'public' AND tablename LIKE 'bench_%'
                    """
                )
            ).all()
        }

        ready_pts = tuple(tbl for tbl in BENCH_POINT_TABLES if tbl in existing)
        ready_segs = tuple(tbl for tbl in BENCH_SEGMENT_TABLES if tbl in existing)

        bench_rows = 0
        if "bench_pts_noidx" in existing:
            bench_rows = int(conn.execute(text("SELECT count(*) FROM bench_pts_noidx")).scalar() or 0)

        meta_rows: list[dict[str, Any]] = []
        if BENCH_META_TABLE in existing:
            rows = conn.execute(
                text(
                    f"""
                    SELECT table_name, index_key, index_name, row_count,
                           table_bytes, index_bytes, build_ms, pages_per_range,
                           created_at::text AS created_at
                    FROM {BENCH_META_TABLE}
                    ORDER BY table_name
                    """
                )
            ).mappings().all()
            meta_rows = [dict(r) for r in rows]

    return BenchTableStatus(
        source_points=src_pts,
        source_fixed_segments=src_fixed,
        source_adaptive_segments=src_adapt,
        bench_points_rows=bench_rows,
        ready_point_tables=ready_pts,
        ready_segment_tables=ready_segs,
        meta_rows=tuple(meta_rows),
    )


def load_index_meta_map(engine: Engine | None = None) -> dict[str, dict[str, Any]]:
    """返回 {table_name: meta_dict} 映射，若元表不存在则返回空字典。"""
    eng = engine or get_engine()
    with eng.connect() as conn:
        exists = conn.execute(
            text("SELECT to_regclass(:tbl) IS NOT NULL"), {"tbl": f"public.{BENCH_META_TABLE}"}
        ).scalar()
        if not exists:
            return {}
        rows = conn.execute(
            text(
                f"""
                SELECT table_name, index_key, index_name, row_count,
                       table_bytes, index_bytes, build_ms, pages_per_range
                FROM {BENCH_META_TABLE}
                """
            )
        ).mappings().all()
        return {str(r["table_name"]): dict(r) for r in rows}


def collect_dataset_metadata(engine: Engine | None = None) -> dict[str, Any]:
    """采集当前库的版本、数据规模、时空跨度与 BRIN 参数元数据（供报告与快照导出共用）。"""
    eng = engine or get_engine()
    with eng.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT
                    version() AS pg_version,
                    PostGIS_Version() AS postgis_version,
                    count(*)::bigint AS total_points,
                    count(DISTINCT mmsi)::bigint AS distinct_vessels,
                    min(base_datetime)::text AS first_observed_at,
                    max(base_datetime)::text AS last_observed_at,
                    round(min(lon)::numeric, 4)::double precision AS lon_min,
                    round(max(lon)::numeric, 4)::double precision AS lon_max,
                    round(min(lat)::numeric, 4)::double precision AS lat_min,
                    round(max(lat)::numeric, 4)::double precision AS lat_max
                FROM ais_points
                """
            )
        ).mappings().one()
    meta_map = load_index_meta_map(eng)
    brin_ppr: int | None = None
    for tbl in ("bench_pts_brin_clustered", "bench_pts_brin_raw"):
        val = meta_map.get(tbl, {}).get("pages_per_range")
        if val is not None:
            brin_ppr = int(val)
            break
    return {
        "source_publisher": "NOAA / BOEM MarineCadastre",
        "source_url": "https://coast.noaa.gov/htdata/CMSP/AISDataHandler/2023/AIS_2023_01_01.zip",
        "cache_note": "热身 1 次后取 5 次中位数，访问页数为 Shared Hit + Shared Read（8KB/页）",
        "brin_pages_per_range": brin_ppr,
        **dict(row),
    }


def setup_benchmark_tables(
    *,
    engine: Engine | None = None,
    max_rows: int | None = None,
    pages_per_range: int = 64,
    include_segments: bool = True,
    progress_cb: Callable[[float, str], None] | None = None,
) -> list[dict[str, Any]]:
    """从 ais_points / ais_segments_* 派生全套隔离实验镜像表并建好索引。

    每张镜像表与对应索引均在独立事务中提交，避免百万行构建中途异常时整批回滚。
    """
    eng = engine or get_engine()
    pages_per_range = max(int(pages_per_range), 1)
    limit_sql = f"LIMIT {int(max_rows)}" if max_rows and int(max_rows) > 0 else ""

    def _notify(ratio: float, msg: str) -> None:
        if progress_cb is not None:
            progress_cb(min(max(ratio, 0.0), 1.0), msg)

    records: list[dict[str, Any]] = []

    with eng.begin() as conn:
        src_count = int(conn.execute(text("SELECT count(*) FROM ais_points")).scalar() or 0)
        if src_count == 0:
            raise RuntimeError("ais_points 表为空，请先运行 scripts/ingest_ais.py 导入数据。")
        _ensure_meta_table(conn)

    # 1. 基线无索引窄表（严格按时间顺序落盘，还原真实流式写入物理序）
    _notify(0.08, "1/9 构建基线无索引点表 bench_pts_noidx...")
    with eng.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS bench_pts_noidx"))
        conn.execute(
            text(
                f"""
                CREATE TABLE bench_pts_noidx AS
                SELECT
                    id,
                    mmsi,
                    base_datetime,
                    lon,
                    lat,
                    geom,
                    COALESCE(geohash, ST_GeoHash(geom, 8)) AS geohash
                FROM ais_points
                ORDER BY base_datetime, id
                {limit_sql}
                """
            )
        )
        conn.execute(text("ANALYZE bench_pts_noidx"))
        records.append(
            _record_meta(
                conn,
                table_name="bench_pts_noidx",
                index_key="noidx",
                index_name="",
                build_ms=0.0,
            )
        )

    # 2~6. 其余 5 张非聚簇点表（从 bench_pts_noidx 原序克隆，每表独立提交）
    unclustered_specs = [
        (
            0.20,
            "2/9 构建复合 B-tree (lon, lat) 实验表...",
            "bench_pts_btree",
            "btree",
            "idx_bench_pts_btree",
            "CREATE INDEX idx_bench_pts_btree ON bench_pts_btree (lon, lat)",
            None,
        ),
        (
            0.32,
            "3/9 构建 Z-Curve Geohash B-tree 实验表...",
            "bench_pts_geohash",
            "geohash",
            "idx_bench_pts_geohash",
            'CREATE INDEX idx_bench_pts_geohash ON bench_pts_geohash (geohash COLLATE "C")',
            None,
        ),
        (
            0.46,
            "4/9 构建 GiST (R-Tree) 实验表...",
            "bench_pts_gist",
            "gist",
            "idx_bench_pts_gist",
            "CREATE INDEX idx_bench_pts_gist ON bench_pts_gist USING GIST (geom)",
            None,
        ),
        (
            0.60,
            "5/9 构建 SP-GiST (4D 空间划分树) 实验表...",
            "bench_pts_spgist",
            "spgist",
            "idx_bench_pts_spgist",
            "CREATE INDEX idx_bench_pts_spgist ON bench_pts_spgist USING SPGIST (geom)",
            None,
        ),
        (
            0.70,
            f"6/9 构建未聚簇 BRIN (pages_per_range={pages_per_range}) 实验表...",
            "bench_pts_brin_raw",
            "brin_raw",
            "idx_bench_pts_brin_raw",
            f"CREATE INDEX idx_bench_pts_brin_raw ON bench_pts_brin_raw USING BRIN (geom) WITH (pages_per_range = {pages_per_range})",
            pages_per_range,
        ),
    ]

    for prog, msg, tbl, idx_key, idx_name, ddl, ppr in unclustered_specs:
        _notify(prog, msg)
        with eng.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {tbl}"))
            conn.execute(text(f"CREATE TABLE {tbl} AS SELECT * FROM bench_pts_noidx"))
            t0 = time.perf_counter()
            conn.execute(text(ddl))
            build_ms = (time.perf_counter() - t0) * 1000.0
            conn.execute(text(f"ANALYZE {tbl}"))
            records.append(
                _record_meta(
                    conn,
                    table_name=tbl,
                    index_key=idx_key,
                    index_name=idx_name,
                    build_ms=build_ms,
                    pages_per_range=ppr,
                )
            )

    # 7. Geohash 空间聚簇 BRIN（物理按 Z-Curve 排序落盘，独立提交）
    _notify(0.80, f"7/9 构建空间聚簇 BRIN (ORDER BY geohash, pages_per_range={pages_per_range})...")
    with eng.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS bench_pts_brin_clustered"))
        conn.execute(
            text(
                """
                CREATE TABLE bench_pts_brin_clustered AS
                SELECT *
                FROM bench_pts_noidx
                ORDER BY geohash COLLATE "C", base_datetime, id
                """
            )
        )
        t0 = time.perf_counter()
        conn.execute(
            text(
                f"""
                CREATE INDEX idx_bench_pts_brin_clustered
                ON bench_pts_brin_clustered
                USING BRIN (geom)
                WITH (pages_per_range = {pages_per_range})
                """
            )
        )
        build_ms = (time.perf_counter() - t0) * 1000.0
        conn.execute(text("ANALYZE bench_pts_brin_clustered"))
        records.append(
            _record_meta(
                conn,
                table_name="bench_pts_brin_clustered",
                index_key="brin_clustered",
                index_name="idx_bench_pts_brin_clustered",
                build_ms=build_ms,
                pages_per_range=pages_per_range,
            )
        )

    # 8~9. 轨迹段实验镜像表（每表独立提交，用于实验一：散点 vs 固定分段 vs 自适应分段）
    if include_segments:
        seg_specs = [
            (
                0.88,
                "8/9 构建固定轨迹段 GiST 实验表 bench_seg_fixed_gist...",
                "ais_segments_fixed",
                "bench_seg_fixed_gist",
                "seg_fixed",
                "idx_bench_seg_fixed_gist",
            ),
            (
                0.95,
                "9/9 构建自适应轨迹段 GiST 实验表 bench_seg_adaptive_gist...",
                "ais_segments_adaptive",
                "bench_seg_adaptive_gist",
                "seg_adaptive",
                "idx_bench_seg_adaptive_gist",
            ),
        ]
        for prog, msg, src_tbl, dst_tbl, idx_key, idx_name in seg_specs:
            with eng.begin() as conn:
                seg_cnt = int(conn.execute(text(f"SELECT count(*) FROM {src_tbl}")).scalar() or 0)
                if seg_cnt <= 0:
                    continue
                _notify(prog, msg)
                conn.execute(text(f"DROP TABLE IF EXISTS {dst_tbl}"))
                conn.execute(
                    text(
                        f"""
                        CREATE TABLE {dst_tbl} AS
                        SELECT seg_id, mmsi, start_time, end_time, point_count, geom
                        FROM {src_tbl}
                        """
                    )
                )
                t0 = time.perf_counter()
                conn.execute(text(f"CREATE INDEX {idx_name} ON {dst_tbl} USING GIST (geom)"))
                build_ms = (time.perf_counter() - t0) * 1000.0
                conn.execute(text(f"ANALYZE {dst_tbl}"))
                records.append(
                    _record_meta(
                        conn,
                        table_name=dst_tbl,
                        index_key=idx_key,
                        index_name=idx_name,
                        build_ms=build_ms,
                    )
                )

    _notify(1.0, "实验镜像表初始化完成。")
    return records


def drop_benchmark_tables(engine: Engine | None = None) -> None:
    """清理全部由同学 D 创建的 bench_* 实验表与元表。"""
    eng = engine or get_engine()
    with eng.begin() as conn:
        for tbl in ALL_BENCH_TABLES + ("bench_write_target", BENCH_META_TABLE):
            conn.execute(text(f"DROP TABLE IF EXISTS {tbl}"))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-rows", type=int, default=None, help="最多截取前 N 行 ais_points 建实验表")
    parser.add_argument("--pages-per-range", type=int, default=64, help="BRIN 索引的 pages_per_range 参数（默认 64）")
    parser.add_argument("--no-segments", action="store_true", help="跳过轨迹段镜像表构建")
    parser.add_argument("--drop", action="store_true", help="删除全部 bench_* 实验表")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    engine = create_engine(get_database_url(), future=True)
    try:
        if args.drop:
            drop_benchmark_tables(engine)
            print("Dropped all bench_* tables.")
            return
        records = setup_benchmark_tables(
            engine=engine,
            max_rows=args.max_rows,
            pages_per_range=args.pages_per_range,
            include_segments=not args.no_segments,
        )
        print(json.dumps(records, ensure_ascii=False, indent=2))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
