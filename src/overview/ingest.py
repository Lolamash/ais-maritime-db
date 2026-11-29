"""Clean NOAA/MarineCadastre AIS CSV data and load it into PostGIS."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from src.common.db import get_database_url
from src.overview.cleaning import clean_ais_csv, iter_clean


POSITION_COLUMNS = (
    "mmsi, base_datetime, lon, lat, sog, cog, heading, vessel_name, imo, "
    "call_sign, vessel_type, status, length, width, draft, cargo, transceiver_class"
)


def _psycopg_dsn(sqlalchemy_url: str) -> str:
    return sqlalchemy_url.replace("postgresql+psycopg://", "postgresql://", 1)


def ensure_schema(engine: Engine) -> None:
    with engine.begin() as database_connection:
        exists = database_connection.execute(
            text("SELECT to_regclass('public.ais_points') IS NOT NULL")
        ).scalar_one()
    if not exists:
        raise RuntimeError(
            "Database schema is missing. Start PostGIS with `docker compose up -d` "
            "or apply `sql/init.sql` first."
        )


def ingest_csv(
    csv_path: Path,
    *,
    chunk_size: int = 200_000,
    limit: int | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    """Clean and idempotently ingest a NOAA AIS CSV."""
    started = time.perf_counter()
    cleaned, stats = clean_ais_csv(str(csv_path), chunksize=chunk_size)
    if limit is not None:
        cleaned = cleaned.head(limit)
    summary: dict[str, object] = {
        "input_rows": stats.input_rows,
        "valid_rows": stats.valid_rows,
        "invalid_coordinate": stats.invalid_coordinate,
        "invalid_time": stats.invalid_time,
        "invalid_mmsi": stats.invalid_mmsi,
        "duplicate_rows": stats.duplicate_rows,
        "loaded_rows": 0,
        "vessel_count": int(cleaned["mmsi"].nunique()) if not cleaned.empty else 0,
        "dry_run": dry_run,
    }
    if dry_run or cleaned.empty:
        summary["elapsed_seconds"] = round(time.perf_counter() - started, 3)
        return summary

    engine = create_engine(get_database_url(), future=True)
    try:
        ensure_schema(engine)
        loaded = _copy_into_stage_with_psycopg(cleaned)
        with engine.begin() as database_connection:
            database_connection.execute(
                text(
                    """
                    INSERT INTO ais_points
                        (mmsi, base_datetime, lon, lat, sog, cog, heading,
                         vessel_name, imo, call_sign, vessel_type, status,
                         length, width, draft, cargo, transceiver_class, geom, geohash)
                    SELECT mmsi, base_datetime, lon, lat, sog, cog, heading,
                           vessel_name, imo, call_sign, vessel_type, status,
                           length, width, draft, cargo, transceiver_class,
                           ST_SetSRID(ST_MakePoint(lon, lat), 4326),
                           ST_GeoHash(ST_SetSRID(ST_MakePoint(lon, lat), 4326), 8)
                    FROM ais_ingest_stage
                    ON CONFLICT (mmsi, base_datetime) DO UPDATE SET
                        lon = EXCLUDED.lon,
                        lat = EXCLUDED.lat,
                        sog = EXCLUDED.sog,
                        cog = EXCLUDED.cog,
                        heading = EXCLUDED.heading,
                        vessel_name = COALESCE(EXCLUDED.vessel_name, ais_points.vessel_name),
                        imo = COALESCE(EXCLUDED.imo, ais_points.imo),
                        call_sign = COALESCE(EXCLUDED.call_sign, ais_points.call_sign),
                        vessel_type = COALESCE(EXCLUDED.vessel_type, ais_points.vessel_type),
                        status = COALESCE(EXCLUDED.status, ais_points.status),
                        length = COALESCE(EXCLUDED.length, ais_points.length),
                        width = COALESCE(EXCLUDED.width, ais_points.width),
                        draft = COALESCE(EXCLUDED.draft, ais_points.draft),
                        cargo = COALESCE(EXCLUDED.cargo, ais_points.cargo),
                        transceiver_class = COALESCE(
                            EXCLUDED.transceiver_class, ais_points.transceiver_class
                        ),
                        geom = EXCLUDED.geom,
                        geohash = EXCLUDED.geohash
                    """
                )
            )
            database_connection.exec_driver_sql("DROP TABLE IF EXISTS ais_ingest_stage")
        summary["loaded_rows"] = loaded
    finally:
        engine.dispose()

    summary["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    return summary


def _copy_into_stage_with_psycopg(frame: pd.DataFrame) -> int:
    import psycopg

    dsn = _psycopg_dsn(get_database_url())
    with psycopg.connect(dsn) as database_connection:
        with database_connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS ais_ingest_stage")
            cursor.execute(
                """
                CREATE UNLOGGED TABLE ais_ingest_stage (
                    mmsi BIGINT NOT NULL,
                    base_datetime TIMESTAMPTZ NOT NULL,
                    lon DOUBLE PRECISION NOT NULL,
                    lat DOUBLE PRECISION NOT NULL,
                    sog REAL,
                    cog REAL,
                    heading REAL,
                    vessel_name TEXT,
                    imo TEXT,
                    call_sign TEXT,
                    vessel_type INTEGER,
                    status INTEGER,
                    length REAL,
                    width REAL,
                    draft REAL,
                    cargo TEXT,
                    transceiver_class TEXT
                )
                """
            )
            with cursor.copy(
                f"COPY ais_ingest_stage ({POSITION_COLUMNS}) FROM STDIN"
            ) as copy:
                for row in iter_clean(frame):
                    copy.write_row(row)
        database_connection.commit()
    return len(frame)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    parser.add_argument("--chunk-size", type=int, default=200_000)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    summary = ingest_csv(
        args.csv,
        chunk_size=args.chunk_size,
        limit=args.limit,
        dry_run=args.dry_run,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
