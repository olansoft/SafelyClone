"""交互式配置创建与管理（``safelyclone init`` / ``safelyclone add``）。

默认交互式：逐项提示、非法输入打印具体错误并重新提示当前项，不中断流程。
所有字段校验复用 ``config.py`` 的同一套规则（``config_from_raw``），确保交互
生成与手动编写的 ``config.json`` 一致。写入一律走同目录临时文件 + ``os.replace``
的原子写入（UTF-8、无 BOM、``indent=2``、``ensure_ascii=False``、末尾 LF）。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Callable

from .config import ANOMALY_POLICIES, POLICY_OFF, POLICY_PAUSE, ConfigError, config_from_raw, derive_repo_name

__all__ = ["atomic_write_json", "run_add", "run_init"]

_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1

_YES = {"y", "yes", "true", "是", "确认"}
_NO = {"n", "no", "false", "否", "取消"}


class _Prompter:
    """对 input/print 的薄封装；默认在调用时解析内置函数，便于测试模拟 stdin。"""

    def __init__(
        self,
        input_fn: Callable[[str], str] | None = None,
        print_fn: Callable[..., None] | None = None,
    ) -> None:
        self._input = input_fn if input_fn is not None else input
        self._print = print_fn if print_fn is not None else print

    def ask(self, prompt: str) -> str:
        return self._input(prompt)

    def say(self, message: str = "") -> None:
        self._print(message)

    def error(self, message: str) -> None:
        self._print(f"错误: {message}", file=sys.stderr)


def atomic_write_json(path: Path, data: object) -> None:
    """把 JSON 原子写入 path：同目录临时文件写完后 os.replace 替换目标。"""
    path = Path(path)
    parent = path.parent if str(path.parent) else Path(".")
    parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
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


# ---------- 交互提示与校验循环 ----------


def _ask_required(prompter: _Prompter, prompt: str, field: str) -> str:
    while True:
        value = prompter.ask(prompt).strip()
        if value:
            return value
        prompter.say(f"错误: {field} 不能为空，请重新输入")


def _ask_optional(prompter: _Prompter, prompt: str) -> str:
    return prompter.ask(prompt).strip()


def _check_int_range(value: int, field: str) -> None:
    if field == "snapshot_keep_days":
        if not _INT64_MIN <= value <= _INT64_MAX:
            raise ValueError("snapshot_keep_days 必须是 64 位整数")
    elif field == "ref_drop_alert_ratio":
        if not 0 <= value <= 100:
            raise ValueError("ref_drop_alert_ratio 必须是 0-100 的整数")
    elif field == "git_timeout":
        if value <= 0:
            raise ValueError("git_timeout 必须是正整数（秒）")


def _ask_int(prompter: _Prompter, prompt: str, default: int, field: str) -> int:
    while True:
        raw = prompter.ask(prompt).strip()
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            prompter.say(f"错误: {field} 不是有效整数（实际输入: {raw}），请重新输入")
            continue
        try:
            _check_int_range(value, field)
        except ValueError as exc:
            prompter.say(f"错误: {exc}（实际输入: {raw}），请重新输入")
            continue
        return value


def _ask_yes_no(prompter: _Prompter, prompt: str, default: bool) -> bool:
    while True:
        raw = prompter.ask(prompt).strip().lower()
        if not raw:
            return default
        if raw in _YES:
            return True
        if raw in _NO:
            return False
        prompter.say("错误: 请输入 y 或 n")


def _ask_policy(prompter: _Prompter, default: str = POLICY_PAUSE) -> str:
    prompt = "异常处理策略 anomaly_policy [pause/local-only/off] (默认 pause): "
    while True:
        raw = prompter.ask(prompt).strip()
        if not raw:
            return default
        if raw in ANOMALY_POLICIES:
            return raw
        prompter.say(
            f"错误: anomaly_policy 必须是 pause / local-only / off 之一（实际输入: {raw}），请重新输入"
        )


def _ask_repo_name(prompter: _Prompter, url: str, taken: set[str]) -> str:
    derived = derive_repo_name(url)
    prompt = f"仓库 name（默认 {derived}）: " if derived else "仓库 name（必填）: "
    while True:
        raw = prompter.ask(prompt).strip()
        name = raw or derived
        if not name:
            prompter.say("错误: name 不能为空，请重新输入")
            continue
        if name in taken:
            prompter.say(f"错误: 仓库 name 重复: {name}，请重新输入 name")
            continue
        return name


def _repo_dict(name: str, url: str, offsite: str) -> dict[str, str]:
    return {"name": name, "url": url, "offsite_mirror_url": offsite}


def _collect_repo_interactive(prompter: _Prompter, taken: set[str]) -> dict[str, str]:
    url = _ask_required(prompter, "仓库 url（必填）: ", "url")
    name = _ask_repo_name(prompter, url, taken)
    offsite = _ask_optional(prompter, "offsite_mirror_url（可选，回车跳过）: ")
    return _repo_dict(name, url, offsite)


def _collect_interactive(prompter: _Prompter) -> dict[str, object]:
    backup_root = _ask_required(prompter, "backup_root（必填，支持 ~）: ", "backup_root")
    git_proxy = _ask_optional(prompter, "git_proxy（可选，回车跳过）: ")
    snapshot_keep_days = _ask_int(
        prompter, "snapshot_keep_days（默认 30，0 表示不自动清理）: ", 30, "snapshot_keep_days"
    )
    ref_drop_alert_ratio = _ask_int(
        prompter, "ref_drop_alert_ratio（默认 50，0 表示关闭）: ", 50, "ref_drop_alert_ratio"
    )
    git_timeout = _ask_int(prompter, "git_timeout（默认 600，正整数秒）: ", 600, "git_timeout")
    anomaly_policy = _ask_policy(prompter)

    repositories: list[dict[str, str]] = []
    taken: set[str] = set()
    while True:
        repo = _collect_repo_interactive(prompter, taken)
        repositories.append(repo)
        taken.add(repo["name"])
        if not _ask_yes_no(prompter, "是否继续添加下一个仓库？[y/N] ", False):
            break

    return {
        "backup_root": backup_root,
        "git_proxy": git_proxy,
        "snapshot_keep_days": snapshot_keep_days,
        "ref_drop_alert_ratio": ref_drop_alert_ratio,
        "git_timeout": git_timeout,
        "anomaly_policy": anomaly_policy,
        "repositories": repositories,
    }


# ---------- 非交互参数解析 ----------


def _parse_optional_int(raw: str | None, default: int, field: str) -> int:
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
        _check_int_range(value, field)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    return value


def _parse_repo_arg(item: str) -> dict[str, str]:
    if "=" not in item:
        raise ConfigError(f"--repo 格式应为 NAME=URL[|OFFSITE_URL]: {item}")
    name, _, rest = item.partition("=")
    url, sep, offsite = rest.partition("|")
    name, url, offsite = name.strip(), url.strip(), (offsite.strip() if sep else "")
    if not name or not url:
        raise ConfigError(f"--repo 必须包含非空 NAME 与 URL: {item}")
    return _repo_dict(name, url, offsite)


def _resolve_policy(anomaly_policy: str | None, no_auto_pause: bool) -> str:
    """--anomaly-policy 优先；兼容别名 --no-auto-pause 等价于 --anomaly-policy off。"""
    if anomaly_policy is not None and str(anomaly_policy).strip():
        policy = str(anomaly_policy).strip()
        if policy not in ANOMALY_POLICIES:
            raise ConfigError(
                f"--anomaly-policy 必须是 pause / local-only / off 之一（实际: {policy}）"
            )
        return policy
    return POLICY_OFF if no_auto_pause else POLICY_PAUSE


def _build_non_interactive(
    *,
    backup_root: str | None,
    git_proxy: str | None,
    snapshot_keep_days: str | None,
    ref_drop_alert_ratio: str | None,
    git_timeout: str | None,
    anomaly_policy: str | None = None,
    no_auto_pause: bool = False,
    repos_arg: list[str] | None,
) -> dict[str, object]:
    if backup_root is None or not str(backup_root).strip():
        raise ConfigError("非交互模式缺少必填项 --backup-root")
    if not repos_arg:
        raise ConfigError("非交互模式缺少必填项 --repo（至少需要一个仓库 NAME=URL）")
    return {
        "backup_root": str(backup_root).strip(),
        "git_proxy": (git_proxy or "").strip(),
        "snapshot_keep_days": _parse_optional_int(snapshot_keep_days, 30, "snapshot_keep_days"),
        "ref_drop_alert_ratio": _parse_optional_int(ref_drop_alert_ratio, 50, "ref_drop_alert_ratio"),
        "git_timeout": _parse_optional_int(git_timeout, 600, "git_timeout"),
        "anomaly_policy": _resolve_policy(anomaly_policy, no_auto_pause),
        "repositories": [_parse_repo_arg(item) for item in repos_arg],
    }


# ---------- init ----------


def run_init(
    target: Path,
    *,
    non_interactive: bool = False,
    force: bool = False,
    backup_root: str | None = None,
    git_proxy: str | None = None,
    snapshot_keep_days: str | None = None,
    ref_drop_alert_ratio: str | None = None,
    git_timeout: str | None = None,
    anomaly_policy: str | None = None,
    no_auto_pause: bool = False,
    repos_arg: list[str] | None = None,
    input_fn: Callable[[str], str] | None = None,
    print_fn: Callable[..., None] | None = None,
) -> int:
    """生成新的 config.json；交互取消/确认拒绝返回 0，出错返回 1。"""
    prompter = _Prompter(input_fn, print_fn)
    target = Path(target)

    if target.is_dir():
        prompter.error(f"目标路径是目录，不是配置文件: {target}")
        return 1

    if target.exists():
        if force:
            pass
        elif non_interactive:
            prompter.error(f"配置文件已存在: {target}（如需覆盖请添加 --force）")
            return 1
        else:
            try:
                overwrite = _ask_yes_no(prompter, f"配置文件 {target} 已存在，是否覆盖？[y/N] ", False)
            except (KeyboardInterrupt, EOFError):
                prompter.error("已取消，未写入任何文件")
                return 1
            if not overwrite:
                prompter.say("已取消，未修改现有配置文件。")
                return 0

    if non_interactive:
        try:
            data = _build_non_interactive(
                backup_root=backup_root,
                git_proxy=git_proxy,
                snapshot_keep_days=snapshot_keep_days,
                ref_drop_alert_ratio=ref_drop_alert_ratio,
                git_timeout=git_timeout,
                anomaly_policy=anomaly_policy,
                no_auto_pause=no_auto_pause,
                repos_arg=repos_arg,
            )
            config_from_raw(data)
        except ConfigError as exc:
            prompter.error(str(exc))
            return 1
    else:
        try:
            data = _collect_interactive(prompter)
        except (KeyboardInterrupt, EOFError):
            prompter.error("已取消，未写入任何文件")
            return 1
        try:
            config_from_raw(data)
        except ConfigError as exc:  # 交互逐项已校验，兜底防御
            prompter.error(str(exc))
            return 1
        prompter.say(json.dumps(data, ensure_ascii=False, indent=2))
        try:
            confirmed = _ask_yes_no(prompter, f"确认写入 {target}？[Y/n] ", True)
        except (KeyboardInterrupt, EOFError):
            prompter.error("已取消，未写入任何文件")
            return 1
        if not confirmed:
            prompter.say("已取消，未写入配置文件。")
            return 0

    try:
        atomic_write_json(target, data)
    except OSError as exc:
        prompter.error(f"无法写入配置文件 {target}: {exc}")
        return 1
    prompter.say(f"已写入配置文件: {target}")
    return 0


# ---------- add ----------


def _validate_new_repo(
    name: str, url: str, offsite: str, taken: set[str], prompter: _Prompter
) -> dict[str, str] | None:
    if not url:
        prompter.error("url 不能为空")
        return None
    if not name:
        prompter.error("name 不能为空（无法从 url 推导仓库名）")
        return None
    if name in taken:
        prompter.error(f"仓库 name 重复: {name}")
        return None
    return _repo_dict(name, url, offsite)


def run_add(
    config_path: Path,
    *,
    url: str | None = None,
    name: str | None = None,
    offsite: str | None = None,
    non_interactive: bool = False,
    input_fn: Callable[[str], str] | None = None,
    print_fn: Callable[..., None] | None = None,
) -> int:
    """向已有 config.json 追加单个仓库；同时提供 --url 时走非交互模式。"""
    prompter = _Prompter(input_fn, print_fn)
    path = Path(config_path)

    if not path.is_file():
        prompter.error(f"配置文件不存在: {path}，请先执行 safelyclone init")
        return 1

    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        prompter.error(f"无法读取配置文件 {path}: {exc}")
        return 1
    except ValueError as exc:
        prompter.error(f"解析 config.json 失败: {exc}")
        return 1
    if not isinstance(raw, dict):
        prompter.error("config.json 顶层必须是对象")
        return 1

    try:
        existing = config_from_raw(raw)
    except ConfigError as exc:
        prompter.error(str(exc))
        return 1
    taken = {repo.name for repo in existing.repositories}

    new_repo: dict[str, str] | None
    if url is not None or non_interactive:
        url_text = (url or "").strip()
        name_text = (name.strip() if name and name.strip() else derive_repo_name(url_text))
        new_repo = _validate_new_repo(name_text, url_text, (offsite or "").strip(), taken, prompter)
        if new_repo is None:
            return 1
    else:
        try:
            url_text = _ask_required(prompter, "仓库 url（必填）: ", "url")
            name_text = _ask_repo_name(prompter, url_text, taken)
            offsite_text = _ask_optional(prompter, "offsite_mirror_url（可选，回车跳过）: ")
        except (KeyboardInterrupt, EOFError):
            prompter.error("已取消，未写入任何文件")
            return 1
        new_repo = _repo_dict(name_text, url_text, offsite_text)
        prompter.say(json.dumps(new_repo, ensure_ascii=False, indent=2))
        try:
            confirmed = _ask_yes_no(prompter, f"确认写入 {path}？[Y/n] ", True)
        except EOFError:
            # add 的确认行在脚本化 stdin 中可能未提供；按默认 Y 处理
            confirmed = True
        except KeyboardInterrupt:
            prompter.error("已取消，未写入任何文件")
            return 1
        if not confirmed:
            prompter.say("已取消，未写入配置文件。")
            return 0

    repositories = list(raw.get("repositories") or [])
    repositories.append(new_repo)
    new_raw = dict(raw)
    new_raw["repositories"] = repositories
    try:
        config_from_raw(new_raw)
    except ConfigError as exc:
        prompter.error(str(exc))
        return 1

    try:
        atomic_write_json(path, new_raw)
    except OSError as exc:
        prompter.error(f"无法写入配置文件 {path}: {exc}")
        return 1
    prompter.say(f"已添加仓库: {new_repo['name']}")
    return 0

