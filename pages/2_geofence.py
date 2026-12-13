"""页面 2：手画电子围栏、违规船轨迹标红与空间索引初测（同学 B）。"""
from __future__ import annotations

import re
import sys
import time
from pathlib import Path

import folium
import streamlit as st
from folium.plugins import Draw
from streamlit_folium import st_folium

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from src.geofence.query import (
    query_violations,
    query_vessel_tracks,
    query_reference_points,
    query_stage_comparison,
    query_crossing_segments,
    list_zones,
    save_zone,
    delete_zone,
)
from src.geofence.benchmark import benchmark, DEFAULT_ZONE_WKT


@st.cache_data(ttl=60)
def _cached_reference_points():
    """参考船位只抽样一次并缓存 60s，避免每次重跑都查库（报告 P2）。"""
    return query_reference_points()


st.set_page_config(page_title="手画电子围栏", page_icon="🚧", layout="wide")
st.title("🚧 手画电子围栏与空间索引初测")
st.markdown(
    "在地图上画一个多边形禁航区，系统查出闯入的船、标红它的航迹，并对比三种索引的耗时。"
)


def geom_to_wkt(geometry):
    """把 Leaflet 画出的 GeoJSON 多边形转成 PostGIS 能读的 WKT。"""
    if geometry.get("type") != "Polygon":
        raise ValueError(f"只支持多边形，收到的是 {geometry.get('type')}")
    ring = geometry["coordinates"][0]
    if ring[0] != ring[-1]:
        ring = ring + [ring[0]]
    pts = ", ".join(f"{lon} {lat}" for lon, lat in ring)
    return f"POLYGON(({pts}))"


def wkt_to_ring(zone_wkt):
    """把 POLYGON WKT 还原成 folium 要的 [[lat, lon], ...]，用于重绘围栏。"""
    nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", zone_wkt)]
    return [[nums[i + 1], nums[i]] for i in range(0, len(nums) - 1, 2)]


def wkt_fingerprint(zone_wkt):
    """把围栏坐标规范化成一串固定数字，用于判断是不是"同一个圈"。

    坐标四舍五入到 5 位小数：程序重绘的圈和用户画的圈顶点顺序可能不同，
    但形状和位置一样，指纹就一样——避免被误判成新圈而反复 rerun。
    """
    nums = [round(float(x), 5) for x in re.findall(r"-?\d+(?:\.\d+)?", zone_wkt)]
    return tuple(sorted(nums))


# 用 session_state 记住围栏，任何一次重跑（缩放、点按钮）都不丢
zone_wkt = st.session_state.get("zone_wkt")

# last_drawn_fp：最后一次"由用户真正手画并被接受"的围栏指纹。
# 点"载入示例"或"加载已存禁航区"只改 zone_wkt、不动这个指纹，
# 于是回传的旧手画圈不会把新加载的围栏顶回去（验收报告 P1-1）。
if "last_drawn_fp" not in st.session_state:
    st.session_state.last_drawn_fp = wkt_fingerprint(zone_wkt) if zone_wkt else None

show_ref = st.checkbox("显示参考船位点（灰色小点，帮助定位画圈）", value=True)

# 预设示例：解决"盲画查出 0 条"，点一下就有一个确定有船的围栏
if st.button("载入示例禁航区（墨西哥湾，实测有船）"):
    st.session_state.zone_wkt = DEFAULT_ZONE_WKT
    st.rerun()

# 查出违规船 + 轨迹，供地图叠加；查库失败不拖垮整个页面
df = None
tracks = None
stage_df = None
cross_df = None
elapsed_ms = None
db_error = None
if zone_wkt:
    try:
        t0 = time.perf_counter()
        df = query_violations(zone_wkt)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        if not df.empty:
            # 全量下违规船可达数百艘，只给停留最久的 Top 30 画红线，
            # 防止 LIMIT 5000 按 MMSI 顺序截断 + 浏览器卡顿（报告 P2）
            top_mmsis = df.nlargest(30, "dwell_minutes")["mmsi"].tolist()
            tracks = query_vessel_tracks(top_mmsis)
        stage_df = query_stage_comparison(zone_wkt)
        cross_df = query_crossing_segments(zone_wkt)
    except Exception as exc:  # noqa: BLE001 - 页面层要给断库降级提示
        db_error = str(exc).splitlines()[0]

# 建地图：底图 -> 参考船位 -> 围栏红框 -> 违规船红轨迹，顺序即图层叠放顺序
m = folium.Map(location=[29.5, -91.0], zoom_start=7)

if show_ref:
    try:
        ref = _cached_reference_points()
        for _, row in ref.iterrows():
            folium.CircleMarker(
                location=[row["lat"], row["lon"]],
                radius=2,
                color="#555555",
                fill=True,
                fill_opacity=0.6,
                tooltip=str(row["mmsi"]),
            ).add_to(m)
    except Exception:  # noqa: BLE001 - 参考点只是辅助，失败不影响主流程
        pass

if zone_wkt:
    ring = wkt_to_ring(zone_wkt)
    folium.Polygon(
        locations=ring,
        color="red",
        weight=2,
        fill=True,
        fill_color="red",
        fill_opacity=0.15,
        tooltip="禁航区",
    ).add_to(m)
    # 地图跟随围栏位置：加载外海/远处围栏时视野不再锁死在默认中心
    m.fit_bounds(ring, padding=(30, 30))

if tracks is not None and not tracks.empty:
    for mmsi, group in tracks.groupby("mmsi"):
        points = [[row.lat, row.lon] for row in group.itertuples()]
        if len(points) >= 2:
            folium.PolyLine(points, color="red", weight=3, opacity=0.9).add_to(m)
        folium.CircleMarker(
            location=points[-1],
            radius=4,
            color="red",
            fill=True,
            fill_color="red",
            tooltip=str(mmsi),
        ).add_to(m)

Draw(
    draw_options={
        "polyline": False,
        "rectangle": False,
        "circle": False,
        "marker": False,
        "circlemarker": False,
        "polygon": True,
    },
    edit_options={"edit": True},
).add_to(m)

map_data = st_folium(
    m,
    height=460,
    use_container_width=True,
    key="zone_map",
    # 只回传画图字段：平移/缩放不再触发整页重跑（报告 P1-1）
    returned_objects=["last_active_drawing"],
)

# 只把"用户真的新画了图形"写回 zone_wkt，与 last_drawn_fp 比对而非 zone_wkt。
# 这样点示例/加载已存围栏改了 zone_wkt 后，st_folium 里残留的旧手画圈
# 指纹等于 last_drawn_fp，不会把新围栏顶回去。
if map_data and map_data.get("last_active_drawing"):
    geom = map_data["last_active_drawing"].get("geometry")
    if geom and geom.get("type") == "Polygon":
        new_wkt = geom_to_wkt(geom)
        new_fp = wkt_fingerprint(new_wkt)
        if new_fp != st.session_state.last_drawn_fp:
            st.session_state.zone_wkt = new_wkt
            st.session_state.last_drawn_fp = new_fp  # 只在新画时更新指纹
            st.rerun()

if db_error:
    st.error(f"数据库查询失败：{db_error}。请确认 Docker 容器已启动、数据已导入。")
elif zone_wkt:
    st.write(f"本次查询耗时：{elapsed_ms:.1f} ms")
    if df is not None and not df.empty:
        shown = min(30, len(df))
        st.caption(
            f"检出 {len(df)} 艘违规船；红色航迹画的是停留最久的 Top {shown} 艘"
            "（全量下防止浏览器卡顿，完整明细见下方表格）。"
        )
        st.dataframe(df, use_container_width=True)
    else:
        st.info("该围栏内没有检出违规船，可以试试示例围栏或把圈画大一点。")
    with st.expander("查看围栏 WKT"):
        st.code(zone_wkt)
else:
    st.info("请在地图上用多边形工具画一个禁航区，或点上面的示例按钮。")

# ---- 两阶段查询效果：三数据源的粗筛候选 vs 精算命中 ----
st.divider()
st.subheader("两阶段查询效果（三种数据源）")
st.caption(
    "同一围栏，分别查点位表与两种轨迹段表。&& 粗筛先砍掉大部分无关几何，"
    "ST_Intersects 精算再确认真正相交——两张数差距越大，说明粗筛省下的活越多。"
)
if stage_df is not None and not stage_df.empty:
    stage_show = stage_df.copy()
    stage_show["粗筛淘汰"] = stage_show["总行数"] - stage_show["粗筛候选"]
    stage_show = stage_show[["数据源", "总行数", "粗筛候选", "粗筛淘汰", "精算命中"]]
    st.dataframe(stage_show, use_container_width=True)
    st.caption(
        "注：点位表统计的是围栏内的船位点数；两张轨迹段表统计的是与围栏相交的轨迹段数。"
    )
else:
    st.info("画出围栏后，这里会并列显示三种数据源的过滤效果。")

# ---- 跨围栏穿行船：端点都在外、线段穿过，点查会漏 ----
with st.expander("跨围栏穿行船（线段穿过、端点在外，点查询会漏）"):
    st.caption(
        "船的两个上报点一头一尾跨过围栏、采样点恰好都落在外面时，"
        "只查 ais_points 会漏掉它。这里改查 ais_segments_adaptive 的轨迹线段补抓。"
    )
    if cross_df is not None and not cross_df.empty:
        st.caption(f"补抓到 {len(cross_df)} 条穿行轨迹段（按平均航速降序）。")
        st.dataframe(cross_df, use_container_width=True)
    else:
        st.info("该围栏内没有检出穿行轨迹段。")

# ---- 常用禁航区持久化（geofence_zones 表）----
st.divider()
st.subheader("我的禁航区（存库 / 加载）")
# 保存成功后会重跑一次，用一次性消息把提示带过来，否则会被重跑冲掉
if "zone_flash" in st.session_state:
    st.success(st.session_state.pop("zone_flash"))
zones_df = None
try:
    zones_df = list_zones()
except Exception as exc:  # noqa: BLE001
    st.caption(f"读取禁航区列表失败：{str(exc).splitlines()[0]}")
if zones_df is not None and not zones_df.empty:
    for row in zones_df.itertuples():
        c1, c2, c3 = st.columns([3, 6, 2])
        c1.write(f"**{row.zone_name}**")
        c2.caption(f"{row.zone_type or '未分类'} · {row.created_at}")
        if c3.button("加载", key=f"load_{row.zone_id}"):
            st.session_state.zone_wkt = row.zone_wkt
            st.rerun()
        if c3.button("删除", key=f"del_{row.zone_id}"):
            delete_zone(row.zone_id)
            st.rerun()
else:
    st.caption("库里还没有保存的禁航区。")

save_col1, save_col2, save_col3 = st.columns([5, 2, 2])
zone_name = save_col1.text_input("给当前围栏起个名字", placeholder="例如：港口禁航区 A")
zone_type = save_col2.selectbox(
    "类型", ["禁航区", "生态保护区", "锚地"], key="zone_type_sel"
)
if save_col3.button("保存当前围栏"):
    if not zone_wkt:
        st.warning("请先在地图上画一个围栏，再保存。")
    elif not zone_name.strip():
        st.warning("请先填写围栏名称。")
    else:
        try:
            new_id = save_zone(zone_name.strip(), zone_wkt, zone_type)
            st.session_state.zone_flash = f"已保存到 geofence_zones，zone_id={new_id}"
            st.rerun()
        except Exception as exc:  # noqa: BLE001
            st.error(f"保存失败：{str(exc).splitlines()[0]}")

st.divider()
st.subheader("索引对比实验")
st.caption(
    "三档跑同一条查询，实验在私有临时表上完成，不会改动共享业务表 ais_points 的索引。"
)
if st.button("运行索引对比"):
    with st.spinner("正在测三档索引，请稍候…"):
        try:
            bench_df = benchmark(zone_wkt or DEFAULT_ZONE_WKT)
            st.dataframe(bench_df, use_container_width=True)
            st.bar_chart(bench_df.set_index("索引")["耗时ms"])
        except Exception as exc:  # noqa: BLE001
            st.error(f"实验失败：{str(exc).splitlines()[0]}")
