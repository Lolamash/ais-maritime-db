"""PostgreSQL EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) 解析与中位数计时工具。"""

from __future__ import annotations

import json
import math
import statistics
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from src.benchmark.models import ExplainMetrics

SCAN_NODE_TYPES = {
    "Seq Scan",
    "Parallel Seq Scan",
    "Index Scan",
    "Parallel Index Scan",
    "Index Only Scan",
    "Parallel Index Only Scan",
    "Bitmap Index Scan",
    "Bitmap Heap Scan",
    "Tid Scan",
}


def parse_explain_json(payload: Any) -> ExplainMetrics:
    """解析 PostgreSQL EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) 输出。

    注意 PostgreSQL 缓冲统计语义：
    - 根节点 Plan 上的 Shared Hit/Read/Dirtied/Written 及 Temp Blocks 已包含全部子节点累计值；
    - Rows Removed by Filter / Index Recheck 为单节点计数，需遍历整棵计划树求和。
    """
    if isinstance(payload, str):
        parsed = json.loads(payload)
    else:
        parsed = payload

    root = parsed[0] if isinstance(parsed, list) else parsed
    if not isinstance(root, dict):
        raise ValueError("Unexpected EXPLAIN JSON structure")

    plan = root.get("Plan", {})
    shared_hit = int(plan.get("Shared Hit Blocks", 0) or 0)
    shared_read = int(plan.get("Shared Read Blocks", 0) or 0)
    shared_dirtied = int(plan.get("Shared Dirtied Blocks", 0) or 0)
    shared_written = int(plan.get("Shared Written Blocks", 0) or 0)
    temp_read = int(plan.get("Temp Read Blocks", 0) or 0)
    temp_written = int(plan.get("Temp Written Blocks", 0) or 0)
    actual_rows = int(plan.get("Actual Rows", 0) or 0)

    removed_filter = 0
    removed_recheck = 0
    scan_nodes: list[str] = []
    index_names: list[str] = []
    summary_nodes: list[str] = []

    def _walk(node: dict[str, Any]) -> None:
        nonlocal removed_filter, removed_recheck
        node_type = str(node.get("Node Type", ""))
        removed_filter += int(node.get("Rows Removed by Filter", 0) or 0)
        removed_recheck += int(node.get("Rows Removed by Index Recheck", 0) or 0)

        idx_name = node.get("Index Name")
        if idx_name and str(idx_name) not in index_names:
            index_names.append(str(idx_name))

        if node_type in SCAN_NODE_TYPES:
            if idx_name:
                scan_label = f"{node_type}({idx_name})"
            elif node.get("Relation Name"):
                scan_label = f"{node_type}({node['Relation Name']})"
            else:
                scan_label = node_type
            if scan_label not in scan_nodes:
                scan_nodes.append(scan_label)

        if node_type and len(summary_nodes) < 8:
            target = idx_name or node.get("Relation Name")
            label = f"{node_type}({target})" if target else node_type
            if label not in summary_nodes:
                summary_nodes.append(label)

        for child in node.get("Plans", []) or []:
            if isinstance(child, dict):
                _walk(child)

    _walk(plan)

    exec_ms = float(root.get("Execution Time", plan.get("Actual Total Time", 0.0)) or 0.0)
    plan_ms = float(root.get("Planning Time", 0.0) or 0.0)
    if math.isnan(exec_ms):
        exec_ms = 0.0
    if math.isnan(plan_ms):
        plan_ms = 0.0

    return ExplainMetrics(
        execution_ms=round(exec_ms, 3),
        planning_ms=round(plan_ms, 3),
        shared_hit_blocks=shared_hit,
        shared_read_blocks=shared_read,
        shared_dirtied_blocks=shared_dirtied,
        shared_written_blocks=shared_written,
        temp_read_blocks=temp_read,
        temp_written_blocks=temp_written,
        actual_rows=actual_rows,
        rows_removed_by_filter=removed_filter,
        rows_removed_by_recheck=removed_recheck,
        scan_nodes=tuple(scan_nodes),
        index_names=tuple(index_names),
        plan_summary=" -> ".join(summary_nodes) if summary_nodes else "Unknown",
        raw_plan=root,
    )


def run_explain_analyze(
    conn: Connection,
    sql: str,
    params: dict[str, Any] | None = None,
) -> ExplainMetrics:
    """对只读 SELECT 执行 EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)。"""
    explain_sql = f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}"
    payload = conn.execute(text(explain_sql), params or {}).scalar()
    return parse_explain_json(payload)


def measure_query_median(
    conn: Connection,
    sql: str,
    params: dict[str, Any] | None = None,
    *,
    repeats: int = 5,
    warmup: int = 1,
) -> tuple[float, float, float, ExplainMetrics]:
    """热身后重复执行多次 EXPLAIN ANALYZE，返回 (中位数ms, 最小ms, 最大ms, 中位次执行计划)。"""
    repeats = max(int(repeats), 1)
    warmup = max(int(warmup), 0)

    for _ in range(warmup):
        run_explain_analyze(conn, sql, params)

    runs = [run_explain_analyze(conn, sql, params) for _ in range(repeats)]
    runs_sorted = sorted(runs, key=lambda item: item.execution_ms)
    times = [item.execution_ms for item in runs_sorted]
    median_ms = round(float(statistics.median(times)), 3)
    median_run = runs_sorted[len(runs_sorted) // 2]
    return median_ms, round(times[0], 3), round(times[-1], 3), median_run
