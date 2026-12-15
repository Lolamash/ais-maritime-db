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
LOCAL_SNAPSHOT_PATH = DEFAULT_SNAPSHOT_PATH.with_name("benchmark_snapshot_local.json")


def is_snapshot_downgrade(
    current_rows: int,
    existing_snapshot: dict[str, Any] | None,
) -> tuple[bool, int]:
    """判断当前待保存数据量是否远小于现有正式快照（防止小样本误覆盖百万行正式快照）。"""
    if not existing_snapshot:
        return False, 0
    try:
        existing_rows = int(existing_snapshot.get("dataset_rows") or 0)
    except (TypeError, ValueError):
        existing_rows = 0
    if existing_rows <= 0:
        return False, 0
    cur = max(int(current_rows), 0)
    downgrade = cur < existing_rows and (
        existing_rows >= max(cur * 2, 50_000)
        or (cur > 0 and existing_rows >= cur * 5)
    )
    return downgrade, existing_rows


def resolve_snapshot_save_target(
    current_rows: int,
    existing_snapshot: dict[str, Any] | None,
    *,
    default_path: Path | str = DEFAULT_SNAPSHOT_PATH,
    local_path: Path | str = LOCAL_SNAPSHOT_PATH,
    force_overwrite: bool = False,
) -> tuple[Path, bool, str]:
    """根据现有快照规模决定最终写入路径；若存在大样本降级风险且未显式确认，则改存本地副本。"""
    target_default = Path(default_path)
    target_local = Path(local_path)
    downgrade, existing_rows = is_snapshot_downgrade(current_rows, existing_snapshot)
    if downgrade and not force_overwrite:
        msg = (
            f"检测到正式快照包含 {existing_rows:,} 行，远大于当前库数据量（{int(current_rows):,} 行）；"
            f"为防止误覆盖 100 万行答辩快照，已自动改存为 `{target_local.name}`。"
        )
        return target_local, True, msg
    return target_default, False, ""


def extract_snapshot_brin_ppr(snapshot: dict[str, Any] | None) -> int | None:
    """从快照元数据中提取 BRIN 的 pages_per_range 参数（若缺失则返回 None）。"""
    if not snapshot:
        return None
    meta = snapshot.get("dataset_metadata")
    if isinstance(meta, dict) and meta.get("brin_pages_per_range") is not None:
        try:
            return int(meta["brin_pages_per_range"])
        except (TypeError, ValueError):
            return None
    if snapshot.get("brin_pages_per_range") is not None:
        try:
            return int(snapshot["brin_pages_per_range"])
        except (TypeError, ValueError):
            return None
    return None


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
