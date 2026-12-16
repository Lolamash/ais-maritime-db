"""海事碰撞预警与异常行为监测中心。"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import pydeck as pdk
import streamlit as st
import streamlit.components.v1 as components

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.collision.anomaly import (
    detect_loitering_local,
    detect_loitering_postgis,
    load_vessel_track_postgis,
)
from src.collision.detector import (
    benchmark_collision_strategies,
    compute_pair_distance_series,
    detect_collisions_local,
    detect_collisions_postgis,
    load_pair_tracks_postgis,
)
from src.collision.models import CollisionConfig, CollisionStrategy, LoiteringConfig
from src.collision.replay_widget import build_smooth_replay_html, find_unified_cpa_index
from src.common.db import query_df
from src.overview.cleaning import clean_ais_dataframe

st.set_page_config(page_title="海事碰撞预警与异常监测中心", page_icon="⚠️", layout="wide")

ENGINE_MODE_NAMES: dict[CollisionStrategy, str] = {
    "naive": "全表时空范围扫描（标准模式）",
    "bucket_bbox": "时空网格索引加速模式",
    "segment_coarse": "轨迹段外接框剪枝加速模式",
}

RISK_COLORS: dict[str, list[int]] = {
    "极高风险": [239, 68, 68, 230],
    "高风险": [249, 115, 22, 220],
    "中风险": [250, 204, 21, 210],
    "关注": [56, 189, 248, 200],
}


@st.cache_data(show_spinner=False)
def load_sample_df() -> pd.DataFrame:
    path = PROJECT_ROOT / "data" / "sample" / "ais_sample_10k.csv"
    if not path.exists():
        raise FileNotFoundError(f"找不到离线数据集：{path}")
    cleaned, _ = clean_ais_dataframe(pd.read_csv(path, low_memory=False))
    return cleaned


@st.cache_data(ttl=30, show_spinner=False)
def check_db_status() -> tuple[bool, str, int]:
    try:
        health = query_df(
            """
            SELECT current_database() AS database_name,
                   PostGIS_Version() AS postgis_version,
                   (SELECT count(*) FROM ais_points) AS point_count
            """
        ).iloc[0]
        cnt = int(health["point_count"])
        if cnt <= 0:
            return False, "数据库暂无船位数据", 0
        return True, f"PostGIS 实时空间引擎在线 · 已接入 {cnt:,} 条船舶定位数据", cnt
    except Exception as exc:
        return False, str(exc).splitlines()[0], 0


@st.cache_data(ttl=30, show_spinner=False)
def get_time_bounds(db_ready: bool) -> tuple[datetime | None, datetime | None, datetime | None]:
    """返回数据集 (最小时间, 最大时间, 最活跃高峰小时起点)，均为 UTC。"""
    try:
        if db_ready:
            row = query_df(
                "SELECT min(base_datetime) AS t_min, max(base_datetime) AS t_max FROM ais_points"
            ).iloc[0]
            t_min, t_max = row["t_min"], row["t_max"]
            peak_df = query_df(
                """
                SELECT date_trunc('hour', base_datetime AT TIME ZONE 'UTC') AS peak_hr
                FROM ais_points
                GROUP BY 1
                ORDER BY count(*) DESC, 1 ASC
                LIMIT 1
                """
            )
            t_peak = peak_df.iloc[0]["peak_hr"] if not peak_df.empty else t_min
        else:
            df = load_sample_df()
            t_min, t_max = df["base_datetime"].min(), df["base_datetime"].max()
            t_peak = t_min
        if pd.isna(t_min) or pd.isna(t_max):
            return None, None, None
        dt_min = pd.Timestamp(t_min).tz_convert("UTC").to_pydatetime()
        dt_max = pd.Timestamp(t_max).tz_convert("UTC").to_pydatetime()
        ts_peak = pd.Timestamp(t_peak)
        dt_peak = (
            ts_peak.tz_convert("UTC") if ts_peak.tzinfo is not None else ts_peak.tz_localize("UTC")
        ).to_pydatetime()
        return dt_min, dt_max, dt_peak
    except Exception:
        return None, None, None


@st.cache_data(ttl=30, show_spinner=False)
def cached_collision_query(
    db_ready: bool,
    distance_m: float,
    time_window_sec: int,
    min_sog: float,
    strategy: CollisionStrategy,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
):
    cfg = CollisionConfig(
        distance_m=distance_m,
        time_window_sec=time_window_sec,
        min_sog=min_sog,
        strategy=strategy,
        start_time=start_time,
        end_time=end_time,
    )
    if db_ready:
        return detect_collisions_postgis(cfg, with_explain=True)
    return detect_collisions_local(load_sample_df(), cfg)


@st.cache_data(ttl=30, show_spinner=False)
def cached_loitering_query(
    db_ready: bool,
    min_sog: float,
    max_sog: float,
    min_path_m: float,
    min_tortuosity: float,
    min_turn_deg: float,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> pd.DataFrame:
    cfg = LoiteringConfig(
        min_sog=min_sog,
        max_sog=max_sog,
        min_path_m=min_path_m,
        min_tortuosity=min_tortuosity,
        min_cumulative_turn_deg=min_turn_deg,
        start_time=start_time,
        end_time=end_time,
    )
    if db_ready:
        return detect_loitering_postgis(cfg)
    return detect_loitering_local(load_sample_df(), cfg)


def _auto_zoom(
    lats: pd.Series,
    lons: pd.Series,
    *,
    min_zoom: float = 3.2,
    max_zoom: float = 14.5,
) -> float:
    if lats.empty or lons.empty:
        return 11.5
    span = max(float(lats.max() - lats.min()), float(lons.max() - lons.min()), 0.002)
    zoom = 9.0 - math.log2(span)
    return float(max(min_zoom, min(max_zoom, zoom)))


def _resolve_map_style(light_mode: bool) -> str:
    return pdk.map_styles.CARTO_LIGHT if light_mode else pdk.map_styles.CARTO_DARK


def _fmt_vessel_meta(name: str, vtype: str, length: object, sog: object) -> str:
    parts = [vtype]
    if length is not None and not pd.isna(length) and float(length) > 0:
        parts.append(f"船长 {float(length):.0f}m")
    if sog is not None and not pd.isna(sog):
        parts.append(f"航速 {float(sog):.1f} 节")
    return f"**{name}**（{' · '.join(parts)}）"


def build_overview_alert_map(
    pairs_df: pd.DataFrame,
    selected_pair: pd.Series,
    *,
    light_mode: bool = False,
) -> pdk.Deck:
    """全海域碰撞风险态势总览图。"""
    plot_df = pairs_df.copy()
    plot_df["color"] = plot_df["risk_level"].map(
        lambda lv: RISK_COLORS.get(str(lv), [239, 68, 68, 220])
    )
    plot_df["radius"] = plot_df["risk_level"].map(
        lambda lv: 18000 if lv == "极高风险" else (13000 if lv == "高风险" else 10000)
    )
    plot_df["tooltip_text"] = plot_df.apply(
        lambda r: (
            f"【{r['risk_level']} · {r['encounter_type']}】\n"
            f"{r['vessel_name_1']} ↔ {r['vessel_name_2']}\n"
            f"最近间距：{r['min_distance_m']:.0f} 米｜让路船：{r['give_way_vessel']}"
        ),
        axis=1,
    )

    focus_df = pd.DataFrame(
        [
            {
                "mid_lon": float(selected_pair["mid_lon"]),
                "mid_lat": float(selected_pair["mid_lat"]),
                "tooltip_text": (
                    f"当前聚焦：{selected_pair['vessel_name_1']} ↔ {selected_pair['vessel_name_2']}\n"
                    f"{selected_pair['encounter_type']} · 最近 {selected_pair['min_distance_m']:.0f} 米"
                ),
            }
        ]
    )

    layers = [
        pdk.Layer(
            "ScatterplotLayer",
            data=plot_df,
            get_position=["mid_lon", "mid_lat"],
            get_fill_color="color",
            get_line_color=[255, 255, 255, 200],
            stroked=True,
            line_width_min_pixels=1.5,
            get_radius="radius",
            radius_min_pixels=7,
            radius_max_pixels=16,
            pickable=True,
        ),
        pdk.Layer(
            "ScatterplotLayer",
            data=focus_df,
            get_position=["mid_lon", "mid_lat"],
            get_fill_color=[0, 225, 255, 45],
            get_line_color=[0, 225, 255, 255],
            stroked=True,
            filled=True,
            line_width_min_pixels=3,
            get_radius=36000,
            radius_min_pixels=16,
            radius_max_pixels=26,
            pickable=True,
        ),
    ]

    zoom = _auto_zoom(plot_df["mid_lat"], plot_df["mid_lon"], min_zoom=3.2, max_zoom=8.5)
    return pdk.Deck(
        layers=layers,
        initial_view_state=pdk.ViewState(
            latitude=float(plot_df["mid_lat"].median()),
            longitude=float(plot_df["mid_lon"].median()),
            zoom=zoom,
            pitch=0,
        ),
        map_provider="carto",
        map_style=_resolve_map_style(light_mode),
        tooltip={"text": "{tooltip_text}"},
    )


def build_anomaly_map(
    track: pd.DataFrame,
    vessel_label: str,
    *,
    light_mode: bool = False,
) -> pdk.Deck:
    ordered = track.sort_values("base_datetime")
    start_pt = [float(ordered["lon"].iloc[0]), float(ordered["lat"].iloc[0])]
    end_pt = [float(ordered["lon"].iloc[-1]), float(ordered["lat"].iloc[-1])]

    path_data = [{"name": f"实际航迹：{vessel_label}", "path": ordered[["lon", "lat"]].to_numpy().tolist()}]
    net_line = [{"name": "起点 → 终点直线净位移", "path": [start_pt, end_pt]}]
    endpoints = pd.DataFrame(
        [
            {
                "name": f"起点（{ordered['base_datetime'].iloc[0].strftime('%H:%M:%S UTC')}）",
                "lon": start_pt[0],
                "lat": start_pt[1],
                "color": [34, 197, 94, 255],
            },
            {
                "name": f"终点（{ordered['base_datetime'].iloc[-1].strftime('%H:%M:%S UTC')}）",
                "lon": end_pt[0],
                "lat": end_pt[1],
                "color": [239, 68, 68, 255],
            },
        ]
    )
    layers = [
        pdk.Layer(
            "PathLayer",
            data=net_line,
            get_path="path",
            get_color=[148, 163, 184, 200],
            width_min_pixels=2,
            width_max_pixels=4,
            pickable=True,
        ),
        pdk.Layer(
            "PathLayer",
            data=path_data,
            get_path="path",
            get_color=[251, 146, 60, 240],
            width_min_pixels=4,
            width_max_pixels=7,
            pickable=True,
        ),
        pdk.Layer(
            "ScatterplotLayer",
            data=ordered,
            get_position=["lon", "lat"],
            get_fill_color=[253, 224, 71, 200],
            get_radius=12,
            radius_min_pixels=3,
            radius_max_pixels=6,
        ),
        pdk.Layer(
            "ScatterplotLayer",
            data=endpoints,
            get_position=["lon", "lat"],
            get_fill_color="color",
            get_line_color=[255, 255, 255, 230],
            stroked=True,
            line_width_min_pixels=2,
            get_radius=25,
            radius_min_pixels=7,
            radius_max_pixels=12,
            pickable=True,
        ),
    ]
    zoom = _auto_zoom(ordered["lat"], ordered["lon"], min_zoom=11.0, max_zoom=15.0)
    return pdk.Deck(
        layers=layers,
        initial_view_state=pdk.ViewState(
            latitude=float(ordered["lat"].median()),
            longitude=float(ordered["lon"].median()),
            zoom=zoom,
            pitch=0,
        ),
        map_provider="carto",
        map_style=_resolve_map_style(light_mode),
        tooltip={"text": "{name}"},
    )


def build_speed_profile(track: pd.DataFrame, max_sog_limit: float) -> go.Figure:
    ordered = track.sort_values("base_datetime")
    fig = go.Figure()
    fig.add_hrect(
        y0=0.3,
        y1=max_sog_limit,
        fillcolor="rgba(251, 146, 60, 0.12)",
        line_width=0,
        annotation_text="低速徘徊区间",
        annotation_position="top left",
        annotation_font_color="#fb923c",
    )
    fig.add_trace(
        go.Scatter(
            x=ordered["base_datetime"],
            y=ordered["sog"],
            mode="lines+markers",
            line=dict(color="#fb923c", width=2.5),
            marker=dict(size=5),
            hovertemplate="时间：%{x}<br>航速：%{y:.1f} 节<extra></extra>",
        )
    )
    fig.update_layout(
        title="船舶航速变化曲线（节）",
        height=310,
        margin=dict(l=10, r=10, t=40, b=10),
        xaxis_title="观测时间 (UTC)",
        yaxis_title="航速 (节)",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        showlegend=False,
    )
    return fig


def build_benchmark_charts(summary: pd.DataFrame) -> tuple[go.Figure, go.Figure]:
    display = summary.copy()
    display["展示名称"] = display["strategy"].map(ENGINE_MODE_NAMES)
    colors = ["#ef4444", "#38bdf8", "#22c55e"][: len(display)]

    time_fig = go.Figure(
        go.Bar(
            x=display["展示名称"],
            y=display["执行耗时_ms"],
            text=display["执行耗时_ms"].map(lambda v: f"{v:.1f} ms"),
            textposition="outside",
            marker_color=colors,
        )
    )
    time_fig.update_layout(
        title="检索响应耗时对比（越低越快）",
        height=340,
        margin=dict(l=10, r=10, t=45, b=10),
        yaxis_title="执行耗时 (毫秒)",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )

    io_fig = go.Figure()
    io_fig.add_trace(
        go.Bar(
            name="内存缓冲命中页",
            x=display["展示名称"],
            y=display["缓冲命中页"],
            marker_color="#60a5fa",
        )
    )
    io_fig.add_trace(
        go.Bar(
            name="磁盘读取页",
            x=display["展示名称"],
            y=display["磁盘读取页"],
            marker_color="#f97316",
        )
    )
    io_fig.update_layout(
        title="引擎数据页访问量对比",
        barmode="stack",
        height=340,
        margin=dict(l=10, r=10, t=45, b=10),
        yaxis_title="数据页访问量 (8KB/页)",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
    )
    return time_fig, io_fig


def build_dispatch_csv(pairs_df: pd.DataFrame) -> bytes:
    """导出带 UTF-8 BOM 的海事告警处置简报，方便 Excel 直接打开。"""
    export_df = pairs_df[
        [
            "risk_level",
            "encounter_type",
            "rule_ref",
            "vessel_name_1",
            "mmsi_1",
            "vessel_type_label_1",
            "vessel_name_2",
            "mmsi_2",
            "vessel_type_label_2",
            "min_distance_m",
            "cpa_time",
            "give_way_vessel",
            "action_advice",
            "priority_tag",
        ]
    ].rename(
        columns={
            "risk_level": "风险等级",
            "encounter_type": "会遇局面",
            "rule_ref": "避碰规则依据",
            "vessel_name_1": "船A名称",
            "mmsi_1": "船A_MMSI",
            "vessel_type_label_1": "船A类型",
            "vessel_name_2": "船B名称",
            "mmsi_2": "船B_MMSI",
            "vessel_type_label_2": "船B类型",
            "min_distance_m": "最近会遇距离(米)",
            "cpa_time": "最险时刻(UTC)",
            "give_way_vessel": "建议让路船",
            "action_advice": "调度避让建议",
            "priority_tag": "重点船舶提示",
        }
    )
    return export_df.to_csv(index=False).encode("utf-8-sig")


# ── 页面头部 ───────────────────────────────────────────────────────────────

st.title("⚠️ 海事碰撞预警与异常行为监测中心")
db_ready, db_msg, _ = check_db_status()
if db_ready:
    st.caption(f"🟢 {db_msg} · 全海域风险态势监控 · COLREGs 智能避碰辅助决策 · 异常徘徊识别")
else:
    st.caption(f"🟡 离线数据模式运行中（{db_msg}）")

with st.sidebar:
    st.header("预警规则配置")
    t_min_utc, t_max_utc, t_peak_utc = get_time_bounds(db_ready)
    query_start_time: datetime | None = None
    query_end_time: datetime | None = None
    if t_min_utc is not None and t_max_utc is not None and t_max_utc > t_min_utc:
        slider_min = t_min_utc.replace(tzinfo=None, second=0, microsecond=0)
        slider_max = (t_max_utc.replace(tzinfo=None) + timedelta(seconds=59)).replace(
            second=0, microsecond=0
        )
        span = slider_max - slider_min
        if span > timedelta(hours=1):
            peak_naive = (
                t_peak_utc.replace(tzinfo=None, minute=0, second=0, microsecond=0)
                if t_peak_utc is not None
                else slider_min
            )
            default_start = min(max(peak_naive, slider_min), slider_max)
            default_end = min(default_start + timedelta(minutes=30), slider_max)
            if default_end <= default_start:
                default_start = max(slider_min, slider_max - timedelta(minutes=30))
                default_end = slider_max
            step_delta = timedelta(minutes=15)
        else:
            default_start = slider_min
            default_end = slider_max
            step_delta = timedelta(minutes=1)
        if slider_max > slider_min:
            sel_start, sel_end = st.slider(
                "监测时间段 (UTC)",
                min_value=slider_min,
                max_value=slider_max,
                value=(default_start, default_end),
                step=step_delta,
                format="MM-DD HH:mm",
                help="筛选指定时间窗口内的在航船舶会遇与异常徘徊目标；百万级大跨度数据默认自动聚焦最活跃 30 分钟窗口以保持实时响应。",
            )
            if sel_start > slider_min or sel_end < slider_max:
                query_start_time = sel_start.replace(tzinfo=timezone.utc)
                query_end_time = sel_end.replace(tzinfo=timezone.utc)

    distance_m = st.slider(
        "安全警戒距离（米）",
        min_value=100,
        max_value=2000,
        value=500,
        step=50,
        help="两艘船在同步时间窗口内间距低于该值时自动触发碰撞预警。",
    )
    time_window_sec = st.slider(
        "同步时间窗口（秒）",
        min_value=10,
        max_value=90,
        value=30,
        step=5,
        help="判定双船处于同一时刻的最大上报时间差（系统对每时刻优先匹配时间最接近点，消除滞后错位）。",
    )
    min_sog = st.slider(
        "排除靠泊静止船（节）",
        min_value=0.0,
        max_value=5.0,
        value=0.5,
        step=0.1,
        help="自动过滤码头静止停靠船只，聚焦在航船舶碰撞风险。",
    )
    hide_escort = st.toggle(
        "过滤伴航 / 编队作业误报",
        value=False,
        help="自动隐藏港内拖轮伴航或同向稳定编队船对，聚焦真实避碰冲突。",
    )
    strategy: CollisionStrategy = st.selectbox(
        "空间检索引擎模式",
        options=["segment_coarse", "bucket_bbox", "naive"],
        format_func=lambda key: ENGINE_MODE_NAMES[key],
        index=0,
    )

    st.divider()
    st.header("异常行为阈值")
    loiter_max_sog = st.slider("低速上限（节）", min_value=1.0, max_value=8.0, value=5.0, step=0.5)
    loiter_min_tort = st.slider("最小绕行倍数（航程/净位移）", min_value=1.2, max_value=6.0, value=2.0, step=0.2)
    loiter_min_turn = st.slider("最小累计转角（度）", min_value=180, max_value=900, value=300, step=30)

    st.divider()
    light_mode = st.toggle("浅色海图主题", value=False)

collision_result = cached_collision_query(
    db_ready=db_ready,
    distance_m=float(distance_m),
    time_window_sec=int(time_window_sec),
    min_sog=float(min_sog),
    strategy=strategy,
    start_time=query_start_time,
    end_time=query_end_time,
)
pairs_df = collision_result.pairs
if hide_escort and not pairs_df.empty:
    pairs_df = pairs_df[pairs_df["encounter_type"] != "伴航 / 编队并航"].reset_index(drop=True)

anomalies_df = cached_loitering_query(
    db_ready=db_ready,
    min_sog=0.3,
    max_sog=float(loiter_max_sog),
    min_path_m=300.0,
    min_tortuosity=float(loiter_min_tort),
    min_turn_deg=float(loiter_min_turn),
    start_time=query_start_time,
    end_time=query_end_time,
)

k1, k2, k3, k4 = st.columns(4)
high_risk_cnt = int((pairs_df["min_distance_m"] <= 200).sum()) if not pairs_df.empty else 0
k1.metric(
    "全海域活跃预警",
    f"{len(pairs_df):,} 对",
    delta=f"极高风险 {high_risk_cnt} 对" if high_risk_cnt else None,
    delta_color="inverse",
)
k2.metric("最近会遇间距", f"{pairs_df['min_distance_m'].min():.0f} 米" if not pairs_df.empty else "无告警")
k3.metric("异常徘徊船只", f"{len(anomalies_df):,} 艘")
k4.metric("引擎响应延迟", f"{collision_result.elapsed_ms:.1f} ms")

tab_warn, tab_anomaly, tab_diag = st.tabs(
    ["🚨 碰撞预警与动态推演", "🔄 异常徘徊监测", "⚙️ 引擎性能诊断"]
)

# ── Tab 1: 碰撞预警、避让建议与 60FPS 动态推演 ──────────────────────────────
with tab_warn:
    if pairs_df.empty:
        st.info("当前规则下未触发碰撞预警，可在左侧调整安全警戒距离或航速过滤阈值。")
    else:
        sel_col, exp_col = st.columns([4.0, 1.2])
        with sel_col:
            selected_idx = st.selectbox(
                "选择高危会遇船对（按风险距离升序排列）",
                options=list(range(len(pairs_df))),
                format_func=lambda idx: (
                    f"#{idx + 1}【{pairs_df.iloc[idx]['risk_level']} · {pairs_df.iloc[idx]['encounter_type']}】"
                    f"{pairs_df.iloc[idx]['vessel_name_1']} ↔ {pairs_df.iloc[idx]['vessel_name_2']}"
                    f" ｜ 最近 {pairs_df.iloc[idx]['min_distance_m']:.0f} 米"
                ),
            )
        with exp_col:
            st.write("")
            st.download_button(
                "📥 导出处置简报 (CSV)",
                data=build_dispatch_csv(pairs_df),
                file_name="maritime_collision_dispatch.csv",
                mime="text/csv",
                use_container_width=True,
            )

        sel = pairs_df.iloc[selected_idx]
        m1, m2 = int(sel["mmsi_1"]), int(sel["mmsi_2"])

        # 1. 全海域风险态势总览
        st.subheader("1. 全海域碰撞风险态势总览")
        st.markdown(
            "🔴 **极高风险（≤200m）** &nbsp;|&nbsp; 🟠 **高风险（≤500m）** &nbsp;|&nbsp; "
            "🟡 **中风险** &nbsp;|&nbsp; 💠 **青色光环**：当前聚焦船对"
        )
        st.pydeck_chart(
            build_overview_alert_map(pairs_df, sel, light_mode=light_mode),
            use_container_width=True,
            height=280,
        )

        st.divider()

        # 2. 同步轨迹精算 + COLREGs 避碰研判与动态会遇推演（保证顶部卡片、红圈、推演最险时刻 100% 数值一致）
        st.subheader(f"2. 智能避碰研判与动态会遇推演：{sel['vessel_name_1']} ↔ {sel['vessel_name_2']}")

        if db_ready:
            tracks = load_pair_tracks_postgis(
                m1, m2, start_time=query_start_time, end_time=query_end_time
            )
        else:
            sample_df = load_sample_df()
            tracks = sample_df[sample_df["mmsi"].isin([m1, m2])].copy()
            if query_start_time is not None:
                tracks = tracks[tracks["base_datetime"] >= pd.Timestamp(query_start_time)]
            if query_end_time is not None:
                tracks = tracks[tracks["base_datetime"] <= pd.Timestamp(query_end_time)]

        dist_series = compute_pair_distance_series(
            tracks, m1, m2, bucket_sec=int(time_window_sec), min_sog=float(min_sog)
        )

        # 用同秒精算的在航 CPA 统一卡片与推演的最险时刻/间距，彻底消除原始上报时间空档导致的数字偏差
        if not dist_series.empty:
            cpa_idx = find_unified_cpa_index(dist_series, sel.get("cpa_time"))
            cpa_frame = dist_series.iloc[cpa_idx]
            display_cpa_time = pd.Timestamp(cpa_frame["bucket_time"]).strftime("%Y-%m-%d %H:%M:%S UTC")
            display_min_dist = float(cpa_frame["distance_m"])
            display_sog_1 = cpa_frame["sog_1"]
            display_sog_2 = cpa_frame["sog_2"]
        else:
            display_cpa_time = pd.Timestamp(sel["cpa_time"]).strftime("%Y-%m-%d %H:%M:%S UTC")
            display_min_dist = float(sel["min_distance_m"])
            display_sog_1 = sel.get("sog_1")
            display_sog_2 = sel.get("sog_2")

        v1_desc = _fmt_vessel_meta(
            str(sel["vessel_name_1"]), str(sel["vessel_type_label_1"]), sel.get("length_1"), display_sog_1
        )
        v2_desc = _fmt_vessel_meta(
            str(sel["vessel_name_2"]), str(sel["vessel_type_label_2"]), sel.get("length_2"), display_sog_2
        )

        adv_col1, adv_col2 = st.columns([1.25, 1.35])
        with adv_col1:
            priority_line = f"\n- **高危船型提示**：`{sel['priority_tag']}`" if sel.get("priority_tag") else ""
            alert_body = (
                f"**会遇警报（{sel['risk_level']} · {sel['encounter_type']}）**\n"
                f"- **船 A**：{v1_desc}\n"
                f"- **船 B**：{v2_desc}\n"
                f"- **最险时刻**：`{display_cpa_time}` · 同秒最近间距 **`{display_min_dist:.1f} 米`**{priority_line}"
            )
            if sel["encounter_type"] == "伴航 / 编队并航":
                st.warning(alert_body)
            else:
                st.error(alert_body)
        with adv_col2:
            st.info(
                f"**VTS 避碰处置建议（{sel['rule_ref']}）**\n\n"
                f"- **责任划分**：`{sel['give_way_vessel']}`\n"
                f"- **处置建议**：{sel['action_advice']}"
            )

        if dist_series.empty:
            st.warning("当前船对暂无足够同步观测点可供动态推演。")
        else:
            replay_html = build_smooth_replay_html(
                pair_row=sel,
                tracks=tracks,
                dist_series=dist_series,
                threshold_m=float(distance_m),
                min_sog=float(min_sog),
                light_mode=light_mode,
            )
            components.html(replay_html, height=560, scrolling=False)

        with st.expander(f"展开全部 {len(pairs_df)} 对预警清单与避让建议", expanded=False):
            display_pairs = pairs_df[
                [
                    "risk_level",
                    "encounter_type",
                    "vessel_name_1",
                    "vessel_type_label_1",
                    "vessel_name_2",
                    "vessel_type_label_2",
                    "min_distance_m",
                    "give_way_vessel",
                    "action_advice",
                ]
            ].rename(
                columns={
                    "risk_level": "风险等级",
                    "encounter_type": "会遇局面",
                    "vessel_name_1": "船 A",
                    "vessel_type_label_1": "船 A 类型",
                    "vessel_name_2": "船 B",
                    "vessel_type_label_2": "船 B 类型",
                    "min_distance_m": "最近间距 (米)",
                    "give_way_vessel": "建议让路船",
                    "action_advice": "调度避让建议",
                }
            )
            st.dataframe(display_pairs, use_container_width=True, hide_index=True)

# ── Tab 2: 异常徘徊监测 ───────────────────────────────────────────────────
with tab_anomaly:
    if anomalies_df.empty:
        st.info("当前阈值下未检测到异常徘徊船只，可在左侧放宽绕行倍数或累计转角阈值。")
    else:
        anom_idx = st.selectbox(
            "选择异常船舶查看轨迹与行为诊断（按综合风险分降序排列）",
            options=list(range(len(anomalies_df))),
            format_func=lambda idx: (
                f"#{idx + 1}【{anomalies_df.iloc[idx]['anomaly_type']} · 风险分 {anomalies_df.iloc[idx]['risk_score']:.0f}】"
                f"{anomalies_df.iloc[idx]['vessel_name']}（{int(anomalies_df.iloc[idx]['mmsi'])}）"
                f" ｜ 绕行 {anomalies_df.iloc[idx]['tortuosity']:.1f} 倍 · 等效转 {anomalies_df.iloc[idx]['cumulative_turn_deg'] / 360.0:.1f} 圈"
            ),
        )
        sel_a = anomalies_df.iloc[anom_idx]
        sel_mmsi = int(sel_a["mmsi"])
        turns_count = float(sel_a["cumulative_turn_deg"]) / 360.0

        st.warning(
            f"**行为诊断（{sel_a['anomaly_type']} · 风险分 {sel_a['risk_score']:.0f}/100）**："
            f"**{sel_a['vessel_name']}** 在 **{sel_a['duration_min']:.0f} 分钟**内以平均 **{sel_a['mean_sog']:.2f} 节**航行了 "
            f"**{sel_a['path_length_m']:.0f} 米**，终点距起点仅 **{sel_a['net_displacement_m']:.0f} 米**"
            f"（绕行倍数 **{sel_a['tortuosity']:.1f} 倍**，累计转向约 **{turns_count:.1f} 圈**），建议值班员核实该船作业意图。"
        )

        if db_ready:
            v_track = load_vessel_track_postgis(
                sel_mmsi, start_time=query_start_time, end_time=query_end_time
            )
        else:
            sample_df = load_sample_df()
            v_track = sample_df[sample_df["mmsi"] == sel_mmsi].copy()
            if query_start_time is not None:
                v_track = v_track[v_track["base_datetime"] >= pd.Timestamp(query_start_time)]
            if query_end_time is not None:
                v_track = v_track[v_track["base_datetime"] <= pd.Timestamp(query_end_time)]

        left_a, right_a = st.columns([1.4, 1.0])
        with left_a:
            st.markdown(
                "🟢 **起点** &nbsp;&nbsp;|&nbsp;&nbsp; 🔴 **终点** &nbsp;&nbsp;|&nbsp;&nbsp; "
                "🟠 **橙线**：实际兜圈轨迹 &nbsp;&nbsp;|&nbsp;&nbsp; ⚪ **灰线**：起点到终点净位移"
            )
            st.pydeck_chart(
                build_anomaly_map(v_track, f"{sel_a['vessel_name']} ({sel_mmsi})", light_mode=light_mode),
                use_container_width=True,
            )
        with right_a:
            st.plotly_chart(
                build_speed_profile(v_track, float(loiter_max_sog)),
                use_container_width=True,
            )
            st.caption("系统自动过滤静止锚泊船与小幅 GPS 漂移，精准锁定低速移动并反复转向的可疑目标。")

        with st.expander(f"展开全部 {len(anomalies_df)} 艘异常徘徊船只清单", expanded=False):
            display_anom = anomalies_df.copy()
            display_anom["等效转圈数"] = (display_anom["cumulative_turn_deg"] / 360.0).round(2)
            display_anom = display_anom[
                [
                    "anomaly_type",
                    "risk_score",
                    "vessel_name",
                    "mmsi",
                    "mean_sog",
                    "path_length_m",
                    "net_displacement_m",
                    "tortuosity",
                    "等效转圈数",
                    "stay_radius_m",
                    "duration_min",
                ]
            ].rename(
                columns={
                    "anomaly_type": "异常类型",
                    "risk_score": "风险分",
                    "vessel_name": "船名",
                    "mmsi": "MMSI",
                    "mean_sog": "平均航速 (节)",
                    "path_length_m": "实际航程 (米)",
                    "net_displacement_m": "起终点净位移 (米)",
                    "tortuosity": "绕行倍数",
                    "stay_radius_m": "活动半径 (米)",
                    "duration_min": "持续时长 (分钟)",
                }
            )
            st.dataframe(display_anom, use_container_width=True, hide_index=True)

# ── Tab 3: 引擎性能诊断 ───────────────────────────────────────────────────
with tab_diag:
    st.markdown(
        "在同一批实时船位数据与预警阈值下，诊断对比 3 种空间检索引擎模式的响应延迟与结果一致性："
    )

    if not db_ready:
        st.info("请连接 PostGIS 数据库后运行引擎性能诊断。")
    else:
        if st.button("运行引擎性能诊断", type="primary"):
            bench_cfg = CollisionConfig(
                distance_m=float(distance_m),
                time_window_sec=int(time_window_sec),
                min_sog=float(min_sog),
                start_time=query_start_time,
                end_time=query_end_time,
            )
            with st.spinner("正在采集各检索引擎模式的实时执行延迟与 I/O 统计..."):
                summary_df, bench_results = benchmark_collision_strategies(bench_cfg)
            st.session_state["c_bench_summary"] = summary_df
            st.session_state["c_bench_results"] = bench_results

        if "c_bench_summary" in st.session_state:
            summary_df: pd.DataFrame = st.session_state["c_bench_summary"]
            bench_results = st.session_state["c_bench_results"]

            card_cols = st.columns(len(summary_df))
            for idx, (_, row) in enumerate(summary_df.iterrows()):
                strat_key: CollisionStrategy = row["strategy"]
                speedup = float(row["相对朴素加速比"])
                delta_text = f"提速 {speedup:.1f} 倍" if strat_key != "naive" else "标准扫描"
                card_cols[idx].metric(
                    ENGINE_MODE_NAMES[strat_key],
                    f"{float(row['执行耗时_ms']):.1f} ms",
                    delta=delta_text,
                    delta_color="normal" if strat_key != "naive" else "off",
                )

            c1, c2 = st.columns(2)
            time_fig, io_fig = build_benchmark_charts(summary_df)
            c1.plotly_chart(time_fig, use_container_width=True)
            c2.plotly_chart(io_fig, use_container_width=True)

            table_view = summary_df.copy()
            table_view["检索引擎模式"] = table_view["strategy"].map(ENGINE_MODE_NAMES)
            st.dataframe(
                table_view[
                    [
                        "检索引擎模式",
                        "检出船对数",
                        "执行耗时_ms",
                        "相对朴素加速比",
                        "总读写页数",
                        "执行计划关键算子",
                    ]
                ].rename(
                    columns={
                        "执行耗时_ms": "响应延迟 (ms)",
                        "相对朴素加速比": "加速比 (×)",
                        "总读写页数": "访问数据页数",
                    }
                ),
                use_container_width=True,
                hide_index=True,
            )

            with st.expander("查看数据库执行计划详情（EXPLAIN ANALYZE）"):
                for strat_key, res in bench_results.items():
                    st.markdown(f"**{ENGINE_MODE_NAMES[strat_key]}**")
                    if res.explain:
                        st.code(
                            json.dumps(res.explain.raw_plan, ensure_ascii=False, indent=2)[:4000],
                            language="json",
                        )
        else:
            st.caption("点击上方按钮即可实时诊断 3 种检索引擎模式的延迟与资源开销。")
