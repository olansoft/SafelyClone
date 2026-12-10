"""仓库暂停状态（动态状态，与静态 config.json 分离）。

暂停状态存放在 ``<backup_root>/state/<name>.pause.json``，不写 config.json，
也不放进 ``<repos>/<name>.git/``——这样首次 clone 之前也能手动暂停仓库，
且不会干扰裸仓库目录与既有数据布局。

``scope`` 区分暂停范围：``all`` 表示整仓暂停（后续备份跳过所有 Git 操作），
``offsite`` 表示 ``local-only``（本地继续拉取，仅暂停异地推送）。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

__all__ = [
    "REASON_MANUAL",
    "REASON_REF_DROP",
    "REASON_UPSTREAM_EMPTY",
    "SCOPE_ALL",
    "SCOPE_OFFSITE",
    "PauseInfo",
    "is_paused",
    "mark_offsite_paused",
    "pause_path",
    "read_pause",
    "remove_pause",
    "status_label",
    "write_pause",
]

REASON_UPSTREAM_EMPTY = "upstream_empty"
REASON_REF_DROP = "ref_drop"
REASON_MANUAL = "manual"

SCOPE_ALL = "all"
SCOPE_OFFSITE = "offsite"
_SCOPES = (SCOPE_ALL, SCOPE_OFFSITE)

STATE_DIR_NAME = "state"


@dataclass(frozen=True)
class PauseInfo:
    """一条暂停状态记录（对应 <name>.pause.json 的内容）。"""

    paused_at: str = ""
    reason: str = REASON_MANUAL
    detail: str = ""
    run_id: str | None = None
    scope: str = SCOPE_ALL

    @property
    def is_offsite_only(self) -> bool:
        return self.scope == SCOPE_OFFSITE


def pause_path(backup_root: Path, name: str) -> Path:
    return Path(backup_root) / STATE_DIR_NAME / f"{name}.pause.json"


def is_paused(backup_root: Path, name: str) -> bool:
    return pause_path(backup_root, name).is_file()


def read_pause(backup_root: Path, name: str) -> PauseInfo | None:
    """读取暂停状态；文件不存在返回 None，内容损坏时按全暂停兜底（保守跳过）。

    旧版本写出的状态文件没有 ``scope`` 字段，按 ``all`` 处理。
    """
    path = pause_path(backup_root, name)
    try:
        with open(path, encoding="utf-8-sig") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return PauseInfo(detail="暂停状态文件无法解析")
    if not isinstance(raw, dict):
        return PauseInfo(detail="暂停状态文件无法解析")

    def _text(value: object) -> str:
        return value.strip() if isinstance(value, str) else ""

    reason = _text(raw.get("reason")) or REASON_MANUAL
    run_id = raw.get("run_id")
    scope = _text(raw.get("scope")) or SCOPE_ALL
    if scope not in _SCOPES:
        scope = SCOPE_ALL
    return PauseInfo(
        paused_at=_text(raw.get("paused_at")),
        reason=reason,
        detail=_text(raw.get("detail")),
        run_id=run_id.strip() if isinstance(run_id, str) and run_id.strip() else None,
        scope=scope,
    )


def write_pause(
    backup_root: Path,
    name: str,
    *,
    reason: str,
    detail: str,
    run_id: str | None,
    scope: str = SCOPE_ALL,
) -> Path:
    """原子写入暂停状态文件（同目录临时文件 + os.replace）。"""
    path = pause_path(backup_root, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "scope": scope if scope in _SCOPES else SCOPE_ALL,
        "paused_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "reason": reason,
        "detail": detail,
        "run_id": run_id,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{name}.pause-", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def mark_offsite_paused(
    backup_root: Path,
    name: str,
    *,
    reason: str,
    detail: str,
    run_id: str | None,
) -> bool:
    """把仓库标记为 local-only（scope=offsite）；已存在全暂停时不降级。

    返回是否写入/更新了状态文件。
    """
    current = read_pause(backup_root, name)
    if current is not None and current.scope == SCOPE_ALL:
        return False
    write_pause(
        backup_root,
        name,
        reason=reason,
        detail=detail,
        run_id=run_id,
        scope=SCOPE_OFFSITE,
    )
    return True


def remove_pause(backup_root: Path, name: str) -> bool:
    """删除暂停状态文件；返回该文件此前是否存在。"""
    path = pause_path(backup_root, name)
    existed = path.is_file()
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    return existed


def status_label(backup_root: Path, name: str) -> str:
    """list 摘要中的 STATUS 列文本。"""
    info = read_pause(backup_root, name)
    if info is None:
        return "active"
    if info.scope == SCOPE_OFFSITE:
        return f"local-only ({info.reason})"
    return f"paused ({info.reason})"
