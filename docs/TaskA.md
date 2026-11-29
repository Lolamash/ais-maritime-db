# 任务 A 实现说明

## 交付范围

| 内容 | 文件 |
|---|---|
| PostGIS 16/3.5 环境 | `docker-compose.yml` |
| 共享表结构 | `sql/init.sql` |
| NOAA 清洗和 COPY 导入 | `src/overview/cleaning.py`、`src/overview/ingest.py`、`scripts/ingest_ais.py` |
| 固定/自适应轨迹分段 | `src/overview/segmentation.py`、`src/overview/build_segments.py` |
| 页面 1 | `pages/1_overview.py` |
| 1 万条真实样片 | `data/sample/ais_sample_10k.csv` |
| 样片重建工具 | `scripts/make_sample.py` |

## 自适应分段设计

同一 MMSI 的船位先按时间排序，然后逐点累计以下断点信号：

1. 相邻船位时间间隔超过阈值；
2. 段内时长或空间跨度超限；
3. 外接框面积增长超过阈值；
4. 实际位移超过 50 m 时出现大于 45° 的瞬时航向变化；
5. 大于 5° 的累计转角超过 90°；
6. 段内原始点数超过预算。

小于 50 m 的位移不参与航向判断，避免锚泊船舶的 GPS 微抖造成大量假转向。
断点船位同时作为上一段终点与下一段起点，因此轨迹不断裂。

每个原始轨迹段使用 20 m 容差的 RDP 方式去掉近共线点。几何字段为
`GEOMETRY(LineStringM, 4326)`，前三列为 `lon lat unix_seconds`，可供页面
按插值位置回放，也可供后续时间切片查询使用。

固定 30 分钟方案采用相同的 RDP 简化，仅改变切分规则，因此两种方案的存储
差异可以公平比较。

## 真实样本

`data/sample/ais_sample_10k.csv` 来自 NOAA MarineCadastre 2023-01-01 日包。
脚本扫描前 200,000 条原始记录，选择 300 艘最活跃船，最终截取 10,000 条。
实际样片包含 302 艘船，每艘 30–35 个船位，覆盖 00:00–00:38 UTC，足以
展示单船回放和轨迹压缩，同时保持文件约 1.1 MB。

## 验收结果

- 7 个清洗/分段单元测试通过；
- 样片 10,000 行全部通过坐标、时间、MMSI 校验；
- Streamlit 页面在无数据库时可自动使用样片；
- 本地样片结果：固定窗口 604 段 / 2,385 个几何顶点；自适应 470 段 /
  2,077 个几何顶点。

## 与 B/C/D 的接口

- B 读取 `ais_points` 和两张 `ais_segments_*`；空间索引对比由 B/D 管理。
- C 使用 `ais_points` 做时间桶与空间粗筛，使用 `LineStringM` 还原危险船对轨迹。
- D 把两张轨迹段表或临时实验表作为 GiST/SP-GiST/Z-Curve/BRIN 的实验对象。
- 初始脚本只建立 `(mmsi, base_datetime)` 和时间基础索引，不预建空间索引，
  防止污染“无索引 vs 空间索引”的对照实验。
