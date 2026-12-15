# 模块 D：数据库性能实验室（同学 D 负责）

> 完整数据集说明、控制变量方法论与 100 万真实 NOAA AIS 数据实测报告请见 [docs/TaskD.md](../../docs/TaskD.md)。

## 模块组成

| 文件 | 职责 |
|---|---|
| `src/benchmark/models.py` | 7 档空间索引、3 类存储变体、4 类写入负载常量与数据结构 |
| `src/benchmark/explain.py` | PostgreSQL `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` 解析器与热身中位数计时 |
| `src/benchmark/geohash_cover.py` | 纯 Python Geohash 编解码 + 任意多边形自适应前缀区间覆盖（严格零漏检） |
| `src/benchmark/setup_tables.py` | 从 `ais_points` / `ais_segments_*` 派生隔离窄镜像表 `bench_*` 并记录索引构建耗时与体积 |
| `src/benchmark/index_bench.py` | 实验一（存储与分段假阳性对照）+ 实验二（偏斜海域 7 档多维索引对决 + 自动场景发现） |
| `src/benchmark/write_bench.py` | 实验三（独立临时表多线程流式 `COPY` 压测 + P50/P95 延迟 + WAL 写放大统计） |
| `src/benchmark/snapshot.py` | 实验结果 JSON 快照保存/加载（离线防翻车兜底） |
| `src/benchmark/fetch_noaa.py` | 4 MB 缓冲 HTTP Range 拉取百万级 NOAA AIS 真实数据 CLI（输出到 `data/raw/`） |
| `src/benchmark/run_report.py` | 命令行一键运行全套三大实验并固化离线快照 |
| `pages/4_benchmark.py` | 4 标签页性能实验室 UI（无缝沿用页面 2 手画围栏 `st.session_state["zone_wkt"]`） |
| `app.py` | 系统总览与 4 模块导航驾驶舱 |

## 常用命令

```bash
# 1. 拉取 105 万条真实 NOAA AIS 数据到 data/raw/（仅下载约 40 MB，不提交 Git）
python -m src.benchmark.fetch_noaa --rows 1050000 --output data/raw/ais_noaa_1m.csv

# 2. 派生全套隔离实验镜像表（不污染业务表，默认 BRIN pages_per_range=64）
python -m src.benchmark.setup_tables --pages-per-range 64

# 3. 命令行一键跑完全套三大实验，更新离线快照并同源同步 docs/TaskD.md 表格
python -m src.benchmark.run_report --save-snapshot --sync-doc

# 4. 清理全部 bench_* 镜像表
python -m src.benchmark.setup_tables --drop
```
