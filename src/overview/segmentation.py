"""Adaptive trajectory segmentation and fixed-window comparison baseline."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Sequence

Point = tuple[float, float]


@dataclass(frozen=True)
class SegmentationConfig:
    """Thresholds used to split one vessel trajectory into compact segments."""

    strategy: Literal["adaptive", "fixed"] = "adaptive"
    fixed_minutes: int = 30
    max_points: int = 240
    max_duration_minutes: int = 45
    max_span_km: float = 20.0
    max_bbox_area_km2: float = 25.0
    turn_threshold_deg: float = 45.0
    turn_min_step_m: float = 50.0
    cumulative_turn_min_deg: float = 5.0
    cumulative_turn_threshold_deg: float = 90.0
    gap_break_minutes: int = 20
    simplification_tolerance_m: float = 20.0
    minimum_vertices: int = 2


@dataclass(frozen=True)
class TrajectorySegment:
    mmsi: int
    sequence: int
    start_time: datetime
    end_time: datetime
    raw_point_count: int
    avg_sog: float | None
    vertices: tuple[Point, ...]
    vertex_times: tuple[datetime, ...]
    length_km: float
    bbox_area_km2: float


@dataclass(frozen=True)
class SegmentResult:
    segments: tuple[TrajectorySegment, ...] = field(default_factory=tuple)
    source_points: int = 0
    stored_vertices: int = 0
    split_reasons: dict[str, int] = field(default_factory=dict)

    @property
    def segment_count(self) -> int:
        return len(self.segments)

    @property
    def point_compression_ratio(self) -> float:
        if self.source_points == 0:
            return 0.0
        return 1.0 - self.stored_vertices / self.source_points


def segment_trajectory(
    frame,
    config: SegmentationConfig | None = None,
    mmsi: int | str | None = None,
) -> SegmentResult:
    """Build fixed or adaptive compact segments from cleaned AIS rows."""
    config = config or SegmentationConfig()
    if frame is None or len(frame) == 0:
        return SegmentResult()

    data = frame.copy()
    if "base_datetime" not in data and "observed_at" in data:
        data = data.rename(columns={"observed_at": "base_datetime"})
    required = {"base_datetime", "lat", "lon"}
    missing = required.difference(data.columns)
    if missing:
        raise ValueError(f"Trajectory is missing columns: {', '.join(sorted(missing))}")
    data["base_datetime"] = data["base_datetime"].astype("datetime64[ns, UTC]")
    data = data.sort_values("base_datetime", kind="stable").reset_index(drop=True)

    vessel_id = mmsi
    if vessel_id is None:
        if "mmsi" not in data:
            raise ValueError("An mmsi value or column is required")
        vessel_id = data["mmsi"].iloc[0]
    vessel_id = int(vessel_id)

    coords = list(zip(data["lon"].astype(float), data["lat"].astype(float)))
    times = list(data["base_datetime"])
    speeds = (
        [None if math.isnan(float(value)) else float(value) for value in data["sog"]]
        if "sog" in data
        else [None] * len(data)
    )

    if len(data) == 1:
        single_vertex_times = (times[0].to_pydatetime(), times[0].to_pydatetime())
        segment = TrajectorySegment(
            mmsi=vessel_id,
            sequence=0,
            start_time=times[0].to_pydatetime(),
            end_time=times[0].to_pydatetime(),
            raw_point_count=1,
            avg_sog=speeds[0],
            vertices=(coords[0], coords[0]),
            vertex_times=single_vertex_times,
            length_km=0.0,
            bbox_area_km2=0.0,
        )
        return SegmentResult(
            segments=(segment,),
            source_points=1,
            stored_vertices=2,
        )

    if config.strategy == "fixed":
        raw_groups = _fixed_groups(times, config)
    else:
        raw_groups = _adaptive_groups(coords, times, config)

    segments: list[TrajectorySegment] = []
    stored_vertices = 0
    reasons: dict[str, int] = {}
    for sequence, (start, end, reason) in enumerate(raw_groups):
        group_coords = coords[start : end + 1]
        vertices: tuple[Point, ...]
        vertex_times: tuple[datetime, ...]
        if len(group_coords) == 1:
            vertices = (group_coords[0], group_coords[0])
            vertex_times = (
                times[start].to_pydatetime(),
                times[start].to_pydatetime(),
            )
        else:
            kept_indices = rdp_simplify_indices(
                group_coords, config.simplification_tolerance_m
            )
            if len(kept_indices) < config.minimum_vertices:
                kept_indices = [0, len(group_coords) - 1]
            vertices = tuple(group_coords[index] for index in kept_indices)
            vertex_times = tuple(
                times[start + index].to_pydatetime() for index in kept_indices
            )
        valid_speeds = [value for value in speeds[start : end + 1] if value is not None]
        segments.append(
            TrajectorySegment(
                mmsi=vessel_id,
                sequence=sequence,
                start_time=times[start].to_pydatetime(),
                end_time=times[end].to_pydatetime(),
                raw_point_count=end - start + 1,
                avg_sog=(sum(valid_speeds) / len(valid_speeds)) if valid_speeds else None,
                vertices=vertices,
                vertex_times=vertex_times,
                length_km=sum(
                    haversine_km(a, b) for a, b in zip(group_coords, group_coords[1:])
                ),
                bbox_area_km2=bbox_area_km2(group_coords),
            )
        )
        stored_vertices += len(vertices)
        if reason != "end":
            reasons[reason] = reasons.get(reason, 0) + 1

    return SegmentResult(
        segments=tuple(segments),
        source_points=len(data),
        stored_vertices=stored_vertices,
        split_reasons=reasons,
    )


def segment_vessels(
    frame, config: SegmentationConfig | None = None
) -> dict[int, SegmentResult]:
    config = config or SegmentationConfig()
    return {
        int(mmsi): segment_trajectory(vessel_frame, config, int(mmsi))
        for mmsi, vessel_frame in frame.groupby("mmsi", sort=True)
    }


def _fixed_groups(
    times: Sequence[datetime], config: SegmentationConfig
) -> list[tuple[int, int, str]]:
    groups: list[tuple[int, int, str]] = []
    start = 0
    window = timedelta(minutes=config.fixed_minutes)
    for index in range(1, len(times)):
        if times[index] - times[start] > window:
            step_gap = times[index] - times[index - 1]
            if step_gap > window or index - 1 == start:
                groups.append((start, index - 1, "fixed_window"))
                start = index
            else:
                groups.append((start, index - 1, "fixed_window"))
                start = index - 1
    if start < len(times) - 1:
        groups.append((start, len(times) - 1, "end"))
    elif start == len(times) - 1 and (not groups or groups[-1][1] < start):
        groups.append((start, start, "end"))
    return groups


def _adaptive_groups(
    coords: Sequence[Point],
    times: Sequence[datetime],
    config: SegmentationConfig,
) -> list[tuple[int, int, str]]:
    groups: list[tuple[int, int, str]] = []
    start = 0
    previous_heading: float | None = None
    cumulative_turn = 0.0
    for index in range(1, len(coords)):
        elapsed = times[index] - times[start]
        gap = times[index] - times[index - 1]
        step_km = haversine_km(coords[index - 1], coords[index])
        step_m = step_km * 1_000
        if step_m >= config.turn_min_step_m:
            current_heading = bearing_deg(coords[index - 1], coords[index])
            turn = (
                angle_difference_deg(previous_heading, current_heading)
                if previous_heading is not None
                else 0.0
            )
            if turn >= config.cumulative_turn_min_deg:
                cumulative_turn += turn
        else:
            current_heading = None
            turn = 0.0

        # Discontinuous breaks (time gap or single-step span/MBR overflow) must not
        # pull the breaking point into the previous segment or share a boundary.
        disconnect_reason: str | None = None
        if gap.total_seconds() / 60 > config.gap_break_minutes:
            disconnect_reason = "time_gap"
        elif step_km > config.max_span_km:
            disconnect_reason = "span"
        elif bbox_area_km2((coords[index - 1], coords[index])) > config.max_bbox_area_km2:
            disconnect_reason = "bbox_area"

        if disconnect_reason:
            groups.append((start, index - 1, disconnect_reason))
            start = index
            previous_heading = None
            cumulative_turn = 0.0
            continue

        current = coords[start : index + 1]
        reason: str | None = None
        if index - start >= config.max_points:
            reason = "point_budget"
        elif elapsed > timedelta(minutes=config.max_duration_minutes):
            reason = "duration"
        elif max_span_km(current) > config.max_span_km:
            reason = "span"
        elif bbox_area_km2(current) > config.max_bbox_area_km2:
            reason = "bbox_area"
        elif index - start >= 2 and turn > config.turn_threshold_deg:
            reason = "sharp_turn"
        elif index - start >= 3 and cumulative_turn > config.cumulative_turn_threshold_deg:
            reason = "cumulative_turn"

        if reason:
            if index - 1 > start:
                groups.append((start, index - 1, reason))
                start = index - 1
                previous_heading = current_heading
                cumulative_turn = 0.0
            else:
                groups.append((start, start, reason))
                start = index
                previous_heading = None
                cumulative_turn = 0.0
        elif current_heading is not None:
            previous_heading = current_heading

    if start < len(coords) - 1:
        groups.append((start, len(coords) - 1, "end"))
    elif start == len(coords) - 1 and (not groups or groups[-1][1] < start):
        groups.append((start, start, "end"))
    return groups


def rdp_simplify(points: Sequence[Point], tolerance_m: float) -> list[Point]:
    return [points[index] for index in rdp_simplify_indices(points, tolerance_m)]


def rdp_simplify_indices(points: Sequence[Point], tolerance_m: float) -> list[int]:
    """Return retained point indexes using Ramer-Douglas-Peucker."""
    if len(points) <= 2 or tolerance_m <= 0:
        return list(range(len(points)))
    midpoint_lat = math.radians(sum(point[1] for point in points) / len(points))
    xy = [
        (
            math.radians(lon) * 6_371_008.8 * math.cos(midpoint_lat),
            math.radians(lat) * 6_371_008.8,
        )
        for lon, lat in points
    ]
    keep = {0, len(points) - 1}

    def visit(first: int, last: int) -> None:
        if last <= first + 1:
            return
        max_distance = -1.0
        max_index = first
        for index in range(first + 1, last):
            distance = point_line_distance(xy[index], xy[first], xy[last])
            if distance > max_distance:
                max_distance = distance
                max_index = index
        if max_distance > tolerance_m:
            keep.add(max_index)
            visit(first, max_index)
            visit(max_index, last)

    visit(0, len(points) - 1)
    return sorted(keep)


def point_line_distance(point: Point, start: Point, end: Point) -> float:
    px, py = point
    ax, ay = start
    bx, by = end
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    fraction = max(
        0.0,
        min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)),
    )
    return math.hypot(px - (ax + fraction * dx), py - (ay + fraction * dy))


def haversine_km(start: Point, end: Point) -> float:
    lon1, lat1 = map(math.radians, start)
    lon2, lat2 = map(math.radians, end)
    dlon, dlat = lon2 - lon1, lat2 - lat1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * 6_371.0088 * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def bbox_area_km2(points: Sequence[Point]) -> float:
    if not points:
        return 0.0
    longitudes = [point[0] for point in points]
    latitudes = [point[1] for point in points]
    mean_lat = math.radians(sum(latitudes) / len(latitudes))
    width = math.radians(max(longitudes) - min(longitudes)) * 6_371.0088 * math.cos(mean_lat)
    height = math.radians(max(latitudes) - min(latitudes)) * 6_371.0088
    return abs(width * height)


def max_span_km(points: Sequence[Point]) -> float:
    if not points:
        return 0.0
    longitudes = [point[0] for point in points]
    latitudes = [point[1] for point in points]
    return haversine_km(
        (min(longitudes), min(latitudes)), (max(longitudes), max(latitudes))
    )


def bearing_deg(start: Point, end: Point) -> float:
    lon1, lat1, lon2, lat2 = map(
        math.radians, (start[0], start[1], end[0], end[1])
    )
    dlon = lon2 - lon1
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def angle_difference_deg(first: float, second: float) -> float:
    return abs((second - first + 180.0) % 360.0 - 180.0)
