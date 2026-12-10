"""list 与 restore 主流程。

对本地镜像严格只读：只执行 for-each-ref / rev-parse / log / ls-tree / cat-file
以及"从镜像拉取到临时裸仓库"，不修改原镜像内的任何 ref 或对象。
"""

from __future__ import annotations

import logging
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from .config import Config, Repository
from .events import AnomalyEvent, latest_clean_run_id, read_events
from .git_ops import GitRunner, first_error
from .inspector import inspect_repository, report_inspection
from .pause import status_label

__all__ = ["CLEAN_ROUND_NOTE", "RestoreError", "run_list", "run_restore"]

CLEAN_ROUND_NOTE = "<- 异常前最后干净轮次"


class RestoreError(Exception):
    """查询或恢复失败（调用方以退出码 1 结束）。"""


@dataclass
class _Round:
    """一个保护轮次 refs/backup/<run_id>/ 的摘要。"""

    run_id: str
    branches: int = 0
    tags: int = 0
    default_head: str | None = None


def _collect_rounds(pairs: Iterable[tuple[str, str]]) -> dict[str, _Round]:
    """把 (objectname, refname) 列表按 refs/backup/<run_id>/ 归组。"""
    rounds: dict[str, _Round] = {}
    for obj, ref in pairs:
        parts = ref.split("/")
        if len(parts) < 4 or parts[0] != "refs" or parts[1] != "backup":
            continue
        run_id = parts[2]
        tail = "/".join(parts[3:])
        entry = rounds.setdefault(run_id, _Round(run_id))
        if tail == "default-head":
            entry.default_head = obj
        elif tail.startswith("heads/"):
            entry.branches += 1
        elif tail.startswith("tags/"):
            entry.tags += 1
    return rounds


def _local_rounds(git: GitRunner, mirror: Path) -> dict[str, _Round]:
    proc = git.local(["-C", str(mirror), "for-each-ref", "--format=%(objectname) %(refname)", "refs/backup"])
    if proc.returncode != 0:
        raise RestoreError(f"读取本地镜像 refs 失败（{first_error(proc)}）")
    pairs: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        obj, _, ref = line.strip().partition(" ")
        if obj and ref:
            pairs.append((obj, ref))
    return _collect_rounds(pairs)


def _offsite_rounds(git: GitRunner, url: str) -> dict[str, _Round]:
    proc = git.offsite(["ls-remote", url])
    if proc.returncode != 0:
        raise RestoreError(f"无法读取异地端 refs（{first_error(proc)}）")
    pairs: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2:
            pairs.append((fields[0], fields[1]))
    return _collect_rounds(pairs)


def _render_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    lines = ["  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)).rstrip()]
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)).rstrip())
    return "\n".join(lines)


def _describe_commit(git: GitRunner, repo_path: Path, sha: str) -> str:
    """`<short_hash> (<YYYY-MM-DD>) <subject>`；读取失败时退化为短哈希。"""
    proc = git.local(
        ["-C", str(repo_path), "log", "-1", "--format=%h%x1f%cd%x1f%s", "--date=short", sha]
    )
    if proc.returncode != 0:
        return sha[:7]
    parts = proc.stdout.rstrip("\n").split("\x1f")
    if len(parts) != 3:
        return sha[:7]
    short, date, subject = parts
    return f"{short} ({date}) {subject}".rstrip()


def _require_repo(config: Config, name: str) -> Repository:
    repo = config.find_repo(name)
    if repo is None:
        raise RestoreError(f"配置中不存在仓库: {name}")
    return repo


def _local_mirror(config: Config, repo: Repository) -> Path:
    mirror = config.backup_root / "repos" / f"{repo.name}.git"
    if not mirror.is_dir():
        raise RestoreError(f"本地镜像不存在: {mirror}（若本地盘已丢失，请使用 --from-offsite）")
    return mirror


def _print_summary(config: Config, git: GitRunner) -> None:
    rows: list[list[str]] = []
    for repo in config.repositories:
        mirror = config.backup_root / "repos" / f"{repo.name}.git"
        exists = mirror.is_dir()
        ids = sorted(_local_rounds(git, mirror)) if exists else []
        rows.append(
            [
                repo.name,
                "yes" if exists else "no",
                str(len(ids)),
                ids[-1] if ids else "-",
                repo.offsite_mirror_url or "-",
                status_label(config.backup_root, repo.name),
            ]
        )
    print(_render_table(["NAME", "LOCAL_EXISTS", "ROUNDS", "LATEST_RUN_ID", "OFFSITE", "STATUS"], rows))


def run_list(
    config: Config,
    *,
    repo_name: str | None,
    limit: int,
    from_offsite: bool,
    logger: logging.Logger,
) -> int:
    """列出保护轮次；不写 backup.log。"""
    git = GitRunner(config.git_proxy, config.git_timeout)

    if repo_name is None:
        _print_summary(config, git)
        return 0

    repo = _require_repo(config, repo_name)
    if from_offsite:
        if not repo.offsite_mirror_url:
            raise RestoreError(f"仓库 {repo.name} 未配置 offsite_mirror_url，无法使用 --from-offsite")
        rounds = _offsite_rounds(git, repo.offsite_mirror_url)
        # 异地模式只显示短哈希，不拉取提交信息
        heads = {
            run_id: (entry.default_head[:7] if entry.default_head else "-")
            for run_id, entry in rounds.items()
        }
    else:
        mirror = _local_mirror(config, repo)
        rounds = _local_rounds(git, mirror)
        heads = {
            run_id: (_describe_commit(git, mirror, entry.default_head) if entry.default_head else "-")
            for run_id, entry in rounds.items()
        }

    ordered = sorted(rounds.values(), key=lambda entry: entry.run_id, reverse=True)
    if limit > 0:
        ordered = ordered[:limit]

    if not ordered:
        print(f"{repo.name}: 未找到保护轮次")
        return 0

    events: list[AnomalyEvent] = []
    if not from_offsite:
        events = read_events(config.backup_root, repo.name)

    clean_ids = {event.clean_run_id for event in events if event.clean_run_id}
    rows = [
        [
            entry.run_id,
            str(entry.branches),
            str(entry.tags),
            heads[entry.run_id],
            CLEAN_ROUND_NOTE if entry.run_id in clean_ids else "",
        ]
        for entry in ordered
    ]
    _print_rounds_with_events(rows, ordered, events)
    return 0


def _print_rounds_with_events(
    rows: Sequence[Sequence[str]],
    ordered: Sequence[_Round],
    events: Sequence[AnomalyEvent],
) -> None:
    """按 run_id 倒序渲染轮次表，并把异常事件作为分界线穿插到对应位置。

    事件位置：比 ``event.run_id`` 更新的轮次之下、``event.clean_run_id`` 行之上。
    仅渲染时间上不早于当前窗口最旧 run_id 的事件，避免历史事件在底部堆积。
    """
    headers = ["RUN_ID", "BRANCHES", "TAGS", "DEFAULT_HEAD", "NOTE"]
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def format_row(cells: Sequence[str]) -> str:
        return "  ".join(cell.ljust(widths[index]) for index, cell in enumerate(cells)).rstrip()

    print(format_row(headers))

    if not ordered:
        return

    window_oldest = ordered[-1].run_id
    pending = sorted(
        (event for event in events if event.run_id and event.run_id >= window_oldest),
        key=lambda event: event.run_id,
        reverse=True,
    )
    printed = 0
    for row in rows:
        run_id = row[0]
        while printed < len(pending) and pending[printed].run_id > run_id:
            _print_event(pending[printed])
            printed += 1
        print(format_row(row))
    for event in pending[printed:]:
        _print_event(event)


def _print_event(event: AnomalyEvent) -> None:
    label = event.reason or "anomaly"
    detail = f" ({event.detail})" if event.detail else ""
    print(f"    >> [{event.display_time()}] ANOMALY: {label}{detail}")


def _preferred_branch(names: Sequence[str]) -> str:
    for candidate in ("main", "master"):
        if candidate in names:
            return candidate
    return sorted(names)[0]


def _pick_head_branch(git: GitRunner, repo_path: Path, default_head: str | None) -> str | None:
    """选出要设为 HEAD 的分支。

    有 default-head 哈希时只在该哈希指向的分支中挑选（main > master > 字母序首个）；
    没有 default-head 时退化为在现有分支中按同一优先级挑选，保证 worktree 可用。
    """
    proc = git.local(["-C", str(repo_path), "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads"])
    if proc.returncode != 0:
        return None

    heads: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        obj, _, ref = line.strip().partition(" ")
        if obj and ref.startswith("refs/heads/"):
            heads.append((obj, ref[len("refs/heads/") :]))
    if not heads:
        return None

    if default_head:
        matched = [branch for obj, branch in heads if obj == default_head]
        return _preferred_branch(matched) if matched else None
    return _preferred_branch([branch for _, branch in heads])


def run_restore(
    config: Config,
    *,
    repo_name: str,
    out: str,
    run_id: str | None,
    mode: str,
    from_offsite: bool,
    before_last_anomaly: bool = False,
    logger: logging.Logger,
) -> int:
    """把某个保护轮次恢复为裸仓库或可编辑工作区；不写 backup.log。"""
    git = GitRunner(config.git_proxy, config.git_timeout)
    repo = _require_repo(config, repo_name)

    if before_last_anomaly:
        if from_offsite:
            raise RestoreError("--before-last-anomaly 与 --from-offsite 不能同时使用（异地端没有本地事件记录）")
        if run_id:
            raise RestoreError("--before-last-anomaly 与 --run-id 不能同时使用")
        anomaly = latest_clean_run_id(read_events(config.backup_root, repo.name))
        if anomaly is None:
            raise RestoreError(
                f"仓库 {repo.name} 没有可用的异常事件记录（缺少 clean_run_id），无法定位异常前轮次"
            )
        event, run_id = anomaly
        print(f"命中异常事件: {event.display_time()}  {event.reason}")
        if event.detail:
            print(f"异常详情: {event.detail}")
        print(f"选定异常前最后干净轮次: {run_id}")

    dest = Path(out).expanduser()
    if dest.exists():
        if not dest.is_dir():
            raise RestoreError(f"输出目标 {dest} 已存在且不是目录")
        if any(dest.iterdir()):
            raise RestoreError(f"输出目标 {dest} 已存在且非空，拒绝覆盖")

    if from_offsite:
        if not repo.offsite_mirror_url:
            raise RestoreError(f"仓库 {repo.name} 未配置 offsite_mirror_url，无法使用 --from-offsite")
        source = repo.offsite_mirror_url
        rounds = _offsite_rounds(git, source)
    else:
        mirror = _local_mirror(config, repo)
        source = str(mirror)
        rounds = _local_rounds(git, mirror)

    if run_id:
        if run_id not in rounds:
            raise RestoreError(f"源中不存在保护轮次 {run_id}")
        target = run_id
    else:
        ids = sorted(rounds)
        target = ids[-1] if ids else None

    default_head = rounds[target].default_head if target else None

    with tempfile.TemporaryDirectory(prefix="safelyclone-restore-") as tmp:
        tmp_bare = Path(tmp) / "restore.git"
        init = git.local(["init", "--bare", str(tmp_bare)])
        if init.returncode != 0:
            raise RestoreError(f"无法创建临时裸仓库（{first_error(init)}）")

        if target:
            refspecs = [
                f"+refs/backup/{target}/heads/*:refs/heads/*",
                f"+refs/backup/{target}/tags/*:refs/tags/*",
            ]
        else:
            refspecs = ["+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"]

        # --no-tags：禁用 git 默认的 tag 自动跟随。否则它会额外注入
        # refs/tags/*:refs/tags/*，与上面的显式 refspec 争抢同一目标 ref
        # （报 "Cannot fetch both ..." 并可能挂起），还会把源端当前 tag
        # 而不是本轮保护 tag 拉进恢复结果。
        fetch_args = ["-C", str(tmp_bare), "fetch", "--no-tags", source, *refspecs]
        fetch = git.offsite(fetch_args) if from_offsite else git.local(fetch_args)
        if fetch.returncode != 0:
            raise RestoreError(f"从 {source} 拉取失败（{first_error(fetch)}）")

        branch = _pick_head_branch(git, tmp_bare, default_head)
        if branch:
            git.local(["-C", str(tmp_bare), "symbolic-ref", "HEAD", f"refs/heads/{branch}"])

        dest.parent.mkdir(parents=True, exist_ok=True)
        if mode == "bare":
            try:
                if dest.exists():
                    shutil.copytree(tmp_bare, dest, dirs_exist_ok=True)
                else:
                    shutil.move(str(tmp_bare), str(dest))
            except (OSError, shutil.Error) as exc:
                raise RestoreError(f"无法输出裸仓库到 {dest}: {exc}") from exc
        else:
            clone = git.local(["clone", str(tmp_bare), str(dest)])
            if clone.returncode != 0:
                raise RestoreError(f"无法克隆到 {dest}（{first_error(clone)}）")
            # 清理指向临时目录的 origin，避免残留无效本地路径
            git.local(["-C", str(dest), "remote", "remove", "origin"])

    if mode == "bare":
        print(f"已恢复裸仓库: {dest}")
        print(f"推送提示: git -C {dest} push --mirror <new_url>")
    else:
        print(f"已恢复工作区: {dest}")

    report_inspection(inspect_repository(git, dest), logger, f"恢复出的仓库 {dest}: ")
    return 0
