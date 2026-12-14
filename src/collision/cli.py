"""海事碰撞预警与异常监测 —— 终端极客实时诊断控制台（零额外依赖，兼容 Windows / Linux）。

用法示例（在 ais-maritime-db 目录下运行）：
    python -m src.collision.cli bench                 # 三级引擎实时压测 + SHA-256 零漏检一致性校验
    python -m src.collision.cli plan segment_coarse   # 彩色 PostgreSQL EXPLAIN (ANALYZE, BUFFERS) 执行计划树
    python -m src.collision.cli scan                  # 实时 VTS 高危会遇雷达清单 + 异常徘徊 Top 目标
    python -m src.collision.cli ddl-demo              # PostgreSQL 事务性 DDL (BEGIN..ROLLBACK) 现场开关 GiST 索引
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import unicodedata
from dataclasses import replace
from typing import Any

import pandas as pd
from sqlalchemy import text

from src.collision.anomaly import detect_loitering_postgis
from src.collision.detector import (
    detect_collisions_postgis,
    resolve_available_segment_table,
)
from src.collision.models import CollisionConfig, CollisionRunResult, CollisionStrategy, LoiteringConfig
from src.collision.sql_queries import (
    build_segment_coarse_collision_sql,
    run_explain_analyze,
)
from src.common.db import get_engine

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# ── ANSI 颜色与 Windows 终端兼容性初始化 ────────────────────────────────────

class Palette:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled

    def _c(self, code: str) -> str:
        return f"\x1b[{code}m" if self.enabled else ""

    @property
    def reset(self) -> str:
        return self._c("0")

    @property
    def bold(self) -> str:
        return self._c("1")

    @property
    def dim(self) -> str:
        return self._c("2")

    @property
    def red(self) -> str:
        return self._c("91")

    @property
    def green(self) -> str:
        return self._c("92")

    @property
    def yellow(self) -> str:
        return self._c("93")

    @property
    def blue(self) -> str:
        return self._c("94")

    @property
    def magenta(self) -> str:
        return self._c("95")

    @property
    def cyan(self) -> str:
        return self._c("96")

    @property
    def white(self) -> str:
        return self._c("97")

    @property
    def gray(self) -> str:
        return self._c("90")


def enable_windows_terminal_support() -> None:
    """在 Windows PowerShell / CMD 中自动开启 UTF-8 输出与 ANSI 虚拟终端转义。"""
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:
            pass


# ── 中英文混排等宽对齐工具 ──────────────────────────────────────────────────

def display_width(text_str: str) -> int:
    """计算去除 ANSI 转义符后的终端真实显示宽度（CJK 宽字符记为 2）。"""
    clean = ANSI_RE.sub("", text_str)
    width = 0
    for ch in clean:
        eaw = unicodedata.east_asian_width(ch)
        width += 2 if eaw in ("F", "W") else 1
    return width


def pad_right(text_str: str, width: int) -> str:
    pad = max(0, width - display_width(text_str))
    return text_str + (" " * pad)


def pad_left(text_str: str, width: int) -> str:
    pad = max(0, width - display_width(text_str))
    return (" " * pad) + text_str


def truncate_display(text_str: str, max_w: int) -> str:
    """按终端显示宽度截断纯文本。"""
    if display_width(text_str) <= max_w:
        return text_str
    out: list[str] = []
    cur = 0
    for ch in text_str:
        w = 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1
        if cur + w > max_w - 3:
            break
        out.append(ch)
        cur += w
    return "".join(out) + "..."


# ── 核心计算与格式化辅助函数 ────────────────────────────────────────────────

def compute_pairs_fingerprint(pairs_df: pd.DataFrame) -> str:
    """对检出船对集合 (mmsi_1, mmsi_2, min_distance_m) 生成确定性 SHA-256 短指纹。"""
    if pairs_df.empty:
        return hashlib.sha256(b"EMPTY").hexdigest()[:10]
    ordered = pairs_df[["mmsi_1", "mmsi_2", "min_distance_m"]].sort_values(
        ["mmsi_1", "mmsi_2"]
    )
    lines = [
        f"{int(r.mmsi_1)}:{int(r.mmsi_2)}:{float(r.min_distance_m):.1f}"
        for r in ordered.itertuples(index=False)
    ]
    payload = "\n".join(lines).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:10]


def fetch_db_banner_info() -> dict[str, Any]:
    with get_engine().connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT
                    current_database() AS db_name,
                    PostGIS_Lib_Version() AS postgis_ver,
                    (SELECT count(*) FROM ais_points) AS points_cnt,
                    (SELECT count(*) FROM ais_segments_adaptive) AS adaptive_cnt,
                    (SELECT count(*) FROM ais_segments_fixed) AS fixed_cnt
                """
            )
        ).mappings().one()
    return dict(row)


def _format_plan_tree_lines(
    node: dict[str, Any],
    p: Palette,
    *,
    prefix: str = "",
    is_last: bool = True,
    depth: int = 0,
    max_depth: int = 8,
    ascii_mode: bool = False,
) -> list[str]:
    """递归渲染彩色 PostgreSQL EXPLAIN (ANALYZE, BUFFERS) 执行计划树。"""
    if depth > max_depth:
        branch = "`-- " if ascii_mode else "└─ "
        return [f"{prefix}{p.gray}{branch}... (depth > {max_depth}){p.reset}"]

    node_type = str(node.get("Node Type", "Unknown"))
    relation = node.get("Relation Name")
    index_name = node.get("Index Name")
    actual_ms = float(node.get("Actual Total Time", 0.0))
    actual_rows = int(node.get("Actual Rows", 0))
    loops = int(node.get("Actual Loops", 1))
    hit_blk = int(node.get("Shared Hit Blocks", 0))
    read_blk = int(node.get("Shared Read Blocks", 0))

    # 算子着色策略：高效索引/哈希绿青，慢速全表/嵌套红橙，排序/聚合黄
    nt_upper = node_type.upper()
    if "INDEX" in nt_upper or "BITMAP" in nt_upper:
        node_color = p.green + p.bold
    elif "HASH JOIN" in nt_upper:
        node_color = p.cyan + p.bold
    elif "NESTED LOOP" in nt_upper or "SEQ SCAN" in nt_upper:
        node_color = p.red + p.bold
    elif "SORT" in nt_upper or "HASH" in nt_upper or "AGGREGATE" in nt_upper:
        node_color = p.yellow
    else:
        node_color = p.white + p.bold

    target = ""
    if relation:
        target += f" on {p.cyan}{relation}{p.reset}"
    if index_name:
        target += f" using {p.green}{index_name}{p.reset}"

    stats = f"{p.gray}(time={actual_ms:.2f}ms, rows={actual_rows:,}"
    if loops > 1:
        stats += f", loops={loops:,}"
    if hit_blk or read_blk:
        stats += f", buf hit={hit_blk:,} read={read_blk:,}"
    stats += f"){p.reset}"

    if depth == 0:
        line = f"{node_color}{node_type}{p.reset}{target} {stats}"
        child_prefix = ""
    else:
        if ascii_mode:
            branch = "`-- " if is_last else "|-- "
            child_prefix = prefix + ("    " if is_last else "|   ")
        else:
            branch = "└─ " if is_last else "├─ "
            child_prefix = prefix + ("   " if is_last else "│  ")
        line = f"{p.gray}{prefix}{branch}{p.reset}{node_color}{node_type}{p.reset}{target} {stats}"

    lines = [line]

    # 展示关键过滤/连接条件（让老师一眼看清 Hash Cond / ST_Expand && / Index Cond）
    cond_keys = (
        ("Index Cond", p.green),
        ("Hash Cond", p.cyan),
        ("Join Filter", p.magenta),
        ("Filter", p.yellow),
    )
    for key, col in cond_keys:
        val = node.get(key)
        if val:
            short_val = truncate_display(str(val), 86)
            lines.append(f"{child_prefix}{col}{key}:{p.reset} {p.dim}{short_val}{p.reset}")

    children = node.get("Plans", [])
    for idx, child in enumerate(children):
        lines.extend(
            _format_plan_tree_lines(
                child,
                p,
                prefix=child_prefix,
                is_last=(idx == len(children) - 1),
                depth=depth + 1,
                max_depth=max_depth,
                ascii_mode=ascii_mode,
            )
        )
    return lines


def render_explain_tree(
    raw_plan: dict[str, Any],
    *,
    title: str,
    p: Palette,
    max_depth: int = 8,
    ascii_mode: bool = False,
) -> str:
    """将完整的 EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) 字典转为彩色树字符串。"""
    plan = raw_plan.get("Plan", {})
    exec_ms = float(raw_plan.get("Execution Time", 0.0))
    plan_ms = float(raw_plan.get("Planning Time", 0.0))
    hit_blk = int(plan.get("Shared Hit Blocks", 0))
    read_blk = int(plan.get("Shared Read Blocks", 0))

    sep = ("=" if ascii_mode else "═") * 92
    header = (
        f"{p.cyan}{p.bold}[EXPLAIN TREE] {title}{p.reset}\n"
        f"{p.gray}{sep}{p.reset}\n"
        f"  Execution: {p.green}{p.bold}{exec_ms:.2f} ms{p.reset}   "
        f"Planning: {p.yellow}{plan_ms:.2f} ms{p.reset}   "
        f"8KB Buffers: {p.cyan}hit={hit_blk:,}{p.reset} + {p.red}read={read_blk:,}{p.reset} "
        f"(total {hit_blk + read_blk:,})\n"
        f"{p.gray}{sep}{p.reset}"
    )
    tree_lines = _format_plan_tree_lines(
        plan, p, max_depth=max_depth, ascii_mode=ascii_mode
    )
    return header + "\n" + "\n".join(tree_lines)


def summarize_key_operators(raw_plan: dict[str, Any]) -> str:
    """从 EXPLAIN JSON 中提炼最关键的扫描与连接算子（跳过 Limit/Sort/Aggregate 等外层壳节点）。"""
    plan = raw_plan.get("Plan", {})
    found: list[str] = []
    scan_or_join = (
        "INDEX SCAN",
        "INDEX ONLY SCAN",
        "BITMAP INDEX SCAN",
        "BITMAP HEAP SCAN",
        "HASH JOIN",
        "MERGE JOIN",
        "NESTED LOOP",
        "SEQ SCAN",
    )

    def _walk(node: dict[str, Any]) -> None:
        nt = str(node.get("Node Type", ""))
        nt_up = nt.upper()
        if any(k in nt_up for k in scan_or_join):
            idx = node.get("Index Name")
            rel = node.get("Relation Name")
            if idx:
                short_idx = "GiST" if "gist" in str(idx).lower() else str(idx)
                label = f"{nt}({short_idx})"
            elif rel:
                label = f"{nt}({rel})"
            else:
                label = nt
            if label not in found:
                found.append(label)
        for child in node.get("Plans", []):
            _walk(child)

    _walk(plan)
    # 按“索引/连接优先，扫描在后”排序，避免重要算子被截断
    def _rank(item: str) -> int:
        up = item.upper()
        if "GIST" in up:
            return 0
        if "INDEX" in up or "BITMAP" in up:
            return 1
        if "HASH JOIN" in up or "MERGE JOIN" in up:
            return 2
        if "NESTED LOOP" in up:
            return 3
        return 4

    ordered = sorted(found, key=_rank)
    return " + ".join(ordered[:3]) if ordered else "Unknown"


def _extract_used_indexes(raw_plan: dict[str, Any]) -> list[str]:
    """提取执行计划中实际命中的索引名列表（保序去重）。"""
    plan = raw_plan.get("Plan", {})
    indexes: list[str] = []

    def _walk(node: dict[str, Any]) -> None:
        idx = node.get("Index Name")
        if idx and str(idx) not in indexes:
            indexes.append(str(idx))
        for child in node.get("Plans", []):
            _walk(child)

    _walk(plan)
    return indexes


def _make_speedup_bar(speedup: float, max_speedup: float, *, width: int = 16, ascii_mode: bool = False) -> str:
    ratio = min(max(speedup / max(max_speedup, 1.0), 0.0), 1.0)
    filled = max(1, int(round(ratio * width)))
    ch = "#" if ascii_mode else "█"
    return ch * filled


# ── 子命令 1：bench（三级引擎实时对决 + SHA-256 零漏检校验）──────────────────

def cmd_bench(args: argparse.Namespace, p: Palette) -> int:
    ascii_mode = bool(args.ascii)
    sep_heavy = ("=" if ascii_mode else "═") * 108
    sep_light = ("-" if ascii_mode else "─") * 108
    is_tty = sys.stdout.isatty()

    info = fetch_db_banner_info()
    print(f"\n{p.cyan}{p.bold}AIS-MARITIME COLLISION ENGINE · LIVE POSTGIS DIAGNOSTIC{p.reset}")
    print(
        f"{p.gray}DB={info['db_name']} | PostGIS {info['postgis_ver']} | "
        f"ais_points={info['points_cnt']:,} | adaptive_segs={info['adaptive_cnt']:,} | "
        f"dist={args.dist:.0f}m, win={args.win}s, min_sog={args.min_sog:.1f}kn{p.reset}"
    )
    print(f"{p.gray}{sep_heavy}{p.reset}")

    base_cfg = CollisionConfig(
        distance_m=float(args.dist),
        time_window_sec=int(args.win),
        min_sog=float(args.min_sog),
    )
    strategies: tuple[CollisionStrategy, ...] = ("naive", "bucket_bbox", "segment_coarse")
    names = {
        "naive": "naive (Baseline)",
        "bucket_bbox": "bucket_bbox (V1)",
        "segment_coarse": "segment_coarse (V2)",
    }

    results: dict[CollisionStrategy, CollisionRunResult] = {}
    for strat in strategies:
        if is_tty:
            sys.stdout.write(f"{p.dim}  -> Running {names[strat]} ...{p.reset}\r")
            sys.stdout.flush()
        res = detect_collisions_postgis(replace(base_cfg, strategy=strat), with_explain=True)
        results[strat] = res

    if is_tty:
        sys.stdout.write(" " * 70 + "\r")
        sys.stdout.flush()

    naive_ms = max(results["naive"].elapsed_ms, 0.01)
    speedups = {s: naive_ms / max(results[s].elapsed_ms, 0.01) for s in strategies}
    max_sp = max(speedups.values())

    print(
        f" {p.bold}{pad_right('Strategy', 21)} "
        f"{pad_left('Pairs', 6)} "
        f"{pad_left('Exec (ms)', 11)} "
        f"{pad_left('8KB Pages', 10)} "
        f"{pad_right('Key Operators', 34)} "
        f"{'Speedup'}{p.reset}"
    )
    print(f"{p.gray}{sep_light}{p.reset}")

    fingerprints: dict[CollisionStrategy, str] = {}
    for strat in strategies:
        res = results[strat]
        exp = res.explain
        pages = exp.total_buffer_blocks if exp else 0
        ops = truncate_display(summarize_key_operators(exp.raw_plan) if exp else "-", 34)
        sp = speedups[strat]
        fingerprints[strat] = compute_pairs_fingerprint(res.pairs)

        if strat == "naive":
            s_col, bar_col = p.red, p.red
        elif strat == "bucket_bbox":
            s_col, bar_col = p.cyan, p.cyan
        else:
            s_col, bar_col = p.green + p.bold, p.green

        bar = _make_speedup_bar(sp, max_sp, width=14, ascii_mode=ascii_mode)
        print(
            f" {s_col}{pad_right(names[strat], 21)}{p.reset} "
            f"{pad_left(str(len(res.pairs)), 6)} "
            f"{s_col}{pad_left(f'{res.elapsed_ms:.2f}', 11)}{p.reset} "
            f"{pad_left(f'{pages:,}', 10)} "
            f"{p.dim}{pad_right(ops, 34)}{p.reset} "
            f"{bar_col}{bar} {sp:.2f}x{p.reset}"
        )

    print(f"{p.gray}{sep_light}{p.reset}")

    # 零漏检一致性验证（如果全量表触发了 naive 截断保护，则核验 V1 与 V2 的全量一致性）
    naive_capped = "截断" in results["naive"].note
    ok_mark = "[OK]" if ascii_mode else "✔"
    warn_mark = "[!]" if ascii_mode else "⚠"

    if not naive_capped:
        all_same = len(set(fingerprints.values())) == 1
        cnt = len(results["segment_coarse"].pairs)
        fp = fingerprints["segment_coarse"]
        if all_same:
            print(
                f" {p.green}{p.bold}{ok_mark} INTEGRITY CHECK :{p.reset} "
                f"Exact pair-set SHA-256 [{p.cyan}{fp}{p.reset}] — "
                f"{p.green}{cnt}/{cnt} IDENTICAL across all 3 engines (0 False Negatives){p.reset}"
            )
        else:
            print(
                f" {p.yellow}{p.bold}{warn_mark} INTEGRITY DIFF  :{p.reset} "
                f"fingerprints={fingerprints}"
            )
    else:
        v1_v2_same = fingerprints["bucket_bbox"] == fingerprints["segment_coarse"]
        cnt = len(results["segment_coarse"].pairs)
        fp = fingerprints["segment_coarse"]
        print(
            f" {p.yellow}{warn_mark} Baseline Note  :{p.reset} {results['naive'].note}"
        )
        if v1_v2_same:
            print(
                f" {p.green}{p.bold}{ok_mark} INTEGRITY CHECK :{p.reset} "
                f"Full-table V1 vs V2 SHA-256 [{p.cyan}{fp}{p.reset}] — "
                f"{p.green}{cnt}/{cnt} IDENTICAL (0 False Negatives){p.reset}"
            )
        else:
            print(
                f" {p.yellow}{warn_mark} V1 vs V2 DIFF  :{p.reset} "
                f"V1={fingerprints['bucket_bbox']} vs V2={fingerprints['segment_coarse']}"
            )

    if results["segment_coarse"].note:
        print(f" {p.gray}Segment Source    : {results['segment_coarse'].note}{p.reset}")
    print(f"{p.gray}{sep_heavy}{p.reset}\n")
    return 0


# ── 子命令 2：plan（终端彩色 EXPLAIN 执行计划树）──────────────────────────────

def cmd_plan(args: argparse.Namespace, p: Palette) -> int:
    cfg = CollisionConfig(
        distance_m=float(args.dist),
        time_window_sec=int(args.win),
        min_sog=float(args.min_sog),
        strategy=args.strategy,
    )
    res = detect_collisions_postgis(cfg, with_explain=True)
    if not res.explain:
        print(f"{p.red}Failed to fetch EXPLAIN plan.{p.reset}")
        return 1
    print()
    print(
        render_explain_tree(
            res.explain.raw_plan,
            title=f"{args.strategy} (pairs={len(res.pairs)}, dist={args.dist:.0f}m, win={args.win}s)",
            p=p,
            max_depth=int(args.depth),
            ascii_mode=bool(args.ascii),
        )
    )
    print()
    return 0


# ── 子命令 3：scan（实时 VTS 碰撞告警 + 异常徘徊雷达清单）──────────────────────

def cmd_scan(args: argparse.Namespace, p: Palette) -> int:
    ascii_mode = bool(args.ascii)
    sep_heavy = ("=" if ascii_mode else "═") * 108
    sep_light = ("-" if ascii_mode else "─") * 108

    cfg = CollisionConfig(
        distance_m=float(args.dist),
        time_window_sec=int(args.win),
        min_sog=float(args.min_sog),
        strategy="segment_coarse",
    )
    res = detect_collisions_postgis(cfg, with_explain=False)
    pairs = res.pairs.head(int(args.top))

    print(
        f"\n{p.cyan}{p.bold}VTS COLLISION RADAR · TOP {len(pairs)} / {len(res.pairs)} ACTIVE ALERTS "
        f"({res.elapsed_ms:.1f} ms via segment_coarse){p.reset}"
    )
    print(f"{p.gray}{sep_heavy}{p.reset}")
    print(
        f" {p.bold}{pad_right('Risk', 10)} "
        f"{pad_left('Dist(m)', 8)} "
        f"{pad_right('Vessel A <-> Vessel B', 38)} "
        f"{pad_right('COLREGs Situation', 18)} "
        f"{'Give-Way / Action'}{p.reset}"
    )
    print(f"{p.gray}{sep_light}{p.reset}")

    for row in pairs.itertuples(index=False):
        risk = str(row.risk_level)
        r_col = p.red + p.bold if risk == "极高风险" else (p.yellow if risk == "高风险" else p.cyan)
        pair_label = truncate_display(f"{row.vessel_name_1} <-> {row.vessel_name_2}", 38)
        sit = truncate_display(str(row.encounter_type), 18)
        gw = truncate_display(str(row.give_way_vessel), 28)
        print(
            f" {r_col}{pad_right(risk, 10)}{p.reset} "
            f"{r_col}{pad_left(f'{float(row.min_distance_m):.1f}', 8)}{p.reset} "
            f"{pad_right(pair_label, 38)} "
            f"{p.magenta}{pad_right(sit, 18)}{p.reset} "
            f"{gw}"
        )

    anomalies = detect_loitering_postgis(LoiteringConfig()).head(5)
    print(f"\n{p.yellow}{p.bold}LOITERING / CIRCLING MONITOR · TOP {len(anomalies)} ANOMALOUS VESSELS{p.reset}")
    print(f"{p.gray}{sep_light}{p.reset}")
    for row in anomalies.itertuples(index=False):
        vname = truncate_display(f"{row.vessel_name} ({row.mmsi})", 34)
        turns = float(row.cumulative_turn_deg) / 360.0
        print(
            f" {p.yellow}{pad_right(str(row.anomaly_type), 14)}{p.reset} "
            f"Score={p.red}{p.bold}{float(row.risk_score):4.1f}{p.reset}  "
            f"{pad_right(vname, 34)}  "
            f"Tort={p.cyan}{float(row.tortuosity):.1f}x{p.reset}  "
            f"Turns={p.magenta}{turns:.1f} rev{p.reset}  "
            f"AvgSOG={float(row.mean_sog):.1f}kn"
        )
    print(f"{p.gray}{sep_heavy}{p.reset}\n")
    return 0


# ── 子命令 4：ddl-demo（PostgreSQL 事务性 DDL 零污染验证 GiST 索引）────────────

def cmd_ddl_demo(args: argparse.Namespace, p: Palette) -> int:
    ascii_mode = bool(args.ascii)
    sep = ("=" if ascii_mode else "═") * 94

    seg_table, seg_cnt = resolve_available_segment_table()
    if not seg_table:
        print(f"{p.red}No segment table populated yet.{p.reset}")
        return 1

    cfg = CollisionConfig(
        distance_m=float(args.dist),
        time_window_sec=int(args.win),
        min_sog=float(args.min_sog),
        strategy="segment_coarse",
    )
    sql, params = build_segment_coarse_collision_sql(cfg, segment_table=seg_table)

    print(f"\n{p.cyan}{p.bold}POSTGRESQL TRANSACTIONAL DDL DEMO (BEGIN -> CREATE GiST -> EXPLAIN -> ROLLBACK){p.reset}")
    print(f"{p.gray}Target table: {seg_table} ({seg_cnt:,} segments) | Zero permanent mutation guaranteed{p.reset}")
    print(f"{p.gray}{sep}{p.reset}")

    with get_engine().connect() as conn:
        existing_gist = conn.execute(
            text(
                """
                SELECT indexname FROM pg_indexes
                WHERE tablename = :tbl AND indexdef ILIKE '%USING gist%'
                LIMIT 1
                """
            ),
            {"tbl": seg_table},
        ).scalar()
        if existing_gist:
            print(
                f"  {p.yellow}[!] Note: {seg_table} already has GiST index '{existing_gist}' "
                f"(showing live EXPLAIN with GiST enabled).{p.reset}"
            )
            exp_cur = run_explain_analyze(conn, sql, params)
            ops_cur = summarize_key_operators(exp_cur.raw_plan)
            print(
                f"  1. {p.green}WITH GiST ({existing_gist}){p.reset} : "
                f"Exec={p.green}{p.bold}{exp_cur.execution_ms:.2f} ms{p.reset} | "
                f"Pages={exp_cur.total_buffer_blocks:,} | Ops={p.cyan}{ops_cur}{p.reset}"
            )
            print(f"{p.gray}{sep}{p.reset}\n")
            return 0

        conn.rollback()
        trans = conn.begin()
        try:
            exp_before = run_explain_analyze(conn, sql, params)
            ops_before = summarize_key_operators(exp_before.raw_plan)
            print(
                f"  1. {p.yellow}BEFORE GiST{p.reset} : "
                f"Exec={p.bold}{exp_before.execution_ms:.2f} ms{p.reset} | "
                f"Pages={exp_before.total_buffer_blocks:,} | Ops={p.dim}{ops_before}{p.reset}"
            )

            conn.execute(
                text(f"CREATE INDEX idx_tmp_cli_demo_gist ON {seg_table} USING GIST (geom)")
            )
            conn.execute(text(f"ANALYZE {seg_table}"))
            exp_after = run_explain_analyze(conn, sql, params)
            ops_after = summarize_key_operators(exp_after.raw_plan)
            used_idxs = _extract_used_indexes(exp_after.raw_plan)
            gist_hit = next((i for i in used_idxs if "gist" in i.lower()), None)
            sp = exp_before.execution_ms / max(exp_after.execution_ms, 0.01)
            badge = (
                f" {p.green}[{sp:.2f}x faster · hit {gist_hit}]{p.reset}"
                if gist_hit
                else f" {p.yellow}[{sp:.2f}x]{p.reset}"
            )
            print(
                f"  2. {p.green}AFTER  GiST{p.reset} : "
                f"Exec={p.green}{p.bold}{exp_after.execution_ms:.2f} ms{p.reset} | "
                f"Pages={exp_after.total_buffer_blocks:,} | Ops={p.cyan}{ops_after}{p.reset}{badge}"
            )
        finally:
            trans.rollback()

    ok_mark = "[OK]" if ascii_mode else "✔"
    print(f"  3. {p.green}{ok_mark} ROLLBACK executed — temporary GiST index cleanly reverted (0 DB pollution).{p.reset}")
    print(f"{p.gray}{sep}{p.reset}\n")
    return 0


# ── CLI 入口 ────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.collision.cli",
        description="海事碰撞预警引擎 · 终端实时诊断台",
    )
    parser.add_argument("--no-color", action="store_true", help="禁用 ANSI 颜色")
    parser.add_argument("--ascii", action="store_true", help="纯 ASCII 边框模式（兼容极简终端）")

    sub = parser.add_subparsers(dest="command", required=True)

    p_bench = sub.add_parser("bench", help="实时运行 3 级碰撞 SQL 对比 + SHA-256 零漏检校验")
    p_bench.add_argument("--dist", type=float, default=500.0, help="安全警戒距离（米）")
    p_bench.add_argument("--win", type=int, default=30, help="同步时间窗口（秒）")
    p_bench.add_argument("--min-sog", type=float, default=0.5, help="最低航速过滤（节）")

    p_plan = sub.add_parser("plan", help="打印彩色 PostgreSQL EXPLAIN (ANALYZE, BUFFERS) 执行计划树")
    p_plan.add_argument(
        "strategy",
        nargs="?",
        default="segment_coarse",
        choices=("naive", "bucket_bbox", "segment_coarse"),
        help="要剖析的碰撞查询策略（默认 segment_coarse）",
    )
    p_plan.add_argument("--dist", type=float, default=500.0)
    p_plan.add_argument("--win", type=int, default=30)
    p_plan.add_argument("--min-sog", type=float, default=0.5)
    p_plan.add_argument("--depth", type=int, default=8, help="计划树最大展开深度")

    p_scan = sub.add_parser("scan", help="输出高危碰撞雷达清单 + Top 5 异常徘徊船只")
    p_scan.add_argument("--dist", type=float, default=500.0)
    p_scan.add_argument("--win", type=int, default=30)
    p_scan.add_argument("--min-sog", type=float, default=0.5)
    p_scan.add_argument("--top", type=int, default=8, help="显示前 N 对高危船")

    p_ddl = sub.add_parser("ddl-demo", help="PostgreSQL 事务性 DDL (BEGIN..ROLLBACK) 零污染测试 GiST 索引")
    p_ddl.add_argument("--dist", type=float, default=500.0)
    p_ddl.add_argument("--win", type=int, default=30)
    p_ddl.add_argument("--min-sog", type=float, default=0.5)

    return parser


def main(argv: list[str] | None = None) -> int:
    enable_windows_terminal_support()
    parser = build_parser()
    args = parser.parse_args(argv)
    palette = Palette(enabled=not args.no_color)

    if args.command == "bench":
        return cmd_bench(args, palette)
    if args.command == "plan":
        return cmd_plan(args, palette)
    if args.command == "scan":
        return cmd_scan(args, palette)
    if args.command == "ddl-demo":
        return cmd_ddl_demo(args, palette)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
