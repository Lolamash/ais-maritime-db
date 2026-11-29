"""模块 C：近距碰撞预警（CPA）、COLREGs 避碰研判与异常徘徊检测。"""

from src.collision.anomaly import (
    detect_loitering_local,
    detect_loitering_postgis,
    load_vessel_track_postgis,
)
from src.collision.colregs import (
    AvoidanceAdvice,
    compute_dcpa_tcpa,
    decode_vessel_type,
    evaluate_encounter_advice,
)
from src.collision.detector import (
    benchmark_collision_strategies,
    compute_pair_distance_series,
    detect_collisions_local,
    detect_collisions_postgis,
    load_pair_tracks_postgis,
)
from src.collision.models import (
    STRATEGY_LABELS,
    CollisionConfig,
    CollisionRunResult,
    CollisionStrategy,
    ExplainMetrics,
    LoiteringConfig,
)
from src.collision.replay_widget import build_smooth_replay_html

__all__ = [
    "STRATEGY_LABELS",
    "AvoidanceAdvice",
    "CollisionConfig",
    "CollisionRunResult",
    "CollisionStrategy",
    "ExplainMetrics",
    "LoiteringConfig",
    "benchmark_collision_strategies",
    "build_smooth_replay_html",
    "compute_dcpa_tcpa",
    "compute_pair_distance_series",
    "decode_vessel_type",
    "detect_collisions_local",
    "detect_collisions_postgis",
    "detect_loitering_local",
    "detect_loitering_postgis",
    "evaluate_encounter_advice",
    "load_pair_tracks_postgis",
    "load_vessel_track_postgis",
]
