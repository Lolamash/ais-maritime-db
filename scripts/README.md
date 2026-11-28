# 数据处理与入库脚本目录（同学 A 优先维护）

建议存放：
- `ingest_ais.py`：NOAA AIS CSV 清洗与批量 `COPY` 入库脚本
- `make_sample.py`：从原始数据抽取 1 万条小样本输出到 `data/sample/ais_sample_10k.csv`
