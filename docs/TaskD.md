# 任务 D 实现与百万级真实数据实验说明

## 一、交付范围与目录归属

严格遵循仓库纵向切片分工，任务 D 仅维护自身专属模块、页面、实验脚本与文档，未修改同学 A / B / C 业务代码：

| 类别 | 文件路径 | 说明 |
|---|---|---|
| 核心模型与配置 | `src/benchmark/models.py` | 7 档空间索引、3 类存储变体、4 类写入负载常量与数据结构 |
| 执行计划解析 | `src/benchmark/explain.py` | PostgreSQL `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` 解析器与热身中位数计时 |
| Z-Curve 空间覆盖 | `src/benchmark/geohash_cover.py` | 纯 Python Geohash 编解码 + 任意多边形零漏检自适应前缀区间分解 |
| 隔离镜像表管理 | `src/benchmark/setup_tables.py` | 派生窄实验表 `bench_pts_*`（7 档）与 `bench_seg_*`（2 档），记录构建耗时与体积，内置 1.5s TCP 快速探活 |
| 存储与索引实验 | `src/benchmark/index_bench.py` | 自动热点场景发现 + 实验一（存储/假阳性）+ 实验二（7 档多维索引对决与 100% 召回一致性校验） |
| 并发写放大压测 | `src/benchmark/write_bench.py` | 独立临时表 `bench_write_target` 多线程流式 `COPY` 压测 + P50/P95 延迟 + `pg_wal_lsn_diff` WAL 写放大 |
| 快照与复现工具 | `src/benchmark/snapshot.py`、`src/benchmark/fetch_noaa.py`、`src/benchmark/run_report.py` | 离线快照读写、4 MB 分块 HTTP Range 拉取百万 NOAA 数据脚本、一键全套基准运行脚本 |
| Web 页面与导航 | `pages/4_benchmark.py`、`app.py` | 4 标签页数据库性能实验室（自动联动页面 2 手画围栏 `st.session_state["zone_wkt"]`）+ 系统总控首页 |
| 索引参考 DDL | `sql/indexes.sql` | 完整 7 档点表与轨迹段索引建表参考语句 |
| 离线兜底快照 | `data/sample/benchmark_snapshot.json` | 100 万真实 NOAA 船位全套实测快照（262 KB，供无库离线答辩与报告复核） |
| 单元测试 | `tests/test_benchmark.py` | 13 项单测（Geohash 零假阴性验证、7 档 SQL 构造、自相交多边形修复、EXPLAIN 解析、批量守恒、快照读写） |

---

## 二、真实数据集与实验环境说明

### 2.1 数据集来源与清洗统计

- **官方数据源**：美国 NOAA / BOEM MarineCadastre 公开 AIS 日包  
  `https://coast.noaa.gov/htdata/CMSP/AISDataHandler/2023/AIS_2023_01_01.zip`（原始 ZIP 304.3 MB，解压 CSV 836.2 MB）。
- **提取方式**：为避免整包下载耗时并满足 Git 禁止提交大文件的约定，使用 `src/benchmark/fetch_noaa.py` 以 **4 MB 缓冲 HTTP Range** 仅下载前 40.0 MB 压缩流即流式解压出前 **1,050,000 条**原始船位（CSV 约 107.9 MB，保存在本地非入库目录）。
- **清洗与入库统计**（由 `scripts/ingest_ais.py --limit 1000000` 与 `scripts/build_segments.py` 完成）：
  - 清洗剔除：`1,034` 条非法 MMSI、`42` 条重复 `(mmsi, base_datetime)`；
  - 最终入库：**`1,000,000` 条**有效船位，覆盖 **`12,657` 艘**活跃船舶；
  - 时间跨度：`2023-01-01 00:00:00 UTC` ～ `2023-01-01 19:45:29 UTC`（约 19 小时 45 分钟）；
  - 地理范围：经度 `-159.6820° ~ -61.5837°`，纬度 `10.3368° ~ 50.2360°`（涵盖美国西海岸、夏威夷、墨西哥湾、东海岸与加勒比海）；
  - 轨迹分段结果：固定 30 分钟切分 **`75,500` 段**（212,223 顶点，顶点压缩率 **78.8%**，含索引总表 `18 MB`）；自适应切分 **`61,695` 段**（183,241 顶点，顶点压缩率 **81.7%**，含索引总表 `15 MB`）；原始 `ais_points` 总表 `260 MB`。

### 2.2 实验环境

- **数据库引擎**：Docker 官方镜像 `postgis/postgis:16-3.5`（实测内核 `PostgreSQL 16.9` + `PostGIS 3.5.2` + `GEOS 3.9.0` + `PROJ 7.2.1`）；
- **宿主机**：Windows x64，32 GB RAM，WSL2 Docker Engine 29.8.0。

---

## 三、方法设计与控制变量规范

为避免常见数据库实验中的“伪对比”和环境干扰，本模块遵循 5 项严格控制变量原则：

1. **隔离窄镜像表（零 DDL 锁表 & 零冗余索引干扰）**：
   - 从 `ais_points` 按时间写入序派生 7 张同字段、同行数（1,000,000 行、精确 `104.5 MB` 堆表）的窄表 `bench_pts_*`，每张表**仅建目标 1 个索引**并执行 `ANALYZE`；从两张轨迹段表派生 `bench_seg_fixed_gist` / `bench_seg_adaptive_gist`。
   - 既避免页面 4 现场 `CREATE/DROP INDEX` 锁死 A/B/C 的共享业务表，又解决了 PostgreSQL 无法在同表同列同时存在 GiST 与 SP-GiST 时原生指定单个索引的问题。
2. **确保每档索引真正生效 + 100% 召回一致性校验**：
   - **复合 B-tree `(lon, lat)`**：将查询多边形外接框以标量绑定参数 `:xmin/:xmax/:ymin/:ymax` 写入 `lon BETWEEN ... AND lat BETWEEN ... AND ST_Intersects(...)`，避免直接写 `geom &&` 导致 B-tree 失效；
   - **Z-Curve Geohash B-tree**：索引显式声明 `COLLATE "C"`；应用层按网格上限自适应选择精度（1~7 位），剔除与多边形不相交的网格后利用 Base32 字符 ASCII 严格单调性合并为最少闭开区间 `[lo, hi)`，由 PostgreSQL 执行 `BitmapOr + Bitmap Index Scan`，后端自动校验 7 档索引的精确命中点数 100% 相等；
   - **BRIN 对照**：`brin_raw`（按时间写入序）与 `brin_clustered`（按 `geohash COLLATE "C"` 物理重排落盘）采用相同参数 `pages_per_range = 64`。
3. **热身中位数计时与诚实 I/O 口径**：
   - 每档查询均丢弃第 1 次热身，取后 5 次 `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` 的中位数耗时与对应执行计划；
   - 在 100 万行（约 105 MB/表）规模下，二次查询后数据常驻内存缓冲池，因此前端与报告明确区分 `Shared Hit Blocks`（缓冲命中页）与 `Shared Read Blocks`（磁盘读页），以 **8KB 数据页访问总量** 衡量逻辑 I/O 代价，不将热缓存命中误称为物理磁盘读。
4. **自动偏斜场景发现 + 页面 2 手画围栏联动**：
   - 根据库内 0.25° 网格密度自动生成「港口极高密区」「远洋稀疏区」「跨海大围栏（低选择度）」三类场景，并直接读取页面 2 写入的 `st.session_state["zone_wkt"]` 实现答辩无缝联动。
5. **流式 `COPY` 剥离 SQL 解析噪声 + WAL 写放大直测**：
   - 实验三使用独立临时表 `bench_write_target`（测完自动 `DROP`），抽样真实海岸线偏斜坐标，以 8 线程流式 `COPY`（每批 2,000 行）消除客户端单条 SQL 语法解析瓶颈；通过压测前后 `pg_wal_lsn_diff(pg_current_wal_lsn(), start_lsn)` 精确量化 WAL 写放大字节数，并提供 `synchronous_commit = on / off` 开关对照。

---

## 四、100 万真实数据实测结果汇总（可直接用于报告/PPT）

### 4.1 实验一：存储结构与分段 I/O 对照（第 5 章，西雅图湾港口热点，三者均命中同一批 `544` 艘违规船）

| 存储模型 | 记录数 | 堆表 + 索引总空间 | 中位耗时 | 访问页数 (8KB) | 粗筛候选 / 精算命中 | 粗筛假阳性率 |
|---|---:|---:|---:|---:|---:|---:|
| 原始散点 (`bench_pts_gist`) | 1,000,000 | 144.52 MB | 29.64 ms | 12,667 页 | 37,605 / 35,663 | 5.2% |
| 固定 30min 段 (`bench_seg_fixed_gist`) | 75,500 | 14.65 MB (-89.9%) | 2.99 ms | 523 页 (-95.9%) | 3,582 / 3,347 | 6.6% |
| 自适应段 (`bench_seg_adaptive_gist`) | 61,695 | **12.61 MB (-91.3%)** | **2.43 ms (12.2×)** | 900 页 (-92.9%) | 2,723 / 2,535 | 6.9% |

> **真实数据脏点剖析（实测重要发现）**：  
> 在 100 万真实 NOAA 数据上，固定段与自适应段的中位数 MBR 面积均为 `0.000 km²`、P95 分别为 `13.26 km²` 与 `25.99 km²`，但均值被极少数异常值拉高（固定段 `721.3 km²`、自适应段 `6,961.7 km²`，单段最大达 `12,502,884 km²`）。查库核实系真实海事 AIS 中的**共用 MMSI / GPS 瞬移跳变脏点**所致——瞬移点被留在前一段终点形成跨洲巨型包围盒（自适应表出现 240 条 >1,000 km² 巨段 vs 固定表 53 条），导致 `&&` 粗筛阶段误拉这些巨段，从而使自适应段访问页（900 页）略高于固定段（523 页）。后续若在清洗阶段加入物理最大航速/跳跃过滤，自适应段 I/O 降幅将进一步扩大。

### 4.2 实验二：偏斜海域 7 档多维索引全景对决（第 9/10 章，三场景召回均 100% 一致）

| 索引档位 | 索引体积 | 构建耗时 | 港口高密 (35,663 点) 耗时 / 页数 | 远洋稀疏 (109 点) 耗时 / 页数 | 跨海大围栏 (416,880 点) 耗时 / 页数 |
|---|---:|---:|---|---|---|
| 无空间索引 (`Seq Scan`) | 0 B | — | 149.8 ms / 13,490 页 | 155.0 ms / 13,490 页 | **245.4 ms / 13,490 页** |
| 复合 B-tree `(lon, lat)` | 30.1 MB | 521 ms | 32.7 ms / 12,755 页 | 0.561 ms (276×) / 243 页 | 249.3 ms / 15,457 页 |
| Z-Curve Geohash B-tree | **12.7 MB** | 405 ms | 38.5 ms / 12,768 页 | 0.323 ms (480×) / 274 页 | 327.6 ms / 14,309 页 |
| GiST (R-Tree) | 40.0 MB | 1,344 ms | 28.9 ms / 12,667 页 | **0.189 ms (820×) / 177 页** | 261.4 ms / 15,512 页 |
| SP-GiST (4D 空间划分树) | 46.3 MB | 2,714 ms | 32.3 ms / 13,514 页 | **0.180 ms (861×) / 201 页** | 272.7 ms / **25,260 页** |
| BRIN 未聚簇 (时间序) | **48 KB** | 158 ms | 151.3 ms / 13,490 页 (`Seq Scan`) | 133.6 ms / 13,376 页 (`Seq Scan`) | 251.4 ms / 13,490 页 (`Seq Scan`) |
| BRIN Geohash 空间聚簇 | **48 KB** | 156 ms | **26.6 ms / 722 页（全场最优）** | 23.17 ms / 258 页 | **237.6 ms / 6,674 页** |

**核心实证发现**：
1. **港口高密区**：仅 48 KB 的空间聚簇 BRIN 访问页数（`722 页`）仅为 40 MB GiST（`12,667 页`）的 **5.7%**，因为未聚簇表同一港口的 3.5 万个船位散布在 94% 的时间序磁盘页中；
2. **远洋稀疏区（高选择度）**：`SP-GiST (0.180 ms, 861×)` 与 `GiST (0.189 ms, 820×)` 遥遥领先，比空间聚簇 BRIN 快 120 倍（BRIN 块内需逐行过滤），也比一维复合 B-tree 快 3 倍；
3. **低选择度大围栏（41.7%）**：所有非聚簇二级索引耗时均劣于全表 `Seq Scan`，`SP-GiST` 页访问量达到全表的近 2 倍，直接印证第 10 章代价优化模型。

### 4.3 实验三：多线程并发写放大压测（第 6/8 章，150,000 行流式 `COPY` / 8 线程 / 每批 2,000 行 / `sync=off`）

| 索引配置 | 吞吐量 (rows/s) | 吞吐留存率 | P50 / P95 批次延迟 | WAL 写放大 | 索引体积（占堆表比） |
|---|---:|---:|---:|---:|---:|
| 无空间索引（仅主键） | **252,993** | 100% | 42.4 / 64.8 ms | 23.72 MB (1.00×) | 3.48 MB (20.7%) |
| 时间 BRIN (`base_datetime`) | **257,531** | ~100% | 43.5 / 67.8 ms | 23.81 MB (**1.004×**) | 3.62 MB (21.6%) |
| GiST 空间索引 (`geom`) | 223,722 | 88% | 56.0 / 70.4 ms | 40.75 MB (**1.72×**) | 9.91 MB (58.9%) |
| 4 索引叠加 | **154,756** | **61% (-39%)** | 78.7 / **137.4 ms (2.1×)** | **83.53 MB (3.52×)** | **25.35 MB (150.3%)** |

### 4.4 综合冷热分离架构结论

- **实时热数据层**：按 `base_datetime` 时间范围分区 + **时间 BRIN 索引**（~100% 写吞吐留存，仅 1.004× WAL，抗住数百艘船并发流式写入）；
- **历史冷数据层**：离线聚合成**自适应 `LineStringM` 轨迹段 + GiST 索引**（存储降 91%，点查/小围栏毫秒级）；若需超大规模只读历史点归档且受内存限制，可按 `Geohash` 物理聚簇后使用 **空间 BRIN**（48 KB 级体积、港口区域扫页少 17.5×）。

---

## 五、一键复现命令与验收结果

```bash
# 1. 启动 PostGIS 16/3.5
docker compose up -d

# 2. 流式拉取 105 万条真实 NOAA AIS 数据（仅下载约 40 MB，不入库 Git）
python -m src.benchmark.fetch_noaa --rows 1050000 --output data/raw/ais_noaa_1m.csv

# 3. 清洗入库 100 万条有效船位并生成两套轨迹段
python scripts/ingest_ais.py data/raw/ais_noaa_1m.csv --limit 1000000
python scripts/build_segments.py

# 4. 派生 9 张隔离实验镜像表（brin pages_per_range=64）
python -m src.benchmark.setup_tables --pages-per-range 64

# 5. 一键运行全部三大实验并更新离线快照
python -m src.benchmark.run_report --save-snapshot

# 6. 单元测试与启动 Web 控制台
python -m pytest -q
streamlit run app.py
```

**当前验收状态**：
- [x] 全仓库 `pytest` **28 passed**（含模块 D 13 项单测与 A/C 原有 15 项单测）；
- [x] 100 万行真实 NOAA 数据活库端到端验证通过，`app.py` 与 `pages/4_benchmark.py` 均为 0 报错、0 警告；
- [x] 内置浏览器 2 轮视觉巡检通过（全部图表零重叠、零裁切）；
- [x] 100 万真实数据离线快照已固化至 `data/sample/benchmark_snapshot.json`，断网/无库环境可一键演示。
