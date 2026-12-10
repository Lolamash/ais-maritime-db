"""实验三：多线程船舶位置流并发写入压测（量化读提速 vs 写放大）。"""

from __future__ import annotations

import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Callable

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from src.benchmark.geohash_cover import encode_geohash
from src.benchmark.models import WRITE_PROFILE_BY_KEY, WriteBenchConfig, WriteBenchRow
from src.common.db import get_database_url, get_engine

WRITE_TARGET_TABLE = "bench_write_target"


def _psycopg_dsn(sqlalchemy_url: str) -> str:
    return sqlalchemy_url.replace("postgresql+psycopg://", "postgresql://", 1)


def _profile_index_ddls(profile_key: str) -> list[str]:
    if profile_key == "none":
        return []
    if profile_key == "brin_time":
        return [
            f"CREATE INDEX idx_bw_brin_time ON {WRITE_TARGET_TABLE} USING BRIN (base_datetime) WITH (pages_per_range = 32)"
        ]
    if profile_key == "gist":
        return [
            f"CREATE INDEX idx_bw_gist ON {WRITE_TARGET_TABLE} USING GIST (geom)"
        ]
    if profile_key == "multi_index":
        return [
            f"CREATE INDEX idx_bw_gist ON {WRITE_TARGET_TABLE} USING GIST (geom)",
            f"CREATE INDEX idx_bw_spgist ON {WRITE_TARGET_TABLE} USING SPGIST (geom)",
            f'CREATE INDEX idx_bw_geohash ON {WRITE_TARGET_TABLE} (geohash COLLATE "C")',
            f"CREATE INDEX idx_bw_lonlat ON {WRITE_TARGET_TABLE} (lon, lat)",
        ]
    raise ValueError(f"Unsupported write profile: {profile_key}")


def _sample_real_templates(engine: Engine, max_templates: int = 8_000) -> list[tuple[int, float, float, float, float, str]]:
    """从 ais_points 抽样真实船舶坐标作为压测模板，保留真实港口偏斜分布。"""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                f"""
                SELECT
                    mmsi,
                    lon,
                    lat,
                    COALESCE(sog, 5.0) AS sog,
                    COALESCE(cog, 90.0) AS cog,
                    COALESCE(geohash, ST_GeoHash(geom, 8)) AS geohash
                FROM ais_points
                LIMIT {int(max_templates)}
                """
            )
        ).all()
    if rows:
        return [
            (int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), str(r[5]))
            for r in rows
        ]

    # 极端空表保护：合成一批带港口聚集特征的坐标
    rng = np.random.default_rng(42)
    fallback: list[tuple[int, float, float, float, float, str]] = []
    for i in range(2_000):
        lon = float(-90.0 + rng.normal(0.0, 0.35))
        lat = float(29.5 + rng.normal(0.0, 0.25))
        fallback.append((300_000_000 + (i % 500), lon, lat, 6.0, 90.0, encode_geohash(lon, lat, 8)))
    return fallback


def _build_worker_batches(
    templates: list[tuple[int, float, float, float, float, str]],
    *,
    total_rows: int,
    concurrency: int,
    batch_size: int,
) -> list[list[list[tuple]]]:
    """为每个并发工作线程生成预先构造好的写入批次（消除 Python 随机开销对 DB 压测的干扰）。"""
    base_ts = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    n_tpl = len(templates)
    rows_per_worker = [total_rows // concurrency] * concurrency
    for idx in range(total_rows % concurrency):
        rows_per_worker[idx] += 1

    worker_batches: list[list[list[tuple]]] = []
    global_seq = 0
    for w_idx, w_rows in enumerate(rows_per_worker):
        batches: list[list[tuple]] = []
        cur_batch: list[tuple] = []
        for local_i in range(w_rows):
            tpl = templates[(global_seq + w_idx * 97) % n_tpl]
            # 保持空间真实偏斜分布，同时时间严格递增以模拟流式上报
            ts = base_ts + timedelta(milliseconds=global_seq * 15)
            # 极小坐标抖动（~10m），防止完全重复点造成索引页失真
            delta = ((local_i % 11) - 5) * 0.00002
            lon = max(-179.9, min(179.9, tpl[1] + delta))
            lat = max(-89.9, min(89.9, tpl[2] - delta))
            cur_batch.append((tpl[0], ts, lon, lat, tpl[3], tpl[4], tpl[5]))
            global_seq += 1
            if len(cur_batch) >= batch_size:
                batches.append(cur_batch)
                cur_batch = []
        if cur_batch:
            batches.append(cur_batch)
        worker_batches.append(batches)
    return worker_batches


def _current_wal_lsn(conn) -> str | None:
    try:
        return str(conn.execute(text("SELECT pg_current_wal_lsn()::text")).scalar())
    except Exception:
        conn.rollback()
        return None


def _wal_diff_bytes(conn, start_lsn: str | None, end_lsn: str | None) -> int:
    if not start_lsn or not end_lsn:
        return 0
    try:
        diff = conn.execute(
            text(
                "SELECT CAST(pg_wal_lsn_diff(CAST(:end_lsn AS pg_lsn), CAST(:start_lsn AS pg_lsn)) AS BIGINT)"
            ),
            {"start_lsn": start_lsn, "end_lsn": end_lsn},
        ).scalar()
        return max(int(diff or 0), 0)
    except Exception:
        conn.rollback()
        return 0


def _run_worker_inserts(
    dsn: str,
    batches: list[list[tuple]],
    synchronous_commit: bool,
) -> list[float]:
    import psycopg

    copy_sql = (
        f"COPY {WRITE_TARGET_TABLE} "
        "(mmsi, base_datetime, lon, lat, sog, cog, geom, geohash) FROM STDIN"
    )
    sync_val = "on" if synchronous_commit else "off"
    latencies_ms: list[float] = []

    # 预先组装好行元组，剥离 Python 字符串格式化与 SQL 语法解析开销，纯测 PostgreSQL 写入与索引维护代价
    prepared_batches = [
        [
            (r[0], r[1], r[2], r[3], r[4], r[5], f"SRID=4326;POINT({r[2]:.6f} {r[3]:.6f})", r[6])
            for r in batch
        ]
        for batch in batches
    ]

    with psycopg.connect(dsn, autocommit=False) as conn:
        with conn.cursor() as cur:
            for prep_batch in prepared_batches:
                t0 = time.perf_counter()
                cur.execute(f"SET LOCAL synchronous_commit = {sync_val}")
                with cur.copy(copy_sql) as copy:
                    for row in prep_batch:
                        copy.write_row(row)
                conn.commit()
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
    return latencies_ms


def run_write_stress_benchmark(
    config: WriteBenchConfig,
    *,
    engine: Engine | None = None,
    progress_cb: Callable[[float, str], None] | None = None,
) -> list[WriteBenchRow]:
    """在独立临时表上执行多线程高频写入压测，对比不同索引负载的吞吐量与 WAL 写放大。"""
    eng = engine or get_engine()
    dsn = _psycopg_dsn(get_database_url())

    total_rows = max(int(config.total_rows), 100)
    concurrency = max(1, min(int(config.concurrency), 32))
    batch_size = max(1, min(int(config.batch_size), total_rows))

    templates = _sample_real_templates(eng)
    worker_batches = _build_worker_batches(
        templates,
        total_rows=total_rows,
        concurrency=concurrency,
        batch_size=batch_size,
    )

    results: list[WriteBenchRow] = []
    n_profiles = len(config.profiles)

    try:
        for idx, profile_key in enumerate(config.profiles):
            profile = WRITE_PROFILE_BY_KEY[profile_key]
            if progress_cb is not None:
                progress_cb(idx / max(n_profiles, 1), f"正在压测：{profile['label']}...")

            with eng.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS {WRITE_TARGET_TABLE}"))
                conn.execute(
                    text(
                        f"""
                        CREATE TABLE {WRITE_TARGET_TABLE} (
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
                for ddl in _profile_index_ddls(profile_key):
                    conn.execute(text(ddl))

            with eng.connect() as conn:
                start_lsn = _current_wal_lsn(conn)

            t_start = time.perf_counter()
            all_latencies: list[float] = []
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = [
                    pool.submit(_run_worker_inserts, dsn, wb, config.synchronous_commit)
                    for wb in worker_batches
                    if wb
                ]
                for fut in futures:
                    all_latencies.extend(fut.result())
            elapsed_sec = max(time.perf_counter() - t_start, 1e-6)

            with eng.connect() as conn:
                end_lsn = _current_wal_lsn(conn)
                wal_bytes = _wal_diff_bytes(conn, start_lsn, end_lsn)
                sizes = conn.execute(
                    text(
                        """
                        SELECT
                            pg_table_size(:tbl)::bigint AS table_bytes,
                            pg_indexes_size(:tbl)::bigint AS index_bytes
                        """
                    ),
                    {"tbl": WRITE_TARGET_TABLE},
                ).mappings().one()
                table_bytes = int(sizes["table_bytes"] or 0)
                index_bytes = int(sizes["index_bytes"] or 0)

            lat_arr = np.array(all_latencies, dtype=float) if all_latencies else np.array([0.0])
            p50_ms = float(np.percentile(lat_arr, 50))
            p95_ms = float(np.percentile(lat_arr, 95))
            throughput = total_rows / elapsed_sec
            overhead_ratio = (index_bytes / table_bytes) if table_bytes > 0 else 0.0
            if math.isnan(overhead_ratio):
                overhead_ratio = 0.0

            results.append(
                WriteBenchRow(
                    profile_key=profile_key,
                    label=profile["label"],
                    total_rows=total_rows,
                    concurrency=concurrency,
                    batch_size=batch_size,
                    synchronous_commit=config.synchronous_commit,
                    elapsed_sec=round(elapsed_sec, 3),
                    throughput_rps=round(throughput, 1),
                    p50_batch_ms=round(p50_ms, 2),
                    p95_batch_ms=round(p95_ms, 2),
                    wal_bytes=wal_bytes,
                    table_bytes=table_bytes,
                    index_bytes=index_bytes,
                    index_overhead_ratio=round(overhead_ratio, 3),
                    note=profile["desc"],
                )
            )
    finally:
        with eng.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {WRITE_TARGET_TABLE}"))

    if progress_cb is not None:
        progress_cb(1.0, "并发写入压测完成。")
    return results


def write_rows_to_df(rows: list[WriteBenchRow]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame([r.to_dict() for r in rows])
