"""Build fixed-window and adaptive LineStringM trajectory segments."""

from __future__ import annotations

import argparse
import json
from datetime import datetime

import pandas as pd
from sqlalchemy import bindparam, create_engine, text

from src.common.db import get_database_url
from src.overview.segmentation import (
    SegmentationConfig,
    SegmentResult,
    segment_trajectory,
)


SEGMENT_TABLES = {
    "fixed": "ais_segments_fixed",
    "adaptive": "ais_segments_adaptive",
}


def ewkt_linestring_m(
    points: tuple[tuple[float, float], ...],
    times: tuple[datetime, ...],
) -> str:
    coordinates = ",".join(
        f"{lon:.8f} {lat:.8f} {timestamp.timestamp():.3f}"
        for (lon, lat), timestamp in zip(points, times)
    )
    return f"SRID=4326;LINESTRINGM({coordinates})"


def build_strategy(
    frame: pd.DataFrame, config: SegmentationConfig
) -> dict[int, SegmentResult]:
    return {
        int(mmsi): segment_trajectory(
            vessel_frame, config=config, mmsi=int(mmsi)
        )
        for mmsi, vessel_frame in frame.groupby("mmsi", sort=True)
    }


def _write_segments_to_table(
    database_connection,
    table: str,
    results: dict[int, SegmentResult],
    *,
    delete_existing: bool = True,
    delete_batch_size: int = 1_000,
) -> int:
    mmsis = list(results)
    if not mmsis:
        return 0
    if delete_existing:
        delete_stmt = text(
            f"DELETE FROM {table} WHERE mmsi IN :mmsis"
        ).bindparams(bindparam("mmsis", expanding=True))
        for offset in range(0, len(mmsis), delete_batch_size):
            database_connection.execute(
                delete_stmt,
                {"mmsis": mmsis[offset : offset + delete_batch_size]},
            )
    statement = text(
        f"""
        INSERT INTO {table}
            (mmsi, start_time, end_time, point_count, avg_sog, geom)
        VALUES
            (:mmsi, :start_time, :end_time, :point_count,
             :avg_sog, ST_GeomFromEWKT(:geom))
        """
    )
    inserted = 0
    batch: list[dict[str, object]] = []
    for result in results.values():
        for segment in result.segments:
            batch.append(
                {
                    "mmsi": segment.mmsi,
                    "start_time": segment.start_time,
                    "end_time": segment.end_time,
                    "point_count": segment.raw_point_count,
                    "avg_sog": segment.avg_sog,
                    "geom": ewkt_linestring_m(
                        segment.vertices, segment.vertex_times
                    ),
                }
            )
            if len(batch) >= 2_000:
                database_connection.execute(statement, batch)
                inserted += len(batch)
                batch.clear()
    if batch:
        database_connection.execute(statement, batch)
        inserted += len(batch)
    return inserted


def insert_segments(
    results: dict[int, SegmentResult],
    config: SegmentationConfig,
    *,
    engine=None,
    delete_batch_size: int = 1_000,
) -> int:
    table = SEGMENT_TABLES[config.strategy]
    owns_engine = engine is None
    db_engine = engine or create_engine(get_database_url(), future=True)
    try:
        with db_engine.begin() as database_connection:
            return _write_segments_to_table(
                database_connection,
                table,
                results,
                delete_existing=True,
                delete_batch_size=delete_batch_size,
            )
    finally:
        if owns_engine:
            db_engine.dispose()


def load_positions(max_points: int | None = None) -> pd.DataFrame:
    limit_sql = f"LIMIT {int(max_points)}" if max_points else ""
    query = f"""
        SELECT mmsi, base_datetime, lon, lat, sog, cog
        FROM ais_points
        ORDER BY mmsi, base_datetime
        {limit_sql}
    """
    engine = create_engine(get_database_url(), future=True)
    try:
        return pd.read_sql_query(text(query), engine)
    finally:
        engine.dispose()


def load_distinct_mmsis(engine=None) -> list[int]:
    owns_engine = engine is None
    db_engine = engine or create_engine(get_database_url(), future=True)
    try:
        with db_engine.connect() as conn:
            rows = conn.execute(
                text("SELECT DISTINCT mmsi FROM ais_points ORDER BY mmsi")
            ).scalars().all()
        return [int(value) for value in rows]
    finally:
        if owns_engine:
            db_engine.dispose()


def load_positions_for_mmsis(mmsis: list[int], engine=None) -> pd.DataFrame:
    if not mmsis:
        return pd.DataFrame(columns=["mmsi", "base_datetime", "lon", "lat", "sog", "cog"])
    owns_engine = engine is None
    db_engine = engine or create_engine(get_database_url(), future=True)
    stmt = text(
        """
        SELECT mmsi, base_datetime, lon, lat, sog, cog
        FROM ais_points
        WHERE mmsi IN :mmsis
        ORDER BY mmsi, base_datetime
        """
    ).bindparams(bindparam("mmsis", expanding=True))
    try:
        return pd.read_sql_query(stmt, db_engine, params={"mmsis": mmsis})
    finally:
        if owns_engine:
            db_engine.dispose()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strategy", choices=("fixed", "adaptive"), action="append")
    parser.add_argument("--max-points", type=int)
    parser.add_argument("--vessel-batch-size", type=int, default=500)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    strategies = args.strategy or ["fixed", "adaptive"]
    summaries: dict[str, object] = {}

    if args.max_points:
        frame = load_positions(args.max_points)
        if frame.empty:
            raise SystemExit("No AIS points found. Run scripts/ingest_ais.py first.")
        for strategy in strategies:
            config = SegmentationConfig(strategy=strategy)
            results = build_strategy(frame, config)
            stored_vertices = sum(result.stored_vertices for result in results.values())
            summary = {
                "source_points": len(frame),
                "vessels": len(results),
                "segments": sum(result.segment_count for result in results.values()),
                "stored_vertices": stored_vertices,
                "point_compression_ratio": round(1 - stored_vertices / len(frame), 6),
            }
            if not args.dry_run:
                summary["inserted_segments"] = insert_segments(results, config)
            summaries[strategy] = summary
    else:
        engine = create_engine(get_database_url(), future=True)
        try:
            all_mmsis = load_distinct_mmsis(engine)
            if not all_mmsis:
                raise SystemExit("No AIS points found. Run scripts/ingest_ais.py first.")
            totals: dict[str, dict[str, int]] = {
                strategy: {
                    "source_points": 0,
                    "vessels": 0,
                    "segments": 0,
                    "stored_vertices": 0,
                    "inserted_segments": 0,
                }
                for strategy in strategies
            }
            batch_size = max(1, int(args.vessel_batch_size))
            if args.dry_run:
                for offset in range(0, len(all_mmsis), batch_size):
                    vessel_batch = all_mmsis[offset : offset + batch_size]
                    frame = load_positions_for_mmsis(vessel_batch, engine=engine)
                    if frame.empty:
                        continue
                    for strategy in strategies:
                        config = SegmentationConfig(strategy=strategy)
                        results = build_strategy(frame, config)
                        totals[strategy]["source_points"] += len(frame)
                        totals[strategy]["vessels"] += len(results)
                        totals[strategy]["segments"] += sum(
                            result.segment_count for result in results.values()
                        )
                        totals[strategy]["stored_vertices"] += sum(
                            result.stored_vertices for result in results.values()
                        )
            else:
                # Stage all batches into session-private temp tables within a single
                # transaction and swap atomically at the end so partial failures roll back cleanly.
                with engine.begin() as write_conn:
                    stage_tables: dict[str, str] = {}
                    for strategy in strategies:
                        target_table = SEGMENT_TABLES[strategy]
                        stage_table = f"tmp_{target_table}_stage"
                        write_conn.execute(
                            text(
                                f"""
                                CREATE TEMP TABLE {stage_table} (
                                    mmsi        BIGINT NOT NULL,
                                    start_time  TIMESTAMPTZ NOT NULL,
                                    end_time    TIMESTAMPTZ NOT NULL,
                                    point_count INTEGER NOT NULL,
                                    avg_sog     REAL,
                                    geom        GEOMETRY(LineStringM, 4326) NOT NULL
                                ) ON COMMIT DROP
                                """
                            )
                        )
                        stage_tables[strategy] = stage_table

                    for offset in range(0, len(all_mmsis), batch_size):
                        vessel_batch = all_mmsis[offset : offset + batch_size]
                        frame = load_positions_for_mmsis(vessel_batch, engine=engine)
                        if frame.empty:
                            continue
                        for strategy in strategies:
                            config = SegmentationConfig(strategy=strategy)
                            results = build_strategy(frame, config)
                            totals[strategy]["source_points"] += len(frame)
                            totals[strategy]["vessels"] += len(results)
                            totals[strategy]["segments"] += sum(
                                result.segment_count for result in results.values()
                            )
                            totals[strategy]["stored_vertices"] += sum(
                                result.stored_vertices for result in results.values()
                            )
                            totals[strategy]["inserted_segments"] += _write_segments_to_table(
                                write_conn,
                                stage_tables[strategy],
                                results,
                                delete_existing=False,
                            )

                    for strategy in strategies:
                        target_table = SEGMENT_TABLES[strategy]
                        stage_table = stage_tables[strategy]
                        write_conn.execute(text(f"TRUNCATE TABLE {target_table} RESTART IDENTITY"))
                        write_conn.execute(
                            text(
                                f"""
                                INSERT INTO {target_table}
                                    (mmsi, start_time, end_time, point_count, avg_sog, geom)
                                SELECT mmsi, start_time, end_time, point_count, avg_sog, geom
                                FROM {stage_table}
                                """
                            )
                        )
            for strategy, metric in totals.items():
                source_pts = max(metric["source_points"], 1)
                summary = {
                    "source_points": metric["source_points"],
                    "vessels": metric["vessels"],
                    "segments": metric["segments"],
                    "stored_vertices": metric["stored_vertices"],
                    "point_compression_ratio": round(
                        1 - metric["stored_vertices"] / source_pts, 6
                    ),
                }
                if not args.dry_run:
                    summary["inserted_segments"] = metric["inserted_segments"]
                summaries[strategy] = summary
        finally:
            engine.dispose()

    print(json.dumps(summaries, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
