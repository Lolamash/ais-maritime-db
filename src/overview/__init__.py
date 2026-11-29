"""Task A: NOAA data preparation and adaptive trajectory segmentation."""

from .segmentation import SegmentationConfig, SegmentResult, segment_trajectory

__all__ = ["SegmentationConfig", "SegmentResult", "segment_trajectory"]
