"""纯 Python Geohash（Z-Curve 空间填充曲线）编解码与零漏检围栏前缀分解。

用于在 PostgreSQL B-tree (geohash COLLATE "C") 索引上执行任意多边形电子围栏查询：
1. 根据多边形外接框尺寸自适应选择最优 Geohash 精度（1~7 位），控制网格数在合理上限内；
2. 若安装了 Shapely，则进一步剔除与多边形不相交的网格（仍严格保持 0% 假阴性）；
3. 利用 Base32 字符在 ASCII 中严格递增的特性，将连续前缀合并为极简字典序区间
   ``[start_prefix, end_prefix + "{")``，直接交给 PostgreSQL B-tree 做 BitmapOr 范围扫描。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

BASE32_ALPHABET = "0123456789bcdefghjkmnpqrstuvwxyz"
BASE32_INDEX = {char: idx for idx, char in enumerate(BASE32_ALPHABET)}
# ASCII 中 '{' (123) 紧跟在 'z' (122) 之后；在 COLLATE "C" 下，
# [p, p + "{") 精确覆盖所有以 p 为前缀的合法 Geohash 字符串，无需处理进位。
UPPER_SENTINEL = "{"


@dataclass(frozen=True)
class GeohashCoverResult:
    """围栏多边形的 Geohash 前缀覆盖分解结果。"""

    precision: int
    cell_count: int
    prefixes: tuple[str, ...]
    ranges: tuple[tuple[str, str], ...]
    bbox: tuple[float, float, float, float]


def encode_geohash(lon: float, lat: float, precision: int = 8) -> str:
    """标准 Gustavo Niemeyer Geohash 编码（与 PostGIS ST_GeoHash 完全一致）。"""
    if precision < 1:
        raise ValueError("precision must be >= 1")
    lon = max(-180.0, min(180.0, float(lon)))
    lat = max(-90.0, min(90.0, float(lat)))

    lon_min, lon_max = -180.0, 180.0
    lat_min, lat_max = -90.0, 90.0
    is_lon = True
    bit = 0
    ch = 0
    chars: list[str] = []

    while len(chars) < precision:
        if is_lon:
            mid = (lon_min + lon_max) / 2.0
            if lon >= mid:
                ch = (ch << 1) | 1
                lon_min = mid
            else:
                ch = ch << 1
                lon_max = mid
        else:
            mid = (lat_min + lat_max) / 2.0
            if lat >= mid:
                ch = (ch << 1) | 1
                lat_min = mid
            else:
                ch = ch << 1
                lat_max = mid
        is_lon = not is_lon
        bit += 1
        if bit == 5:
            chars.append(BASE32_ALPHABET[ch])
            bit = 0
            ch = 0

    return "".join(chars)


def decode_geohash_bbox(geohash: str) -> tuple[float, float, float, float]:
    """将 Geohash 解码为 (min_lon, min_lat, max_lon, max_lat)。"""
    lon_min, lon_max = -180.0, 180.0
    lat_min, lat_max = -90.0, 90.0
    is_lon = True

    for char in geohash.strip().lower():
        if char not in BASE32_INDEX:
            raise ValueError(f"Invalid geohash character: {char!r}")
        val = BASE32_INDEX[char]
        for shift in (4, 3, 2, 1, 0):
            bit = (val >> shift) & 1
            if is_lon:
                mid = (lon_min + lon_max) / 2.0
                if bit:
                    lon_min = mid
                else:
                    lon_max = mid
            else:
                mid = (lat_min + lat_max) / 2.0
                if bit:
                    lat_min = mid
                else:
                    lat_max = mid
            is_lon = not is_lon

    return (lon_min, lat_min, lon_max, lat_max)


def _geohash_to_int(prefix: str) -> int:
    value = 0
    for char in prefix:
        value = (value << 5) | BASE32_INDEX[char]
    return value


def _grid_dims(precision: int) -> tuple[int, int, float, float]:
    total_bits = 5 * precision
    lon_bits = (total_bits + 1) // 2
    lat_bits = total_bits // 2
    nx = 1 << lon_bits
    ny = 1 << lat_bits
    return nx, ny, 360.0 / nx, 180.0 / ny


def _parse_wkt_bbox(wkt_str: str) -> tuple[float, float, float, float]:
    """提取 WKT 几何外接框 (min_lon, min_lat, max_lon, max_lat)。"""
    try:
        from shapely import wkt as shapely_wkt

        geom = shapely_wkt.loads(wkt_str)
        if not geom.is_valid:
            geom = geom.buffer(0)
        min_x, min_y, max_x, max_y = geom.bounds
        return (float(min_x), float(min_y), float(max_x), float(max_y))
    except Exception:
        pairs = re.findall(r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)", wkt_str)
        if not pairs:
            raise ValueError(f"Unable to parse coordinates from WKT: {wkt_str!r}")
        lons = [float(x) for x, _ in pairs]
        lats = [float(y) for _, y in pairs]
        return (min(lons), min(lats), max(lons), max(lats))


def _load_shapely_polygon(wkt_str: str):
    try:
        from shapely import wkt as shapely_wkt

        geom = shapely_wkt.loads(wkt_str)
        if not geom.is_valid:
            geom = geom.buffer(0)
        return geom
    except Exception:
        return None


def merge_prefixes_to_ranges(prefixes: list[str] | tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    """将相同精度的 Geohash 前缀集合合并为最少的闭开区间 [lo, hi)。"""
    if not prefixes:
        return ()
    ordered = sorted(set(prefixes))
    ranges: list[tuple[str, str]] = []
    start = ordered[0]
    prev = ordered[0]
    prev_int = _geohash_to_int(prev)

    for current in ordered[1:]:
        cur_int = _geohash_to_int(current)
        if cur_int == prev_int + 1:
            prev = current
            prev_int = cur_int
        else:
            ranges.append((start, prev + UPPER_SENTINEL))
            start = current
            prev = current
            prev_int = cur_int

    ranges.append((start, prev + UPPER_SENTINEL))
    return tuple(ranges)


def polygon_wkt_to_geohash_ranges(
    wkt_str: str,
    *,
    max_cells: int = 64,
    max_precision: int = 7,
    min_precision: int = 1,
) -> GeohashCoverResult:
    """将任意多边形 WKT 分解为严格零漏检的 Geohash 前缀区间集合。"""
    min_lon, min_lat, max_lon, max_lat = _parse_wkt_bbox(wkt_str)
    # 边界外扩极小 epsilon，防止落在网格线上的点因浮点舍入被漏掉
    eps = 1e-7
    q_min_lon = max(-180.0, min_lon - eps)
    q_max_lon = min(180.0, max_lon + eps)
    q_min_lat = max(-90.0, min_lat - eps)
    q_max_lat = min(90.0, max_lat + eps)

    chosen_precision = min_precision
    chosen_ix_range = (0, 0)
    chosen_iy_range = (0, 0)

    for prec in range(min_precision, max_precision + 1):
        nx, ny, d_lon, d_lat = _grid_dims(prec)
        ix0 = max(0, min(nx - 1, math.floor((q_min_lon + 180.0) / d_lon)))
        ix1 = max(0, min(nx - 1, math.floor((q_max_lon + 180.0) / d_lon)))
        iy0 = max(0, min(ny - 1, math.floor((q_min_lat + 90.0) / d_lat)))
        iy1 = max(0, min(ny - 1, math.floor((q_max_lat + 90.0) / d_lat)))
        count = (ix1 - ix0 + 1) * (iy1 - iy0 + 1)
        if count <= max_cells:
            chosen_precision = prec
            chosen_ix_range = (ix0, ix1)
            chosen_iy_range = (iy0, iy1)
        else:
            break

    nx, ny, d_lon, d_lat = _grid_dims(chosen_precision)
    ix0, ix1 = chosen_ix_range
    iy0, iy1 = chosen_iy_range

    poly = _load_shapely_polygon(wkt_str)
    shapely_box = None
    if poly is not None:
        from shapely.geometry import box as shapely_box_fn

        shapely_box = shapely_box_fn

    prefixes: list[str] = []
    for ix in range(ix0, ix1 + 1):
        c_min_lon = -180.0 + ix * d_lon
        c_max_lon = c_min_lon + d_lon
        center_lon = (c_min_lon + c_max_lon) / 2.0
        for iy in range(iy0, iy1 + 1):
            c_min_lat = -90.0 + iy * d_lat
            c_max_lat = c_min_lat + d_lat
            if poly is not None and shapely_box is not None:
                cell_rect = shapely_box(
                    c_min_lon - eps,
                    c_min_lat - eps,
                    c_max_lon + eps,
                    c_max_lat + eps,
                )
                if not poly.intersects(cell_rect):
                    continue
            center_lat = (c_min_lat + c_max_lat) / 2.0
            prefixes.append(encode_geohash(center_lon, center_lat, chosen_precision))

    # 极端退化多边形保护：若 Shapely 剔除后为空，回退到外接框全格
    if not prefixes:
        for ix in range(ix0, ix1 + 1):
            center_lon = -180.0 + (ix + 0.5) * d_lon
            for iy in range(iy0, iy1 + 1):
                center_lat = -90.0 + (iy + 0.5) * d_lat
                prefixes.append(encode_geohash(center_lon, center_lat, chosen_precision))

    unique_prefixes = tuple(sorted(set(prefixes)))
    ranges = merge_prefixes_to_ranges(list(unique_prefixes))
    return GeohashCoverResult(
        precision=chosen_precision,
        cell_count=len(unique_prefixes),
        prefixes=unique_prefixes,
        ranges=ranges,
        bbox=(min_lon, min_lat, max_lon, max_lat),
    )
