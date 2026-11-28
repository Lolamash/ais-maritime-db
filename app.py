"""海上 AIS 船舶轨迹监控与时空查询系统 - Streamlit 入口页（由同学 D 维护导航与总览）"""

import streamlit as st

st.set_page_config(
    page_title="海上 AIS 船舶轨迹监控与时空查询系统",
    page_icon="🚢",
    layout="wide",
)

st.title("🚢 海上 AIS 船舶轨迹监控与时空查询系统")
st.caption("PostgreSQL + PostGIS 时空数据库课程设计")

st.info(
    "请通过左侧导航栏切换功能页面：\n"
    "- **1_overview**：海域态势与轨迹压缩（同学 A）\n"
    "- **2_geofence**：手画电子围栏与空间索引初测（同学 B）\n"
    "- **3_collision**：碰撞预警与异常徘徊检测（同学 C）\n"
    "- **4_benchmark**：数据库性能实验室（同学 D）"
)
