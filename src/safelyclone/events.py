"""异常事件日志 ``<backup_root>/state/<name>.events.jsonl``。

每条异常记录一行 JSON（UTF-8、LF、追加写入），把「异常发生轮次」与「异常前
最后一份干净保护轮次」配对保存，用于在单一 mirror 长期拉取的场景下精确锚定
恢复点。读取时跳过损坏行并向 stderr 打印警告，不让脏数据阻断查询。
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

__all__ = [
    "EVENT_FORCED_UPDATE",
    "EVENT_REF_DROP",
    "EVENT_UPSTREAM_EMPTY",
    "AnomalyEvent",
    "append_event",
    "events_path",
    "latest_clean_run_id",
    "read_events",
]

EVENT_UPSTREAM_EMPTY = "upstream_empty"
EVENT_REF_DROP = "ref_drop"
EVENT_FORCED_UPDATE = "forced_update"

EVENTS_FILE_SUFFIX = ".events.jsonl"


@dataclass(frozen=True)
class AnomalyEvent:
    """一条异常事件。"""

    timestamp: str = ""
    run_id: str = ""
    clean_run_id: str | None = None
    reason: str = ""
    detail: str = ""

    def display_time(self) -> str:
        """把 ISO8601 时间戳渲染为 ``YYYY-MM-DD HH:MM:SS``；解析失败时原样返回。"""
        text = self.timestamp.strip()
        if not text:
            return "-"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return text
        return moment.strftime("%Y-%m-%d %H:%M:%S")


def events_path(backup_root: Path, name: str) -> Path:
    return Path(backup_root) / "state" / f"{name}{EVENTS_FILE_SUFFIX}"


def append_event(
    backup_root: Path,
    name: str,
    *,
    run_id: str,
    clean_run_id: str | None,
    reason: str,
    detail: str,
) -> Path:
    """追加一条事件；目录不存在时自动创建。可能抛 OSError。"""
    path = events_path(backup_root, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "run_id": run_id,
        "clean_run_id": clean_run_id,
        "reason": reason,
        "detail": detail,
    }
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
    return path


def read_events(
    backup_root: Path,
    name: str,
    *,
    warn: Callable[[str], None] | None = None,
) -> list[AnomalyEvent]:
    """按写入顺序读取事件；文件不存在返回空列表，损坏行跳过并警告。"""
    path = events_path(backup_root, name)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    except OSError as exc:
        if warn is not None:
            warn(f"无法读取异常事件文件 {path}: {exc}")
        return []

    reporter = warn if warn is not None else (lambda message: print(message, file=sys.stderr))
    events: list[AnomalyEvent] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            reporter(f"警告: 跳过损坏的异常事件行 {path}:{lineno}")
            continue
        if not isinstance(payload, dict):
            reporter(f"警告: 跳过损坏的异常事件行 {path}:{lineno}")
            continue

        def _text(key: str) -> str:
            value = payload.get(key)
            return value.strip() if isinstance(value, str) else ""

        clean = payload.get("clean_run_id")
        events.append(
            AnomalyEvent(
                timestamp=_text("timestamp"),
                run_id=_text("run_id"),
                clean_run_id=clean.strip() if isinstance(clean, str) and clean.strip() else None,
                reason=_text("reason"),
                detail=_text("detail"),
            )
        )
    return events


def latest_clean_run_id(events: list[AnomalyEvent]) -> tuple[AnomalyEvent, str] | None:
    """逆序查找最近一条 ``clean_run_id`` 非空的事件，返回 (事件, clean_run_id)。"""
    for event in reversed(events):
        if event.clean_run_id:
            return event, event.clean_run_id
    return None
