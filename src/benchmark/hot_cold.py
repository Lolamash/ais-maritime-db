"""冷热分离架构（Hot/Cold Tiering）本地可运行原型与传统单表端到端对比压测。

完全隔离于 `bench_hc_*` 实验表，零修改 A/B/C 共享业务表与清洗分段代码。

对照设计：
1. 传统单表方案（Monolithic Single Table + GiST + B-tree）：
   - 历史 ~85% 船位与实时 ~15% 写入混存在同一张大散点表；
   - 过期数据清理依赖 `DELETE`（触发索引维护、WAL 写放大与死元组膨胀）。
2. 冷热分离架构（Hot/Cold Tiering）：
   - 热层（`bench_hc_hot`）：PostgreSQL 原生声明式时间范围分区 `PARTITION BY RANGE (base_datetime)` +
     时间 BRIN（`pages_per_range = 64`），无沉重空间树索引，专注承接高频并发写入；
   - 冷层（`bench_hc_cold`）：自适应 `LineStringM` 轨迹段 + GiST 空间索引，专注历史大跨度空间查询；
   - 透明联合查询：利用 PostgreSQL 分区裁剪（Partition Pruning）联合检索冷表 GiST 与当前热分区；
   - 过期热分区归档清理：`ALTER TABLE ... DETACH PARTITION` + `DROP TABLE`，毫秒级零膨胀释放空间。
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.benchmark.explain import measure_query_median
from src.benchmark.geohash_cover import _parse_wkt_bbox
from src.benchmark.index_bench import discover_query_scenarios, normalize_polygon_wkt
from src.benchmark.write_bench import (
    _current_wal_lsn,
    _psycopg_dsn,
    _serialize_batch_to_copy_bytes,
    _wal_diff_bytes,
)
from src.common.db import get_database_url, get_engine

HC_MONO_TABLE = "bench_hc_mono"
HC_HOT_TABLE = "bench_hc_hot"
HC_HOT_RETIRE_PART = "bench_hc_hot_retire"
HC_HOT_LIVE_PART = "bench_hc_hot_live"
HC_COLD_TABLE = "bench_hc_cold"

ALL_HC_TABLES: tuple[str, ...] = (
    HC_MONO_TABLE,
    HC_HOT_RETIRE_PART,
    HC_HOT_LIVE_PART,
    HC_HOT_TABLE,
    HC_COLD_TABLE,
)


@dataclass(frozen=True)
class HotColdBenchConfig:
    """冷热分离端到端对比压测参数配置（严格按真实业务时间窗口切分，非百分比）。"""

    hot_window_minutes: int = 15
    retire_window_minutes: int = 30
    concurrency: int = 8
    batch_size: int = 2_000
    synchronous_commit: bool = False
    brin_pages_per_range: int = 64
    query_repeats: int = 5
    query_warmup: int = 1
    cleanup_after: bool = True


@dataclass(frozen=True)
class HotColdCompareRow:
    """单个架构方案（传统单表 vs 冷热分离）的端到端综合实测指标。"""

    arch_key: str
    label: str
    cold_rows: int
    hot_live_rows: int
    retire_rows: int
    write_elapsed_sec: float
    write_throughput_rps: float
    write_p50_ms: float
    write_p95_ms: float
    write_wal_bytes: int
    query_median_ms: float
    query_buffer_blocks: int
    query_distinct_vessels: int
    total_storage_bytes: int
    retire_elapsed_ms: float
    retire_wal_bytes: int
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_hot_partition_ddls(
    *,
    t_min: datetime,
    retire_ts: datetime,
    cutoff_ts: datetime,
    brin_pages_per_range: int = 64,
) -> list[str]:
    """生成 PostgreSQL 原生时间范围分区热表与子分区的建表 DDL（纯函数，便于单测验证）。"""
    ppr = max(int(brin_pages_per_range), 1)
    # 确保两个分区范围严格互不重叠且完整覆盖目标区间
    retire_lo = (t_min - timedelta(seconds=1)).isoformat()
    retire_hi = retire_ts.isoformat()
    live_lo = cutoff_ts.isoformat()
    if retire_ts > cutoff_ts:
        retire_hi = cutoff_ts.isoformat()
    return [
        f"""
        CREATE TABLE {HC_HOT_TABLE} (
            id            BIGSERIAL,
            mmsi          BIGINT NOT NULL,
            base_datetime TIMESTAMPTZ NOT NULL,
            lon           DOUBLE PRECISION NOT NULL,
            lat           DOUBLE PRECISION NOT NULL,
            sog           REAL,
            cog           REAL,
            geom          GEOMETRY(Point, 4326) NOT NULL,
            geohash       TEXT
        ) PARTITION BY RANGE (base_datetime)
        """,
        f"""
        CREATE TABLE {HC_HOT_RETIRE_PART} PARTITION OF {HC_HOT_TABLE}
        FOR VALUES FROM ('{retire_lo}') TO ('{retire_hi}')
        """,
        f"""
        CREATE TABLE {HC_HOT_LIVE_PART} PARTITION OF {HC_HOT_TABLE}
        FOR VALUES FROM ('{live_lo}') TO (MAXVALUE)
        """,
        f"""
        CREATE INDEX idx_hc_hot_brin_time
        ON {HC_HOT_TABLE} USING BRIN (base_datetime)
        WITH (pages_per_range = {ppr})
        """,
    ]


def build_unified_hot_cold_query_sql() -> str:
    """生成冷热分离透明联合围栏查询 SQL。

    热分区查询优化（零写入开销）：
    1. `base_datetime >= :cutoff_ts` 触发 PostgreSQL 原生分区裁剪（跳过过期热分区）；
    2. 先用原生 8 字节浮点列 `lon/lat BETWEEN` 做标量外接框粗筛，避免对 96% 圈外点
       反序列化 PostGIS `geom` 几何头，在不建任何空间索引的前提下显著加速热分区扫描；
    3. 再对极少数通过粗筛的候选点执行精确 `ST_Intersects`。
    """
    return f"""
    SELECT count(DISTINCT mmsi) AS distinct_vessels
    FROM (
        SELECT mmsi
        FROM {HC_COLD_TABLE}
        WHERE geom && ST_GeomFromText(:zone_wkt, 4326)
          AND ST_Intersects(geom, ST_GeomFromText(:zone_wkt, 4326))
        UNION ALL
        SELECT mmsi
        FROM {HC_HOT_TABLE}
        WHERE base_datetime >= :cutoff_ts
          AND lon BETWEEN :xmin AND :xmax
          AND lat BETWEEN :ymin AND :ymax
          AND ST_Intersects(geom, ST_GeomFromText(:zone_wkt, 4326))
    ) unified
    """


def build_unified_hot_cold_query_params(
    zone_wkt: str,
    cutoff_ts: datetime,
) -> dict[str, Any]:
    """为冷热透明联合查询构造绑定参数（含微小 epsilon 防止浮点边界漏检）。"""
    norm_wkt = normalize_polygon_wkt(zone_wkt)
    min_lon, min_lat, max_lon, max_lat = _parse_wkt_bbox(norm_wkt)
    eps = 1e-7
    return {
        "zone_wkt": norm_wkt,
        "cutoff_ts": cutoff_ts,
        "xmin": min_lon - eps,
        "xmax": max_lon + eps,
        "ymin": min_lat - eps,
        "ymax": max_lat + eps,
    }


def _measure_with_no_parallel_overhead(
    conn,
    sql: str,
    params: dict[str, Any],
    *,
    repeats: int,
    warmup: int,
):
    """在单连接内关闭小表误触发的并行工作进程启动开销（对单表与冷热双边保持严格一致）。"""
    prev = str(conn.execute(text("SHOW max_parallel_workers_per_gather")).scalar() or "2")
    try:
        conn.execute(text("SET max_parallel_workers_per_gather = 0"))
        return measure_query_median(conn, sql, params, repeats=repeats, warmup=warmup)
    finally:
        conn.execute(text(f"SET max_parallel_workers_per_gather = {prev}"))


def build_monolithic_query_sql() -> str:
    """生成传统单表对照围栏查询 SQL。"""
    return f"""
    SELECT count(DISTINCT mmsi) AS distinct_vessels
    FROM {HC_MONO_TABLE}
    WHERE geom && ST_GeomFromText(:zone_wkt, 4326)
      AND ST_Intersects(geom, ST_GeomFromText(:zone_wkt, 4326))
    """


def drop_hot_cold_tables(engine: Engine | None = None) -> None:
    """清理全部由冷热分离实验创建的 bench_hc_* 隔离表。"""
    eng = engine or get_engine()
    with eng.begin() as conn:
        for tbl in ALL_HC_TABLES:
            conn.execute(text(f"DROP TABLE IF EXISTS {tbl} CASCADE"))


def _prepare_hot_copy_payloads(
    rows: list[tuple],
    *,
    concurrency: int,
    batch_size: int,
) -> list[list[bytes]]:
    """将真实热窗口船位按线程切分并预编码为 COPY TSV 字节块（剥离 Python GIL 干扰）。"""
    n = len(rows)
    if n == 0:
        return []
    workers = max(1, min(int(concurrency), n))
    bs = max(1, int(batch_size))
    per_worker = [n // workers] * workers
    for i in range(n % workers):
        per_worker[i] += 1

    payloads: list[list[bytes]] = []
    offset = 0
    for count in per_worker:
        chunk = rows[offset : offset + count]
        offset += count
        w_batches: list[bytes] = []
        for start in range(0, len(chunk), bs):
            w_batches.append(_serialize_batch_to_copy_bytes(chunk[start : start + bs]))
        if w_batches:
            payloads.append(w_batches)
    return payloads


def _run_copy_worker(
    dsn: str,
    target_table: str,
    payload_batches: list[bytes],
    synchronous_commit: bool,
    start_barrier: threading.Barrier | None,
) -> tuple[list[float], float, float]:
    import psycopg

    copy_sql = (
        f"COPY {target_table} "
        "(mmsi, base_datetime, lon, lat, sog, cog, geom, geohash) FROM STDIN"
    )
    sync_val = "on" if synchronous_commit else "off"
    latencies_ms: list[float] = []

    try:
        with psycopg.connect(dsn, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SET synchronous_commit = {sync_val}")
                conn.commit()
                if start_barrier is not None:
                    start_barrier.wait(timeout=30.0)
                w_start = time.perf_counter()
                for batch_bytes in payload_batches:
                    t0 = time.perf_counter()
                    with cur.copy(copy_sql) as copy:
                        copy.write(batch_bytes)
                    conn.commit()
                    latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                w_end = time.perf_counter()
    except Exception:
        if start_barrier is not None:
            start_barrier.abort()
        raise
    return latencies_ms, w_start, w_end


def _run_parallel_write(
    engine: Engine,
    dsn: str,
    target_table: str,
    worker_payloads: list[list[bytes]],
    total_rows: int,
    synchronous_commit: bool,
) -> tuple[float, float, float, float, int]:
    """在目标表上执行 Barrier 同步起跑的并发批量 COPY，返回 (elapsed_s, rps, p50_ms, p95_ms, wal_bytes)。"""
    with engine.connect() as conn:
        start_lsn = _current_wal_lsn(conn)

    active = len(worker_payloads)
    barrier = threading.Barrier(active) if active > 1 else None
    all_lats: list[float] = []
    starts: list[float] = []
    ends: list[float] = []

    with ThreadPoolExecutor(max_workers=max(active, 1)) as pool:
        futs = [
            pool.submit(_run_copy_worker, dsn, target_table, p, synchronous_commit, barrier)
            for p in worker_payloads
        ]
        for fut in futs:
            lats, ws, we = fut.result()
            all_lats.extend(lats)
            starts.append(ws)
            ends.append(we)

    elapsed_sec = max((max(ends) - min(starts)) if starts else 0.0, 1e-6)
    with engine.connect() as conn:
        end_lsn = _current_wal_lsn(conn)
        wal_bytes = _wal_diff_bytes(conn, start_lsn, end_lsn)

    arr = np.array(all_lats, dtype=float) if all_lats else np.array([0.0])
    return (
        round(elapsed_sec, 3),
        round(total_rows / elapsed_sec, 1),
        round(float(np.percentile(arr, 50)), 2),
        round(float(np.percentile(arr, 95)), 2),
        wal_bytes,
    )


def run_hot_cold_benchmark(
    zone_wkt: str | None = None,
    *,
    config: HotColdBenchConfig | None = None,
    engine: Engine | None = None,
    progress_cb: Callable[[float, str], None] | None = None,
) -> dict[str, Any]:
    """在真实 ais_points / ais_segments_adaptive 上端到端对比「传统单表」vs「冷热分离架构」。"""
    cfg = config or HotColdBenchConfig()
    eng = engine or get_engine()
    dsn = _psycopg_dsn(get_database_url())

    def _notify(ratio: float, msg: str) -> None:
        if progress_cb is not None:
            progress_cb(min(max(ratio, 0.0), 1.0), msg)

    _notify(0.05, "探测真实活跃流时钟与港口热点围栏...")
    with eng.connect() as conn:
        total_pts = int(conn.execute(text("SELECT count(*) FROM ais_points")).scalar() or 0)
        seg_cnt = int(conn.execute(text("SELECT count(*) FROM ais_segments_adaptive")).scalar() or 0)
        if total_pts < 100 or seg_cnt == 0:
            raise RuntimeError(
                "需先导入 ais_points 并运行 scripts/build_segments.py 生成 ais_segments_adaptive。"
            )

        bounds = conn.execute(
            text(
                """
                SELECT
                    min(base_datetime) AS t_min,
                    max(base_datetime) AS t_max,
                    percentile_disc(0.999) WITHIN GROUP (ORDER BY base_datetime) AS stream_now
                FROM ais_points
                """
            )
        ).mappings().one()
        t_min: datetime = bounds["t_min"]
        t_max: datetime = bounds["t_max"]
        stream_now: datetime = bounds["stream_now"]

        hot_mins = max(int(cfg.hot_window_minutes), 1)
        retire_mins = max(int(cfg.retire_window_minutes), 1)
        cutoff_ts = max(t_min + timedelta(minutes=1), stream_now - timedelta(minutes=hot_mins))
        retire_ts = min(cutoff_ts, t_min + timedelta(minutes=retire_mins))

        # 拉取真实热窗口数据作为两套架构完全一致的并发写入载荷
        hot_rows_raw = conn.execute(
            text(
                """
                SELECT
                    mmsi,
                    base_datetime,
                    lon,
                    lat,
                    COALESCE(sog, 0.0) AS sog,
                    COALESCE(cog, 0.0) AS cog,
                    COALESCE(geohash, ST_GeoHash(geom, 8)) AS geohash
                FROM ais_points
                WHERE base_datetime >= :cutoff_ts
                ORDER BY base_datetime, id
                """
            ),
            {"cutoff_ts": cutoff_ts},
        ).all()

    hot_rows = [
        (int(r[0]), r[1], float(r[2]), float(r[3]), float(r[4]), float(r[5]), str(r[6]))
        for r in hot_rows_raw
    ]
    hot_live_count = len(hot_rows)
    worker_payloads = _prepare_hot_copy_payloads(
        hot_rows, concurrency=cfg.concurrency, batch_size=cfg.batch_size
    )

    if zone_wkt:
        norm_wkt = normalize_polygon_wkt(zone_wkt)
        scenario_name = "自定义/指定围栏"
    else:
        scenarios = discover_query_scenarios(engine=eng)
        port_sc = next((s for s in scenarios if s.key == "port_dense"), scenarios[0])
        norm_wkt = normalize_polygon_wkt(port_sc.wkt)
        scenario_name = port_sc.name

    try:
        drop_hot_cold_tables(eng)

        # ── 1. 传统单表方案（Monolithic Single Table + GiST + B-tree）────────
        _notify(0.18, "1/4 构建传统单表对照组（载入历史 ~85% 散点并建 GiST + 时间索引）...")
        with eng.begin() as conn:
            conn.execute(
                text(
                    f"""
                    CREATE TABLE {HC_MONO_TABLE} (
                        id            BIGSERIAL PRIMARY KEY,
                        mmsi          BIGINT NOT NULL,
                        base_datetime TIMESTAMPTZ NOT NULL,
                        lon           DOUBLE PRECISION NOT NULL,
                        lat           DOUBLE PRECISION NOT NULL,
                        sog           REAL,
                        cog           REAL,
                        geom          GEOMETRY(Point, 4326) NOT NULL,
                        geohash       TEXT
                    )
                    """
                )
            )
            conn.execute(
                text(
                    f"""
                    INSERT INTO {HC_MONO_TABLE}
                        (mmsi, base_datetime, lon, lat, sog, cog, geom, geohash)
                    SELECT
                        mmsi, base_datetime, lon, lat, sog, cog, geom,
                        COALESCE(geohash, ST_GeoHash(geom, 8))
                    FROM ais_points
                    WHERE base_datetime < :cutoff_ts
                    ORDER BY base_datetime, id
                    """
                ),
                {"cutoff_ts": cutoff_ts},
            )
            mono_hist_rows = int(conn.execute(text(f"SELECT count(*) FROM {HC_MONO_TABLE}")).scalar() or 0)
            conn.execute(text(f"CREATE INDEX idx_hc_mono_gist ON {HC_MONO_TABLE} USING GIST (geom)"))
            conn.execute(text(f"CREATE INDEX idx_hc_mono_time ON {HC_MONO_TABLE} (base_datetime)"))
            conn.execute(text(f"ANALYZE {HC_MONO_TABLE}"))

        _notify(0.35, f"2/4 传统单表并发写入压测（8 线程写入 {hot_live_count:,} 条实时船位）...")
        m_w_sec, m_w_rps, m_p50, m_p95, m_w_wal = _run_parallel_write(
            eng, dsn, HC_MONO_TABLE, worker_payloads, hot_live_count, cfg.synchronous_commit
        )

        with eng.begin() as conn:
            conn.execute(text(f"ANALYZE {HC_MONO_TABLE}"))

        with eng.connect() as conn:
            mono_sql = build_monolithic_query_sql()
            mono_vessels = int(
                conn.execute(text(mono_sql), {"zone_wkt": norm_wkt}).scalar() or 0
            )
            m_q_ms, _, _, m_exp = _measure_with_no_parallel_overhead(
                conn,
                mono_sql,
                {"zone_wkt": norm_wkt},
                repeats=cfg.query_repeats,
                warmup=cfg.query_warmup,
            )
            m_total_bytes = int(
                conn.execute(text(f"SELECT pg_total_relation_size('{HC_MONO_TABLE}')::bigint")).scalar()
                or 0
            )

        # 传统单表清理最老 ~15% 数据（DELETE）
        with eng.connect() as conn:
            lsn0 = _current_wal_lsn(conn)
        t_del0 = time.perf_counter()
        with eng.begin() as conn:
            del_res = conn.execute(
                text(f"DELETE FROM {HC_MONO_TABLE} WHERE base_datetime < :retire_ts"),
                {"retire_ts": retire_ts},
            )
            mono_retired_rows = int(del_res.rowcount or 0)
        m_retire_ms = round((time.perf_counter() - t_del0) * 1000.0, 2)
        with eng.connect() as conn:
            lsn1 = _current_wal_lsn(conn)
            m_retire_wal = _wal_diff_bytes(conn, lsn0, lsn1)

        # ── 2. 冷热分离架构（Hot Partitioned BRIN + Cold Adaptive Segments GiST）─
        _notify(0.60, "3/4 构建冷热分离架构（原生时间分区热表 BRIN + 自适应轨迹段冷表 GiST）...")
        with eng.begin() as conn:
            for ddl in build_hot_partition_ddls(
                t_min=t_min,
                retire_ts=retire_ts,
                cutoff_ts=cutoff_ts,
                brin_pages_per_range=cfg.brin_pages_per_range,
            ):
                conn.execute(text(ddl))

            # 填充一个已过期的旧热分区（与传统单表 DELETE 行数严格一致），用于实测 DETACH + DROP PARTITION
            conn.execute(
                text(
                    f"""
                    INSERT INTO {HC_HOT_TABLE}
                        (mmsi, base_datetime, lon, lat, sog, cog, geom, geohash)
                    SELECT
                        mmsi, base_datetime, lon, lat, sog, cog, geom,
                        COALESCE(geohash, ST_GeoHash(geom, 8))
                    FROM ais_points
                    WHERE base_datetime < :retire_ts
                    ORDER BY base_datetime, id
                    """
                ),
                {"retire_ts": retire_ts},
            )
            hc_retire_rows = int(
                conn.execute(text(f"SELECT count(*) FROM {HC_HOT_RETIRE_PART}")).scalar() or 0
            )
            conn.execute(text(f"ANALYZE {HC_HOT_TABLE}"))

        with eng.begin() as conn:
            # 构建冷表：历史时间窗自适应轨迹段（start_time < cutoff_ts）+ GiST 索引
            conn.execute(
                text(
                    f"""
                    CREATE TABLE {HC_COLD_TABLE} AS
                    SELECT seg_id, mmsi, start_time, end_time, point_count, geom
                    FROM ais_segments_adaptive
                    WHERE start_time < :cutoff_ts
                    """
                ),
                {"cutoff_ts": cutoff_ts},
            )
            hc_cold_rows = int(conn.execute(text(f"SELECT count(*) FROM {HC_COLD_TABLE}")).scalar() or 0)
            conn.execute(text(f"CREATE INDEX idx_hc_cold_gist ON {HC_COLD_TABLE} USING GIST (geom)"))
            conn.execute(text(f"CREATE INDEX idx_hc_cold_time ON {HC_COLD_TABLE} (start_time)"))
            conn.execute(text(f"ANALYZE {HC_COLD_TABLE}"))

        _notify(0.78, f"4/4 冷热架构热分区并发写入（{hot_live_count:,} 行）、透明联合查询与分区级清理...")
        h_w_sec, h_w_rps, h_p50, h_p95, h_w_wal = _run_parallel_write(
            eng, dsn, HC_HOT_TABLE, worker_payloads, hot_live_count, cfg.synchronous_commit
        )

        with eng.begin() as conn:
            conn.execute(text(f"ANALYZE {HC_HOT_LIVE_PART}"))

        with eng.connect() as conn:
            hc_sql = build_unified_hot_cold_query_sql()
            hc_params = build_unified_hot_cold_query_params(norm_wkt, cutoff_ts)
            hc_vessels = int(conn.execute(text(hc_sql), hc_params).scalar() or 0)
            h_q_ms, _, _, h_exp = _measure_with_no_parallel_overhead(
                conn,
                hc_sql,
                hc_params,
                repeats=cfg.query_repeats,
                warmup=cfg.query_warmup,
            )
            # 冷热有效总空间 = 冷表（含 GiST）+ 当前活跃热分区（含时间 BRIN）
            h_total_bytes = int(
                conn.execute(
                    text(
                        f"""
                        SELECT (
                            pg_total_relation_size('{HC_COLD_TABLE}')
                            + pg_total_relation_size('{HC_HOT_LIVE_PART}')
                        )::bigint
                        """
                    )
                ).scalar()
                or 0
            )

        # 冷热架构过期热分区清理（DETACH + DROP PARTITION）
        with eng.connect() as conn:
            lsn2 = _current_wal_lsn(conn)
        t_drop0 = time.perf_counter()
        with eng.begin() as conn:
            conn.execute(
                text(f"ALTER TABLE {HC_HOT_TABLE} DETACH PARTITION {HC_HOT_RETIRE_PART}")
            )
            conn.execute(text(f"DROP TABLE {HC_HOT_RETIRE_PART}"))
        h_retire_ms = round((time.perf_counter() - t_drop0) * 1000.0, 2)
        with eng.connect() as conn:
            lsn3 = _current_wal_lsn(conn)
            h_retire_wal = _wal_diff_bytes(conn, lsn2, lsn3)

        mono_row = HotColdCompareRow(
            arch_key="monolithic",
            label="传统单表方案（全量散点 + GiST + 时间 B-tree）",
            cold_rows=mono_hist_rows,
            hot_live_rows=hot_live_count,
            retire_rows=mono_retired_rows,
            write_elapsed_sec=m_w_sec,
            write_throughput_rps=m_w_rps,
            write_p50_ms=m_p50,
            write_p95_ms=m_p95,
            write_wal_bytes=m_w_wal,
            query_median_ms=m_q_ms,
            query_buffer_blocks=m_exp.total_buffer_blocks,
            query_distinct_vessels=mono_vessels,
            total_storage_bytes=m_total_bytes,
            retire_elapsed_ms=m_retire_ms,
            retire_wal_bytes=m_retire_wal,
            note="历史与实时数据混存；写入需同步维护全量 GiST 树，清理依赖 DELETE",
        )
        hc_row = HotColdCompareRow(
            arch_key="hot_cold",
            label="冷热分离架构（时间分区 BRIN 热表 + 自适应段 GiST 冷表）",
            cold_rows=hc_cold_rows,
            hot_live_rows=hot_live_count,
            retire_rows=hc_retire_rows,
            write_elapsed_sec=h_w_sec,
            write_throughput_rps=h_w_rps,
            write_p50_ms=h_p50,
            write_p95_ms=h_p95,
            write_wal_bytes=h_w_wal,
            query_median_ms=h_q_ms,
            query_buffer_blocks=h_exp.total_buffer_blocks,
            query_distinct_vessels=hc_vessels,
            total_storage_bytes=h_total_bytes,
            retire_elapsed_ms=h_retire_ms,
            retire_wal_bytes=h_retire_wal,
            note="热层仅时间 BRIN 抗高频写入；冷层自适应轨迹段抗空间查；过期热分区 DETACH+DROP 零膨胀释放",
        )
    finally:
        if cfg.cleanup_after:
            drop_hot_cold_tables(eng)

    _notify(1.0, "冷热分离端到端对比压测完成。")
    return {
        "scenario_name": scenario_name,
        "scenario_wkt": norm_wkt,
        "timeline": {
            "t_min": t_min.isoformat(),
            "retire_ts": retire_ts.isoformat(),
            "cutoff_ts": cutoff_ts.isoformat(),
            "t_max": t_max.isoformat(),
        },
        "vessels_match": bool(mono_row.query_distinct_vessels == hc_row.query_distinct_vessels),
        "rows": [mono_row.to_dict(), hc_row.to_dict()],
    }


def hot_cold_rows_to_df(result: dict[str, Any]) -> pd.DataFrame:
    rows = result.get("rows") or []
    return pd.DataFrame(rows) if rows else pd.DataFrame()


def run_hot_window_sweep(
    zone_wkt: str | None = None,
    *,
    windows_minutes: tuple[int, ...] = (5, 10, 15, 30, 45),
    brin_pages_per_range: int = 64,
    query_repeats: int = 5,
    query_warmup: int = 1,
    engine: Engine | None = None,
) -> dict[str, Any]:
    """按真实业务时间窗口（分钟）扫描多档热分区，寻找兼顾查询延迟与归档频率的甜点时间窗。"""
    eng = engine or get_engine()
    if zone_wkt:
        norm_wkt = normalize_polygon_wkt(zone_wkt)
        scenario_name = "自定义/指定围栏"
    else:
        scenarios = discover_query_scenarios(engine=eng)
        port_sc = next((s for s in scenarios if s.key == "port_dense"), scenarios[0])
        norm_wkt = normalize_polygon_wkt(port_sc.wkt)
        scenario_name = port_sc.name

    sweep_rows: list[dict[str, Any]] = []
    try:
        drop_hot_cold_tables(eng)
        with eng.begin() as conn:
            conn.execute(
                text(
                    f"""
                    CREATE TABLE {HC_MONO_TABLE} AS
                    SELECT id, mmsi, base_datetime, lon, lat, sog, cog, geom,
                           COALESCE(geohash, ST_GeoHash(geom, 8)) AS geohash
                    FROM ais_points
                    ORDER BY base_datetime, id
                    """
                )
            )
            conn.execute(text(f"CREATE INDEX idx_hc_mono_gist ON {HC_MONO_TABLE} USING GIST (geom)"))
            conn.execute(text(f"CREATE INDEX idx_hc_mono_time ON {HC_MONO_TABLE} (base_datetime)"))
            conn.execute(text(f"ANALYZE {HC_MONO_TABLE}"))

        with eng.connect() as conn:
            mono_sql = build_monolithic_query_sql()
            mono_vessels = int(conn.execute(text(mono_sql), {"zone_wkt": norm_wkt}).scalar() or 0)
            mono_ms, _, _, mono_exp = _measure_with_no_parallel_overhead(
                conn, mono_sql, {"zone_wkt": norm_wkt}, repeats=query_repeats, warmup=query_warmup
            )
            mono_bytes = int(
                conn.execute(text(f"SELECT pg_total_relation_size('{HC_MONO_TABLE}')::bigint")).scalar() or 0
            )
            t_bounds = conn.execute(
                text(
                    """
                    SELECT
                        min(base_datetime) AS t_min,
                        percentile_disc(0.999) WITHIN GROUP (ORDER BY base_datetime) AS stream_now
                    FROM ais_points
                    """
                )
            ).mappings().one()
            t_min: datetime = t_bounds["t_min"]
            stream_now: datetime = t_bounds["stream_now"]

        for mins in windows_minutes:
            win_min = max(int(mins), 1)
            cutoff_ts = max(t_min + timedelta(minutes=1), stream_now - timedelta(minutes=win_min))

            with eng.begin() as conn:
                for tbl in (HC_HOT_RETIRE_PART, HC_HOT_LIVE_PART, HC_HOT_TABLE, HC_COLD_TABLE):
                    conn.execute(text(f"DROP TABLE IF EXISTS {tbl} CASCADE"))
                for ddl in build_hot_partition_ddls(
                    t_min=t_min,
                    retire_ts=t_min,
                    cutoff_ts=cutoff_ts,
                    brin_pages_per_range=brin_pages_per_range,
                ):
                    conn.execute(text(ddl))
                conn.execute(
                    text(
                        f"""
                        INSERT INTO {HC_HOT_TABLE}
                            (mmsi, base_datetime, lon, lat, sog, cog, geom, geohash)
                        SELECT mmsi, base_datetime, lon, lat, sog, cog, geom,
                               COALESCE(geohash, ST_GeoHash(geom, 8))
                        FROM ais_points
                        WHERE base_datetime >= :cutoff_ts
                        ORDER BY base_datetime, id
                        """
                    ),
                    {"cutoff_ts": cutoff_ts},
                )
                hot_rows = int(conn.execute(text(f"SELECT count(*) FROM {HC_HOT_LIVE_PART}")).scalar() or 0)
                conn.execute(text(f"ANALYZE {HC_HOT_LIVE_PART}"))

                conn.execute(
                    text(
                        f"""
                        CREATE TABLE {HC_COLD_TABLE} AS
                        SELECT seg_id, mmsi, start_time, end_time, point_count, geom
                        FROM ais_segments_adaptive
                        WHERE start_time < :cutoff_ts
                        """
                    ),
                    {"cutoff_ts": cutoff_ts},
                )
                cold_segs = int(conn.execute(text(f"SELECT count(*) FROM {HC_COLD_TABLE}")).scalar() or 0)
                conn.execute(text(f"CREATE INDEX idx_hc_cold_gist ON {HC_COLD_TABLE} USING GIST (geom)"))
                conn.execute(text(f"ANALYZE {HC_COLD_TABLE}"))

            with eng.connect() as conn:
                hc_sql = build_unified_hot_cold_query_sql()
                hc_params = build_unified_hot_cold_query_params(norm_wkt, cutoff_ts)
                hc_vessels = int(conn.execute(text(hc_sql), hc_params).scalar() or 0)
                hc_ms, _, _, hc_exp = _measure_with_no_parallel_overhead(
                    conn, hc_sql, hc_params, repeats=query_repeats, warmup=query_warmup
                )
                hc_bytes = int(
                    conn.execute(
                        text(
                            f"""
                            SELECT (
                                pg_total_relation_size('{HC_COLD_TABLE}')
                                + pg_total_relation_size('{HC_HOT_LIVE_PART}')
                            )::bigint
                            """
                        )
                    ).scalar()
                    or 0
                )

            sweep_rows.append(
                {
                    "window_minutes": win_min,
                    "cutoff_ts": cutoff_ts.isoformat(),
                    "hot_rows": hot_rows,
                    "cold_segments": cold_segs,
                    "query_median_ms": hc_ms,
                    "speedup_vs_mono": round(mono_ms / max(hc_ms, 0.001), 2),
                    "query_buffer_blocks": hc_exp.total_buffer_blocks,
                    "io_drop_pct": round((1.0 - hc_exp.total_buffer_blocks / max(mono_exp.total_buffer_blocks, 1)) * 100.0, 1),
                    "total_storage_mb": round(hc_bytes / (1024 * 1024), 2),
                    "storage_drop_pct": round((1.0 - hc_bytes / max(mono_bytes, 1)) * 100.0, 1),
                    "vessels_match": bool(hc_vessels == mono_vessels),
                    "distinct_vessels": hc_vessels,
                }
            )
    finally:
        drop_hot_cold_tables(eng)

    return {
        "scenario_name": scenario_name,
        "stream_now": stream_now.isoformat(),
        "mono_baseline": {
            "query_median_ms": mono_ms,
            "query_buffer_blocks": mono_exp.total_buffer_blocks,
            "total_storage_mb": round(mono_bytes / (1024 * 1024), 2),
            "distinct_vessels": mono_vessels,
        },
        "sweep_rows": sweep_rows,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hot-minutes", type=int, default=15, help="活跃热分区真实时间窗口（分钟，默认 15）")
    parser.add_argument("--retire-minutes", type=int, default=30, help="待清理过期热分区时间窗口（分钟，默认 30）")
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--batch-size", type=int, default=2_000)
    parser.add_argument("--sync-commit", action="store_true")
    parser.add_argument("--keep-tables", action="store_true", help="压测后保留 bench_hc_* 隔离表供检查")
    parser.add_argument("--sweep", action="store_true", help="按 5/10/15/30/45 分钟真实时间窗口扫描甜点")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.sweep:
        res = run_hot_window_sweep()
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        return
    cfg = HotColdBenchConfig(
        hot_window_minutes=args.hot_minutes,
        retire_window_minutes=args.retire_minutes,
        concurrency=args.concurrency,
        batch_size=args.batch_size,
        synchronous_commit=args.sync_commit,
        cleanup_after=not args.keep_tables,
    )
    res = run_hot_cold_benchmark(config=cfg)
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
