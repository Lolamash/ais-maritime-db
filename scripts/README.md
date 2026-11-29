# 数据处理与入库脚本目录（同学 A 优先维护）

建议存放：
- `ingest_ais.py`：NOAA AIS CSV 清洗与批量 `COPY` 入库脚本（已实现）
- `build_segments.py`：生成固定窗口和自适应 `LineStringM` 轨迹段（已实现）
- `make_sample.py`：从 NOAA 日包抽取 1 万条真实活跃船舶样本（已实现）
