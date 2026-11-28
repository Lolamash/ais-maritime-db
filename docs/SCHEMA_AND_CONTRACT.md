# 数据库表结构与模块接口契约（建议稿）

> **用途**：在同学 A 搭建数据库前，先统一 4 个模块（A/B/C/D）依赖的表名、字段名、坐标系（SRID）与公共连接函数，避免后期联调改字段名。
> **维护约定**：同学 A 编写 `sql/init.sql` 时如对表结构有微调，请同步更新本文件并在群里通知 B / C / D。

---

## 1. 空间参考系约定

- **存储坐标系**：`EPSG:4326`（WGS84 经纬度，`lon` 在前、`lat` 在后，即 `ST_SetSRID(ST_MakePoint(lon, lat), 4326)`）。
- **距离计算（米）**：涉及米级距离（如碰撞预警 `500m` 安全距离、航速/距离计算）时，统一转为 `geography` 类型，或使用局部投影坐标系（如对应海区的 UTM SRID）进行 `ST_DWithin` / `ST_Distance` 计算，并在 SQL 注释中注明单位。

---

## 2. 核心数据表结构（草案）

### 2.1 原始/清洗后船舶定位点表：`ais_points`

字段尽量与 NOAA MarineCadastre AIS CSV 原始列名保持清晰对应：

| 字段名 | 类型 | 说明 |
|---|---|---|
| `id` | `BIGSERIAL PRIMARY KEY` | 自增主键 |
| `mmsi` | `BIGINT NOT NULL` | 船舶唯一识别码（9 位） |
| `base_datetime` | `TIMESTAMPTZ NOT NULL` | 定位时间戳（UTC） |
| `lon` | `DOUBLE PRECISION NOT NULL` | 经度（-180 ~ 180） |
| `lat` | `DOUBLE PRECISION NOT NULL` | 纬度（-90 ~ 90） |
| `sog` | `REAL` | 对地航速（节, knots） |
| `cog` | `REAL` | 对地航向（度, 0 ~ 360） |
| `heading` | `REAL` | 船艏向（度） |
| `vessel_name` | `TEXT` | 船名 |
| `vessel_type` | `INTEGER` | 船舶类型编码 |
| `status` | `INTEGER` | 航行状态编码 |
| `geom` | `GEOMETRY(Point, 4326) NOT NULL` | 空间点几何对象 |
| `geohash` | `TEXT` | 供 Z-Curve（Geohash）索引实验使用（可由 `ST_GeoHash(geom, 8)` 生成） |

### 2.2 固定时间切分轨迹段表：`ais_segments_fixed`（对照组）

按固定时间窗口（如每 30 分钟）将同一 `mmsi` 的散点聚合为轨迹段：

| 字段名 | 类型 | 说明 |
|---|---|---|
| `seg_id` | `BIGSERIAL PRIMARY KEY` | 轨迹段 ID |
| `mmsi` | `BIGINT NOT NULL` | 船舶 MMSI |
| `start_time` | `TIMESTAMPTZ NOT NULL` | 轨迹段起始时间 |
| `end_time` | `TIMESTAMPTZ NOT NULL` | 轨迹段结束时间 |
| `point_count` | `INTEGER NOT NULL` | 包含的原始点数 |
| `avg_sog` | `REAL` | 段内平均航速 |
| `geom` | `GEOMETRY(LineStringM, 4326) NOT NULL` | 带时间戳 M 值（Unix 秒）的轨迹线段 |

### 2.3 自适应切分轨迹段表：`ais_segments_adaptive`（核心优化表）

由同学 A 的自适应轨迹分段压缩算法生成（按航向拐点 + MBR 空白面积增量切分），**表结构与 `ais_segments_fixed` 保持完全一致**，方便 B / C / D 通过切换表名直接做对照实验：

- 字段与 `ais_segments_fixed` 一致：`seg_id`, `mmsi`, `start_time`, `end_time`, `point_count`, `avg_sog`, `geom`。

### 2.4 电子围栏表：`geofence_zones`（供 B 持久化常用禁航区，可选）

| 字段名 | 类型 | 说明 |
|---|---|---|
| `zone_id` | `SERIAL PRIMARY KEY` | 围栏 ID |
| `zone_name` | `TEXT NOT NULL` | 围栏名称（如“港口禁航区 A”） |
| `zone_type` | `TEXT` | 类型（禁航区 / 生态保护区 / 锚地等） |
| `geom` | `GEOMETRY(Polygon, 4326) NOT NULL` | 多边形边界 |
| `created_at` | `TIMESTAMPTZ DEFAULT NOW()` | 创建时间 |

---

## 3. 各模块依赖关系

- **同学 A** 负责产出并填充：`ais_points`、`ais_segments_fixed`、`ais_segments_adaptive`（以及 1 万条小样本 `data/sample/ais_sample_10k.csv`）。
- **同学 B** 读取：`ais_points` / `ais_segments_fixed` / `ais_segments_adaptive`，可选读写 `geofence_zones`。
- **同学 C** 读取：`ais_points`（时间桶切片近距会遇检测、低速徘徊/绕圈检测）以及 `ais_segments_adaptive`（轨迹段外接框初筛与危险船对轨迹回放）。
- **同学 D** 读取并测试上述表的索引表现（GiST / SP-GiST / Z-Curve B-tree on `geohash` / BRIN），并单独建临时压测表做并发写入压测（不污染业务表）。

---

## 4. 公共数据库连接入口

所有模块统一从 `src/common/db.py` 获取连接或 Engine，禁止在各页面里硬编码账号密码：

```python
from src.common.db import get_engine, query_df
```
