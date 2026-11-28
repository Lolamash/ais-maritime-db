"""公共数据库连接模块（读取项目根目录 .env 配置）"""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Any

import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

load_dotenv()


def get_database_url() -> str:
    host = os.getenv("PGHOST", "localhost")
    port = os.getenv("PGPORT", "5432")
    dbname = os.getenv("PGDATABASE", "ais_db")
    user = os.getenv("PGUSER", "ais_user")
    password = os.getenv("PGPASSWORD", "ais_pass")
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{dbname}"


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    return create_engine(get_database_url(), pool_pre_ping=True)


def query_df(sql: str, params: dict[str, Any] | None = None) -> pd.DataFrame:
    """执行只读查询并返回 DataFrame。"""
    with get_engine().connect() as conn:
        return pd.read_sql_query(text(sql), conn, params=params or {})
