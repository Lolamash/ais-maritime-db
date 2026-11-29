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


def insert_segments(results: dict[int, SegmentResult], config: SegmentationConfig) -> int:
    table = SEGMENT_TABLES[config.strategy]
    engine = create_engine(get_database_url(), future=True)
    inserted = 0
    try:
        with engine.begin() as database_connection:
            mmsis = list(results)
            if not mmsis:
                return 0
            database_connection.execute(
                text(
                    f"DELETE FROM {table} WHERE mmsi IN :mmsis"
                ).bindparams(bindparam("mmsis", expanding=True)),
                {"mmsis": mmsis},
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
    finally:
        engine.dispose()
    return inserted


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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strategy", choices=("fixed", "adaptive"), action="append")
    parser.add_argument("--max-points", type=int)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    strategies = args.strategy or ["fixed", "adaptive"]
    frame = load_positions(args.max_points)
    if frame.empty:
        raise SystemExit("No AIS points found. Run scripts/ingest_ais.py first.")
    summaries: dict[str, object] = {}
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
    print(json.dumps(summaries, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
