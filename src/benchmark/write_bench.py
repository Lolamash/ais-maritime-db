"""实验三：多线程船舶位置流并发写入压测（量化读提速 vs 写放大）。"""

from __future__ import annotations

import math
import threading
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


def _profile_index_ddls(profile_key: str, *, brin_pages_per_range: int = 64) -> list[str]:
    ppr = max(int(brin_pages_per_range), 1)
    if profile_key == "none":
        return []
    if profile_key == "brin_time":
        return [
            f"CREATE INDEX idx_bw_brin_time ON {WRITE_TARGET_TABLE} USING BRIN (base_datetime) WITH (pages_per_range = {ppr})"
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


def _escape_copy_text(value: str) -> str:
    """转义 PostgreSQL COPY text 格式保留字符。"""
    return (
        value.replace("\\", "\\\\")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


def _format_optional_float(val: float | None) -> str:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return r"\N"
    return f"{float(val):.4f}"


def _serialize_batch_to_copy_bytes(batch: list[tuple]) -> bytes:
    """将单个写入批次预序列化为 PostgreSQL COPY TEXT (TSV) 字节块。

    在压测计时之前完成 EWKT 拼接与文本编码，使每个工作线程每批仅执行 1 次
    `copy.write(batch_bytes)`，彻底摆脱逐行 `copy.write_row()` 导致的 Python GIL 限流。
    """
    lines: list[str] = []
    for mmsi, ts, lon, lat, sog, cog, geohash in batch:
        ts_s = ts.isoformat() if isinstance(ts, datetime) else _escape_copy_text(str(ts))
        lon_f = float(lon)
        lat_f = float(lat)
        sog_s = _format_optional_float(sog)
        cog_s = _format_optional_float(cog)
        gh_s = r"\N" if geohash is None else _escape_copy_text(str(geohash))
        lines.append(
            f"{int(mmsi)}\t{ts_s}\t{lon_f:.6f}\t{lat_f:.6f}\t{sog_s}\t{cog_s}\t"
            f"SRID=4326;POINT({lon_f:.6f} {lat_f:.6f})\t{gh_s}\n"
        )
    return "".join(lines).encode("utf-8")


def _build_worker_copy_payloads(
    worker_batches: list[list[list[tuple]]],
) -> list[list[bytes]]:
    """将各工作线程批次预先编码为 COPY 字节块列表（全部位于压测起跑计时之前）。"""
    return [
        [_serialize_batch_to_copy_bytes(batch) for batch in batches]
        for batches in worker_batches
        if batches
    ]


def _run_worker_inserts(
    dsn: str,
    payload_batches: list[bytes],
    synchronous_commit: bool,
    start_barrier: threading.Barrier | None = None,
) -> tuple[list[float], float, float]:
    import psycopg

    copy_sql = (
        f"COPY {WRITE_TARGET_TABLE} "
        "(mmsi, base_datetime, lon, lat, sog, cog, geom, geohash) FROM STDIN"
    )
    sync_val = "on" if synchronous_commit else "off"
    latencies_ms: list[float] = []

    try:
        with psycopg.connect(dsn, autocommit=False) as conn:
            with conn.cursor() as cur:
                # 建连与会话参数设置全部在屏障前完成，彻底剥离 TCP 握手与 SET 往返开销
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
    # 提前完成全部 EWKT 与 TSV 字节块序列化，所有索引档位复用同一份载荷
    worker_payloads = _build_worker_copy_payloads(worker_batches)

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
                for ddl in _profile_index_ddls(
                    profile_key, brin_pages_per_range=config.brin_pages_per_range
                ):
                    conn.execute(text(ddl))

            with eng.connect() as conn:
                start_lsn = _current_wal_lsn(conn)

            active_workers = len(worker_payloads)
            start_barrier = threading.Barrier(active_workers) if active_workers > 1 else None

            all_latencies: list[float] = []
            w_starts: list[float] = []
            w_ends: list[float] = []
            with ThreadPoolExecutor(max_workers=max(active_workers, 1)) as pool:
                futures = [
                    pool.submit(
                        _run_worker_inserts,
                        dsn,
                        payload,
                        config.synchronous_commit,
                        start_barrier,
                    )
                    for payload in worker_payloads
                ]
                for fut in futures:
                    lats, ws, we = fut.result()
                    all_latencies.extend(lats)
                    w_starts.append(ws)
                    w_ends.append(we)
            elapsed_sec = max((max(w_ends) - min(w_starts)) if w_starts else 0.0, 1e-6)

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
