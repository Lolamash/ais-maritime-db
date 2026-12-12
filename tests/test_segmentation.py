from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd

from src.overview.segmentation import (
    SegmentationConfig,
    bbox_area_km2,
    rdp_simplify,
    segment_trajectory,
)


def make_track(points: list[tuple[float, float]], minutes: list[int]) -> pd.DataFrame:
    start = datetime(2023, 1, 1, tzinfo=timezone.utc)
    return pd.DataFrame(
        {
            "mmsi": [123456789] * len(points),
            "base_datetime": [start + timedelta(minutes=value) for value in minutes],
            "lon": [point[0] for point in points],
            "lat": [point[1] for point in points],
            "sog": [10.0] * len(points),
        }
    )


def test_rdp_removes_collinear_vertices_but_keeps_m_values_aligned():
    points = [
        (-122.0, 37.0),
        (-122.0001, 37.0),
        (-122.0002, 37.0),
        (-122.0003, 37.0),
    ]
    frame = make_track(points, [0, 1, 2, 3])
    segment = segment_trajectory(
        frame,
        SegmentationConfig(simplification_tolerance_m=5),
    ).segments[0]

    assert rdp_simplify(points, tolerance_m=5) == [points[0], points[-1]]
    assert len(segment.vertices) == 2
    assert segment.vertex_times[0] == frame["base_datetime"].iloc[0].to_pydatetime()
    assert segment.vertex_times[-1] == frame["base_datetime"].iloc[-1].to_pydatetime()


def test_adaptive_splits_on_sharp_turn_and_shares_boundary_point():
    points = [
        (-122.0, 37.0),
        (-122.0, 37.001),
        (-122.0, 37.002),
        (-121.999, 37.002),
        (-121.998, 37.002),
    ]
    result = segment_trajectory(
        make_track(points, [0, 1, 2, 3, 4]),
        SegmentationConfig(
            max_span_km=100,
            max_bbox_area_km2=100,
            turn_threshold_deg=30,
            simplification_tolerance_m=0,
        ),
    )

    assert result.segment_count == 2
    assert result.segments[0].end_time == result.segments[1].start_time
    assert result.split_reasons["sharp_turn"] == 1


def test_stationary_gps_jitter_does_not_create_turns():
    points = [
        (-122.0, 37.0),
        (-121.9999999, 37.0),
        (-122.0, 37.0000001),
        (-121.9999999, 37.0),
    ]
    result = segment_trajectory(
        make_track(points, [0, 1, 2, 3]),
        SegmentationConfig(turn_threshold_deg=10, simplification_tolerance_m=0),
    )
    assert result.segment_count == 1


def test_time_gap_breaks_trajectory():
    frame = make_track(
        [(-122.0, 37.0), (-122.001, 37.0), (-122.002, 37.0), (-122.003, 37.0)],
        [0, 1, 45, 46],
    )
    result = segment_trajectory(
        frame,
        SegmentationConfig(
            gap_break_minutes=20,
            max_duration_minutes=60,
            max_span_km=100,
            max_bbox_area_km2=100,
        ),
    )
    assert result.segment_count == 2
    assert result.split_reasons["time_gap"] == 1


def test_fixed_strategy_uses_time_window():
    frame = make_track(
        [(-122.0, 37.0), (-122.001, 37.0), (-122.002, 37.0), (-122.003, 37.0)],
        [0, 20, 40, 41],
    )
    result = segment_trajectory(
        frame,
        SegmentationConfig(
            strategy="fixed", fixed_minutes=30, simplification_tolerance_m=0
        ),
    )
    assert result.segment_count == 2
    assert result.split_reasons["fixed_window"] == 1


def test_fixed_boundary_at_last_point_does_not_emit_degenerate_segment():
    frame = make_track([(-122.0, 37.0), (-122.001, 37.0)], [0, 31])
    result = segment_trajectory(
        frame,
        SegmentationConfig(
            strategy="fixed", fixed_minutes=30, simplification_tolerance_m=0
        ),
    )
    assert result.segment_count == 2
    assert all(len(segment.vertices) >= 2 for segment in result.segments)
    assert result.segments[0].end_time < result.segments[1].start_time


def test_adaptive_boundary_at_last_point_does_not_emit_degenerate_segment():
    frame = make_track([(-122.0, 37.0), (-122.001, 37.0)], [0, 31])
    result = segment_trajectory(
        frame,
        SegmentationConfig(gap_break_minutes=20, simplification_tolerance_m=0),
    )
    assert result.segment_count == 2
    assert all(len(segment.vertices) >= 2 for segment in result.segments)
    assert result.segments[0].end_time < result.segments[1].start_time


def test_time_gap_does_not_bridge_across_gap():
    frame = make_track(
        [(-122.0, 37.0), (-122.001, 37.0), (-120.0, 39.0), (-120.001, 39.0)],
        [0, 1, 60, 61],
    )
    result = segment_trajectory(
        frame,
        SegmentationConfig(
            gap_break_minutes=20,
            max_span_km=500,
            max_bbox_area_km2=500000,
            simplification_tolerance_m=0,
        ),
    )
    assert result.segment_count == 2
    assert result.split_reasons["time_gap"] == 1
    assert result.segments[0].end_time < result.segments[1].start_time
    assert result.segments[0].bbox_area_km2 == 0.0
    assert result.segments[1].bbox_area_km2 == 0.0


def test_span_overflow_does_not_inflate_previous_segment_mbr():
    # Two normal points, then a massive teleportation jump far away.
    frame = make_track(
        [(-122.0, 37.0), (-122.001, 37.0), (-110.0, 45.0), (-110.001, 45.0)],
        [0, 1, 2, 3],
    )
    result = segment_trajectory(
        frame,
        SegmentationConfig(
            max_span_km=20.0,
            max_bbox_area_km2=25.0,
            simplification_tolerance_m=0,
        ),
    )
    assert result.segment_count == 2
    assert result.split_reasons["span"] == 1
    assert max(seg.bbox_area_km2 for seg in result.segments) < 1.0


def test_sharp_turn_splits_at_corner_keeping_zero_mbr():
    points = [
        (-122.0, 37.0),
        (-122.0, 37.001),
        (-122.0, 37.002),
        (-121.999, 37.002),
        (-121.998, 37.002),
    ]
    result = segment_trajectory(
        make_track(points, [0, 1, 2, 3, 4]),
        SegmentationConfig(
            max_span_km=100,
            max_bbox_area_km2=100,
            turn_threshold_deg=30,
            simplification_tolerance_m=0,
        ),
    )
    assert result.segment_count == 2
    assert result.segments[0].bbox_area_km2 == 0.0
    assert result.segments[1].bbox_area_km2 == 0.0
    assert result.segments[0].vertices[-1] == (-122.0, 37.002)
    assert result.segments[1].vertices[0] == (-122.0, 37.002)


def test_low_speed_step_preserves_previous_heading_for_turn_detection():
    # Move north, pause with tiny <50m drift, then turn 90 deg east.
    points = [
        (-122.0, 37.0),
        (-122.0, 37.001),
        (-122.0, 37.00105),  # ~5.5 m (< 50 m threshold)
        (-121.999, 37.00105),
        (-121.998, 37.00105),
    ]
    result = segment_trajectory(
        make_track(points, [0, 1, 2, 3, 4]),
        SegmentationConfig(
            max_span_km=100,
            max_bbox_area_km2=100,
            turn_threshold_deg=45,
            turn_min_step_m=50,
            simplification_tolerance_m=0,
        ),
    )
    assert result.segment_count == 2
    assert result.split_reasons["sharp_turn"] == 1


def test_single_step_mbr_overflow_at_last_point_disconnects():
    # Minimal counterexample: P1->P2 is ~15.6 km (< 20 km span) and ~22.8 kn
    # (< 60 kn speed), but its 2-point MBR area is ~122.4 km^2 (> 25 km^2).
    frame = make_track(
        [(0.0, 0.0), (0.0, 0.001), (0.1, 0.1)],
        [0, 1, 21],
    )
    config = SegmentationConfig(
        max_span_km=20.0,
        max_bbox_area_km2=25.0,
        gap_break_minutes=20,
        simplification_tolerance_m=0,
    )
    result = segment_trajectory(frame, config)

    assert result.segment_count == 2
    assert result.split_reasons["bbox_area"] == 1
    assert all(seg.bbox_area_km2 <= config.max_bbox_area_km2 for seg in result.segments)
    assert all(len(seg.vertices) >= 2 for seg in result.segments)
    assert result.segments[0].end_time < result.segments[1].start_time


def test_bbox_area_is_zero_for_line():
    assert bbox_area_km2([(-122.0, 37.0), (-122.001, 37.0)]) == 0.0


def test_single_position_becomes_valid_two_vertex_linestring():
    result = segment_trajectory(make_track([(-122.0, 37.0)], [0]))
    segment = result.segments[0]
    assert segment.raw_point_count == 1
    assert len(segment.vertices) == 2
    assert len(segment.vertex_times) == 2
