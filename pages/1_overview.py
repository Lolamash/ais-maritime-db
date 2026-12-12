"""页面 1：海域态势、单船回放与自适应轨迹压缩（同学 A）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import pydeck as pdk
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.common.db import query_df
from src.overview.cleaning import clean_ais_dataframe
from src.overview.segmentation import SegmentationConfig, segment_vessels


st.set_page_config(page_title="海域态势与轨迹压缩", page_icon="🌊", layout="wide")


@st.cache_data(show_spinner=False)
def load_sample() -> pd.DataFrame:
    path = PROJECT_ROOT / "data" / "sample" / "ais_sample_10k.csv"
    if not path.exists():
        raise FileNotFoundError(f"找不到样例数据：{path}")
    cleaned, _ = clean_ais_dataframe(pd.read_csv(path, low_memory=False))
    return cleaned


@st.cache_data(ttl=60, show_spinner=False)
def load_db_overview() -> dict[str, object]:
    stats = query_df(
        """
        SELECT raw_point_count, vessel_count, first_observed_at,
               last_observed_at, raw_relation_bytes,
               fixed_relation_bytes, adaptive_relation_bytes
        FROM data_overview_stats
        """
    ).iloc[0]
    raw_point_count = int(stats["raw_point_count"] or 0)
    heatmap_limit = 250_000
    if raw_point_count > heatmap_limit:
        sample_pct = min(100.0, max(1.0, (heatmap_limit / raw_point_count) * 120.0))
        heatmap = query_df(
            f"SELECT lat, lon FROM ais_points TABLESAMPLE SYSTEM ({sample_pct:.2f}) LIMIT {heatmap_limit}"
        )
        if heatmap.empty:
            heatmap = query_df(f"SELECT lat, lon FROM ais_points LIMIT {heatmap_limit}")
    else:
        heatmap = query_df(f"SELECT lat, lon FROM ais_points LIMIT {heatmap_limit}")
    vessels = query_df(
        """
        SELECT mmsi,
               COALESCE(max(vessel_name), mmsi::text) AS display_name,
               count(*) AS position_count,
               min(base_datetime) AS first_seen,
               max(base_datetime) AS last_seen
        FROM ais_points
        GROUP BY mmsi
        ORDER BY position_count DESC
        LIMIT 5000
        """
    )
    return {"stats": stats, "heatmap": heatmap, "vessels": vessels}


@st.cache_data(ttl=30, show_spinner=False)
def load_db_track(mmsi: int) -> pd.DataFrame:
    return query_df(
        """
        SELECT mmsi, base_datetime, lat, lon, sog, cog, heading
        FROM ais_points
        WHERE mmsi = :mmsi
        ORDER BY base_datetime
        """,
        {"mmsi": int(mmsi)},
    )


@st.cache_data(ttl=60, show_spinner=False)
def load_db_compression() -> tuple[pd.DataFrame, int]:
    summary = query_df(
        """
        SELECT 'fixed' AS strategy,
               count(*) AS segment_count,
               sum(ST_NPoints(geom)) AS stored_vertices,
               sum(point_count) AS segmented_source_points,
               sum(ST_MemSize(geom)) AS stored_geometry_bytes,
               COALESCE(avg(ST_Area(ST_Envelope(geom)::geography) / 1e6), 0) AS avg_bbox_area_km2,
               COALESCE(max(ST_Area(ST_Envelope(geom)::geography) / 1e6), 0) AS max_bbox_area_km2
        FROM ais_segments_fixed
        UNION ALL
        SELECT 'adaptive' AS strategy,
               count(*) AS segment_count,
               sum(ST_NPoints(geom)) AS stored_vertices,
               sum(point_count) AS segmented_source_points,
               sum(ST_MemSize(geom)) AS stored_geometry_bytes,
               COALESCE(avg(ST_Area(ST_Envelope(geom)::geography) / 1e6), 0) AS avg_bbox_area_km2,
               COALESCE(max(ST_Area(ST_Envelope(geom)::geography) / 1e6), 0) AS max_bbox_area_km2
        FROM ais_segments_adaptive
        """
    )
    raw_count = int(query_df("SELECT count(*) AS n FROM ais_points")["n"].iloc[0])
    return summary, raw_count


@st.cache_data(show_spinner=False)
def compute_local_comparison(frame: pd.DataFrame) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for strategy in ("fixed", "adaptive"):
        results = segment_vessels(frame, SegmentationConfig(strategy=strategy))
        segments = [
            segment for result in results.values() for segment in result.segments
        ]
        bbox_areas = [segment.bbox_area_km2 for segment in segments]
        rows.append(
            {
                "strategy": strategy,
                "segment_count": len(segments),
                "stored_vertices": sum(len(segment.vertices) for segment in segments),
                "segmented_source_points": sum(
                    segment.raw_point_count for segment in segments
                ),
                "stored_geometry_bytes": sum(
                    _wkb_linestring_m_bytes(segment.vertices)
                    for segment in segments
                ),
                "avg_bbox_area_km2": (
                    sum(bbox_areas) / len(bbox_areas) if bbox_areas else 0.0
                ),
                "max_bbox_area_km2": max(bbox_areas) if bbox_areas else 0.0,
            }
        )
    return pd.DataFrame(rows)


def _wkb_linestring_m_bytes(points: tuple[tuple[float, float], ...]) -> int:
    return 1 + 4 + 4 + 4 + len(points) * 24


def build_heatmap(frame: pd.DataFrame) -> pdk.Deck:
    points = frame[["lat", "lon"]].dropna()
    layer = pdk.Layer(
        "HeatmapLayer",
        data=points,
        get_position=["lon", "lat"],
        aggregation="SUM",
        radius_pixels=55,
        intensity=1.2,
        threshold=0.05,
    )
    return pdk.Deck(
        layers=[layer],
        initial_view_state=pdk.ViewState(
            latitude=float(points["lat"].median()) if not points.empty else 37.8,
            longitude=float(points["lon"].median()) if not points.empty else -122.4,
            zoom=7 if len(points) < 100_000 else 5,
        ),
        map_provider="carto",
        map_style=pdk.map_styles.CARTO_DARK,
        tooltip=False,
    )


def build_replay(track: pd.DataFrame, replay_time: pd.Timestamp) -> pdk.Deck:
    played = track.loc[track["base_datetime"] <= replay_time].copy()
    if played.empty:
        played = track.head(1).copy()
    paths = [
        {"path": group[["lon", "lat"]].to_numpy().tolist()}
        for _, group in track.groupby("mmsi", sort=False)
        if len(group) > 1
    ]
    played_paths = [
        {"path": group[["lon", "lat"]].to_numpy().tolist()}
        for _, group in played.groupby("mmsi", sort=False)
        if len(group) > 1
    ]
    layers = [
        pdk.Layer(
            "PathLayer",
            data=paths,
            get_path="path",
            get_color=[80, 150, 200, 95],
            width_min_pixels=1,
            width_max_pixels=3,
        ),
        pdk.Layer(
            "PathLayer",
            data=played_paths,
            get_path="path",
            get_color=[0, 225, 255, 240],
            width_min_pixels=2,
            width_max_pixels=5,
        ),
        pdk.Layer(
            "ScatterplotLayer",
            data=played.tail(1),
            get_position=["lon", "lat"],
            get_color=[255, 75, 75, 255],
            get_radius=800,
            radius_min_pixels=6,
        ),
    ]
    return pdk.Deck(
        layers=layers,
        initial_view_state=pdk.ViewState(
            longitude=float(played["lon"].median()),
            latitude=float(played["lat"].median()),
            zoom=11,
            pitch=30,
        ),
        map_provider="carto",
        map_style=pdk.map_styles.CARTO_DARK,
    )


def compression_figure(table: pd.DataFrame) -> go.Figure:
    display = table.copy()
    display["方案"] = display["strategy"].map(
        {"fixed": "固定 30 分钟", "adaptive": "自适应分段"}
    )
    figure = go.Figure(
        go.Bar(
            x=display["方案"],
            y=display["stored_vertices"],
            marker_color=["#ffb703", "#2dc653"],
        )
    )
    figure.add_hline(
        y=float(display["segmented_source_points"].max()),
        line_dash="dot",
        line_color="#8ecae6",
        annotation_text="轨迹原始点",
    )
    figure.update_layout(
        height=330,
        margin=dict(l=10, r=10, t=20, b=10),
        yaxis_title="存储顶点数",
        showlegend=False,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font_color="#dbeafe",
    )
    return figure


def mbr_area_figure(table: pd.DataFrame) -> go.Figure:
    display = table.copy()
    display["方案"] = display["strategy"].map(
        {"fixed": "固定 30 分钟", "adaptive": "自适应分段"}
    )
    figure = go.Figure(
        go.Bar(
            x=display["方案"],
            y=display["avg_bbox_area_km2"],
            marker_color=["#ffb703", "#2dc653"],
            text=display["avg_bbox_area_km2"].map(lambda value: f"{float(value):.3f} km²"),
            textposition="auto",
        )
    )
    figure.update_layout(
        height=330,
        margin=dict(l=10, r=10, t=20, b=10),
        yaxis_title="平均外接框 MBR 面积 (km²)",
        showlegend=False,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font_color="#dbeafe",
    )
    return figure


def format_bytes(value: float | None) -> str:
    if value is None or pd.isna(value):
        return "—"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def format_vessel(row: pd.Series) -> str:
    return (
        f"{row['display_name']} · {int(row['mmsi'])} · "
        f"{int(row['position_count']):,} 点"
    )


st.title("🌊 海域态势与轨迹压缩")
st.caption("真实 NOAA AIS 船位 · 全海域密度 · 单船回放 · 固定/自适应分段对照")

db_ready = True
db_message = ""
sample = None
try:
    health = query_df(
        """
        SELECT current_database() AS database_name,
               PostGIS_Version() AS postgis_version
        """
    ).iloc[0]
    db_message = f"{health['database_name']} / PostGIS {health['postgis_version']}"
    overview = load_db_overview()
    if overview["heatmap"].empty:
        raise RuntimeError("数据库暂时没有船位数据")
    heatmap_data = overview["heatmap"]
    vessel_options = overview["vessels"]
    stats = overview["stats"]
    data_source = "PostGIS"
except Exception as exc:
    db_ready = False
    db_message = str(exc).splitlines()[0]
    data_source = "内置 10k 真实数据样片"
    sample = load_sample()
    heatmap_data = sample[["lat", "lon"]]
    vessel_options = (
        sample.groupby("mmsi", as_index=False)
        .agg(
            display_name=("vessel_name", "max"),
            position_count=("base_datetime", "size"),
            first_seen=("base_datetime", "min"),
            last_seen=("base_datetime", "max"),
        )
        .sort_values("position_count", ascending=False)
    )
    vessel_options["display_name"] = vessel_options["display_name"].fillna(
        vessel_options["mmsi"].astype(str)
    )
    stats = {
        "raw_point_count": len(sample),
        "vessel_count": sample["mmsi"].nunique(),
        "first_observed_at": sample["base_datetime"].min(),
        "last_observed_at": sample["base_datetime"].max(),
    }

if db_ready:
    st.success(f"已连接 {db_message}")
else:
    st.info(f"{data_source}｜数据库未连接：{db_message}")

first_seen = pd.Timestamp(stats["first_observed_at"]).strftime("%Y-%m-%d %H:%M UTC")
last_seen = pd.Timestamp(stats["last_observed_at"]).strftime("%Y-%m-%d %H:%M UTC")
metric_columns = st.columns(4)
metric_columns[0].metric("船位点", f"{int(stats['raw_point_count']):,}")
metric_columns[1].metric("船舶数", f"{int(stats['vessel_count']):,}")
metric_columns[2].metric("数据源", "PostGIS" if db_ready else "NOAA 样片")
metric_columns[3].metric("日期", f"{first_seen[5:10]} → {last_seen[5:10]}")

map_tab, replay_tab, compression_tab = st.tabs(
    ["全海域密度", "单船轨迹回放", "压缩效果对比"]
)

with map_tab:
    st.pydeck_chart(build_heatmap(heatmap_data), use_container_width=True)
    st.caption(
        f"密度图最多读取 250,000 个船位点；当前载入 {len(heatmap_data):,} 个。"
    )

with replay_tab:
    if vessel_options.empty:
        st.warning("没有可回放的船舶。")
    else:
        choice = st.selectbox(
            "选择船舶",
            options=vessel_options["mmsi"].astype(int).tolist(),
            format_func=lambda mmsi: format_vessel(
                vessel_options.loc[vessel_options["mmsi"].astype(int) == mmsi].iloc[0]
            ),
        )
        track = (
            load_db_track(choice)
            if db_ready
            else sample.loc[sample["mmsi"].astype(int) == choice].copy()
        )
        track = track.sort_values("base_datetime").reset_index(drop=True)
        if track.empty:
            st.warning("该船暂无可用轨迹点。")
        else:
            minimum = track["base_datetime"].min().to_pydatetime()
            maximum = track["base_datetime"].max().to_pydatetime()
            if len(track) == 1 or minimum == maximum:
                st.info("该船仅有单个时间点记录，展示静态船位。")
                playback_time = pd.Timestamp(maximum)
            else:
                replay_time = st.slider(
                    "回放时间",
                    min_value=minimum,
                    max_value=maximum,
                    value=maximum,
                    format="YYYY-MM-DD HH:mm",
                )
                playback_time = pd.Timestamp(replay_time)
            played = track.loc[track["base_datetime"] <= playback_time]
            current = played.tail(1).iloc[0]
            speed = (
                f"{float(current['sog']):.1f} kn"
                if "sog" in current and pd.notna(current["sog"])
                else "未知"
            )
            st.caption(
                f"{len(track):,} 个船位｜当前点 "
                f"{pd.Timestamp(current['base_datetime']):%H:%M:%S} UTC｜"
                f"经度 {current['lon']:.5f}，纬度 {current['lat']:.5f}｜航速 {speed}"
            )
            st.pydeck_chart(
                build_replay(track, playback_time), use_container_width=True
            )

with compression_tab:
    st.subheader("固定时间切分 vs 自适应轨迹分段")
    db_compression_active = False
    if db_ready:
        try:
            comparison, raw_count = load_db_compression()
            if comparison.empty or (comparison["segment_count"].fillna(0) <= 0).any():
                raise RuntimeError("数据库中尚无完整轨迹段")
            db_compression_active = True
            st.caption("点数、几何字节与外接框 MBR 面积来自 PostGIS 实际查询。")
        except Exception:
            if sample is None:
                sample = load_sample()
            comparison = compute_local_comparison(sample)
            raw_count = len(sample)
            st.caption("数据库中尚无完整轨迹段，当前使用样片在内存中计算。")
    else:
        comparison = compute_local_comparison(sample)
        raw_count = len(sample)
        st.caption("当前为样片本地计算的 WKB 近似结果。")

    comparison["compressed_ratio"] = (
        1 - comparison["stored_vertices"] / max(raw_count, 1)
    )

    if db_compression_active and "raw_relation_bytes" in stats:
        raw_bytes = float(stats["raw_relation_bytes"] or 0)
        fixed_bytes = float(stats["fixed_relation_bytes"] or 0)
        adaptive_bytes = float(stats["adaptive_relation_bytes"] or 0)
        relation_map = {"fixed": fixed_bytes, "adaptive": adaptive_bytes}
        comparison["table_total_bytes"] = comparison["strategy"].map(relation_map)
        rel_cols = st.columns(3)
        rel_cols[0].metric("原始点表总空间", format_bytes(raw_bytes))
        fixed_save = (1 - fixed_bytes / raw_bytes) * 100 if raw_bytes > 0 else 0.0
        adaptive_save = (1 - adaptive_bytes / raw_bytes) * 100 if raw_bytes > 0 else 0.0
        rel_cols[1].metric(
            "固定分段表总空间",
            format_bytes(fixed_bytes),
            delta=f"-{fixed_save:.1f}%",
            delta_color="inverse",
        )
        rel_cols[2].metric(
            "自适应分段表总空间",
            format_bytes(adaptive_bytes),
            delta=f"-{adaptive_save:.1f}%",
            delta_color="inverse",
        )

    chart_left, chart_mid, summary_right = st.columns([1.05, 1.05, 0.8])
    with chart_left:
        st.plotly_chart(compression_figure(comparison), use_container_width=True)
    with chart_mid:
        st.plotly_chart(mbr_area_figure(comparison), use_container_width=True)
    with summary_right:
        best = comparison.sort_values("stored_vertices").iloc[0]
        best_label = "自适应分段" if best["strategy"] == "adaptive" else "固定窗口"
        st.metric("当前最优方案", best_label)
        st.metric("顶点压缩率", f"{best['compressed_ratio'] * 100:.1f}%")
        st.metric("几何存储（近似）", format_bytes(best["stored_geometry_bytes"]))
        st.metric("平均 MBR 面积", f"{float(best['avg_bbox_area_km2']):.3f} km²")

    display_cols = [
        "strategy",
        "segment_count",
        "stored_vertices",
        "stored_geometry_bytes",
        "avg_bbox_area_km2",
        "max_bbox_area_km2",
        "compressed_ratio",
    ]
    col_names = [
        "方案",
        "轨迹段",
        "存储顶点",
        "几何存储",
        "平均 MBR (km²)",
        "最大 MBR (km²)",
        "顶点压缩率",
    ]
    if "table_total_bytes" in comparison.columns:
        display_cols.insert(4, "table_total_bytes")
        col_names.insert(4, "表总空间")

    table = comparison[display_cols].copy()
    table.columns = col_names
    table["方案"] = table["方案"].map(
        {"fixed": "固定 30 分钟", "adaptive": "自适应分段"}
    )
    table["几何存储"] = table["几何存储"].map(format_bytes)
    if "表总空间" in table.columns:
        table["表总空间"] = table["表总空间"].map(format_bytes)
    table["平均 MBR (km²)"] = table["平均 MBR (km²)"].map(lambda value: f"{float(value):.3f}")
    table["最大 MBR (km²)"] = table["最大 MBR (km²)"].map(lambda value: f"{float(value):.3f}")
    table["顶点压缩率"] = table["顶点压缩率"].map(lambda value: f"{float(value) * 100:.1f}%")
    st.dataframe(table, use_container_width=True, hide_index=True)
    st.caption(
        "自适应分段综合航向拐点、累计转角、外接框面积、跨度、时长和点数预算，"
        "再用 RDP 去除近共线点；相邻连续段共享边界点，断档/跳变处自动断开，LineStringM 的 M 值记录 Unix 秒。"
    )
