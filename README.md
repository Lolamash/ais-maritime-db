# 海上 AIS 船舶轨迹监控与时空查询系统

《数据库系统》课程设计仓库（4 人小组｜PostgreSQL + PostGIS + Python Streamlit）。

> 详细选题说明见 [docs/选题介绍.md](docs/选题介绍.md)，数据库表结构与字段约定见 [docs/SCHEMA_AND_CONTRACT.md](docs/SCHEMA_AND_CONTRACT.md)。

---

## 一、4 人分工与代码目录归属（互不冲突）

采用**纵向切片**模式：每人负责自己的核心算法/SQL + 对应 1 个 Streamlit 页面，原则上**只改自己归属目录下的文件**，最大限度减少 Git 冲突。

| 组员 | 负责模块 | 专属代码目录 / 文件 | 建议开发分支 |
|---|---|---|---|
| **同学 A** | 底座环境 + 数据清洗入库 + 自适应轨迹压缩 + 页面 1 | `docker-compose.yml`、`sql/`、`scripts/`、`data/sample/`、`src/overview/`、`pages/1_overview.py` | `feat/a-overview` |
| **同学 B** | 手画电子围栏（MBR 粗筛 + `ST_Intersects`）+ 页面 2 | `src/geofence/`、`pages/2_geofence.py` | `feat/b-geofence` |
| **同学 C** | 碰撞预警（时间桶 + 空间粗筛 + `ST_DWithin`）+ 异常徘徊 + 页面 3 | `src/collision/`、`pages/3_collision.py` | `feat/c-collision` |
| **同学 D** | 多维索引全景对比 + 并发写压测 + 页面 4 + 首页导航 | `src/benchmark/`、`pages/4_benchmark.py`、`app.py` | `feat/d-benchmark` |

> 公共文件（`src/common/db.py`、`requirements.txt`、`docs/SCHEMA_AND_CONTRACT.md`）修改前请在群里同步一声。

---

## 二、启动协作清单（Day 1–2，由同学 A 优先完成）

为了让 B / C / D 尽快并行开发，同学 A 先按以下步骤把公共底座推到 `main`：

1. 在仓库根目录新增 `docker-compose.yml`（使用官方镜像 `postgis/postgis:16-3.5`，账号密码与 `.env.example` 对齐）。
2. 在 `sql/init.sql` 中按 [docs/SCHEMA_AND_CONTRACT.md](docs/SCHEMA_AND_CONTRACT.md) 建好基础表结构（如有字段调整同步改该文档）。
3. 从 [NOAA MarineCadastre](https://marinecadastre.gov/vessel-traffic/) 下载 1 份真实 AIS CSV 放进本地 `data/raw/`（该目录已配置 `.gitignore`，**不要提交大文件**）。
4. 编写清洗与导入脚本放到 `scripts/`，并截取 **1 万条小样本** 存为 `data/sample/ais_sample_10k.csv`（`.gitignore` 已放行该目录）提交到仓库。
5. 推上 `main` 后，B / C / D 拉取代码、启动 Docker 并导入 1 万条样本即可各自开工。

---

## 三、本地运行方式（底座就绪后）

```bash
# 1. 复制环境变量配置
cp .env.example .env

# 2. 启动 PostGIS 数据库（由同学 A 提供 docker-compose.yml 后执行）
docker compose up -d

# 3. 安装 Python 依赖（建议使用虚拟环境）
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS / Linux:      source .venv/bin/activate
pip install -r requirements.txt

# 4. 启动 Streamlit 多页应用
streamlit run app.py
```

---

## 四、Git 协作规范（防冲突）

1. **不要直接在 `main` 上写业务代码**：每人从 `main` 拉自己的功能分支（例如 `git checkout -b feat/c-collision`）。
2. **每天开工前先同步 `main`**：
   ```bash
   git fetch origin
   git merge origin/main
   ```
3. **禁止提交大文件与密钥**：原始 NOAA 大 CSV 统一放 `data/raw/`，数据库密码放本地 `.env`（均已加入 `.gitignore`）。
4. 阶段联调时通过 Pull Request / Merge Request 合入 `main`。
