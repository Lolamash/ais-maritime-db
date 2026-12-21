# AIS Maritime Spatial DB

**海上 AIS 船舶轨迹监控与时空查询引擎** —— 基于 PostgreSQL 16 + PostGIS 3.5 的百万级海事时空分析、风险预警与空间索引评测平台。

![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-336791?logo=postgresql&logoColor=white)
![PostGIS](https://img.shields.io/badge/PostGIS-3.5-0F766E)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Streamlit](https://img.shields.io/badge/Streamlit-Multi--Page-FF4B4B?logo=streamlit&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)

---

## 概览

**AIS Maritime Spatial DB** 面向真实海事监控（VTS）与空间数据库工程场景，采用**计算下推（Pushdown to DB）**架构，将轨迹压缩、多边形电子围栏检索、近距会遇碰撞预警、异常低速徘徊识别与并发读写评测全部原生落地于 PostgreSQL / PostGIS 引擎层。

系统已在 **NOAA MarineCadastre** 公开的 **999,983 条真实 AIS 船位（覆盖 13,301 艘真实船舶）** 全量数据集上完成端到端实测验证。

---

## 核心特性

### 1. 海域态势感知与自适应轨迹压缩
- **高性能流式入库**：支持 NOAA 原始 CSV 流式清洗、异常坐标/航速过滤与批量 `COPY` 幂等写入，自动构建 WGS84 空间点与 GeoHash 索引键。
- **双策略 `LineStringM` 轨迹建模**：同时构建固定 30 分钟窗口段（`ais_segments_fixed`）与基于转向/变速/停泊特征的自适应分段 + RDP 抽稀（`ais_segments_adaptive`），将 **332.5 MB** 原始散点压缩至 **19.6 MB**（顶点数压缩率 **80.2%**）。
- **交互式态势回放**：集成 PyDeck 海域热力密度图与单船轨迹动态复盘。

### 2. 交互式手绘电子围栏
- **任意多边形围栏**：支持在地图上直接手绘禁航区/港区多边形，自动通过 `ST_MakeValid` 修复几何拓扑并持久化至数据库。
- **两阶段空间过滤（Filter & Refine）**：先由 GiST 空间索引基于外接矩形（MBR）快速排掉 98% 无关轨迹，再执行精确 `ST_Intersects` 几何相交判定；实测查询延迟从 **82.6 ms** 降至 **8.9 ms**。
- **停留与穿行分析**：自动拆分每艘闯入船舶的连续滞留片段、停留时长与穿行轨迹高亮。

### 3. 三级碰撞预警、60FPS 动态推演与异常监测
- **三级 PostGIS 时空查询优化**（阈值：间距 ≤ 500 m，时间窗 ±30 s，V1/V2 检出 200/200 对完全一致）：
  - **Baseline**：朴素时间范围 + `ST_DWithin(geography)` 自连接（仅截断 3% 数据即耗时 **84.54 s**）。
  - **V1（时空网格哈希连接）**：离散化时间桶（±1 桶）与空间 3×3 邻域，将范围连接转化为整数等值 Hash Join，全量 100 万行降至 **10.16 s**。
  - **V2（轨迹段 MBR 粗筛 + 点级精算）**：复用自适应轨迹段 GiST 索引，通过 `ST_Expand(...) && ...` 与 **`NOT MATERIALIZED`** 打破 PostgreSQL CTE 物化屏障命中索引，全量 100 万行压至 **3.46 s**，高峰 30 分钟窗口（17.8 万点）降至 **0.996 s**。
- **COLREGs 避碰研判与 60FPS 推演**：自动识别对遇、交叉、追越局面并标注让路船；内置港内拖轮伴航误报过滤；基于 HTML5 Canvas 离屏缓存实现同秒插值 **60FPS** 丝滑拖动回放。
- **纯 SQL 窗口函数异常徘徊识别**：在数据库层基于 `LAG` + `ST_Azimuth` + `ST_Distance` 一次扫描计算航程曲折度与累计转角，自动剔除静止锚泊船的 GPS 静态漂移，高峰时段 **0.92 s** 检出百艘异常船只。
- **独立终端诊断控制台（CLI）**：零额外依赖的命令行工具 `src.collision.cli`，支持直连压测、SHA-256 结果一致性校验、彩色 `EXPLAIN (ANALYZE, BUFFERS)` 执行计划树渲染及事务性 DDL 索引开关演示。

### 4. 多维空间索引评测与并发写实验
- **隔离镜像表基准库**：自动派生 `bench_*` 独立实验镜像表，避免污染生产表结构与缓存状态。
- **7 类索引横向对比**：在统一查询负载下定量对比顺序扫描、B-Tree、GiST、SP-GiST、BRIN、GeoHash 前缀及轨迹段 GiST 的耗时与 8KB 共享缓冲页 I/O 开销。
- **并发写入放大评测**：模拟高频 AIS 并发上报，量化不同索引组合对写入吞吐（RPS）的影响，验证热冷分区与归档策略的工程收益。

---

## 系统架构

```mermaid
flowchart LR
    A[NOAA MarineCadastre<br/>Real AIS CSV] --> B[ETL & Compression<br/>Streaming COPY · Adaptive RDP]
    B --> C[(Docker: PostgreSQL 16 + PostGIS 3.5<br/>ais_points · ais_segments_* · geofence_zones · bench_*)]
    C --> D[SQL Pushdown Layer<br/>GiST / SP-GiST / BRIN · Window SQL · EXPLAIN JSON]
    D --> E[Streamlit Web Console<br/>4 Analytical Modules · PyDeck / Folium / 60FPS Canvas]
    D --> F[CLI Diagnostic Tool<br/>python -m src.collision.cli]
```

---

## 百万全量数据实测指标

> 测试环境：Docker `postgis/postgis:16-3.5` · 数据规模：`999,983` 条 AIS 船位 / `13,301` 艘船舶 / `71,415` 条自适应轨迹段。

| 核心场景 | 基线 / 对比方案 | 优化方案 | 实测表现 |
| :--- | :--- | :--- | :--- |
| **轨迹存储压缩** | 原始 `ais_points` 散点表 (`332.5 MB`) | 自适应 `LineStringM` + RDP (`19.6 MB`) | 顶点数减少 **80.2%**，存储体积压缩 **17×** |
| **手绘电子围栏查询** | 无空间索引全表过滤 (`82.6 ms`) | GiST MBR 粗筛 + `ST_Intersects` 精算 | 降至 **8.9 ms**（粗筛过滤 98% 无关轨迹） |
| **近距碰撞预警（全量 1M）** | 朴素自连接（3% 截断即 `84.54 s`） | V1 网格哈希 (`10.16 s`) → V2 段 MBR + GiST | 全量 **3.46 s**（较 3% 基线保守 **24.45×**） |
| **近距碰撞预警（高峰 30m）** | V1 网格哈希 (`1.91 s`) | V2 `NOT MATERIALIZED` 命中 GiST | **0.996 s**（亚秒级响应，200/200 一致） |
| **异常低速徘徊识别** | 客户端拉取逐船遍历 | 纯 SQL `LAG` + `ST_Azimuth` 窗口函数 | 高峰时段 **0.92 s** 检出 Top 100 异常船 |

---

## 快速开始

### 前置依赖
- **Docker** & **Docker Compose**
- **Python 3.10+**

### 1. 克隆仓库并配置环境变量

```bash
git clone https://github.com/Lolamash/ais-maritime-db.git
cd ais-maritime-db
cp .env.example .env
```

### 2. 启动 PostgreSQL + PostGIS 容器

```bash
docker compose up -d
```

容器首次启动时会自动执行 [sql/init.sql](sql/init.sql)，启用 `postgis` 扩展并初始化核心表结构。

### 3. 安装 Python 运行环境

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
```

### 4. 导入内置 1 万条真实样例并构建轨迹段（快速体验）

```bash
# 导入内置 NOAA 10k 样例船位
python scripts/ingest_ais.py data/sample/ais_sample_10k.csv

# 构建固定窗口与自适应 LineStringM 轨迹段
python scripts/build_segments.py
```

### 5. 启动 Web 监控平台

```bash
streamlit run app.py
```

启动后访问 `http://localhost:8501` 即可使用全部四个交互式分析模块。

---

## 切换至 100 万全量 NOAA 数据集

仓库默认附带 1 万条轻量化样本以保证开箱即用。如需复现完整的百万级压测与生产体验，按以下 4 步即可拉取并构建全量库：

```bash
# 1. 通过 HTTP Range 流式抓取约 100 万条 NOAA 官方真实 AIS 记录（可选 --proxy http://127.0.0.1:7890）
python -m src.benchmark.fetch_noaa --rows 1050000

# 2. 清洗并批量 COPY 入库（原始 CSV 默认位于 data/raw/，已被 .gitignore 忽略）
python scripts/ingest_ais.py data/raw/ais_noaa_1m.csv

# 3. 重建全量固定窗口与自适应轨迹段
python scripts/build_segments.py

# 4. 构建隔离镜像实验表及各类空间/时间基准索引
python -m src.benchmark.setup_tables
```

---

## 命令行诊断控制台（CLI）

提供脱离浏览器、直连 PostGIS 内核的零依赖诊断工具，适用于性能压测与执行计划分析：

```bash
# 三级碰撞检测引擎全量压测 + SHA-256 检出结果一致性校验
python -m src.collision.cli bench

# 彩色渲染 PostgreSQL EXPLAIN (ANALYZE, BUFFERS) 物理执行计划树
python -m src.collision.cli plan segment_coarse

# 终端实时输出高危会遇船对清单与异常徘徊 Top 目标
python -m src.collision.cli scan

# 基于 PostgreSQL 事务性 DDL (BEGIN..ROLLBACK) 无副作用演示 GiST 索引开关效果
python -m src.collision.cli ddl-demo
```

---

## 项目结构

```text
ais-maritime-db/
├── app.py                      # Streamlit 主入口与系统状态总览
├── docker-compose.yml          # PostGIS 16-3.5 容器编排配置
├── requirements.txt            # Python 依赖清单
├── sql/
│   ├── init.sql                # 核心时空表结构与基础索引初始化脚本
│   └── indexes.sql             # 空间/时间索引策略定义参考
├── scripts/
│   ├── ingest_ais.py           # AIS 数据清洗与批量 COPY 入库入口
│   ├── build_segments.py       # 固定窗口 / 自适应 LineStringM 轨迹段构建入口
│   └── make_sample.py          # NOAA 样本抽样工具
├── pages/
│   ├── 1_overview.py           # 模块 1：海域态势与轨迹压缩
│   ├── 2_geofence.py           # 模块 2：手绘电子围栏与侵入分析
│   ├── 3_collision.py          # 模块 3：碰撞预警、60FPS 推演与异常徘徊监测
│   └── 4_benchmark.py          # 模块 4：空间索引对比与并发写入评测
├── src/
│   ├── common/                 # 数据库连接池与公共查询封装（SQLAlchemy + psycopg）
│   ├── overview/               # 数据清洗、流式入库、自适应分段与 RDP 压缩算法
│   ├── geofence/               # 电子围栏 CRUD、两阶段空间查询与延迟基准测试
│   ├── collision/              # 三级碰撞 SQL、COLREGs 规则引擎、窗口函数异常检测、60FPS Canvas 组件与 CLI
│   └── benchmark/              # NOAA 抓取、镜像实验表构建、多索引读测与并发写放大压测
├── tests/                      # 覆盖清洗、分段、围栏、碰撞、异常与评测模块的单元测试套件
└── docs/
    └── SCHEMA_AND_CONTRACT.md  # 数据表 Schema 与模块间接口契约文档
```

---

## 自动化测试

项目内置覆盖数据清洗、自适应分段、电子围栏、三级碰撞 SQL、COLREGs 判定与索引评测逻辑的自动化测试套件：

```bash
python -m pytest -q
```

---

## 技术文档

- 数据库表结构、字段规范与空间坐标系约定详见 [docs/SCHEMA_AND_CONTRACT.md](docs/SCHEMA_AND_CONTRACT.md)。
