"""60FPS 客户端实时动态推演组件（零 DOM 重建丝滑拖动 + 离屏缓存同步间距曲线）。"""

from __future__ import annotations

import json
import math
from typing import Any

import pandas as pd


def _safe_float(val: object, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        f = float(val)
        return default if math.isnan(f) else f
    except (TypeError, ValueError):
        return default


def _compute_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    lat1_r, lon1_r = math.radians(lat1), math.radians(lon1)
    lat2_r, lon2_r = math.radians(lat2), math.radians(lon2)
    dlon = lon2_r - lon1_r
    y = math.sin(dlon) * math.cos(lat2_r)
    x = math.cos(lat1_r) * math.sin(lat2_r) - math.sin(lat1_r) * math.cos(lat2_r) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def find_unified_cpa_index(dist_series: pd.DataFrame, fallback_cpa_time: object | None = None) -> int:
    """在同秒对齐轨迹中定位在航（both_moving=True）的最险会遇帧索引。"""
    if dist_series.empty:
        return 0
    if "both_moving" in dist_series.columns:
        moving = dist_series[dist_series["both_moving"]]
        if not moving.empty:
            return int(moving["distance_m"].idxmin())
    if fallback_cpa_time is not None:
        cpa_ts = pd.Timestamp(fallback_cpa_time)
        if cpa_ts.tzinfo is None:
            cpa_ts = cpa_ts.tz_localize("UTC")
        diffs = (pd.to_datetime(dist_series["bucket_time"], utc=True) - cpa_ts).abs()
        return int(diffs.idxmin())
    return int(dist_series["distance_m"].idxmin())


def build_smooth_replay_html(
    *,
    pair_row: pd.Series,
    tracks: pd.DataFrame,
    dist_series: pd.DataFrame,
    threshold_m: float,
    min_sog: float = 0.5,
    light_mode: bool = False,
) -> str:
    """构建自包含的 60FPS 动态会遇推演 HTML/JS 组件（零 DOM 重建，拖动与播放丝滑无卡顿）。"""
    m1, m2 = int(pair_row["mmsi_1"]), int(pair_row["mmsi_2"])
    t1 = tracks[tracks["mmsi"] == m1].sort_values("base_datetime")
    t2 = tracks[tracks["mmsi"] == m2].sort_values("base_datetime")

    full_path_1 = [[float(r.lat), float(r.lon)] for r in t1.itertuples(index=False)]
    full_path_2 = [[float(r.lat), float(r.lon)] for r in t2.itertuples(index=False)]

    frames: list[dict[str, Any]] = []
    n_frames = len(dist_series)
    for idx in range(n_frames):
        row = dist_series.iloc[idx]
        lat1, lon1 = float(row["lat_1"]), float(row["lon_1"])
        lat2, lon2 = float(row["lat_2"]), float(row["lon_2"])

        cog1 = _safe_float(row.get("cog_1"), default=-1.0)
        cog2 = _safe_float(row.get("cog_2"), default=-1.0)
        if (cog1 < 0 or cog1 >= 360) and idx + 1 < n_frames:
            nxt = dist_series.iloc[idx + 1]
            cog1 = _compute_bearing(lat1, lon1, float(nxt["lat_1"]), float(nxt["lon_1"]))
        if (cog2 < 0 or cog2 >= 360) and idx + 1 < n_frames:
            nxt = dist_series.iloc[idx + 1]
            cog2 = _compute_bearing(lat2, lon2, float(nxt["lat_2"]), float(nxt["lon_2"]))

        sog1 = round(_safe_float(row.get("sog_1"), 0.0), 1)
        sog2 = round(_safe_float(row.get("sog_2"), 0.0), 1)
        both_moving = (
            bool(row["both_moving"])
            if "both_moving" in dist_series.columns
            else (sog1 >= min_sog and sog2 >= min_sog)
        )

        ts = pd.Timestamp(row["bucket_time"])
        frames.append(
            {
                "epoch": float(ts.timestamp()),
                "label": ts.strftime("%H:%M:%S"),
                "lat1": lat1,
                "lon1": lon1,
                "sog1": sog1,
                "cog1": round(cog1 if cog1 >= 0 else 0.0, 1),
                "lat2": lat2,
                "lon2": lon2,
                "sog2": sog2,
                "cog2": round(cog2 if cog2 >= 0 else 0.0, 1),
                "dist": round(float(row["distance_m"]), 1),
                "bothMoving": both_moving,
            }
        )

    cpa_idx = find_unified_cpa_index(dist_series, pair_row.get("cpa_time"))
    if frames:
        cpa_frame = frames[cpa_idx]
        cpa_lat = (cpa_frame["lat1"] + cpa_frame["lat2"]) / 2.0
        cpa_lon = (cpa_frame["lon1"] + cpa_frame["lon2"]) / 2.0
    else:
        cpa_lat = float(pair_row["mid_lat"])
        cpa_lon = float(pair_row["mid_lon"])

    payload = {
        "name1": str(pair_row["vessel_name_1"]),
        "name2": str(pair_row["vessel_name_2"]),
        "mmsi1": m1,
        "mmsi2": m2,
        "cpaLat": cpa_lat,
        "cpaLon": cpa_lon,
        "threshold": float(threshold_m),
        "minSog": float(min_sog),
        "cpaIdx": cpa_idx,
        "fullPath1": full_path_1,
        "fullPath2": full_path_2,
        "frames": frames,
        "lightMode": bool(light_mode),
    }

    bg = "#f8fafc" if light_mode else "#0e1117"
    card_bg = "#ffffff" if light_mode else "#161b22"
    border = "#e2e8f0" if light_mode else "#30363d"
    text_main = "#0f172a" if light_mode else "#e6edf3"
    text_muted = "#64748b" if light_mode else "#94a3b8"
    payload_json = json.dumps(payload, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif; }}
  body {{ background: {bg}; color: {text_main}; overflow: hidden; }}
  .wrap {{ display: flex; flex-direction: column; gap: 10px; padding: 4px 2px; height: 545px; }}
  .toolbar {{
    display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
    background: {card_bg}; border: 1px solid {border}; border-radius: 10px; padding: 10px 14px;
  }}
  .btn {{
    background: #2563eb; color: #fff; border: none; border-radius: 7px; padding: 6px 13px;
    font-size: 13px; font-weight: 600; cursor: pointer; white-space: nowrap;
  }}
  .btn:hover {{ opacity: 0.9; }}
  .btn-sec {{
    background: transparent; color: {text_main}; border: 1px solid {border};
    border-radius: 7px; padding: 5px 10px; font-size: 12px; cursor: pointer; white-space: nowrap;
  }}
  .btn-sec:hover {{ border-color: #38bdf8; color: #38bdf8; }}
  .slider-box {{ flex: 1; min-width: 220px; display: flex; align-items: center; gap: 10px; }}
  input[type=range] {{
    flex: 1; accent-color: #38bdf8; height: 6px; cursor: pointer;
  }}
  .hud-pill {{
    font-size: 12px; font-weight: 600; padding: 4px 10px; border-radius: 999px; white-space: nowrap;
    border: 1px solid {border};
  }}
  .pill-danger {{ background: rgba(239,68,68,.18); color: #ef4444; border-color: rgba(239,68,68,.5); }}
  .pill-warn {{ background: rgba(245,158,11,.18); color: #f59e0b; border-color: rgba(245,158,11,.5); }}
  .pill-safe {{ background: rgba(34,197,94,.16); color: #22c55e; border-color: rgba(34,197,94,.45); }}
  .main-grid {{ display: flex; gap: 12px; flex: 1; min-height: 0; }}
  .map-panel {{
    flex: 1.45; position: relative; border-radius: 10px; overflow: hidden; border: 1px solid {border};
  }}
  #map {{ width: 100%; height: 100%; background: {bg}; }}
  .legend-bar {{
    position: absolute; top: 10px; left: 50px; z-index: 600;
    background: rgba(15, 23, 42, 0.84); color: #f8fafc; font-size: 12px;
    padding: 5px 11px; border-radius: 8px; border: 1px solid rgba(255,255,255,.15);
    pointer-events: none;
  }}
  .side-panel {{
    flex: 1.0; display: flex; flex-direction: column; gap: 10px; min-width: 0;
  }}
  .telemetry-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }}
  .card {{
    background: {card_bg}; border: 1px solid {border}; border-radius: 10px; padding: 10px 12px;
  }}
  .card-title {{ font-size: 11px; color: {text_muted}; margin-bottom: 4px; }}
  .card-val {{ font-size: 16px; font-weight: 700; }}
  .card-sub {{ font-size: 11px; color: {text_muted}; margin-top: 2px; }}
  .chart-card {{
    flex: 1; display: flex; flex-direction: column;
    background: {card_bg}; border: 1px solid {border}; border-radius: 10px; padding: 10px 12px; min-height: 0;
  }}
  .chart-title {{ font-size: 12px; font-weight: 600; margin-bottom: 6px; color: {text_main}; }}
  #distCanvas {{ width: 100%; flex: 1; min-height: 0; display: block; }}
  .dist-label {{
    background: rgba(15, 23, 42, 0.9); color: #fff; font-weight: 700; font-size: 12px;
    padding: 2px 7px; border-radius: 6px; border: 1px solid #ef4444; white-space: nowrap;
    transform: translate(-50%, -140%); display: inline-block;
  }}
  .dist-label.safe {{ border-color: #38bdf8; }}
  .dist-label.warn {{ border-color: #f59e0b; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="toolbar">
    <button id="playBtn" class="btn">▶ 播放推演</button>
    <button id="speedBtn" class="btn-sec">倍速: 1×</button>
    <button id="cpaBtn" class="btn-sec">🎯 最险时刻</button>
    <div class="slider-box">
      <input id="timeSlider" type="range" min="0" max="1000" value="0" step="1" />
    </div>
    <span id="timePill" class="hud-pill">--:--:-- UTC</span>
    <span id="statusPill" class="hud-pill pill-safe">安全距离</span>
  </div>

  <div class="main-grid">
    <div class="map-panel">
      <div class="legend-bar">
        <span style="color:#00d7ff;">●</span> 船 A: <b id="legA"></b> &nbsp;|&nbsp;
        <span style="color:#ffa500;">●</span> 船 B: <b id="legB"></b> &nbsp;|&nbsp;
        <span style="color:#ef4444;">◯</span> 警戒圈 (<span id="legThr"></span>m)
      </div>
      <div id="map"></div>
    </div>

    <div class="side-panel">
      <div class="telemetry-grid">
        <div class="card">
          <div class="card-title">实时两船间距</div>
          <div id="valDist" class="card-val">-- 米</div>
          <div id="valTrend" class="card-sub">--</div>
        </div>
        <div class="card">
          <div class="card-title">当前态势判定</div>
          <div id="valState" class="card-val">--</div>
          <div id="valThrSub" class="card-sub">警戒阈值 -- 米</div>
        </div>
        <div class="card">
          <div class="card-title" style="color:#00b8e6;">🔵 船 A 实时动态</div>
          <div id="valShipA" class="card-val">--</div>
          <div id="subShipA" class="card-sub">--</div>
        </div>
        <div class="card">
          <div class="card-title" style="color:#f59e0b;">🟠 船 B 实时动态</div>
          <div id="valShipB" class="card-val">--</div>
          <div id="subShipB" class="card-sub">--</div>
        </div>
      </div>

      <div class="chart-card">
        <div class="chart-title">两船间距实时演化曲线（青线 = 双船在航｜灰虚线 = 含靠泊静止船）</div>
        <canvas id="distCanvas"></canvas>
      </div>
    </div>
  </div>
</div>

<script src="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
const DATA = {payload_json};
const frames = DATA.frames || [];
const N = frames.length;

document.getElementById("legA").textContent = DATA.name1;
document.getElementById("legB").textContent = DATA.name2;
document.getElementById("legThr").textContent = Math.round(DATA.threshold);
document.getElementById("valThrSub").textContent = `安全警戒阈值 ${{Math.round(DATA.threshold)}} 米`;

const elTimePill = document.getElementById("timePill");
const elStatusPill = document.getElementById("statusPill");
const elValDist = document.getElementById("valDist");
const elValTrend = document.getElementById("valTrend");
const elValState = document.getElementById("valState");
const elValShipA = document.getElementById("valShipA");
const elSubShipA = document.getElementById("subShipA");
const elValShipB = document.getElementById("valShipB");
const elSubShipB = document.getElementById("subShipB");

function lerp(a, b, t) {{ return a + (b - a) * t; }}
function lerpAngle(a, b, t) {{
  let diff = ((b - a + 540) % 360) - 180;
  return (a + diff * t + 360) % 360;
}}
function fmtUTC(epochSec) {{
  const d = new Date(epochSec * 1000);
  const pad = n => String(n).padStart(2, "0");
  return `${{pad(d.getUTCHours())}}:${{pad(d.getUTCMinutes())}}:${{pad(d.getUTCSeconds())}}`;
}}
function haversineM(lat1, lon1, lat2, lon2) {{
  const R = 6371008.8;
  const r1 = lat1 * Math.PI / 180, r2 = lat2 * Math.PI / 180;
  const dlat = (lat2 - lat1) * Math.PI / 180;
  const dlon = (lon2 - lon1) * Math.PI / 180;
  const a = Math.sin(dlat/2)**2 + Math.cos(r1)*Math.cos(r2)*Math.sin(dlon/2)**2;
  return 2 * R * Math.asin(Math.sqrt(Math.min(1, Math.max(0, a))));
}}

function sampleState(progress) {{
  if (N === 0) return null;
  if (N === 1) return {{ ...frames[0], idxFloat: 0, i0: 0 }};
  const pos = progress * (N - 1);
  const i0 = Math.min(N - 2, Math.floor(pos));
  const i1 = i0 + 1;
  const t = pos - i0;
  const f0 = frames[i0], f1 = frames[i1];
  const lat1 = lerp(f0.lat1, f1.lat1, t);
  const lon1 = lerp(f0.lon1, f1.lon1, t);
  const lat2 = lerp(f0.lat2, f1.lat2, t);
  const lon2 = lerp(f0.lon2, f1.lon2, t);
  const sog1 = lerp(f0.sog1, f1.sog1, t);
  const sog2 = lerp(f0.sog2, f1.sog2, t);
  return {{
    idxFloat: pos,
    i0,
    epoch: lerp(f0.epoch, f1.epoch, t),
    lat1, lon1,
    sog1,
    cog1: lerpAngle(f0.cog1, f1.cog1, t),
    lat2, lon2,
    sog2,
    cog2: lerpAngle(f0.cog2, f1.cog2, t),
    dist: haversineM(lat1, lon1, lat2, lon2),
    bothMoving: sog1 >= DATA.minSog && sog2 >= DATA.minSog,
  }};
}}

// 预先创建一次 SVG 图标，后续每帧仅修改 transform 属性（零 DOM 重建）
function createPersistentShipIcon(id, color) {{
  const html = `<svg width="26" height="26" viewBox="0 0 26 26" xmlns="http://www.w3.org/2000/svg">
    <g id="${{id}}" transform="rotate(0 13 13)">
      <polygon points="13,2 21,22 13,17 5,22" fill="${{color}}" stroke="#ffffff" stroke-width="1.8" stroke-linejoin="round"/>
    </g>
  </svg>`;
  return L.divIcon({{ html, className: "", iconSize: [26, 26], iconAnchor: [13, 13] }});
}}

const map = L.map("map", {{ zoomControl: true, attributionControl: false, preferCanvas: true }});

const darkBase = L.layerGroup([
  L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{{z}}/{{y}}/{{x}}", {{
    maxNativeZoom: 16, maxZoom: 19,
  }}),
  L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{{z}}/{{y}}/{{x}}", {{
    maxNativeZoom: 16, maxZoom: 19, opacity: 0.85,
  }}),
]);
const lightBase = L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{{z}}/{{y}}/{{x}}", {{
  maxNativeZoom: 18, maxZoom: 19,
}});
const satelliteBase = L.layerGroup([
  L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}", {{
    maxNativeZoom: 18, maxZoom: 19,
  }}),
  L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{{z}}/{{y}}/{{x}}", {{
    maxNativeZoom: 18, maxZoom: 19, opacity: 0.75,
  }}),
]);

(DATA.lightMode ? lightBase : darkBase).addTo(map);
L.control.layers(
  {{ "深色海图": darkBase, "浅色港图": lightBase, "卫星影像": satelliteBase }},
  null,
  {{ position: "topright" }}
).addTo(map);

const dangerCircle = L.circle([DATA.cpaLat, DATA.cpaLon], {{
  radius: DATA.threshold,
  color: "#ef4444",
  weight: 2,
  dashArray: "6 5",
  fillColor: "#ef4444",
  fillOpacity: 0.12,
}}).addTo(map);

if (DATA.fullPath1.length >= 2) {{
  L.polyline(DATA.fullPath1, {{ color: "#00d7ff", weight: 2.5, opacity: 0.28, dashArray: "5 5" }}).addTo(map);
}}
if (DATA.fullPath2.length >= 2) {{
  L.polyline(DATA.fullPath2, {{ color: "#ffa500", weight: 2.5, opacity: 0.28, dashArray: "5 5" }}).addTo(map);
}}

const trailA = L.polyline([], {{ color: "#00d7ff", weight: 4.5, opacity: 0.95 }}).addTo(map);
const trailB = L.polyline([], {{ color: "#ffa500", weight: 4.5, opacity: 0.95 }}).addTo(map);
const linkLine = L.polyline([], {{ color: "#ef4444", weight: 3.5, opacity: 0.95 }}).addTo(map);
const markerA = L.marker([DATA.cpaLat, DATA.cpaLon], {{ icon: createPersistentShipIcon("shipSvgA", "#00d7ff"), zIndexOffset: 500 }}).addTo(map);
const markerB = L.marker([DATA.cpaLat, DATA.cpaLon], {{ icon: createPersistentShipIcon("shipSvgB", "#ffa500"), zIndexOffset: 500 }}).addTo(map);
const distMarker = L.marker([DATA.cpaLat, DATA.cpaLon], {{
  icon: L.divIcon({{ html: '<div id="distBadge" class="dist-label safe">--</div>', className: "", iconSize: [0, 0], iconAnchor: [0, 0] }}),
  interactive: false,
  zIndexOffset: 600,
}}).addTo(map);

const allPts = [...DATA.fullPath1, ...DATA.fullPath2];
if (allPts.length > 0) {{
  map.fitBounds(L.latLngBounds(allPts), {{ padding: [36, 36], maxZoom: 15 }});
}} else {{
  map.setView([DATA.cpaLat, DATA.cpaLon], 13);
}}

// 离屏缓存静态距离曲线底图（只在初始化和窗口 resize 时画一次，拖动期间每帧仅 copy + 画 1 条游标）
const canvas = document.getElementById("distCanvas");
const ctx = canvas.getContext("2d");
const bgCanvas = document.createElement("canvas");
const bgCtx = bgCanvas.getContext("2d");

let chartMeta = null;

function rebuildChartBackground() {{
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(100, Math.floor(rect.width));
  const h = Math.max(100, Math.floor(rect.height));
  canvas.width = bgCanvas.width = w * dpr;
  canvas.height = bgCanvas.height = h * dpr;
  bgCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  bgCtx.clearRect(0, 0, w, h);

  if (N === 0) {{ chartMeta = null; return; }}
  const padL = 44, padR = 14, padT = 14, padB = 26;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;

  const maxD = Math.max(DATA.threshold * 1.4, ...frames.map(f => f.dist)) * 1.08;
  const minT = frames[0].epoch;
  const maxT = Math.max(frames[N - 1].epoch, minT + 1);
  const xOf = ep => padL + ((ep - minT) / (maxT - minT)) * plotW;
  const yOf = d => padT + plotH - (Math.min(d, maxD) / maxD) * plotH;
  chartMeta = {{ w, h, dpr, padL, padR, padT, padB, plotW, plotH, maxD, minT, maxT, xOf, yOf }};

  const yThr = yOf(DATA.threshold);
  bgCtx.fillStyle = "rgba(239, 68, 68, 0.14)";
  bgCtx.fillRect(padL, yThr, plotW, padT + plotH - yThr);

  bgCtx.strokeStyle = DATA.lightMode ? "rgba(15,23,42,0.08)" : "rgba(255,255,255,0.08)";
  bgCtx.fillStyle = "{text_muted}";
  bgCtx.font = "11px sans-serif";
  bgCtx.textAlign = "right";
  for (let k = 0; k <= 3; k++) {{
    const val = (maxD / 3) * k;
    const yy = yOf(val);
    bgCtx.beginPath(); bgCtx.moveTo(padL, yy); bgCtx.lineTo(padL + plotW, yy); bgCtx.stroke();
    bgCtx.fillText(Math.round(val) + "m", padL - 6, yy + 4);
  }}

  bgCtx.save();
  bgCtx.strokeStyle = "#ef4444";
  bgCtx.lineWidth = 1.6;
  bgCtx.setLineDash([5, 4]);
  bgCtx.beginPath(); bgCtx.moveTo(padL, yThr); bgCtx.lineTo(padL + plotW, yThr); bgCtx.stroke();
  bgCtx.restore();

  // 批量画灰虚线（静止段）与青实线（在航段）
  bgCtx.save();
  bgCtx.strokeStyle = "rgba(148, 163, 184, 0.55)";
  bgCtx.lineWidth = 1.6;
  bgCtx.setLineDash([4, 3]);
  bgCtx.beginPath();
  for (let i = 0; i < N - 1; i++) {{
    if (!(frames[i].bothMoving && frames[i + 1].bothMoving)) {{
      bgCtx.moveTo(xOf(frames[i].epoch), yOf(frames[i].dist));
      bgCtx.lineTo(xOf(frames[i + 1].epoch), yOf(frames[i + 1].dist));
    }}
  }}
  bgCtx.stroke();
  bgCtx.restore();

  bgCtx.strokeStyle = "#38bdf8";
  bgCtx.lineWidth = 2.5;
  bgCtx.beginPath();
  for (let i = 0; i < N - 1; i++) {{
    if (frames[i].bothMoving && frames[i + 1].bothMoving) {{
      bgCtx.moveTo(xOf(frames[i].epoch), yOf(frames[i].dist));
      bgCtx.lineTo(xOf(frames[i + 1].epoch), yOf(frames[i + 1].dist));
    }}
  }}
  bgCtx.stroke();

  const cf = frames[DATA.cpaIdx];
  bgCtx.fillStyle = "#ef4444";
  bgCtx.beginPath(); bgCtx.arc(xOf(cf.epoch), yOf(cf.dist), 4.5, 0, Math.PI * 2); bgCtx.fill();

  bgCtx.fillStyle = "{text_muted}";
  bgCtx.textAlign = "left";
  bgCtx.fillText(frames[0].label, padL, h - 7);
  bgCtx.textAlign = "right";
  bgCtx.fillText(frames[N - 1].label, padL + plotW, h - 7);
}}

function drawCursor(curState) {{
  if (!chartMeta || !curState) return;
  const {{ w, h, dpr, padT, plotH, xOf, yOf }} = chartMeta;
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(bgCanvas, 0, 0);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const cx = xOf(curState.epoch);
  const cy = yOf(curState.dist);
  ctx.save();
  ctx.strokeStyle = "#facc15";
  ctx.lineWidth = 1.8;
  ctx.setLineDash([3, 3]);
  ctx.beginPath(); ctx.moveTo(cx, padT); ctx.lineTo(cx, padT + plotH); ctx.stroke();
  ctx.restore();

  const activeAlert = curState.dist <= DATA.threshold && curState.bothMoving;
  ctx.fillStyle = activeAlert ? "#ef4444" : "#facc15";
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 2;
  ctx.beginPath(); ctx.arc(cx, cy, 6.5, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
}}

let lastLinkMode = null;
let pendingProgress = null;
let renderScheduled = false;

function renderProgressNow(progress) {{
  const st = sampleState(progress);
  if (!st) return;

  const pA = [], pB = [];
  for (let i = 0; i <= st.i0; i++) {{
    pA.push([frames[i].lat1, frames[i].lon1]);
    pB.push([frames[i].lat2, frames[i].lon2]);
  }}
  pA.push([st.lat1, st.lon1]);
  pB.push([st.lat2, st.lon2]);

  trailA.setLatLngs(pA);
  trailB.setLatLngs(pB);
  markerA.setLatLng([st.lat1, st.lon1]);
  markerB.setLatLng([st.lat2, st.lon2]);

  // 直接旋转已有 SVG <g> 元素，彻底杜绝 setIcon 引起的 DOM 销毁重建
  const gA = document.getElementById("shipSvgA");
  if (gA) gA.setAttribute("transform", `rotate(${{st.cog1.toFixed(1)}} 13 13)`);
  const gB = document.getElementById("shipSvgB");
  if (gB) gB.setAttribute("transform", `rotate(${{st.cog2.toFixed(1)}} 13 13)`);

  const inDanger = st.dist <= DATA.threshold;
  const activeAlert = inDanger && st.bothMoving;
  const linkMode = activeAlert ? "danger" : (inDanger ? "warn" : "safe");

  linkLine.setLatLngs([[st.lat1, st.lon1], [st.lat2, st.lon2]]);
  if (linkMode !== lastLinkMode) {{
    lastLinkMode = linkMode;
    linkLine.setStyle({{
      color: activeAlert ? "#ef4444" : (inDanger ? "#f59e0b" : "#94a3b8"),
      weight: activeAlert ? 4 : 2.2,
      dashArray: activeAlert ? null : "4 4",
    }});
    dangerCircle.setStyle({{ fillOpacity: activeAlert ? 0.22 : 0.08 }});
  }}

  const midLat = (st.lat1 + st.lat2) / 2, midLon = (st.lon1 + st.lon2) / 2;
  distMarker.setLatLng([midLat, midLon]);
  const badge = document.getElementById("distBadge");
  if (badge) {{
    badge.textContent = `${{activeAlert ? '⚠ ' : ''}}${{Math.round(st.dist)}}m`;
    badge.className = "dist-label" + (activeAlert ? "" : (inDanger ? " warn" : " safe"));
  }}

  elTimePill.textContent = fmtUTC(st.epoch) + " UTC";
  if (activeAlert) {{
    elStatusPill.textContent = "⚠ 在航危险警戒";
    elStatusPill.className = "hud-pill pill-danger";
  }} else if (inDanger && !st.bothMoving) {{
    elStatusPill.textContent = "⏸ 含靠泊静止船";
    elStatusPill.className = "hud-pill pill-warn";
  }} else {{
    elStatusPill.textContent = "✓ 安全距离";
    elStatusPill.className = "hud-pill pill-safe";
  }}

  elValDist.textContent = `${{st.dist.toFixed(1)}} 米`;
  elValDist.style.color = activeAlert ? "#ef4444" : (inDanger ? "#f59e0b" : "{text_main}");

  const prev = sampleState(Math.max(0, progress - 0.015));
  let trend = "保持并行";
  if (Math.abs(st.idxFloat - DATA.cpaIdx) < 0.25) trend = "🔴 在航最险会遇时刻 (CPA)";
  else if (!st.bothMoving) trend = "含靠泊静止船（未触发在航预警）";
  else if (prev && st.dist < prev.dist - 0.8) trend = "⬇️ 正在持续逼近";
  else if (prev && st.dist > prev.dist + 0.8) trend = "⬆️ 正在逐步驶离";
  elValTrend.textContent = trend;

  if (activeAlert) {{
    elValState.textContent = "已闯入警戒圈";
    elValState.style.color = "#ef4444";
  }} else if (inDanger && !st.bothMoving) {{
    elValState.textContent = "静止船过滤区";
    elValState.style.color = "#f59e0b";
  }} else {{
    elValState.textContent = "正常通行";
    elValState.style.color = "#22c55e";
  }}

  elValShipA.textContent = `${{st.sog1.toFixed(1)}} 节`;
  elSubShipA.textContent = `航向 ${{Math.round(st.cog1)}}° · ${{DATA.name1}}`;
  elValShipB.textContent = `${{st.sog2.toFixed(1)}} 节`;
  elSubShipB.textContent = `航向 ${{Math.round(st.cog2)}}° · ${{DATA.name2}}`;

  drawCursor(st);
}}

function scheduleRender(progress) {{
  pendingProgress = progress;
  if (!renderScheduled) {{
    renderScheduled = true;
    requestAnimationFrame(() => {{
      renderScheduled = false;
      if (pendingProgress !== null) renderProgressNow(pendingProgress);
    }});
  }}
}}

const slider = document.getElementById("timeSlider");
const playBtn = document.getElementById("playBtn");
const speedBtn = document.getElementById("speedBtn");
const cpaBtn = document.getElementById("cpaBtn");

let playing = false;
let speedMult = 1;
let rafId = null;
let lastTs = null;

function setProgress(p, immediate = false) {{
  const clamped = Math.max(0, Math.min(1, p));
  slider.value = Math.round(clamped * 1000);
  if (immediate) renderProgressNow(clamped);
  else scheduleRender(clamped);
}}

function stopPlay() {{
  playing = false;
  playBtn.textContent = "▶ 播放推演";
  if (rafId) cancelAnimationFrame(rafId);
  rafId = null;
  lastTs = null;
}}

function tick(ts) {{
  if (!playing) return;
  if (lastTs === null) lastTs = ts;
  const dt = (ts - lastTs) / 1000;
  lastTs = ts;
  let nextP = (Number(slider.value) / 1000) + dt * 0.1 * speedMult;
  if (nextP >= 1) {{
    setProgress(1, true);
    stopPlay();
    return;
  }}
  setProgress(nextP, true);
  rafId = requestAnimationFrame(tick);
}}

slider.addEventListener("input", () => {{
  if (playing) stopPlay();
  scheduleRender(Number(slider.value) / 1000);
}});

playBtn.addEventListener("click", () => {{
  if (playing) {{
    stopPlay();
  }} else {{
    if (Number(slider.value) >= 995) slider.value = 0;
    playing = true;
    playBtn.textContent = "⏸ 暂停推演";
    lastTs = null;
    rafId = requestAnimationFrame(tick);
  }}
}});

speedBtn.addEventListener("click", () => {{
  speedMult = speedMult === 1 ? 2 : (speedMult === 2 ? 4 : 1);
  speedBtn.textContent = `倍速: ${{speedMult}}×`;
}});

cpaBtn.addEventListener("click", () => {{
  stopPlay();
  const cpaP = N > 1 ? DATA.cpaIdx / (N - 1) : 0;
  setProgress(cpaP, true);
}});

window.addEventListener("resize", () => {{
  rebuildChartBackground();
  renderProgressNow(Number(slider.value) / 1000);
}});

rebuildChartBackground();
const initP = N > 1 ? DATA.cpaIdx / (N - 1) : 0;
setProgress(initP, true);
</script>
</body>
</html>
"""
