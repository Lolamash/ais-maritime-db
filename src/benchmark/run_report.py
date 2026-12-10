"""命令行一键运行同学 D 全套三大基准实验并可选固化离线快照。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sqlalchemy import text

from src.benchmark.index_bench import (
    discover_query_scenarios,
    index_rows_to_df,
    run_index_panorama,
    run_storage_comparison,
    storage_rows_to_df,
)
from src.benchmark.models import WriteBenchConfig
from src.benchmark.setup_tables import get_benchmark_tables_status
from src.benchmark.snapshot import DEFAULT_SNAPSHOT_PATH, save_benchmark_snapshot
from src.benchmark.write_bench import run_write_stress_benchmark, write_rows_to_df
from src.common.db import get_engine


def _collect_dataset_metadata() -> dict[str, object]:
    eng = get_engine()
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
    return {
        "source_publisher": "NOAA / BOEM MarineCadastre",
        "source_url": "https://coast.noaa.gov/htdata/CMSP/AISDataHandler/2023/AIS_2023_01_01.zip",
        "cache_note": "热身 1 次后取 5 次中位数，访问页数为 Shared Hit + Shared Read（8KB/页）",
        **dict(row),
    }


def run_all_benchmarks(
    *,
    repeats: int = 5,
    warmup: int = 1,
    write_rows: int = 150_000,
    write_concurrency: int = 8,
    write_batch_size: int = 2_000,
    synchronous_commit: bool = False,
    save_snapshot: bool = False,
    snapshot_path: Path = DEFAULT_SNAPSHOT_PATH,
) -> dict[str, object]:
    status = get_benchmark_tables_status()
    if not status.points_ready:
        raise RuntimeError("请先运行 `python -m src.benchmark.setup_tables` 初始化 bench_* 实验镜像表。")

    scenarios = discover_query_scenarios()
    sc_map = {s.key: s for s in scenarios}
    port_sc = sc_map["port_dense"]
    ocean_sc = sc_map["ocean_sparse"]
    wide_sc = sc_map["wide_region"]

    storage_rows = run_storage_comparison(port_sc.wkt, repeats=repeats, warmup=warmup)
    port_rows, port_ok = run_index_panorama(port_sc.wkt, repeats=repeats, warmup=warmup)
    ocean_rows, ocean_ok = run_index_panorama(ocean_sc.wkt, repeats=repeats, warmup=warmup)
    wide_rows, wide_ok = run_index_panorama(wide_sc.wkt, repeats=repeats, warmup=warmup)

    w_cfg = WriteBenchConfig(
        total_rows=write_rows,
        concurrency=write_concurrency,
        batch_size=write_batch_size,
        synchronous_commit=synchronous_commit,
    )
    w_rows = run_write_stress_benchmark(w_cfg)

    payload: dict[str, object] = {
        "dataset_rows": int(status.bench_points_rows),
        "dataset_metadata": _collect_dataset_metadata(),
        "scenario_name": port_sc.name,
        "scenario_wkt": port_sc.wkt,
        "index_consistent": bool(port_ok and ocean_ok and wide_ok),
        "storage_rows": storage_rows_to_df(storage_rows).to_dict(orient="records"),
        "index_rows": index_rows_to_df(port_rows).to_dict(orient="records"),
        "skew_port_rows": index_rows_to_df(port_rows).to_dict(orient="records"),
        "skew_ocean_rows": index_rows_to_df(ocean_rows).to_dict(orient="records"),
        "wide_region_rows": index_rows_to_df(wide_rows).to_dict(orient="records"),
        "write_rows": write_rows_to_df(w_rows).to_dict(orient="records"),
    }

    if save_snapshot:
        save_benchmark_snapshot(payload, snapshot_path)

    return payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--write-rows", type=int, default=150_000)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--batch-size", type=int, default=2_000)
    parser.add_argument("--sync-commit", action="store_true")
    parser.add_argument("--save-snapshot", action="store_true")
    parser.add_argument("--snapshot-path", type=Path, default=DEFAULT_SNAPSHOT_PATH)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    payload = run_all_benchmarks(
        repeats=args.repeats,
        warmup=args.warmup,
        write_rows=args.write_rows,
        write_concurrency=args.concurrency,
        write_batch_size=args.batch_size,
        synchronous_commit=args.sync_commit,
        save_snapshot=args.save_snapshot,
        snapshot_path=args.snapshot_path,
    )
    summary = {
        "dataset_rows": payload["dataset_rows"],
        "index_consistent": payload["index_consistent"],
        "storage_variants": len(payload["storage_rows"]),
        "index_variants": len(payload["index_rows"]),
        "write_profiles": len(payload["write_rows"]),
        "snapshot_saved": str(args.snapshot_path) if args.save_snapshot else None,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
