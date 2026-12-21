"""海上 AIS 船舶轨迹监控与时空查询系统 - Streamlit 首页总控台与导航（同学 D 维护）。"""

from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.benchmark.setup_tables import get_benchmark_tables_status, probe_postgres_tcp
from src.common.db import query_df

st.set_page_config(
    page_title="海上 AIS 船舶轨迹监控与时空查询系统",
    page_icon="🚢",
    layout="wide",
)


def _format_bytes(num_bytes: float) -> str:
    size = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024.0 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"


@st.cache_data(ttl=20, show_spinner=False)
def _load_system_health() -> dict[str, object]:
    reachable, err = probe_postgres_tcp(timeout=1.5)
    if not reachable:
        return {"online": False, "error": err}
    try:
        meta = query_df(
            """
            SELECT
                current_database() AS db_name,
                PostGIS_Version() AS postgis_version,
                (SELECT raw_point_count FROM data_overview_stats) AS raw_points,
                (SELECT vessel_count FROM data_overview_stats) AS vessel_count,
                (SELECT raw_relation_bytes FROM data_overview_stats) AS raw_bytes,
                (SELECT fixed_relation_bytes FROM data_overview_stats) AS fixed_bytes,
                (SELECT adaptive_relation_bytes FROM data_overview_stats) AS adaptive_bytes
            """
        ).iloc[0]
        bench_status = get_benchmark_tables_status()
        return {
            "online": True,
            "db_name": str(meta["db_name"]),
            "postgis_version": str(meta["postgis_version"]),
            "raw_points": int(meta["raw_points"] or 0),
            "vessel_count": int(meta["vessel_count"] or 0),
            "raw_bytes": int(meta["raw_bytes"] or 0),
            "fixed_segments": bench_status.source_fixed_segments,
            "adaptive_segments": bench_status.source_adaptive_segments,
            "fixed_bytes": int(meta["fixed_bytes"] or 0),
            "adaptive_bytes": int(meta["adaptive_bytes"] or 0),
            "bench_points_ready": bench_status.points_ready,
            "bench_points_rows": bench_status.bench_points_rows,
            "bench_segments_ready": bench_status.segments_ready,
        }
    except Exception as exc:
        return {"online": False, "error": str(exc).splitlines()[0]}


# ── 页面头部 ───────────────────────────────────────────────────────────────

st.title("🚢 海上 AIS 船舶轨迹监控与时空查询系统")
st.caption("PostgreSQL 16 + PostGIS 3.5 时空数据引擎 ｜ 实时海域态势监控、禁航区监管与碰撞预警平台")

health = _load_system_health()

if health["online"]:
    st.success(
        f"🟢 PostGIS 引擎在线：`{health['db_name']}` · PostGIS `{health['postgis_version']}`"
    )
    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("AIS 船位点", f"{health['raw_points']:,}", delta=_format_bytes(health["raw_bytes"]), delta_color="off")
    k2.metric("活跃船舶数", f"{health['vessel_count']:,} 艘")
    k3.metric("固定窗口轨迹段", f"{health['fixed_segments']:,} 段", delta=_format_bytes(health["fixed_bytes"]), delta_color="off")
    k4.metric("自适应轨迹段", f"{health['adaptive_segments']:,} 段", delta=_format_bytes(health["adaptive_bytes"]), delta_color="off")
    bench_val = "已就绪" if health["bench_points_ready"] else "待初始化"
    bench_delta = (
        f"{health['bench_points_rows']:,} 行镜像"
        if health["bench_points_ready"]
        else "请在页面 4 初始化"
    )
    k5.metric("性能实验镜像表", bench_val, delta=bench_delta, delta_color="off")

    if int(health["raw_points"]) < 100_000:
        st.info(
            "ℹ️ 当前库中为 1 万级示例数据集；如需全量分析与性能压测，可导入百万级 NOAA AIS 数据并初始化镜像表。"
        )
else:
    st.warning(
        f"🟡 数据库暂未连接（{health['error']}）。页面 1 / 页面 3 支持内置 10k 真实样片离线预览；页面 2 / 页面 4 需连接 PostGIS 活库运行。"
    )

st.divider()
st.subheader("🧭 系统功能模块导航")

c1, c2, c3, c4 = st.columns(4)

with c1:
    with st.container(border=True):
        st.markdown("#### 🌊 1. 海域态势与轨迹压缩")
        st.caption("态势监控 · 轨迹建模")
        st.write("NOAA 船位清洗入库、海域密度热力图、单船回放与自适应轨迹分段压缩对照。")
        st.page_link("pages/1_overview.py", label="进入海域态势 →", use_container_width=True)

with c2:
    with st.container(border=True):
        st.markdown("#### 🚧 2. 手画电子围栏")
        st.caption("禁航区监管 · 空间检索")
        st.write("交互海图绘制任意多边形禁航区，检出闯入与穿行船只，支持围栏持久化与评测联动。")
        st.page_link("pages/2_geofence.py", label="进入电子围栏 →", use_container_width=True)

with c3:
    with st.container(border=True):
        st.markdown("#### ⚠️ 3. 碰撞预警与异常监测")
        st.caption("风险预警 · 避碰辅助")
        st.write("三级 PostGIS 近距会遇引擎、COLREGs 避碰建议、60FPS 动态推演与异常徘徊识别。")
        st.page_link("pages/3_collision.py", label="进入碰撞预警 →", use_container_width=True)

with c4:
    with st.container(border=True):
        st.markdown("#### 📊 4. 数据库性能实验室")
        st.caption("索引评测 · 存储观测")
        st.write("隔离镜像表存储 I/O 对照、7 档多维索引评测、并发写放大压测与读写权衡分析。")
        st.page_link("pages/4_benchmark.py", label="进入性能实验室 →", use_container_width=True)
