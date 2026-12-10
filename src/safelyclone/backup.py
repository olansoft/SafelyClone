"""备份主流程。

严格按以下顺序执行，单仓库出错记 ERROR、置 had_errors 并继续处理下一个仓库：
目录与日志初始化 → 运行锁 → 清理过期快照 → 逐仓库（首次 mirror → 固定保护 refs
（含去重）→ fetch → 源端骤减/清空探测 → 空仓库检查 → 子模块/LFS 检测 → snapshot →
git fsck → 异地镜像同步（带防呆护栏））→ 汇总退出。
"""

from __future__ import annotations

import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

from .config import POLICY_LOCAL_ONLY, POLICY_PAUSE, Config, Repository
from .events import (
    EVENT_FORCED_UPDATE,
    EVENT_REF_DROP,
    EVENT_UPSTREAM_EMPTY,
    append_event,
)
from .git_ops import GitError, GitRunner, first_error, iter_lines
from .inspector import inspect_repository, report_inspection
from .lock import LockError, RunLock
from .pause import (
    REASON_REF_DROP,
    REASON_UPSTREAM_EMPTY,
    SCOPE_ALL,
    mark_offsite_paused,
    read_pause,
    write_pause,
)

__all__ = ["LOG_FILE_NAME", "UPSTREAM_STATE_FILE", "new_run_id", "run_backup", "save_protected_refs"]

UPSTREAM_STATE_FILE = "safelyclone-upstream-refs.txt"
LOG_FILE_NAME = "backup.log"

_START = "========== Backup Start =========="
_FINISHED = "========== Backup Finished =========="
_FINISHED_WITH_ERRORS = "========== Backup Finished With Errors =========="


def new_run_id(now: datetime | None = None) -> str:
    """run_id 格式：YYYYMMDD-HHMMSS-mmm（本地时间，毫秒 3 位补零）。"""
    moment = now or datetime.now()
    return moment.strftime("%Y%m%d-%H%M%S-") + f"{moment.microsecond // 1000:03d}"


def run_backup(
    config: Config,
    *,
    repo_names: Sequence[str] | None = None,
    logger_factory: Callable[[Path], logging.Logger],
) -> int:
    """执行整轮备份，返回退出码（0 成功 / 1 存在错误）。"""
    backup_root = config.backup_root
    repos_dir = backup_root / "repos"
    snapshots_dir = backup_root / "snapshots"
    logs_dir = backup_root / "logs"
    state_dir = backup_root / "state"

    try:
        for directory in (repos_dir, snapshots_dir, logs_dir, state_dir):
            directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"错误: 无法创建备份目录 {backup_root}: {exc}", file=sys.stderr)
        return 1

    logger = logger_factory(logs_dir / LOG_FILE_NAME)

    try:
        with RunLock(backup_root, logger):
            logger.info(_START)
            _cleanup_expired_snapshots(snapshots_dir, config.snapshot_keep_days, logger)

            git = GitRunner(config.git_proxy, config.git_timeout)
            had_errors = False
            for repo in _select_repositories(config, repo_names):
                if not _backup_repository(config, repo, git, logger, repos_dir, snapshots_dir):
                    had_errors = True

            if had_errors:
                logger.info(_FINISHED_WITH_ERRORS)
                return 1
            logger.info(_FINISHED)
            return 0
    except LockError:
        logger.info(_FINISHED_WITH_ERRORS)
        return 1
    except GitError as exc:
        logger.error("git 不可用: %s", exc)
        logger.info(_FINISHED_WITH_ERRORS)
        return 1


def _select_repositories(config: Config, repo_names: Sequence[str] | None) -> list[Repository]:
    if not repo_names:
        return list(config.repositories)
    wanted: list[str] = []
    for name in repo_names:
        if name not in wanted:
            wanted.append(name)
    selected = [config.find_repo(name) for name in wanted]
    return [repo for repo in selected if repo is not None]


def _cleanup_expired_snapshots(snapshots_dir: Path, keep_days: int, logger: logging.Logger) -> None:
    """删除 mtime 早于 now - keep_days 天的 snapshots/*.txt；失败只记 WARNING。"""
    if keep_days <= 0:
        return

    threshold = time.time() - keep_days * 86400
    try:
        candidates = sorted(
            path for path in snapshots_dir.iterdir() if path.is_file() and path.suffix == ".txt"
        )
    except OSError as exc:
        logger.warning("清理旧 snapshot 失败: 无法扫描 %s: %s", snapshots_dir, exc)
        return

    for snapshot in candidates:
        try:
            mtime = snapshot.stat().st_mtime
        except OSError as exc:
            logger.warning("清理旧 snapshot 失败: 无法读取 %s: %s", snapshot.name, exc)
            continue
        if mtime >= threshold:
            continue
        try:
            snapshot.unlink()
            logger.info("删除旧 snapshot: %s", snapshot.name)
        except OSError as exc:
            logger.warning("清理旧 snapshot 失败: 无法删除 %s: %s", snapshot.name, exc)


def _backup_repository(
    config: Config,
    repo: Repository,
    git: GitRunner,
    logger: logging.Logger,
    repos_dir: Path,
    snapshots_dir: Path,
) -> bool:
    """备份单个仓库；返回 False 表示该仓库出现 ERROR。"""
    name = repo.name
    url = repo.url
    repo_path = repos_dir / f"{name}.git"
    run_id = new_run_id()

    # 全暂停仓库：跳过全部 Git 操作；属预期状态，不置 had_errors。
    # scope="offsite"（local-only）仍走完整本地流程，只在异地推送阶段跳过。
    pause_info = read_pause(config.backup_root, name)
    if pause_info is not None and not pause_info.is_offsite_only:
        logger.warning(
            "%s : 仓库处于暂停状态（原因: %s, 时间: %s, 详情: %s），跳过本次备份；"
            "确认无误后请执行 safelyclone resume %s",
            name,
            pause_info.reason,
            pause_info.paused_at,
            pause_info.detail,
            name,
        )
        return True
    offsite_paused = pause_info is not None and pause_info.is_offsite_only

    logger.info("")
    logger.info("========== %s ==========", name)
    logger.info("Remote: %s", url)
    if git.git_proxy:
        logger.info("Proxy: %s（经 insteadOf 临时重写，origin 保持原始 URL）", git.git_proxy)

    # 首次 mirror
    if not repo_path.exists():
        logger.info("创建 mirror")
        try:
            proc = git.source(["clone", "--mirror", url, str(repo_path)], url)
        except GitError as exc:
            logger.error("%s : clone 失败：%s", name, exc)
            return False
        if proc.returncode != 0:
            logger.error("%s : clone 失败（%s）", name, first_error(proc))
            return False

    # 固定本次 fetch 前的所有分支与 tag（去重：与最新保护轮次完全一致则跳过）
    saved = save_protected_refs(git, repo_path, run_id, logger, name)
    if saved is None:
        return False
    saved_count, clean_run_id = saved
    last_round = None if saved_count else clean_run_id

    # 拉取更新（不加 --prune，本地 refs 只增不减）；LC_ALL=C 保证 forced update 可解析
    logger.info("fetch 开始")
    try:
        proc = git.source(["-C", str(repo_path), "fetch", "--all"], url, c_locale=True)
    except GitError as exc:
        logger.error("%s : fetch 失败：%s", name, exc)
        return False
    if proc.returncode != 0:
        logger.error("%s : fetch 失败（%s）", name, first_error(proc))
        return False
    logger.info("fetch 完成")

    # 强推改写只记录事件与 WARNING，不触发 anomaly_policy、不置 had_errors
    forced_refs = _parse_forced_updates(proc.stderr)
    if forced_refs:
        detail = f"上游强推改写（forced update）：{' '.join(forced_refs)}"
        logger.warning("%s : 检测到上游强推改写（forced update）：%s", name, " ".join(forced_refs))
        _record_event(
            config,
            name,
            run_id=run_id,
            clean_run_id=clean_run_id,
            reason=EVENT_FORCED_UPDATE,
            detail=detail,
            logger=logger,
        )

    if saved_count == 0 and not _pin_after_fetch(git, repo_path, run_id, last_round, logger, name):
        return False

    # 源仓库状态探测（清空拦截 / 骤减告警）
    probe_error, stop, skip_offsite = _probe_upstream(
        config, repo, git, repo_path, logger, run_id, clean_run_id
    )
    had_error = probe_error
    if stop:
        return not had_error

    # 空仓库检查：本地没有任何分支和 tag
    refs_now = _read_refs(git, repo_path, logger, name)
    if refs_now is None:
        return False
    if not refs_now:
        logger.warning("%s : 源仓库没有任何分支和 tag，跳过 snapshot、fsck 与异地推送", name)
        return not had_error

    # 子模块与 LFS 只读检测（不影响退出码）
    report_inspection(inspect_repository(git, repo_path), logger, f"{name} : ")

    # refs snapshot
    try:
        proc = git.local(["-C", str(repo_path), "show-ref"])
    except GitError as exc:
        logger.error("%s : 生成 refs snapshot 失败：%s", name, exc)
        return False
    if proc.returncode != 0:
        logger.error("%s : 生成 refs snapshot 失败（%s）", name, first_error(proc))
        return False
    snapshot_path = snapshots_dir / f"{name}-{run_id}.txt"
    try:
        snapshot_path.write_text(proc.stdout, encoding="utf-8", newline="\n")
    except OSError as exc:
        logger.error("%s : 无法写入 snapshot %s: %s", name, snapshot_path, exc)
        return False
    logger.info("保存 snapshot: %s", snapshot_path)

    # 完整性校验
    logger.info("运行 git fsck")
    try:
        proc = git.local(["-C", str(repo_path), "fsck", "--full"], merge_stderr=True)
    except GitError as exc:
        logger.error("%s : git fsck 执行失败：%s", name, exc)
        return False
    for line in iter_lines(proc.stdout):
        logger.info("fsck: %s", line)
    if proc.returncode != 0:
        logger.error("%s : git fsck 异常（Git 退出码: %s）", name, proc.returncode)
        return False
    logger.info("fsck 正常")

    # 异地镜像同步（带防呆护栏）
    # skip_offsite：本轮探测到异常并已切到 pause / local-only（探测阶段已记 WARNING）
    # offsite_paused：仓库已处于 local-only 状态（此前记录的 scope=offsite）
    if not skip_offsite:
        if offsite_paused:
            logger.warning(
                "%s : 仓库处于 local-only 状态（原因: %s, 时间: %s），已跳过异地推送；"
                "确认无误后请执行 safelyclone resume %s",
                name,
                pause_info.reason if pause_info else "",
                pause_info.paused_at if pause_info else "",
                name,
            )
        elif not repo.offsite_mirror_url:
            logger.warning("未配置 offsite_mirror_url，已跳过异地副本")
        elif not _sync_offsite(repo, git, repo_path, logger):
            return False

    logger.info("%s 完成", name)
    return not had_error


def save_protected_refs(
    git: GitRunner,
    repo_path: Path,
    run_id: str,
    logger: logging.Logger,
    name: str,
) -> tuple[int, str | None] | None:
    """固定 fetch 前的 refs，并给出可作恢复锚点的干净轮次。

    返回 ``(saved_count, effective_clean_run_id)``：

    - 本轮新建了 ``refs/backup/<run_id>/`` → ``(n, run_id)``；
    - 因与最新轮次完全一致而跳过 → ``(0, matched_last_run_id)``；
    - 仓库此前尚无任何分支/tag → ``(0, None)``。

    固定失败时返回 None（调用方记 ERROR 并结束该仓库）。
    """
    refs = _read_refs(git, repo_path, logger, name)
    if refs is None:
        return None
    current_map = _ref_map(refs)
    head_object = _read_head_object(git, repo_path, logger, name)

    round_ids = _backup_round_ids(git, repo_path)
    last_id = round_ids[-1] if round_ids else None

    if last_id is not None:
        last_round = _read_round(git, repo_path, last_id)
        if last_round is not None and last_round == (current_map, head_object):
            logger.info(
                "%s : 当前 refs 与最新保护轮次 refs/backup/%s 完全一致，跳过写入新轮次",
                name,
                last_id,
            )
            return 0, last_id

    if not _write_round(git, repo_path, run_id, current_map, head_object, logger, name):
        return None
    if not current_map:
        return 0, None
    logger.info("已固定 %d 个分支/tag ref: refs/backup/%s", len(current_map), run_id)
    return len(current_map), run_id


def _pin_after_fetch(
    git: GitRunner,
    repo_path: Path,
    run_id: str,
    last_id: str | None,
    logger: logging.Logger,
    name: str,
) -> bool:
    """fetch 前因与最新轮次一致而跳过写入时，fetch 后若 refs 已变化则补写本轮。

    本轮 run_id 尚未写入任何 ref，因此不会覆盖 fetch 前的保护状态；目的是让上游
    新增的提交在当轮就得到保护，而不必等到下一次运行。
    """
    if run_id in _backup_round_ids(git, repo_path):
        logger.warning("%s : 保护轮次 refs/backup/%s 已存在，跳过补写", name, run_id)
        return True

    refs = _read_refs(git, repo_path, logger, name)
    if refs is None:
        return True  # 读取失败交由后续空仓库检查记 ERROR
    current_map = _ref_map(refs)
    head_object = _read_head_object(git, repo_path, logger, name)

    if last_id is not None:
        last_round = _read_round(git, repo_path, last_id)
        if last_round is not None and last_round == (current_map, head_object):
            return True

    if not _write_round(git, repo_path, run_id, current_map, head_object, logger, name):
        return False
    logger.info(
        "%s : fetch 后 refs 已变化，补写保护轮次 refs/backup/%s（已固定 %d 个分支/tag ref）",
        name,
        run_id,
        len(current_map),
    )
    return True


def _write_round(
    git: GitRunner,
    repo_path: Path,
    run_id: str,
    ref_map: dict[str, str],
    head_object: str | None,
    logger: logging.Logger,
    name: str,
) -> bool:
    """用 git update-ref --stdin 批量写入 refs/backup/<run_id>/…。"""
    lines = [f"update refs/backup/{run_id}/{tail} {obj}" for tail, obj in sorted(ref_map.items())]
    if head_object:
        lines.append(f"update refs/backup/{run_id}/default-head {head_object}")
    if not lines:
        logger.info("%s : 当前没有可固定的分支/tag ref，跳过写入保护轮次", name)
        return True

    payload = "".join(f"{line}\n" for line in lines)
    try:
        proc = git.local(["-C", str(repo_path), "update-ref", "--stdin"], input_text=payload)
    except GitError as exc:
        logger.error("%s : 固定保护 refs 失败：%s", name, exc)
        return False
    if proc.returncode != 0:
        logger.error("%s : 固定保护 refs 失败（%s）", name, first_error(proc))
        return False
    return True


def _read_refs(
    git: GitRunner,
    repo_path: Path,
    logger: logging.Logger,
    name: str,
) -> list[tuple[str, str]] | None:
    """读取 refs/heads 与 refs/tags 的 (objectname, refname) 列表。"""
    try:
        proc = git.local(
            ["-C", str(repo_path), "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/tags"]
        )
    except GitError as exc:
        logger.error("%s : 读取当前 refs 失败：%s", name, exc)
        return None
    if proc.returncode != 0:
        logger.error("%s : 读取当前 refs 失败（%s）", name, first_error(proc))
        return None

    refs: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        obj, _, ref = line.strip().partition(" ")
        if not obj or not ref:
            logger.error("%s : 无法解析 ref: %s", name, line)
            return None
        refs.append((obj, ref))
    return refs


def _ref_map(refs: Sequence[tuple[str, str]]) -> dict[str, str]:
    """把 refs/heads/main 形式的 refname 映射为 heads/main → objectname。"""
    mapping: dict[str, str] = {}
    for obj, ref in refs:
        tail = ref[len("refs/") :] if ref.startswith("refs/") else ref
        mapping[tail] = obj
    return mapping


def _read_head_object(git: GitRunner, repo_path: Path, logger: logging.Logger, name: str) -> str | None:
    try:
        proc = git.local(["-C", str(repo_path), "rev-parse", "--verify", "HEAD"])
    except GitError:
        proc = None
    if proc is None or proc.returncode != 0:
        logger.warning("%s : 当前 mirror 没有可解析的 HEAD", name)
        return None
    return proc.stdout.strip() or None


def _backup_round_ids(git: GitRunner, repo_path: Path) -> list[str]:
    """本地 refs/backup/<id> 的轮次 id 集合（升序）。"""
    try:
        proc = git.local(["-C", str(repo_path), "for-each-ref", "--format=%(refname)", "refs/backup"])
    except GitError:
        return []
    if proc.returncode != 0:
        return []
    ids = {
        parts[2]
        for parts in (ref.strip().split("/") for ref in proc.stdout.splitlines())
        if len(parts) >= 3 and parts[0] == "refs" and parts[1] == "backup"
    }
    return sorted(ids)


def _read_round(git: GitRunner, repo_path: Path, run_id: str) -> tuple[dict[str, str], str | None] | None:
    """读取某一保护轮次的 (heads/tags 映射, default-head)；失败返回 None。"""
    try:
        proc = git.local(
            ["-C", str(repo_path), "for-each-ref", "--format=%(objectname) %(refname)", f"refs/backup/{run_id}"]
        )
    except GitError:
        return None
    if proc.returncode != 0:
        return None

    prefix = f"refs/backup/{run_id}/"
    mapping: dict[str, str] = {}
    default_head: str | None = None
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        obj, _, ref = line.strip().partition(" ")
        if not ref.startswith(prefix):
            continue
        tail = ref[len(prefix) :]
        if tail == "default-head":
            default_head = obj
        else:
            mapping[tail] = obj
    return mapping, default_head


def _probe_upstream(
    config: Config,
    repo: Repository,
    git: GitRunner,
    repo_path: Path,
    logger: logging.Logger,
    run_id: str,
    clean_run_id: str | None,
) -> tuple[bool, bool, bool]:
    """探测源仓库 refs 数量变化，并按 ``anomaly_policy`` 处理异常。

    返回 (是否记 ERROR, 是否跳过该仓库后续步骤, 是否跳过本轮异地推送)。
    fetch 不传播上游删除，本地 mirror 的 refs 只增不减，因此每轮用 ls-remote
    直接探测源仓库并与上一轮状态文件比较。检测到异常时总会写入一条事件到
    ``state/<name>.events.jsonl``，锚定本轮 fetch 前的干净轮次。
    """
    name = repo.name
    url = repo.url
    state_file = repo_path / UPSTREAM_STATE_FILE
    policy = config.anomaly_policy

    upstream_output = ""
    upstream_count = -1
    try:
        proc = git.source(["ls-remote", url], url)
        if proc.returncode == 0:
            upstream_output = proc.stdout
            upstream_count = _count_nonempty(upstream_output)
        else:
            logger.warning("%s : 无法读取源仓库 refs（ls-remote 失败：%s），本轮跳过骤减检查", name, first_error(proc))
    except GitError as exc:
        logger.warning("%s : 无法读取源仓库 refs（ls-remote 失败：%s），本轮跳过骤减检查", name, exc)

    baseline_count, baseline_names = _read_upstream_state(state_file)

    # 源仓库被清空：上一轮还有 refs，本轮为 0。跳过后续步骤，避免把"空"同步出去。
    if upstream_count == 0 and baseline_count > 0:
        detail = f"源仓库 refs 数量骤减（上一轮 {baseline_count} 个，本轮 0 个）"
        logger.error(
            "%s : 源仓库 refs 数量骤减（上一轮 %d 个，本轮 0 个），源仓库可能已被清空；"
            "跳过 snapshot、fsck 与异地推送",
            name,
            baseline_count,
        )
        _record_event(
            config,
            name,
            run_id=run_id,
            clean_run_id=clean_run_id,
            reason=EVENT_UPSTREAM_EMPTY,
            detail=detail,
            logger=logger,
        )
        if policy == POLICY_PAUSE:
            _pause_state(config, name, reason=REASON_UPSTREAM_EMPTY, detail=detail, run_id=run_id, logger=logger)
            logger.warning("%s : 已自动标记为暂停，后续备份将跳过此仓库", name)
        elif policy == POLICY_LOCAL_ONLY:
            _offsite_state(config, name, reason=REASON_UPSTREAM_EMPTY, detail=detail, run_id=run_id, logger=logger)
            logger.warning(
                "%s : 已进入 local-only 模式（仅暂停异地推送），后续仍将继续本地拉取；"
                "确认无误后请执行 safelyclone resume %s",
                name,
                name,
            )
            # 基线更新为本轮结果，避免后续每轮重复触发同一历史异常
            _write_upstream_state(state_file, "", logger, name)
        else:
            _write_upstream_state(state_file, "", logger, name)
        return True, True, True

    had_error = False
    skip_offsite = False
    preserve_baseline = False
    if config.ref_drop_alert_ratio > 0 and baseline_count > 0 and upstream_count >= 0:
        min_ref_count = (baseline_count * config.ref_drop_alert_ratio + 99) // 100
        if upstream_count < min_ref_count:
            vanished = sorted(baseline_names - _ref_names(upstream_output))[:5]
            logger.error(
                "%s : 源仓库 refs 数量骤减（上一轮 %d 个，本轮 %d 个，低于告警下限 %d）；"
                "可能发生了批量删除或强制改写。消失的 ref: %s",
                name,
                baseline_count,
                upstream_count,
                min_ref_count,
                " ".join(vanished) if vanished else "（无）",
            )
            had_error = True
            detail = (
                f"上游 refs {baseline_count} -> {upstream_count}，"
                f"消失: {' '.join(vanished) if vanished else '（无）'}"
            )
            _record_event(
                config,
                name,
                run_id=run_id,
                clean_run_id=clean_run_id,
                reason=EVENT_REF_DROP,
                detail=detail,
                logger=logger,
            )
            if policy == POLICY_PAUSE:
                _pause_state(config, name, reason=REASON_REF_DROP, detail=detail, run_id=run_id, logger=logger)
                logger.warning(
                    "%s : 已自动标记为暂停，跳过异地推送且后续备份将跳过此仓库",
                    name,
                )
                skip_offsite = True
                preserve_baseline = True
            elif policy == POLICY_LOCAL_ONLY:
                _offsite_state(config, name, reason=REASON_REF_DROP, detail=detail, run_id=run_id, logger=logger)
                logger.warning(
                    "%s : 已进入 local-only 模式（仅暂停异地推送），后续仍将继续本地拉取；"
                    "确认无误后请执行 safelyclone resume %s",
                    name,
                    name,
                )
                skip_offsite = True

    # 记录本轮源仓库状态（ls-remote 失败时保留旧文件；pause 策略暂停时保留旧基线等确认）
    if upstream_count >= 0 and not preserve_baseline:
        _write_upstream_state(state_file, upstream_output, logger, name)
    return had_error, False, skip_offsite


def _pause_state(
    config: Config,
    name: str,
    *,
    reason: str,
    detail: str,
    run_id: str,
    logger: logging.Logger,
) -> None:
    """写入全暂停状态（scope=all）；失败只记 ERROR（本轮已因异常置 had_errors）。"""
    try:
        write_pause(config.backup_root, name, reason=reason, detail=detail, run_id=run_id, scope=SCOPE_ALL)
    except OSError as exc:
        logger.error("%s : 无法写入暂停状态文件: %s", name, exc)


def _offsite_state(
    config: Config,
    name: str,
    *,
    reason: str,
    detail: str,
    run_id: str,
    logger: logging.Logger,
) -> None:
    """写入 local-only 状态（scope=offsite）；已存在全暂停时不降级。"""
    try:
        mark_offsite_paused(config.backup_root, name, reason=reason, detail=detail, run_id=run_id)
    except OSError as exc:
        logger.error("%s : 无法写入 local-only 状态文件: %s", name, exc)


def _record_event(
    config: Config,
    name: str,
    *,
    run_id: str,
    clean_run_id: str | None,
    reason: str,
    detail: str,
    logger: logging.Logger,
) -> None:
    """追加一条异常事件；失败只记 ERROR，不打断当轮备份。"""
    try:
        append_event(
            config.backup_root,
            name,
            run_id=run_id,
            clean_run_id=clean_run_id,
            reason=reason,
            detail=detail,
        )
    except OSError as exc:
        logger.error("%s : 无法追加异常事件: %s", name, exc)


def _parse_forced_updates(stderr: str | None) -> list[str]:
    """从 ``git fetch --all`` 的 stderr 中提取被强推改写的 ref（最多 5 个）。

    依赖 LC_ALL=C（调用方注入）以免本地化输出干扰。典型行：

         + 1a2b3c4...5d6e7f8 dev -> dev  (forced update)
    """
    refs: list[str] = []
    for line in (stderr or "").splitlines():
        if "(forced update)" not in line:
            continue
        text = line.split("(forced update)")[0].strip().lstrip("+-!* ").strip()
        if "->" in text:
            candidate = text.split("->")[-1].strip()
        else:
            tokens = text.split()
            candidate = tokens[-1] if tokens else ""
        candidate = candidate.strip().strip("'\"")
        if candidate and candidate not in refs:
            refs.append(candidate)
        if len(refs) >= 5:
            break
    return refs


def _read_upstream_state(path: Path) -> tuple[int, set[str]]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0, set()
    lines = [line for line in text.splitlines() if line.strip()]
    names = {fields[1] for fields in (line.split() for line in lines) if len(fields) >= 2}
    return len(lines), names


def _write_upstream_state(path: Path, text: str, logger: logging.Logger, name: str) -> None:
    try:
        path.write_text(text, encoding="utf-8", newline="\n")
    except OSError as exc:
        logger.warning("%s : 无法写入源仓库状态文件 %s: %s", name, path, exc)


def _count_nonempty(text: str | None) -> int:
    return sum(1 for line in (text or "").splitlines() if line.strip())


def _ref_names(text: str | None) -> set[str]:
    names: set[str] = set()
    for line in (text or "").splitlines():
        fields = line.split()
        if len(fields) >= 2:
            names.add(fields[1])
    return names


def _remote_backup_round_ids(ls_remote_output: str | None) -> set[str]:
    ids: set[str] = set()
    for line in (ls_remote_output or "").splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        parts = fields[1].split("/")
        if len(parts) >= 3 and parts[0] == "refs" and parts[1] == "backup":
            ids.add(parts[2])
    return ids


def _sync_offsite(repo: Repository, git: GitRunner, repo_path: Path, logger: logging.Logger) -> bool:
    """推送异地 mirror；带防呆护栏，返回是否成功。"""
    name = repo.name
    offsite = repo.offsite_mirror_url

    logger.info("检查异地端 refs")
    try:
        proc = git.offsite(["ls-remote", offsite])
    except GitError as exc:
        logger.error("%s : 无法读取异地端 refs（%s），拒绝执行异地推送", name, exc)
        return False
    if proc.returncode != 0:
        logger.error("%s : 无法读取异地端 refs（%s），拒绝执行异地推送", name, first_error(proc))
        return False

    # push --mirror 会把异地端 refs 对齐成本地状态：异地端有而本地没有的备份轮次
    # （例如本地备份被误删后从源仓库重建）会被一并删除，此时拒绝推送。
    local_ids = set(_backup_round_ids(git, repo_path))
    missing_ids = sorted(_remote_backup_round_ids(proc.stdout) - local_ids)
    if missing_ids:
        logger.error(
            "%s : 异地端存在本地 mirror 缺少的备份轮次（%s等），push --mirror 会删除这些 refs/backup/*。"
            "已拒绝推送。若本地备份丢失，请先按 README 恢复步骤从异地 mirror 恢复；确要重新开始，请先清空异地仓库",
            name,
            " ".join(missing_ids[:5]),
        )
        return False

    logger.info("开始推送异地 mirror")
    try:
        proc = git.offsite(["-C", str(repo_path), "push", "--mirror", offsite])
    except GitError as exc:
        logger.error("%s : 推送异地 mirror 失败：%s", name, exc)
        return False
    if proc.returncode != 0:
        logger.error("%s : 推送异地 mirror 失败（%s）", name, first_error(proc))
        return False
    logger.info("异地 mirror 推送完成")
    return True
