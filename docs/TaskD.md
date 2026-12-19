# 任务 D 实现与百万级真实数据实验说明

## 一、交付范围与目录归属

严格遵循仓库纵向切片分工，任务 D 仅维护自身专属模块、页面、实验脚本与文档，未修改同学 A / B / C 业务代码：

| 类别 | 文件路径 | 说明 |
|---|---|---|
| 核心模型与配置 | `src/benchmark/models.py` | 7 档空间索引、3 类存储变体、4 类写入负载常量与数据结构 |
| 执行计划解析 | `src/benchmark/explain.py` | PostgreSQL `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` 解析器与热身中位数计时 |
| Z-Curve 空间覆盖 | `src/benchmark/geohash_cover.py` | 纯 Python Geohash 编解码 + 任意多边形零漏检自适应前缀区间分解 |
| 隔离镜像表管理 | `src/benchmark/setup_tables.py` | 按表独立事务派生窄实验表 `bench_pts_*`（7 档）与 `bench_seg_*`（2 档），统一默认 `pages_per_range=64`，内置 1.5s TCP 快速探活与元数据采集 |
| 存储与索引实验 | `src/benchmark/index_bench.py` | 自动热点场景发现 + 实验一（存储/假阳性）+ 实验二（7 档多维索引对决与 100% 召回一致性校验） |
| 并发写放大压测 | `src/benchmark/write_bench.py` | 独立临时表 `bench_write_target` 预序列化 TSV 批量 `copy.write(bytes)` + `threading.Barrier` 同步起跑计时 + P50/P95 延迟 + `pg_wal_lsn_diff` WAL 写放大 |
| 快照与复现工具 | `src/benchmark/snapshot.py`、`src/benchmark/fetch_noaa.py`、`src/benchmark/run_report.py` | 离线快照读写与小样本防误覆盖保护、4 MB 分块 HTTP Range 拉取脚本、一键全套基准运行并 `--sync-doc` 同源更新本文档表格 |
| Web 页面与导航 | `pages/4_benchmark.py`、`app.py` | 4 标签页数据库性能实验室（自动联动页面 2 手画围栏 `st.session_state["zone_wkt"]`）+ 系统总控首页 |
| 索引参考 DDL | `sql/indexes.sql` | 完整 7 档点表与轨迹段索引建表参考语句 |
| 实测数据快照 | `data/sample/benchmark_snapshot.json` | 百万级真实 NOAA 船位全套实测快照（261 KB，与本文档第四节 100% 同源，供命令行留档与报告数据复核） |
| 单元测试 | `tests/test_benchmark.py` | 19 项单测（Geohash 零假阴性验证、7 档 SQL 构造、自相交修复、EXPLAIN 解析、批量 COPY 编码与 Barrier 计时、按表独立事务、快照防误覆盖与文档同源同步） |

---

## 二、真实数据集与实验环境说明

### 2.1 数据集来源与清洗统计

- **官方数据源**：美国 NOAA / BOEM MarineCadastre 公开 AIS 日包  
  `https://coast.noaa.gov/htdata/CMSP/AISDataHandler/2023/AIS_2023_01_01.zip`（原始 ZIP 304.3 MB，解压 CSV 836.2 MB）。
- **提取方式**：为避免整包下载耗时并满足 Git 禁止提交大文件的约定，使用 `src/benchmark/fetch_noaa.py` 以 **4 MB 缓冲 HTTP Range** 仅下载前 40.0 MB 压缩流即流式解压出前 **1,050,000 条**原始船位（CSV 约 107.9 MB，保存在本地非入库目录）。
- **清洗与入库统计**（由同学 A 终版 `scripts/ingest_ais.py --limit 1000000` 与 `scripts/build_segments.py` 完成）：
  - 清洗剔除：`1,034` 条非法 MMSI、`428` 条 GPS 物理瞬移跳变脏点、`23` 条块内重复及 `17` 条跨块去重 `(mmsi, base_datetime)`；
  - 最终入库：**`999,983` 条**有效船位，覆盖 **`13,301` 艘**活跃船舶；
  - 时间跨度：`2023-01-01 00:00:00 UTC` ～ `2023-01-01 19:45:29 UTC`（约 19 小时 45 分钟，东八区 `08:00:00` ～ 次日 `03:45:29`）；
  - 地理范围：经度 `-159.6820° ~ -61.5837°`，纬度 `10.3368° ~ 49.9966°`（涵盖美国西海岸、夏威夷、墨西哥湾、东海岸与加勒比海）；
  - 轨迹分段结果：固定 30 分钟切分 **`86,842` 段**（`234,278` 顶点，顶点压缩率 **76.6%**，含索引总表 `20 MB`）；自适应切分 **`71,415` 段**（`197,693` 顶点，顶点压缩率 **80.2%**，含索引总表 `17 MB`）；原始 `ais_points` 总表 `293 MB`。

### 2.2 实验环境

- **数据库引擎**：`PostgreSQL 16.9` + `PostGIS 3.5.2`（`3.5 USE_GEOS=1 USE_PROJ=1 USE_STATS=1`，`shared_buffers = 512MB`，`pages_per_range = 64`），与仓库 `docker-compose.yml`（`postgis/postgis:16-3.5`）版本一致；
- **宿主机**：Windows 11（16 GB RAM，8 核），本地零网络延迟直连 `localhost:5432`。

---

## 三、方法设计与控制变量规范

为避免常见数据库实验中的“伪对比”和环境干扰，本模块遵循 5 项严格控制变量原则：

1. **隔离窄镜像表（零 DDL 锁表 & 按表独立提交 & 零冗余索引干扰）**：
   - 从 `ais_points` 按时间写入序派生 7 张同字段、同行数的窄表 `bench_pts_*`，每张表**仅建目标 1 个索引**并执行 `ANALYZE`；从两张轨迹段表派生 `bench_seg_fixed_gist` / `bench_seg_adaptive_gist`。所有 9 张表均按表**独立事务提交**，避免百万行构建中途异常造成全量回滚。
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
5. **预序列化批量 `COPY` 摆脱 GIL 限流 + `Barrier` 精确计时 + WAL 写放大直测**：
   - 实验三使用独立临时表 `bench_write_target`（含 `id BIGSERIAL PRIMARY KEY`，测完自动 `DROP`），抽样真实海岸线偏斜坐标；在计时开始前预先将全部批次的 EWKT 与 TSV 文本编码为连续 `bytes` 块，所有工作线程先完成 `psycopg.connect` 与会话级 `SET synchronous_commit` 后通过 `threading.Barrier` 同时起跑计时，每批 2,000 行仅调用 1 次 `copy.write(batch_bytes)`，彻底消除 Python GIL 逐行 `write_row()` 限流与建连/格式化噪声；通过压测前后 `pg_wal_lsn_diff(pg_current_wal_lsn(), start_lsn)` 精确量化 WAL 写放大字节数。

---

## 四、100 万真实数据实测结果汇总（可直接用于报告/PPT）

> **同源验证说明**：下方 4.1～4.3 节全部实测表格与 `data/sample/benchmark_snapshot.json` 均由同一次 `python -m src.benchmark.run_report --save-snapshot --sync-doc` 原子生成，在合入同学 A 终版瞬移脏点清洗与修复 `write_bench.py` GIL 限流后实测完成，文档与快照每个数字 100% 吻合。

<!-- BENCHMARK_TABLES_START -->

### 4.1 实验一：存储结构与分段 I/O 对照（第 5 章，港口极高密区（自动热点），命中 `543` 艘违规船）

| 存储模型 | 记录数 | 堆表 + 索引总空间 | 中位耗时 | 访问页数 (8KB) | 粗筛候选 / 精算命中 | 粗筛假阳性率 | 平均段 MBR |
|---|---:|---:|---:|---:|---:|---:|---:|
| 原始散点表 (Point + GiST) (`bench_pts_gist`) | 999,983 | 144.29 MB | 97.42 ms | 12,527 页 | 35,893 / 34,064 | 5.1% | — |
| 固定 30 分钟轨迹段 (LineStringM + GiST) (`bench_seg_fixed_gist`) | 86,842 | 16.61 MB (-88.5%) | 14.37 ms (6.8×) | 549 页 (-95.6%) | 3,969 / 3,698 | 6.8% | 298.05 km² |
| 自适应轨迹段 (LineStringM + GiST) (`bench_seg_adaptive_gist`) | 71,415 | 13.93 MB (-90.3%) | 10.62 ms (9.2×) | 493 页 (-96.1%) | 2,908 / 2,691 | 7.5% | 2.19 km² |

### 4.2 实验二：偏斜海域 7 档多维索引全景对决（第 9/10 章，召回 100% 一致）

| 索引档位 | 索引体积 | 构建耗时 | 港口高密 (34,064 点) 耗时 / 页数 / 算子 | 远洋稀疏 (84 点) 耗时 / 页数 | 跨海大围栏 (420,111 点) 耗时 / 页数 |
|---|---:|---:|---|---|---|
| 无空间索引 (Seq Scan) | 0 B | — | 318.47 ms / 13,490 页 (`Seq Scan(bench_pts_noidx)`) | 293.06 ms / 13,490 页 | 751.08 ms / 13,490 页 |
| 复合 B-tree (lon, lat) | 30.11 MB | 1473 ms | 138.06 ms / 12,613 页 (`Bitmap Heap Scan(bench_pts_btree) + Bitmap Index Scan(idx_bench_pts_btree)`) | 1.00 ms / 144 页 | 912.87 ms / 15,457 页 |
| Z-Curve Geohash B-tree | 13.03 MB | 1219 ms | 183.94 ms / 12,654 页 (`Bitmap Heap Scan(bench_pts_geohash) + Bitmap Index Scan(idx_bench_pts_geohash)`) | 0.68 ms / 223 页 | 1096.02 ms / 14,308 页 |
| GiST (R-Tree) | 39.78 MB | 4096 ms | 98.20 ms / 12,527 页 (`Bitmap Heap Scan(bench_pts_gist) + Bitmap Index Scan(idx_bench_pts_gist)`) | 0.56 ms / 129 页 | 873.72 ms / 15,526 页 |
| SP-GiST (4D 空间划分树) | 46.09 MB | 9438 ms | 109.24 ms / 13,380 页 (`Bitmap Heap Scan(bench_pts_spgist) + Bitmap Index Scan(idx_bench_pts_spgist)`) | 0.59 ms / 134 页 | 741.79 ms / 25,303 页 |
| BRIN (未聚簇/时间序) | 48 KB | 1108 ms | 354.08 ms / 13,394 页 (`Bitmap Heap Scan(bench_pts_brin_raw) + Bitmap Index Scan(idx_bench_pts_brin_raw)`) | 330.28 ms / 13,378 页 | 717.26 ms / 13,490 页 |
| BRIN (Geohash 空间聚簇) | 48 KB | 872 ms | 179.75 ms / 658 页 (`Bitmap Heap Scan(bench_pts_brin_clustered) + Bitmap Index Scan(idx_bench_pts_brin_clustered)`) | 186.82 ms / 258 页 | 760.49 ms / 6,610 页 |

### 4.3 实验三：多线程并发写放大压测（第 6/8 章，150,000 行批量 `COPY` / 8 线程 / 每批 2,000 行 / `sync=off`）

| 索引配置 | 吞吐量 (rows/s) | 吞吐留存率 | P50 / P95 批次延迟 | WAL 写放大 | 索引体积（占堆表比） |
|---|---:|---:|---:|---:|---:|
| 无空间索引（仅主键） | 74,603.4 | 100.0% | 152.1 / 551.5 ms | 24.53 MB (1.00×) | 4.38 MB (26.1%) |
| 时间 BRIN (base_datetime) | 73,183.2 | 98.1% | 158.4 / 476.2 ms | 24.64 MB (1.00×) | 4.48 MB (26.6%) |
| GiST 空间索引 (geom) | 60,324.6 | 80.9% | 225.4 / 428.1 ms | 41.39 MB (1.69×) | 10.32 MB (61.3%) |
| 多索引叠加 (GiST + SP-GiST + Geohash + B-tree) | 33,126.2 | 44.4% | 427.5 / 674.9 ms | 84.09 MB (3.43×) | 25.80 MB (153.3%) |

<!-- BENCHMARK_TABLES_END -->

**核心实证发现**：
1. **自适应分段全面胜出（实验一）**：合入同学 A 终版 GPS 瞬移跳变清洗后，自适应轨迹段平均 MBR 面积从早期未清洗时的数千 km² 骤降至 **`2.19 km²`**（仅为固定 30 分钟段 `298.05 km²` 的 **0.73%**），访问页数仅 **`493 页`**（较散点 `12,527 页` 下降 **96.1%**，且全面优于固定段 `549 页`），总存储缩减 **90.3%**；
2. **港口高密区（实验二）**：仅 **48 KB** 的空间聚簇 BRIN 访问页数（`658 页`）仅为 39.78 MB GiST（`12,527 页`）的 **5.25%**（少 **19.0×**），而未聚簇 BRIN 扫页 `13,394 页`（退化至全表量级）；
3. **远洋稀疏区（高选择度）**：`GiST (0.56 ms, 523×)` 与 `SP-GiST (0.59 ms, 497×)` 遥遥领先，比空间聚簇 BRIN（`186.82 ms`）快超 300 倍，也快于一维复合 B-tree（`1.00 ms`）；
4. **低选择度大围栏（42.0%）**：复合 B-tree、Geohash、GiST 耗时均劣于全表 `Seq Scan`（`751.08 ms`），`SP-GiST` 页访问量飙升至 `25,303 页`（近全表 2 倍），直接印证第 10 章代价优化模型；
5. **并发写放大（实验三）**：彻底摆脱 Python GIL 限流后，写入吞吐呈清晰单调梯度——时间 BRIN 保留 **98.1%** 吞吐且 WAL 仅 **1.004×**，单 GiST 吞吐降至 **80.9%**（WAL **1.69×**），4 索引叠加吞吐塌方至 **44.4%（-55.6%）**、P50 批次延迟增至 **2.8×**、WAL 写放大达 **3.43×**。

### 4.4 冷热分离架构原型端到端实测（`src/benchmark/hot_cold.py`）

为验证「热层时间 BRIN + 冷层自适应轨迹段 GiST」架构的真实收益，模块 D 在独立隔离表 `bench_hc_*` 上实现了 PostgreSQL 原生声明式时间范围分区（`PARTITION BY RANGE (base_datetime)`）原型，并与两个极端（`0 min` 纯冷区、`∞` 纯热区）及传统单表进行了同口径对照（均命中同一批 `543` 艘船）：

#### （1）100 万全量库 4 方案同口径对照（50 次港口围栏查询 + 15 万实时写）

| 方案 | 活跃热行 / 冷段数 | 有效总存储 | 单次平均查询 | 50 次查询总耗时 | 50 次总访问页 (8KB) | 实时写入吞吐 | 写 15 万行 WAL |
|---|---:|---:|---:|---:|---:|---:|---:|
| **纯冷区 (`0 min`)**（全自适应段 + GiST） | `0` / `71,415` | `13.96 MB` | `11.59 ms` | `0.58 s` | `45,800 页` | `876 rps`（慢 `101×`） | `~89.0 MB` |
| **冷热分离 (`15 min`)**（偏查/省存甜点） | `51,062` / `68,823` | **`19.27 MB` (-81.6%)** | **`35.61 ms` (快 `12.3×`)** | **`1.78 s`** | **`61,300 页` (-90.8%)** | **`88,821 rps`** | **`14.1 MB` (-84.2%)** |
| **冷热分离 (`30 min`)**（低 CPU/均衡） | `124,219` / `60,165` | **`25.98 MB` (-75.1%)** | **`73.17 ms` (快 `6.0×`)** | **`3.66 s`** | **`112,300 页` (-83.2%)** | **`88,821 rps`** | **`14.1 MB` (-84.2%)** |
| **纯热区 (`∞`)**（全散点 + 时间 BRIN） | `999,983` / `0` | `104.55 MB` | `438.69 ms` | `21.94 s` | `668,800 页` | `~88,821 rps` | `~14.1 MB` |

#### （2）1 小时真实流全链路计时（4,000 艘船 / `96,284` 行，含真实自适应归档 CPU）

- **`5 min` 窗口（11 轮归档）**：总耗时 `277.66 s`（其中归档 `272.05 s`，占 98%），切出 `37,055` 段、顶点压缩率跌至 **`14.65%`**（明确淘汰）；
- **`15 min` 窗口（3 轮归档）**：总耗时 `93.54 s`（归档 `87.78 s`），最终存储 **`5.87 MB`（全场最小）**，压缩率 **`63.02%`**；
- **`30 min` 窗口（1 轮归档）**：总耗时 **`33.53 s`**（归档 `28.98 s`，快于纯冷区 `48.11 s`），WAL **`9.07 MB`（全场最低）**，压缩率 **`76.31%`**。
- **运维清理**：过期 15 万行热分区走 `DETACH + DROP PARTITION` 仅 **`23.9 ms` / WAL `7.7 KB`**（传统单表 `DELETE` 为 `245.6 ms` / WAL `8.03 MB`）。

> **热分区查询零写开销优化**：通过 `EXPLAIN (ANALYZE, BUFFERS)` 排查，在热分区分支引入原生浮点 `lon/lat BETWEEN` 标量粗筛并关闭小分区误触发的并行子进程（`max_parallel_workers_per_gather = 0`），15% 热窗联合查询耗时从 `259.0 ms` 压至 `60.6 ms`（提速 `4.3×`）。

### 4.5 综合冷热分离架构结论

- **实时热数据层**：按 `base_datetime` 时间范围分区 + **时间 BRIN 索引**（`98.1%` 写吞吐留存，仅 `1.004×` WAL，抗住数百艘船并发流式写入）；
- **历史冷数据层**：离线聚合成**自适应 `LineStringM` 轨迹段 + GiST 索引**（存储降 `90.3%`、访问页降 `96.1%`、平均 MBR 仅 `2.19 km²`）；若需超大规模只读历史点归档且受内存限制，可按 `Geohash` 物理聚簇后使用 **空间 BRIN**（`48 KB` 级体积、港口区域扫页少 **19.0×**）。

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

# 4. 派生 9 张隔离实验镜像表（默认 BRIN pages_per_range=64，按表独立事务提交）
python -m src.benchmark.setup_tables --pages-per-range 64

# 5. 一键运行全部三大实验，原子刷新离线快照并同源更新 docs/TaskD.md 表格
python -m src.benchmark.run_report --save-snapshot --sync-doc

# 6. 单元测试与启动 Web 控制台
python -m pytest -q
streamlit run app.py
```

**当前验收状态**：
- [x] 全仓库 `pytest` **68 passed**（含模块 D **19 项**单测与 A/B/C 全部 49 项单测）；
- [x] 百万级真实 NOAA 数据活库端到端验证通过（合入 A 终版瞬移脏点清洗 + 无 GIL 并发写压测），7 档索引三场景召回均 **100% 一致**；
- [x] `data/sample/benchmark_snapshot.json` 与本文档 4.1～4.3 节表格由同一次 `run_report --save-snapshot --sync-doc` 原子生成，零数字偏差，已固化留档供报告复核（页面 4 保持纯活库实时压测与 JSON 导出）。
