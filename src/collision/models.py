"""任务 C（碰撞预警与异常徘徊检测）的数据结构与参数模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import pandas as pd

CollisionStrategy = Literal["naive", "bucket_bbox", "segment_coarse"]

STRATEGY_LABELS: dict[CollisionStrategy, str] = {
    "naive": "朴素时空自连接（Baseline）",
    "bucket_bbox": "时间桶 + 空间网格粗筛（V1）",
    "segment_coarse": "轨迹段 MBR 粗筛 + 点级精算（V2）",
}


@dataclass(frozen=True)
class CollisionConfig:
    """近距会遇（碰撞预警）查询配置。"""

    distance_m: float = 500.0
    time_window_sec: int = 30
    min_sog: float = 0.5
    max_pairs: int = 200
    strategy: CollisionStrategy = "bucket_bbox"
    start_time: datetime | None = None
    end_time: datetime | None = None
    naive_row_cap: int = 30_000


@dataclass(frozen=True)
class ExplainMetrics:
    """EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) 解析结果。"""

    execution_ms: float
    planning_ms: float
    shared_hit_blocks: int
    shared_read_blocks: int
    temp_read_blocks: int
    temp_written_blocks: int
    plan_summary: str
    raw_plan: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def total_buffer_blocks(self) -> int:
        return self.shared_hit_blocks + self.shared_read_blocks


@dataclass
class CollisionRunResult:
    """单次碰撞预警执行结果。"""

    strategy: CollisionStrategy
    pairs: pd.DataFrame
    elapsed_ms: float
    source: str
    explain: ExplainMetrics | None = None
    note: str = ""


@dataclass(frozen=True)
class LoiteringConfig:
    """异常低速徘徊 / 绕圈滞留识别配置。"""

    min_sog: float = 0.3
    max_sog: float = 5.0
    min_path_m: float = 300.0
    min_tortuosity: float = 2.0
    min_cumulative_turn_deg: float = 300.0
    min_points: int = 6
    min_duration_min: float = 5.0
    step_min_m: float = 20.0
    max_vessels: int = 100
    start_time: datetime | None = None
    end_time: datetime | None = None
