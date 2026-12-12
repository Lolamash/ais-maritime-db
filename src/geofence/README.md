# 模块 B：电子围栏与空间索引初测（同学 B 负责）

## 文件
- `query.py`：两阶段围栏查询（`&&` MBR 粗筛 + `ST_Intersects` 精算）、停留时长（按航次切段累加）、违规船轨迹与参考点、三数据源对比、穿行船补抓、禁航区 CRUD。
- `benchmark.py`：无索引 / B-tree / GiST 三档对比。

## 两阶段查询
`ais_points.geom && zone.geom` 先用外接框粗筛，再 `ST_Intersects` 精确判断点是否落在多边形内。
围栏 WKT 用参数 `:zone_wkt` 传入，并经 `ST_MakeValid` 防御非法多边形。

## 停留时长
同一船在围栏内的点按时间排序，相邻两点间隔超过 `gap_seconds`（默认 1800 秒）视为一次新的进入；
每个航次单独算 `末点 - 首点`，再按船把各航次时长求和，避免把离区时间算成停留。
同时输出 `visit_count`（进出次数）、`vessel_name`、`vessel_type`、`max_sog`。

## 三数据源两阶段对比
`query_stage_comparison()` 对 `ais_points` / `ais_segments_fixed` / `ais_segments_adaptive` 三张表
并列统计总行数、`&&` 粗筛候选数、`ST_Intersects` 精算命中数，量化两阶段过滤筛掉了多少无关几何。

## 穿行船补抓
`query_crossing_segments()` 查 `ais_segments_adaptive` 的轨迹线段，抓起止端点都在围栏外、
但线段穿过围栏的船——这类船两个采样点恰好奇居围栏两侧，只查点位表会漏掉。

## 禁航区存库
`list_zones / save_zone / delete_zone` 读写 `geofence_zones` 表，保存常用禁航区。
存库用参数化 WKT + `ST_GeomFromText`，避免拼接注入。

## 索引对比（重要）
三档跑**同一条** SQL：
```
p.lon BETWEEN :min_lon AND :max_lon   -- B-tree 可命中
AND p.lat BETWEEN :min_lat AND :max_lat
AND p.geom && z.geom                  -- GiST 可命中
AND ST_Intersects(p.geom, z.geom)     -- 精算
```
只有 `geom &&` 时，`(lon, lat)` B-tree 物理上无法使用，会退化成全表扫描（这正是验收指出的问题）。
加上标量 bbox 条件后，B-tree 档走 `Bitmap Index Scan`、GiST 档走 `Index Scan`、无索引档走 `Seq Scan`，
对比才有意义。

实验在会话私有临时表 `bench_tmp`（`ON COMMIT DROP`）上完成：
不对共享业务表 `ais_points` 做任何 `DROP/CREATE INDEX`，零锁表、零污染其他页面。
每档建索引后执行 `ANALYZE`，用 `EXPLAIN (ANALYZE, BUFFERS)` 采集耗时、算子与逻辑读页数，
热身后测 5 次取中位数。

## 测试
`tests/test_geofence.py` 用静态断言覆盖上述关键点，不依赖活库。
