-- =============================================================================
-- 海上 AIS 时空数据库实验索引参考脚本（同学 D 维护）
--
-- 说明：
-- 1. 业务表 ais_points 初始不预建空间索引，避免污染无索引基线对照；
-- 2. 页面 4「数据库性能实验室」通过 `python -m src.benchmark.setup_tables`
--    派生隔离窄表 `bench_pts_*` 与 `bench_seg_*`，避免在共享业务表上反复 DDL；
-- 3. 以下 DDL 完整列出本课程设计涉及的全部 7 档点表索引与轨迹段索引规范，
--    供手工复现实验或课设报告附录引用。
-- =============================================================================

-- -----------------------------------------------------------------------------
-- A. 业务表常用生产索引（在无索引基线采完后可按需启用，加速页面 2/3）
-- -----------------------------------------------------------------------------
-- CREATE INDEX IF NOT EXISTS idx_ais_points_gist
--     ON ais_points USING GIST (geom);
-- CREATE INDEX IF NOT EXISTS idx_ais_segments_fixed_gist
--     ON ais_segments_fixed USING GIST (geom);
-- CREATE INDEX IF NOT EXISTS idx_ais_segments_adaptive_gist
--     ON ais_segments_adaptive USING GIST (geom);
-- CREATE INDEX IF NOT EXISTS idx_ais_points_brin_time
--     ON ais_points USING BRIN (base_datetime) WITH (pages_per_range = 32);

-- -----------------------------------------------------------------------------
-- B. 隔离实验镜像表（bench_pts_*）7 档多维索引规范
--    注意：均需对相同数据子集构建，并在建完后执行 ANALYZE。
-- -----------------------------------------------------------------------------

-- 1. 无空间索引基线（按时间写入序）
-- CREATE TABLE bench_pts_noidx AS
-- SELECT id, mmsi, base_datetime, lon, lat, geom, COALESCE(geohash, ST_GeoHash(geom, 8)) AS geohash
-- FROM ais_points ORDER BY base_datetime, id;

-- 2. 经纬度复合 B-tree（查询需显式带 lon BETWEEN ... AND lat BETWEEN ... 谓词）
-- CREATE INDEX idx_bench_pts_btree
--     ON bench_pts_btree (lon, lat);

-- 3. Z-Curve Geohash B-tree（必须用 COLLATE "C" 或 text_pattern_ops 才能走前缀范围扫描）
-- CREATE INDEX idx_bench_pts_geohash
--     ON bench_pts_geohash (geohash COLLATE "C");

-- 4. GiST（平衡 R-Tree，PostGIS 默认空间索引）
-- CREATE INDEX idx_bench_pts_gist
--     ON bench_pts_gist USING GIST (geom);

-- 5. SP-GiST（4D 包围盒空间划分树：spgist_geometry_ops_2d）
-- CREATE INDEX idx_bench_pts_spgist
--     ON bench_pts_spgist USING SPGIST (geom);

-- 6. BRIN（未聚簇 / 按时间写入序，用于验证缺乏空间局部性时的剪枝退化）
-- CREATE INDEX idx_bench_pts_brin_raw
--     ON bench_pts_brin_raw USING BRIN (geom) WITH (pages_per_range = 32);

-- 7. BRIN（空间聚簇 / 先按 Geohash 物理重排落盘，验证 KB 级索引的高剪枝能力）
-- CREATE TABLE bench_pts_brin_clustered AS
-- SELECT * FROM bench_pts_noidx ORDER BY geohash COLLATE "C", base_datetime, id;
-- CREATE INDEX idx_bench_pts_brin_clustered
--     ON bench_pts_brin_clustered USING BRIN (geom) WITH (pages_per_range = 32);

-- -----------------------------------------------------------------------------
-- C. 存储结构对照表（bench_seg_*）轨迹段 GiST 索引
-- -----------------------------------------------------------------------------
-- CREATE INDEX idx_bench_seg_fixed_gist
--     ON bench_seg_fixed_gist USING GIST (geom);
-- CREATE INDEX idx_bench_seg_adaptive_gist
--     ON bench_seg_adaptive_gist USING GIST (geom);
