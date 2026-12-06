"""页面 2：手画电子围栏与空间索引初测（同学 B）"""

from __future__ import annotations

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
from src.geofence.query import query_violations
from src.geofence.benchmark import benchmark

st.set_page_config(page_title="手画电子围栏", page_icon="🚧", layout="wide")
st.title("🚧 手画电子围栏与空间索引初测")

st.markdown("在地图上画一个多边形禁航区，系统会查询闯入该区域的船舶。")

m = folium.Map(location=[29.5, -91.0], zoom_start=7)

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

map_data = st_folium(m, height=460, use_container_width=True, key="zone_map")


def geom_to_wkt(geometry):
    """把 Leaflet 画出的 GeoJSON 多边形转成 PostGIS 能读的 WKT。"""
    ring = geometry["coordinates"][0]
    if ring[0] != ring[-1]:
        ring = ring + [ring[0]]
    pts = ", ".join(f"{lon} {lat}" for lon, lat in ring)
    return f"POLYGON(({pts}))"


drawn = map_data.get("last_active_drawing") if map_data else None
if drawn and drawn.get("geometry"):
    st.session_state.zone_wkt = geom_to_wkt(drawn["geometry"])

wkt = st.session_state.get("zone_wkt")
if wkt:
    t0 = time.perf_counter()
    df = query_violations(wkt)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    st.write(f"本次查询耗时：{elapsed_ms:.1f} ms")
    st.dataframe(df, use_container_width=True)
    with st.expander("查看围栏 WKT"):
        st.code(wkt)
else:
    st.info("请在地图上用多边形工具画一个禁航区。")


st.divider()
st.subheader("索引对比实验")

if st.button("运行索引对比"):
    with st.spinner("正在测三档索引，请稍候…"):
        bench_df = benchmark()
    st.dataframe(bench_df, use_container_width=True)
    st.bar_chart(bench_df.set_index("索引")["耗时ms"])
