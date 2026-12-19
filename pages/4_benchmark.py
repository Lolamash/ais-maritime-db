"""页面 4：数据库性能实验室（同学 D 负责）。

核心实验：
1. 存储结构与分段 I/O 对照（第 5 章）：原始散点 vs 固定 30min 轨迹段 vs 自适应轨迹段；
2. 偏斜海域 7 档多维空间索引全景对决（第 9/10 章）：无索引 / 复合 B-tree / Z-Curve Geohash /
   GiST / SP-GiST / 未聚簇 BRIN / Geohash 空间聚簇 BRIN，支持无缝沿用页面 2 手画围栏；
3. 高频并发写放大压测（第 6/8 章）：多线程流式写入下的吞吐量、P50/P95 延迟与 WAL 写放大；
4. 读写权衡象限总结与实验报告数据导出。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.benchmark.geohash_cover import polygon_wkt_to_geohash_ranges
from src.benchmark.hot_cold import (
    HotColdBenchConfig,
    hot_cold_rows_to_df,
    run_hot_cold_benchmark,
)
from src.benchmark.index_bench import (
    discover_query_scenarios,
    index_rows_to_df,
    normalize_polygon_wkt,
    run_index_panorama,
    run_storage_comparison,
    storage_rows_to_df,
)
from src.benchmark.models import INDEX_PROFILES, WRITE_PROFILES, QueryScenario, WriteBenchConfig
from src.benchmark.setup_tables import (
    BenchTableStatus,
    collect_dataset_metadata,
    get_benchmark_tables_status,
    probe_postgres_tcp,
    setup_benchmark_tables,
)
from src.benchmark.write_bench import run_write_stress_benchmark, write_rows_to_df
from src.common.db import query_df

st.set_page_config(page_title="数据库性能实验室", page_icon="📊", layout="wide")


def format_bytes(num_bytes: float) -> str:
    size = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024.0 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"


def check_db_and_bench_status() -> tuple[bool, str, BenchTableStatus | None]:
    reachable, err = probe_postgres_tcp(timeout=1.5)
    if not reachable:
        return False, err, None
    try:
        info = query_df(
            """
            SELECT current_database() AS db_name,
                   PostGIS_Version() AS postgis_version
            """
        ).iloc[0]
        status = get_benchmark_tables_status()
        msg = f"{info['db_name']} / PostGIS {info['postgis_version']}"
        return True, msg, status
    except Exception as exc:
        return False, str(exc).splitlines()[0], None


SHORT_STORAGE_LABELS = {
    "points": "原始散点",
    "fixed": "固定 30min 段",
    "adaptive": "自适应分段",
}

SHORT_INDEX_LABELS = {
    "noidx": "无索引",
    "btree": "复合 B-tree",
    "geohash": "Geohash",
    "gist": "GiST",
    "spgist": "SP-GiST",
    "brin_raw": "BRIN(未聚簇)",
    "brin_clustered": "BRIN(聚簇)",
}

SHORT_WRITE_LABELS = {
    "none": "仅主键基线",
    "brin_time": "时间 BRIN",
    "gist": "GiST 空间",
    "multi_index": "4 索引叠加",
}


def _short_label(series: pd.Series, mapping: dict[str, str], fallback: pd.Series) -> list[str]:
    return [mapping.get(str(k), str(fb)) for k, fb in zip(series, fallback)]


def _build_storage_charts(df: pd.DataFrame) -> tuple[go.Figure, go.Figure]:
    x_labels = _short_label(df["variant"], SHORT_STORAGE_LABELS, df["label"])
    tbl_mb = (df["table_bytes"] / (1024 * 1024)).round(3)
    idx_mb = (df["index_bytes"] / (1024 * 1024)).round(3)
    total_text = [format_bytes(v) for v in df["total_bytes"]]

    size_fig = go.Figure()
    size_fig.add_trace(
        go.Bar(
            name="堆表体积",
            x=x_labels,
            y=tbl_mb,
            marker_color="#38bdf8",
        )
    )
    size_fig.add_trace(
        go.Bar(
            name="GiST 索引",
            x=x_labels,
            y=idx_mb,
            marker_color="#fb923c",
            text=total_text,
            textposition="outside",
        )
    )
    size_fig.update_layout(
        title=dict(text="存储体积对比（堆表 + GiST 索引）", y=0.97, x=0.0, xanchor="left"),
        barmode="stack",
        height=370,
        margin=dict(l=16, r=16, t=82, b=36),
        yaxis_title="存储空间 (MB)",
        yaxis=dict(rangemode="tozero", automargin=True),
        xaxis=dict(tickangle=0, automargin=True),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0.0),
    )

    io_fig = go.Figure()
    io_fig.add_trace(
        go.Bar(
            name="缓冲命中页 (Hit)",
            x=x_labels,
            y=df["shared_hit_blocks"],
            marker_color="#60a5fa",
        )
    )
    io_fig.add_trace(
        go.Bar(
            name="磁盘读页 (Read)",
            x=x_labels,
            y=df["shared_read_blocks"],
            marker_color="#f97316",
            text=[f"{int(v)} 页" for v in df["total_buffer_blocks"]],
            textposition="outside",
        )
    )
    io_fig.update_layout(
        title=dict(text="同围栏访问页数（8KB/页）", y=0.97, x=0.0, xanchor="left"),
        barmode="stack",
        height=370,
        margin=dict(l=16, r=16, t=82, b=36),
        yaxis_title="访问数据页数",
        yaxis=dict(rangemode="tozero", automargin=True),
        xaxis=dict(tickangle=0, automargin=True),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0.0),
    )
    return size_fig, io_fig


def _build_index_charts(df: pd.DataFrame) -> tuple[go.Figure, go.Figure, go.Figure]:
    color_map = {
        "noidx": "#ef4444",
        "btree": "#f59e0b",
        "geohash": "#a855f7",
        "gist": "#22c55e",
        "spgist": "#14b8a6",
        "brin_raw": "#f97316",
        "brin_clustered": "#38bdf8",
    }
    colors = [color_map.get(k, "#60a5fa") for k in df["index_key"]]
    x_labels = _short_label(df["index_key"], SHORT_INDEX_LABELS, df["label"])
    hover_ranges = [
        f"<b>{lbl}</b><br>中位数: {med:.3f} ms<br>范围: {lo:.3f} ~ {hi:.3f} ms<extra></extra>"
        for lbl, med, lo, hi in zip(df["label"], df["median_ms"], df["min_ms"], df["max_ms"])
    ]

    max_ms_val = float(df["median_ms"].max()) if not df.empty else 1.0
    time_fig = go.Figure(
        go.Bar(
            x=x_labels,
            y=df["median_ms"],
            marker_color=colors,
            text=df["median_ms"].map(lambda v: f"{v:.2f} ms"),
            textposition="outside",
            hovertemplate=hover_ranges,
        )
    )
    time_fig.update_layout(
        title=dict(text="围栏查询中位耗时 (ms，越低越快)", y=0.97, x=0.0, xanchor="left"),
        height=380,
        margin=dict(l=16, r=16, t=72, b=46),
        yaxis_title="Execution Time (ms)",
        yaxis=dict(range=[0, max_ms_val * 1.22]),
        xaxis=dict(tickangle=-25, automargin=True),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )

    max_blk = int(df["total_buffer_blocks"].max()) if not df.empty else 10
    io_fig = go.Figure()
    io_fig.add_trace(
        go.Bar(
            name="缓冲命中页 (Hit)",
            x=x_labels,
            y=df["shared_hit_blocks"],
            marker_color="#60a5fa",
        )
    )
    io_fig.add_trace(
        go.Bar(
            name="磁盘读页 (Read)",
            x=x_labels,
            y=df["shared_read_blocks"],
            marker_color="#f97316",
            text=[f"{int(v)}" for v in df["total_buffer_blocks"]],
            textposition="outside",
        )
    )
    io_fig.update_layout(
        title=dict(text="数据页访问量对比 (8KB/页)", y=0.97, x=0.0, xanchor="left"),
        barmode="stack",
        height=380,
        margin=dict(l=16, r=16, t=82, b=46),
        yaxis_title="访问页数 (Blocks)",
        yaxis=dict(range=[0, max(max_blk * 1.22, 10)]),
        xaxis=dict(tickangle=-25, automargin=True),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0.0),
    )

    size_mb = (df["index_bytes"] / (1024 * 1024)).round(3)
    max_sz = float(size_mb.max()) if not size_mb.empty else 1.0
    idx_size_fig = go.Figure(
        go.Bar(
            name="索引物理体积",
            x=x_labels,
            y=size_mb,
            marker_color="#818cf8",
            text=df["index_bytes"].map(format_bytes),
            textposition="outside",
        )
    )
    idx_size_fig.update_layout(
        title=dict(text="索引物理体积对比（BRIN 为 KB 级 vs 树形索引 MB 级）", y=0.97, x=0.0, xanchor="left"),
        height=340,
        margin=dict(l=16, r=16, t=62, b=36),
        yaxis_title="索引体积 (MB)",
        yaxis=dict(range=[0, max(max_sz * 1.24, 0.1)]),
        xaxis=dict(tickangle=0, automargin=True),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    return time_fig, io_fig, idx_size_fig


def _build_skew_compare_chart(port_df: pd.DataFrame, ocean_df: pd.DataFrame) -> go.Figure:
    px = _short_label(port_df["index_key"], SHORT_INDEX_LABELS, port_df["label"])
    ox = _short_label(ocean_df["index_key"], SHORT_INDEX_LABELS, ocean_df["label"])
    max_y = max(float(port_df["median_ms"].max()), float(ocean_df["median_ms"].max()), 1.0)
    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            name="港口极高密区 (ms)",
            x=px,
            y=port_df["median_ms"],
            marker_color="#ef4444",
            text=port_df["median_ms"].map(lambda v: f"{v:.2f}"),
            textposition="outside",
        )
    )
    fig.add_trace(
        go.Bar(
            name="远洋稀疏区 (ms)",
            x=ox,
            y=ocean_df["median_ms"],
            marker_color="#38bdf8",
            text=ocean_df["median_ms"].map(lambda v: f"{v:.2f}"),
            textposition="outside",
        )
    )
    fig.update_layout(
        title=dict(text="空间偏斜对照：港口极高密区 vs 远洋稀疏区 (ms)", y=0.97, x=0.0, xanchor="left"),
        barmode="group",
        height=390,
        margin=dict(l=16, r=16, t=82, b=40),
        yaxis_title="中位数耗时 (ms)",
        yaxis=dict(range=[0, max_y * 1.22]),
        xaxis=dict(tickangle=0, automargin=True),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0.0),
    )
    return fig


def _build_write_charts(df: pd.DataFrame) -> tuple[go.Figure, go.Figure, go.Figure]:
    base_rps = float(df.loc[df["profile_key"] == "none", "throughput_rps"].iloc[0]) if (df["profile_key"] == "none").any() else float(df["throughput_rps"].max())
    colors = ["#22c55e", "#38bdf8", "#f59e0b", "#ef4444"][: len(df)]
    x_labels = _short_label(df["profile_key"], SHORT_WRITE_LABELS, df["label"])

    max_rps = float(df["throughput_rps"].max()) if not df.empty else 1.0
    tput_fig = go.Figure(
        go.Bar(
            x=x_labels,
            y=df["throughput_rps"],
            marker_color=colors,
            text=[
                f"{r / 1000:.1f}k/s ({r / max(base_rps, 1e-6) * 100:.0f}%)"
                if r >= 1000
                else f"{r:.0f}/s ({r / max(base_rps, 1e-6) * 100:.0f}%)"
                for r in df["throughput_rps"]
            ],
            textposition="outside",
        )
    )
    tput_fig.update_layout(
        title=dict(text="并发写入吞吐量（rows/sec，越高越强）", y=0.97, x=0.0, xanchor="left"),
        height=360,
        margin=dict(l=16, r=16, t=64, b=36),
        yaxis_title="写入吞吐量 (行/秒)",
        yaxis=dict(range=[0, max_rps * 1.22]),
        xaxis=dict(tickangle=0, automargin=True),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )

    wal_mb = (df["wal_bytes"] / (1024 * 1024)).round(2)
    max_wal = float(wal_mb.max()) if not wal_mb.empty else 1.0
    wal_fig = go.Figure(
        go.Bar(
            x=x_labels,
            y=wal_mb,
            marker_color="#fb923c",
            text=df["wal_bytes"].map(format_bytes),
            textposition="outside",
        )
    )
    wal_fig.update_layout(
        title=dict(text="WAL 日志写放大总量（MB，越低越小）", y=0.97, x=0.0, xanchor="left"),
        height=360,
        margin=dict(l=16, r=16, t=64, b=36),
        yaxis_title="WAL 写入量 (MB)",
        yaxis=dict(range=[0, max(max_wal * 1.22, 0.5)]),
        xaxis=dict(tickangle=0, automargin=True),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )

    lat_fig = go.Figure()
    lat_fig.add_trace(
        go.Bar(
            name="P50 批次延迟",
            x=x_labels,
            y=df["p50_batch_ms"],
            marker_color="#60a5fa",
            text=df["p50_batch_ms"].map(lambda v: f"{v:.0f}"),
            textposition="outside",
        )
    )
    lat_fig.add_trace(
        go.Bar(
            name="P95 批次延迟",
            x=x_labels,
            y=df["p95_batch_ms"],
            marker_color="#f43f5e",
            text=df["p95_batch_ms"].map(lambda v: f"{v:.0f}"),
            textposition="outside",
        )
    )
    max_lat = float(df["p95_batch_ms"].max()) if not df.empty else 1.0
    lat_fig.update_layout(
        title=dict(text="事务批次提交延迟 P50 / P95 (ms)", y=0.97, x=0.0, xanchor="left"),
        barmode="group",
        height=350,
        margin=dict(l=16, r=16, t=82, b=36),
        yaxis_title="批次延迟 (ms)",
        yaxis=dict(range=[0, max_lat * 1.22]),
        xaxis=dict(tickangle=0, automargin=True),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0.0),
    )
    return tput_fig, wal_fig, lat_fig


def _build_tradeoff_quadrant(index_df: pd.DataFrame, write_df: pd.DataFrame) -> go.Figure | None:
    """将读延迟（实验二）与写吞吐（实验三）映射在同一张象限图中。"""
    if index_df.empty or write_df.empty:
        return None

    idx_map = {str(r["index_key"]): r for _, r in index_df.iterrows()}
    wr_map = {str(r["profile_key"]): r for _, r in write_df.iterrows()}

    points: list[dict[str, Any]] = []
    # (展示名, 读指标键, 写指标键, 颜色, 是否为读/写组合示意, hover 附加口径说明)
    pairs = [
        (
            "无空间索引（全表扫描）",
            "noidx",
            "none",
            "#ef4444",
            False,
            "同构实测：无空间索引基线（写表含自增主键）",
        ),
        (
            "时间/未聚簇 BRIN（热表抗写｜组合示意）",
            "brin_raw",
            "brin_time",
            "#38bdf8",
            True,
            "读/写组合示意：读耗时取未聚簇空间 BRIN，写吞吐取时间 BRIN",
        ),
        (
            "GiST 空间索引（历史冷表抗查）",
            "gist",
            "gist",
            "#22c55e",
            False,
            "同构实测：单 GiST 空间索引读耗时与实时并发写吞吐",
        ),
    ]
    if "brin_clustered" in idx_map and "brin_time" in wr_map:
        pairs.append(
            (
                "空间聚簇 BRIN（归档只读｜组合示意）",
                "brin_clustered",
                "brin_time",
                "#a855f7",
                True,
                "读/写组合示意：读耗时取空间聚簇 BRIN，写吞吐参考热表时间 BRIN（需冷热分离离线按 Geohash 重排，不可直接实时乱序写）",
            )
        )
    if "gist" in idx_map and "multi_index" in wr_map:
        pairs.append(
            (
                "过度叠加 4 索引（反例｜组合示意）",
                "gist",
                "multi_index",
                "#f59e0b",
                True,
                "读/写组合示意：写吞吐为实测 4 索引叠加值，读耗时借用单 GiST 实测值（单次查询优化器仍择优走单个空间索引）",
            )
        )

    for name, r_key, w_key, color, is_composite, pairing_note in pairs:
        if r_key in idx_map and w_key in wr_map:
            r_row = idx_map[r_key]
            w_row = wr_map[w_key]
            points.append(
                {
                    "name": name,
                    "read_ms": float(r_row["median_ms"]),
                    "write_rps": float(w_row["throughput_rps"]),
                    "size_mb": max(float(r_row["index_bytes"]) / (1024 * 1024), 0.1),
                    "color": color,
                    "is_composite": is_composite,
                    "pairing_note": pairing_note,
                }
            )
    if not points:
        return None

    xs = [pt["read_ms"] for pt in points]
    ys = [pt["write_rps"] for pt in points]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    x_span = max(max_x - min_x, 1.0)
    y_span = max(max_y - min_y, max_y * 0.1, 100.0)
    mid_x = (min_x + max_x) / 2.0

    fig = go.Figure()
    for pt in points:
        # 左侧点文字向右偏移、右侧点文字向左偏移，彻底避免触碰左右边界裁剪
        tpos = "middle right" if pt["read_ms"] <= mid_x else "middle left"
        fig.add_trace(
            go.Scatter(
                x=[pt["read_ms"]],
                y=[pt["write_rps"]],
                mode="markers+text",
                name=pt["name"],
                text=[f"  {pt['name']}  "],
                textposition=tpos,
                cliponaxis=False,
                marker=dict(
                    symbol="diamond" if pt["is_composite"] else "circle",
                    size=max(14, min(38, 14 + pt["size_mb"] * 3)),
                    color=pt["color"],
                    line=dict(color="#ffffff", width=1.5),
                ),
                hovertemplate=(
                    f"<b>{pt['name']}</b><br>"
                    f"围栏读耗时: {pt['read_ms']:.2f} ms<br>"
                    f"并发写吞吐: {pt['write_rps']:,.0f} rows/s<br>"
                    f"索引体积: {pt['size_mb']:.2f} MB<br>"
                    f"口径说明: {pt['pairing_note']}<extra></extra>"
                ),
            )
        )
    fig.update_layout(
        title=dict(
            text="读写权衡象限图（越靠左上角越优；圆形=同构直测，菱形=读/写组合示意）",
            y=0.97,
            x=0.0,
            xanchor="left",
        ),
        height=410,
        margin=dict(l=24, r=24, t=64, b=36),
        xaxis_title="空间围栏查询中位耗时 (ms，越左越快)",
        yaxis_title="并发写入吞吐量 (rows/sec，越高越抗写)",
        xaxis=dict(range=[max(0.0, min_x - x_span * 0.12), max_x + x_span * 0.14]),
        yaxis=dict(range=[max(0.0, min_y - y_span * 0.25), max_y + y_span * 0.25]),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        showlegend=False,
    )
    return fig


# ── 页面头部与状态探测 ─────────────────────────────────────────────────────

st.title("📊 数据库性能实验室")
st.caption(
    "独立实验镜像表隔离评测 · 存储压缩与假阳性（Ch.5） · 7 档多维空间索引对决（Ch.9/10） · 并发写放大压测（Ch.6/8）"
)

db_ready, db_msg, bench_status = check_db_and_bench_status()

with st.sidebar:
    st.header("实验室控制台")
    st.subheader("1. 实验镜像表管理")
    max_rows_opt = st.number_input(
        "镜像表行数上限（0 = 全量）",
        min_value=0,
        max_value=5_000_000,
        value=0,
        step=100_000,
        help="默认 0 表示同步 ais_points 全量数据；开发期可限制行数加快构建。",
    )
    brin_ppr = st.select_slider(
        "BRIN pages_per_range",
        options=[8, 16, 32, 64, 128],
        value=64,
        help="每个 BRIN 块范围包含的 8KB 数据页数（默认 64，与 TaskD 报告一致）；未聚簇与空间聚簇组采用同一参数控制变量。",
    )
    if st.button(
        "初始化 / 重建 bench_* 镜像表",
        type="primary",
        disabled=not db_ready,
        use_container_width=True,
    ):
        prog_bar = st.progress(0.0, text="准备派生隔离实验表...")
        try:
            records = setup_benchmark_tables(
                max_rows=int(max_rows_opt) if max_rows_opt > 0 else None,
                pages_per_range=int(brin_ppr),
                include_segments=True,
                progress_cb=lambda r, m: prog_bar.progress(r, text=m),
            )
            st.success(f"已完成 {len(records)} 张实验表的构建与 ANALYZE。")
            st.rerun()
        except Exception as exc:
            st.error(f"初始化失败：{exc}")

    st.divider()
    st.subheader("2. 查询采样设置")
    repeats = st.slider("重复执行取中位数次数", min_value=3, max_value=9, value=5, step=2)
    warmup = st.slider("预热丢弃次数", min_value=0, max_value=3, value=1, step=1)
    max_gh_cells = st.slider(
        "Geohash 最大覆盖网格数",
        min_value=16,
        max_value=128,
        value=48,
        step=8,
        help="控制 Z-Curve 自适应分解精度：网格上限越大，前缀越细、粗筛越准，但 B-tree OR 区间数越多。",
    )

# 顶部状态条
if db_ready and bench_status is not None:
    live_ppr = bench_status.brin_pages_per_range
    ppr_note = f" ｜ BRIN `pages_per_range = {live_ppr}`" if live_ppr is not None else ""
    st.success(
        f"🟢 PostGIS 已连接：{db_msg} ｜ 业务点表 `{bench_status.source_points:,}` 行 ｜ "
        f"实验镜像表 `{len(bench_status.ready_point_tables)}/7` 点表、`{len(bench_status.ready_segment_tables)}/2` 轨迹段表{ppr_note}"
    )
    if bench_status.source_points < 100_000:
        st.warning(
            f"⚠️ 当前数据库仅含 `{bench_status.source_points:,}` 条船位（小样片模式），整表仅约 1~2 MB，各索引查询耗时均在数毫秒级。"
            "当前可完整跑通所有实验流程与一致性校验；若要观测到显著的索引分化与 I/O 降幅，请导入 100 万～200 万条 NOAA 全量数据后再重建镜像表。"
        )
    if not bench_status.points_ready:
        st.info("👉 实验镜像表尚未就绪，请在左侧边栏点击 **“初始化 / 重建 bench_* 镜像表”**（不会修改或锁定 A/B/C 的共享业务表）。")
    elif not bench_status.in_sync_with_source:
        st.info(
            f"ℹ️ 镜像表当前有 `{bench_status.bench_points_rows:,}` 行，与 `ais_points`（`{bench_status.source_points:,}` 行）不一致，可在左侧点击重建以同步。"
        )
else:
    st.error(f"🔴 数据库未连接：{db_msg}")
    st.markdown(
        "启动步骤：\n"
        "1. `docker compose up -d`\n"
        "2. `python scripts/ingest_ais.py data/sample/ais_sample_10k.csv`\n"
        "3. `python scripts/build_segments.py`\n"
        "4. `python -m src.benchmark.setup_tables`"
    )

# ── 准备查询场景（含页面 2 联动） ──────────────────────────────────────────

page2_wkt = st.session_state.get("zone_wkt")
scenarios: list[QueryScenario] = []
if db_ready:
    try:
        scenarios = discover_query_scenarios(page2_wkt=page2_wkt)
    except Exception:
        scenarios = []

if not scenarios:
    if page2_wkt:
        scenarios.append(
            QueryScenario(
                key="page2_drawn",
                name="页面 2 实时手画围栏",
                description="沿用同学 B 页面刚画出的多边形围栏",
                wkt=str(page2_wkt),
            )
        )
    scenarios.append(
        QueryScenario(
            key="default_gulf",
            name="默认墨西哥湾示例围栏",
            description="离线/空表默认多边形示例",
            wkt="POLYGON((-91.5 29.0, -90.5 29.0, -90.5 30.0, -91.5 30.0, -91.5 29.0))",
        )
    )

# 场景选择工具栏（供 Tab 1 与 Tab 2 共用）
scenario_options = [s.key for s in scenarios] + ["custom"]
scenario_map = {s.key: s for s in scenarios}

sc_col1, sc_col2 = st.columns([2.2, 3.0])
with sc_col1:
    selected_sc_key = st.selectbox(
        "选择围栏测试场景（支持自动热点 & 页面 2 手画联动）",
        options=scenario_options,
        format_func=lambda k: (
            "✍️ 自定义 WKT 多边形"
            if k == "custom"
            else (
                f"{scenario_map[k].name}"
                + (
                    f"（估算约 {scenario_map[k].point_estimate:,} 点 / {scenario_map[k].selectivity_pct:.2f}%）"
                    if scenario_map[k].point_estimate > 0
                    else ""
                )
            )
        ),
    )
if selected_sc_key == "custom":
    with sc_col2:
        active_wkt = st.text_area(
            "输入 EPSG:4326 多边形 WKT",
            value=scenarios[0].wkt,
            height=72,
        )
    active_scenario_name = "自定义多边形围栏"
else:
    chosen_sc = scenario_map[selected_sc_key]
    active_wkt = chosen_sc.wkt
    active_scenario_name = chosen_sc.name
    with sc_col2:
        st.caption(f"**当前场景说明**：{chosen_sc.description}")
        try:
            gh_preview = polygon_wkt_to_geohash_ranges(active_wkt, max_cells=int(max_gh_cells))
            st.caption(
                f"Z-Curve 预分解：精度 **P={gh_preview.precision}** · 覆盖 **{gh_preview.cell_count}** 网格 · "
                f"合并为 **{len(gh_preview.ranges)}** 段连续 B-tree 区间"
            )
        except Exception as exc:
            st.warning(f"WKT 解析提示：{exc}")

# ── 4 个核心实验室标签页 ───────────────────────────────────────────────────

tab_storage, tab_index, tab_write, tab_summary = st.tabs(
    [
        "💾 1. 存储与分段 I/O",
        "🌳 2. 7 档索引对决",
        "⚡ 3. 并发写放大",
        "🧭 4. 权衡总结与导出",
    ]
)

# ── Tab 1: 存储模型与分段假阳性对照 ────────────────────────────────────────
with tab_storage:
    st.subheader("原始散点 vs 固定 30 分钟轨迹段 vs 自适应轨迹段（均配 GiST 索引）")
    st.caption(
        "消除重复索引干扰，在同一围栏下实测三类存储结构的物理体积、逻辑访问页数、粗筛假阳性率与平均外接框面积。"
    )

    can_run_storage = bool(db_ready and bench_status and bench_status.points_ready)
    if st.button(
        "运行存储与分段 I/O 对照",
        type="primary",
        disabled=not can_run_storage,
    ):
        with st.spinner("正在执行三类存储结构的围栏查询与假阳性统计..."):
            s_rows = run_storage_comparison(
                active_wkt, repeats=int(repeats), warmup=int(warmup)
            )
            st.session_state["d_storage_df"] = storage_rows_to_df(s_rows)
            st.session_state["d_storage_scenario"] = active_scenario_name
    storage_df = st.session_state.get("d_storage_df", pd.DataFrame())

    if storage_df.empty:
        st.info("点击上方按钮即可运行存储结构对比（需先在左侧初始化实验镜像表并构建轨迹段表）。")
    else:
        if len(storage_df) < 3:
            st.warning("当前仅检测到部分存储表（如尚未运行 `scripts/build_segments.py`），展示已有表对照结果。")

        pts_rows = storage_df[storage_df["variant"] == "points"]
        adapt_rows = storage_df[storage_df["variant"] == "adaptive"]
        fixed_rows = storage_df[storage_df["variant"] == "fixed"]

        m1, m2, m3, m4 = st.columns(4)
        if not pts_rows.empty and not adapt_rows.empty:
            p0, a0 = pts_rows.iloc[0], adapt_rows.iloc[0]
            size_drop = (1.0 - float(a0["total_bytes"]) / max(float(p0["total_bytes"]), 1.0)) * 100.0
            io_drop = (1.0 - float(a0["total_buffer_blocks"]) / max(float(p0["total_buffer_blocks"]), 1.0)) * 100.0
            m1.metric("自适应段 vs 散点总空间", format_bytes(a0["total_bytes"]), delta=f"降幅 {size_drop:.1f}%")
            m2.metric("访问页数（自适应 vs 散点）", f"{int(a0['total_buffer_blocks']):,} 页", delta=f"降幅 {io_drop:.1f}%")
        else:
            m1.metric("已测存储变体", f"{len(storage_df)} 种")
            m2.metric("最优中位数耗时", f"{storage_df['median_ms'].min():.2f} ms")

        if not fixed_rows.empty and not adapt_rows.empty:
            f0, a0 = fixed_rows.iloc[0], adapt_rows.iloc[0]
            m3.metric(
                "粗筛假阳性率",
                f"{float(a0['false_positive_rate']) * 100:.1f}%",
                delta=f"固定切分 {float(f0['false_positive_rate']) * 100:.1f}%",
                delta_color="off",
            )
            m4.metric(
                "平均段 MBR 面积",
                f"{float(a0['avg_mbr_area_km2']):.3f} km²",
                delta=f"固定切分 {float(f0['avg_mbr_area_km2']):.3f} km²",
                delta_color="off",
            )
        else:
            m3.metric("命中船只数", f"{int(storage_df['distinct_vessels'].max()):,} 艘")
            m4.metric("最小存储体积", format_bytes(storage_df["total_bytes"].min()))

        c1, c2 = st.columns(2)
        size_fig, io_fig = _build_storage_charts(storage_df)
        c1.plotly_chart(size_fig, use_container_width=True)
        c2.plotly_chart(io_fig, use_container_width=True)

        disp = storage_df[
            [
                "label",
                "row_count",
                "table_bytes",
                "index_bytes",
                "coarse_candidates",
                "exact_hits",
                "distinct_vessels",
                "false_positive_rate",
                "avg_mbr_area_km2",
                "median_ms",
                "total_buffer_blocks",
                "scan_summary",
            ]
        ].copy()
        disp["table_bytes"] = disp["table_bytes"].map(format_bytes)
        disp["index_bytes"] = disp["index_bytes"].map(format_bytes)
        disp["false_positive_rate"] = disp["false_positive_rate"].map(lambda v: f"{float(v) * 100:.1f}%")
        disp.columns = [
            "存储模型",
            "记录数",
            "堆表体积",
            "索引体积",
            "MBR 粗筛候选",
            "精确命中",
            "命中违规船数",
            "粗筛假阳性率",
            "平均 MBR(km²)",
            "中位耗时(ms)",
            "访问页数(8KB)",
            "扫描算子",
        ]
        st.dataframe(disp, use_container_width=True, hide_index=True)

# ── Tab 2: 偏斜海域 7 档多维索引全景对决 ───────────────────────────────────
with tab_index:
    st.subheader("偏斜海域 7 档多维索引全景对决（严格控制变量 + 召回一致性校验）")

    can_run_idx = bool(db_ready and bench_status and bench_status.points_ready)
    btn_col1, btn_col2, _ = st.columns([1.4, 1.8, 2.0])
    with btn_col1:
        run_single_btn = st.button(
            "一键运行当前场景 7 档对决",
            type="primary",
            disabled=not can_run_idx,
            use_container_width=True,
        )
    with btn_col2:
        has_skew_pair = "port_dense" in scenario_map and "ocean_sparse" in scenario_map
        run_skew_btn = st.button(
            "双场景对比：港口高密 vs 远洋稀疏",
            disabled=not (can_run_idx and has_skew_pair),
            use_container_width=True,
        )

    if run_single_btn:
        try:
            norm_wkt = normalize_polygon_wkt(active_wkt)
            with st.spinner(f"正在【{active_scenario_name}】上运行 7 档索引基准测试（每档热身 {warmup} 次 + 采样 {repeats} 次）..."):
                rows, consistent = run_index_panorama(
                    norm_wkt,
                    repeats=int(repeats),
                    warmup=int(warmup),
                    max_geohash_cells=int(max_gh_cells),
                )
            res_df = index_rows_to_df(rows)
            st.session_state["d_index_df"] = res_df
            st.session_state["d_index_consistent"] = consistent
            st.session_state["d_index_scenario_name"] = active_scenario_name
            st.session_state["d_index_scenario_wkt"] = norm_wkt
            if selected_sc_key == "wide_region":
                st.session_state["d_wide_region_df"] = res_df
        except Exception as exc:
            st.error(f"索引测试失败：{exc}")

    if run_skew_btn and has_skew_pair:
        try:
            with st.spinner("正在分别测试【港口极高密区】与【远洋稀疏区】的 7 档索引表现..."):
                p_rows, p_ok = run_index_panorama(
                    scenario_map["port_dense"].wkt,
                    repeats=int(repeats),
                    warmup=int(warmup),
                    max_geohash_cells=int(max_gh_cells),
                )
                o_rows, o_ok = run_index_panorama(
                    scenario_map["ocean_sparse"].wkt,
                    repeats=int(repeats),
                    warmup=int(warmup),
                    max_geohash_cells=int(max_gh_cells),
                )
            st.session_state["d_skew_port_df"] = index_rows_to_df(p_rows)
            st.session_state["d_skew_ocean_df"] = index_rows_to_df(o_rows)
            # 同时将港口高密区更新为当前主结果便于详情查看
            st.session_state["d_index_df"] = st.session_state["d_skew_port_df"]
            st.session_state["d_index_consistent"] = bool(p_ok and o_ok)
            st.session_state["d_index_scenario_name"] = scenario_map["port_dense"].name
            st.session_state["d_index_scenario_wkt"] = scenario_map["port_dense"].wkt
        except Exception as exc:
            st.error(f"双场景对比失败：{exc}")

    index_df = st.session_state.get("d_index_df", pd.DataFrame())
    index_consistent = bool(st.session_state.get("d_index_consistent", True))
    skew_port_df = st.session_state.get("d_skew_port_df", pd.DataFrame())
    skew_ocean_df = st.session_state.get("d_skew_ocean_df", pd.DataFrame())
    wide_region_df = st.session_state.get("d_wide_region_df", pd.DataFrame())

    if index_df.empty:
        st.info("点击上方按钮运行 7 档空间索引对决（无索引 / 复合 B-tree / Z-Curve Geohash / GiST / SP-GiST / 未聚簇 BRIN / 空间聚簇 BRIN）。")
    else:
        hits_val = int(index_df["exact_hits"].iloc[0])
        vessels_val = int(index_df["distinct_vessels"].iloc[0])
        if index_consistent:
            st.success(
                f"✅ 召回一致性校验通过：全部 {len(index_df)} 档索引精确命中结果 100% 一致（共命中 `{hits_val:,}` 个船位点 / `{vessels_val:,}` 艘船）。"
            )
        else:
            st.error("❌ 检测到不同索引档位的命中点数不一致，请检查 Geohash 覆盖或边界条件！")

        # 核心指标卡片
        best_row = index_df.sort_values("median_ms").iloc[0]
        base_rows = index_df[index_df["index_key"] == "noidx"]
        base_ms = float(base_rows["median_ms"].iloc[0]) if not base_rows.empty else float(index_df["median_ms"].max())
        speedup = base_ms / max(float(best_row["median_ms"]), 0.001)

        k1, k2, k3, k4 = st.columns(4)
        best_short = SHORT_INDEX_LABELS.get(str(best_row["index_key"]), str(best_row["label"]))
        k1.metric("当前最快索引", best_short, delta=f"{float(best_row['median_ms']):.2f} ms", delta_color="off")
        k2.metric("相对无索引加速比", f"{speedup:.1f}×", delta=f"无索引 {base_ms:.2f} ms", delta_color="off")
        k3.metric(
            "最少页访问量",
            f"{int(index_df['total_buffer_blocks'].min()):,} 页",
            delta=f"无索引 {int(base_rows['total_buffer_blocks'].iloc[0]) if not base_rows.empty else int(index_df['total_buffer_blocks'].max()):,} 页",
            delta_color="off",
        )
        brin_c = index_df[index_df["index_key"] == "brin_clustered"]
        brin_r = index_df[index_df["index_key"] == "brin_raw"]
        if not brin_c.empty and not brin_r.empty:
            k4.metric(
                "空间聚簇 BRIN 访问页",
                f"{int(brin_c['total_buffer_blocks'].iloc[0]):,} 页",
                delta=f"未聚簇 BRIN {int(brin_r['total_buffer_blocks'].iloc[0]):,} 页",
                delta_color="off",
            )
        else:
            k4.metric("命中船位点", f"{hits_val:,}")

        c1, c2 = st.columns(2)
        time_fig, io_fig, idx_size_fig = _build_index_charts(index_df)
        c1.plotly_chart(time_fig, use_container_width=True)
        c2.plotly_chart(io_fig, use_container_width=True)
        st.plotly_chart(idx_size_fig, use_container_width=True)

        if not skew_port_df.empty and not skew_ocean_df.empty:
            st.divider()
            st.subheader("偏斜场景对照：港口极高密区 vs 远洋稀疏区")
            st.plotly_chart(_build_skew_compare_chart(skew_port_df, skew_ocean_df), use_container_width=True)

        disp_idx = index_df[
            [
                "label",
                "exact_hits",
                "coarse_candidates",
                "median_ms",
                "shared_hit_blocks",
                "shared_read_blocks",
                "total_buffer_blocks",
                "rows_removed_by_filter",
                "index_bytes",
                "build_ms",
                "scan_summary",
                "note",
            ]
        ].copy()
        disp_idx["index_bytes"] = disp_idx["index_bytes"].map(format_bytes)
        disp_idx.columns = [
            "索引类型",
            "精确命中",
            "粗筛候选",
            "中位耗时(ms)",
            "缓冲命中页",
            "磁盘读页",
            "总访问页",
            "Filter 过滤行数",
            "索引体积",
            "构建耗时(ms)",
            "实际扫描算子",
            "技术说明",
        ]
        st.dataframe(disp_idx, use_container_width=True, hide_index=True)

        with st.expander("🔍 查看各索引完整执行计划 EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)"):
            inspect_label = st.selectbox(
                "选择要查看的索引档位",
                options=index_df["label"].tolist(),
            )
            chosen_row = index_df[index_df["label"] == inspect_label].iloc[0]
            st.caption(f"算子摘要：`{chosen_row['plan_summary']}`")
            raw_plan = chosen_row.get("raw_plan", {})
            if isinstance(raw_plan, dict) and raw_plan:
                st.code(json.dumps(raw_plan, ensure_ascii=False, indent=2)[:5000], language="json")
            else:
                st.caption("当前记录未包含原始 JSON 计划。")

        if not wide_region_df.empty:
            with st.expander("🌊 跨海大围栏（低选择度）7 档对照结果"):
                wide_disp = wide_region_df[
                    ["label", "exact_hits", "median_ms", "total_buffer_blocks", "scan_summary"]
                ].copy()
                wide_disp.columns = ["索引类型", "精确命中", "中位耗时(ms)", "总访问页", "实际扫描算子"]
                st.dataframe(wide_disp, use_container_width=True, hide_index=True)

# ── Tab 3: 高频并发写放大压测 ─────────────────────────────────────────────
with tab_write:
    st.subheader("多线程船舶位置流并发写入压测（量化读提速 vs 写放大）")
    st.caption(
        "使用独立临时压测表 `bench_write_target`（压测结束自动清理，绝不污染业务表），抽样真实海岸线偏斜坐标，"
        "并精确统计吞吐量、P50/P95 事务延迟、索引体积比与 PostgreSQL WAL 写放大字节数。"
    )

    wc1, wc2, wc3, wc4 = st.columns(4)
    w_rows_cnt = wc1.slider("总写入行数", min_value=20_000, max_value=300_000, value=150_000, step=10_000)
    w_threads = wc2.select_slider("并发写入线程数", options=[1, 2, 4, 8, 16], value=8)
    w_batch = wc3.select_slider("单事务批量大小", options=[200, 500, 1000, 2000, 5000], value=2000)
    w_sync = wc4.toggle(
        "synchronous_commit = on",
        value=False,
        help="关闭可剥离磁盘单次 fsync 干扰，清晰暴露空间索引维护与页分裂开销；开启可观测严格持久化的 WAL 刷盘瓶颈。",
    )

    selected_profiles = st.multiselect(
        "选择要对照的写入索引负载",
        options=[p["key"] for p in WRITE_PROFILES],
        default=[p["key"] for p in WRITE_PROFILES],
        format_func=lambda k: next(p["label"] for p in WRITE_PROFILES if p["key"] == k),
    )

    if st.button(
        "启动多线程并发写入压测",
        type="primary",
        disabled=(not db_ready or not selected_profiles),
    ):
        prog = st.progress(0.0, text="准备并发写入模板...")
        try:
            w_cfg = WriteBenchConfig(
                total_rows=int(w_rows_cnt),
                concurrency=int(w_threads),
                batch_size=int(w_batch),
                synchronous_commit=bool(w_sync),
                brin_pages_per_range=int(brin_ppr),
                profiles=tuple(selected_profiles),
            )
            w_results = run_write_stress_benchmark(
                w_cfg,
                progress_cb=lambda r, m: prog.progress(r, text=m),
            )
            st.session_state["d_write_df"] = write_rows_to_df(w_results)
        except Exception as exc:
            st.error(f"并发写入压测失败：{exc}")
    write_df = st.session_state.get("d_write_df", pd.DataFrame())

    if write_df.empty:
        st.info("设置并发参数后点击上方按钮启动压测。建议先用默认参数（150,000 行 / 8 线程 / 每批 2,000 行流式 COPY / sync=off）观测吞吐衰减与 WAL 写放大。")
    else:
        none_rows = write_df[write_df["profile_key"] == "none"]
        gist_rows = write_df[write_df["profile_key"] == "gist"]
        multi_rows = write_df[write_df["profile_key"] == "multi_index"]
        brin_rows = write_df[write_df["profile_key"] == "brin_time"]

        wk1, wk2, wk3, wk4 = st.columns(4)
        base_rps = float(none_rows["throughput_rps"].iloc[0]) if not none_rows.empty else float(write_df["throughput_rps"].max())
        base_wal = float(none_rows["wal_bytes"].iloc[0]) if not none_rows.empty else float(write_df["wal_bytes"].min())

        wk1.metric("无空间索引（仅主键）", f"{base_rps:,.0f} rps")
        if not brin_rows.empty:
            br = float(brin_rows["throughput_rps"].iloc[0])
            wk2.metric("时间 BRIN 吞吐", f"{br:,.0f} rps", delta=f"留存 {br / max(base_rps, 1) * 100:.0f}%")
        if not gist_rows.empty:
            gr = float(gist_rows["throughput_rps"].iloc[0])
            gwal = float(gist_rows["wal_bytes"].iloc[0])
            wk3.metric("GiST 写入吞吐", f"{gr:,.0f} rps", delta=f"WAL {gwal / max(base_wal, 1):.2f}×", delta_color="off")
        if not multi_rows.empty:
            mr = float(multi_rows["throughput_rps"].iloc[0])
            mwal = float(multi_rows["wal_bytes"].iloc[0])
            wk4.metric("4 索引叠加吞吐", f"{mr:,.0f} rps", delta=f"WAL {mwal / max(base_wal, 1):.2f}×", delta_color="off")

        c1, c2 = st.columns(2)
        tput_fig, wal_fig, lat_fig = _build_write_charts(write_df)
        c1.plotly_chart(tput_fig, use_container_width=True)
        c2.plotly_chart(wal_fig, use_container_width=True)
        st.plotly_chart(lat_fig, use_container_width=True)

        disp_w = write_df[
            [
                "label",
                "total_rows",
                "concurrency",
                "batch_size",
                "elapsed_sec",
                "throughput_rps",
                "p50_batch_ms",
                "p95_batch_ms",
                "wal_bytes",
                "table_bytes",
                "index_bytes",
                "index_overhead_ratio",
            ]
        ].copy()
        disp_w["wal_bytes"] = disp_w["wal_bytes"].map(format_bytes)
        disp_w["table_bytes"] = disp_w["table_bytes"].map(format_bytes)
        disp_w["index_bytes"] = disp_w["index_bytes"].map(format_bytes)
        disp_w["index_overhead_ratio"] = disp_w["index_overhead_ratio"].map(lambda v: f"{float(v) * 100:.1f}%")
        disp_w.columns = [
            "索引配置",
            "总行数",
            "并发线程",
            "批量大小",
            "耗时(s)",
            "吞吐量(行/s)",
            "P50延迟(ms)",
            "P95延迟(ms)",
            "WAL 写入量",
            "堆表体积",
            "索引体积",
            "索引/表体积比",
        ]
        st.dataframe(disp_w, use_container_width=True, hide_index=True)

# ── Tab 4: 读写权衡总结与报告导出 ──────────────────────────────────────────
with tab_summary:
    st.subheader("综合架构结论：读写权衡象限与报告数据导出")

    cur_storage_df = storage_df if "storage_df" in locals() else pd.DataFrame()
    cur_index_df = index_df if "index_df" in locals() else pd.DataFrame()
    cur_write_df = write_df if "write_df" in locals() else pd.DataFrame()

    quad_fig = _build_tradeoff_quadrant(cur_index_df, cur_write_df)
    if quad_fig is not None:
        st.plotly_chart(quad_fig, use_container_width=True)
        st.caption(
            "注：圆形点为同构索引直测结果；菱形点为**读/写组合示意**——"
            "「空间聚簇 BRIN」以聚簇读耗时搭配热表时间 BRIN 写吞吐（冷热分离离线按 Geohash 重排，不可直接用于实时乱序写），"
            "「过度叠加 4 索引」写吞吐为实测 4 索引叠加值、读耗时借用单 GiST 实测值。"
        )
    else:
        st.info("同时运行「标签页 2（7 档空间索引）」与「标签页 3（并发写压测）」后，此处将自动绘制读写权衡散点象限图。")

    st.markdown(
        """
        ### 冷热分离实用架构建议（基于实验二与实验三的工程权衡）
        1. **实时热数据层（近几小时高频 AIS 流入）**：按 `base_datetime` 时间范围分区 + **时间 BRIN 索引**。几乎零写放大与极低 WAL 增量，保障数百艘船并发上报不积压。
        2. **历史冷数据层（归档海域与监管回溯）**：离线将散点聚合为**自适应 `LineStringM` 轨迹段**并建立 **GiST 空间索引**；若为超大规模只读历史点归档且内存受限，可按 `Geohash` 物理聚簇后使用 **空间 BRIN**（KB 级索引体积）。
        3. **避坑结论**：切忌在按时间写入的未聚簇表上盲目建空间 BRIN（剪枝失效），也切忌在高频写表上叠加 GiST + SP-GiST + Geohash 多套空间索引。
        """
    )

    st.divider()
    st.subheader("🚀 冷热分离架构端到端原型实测（传统单表 vs 时间分区 BRIN + 自适应冷表）")
    st.caption(
        "使用完全隔离的 `bench_hc_*` 临时表（测完自动清理，零改动 A/B/C 业务表），以真实时间轴切分历史 85% 冷数据与最新 15% 实时热写入，"
        "同场对比并发写入吞吐、写入 WAL、总存储占用、透明联合查询 8KB 页数，以及过期 15% 数据清理（DELETE vs DETACH+DROP PARTITION）。"
    )
    if st.button(
        "运行冷热分离架构端到端对比实测",
        type="primary",
        disabled=not db_ready,
    ):
        hc_prog = st.progress(0.0, text="准备冷热分离端到端对照实验...")
        try:
            hc_res = run_hot_cold_benchmark(
                active_wkt,
                config=HotColdBenchConfig(
                    brin_pages_per_range=int(brin_ppr),
                    query_repeats=int(repeats),
                    query_warmup=int(warmup),
                ),
                progress_cb=lambda r, m: hc_prog.progress(r, text=m),
            )
            st.session_state["d_hot_cold_res"] = hc_res
        except Exception as exc:
            st.error(f"冷热分离端到端实测失败：{exc}")

    hc_res_state = st.session_state.get("d_hot_cold_res")
    if isinstance(hc_res_state, dict) and hc_res_state.get("rows"):
        hc_df = hot_cold_rows_to_df(hc_res_state)
        mono_r = hc_df[hc_df["arch_key"] == "monolithic"].iloc[0]
        hc_r = hc_df[hc_df["arch_key"] == "hot_cold"].iloc[0]

        if hc_res_state.get("vessels_match"):
            st.success(
                f"✅ 冷热透明联合查询一致性校验通过：两套架构全时间段均精准命中 `{int(hc_r['query_distinct_vessels']):,}` 艘违规船。"
            )
        else:
            st.warning(
                f"⚠️ 命中船数存在边界差异：单表 `{int(mono_r['query_distinct_vessels']):,}` vs 冷热 `{int(hc_r['query_distinct_vessels']):,}`。"
            )

        hm1, hm2, hm3, hm4 = st.columns(4)
        w_gain = (float(hc_r["write_throughput_rps"]) / max(float(mono_r["write_throughput_rps"]), 1.0) - 1.0) * 100.0
        wal_drop = (1.0 - float(hc_r["write_wal_bytes"]) / max(float(mono_r["write_wal_bytes"]), 1.0)) * 100.0
        sz_drop = (1.0 - float(hc_r["total_storage_bytes"]) / max(float(mono_r["total_storage_bytes"]), 1.0)) * 100.0
        io_drop = (1.0 - float(hc_r["query_buffer_blocks"]) / max(float(mono_r["query_buffer_blocks"]), 1.0)) * 100.0
        ret_speedup = float(mono_r["retire_elapsed_ms"]) / max(float(hc_r["retire_elapsed_ms"]), 0.01)

        hm1.metric(
            "热写入吞吐提升",
            f"{float(hc_r['write_throughput_rps']):,.0f} rps",
            delta=f"{w_gain:+.1f}% · WAL 降 {wal_drop:.1f}%",
        )
        hm2.metric(
            "总有效存储体积",
            format_bytes(hc_r["total_storage_bytes"]),
            delta=f"降幅 {sz_drop:.1f}%",
        )
        hm3.metric(
            "联合查询访问页数",
            f"{int(hc_r['query_buffer_blocks']):,} 页",
            delta=f"降幅 {io_drop:.1f}%",
        )
        hm4.metric(
            "过期分区清理提速",
            f"{float(hc_r['retire_elapsed_ms']):.1f} ms",
            delta=f"快 {ret_speedup:.1f}× · WAL {format_bytes(hc_r['retire_wal_bytes'])}",
        )

        hc_disp = hc_df[
            [
                "label",
                "write_throughput_rps",
                "write_wal_bytes",
                "total_storage_bytes",
                "query_buffer_blocks",
                "query_median_ms",
                "query_distinct_vessels",
                "retire_elapsed_ms",
                "retire_wal_bytes",
            ]
        ].copy()
        hc_disp["write_wal_bytes"] = hc_disp["write_wal_bytes"].map(format_bytes)
        hc_disp["total_storage_bytes"] = hc_disp["total_storage_bytes"].map(format_bytes)
        hc_disp["retire_wal_bytes"] = hc_disp["retire_wal_bytes"].map(format_bytes)
        hc_disp.columns = [
            "架构方案",
            "实时写吞吐(rps)",
            "写 WAL 总量",
            "有效总存储",
            "查询访问页(8KB)",
            "查询耗时(ms)",
            "命中船数",
            "过期清理耗时(ms)",
            "过期清理 WAL",
        ]
        st.dataframe(hc_disp, use_container_width=True, hide_index=True)

    st.divider()
    st.subheader("实验报告数据导出")

    cur_dataset_rows = int(bench_status.bench_points_rows) if bench_status else 0
    export_metadata: dict[str, Any] = {}
    if db_ready:
        try:
            export_metadata = collect_dataset_metadata()
        except Exception:
            export_metadata = {}

    cur_wide_df = wide_region_df if "wide_region_df" in locals() else pd.DataFrame()
    export_payload = {
        "dataset_rows": cur_dataset_rows,
        "dataset_metadata": export_metadata,
        "scenario_name": st.session_state.get("d_index_scenario_name", active_scenario_name),
        "scenario_wkt": st.session_state.get("d_index_scenario_wkt", active_wkt),
        "index_consistent": bool(st.session_state.get("d_index_consistent", True)),
        "storage_rows": cur_storage_df.to_dict(orient="records") if not cur_storage_df.empty else [],
        "index_rows": cur_index_df.to_dict(orient="records") if not cur_index_df.empty else [],
        "skew_port_rows": (
            st.session_state["d_skew_port_df"].to_dict(orient="records")
            if "d_skew_port_df" in st.session_state and not st.session_state["d_skew_port_df"].empty
            else []
        ),
        "skew_ocean_rows": (
            st.session_state["d_skew_ocean_df"].to_dict(orient="records")
            if "d_skew_ocean_df" in st.session_state and not st.session_state["d_skew_ocean_df"].empty
            else []
        ),
        "wide_region_rows": cur_wide_df.to_dict(orient="records") if not cur_wide_df.empty else [],
        "write_rows": cur_write_df.to_dict(orient="records") if not cur_write_df.empty else [],
        "hot_cold_result": hc_res_state if isinstance(hc_res_state, dict) else None,
    }
    has_any_result = any(
        bool(export_payload[k])
        for k in ("storage_rows", "index_rows", "write_rows", "hot_cold_result")
    )

    st.download_button(
        "📥 下载本次实测报告数据 (JSON)",
        data=json.dumps(export_payload, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
        file_name="ais_db_benchmark_report.json",
        mime="application/json",
        disabled=not has_any_result,
    )
