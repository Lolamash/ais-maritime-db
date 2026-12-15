"""基准测试实验结果快照读写（用于答辩离线兜底与报告数据留档）。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_SNAPSHOT_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "data"
    / "sample"
    / "benchmark_snapshot.json"
)


def save_benchmark_snapshot(
    payload: dict[str, Any],
    path: Path | str = DEFAULT_SNAPSHOT_PATH,
) -> Path:
    """将完整实测实验结果序列化为 JSON 快照文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    enriched = {
        "saved_at_utc": datetime.now(timezone.utc).isoformat(),
        **payload,
    }
    target.write_text(
        json.dumps(enriched, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    return target


def load_benchmark_snapshot(
    path: Path | str = DEFAULT_SNAPSHOT_PATH,
) -> dict[str, Any] | None:
    """读取本地实验快照；不存在或损坏时返回 None。"""
    target = Path(path)
    if not target.exists():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return None
