# 模块 D：多维索引全景对比与并发写压测（同学 D 负责）

建议存放：
- 4 类多维索引对比脚本（GiST / SP-GiST / Z-Curve Geohash / BRIN，港口密集区 vs 远洋稀疏区）
- 多线程船位流并发写入压测脚本
- `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` 解析器
