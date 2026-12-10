"""config.json 解析、dataclass 与严格校验。

字段语义与 backup.sh / backup.ps1 完全一致：所有字符串先去除首尾空白再使用，
`snapshot_keep_days` 与 `ref_drop_alert_ratio` 缺省或 null 视为 0，非法值在
加载阶段直接报错（调用方以退出码 1 结束，不开始备份任何仓库）。
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "ANOMALY_POLICIES",
    "Config",
    "ConfigError",
    "Repository",
    "config_from_raw",
    "default_config_candidates",
    "derive_repo_name",
    "load_config",
    "resolve_config_path",
]

POLICY_PAUSE = "pause"
POLICY_LOCAL_ONLY = "local-only"
POLICY_OFF = "off"
ANOMALY_POLICIES = (POLICY_PAUSE, POLICY_LOCAL_ONLY, POLICY_OFF)

_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_CONFIG_FILE_NAME = "config.json"


class ConfigError(Exception):
    """配置文件缺失、无法解析或字段不合法。"""


@dataclass(frozen=True)
class Repository:
    """单个待备份仓库。"""

    name: str
    url: str
    offsite_mirror_url: str = ""


@dataclass(frozen=True)
class Config:
    """校验后的配置。"""

    backup_root: Path
    git_proxy: str
    snapshot_keep_days: int
    ref_drop_alert_ratio: int
    git_timeout: int
    repositories: tuple[Repository, ...]
    # 规范化后的异常处理策略：pause / local-only / off（见 _parse_anomaly_policy）
    anomaly_policy: str = POLICY_PAUSE

    def find_repo(self, name: str) -> Repository | None:
        for repo in self.repositories:
            if repo.name == name:
                return repo
        return None


def _text(value: Any) -> str:
    """字符串配置统一去除首尾空白；None 视为空串。"""
    if value is None:
        return ""
    return str(value).strip()


def _parse_int(raw: Any, field: str) -> int:
    """把 int / 整数字符串解析为整数；bool 与其他类型一律视为非法。"""
    if isinstance(raw, bool):
        raise ConfigError(f"config.json 中 {field} 不是有效整数")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw.strip())
        except ValueError:
            raise ConfigError(f"config.json 中 {field} 不是有效整数") from None
    raise ConfigError(f"config.json 中 {field} 不是有效整数")


def _parse_repositories(raw: Any) -> tuple[Repository, ...]:
    if not isinstance(raw, list) or len(raw) == 0:
        raise ConfigError("config.json 中 repositories 不能为空")

    repos: list[Repository] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"config.json 中 repositories[{index}] 必须是对象")
        name = _text(item.get("name"))
        url = _text(item.get("url"))
        if not name or not url:
            raise ConfigError("仓库配置必须包含非空 name 和 url")
        if name in seen:
            raise ConfigError(f"config.json 中仓库 name 重复: {name}")
        seen.add(name)
        repos.append(
            Repository(
                name=name,
                url=url,
                offsite_mirror_url=_text(item.get("offsite_mirror_url")),
            )
        )
    return tuple(repos)


def load_config(path: Path) -> Config:
    """读取并校验 config.json；任何不合法之处都抛 ConfigError。"""
    try:
        # utf-8-sig 兼容 Windows 记事本写出的 BOM
        with open(path, encoding="utf-8-sig") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        raise ConfigError(f"未找到配置文件: {path}") from None
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {path}: {exc}") from exc
    except ValueError as exc:
        raise ConfigError(f"解析 config.json 失败: {exc}") from exc

    return config_from_raw(raw)


def derive_repo_name(url: str) -> str:
    """从 URL 末段推导仓库名：去除末尾 `/` 与 `.git` 后缀；无法推导时返回空串。"""
    text = (url or "").strip().rstrip("/")
    if not text:
        return ""
    cut = max(text.rfind("/"), text.rfind(":"))
    segment = text[cut + 1 :] if cut >= 0 else text
    segment = segment.strip().rstrip("/")
    if segment.endswith(".git"):
        segment = segment[: -len(".git")]
    return segment.strip()


def _parse_anomaly_policy(raw: dict[str, Any]) -> str:
    """解析异常处理策略。

    `anomaly_policy` 显式提供且非 null 时以其为准；否则回退旧字段
    `auto_pause_on_anomaly`：true/缺省 → "pause"，false → "off"。
    """
    raw_policy = raw.get("anomaly_policy")
    if raw_policy is not None:
        policy = _text(raw_policy)
        if policy not in ANOMALY_POLICIES:
            raise ConfigError(
                "config.json 中 anomaly_policy 必须是 pause / local-only / off 之一"
                f"（实际: {policy or '空'}）"
            )
        return policy

    raw_legacy = raw.get("auto_pause_on_anomaly")
    if raw_legacy is None:
        return POLICY_PAUSE
    if not isinstance(raw_legacy, bool):
        raise ConfigError("config.json 中 auto_pause_on_anomaly 必须是布尔值（true/false）")
    return POLICY_PAUSE if raw_legacy else POLICY_OFF


def config_from_raw(raw: Any) -> Config:
    """把已解析的 JSON 对象校验为 Config（load_config 与交互生成共用同一套规则）。"""
    if not isinstance(raw, dict):
        raise ConfigError("config.json 顶层必须是对象")

    backup_root_text = _text(raw.get("backup_root"))
    if not backup_root_text:
        raise ConfigError("config.json 缺少 backup_root")
    backup_root = Path(backup_root_text).expanduser()

    git_proxy = _text(raw.get("git_proxy"))

    raw_keep_days = raw.get("snapshot_keep_days")
    snapshot_keep_days = 0 if raw_keep_days is None else _parse_int(raw_keep_days, "snapshot_keep_days")
    if not _INT64_MIN <= snapshot_keep_days <= _INT64_MAX:
        raise ConfigError("config.json 中 snapshot_keep_days 不是有效整数")

    raw_ratio = raw.get("ref_drop_alert_ratio")
    ref_drop_alert_ratio = 0 if raw_ratio is None else _parse_int(raw_ratio, "ref_drop_alert_ratio")
    if not 0 <= ref_drop_alert_ratio <= 100:
        raise ConfigError("config.json 中 ref_drop_alert_ratio 必须是 0-100 的整数")

    raw_timeout = raw.get("git_timeout")
    git_timeout = 600 if raw_timeout is None else _parse_int(raw_timeout, "git_timeout")
    if git_timeout <= 0:
        raise ConfigError("config.json 中 git_timeout 必须是正整数（秒）")

    anomaly_policy = _parse_anomaly_policy(raw)

    return Config(
        backup_root=backup_root,
        git_proxy=git_proxy,
        snapshot_keep_days=snapshot_keep_days,
        ref_drop_alert_ratio=ref_drop_alert_ratio,
        git_timeout=git_timeout,
        repositories=_parse_repositories(raw.get("repositories")),
        anomaly_policy=anomaly_policy,
    )


def default_config_candidates() -> list[Path]:
    """未指定 -c/--config 时的查找顺序：./config.json，其次可执行入口同目录。"""
    candidates = [Path.cwd() / _CONFIG_FILE_NAME]
    entry_dir = _entry_dir()
    if entry_dir is not None:
        candidate = entry_dir / _CONFIG_FILE_NAME
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _entry_dir() -> Path | None:
    """可执行入口所在目录；无法判定时返回 None。"""
    argv0 = sys.argv[0] if sys.argv else ""
    if not argv0:
        return None
    try:
        entry = Path(argv0).expanduser().resolve()
    except OSError:
        return None
    return entry.parent if entry.is_file() else None


def resolve_config_path(explicit: str | None) -> Path:
    """按 -c/--config → ./config.json → 入口同目录 config.json 的顺序定位配置文件。

    都不存在时返回第一个候选路径，让报错信息指向最可能的位置。
    """
    if explicit:
        return Path(explicit).expanduser()
    candidates = default_config_candidates()
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]
