# 模块 B：电子围栏与空间索引初测（同学 B 负责）

建议存放：
- 两阶段围栏查询（MBR 粗筛 + `ST_Intersects` 精算）
- 闯入时间与停留时长计算
- 无索引 / B-tree / GiST 在围栏查询下的耗时与 `EXPLAIN ANALYZE` 对比
