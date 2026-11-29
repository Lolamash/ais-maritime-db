# 模块 A：海域态势与自适应轨迹压缩（同学 A）

已实现：

- `cleaning.py`：NOAA 字段映射、坐标/时间/MMSI 校验和重复船位去重。
- `ingest.py`：分批清洗、PostgreSQL `COPY` 临时表和幂等入库。
- `segmentation.py`：固定窗口与自适应分段、RDP 共线点简化。
- `build_segments.py`：生成 `LineStringM` 轨迹，M 值为顶点 Unix 秒。
- `pages/1_overview.py`：海域密度、单船回放、两种方案段数/顶点/几何字节对比。

算法默认阈值、页面讲法和交接边界见 [docs/TaskA.md](../../docs/TaskA.md)。
