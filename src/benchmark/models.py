"""模块 D（数据库性能实验室）的数据模型与实验配置常量。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


INDEX_PROFILES: tuple[dict[str, str], ...] = (
    {
        "key": "noidx",
        "label": "无空间索引 (Seq Scan)",
        "table": "bench_pts_noidx",
        "index_name": "",
        "short_desc": "无空间索引基线，按时间写入序全表顺序扫描",
    },
    {
        "key": "btree",
        "label": "复合 B-tree (lon, lat)",
        "table": "bench_pts_btree",
        "index_name": "idx_bench_pts_btree",
        "short_desc": "一维字典序索引，对经纬度外接框区间做粗筛再精确判定",
    },
    {
        "key": "geohash",
        "label": "Z-Curve Geohash B-tree",
        "table": "bench_pts_geohash",
        "index_name": "idx_bench_pts_geohash",
        "short_desc": "空间填充曲线前缀区间分解 + COLLATE \"C\" B-tree 范围扫描",
    },
    {
        "key": "gist",
        "label": "GiST (R-Tree)",
        "table": "bench_pts_gist",
        "index_name": "idx_bench_pts_gist",
        "short_desc": "PostGIS 默认平衡 R 树空间索引（支持重叠包围盒）",
    },
    {
        "key": "spgist",
        "label": "SP-GiST (4D 空间划分树)",
        "table": "bench_pts_spgist",
        "index_name": "idx_bench_pts_spgist",
        "short_desc": "spgist_geometry_ops_2d：将 2D 包围盒映射到 4D 点的非重叠空间划分树",
    },
    {
        "key": "brin_raw",
        "label": "BRIN (未聚簇/时间序)",
        "table": "bench_pts_brin_raw",
        "index_name": "idx_bench_pts_brin_raw",
        "short_desc": "按时间序写入的块范围索引，验证缺乏空间局部性时的剪枝退化",
    },
    {
        "key": "brin_clustered",
        "label": "BRIN (Geohash 空间聚簇)",
        "table": "bench_pts_brin_clustered",
        "index_name": "idx_bench_pts_brin_clustered",
        "short_desc": "按 Geohash 物理重排后的块范围索引，以极小体积实现高剪枝率",
    },
)

INDEX_PROFILE_BY_KEY: dict[str, dict[str, str]] = {
    item["key"]: item for item in INDEX_PROFILES
}

STORAGE_VARIANTS: tuple[dict[str, str], ...] = (
    {
        "key": "points",
        "label": "原始散点表 (Point + GiST)",
        "table": "bench_pts_gist",
        "geom_kind": "point",
    },
    {
        "key": "fixed",
        "label": "固定 30 分钟轨迹段 (LineStringM + GiST)",
        "table": "bench_seg_fixed_gist",
        "geom_kind": "segment",
    },
    {
        "key": "adaptive",
        "label": "自适应轨迹段 (LineStringM + GiST)",
        "table": "bench_seg_adaptive_gist",
        "geom_kind": "segment",
    },
)

WRITE_PROFILES: tuple[dict[str, str], ...] = (
    {
        "key": "none",
        "label": "无空间索引（仅主键）",
        "desc": "写入吞吐上限基线，仅保留自增主键 B-tree，无空间/二级索引维护开销",
    },
    {
        "key": "brin_time",
        "label": "时间 BRIN (base_datetime)",
        "desc": "热分区推荐：几乎零写放大，适合按时间顺序追加的实时流",
    },
    {
        "key": "gist",
        "label": "GiST 空间索引 (geom)",
        "desc": "实时维护 R 树节点分裂与 WAL 记录，量化空间索引写放大",
    },
    {
        "key": "multi_index",
        "label": "多索引叠加 (GiST + SP-GiST + Geohash + B-tree)",
        "desc": "过度建索引对照：展示并发高频写入时的严重吞吐塌方",
    },
)

WRITE_PROFILE_BY_KEY: dict[str, dict[str, str]] = {
    item["key"]: item for item in WRITE_PROFILES
}


@dataclass(frozen=True)
class ExplainMetrics:
    """PostgreSQL EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) 结构化解析结果。"""

    execution_ms: float
    planning_ms: float
    shared_hit_blocks: int
    shared_read_blocks: int
    shared_dirtied_blocks: int = 0
    shared_written_blocks: int = 0
    temp_read_blocks: int = 0
    temp_written_blocks: int = 0
    actual_rows: int = 0
    rows_removed_by_filter: int = 0
    rows_removed_by_recheck: int = 0
    scan_nodes: tuple[str, ...] = field(default_factory=tuple)
    index_names: tuple[str, ...] = field(default_factory=tuple)
    plan_summary: str = "Unknown"
    raw_plan: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def total_buffer_blocks(self) -> int:
        return self.shared_hit_blocks + self.shared_read_blocks

    @property
    def total_temp_blocks(self) -> int:
        return self.temp_read_blocks + self.temp_written_blocks

    @property
    def primary_scan_type(self) -> str:
        if not self.scan_nodes:
            return "Unknown"
        return " + ".join(self.scan_nodes)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["scan_nodes"] = list(self.scan_nodes)
        data["index_names"] = list(self.index_names)
        data["total_buffer_blocks"] = self.total_buffer_blocks
        data["primary_scan_type"] = self.primary_scan_type
        return data


@dataclass(frozen=True)
class QueryScenario:
    """空间围栏查询测试场景。"""

    key: str
    name: str
    description: str
    wkt: str
    point_estimate: int = 0
    selectivity_pct: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StorageCompareRow:
    """存储模型对照（散点 vs 固定轨迹段 vs 自适应轨迹段）单行指标。"""

    variant: str
    label: str
    table_name: str
    row_count: int
    table_bytes: int
    index_bytes: int
    total_bytes: int
    coarse_candidates: int
    exact_hits: int
    distinct_vessels: int
    false_positive_rate: float
    avg_mbr_area_km2: float
    median_ms: float
    min_ms: float
    max_ms: float
    shared_hit_blocks: int
    shared_read_blocks: int
    total_buffer_blocks: int
    scan_summary: str
    plan_summary: str
    raw_plan: dict[str, Any] = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class IndexBenchRow:
    """7 档多维索引对决的单档基准指标。"""

    index_key: str
    label: str
    table_name: str
    exact_hits: int
    distinct_vessels: int
    coarse_candidates: int
    median_ms: float
    min_ms: float
    max_ms: float
    planning_ms: float
    shared_hit_blocks: int
    shared_read_blocks: int
    total_buffer_blocks: int
    rows_removed_by_filter: int
    rows_removed_by_recheck: int
    table_bytes: int
    index_bytes: int
    build_ms: float
    scan_summary: str
    used_indexes: str
    plan_summary: str
    note: str = ""
    raw_plan: dict[str, Any] = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WriteBenchConfig:
    """并发高频写入压测参数配置。"""

    total_rows: int = 150_000
    concurrency: int = 8
    batch_size: int = 2_000
    synchronous_commit: bool = False
    brin_pages_per_range: int = 64
    profiles: tuple[str, ...] = ("none", "brin_time", "gist", "multi_index")


@dataclass(frozen=True)
class WriteBenchRow:
    """单个索引配置下的并发写入压测结果。"""

    profile_key: str
    label: str
    total_rows: int
    concurrency: int
    batch_size: int
    synchronous_commit: bool
    elapsed_sec: float
    throughput_rps: float
    p50_batch_ms: float
    p95_batch_ms: float
    wal_bytes: int
    table_bytes: int
    index_bytes: int
    index_overhead_ratio: float
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
