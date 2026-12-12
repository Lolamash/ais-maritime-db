from __future__ import annotations

from pathlib import Path

import pandas as pd

from src.overview.cleaning import clean_ais_dataframe
from src.overview.segmentation import SegmentationConfig, segment_vessels


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_real_sample_cleaning_and_both_segment_strategies():
    source = pd.read_csv(
        PROJECT_ROOT / "data" / "sample" / "ais_sample_10k.csv",
        low_memory=False,
    )
    cleaned, stats = clean_ais_dataframe(source)

    assert stats.input_rows == 10_000
    assert stats.speed_jump_rows == 1
    assert len(cleaned) == 9_999
    assert cleaned["mmsi"].nunique() == 302

    fixed = segment_vessels(
        cleaned, SegmentationConfig(strategy="fixed")
    )
    adaptive = segment_vessels(
        cleaned, SegmentationConfig(strategy="adaptive")
    )
    fixed_segments = [
        segment for result in fixed.values() for segment in result.segments
    ]
    adaptive_segments = [
        segment for result in adaptive.values() for segment in result.segments
    ]

    assert fixed_segments
    assert adaptive_segments
    assert all(len(segment.vertices) >= 2 for segment in fixed_segments)
    assert all(len(segment.vertices) >= 2 for segment in adaptive_segments)
    assert max(segment.bbox_area_km2 for segment in adaptive_segments) <= 25.0
    assert sum(
        len(segment.vertices) for segment in adaptive_segments
    ) < sum(len(segment.vertices) for segment in fixed_segments)
