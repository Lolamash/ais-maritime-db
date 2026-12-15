"""命令行一键运行同学 D 全套三大基准实验并可选固化离线快照与同步文档表格。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from src.benchmark.index_bench import (
    discover_query_scenarios,
    index_rows_to_df,
    run_index_panorama,
    run_storage_comparison,
    storage_rows_to_df,
)
from src.benchmark.models import WriteBenchConfig
from src.benchmark.setup_tables import collect_dataset_metadata, get_benchmark_tables_status
from src.benchmark.snapshot import (
    DEFAULT_SNAPSHOT_PATH,
    LOCAL_SNAPSHOT_PATH,
    load_benchmark_snapshot,
    resolve_snapshot_save_target,
    save_benchmark_snapshot,
)
from src.benchmark.write_bench import run_write_stress_benchmark, write_rows_to_df

DEFAULT_TASKD_DOC_PATH = (
    Path(__file__).resolve().parent.parent.parent / "docs" / "TaskD.md"
)
SYNC_START_MARKER = "<!-- BENCHMARK_TABLES_START -->"
SYNC_END_MARKER = "<!-- BENCHMARK_TABLES_END -->"


def _fmt_bytes(num_bytes: float) -> str:
    size = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024.0 or unit == "TB":
            return f"{size:.2f} {unit}" if unit in ("MB", "GB", "TB") else f"{size:.0f} {unit}"
        size /= 1024.0
    return f"{size:.2f} TB"


def render_benchmark_markdown(payload: dict[str, Any]) -> str:
    """将一次完整实验 payload 渲染为与快照 100% 同源的 Markdown 表格（4.1 / 4.2 / 4.3）。"""
    lines: list[str] = []

    # 4.1 实验一：存储结构与分段 I/O 对照
    storage_rows = payload.get("storage_rows") or []
    scenario_name = str(payload.get("scenario_name") or "港口热点")
    vessels = max((int(r.get("distinct_vessels", 0)) for r in storage_rows), default=0)
    lines.append(
        f"### 4.1 实验一：存储结构与分段 I/O 对照（第 5 章，{scenario_name}，命中 `{vessels:,}` 艘违规船）"
    )
    lines.append("")
    lines.append(
        "| 存储模型 | 记录数 | 堆表 + 索引总空间 | 中位耗时 | 访问页数 (8KB) | 粗筛候选 / 精算命中 | 粗筛假阳性率 | 平均段 MBR |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    pts_base = next((r for r in storage_rows if r.get("variant") == "points"), None)
    base_bytes = float(pts_base["total_bytes"]) if pts_base else 0.0
    base_blocks = float(pts_base["total_buffer_blocks"]) if pts_base else 0.0
    base_ms = float(pts_base["median_ms"]) if pts_base else 0.0
    for r in storage_rows:
        tot_b = float(r.get("total_bytes", 0))
        tot_blk = int(r.get("total_buffer_blocks", 0))
        med_ms = float(r.get("median_ms", 0))
        size_s = _fmt_bytes(tot_b)
        blk_s = f"{tot_blk:,} 页"
        ms_s = f"{med_ms:.2f} ms"
        if r.get("variant") != "points" and base_bytes > 0 and base_blocks > 0 and med_ms > 0:
            size_drop = (1.0 - tot_b / base_bytes) * 100.0
            blk_drop = (1.0 - tot_blk / base_blocks) * 100.0
            speedup = base_ms / med_ms
            size_s = f"{size_s} (-{size_drop:.1f}%)"
            blk_s = f"{blk_s} (-{blk_drop:.1f}%)"
            ms_s = f"{ms_s} ({speedup:.1f}×)"
        fp_pct = float(r.get("false_positive_rate", 0.0)) * 100.0
        mbr_s = (
            f"{float(r.get('avg_mbr_area_km2', 0.0)):.2f} km²"
            if r.get("variant") != "points"
            else "—"
        )
        lines.append(
            f"| {r['label']} (`{r['table_name']}`) | {int(r['row_count']):,} | {size_s} | {ms_s} | "
            f"{blk_s} | {int(r['coarse_candidates']):,} / {int(r['exact_hits']):,} | {fp_pct:.1f}% | {mbr_s} |"
        )

    lines.append("")

    # 4.2 实验二：7 档多维索引全景对决
    port_rows = payload.get("skew_port_rows") or payload.get("index_rows") or []
    ocean_rows = payload.get("skew_ocean_rows") or []
    wide_rows = payload.get("wide_region_rows") or []
    port_map = {str(r["index_key"]): r for r in port_rows}
    ocean_map = {str(r["index_key"]): r for r in ocean_rows}
    wide_map = {str(r["index_key"]): r for r in wide_rows}

    port_hits = int(port_rows[0]["exact_hits"]) if port_rows else 0
    ocean_hits = int(ocean_rows[0]["exact_hits"]) if ocean_rows else 0
    wide_hits = int(wide_rows[0]["exact_hits"]) if wide_rows else 0
    lines.append("### 4.2 实验二：偏斜海域 7 档多维索引全景对决（第 9/10 章，召回 100% 一致）")
    lines.append("")
    lines.append(
        f"| 索引档位 | 索引体积 | 构建耗时 | 港口高密 ({port_hits:,} 点) 耗时 / 页数 / 算子 | "
        f"远洋稀疏 ({ocean_hits:,} 点) 耗时 / 页数 | 跨海大围栏 ({wide_hits:,} 点) 耗时 / 页数 |"
    )
    lines.append("|---|---:|---:|---|---|---|")

    def _cell(row_map: dict[str, Any], key: str, with_scan: bool = False) -> str:
        r = row_map.get(key)
        if not r:
            return "—"
        base = f"{float(r['median_ms']):.2f} ms / {int(r['total_buffer_blocks']):,} 页"
        if with_scan:
            scan = str(r.get("scan_summary", ""))
            return f"{base} (`{scan}`)" if scan else base
        return base

    for r in port_rows:
        key = str(r["index_key"])
        idx_sz = _fmt_bytes(float(r.get("index_bytes", 0))) if float(r.get("index_bytes", 0)) > 0 else "0 B"
        bld_ms = f"{float(r.get('build_ms', 0)):.0f} ms" if float(r.get("build_ms", 0)) > 0 else "—"
        lines.append(
            f"| {r['label']} | {idx_sz} | {bld_ms} | {_cell(port_map, key, with_scan=True)} | "
            f"{_cell(ocean_map, key)} | {_cell(wide_map, key)} |"
        )

    lines.append("")

    # 4.3 实验三：多线程并发写放大压测
    write_rows = payload.get("write_rows") or []
    w0 = write_rows[0] if write_rows else {}
    sync_tag = "on" if w0.get("synchronous_commit") else "off"
    lines.append(
        f"### 4.3 实验三：多线程并发写放大压测（第 6/8 章，{int(w0.get('total_rows', 0)):,} 行批量 `COPY` / "
        f"{int(w0.get('concurrency', 0))} 线程 / 每批 {int(w0.get('batch_size', 0)):,} 行 / `sync={sync_tag}`）"
    )
    lines.append("")
    lines.append("| 索引配置 | 吞吐量 (rows/s) | 吞吐留存率 | P50 / P95 批次延迟 | WAL 写放大 | 索引体积（占堆表比） |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    none_w = next((r for r in write_rows if r.get("profile_key") == "none"), None)
    base_rps = float(none_w["throughput_rps"]) if none_w else max((float(r.get("throughput_rps", 0)) for r in write_rows), default=1.0)
    base_wal = float(none_w["wal_bytes"]) if none_w else max((float(r.get("wal_bytes", 0)) for r in write_rows), default=1.0)
    for r in write_rows:
        rps = float(r.get("throughput_rps", 0.0))
        keep_pct = (rps / max(base_rps, 1e-6)) * 100.0
        wal_b = float(r.get("wal_bytes", 0.0))
        wal_x = wal_b / max(base_wal, 1.0)
        idx_b = float(r.get("index_bytes", 0.0))
        ratio_pct = float(r.get("index_overhead_ratio", 0.0)) * 100.0
        lines.append(
            f"| {r['label']} | {rps:,.1f} | {keep_pct:.1f}% | "
            f"{float(r['p50_batch_ms']):.1f} / {float(r['p95_batch_ms']):.1f} ms | "
            f"{_fmt_bytes(wal_b)} ({wal_x:.2f}×) | {_fmt_bytes(idx_b)} ({ratio_pct:.1f}%) |"
        )

    return "\n".join(lines)


def sync_taskd_markdown(
    payload: dict[str, Any],
    doc_path: Path | str = DEFAULT_TASKD_DOC_PATH,
) -> bool:
    """若文档内包含起止标记，则用同一次实验的实测表格精确替换对应区块，避免文档与快照漂移。"""
    target = Path(doc_path)
    if not target.exists():
        return False
    content = target.read_text(encoding="utf-8")
    start_idx = content.find(SYNC_START_MARKER)
    end_idx = content.find(SYNC_END_MARKER)
    if start_idx == -1 or end_idx == -1 or end_idx < start_idx:
        return False
    rendered = render_benchmark_markdown(payload)
    updated = (
        content[: start_idx + len(SYNC_START_MARKER)]
        + "\n\n"
        + rendered
        + "\n\n"
        + content[end_idx:]
    )
    target.write_text(updated, encoding="utf-8")
    return True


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
    force_overwrite: bool = False,
    sync_doc: bool = False,
    doc_path: Path = DEFAULT_TASKD_DOC_PATH,
) -> dict[str, Any]:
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

    brin_ppr = status.brin_pages_per_range or 64
    w_cfg = WriteBenchConfig(
        total_rows=write_rows,
        concurrency=write_concurrency,
        batch_size=write_batch_size,
        synchronous_commit=synchronous_commit,
        brin_pages_per_range=brin_ppr,
    )
    w_rows = run_write_stress_benchmark(w_cfg)

    payload: dict[str, Any] = {
        "dataset_rows": int(status.bench_points_rows),
        "dataset_metadata": collect_dataset_metadata(),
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

    saved_path: Path | None = None
    if save_snapshot:
        target = Path(snapshot_path)
        if target.resolve() == DEFAULT_SNAPSHOT_PATH.resolve():
            existing = load_benchmark_snapshot(DEFAULT_SNAPSHOT_PATH)
            target, redirected, warn_msg = resolve_snapshot_save_target(
                current_rows=int(status.bench_points_rows),
                existing_snapshot=existing,
                default_path=DEFAULT_SNAPSHOT_PATH,
                local_path=LOCAL_SNAPSHOT_PATH,
                force_overwrite=force_overwrite,
            )
            if redirected:
                print(f"[WARNING] {warn_msg}")
        saved_path = save_benchmark_snapshot(payload, target)
    payload["_saved_snapshot_path"] = str(saved_path) if saved_path else None

    doc_synced = False
    if sync_doc:
        doc_synced = sync_taskd_markdown(payload, doc_path)
    payload["_doc_synced"] = doc_synced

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
    parser.add_argument(
        "--force-overwrite",
        action="store_true",
        help="允许小样本结果直接覆盖现有大样本 benchmark_snapshot.json",
    )
    parser.add_argument(
        "--sync-doc",
        action="store_true",
        help="同步更新 docs/TaskD.md 中的实验结果表格，确保与快照 100% 同源一致",
    )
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
        force_overwrite=args.force_overwrite,
        sync_doc=args.sync_doc,
    )
    summary = {
        "dataset_rows": payload["dataset_rows"],
        "index_consistent": payload["index_consistent"],
        "storage_variants": len(payload["storage_rows"]),
        "index_variants": len(payload["index_rows"]),
        "write_profiles": len(payload["write_rows"]),
        "snapshot_saved": payload.get("_saved_snapshot_path"),
        "doc_synced": payload.get("_doc_synced", False),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
