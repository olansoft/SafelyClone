"""源端子模块 / Git LFS 只读检测。

mirror 只备份 gitlink 指针与 LFS 指针文件，不含子模块仓库内容和 LFS 对象本身。
检测到时列出清单并记 WARNING；只读操作，不影响退出码。备份与恢复共用本模块。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .git_ops import GitRunner, iter_lines

__all__ = ["InspectionResult", "inspect_repository", "report_inspection"]

_GITATTRIBUTES_RE = re.compile(r"(^|/)\.gitattributes$")
_SUBMODULE_PREVIEW = 10
_LFS_PREVIEW = 5


@dataclass(frozen=True)
class InspectionResult:
    """检测结果：gitlink 路径与触发 LFS 的属性行（均已去重）。"""

    submodule_paths: tuple[str, ...]
    lfs_lines: tuple[str, ...]

    @property
    def has_submodules(self) -> bool:
        return bool(self.submodule_paths)

    @property
    def has_lfs(self) -> bool:
        return bool(self.lfs_lines)


def _branch_tree_shas(git: GitRunner, repo_path: Path) -> list[str]:
    """所有 refs/heads/* 对应的去重 ^{tree} SHA。"""
    proc = git.local(["-C", str(repo_path), "for-each-ref", "--format=%(refname)", "refs/heads"])
    if proc.returncode != 0:
        return []

    shas: set[str] = set()
    for ref in iter_lines(proc.stdout):
        ref = ref.strip()
        if not ref:
            continue
        tree = git.local(["-C", str(repo_path), "rev-parse", f"{ref}^{{tree}}"])
        if tree.returncode != 0:
            continue
        sha = tree.stdout.strip()
        if sha:
            shas.add(sha)
    return sorted(shas)


def inspect_repository(git: GitRunner, repo_path: Path) -> InspectionResult:
    """只读扫描仓库：返回 gitlink 路径与含 filter=lfs 的 .gitattributes 行。"""
    submodule_paths: set[str] = set()
    attribute_shas: set[str] = set()

    for tree in _branch_tree_shas(git, repo_path):
        proc = git.local(["-C", str(repo_path), "ls-tree", "-r", tree])
        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            meta, tab, path = line.partition("\t")
            if not tab:
                continue
            fields = meta.split()
            if len(fields) < 3:
                continue
            mode, sha = fields[0], fields[2]
            if mode.startswith("160000"):
                submodule_paths.add(path)
            elif _GITATTRIBUTES_RE.search(path):
                attribute_shas.add(sha)

    lfs_lines: set[str] = set()
    for sha in sorted(attribute_shas):
        proc = git.local(["-C", str(repo_path), "cat-file", "blob", sha])
        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines():
            if "filter=lfs" in line:
                lfs_lines.add(line.strip())

    return InspectionResult(tuple(sorted(submodule_paths)), tuple(sorted(lfs_lines)))


def report_inspection(result: InspectionResult, logger: logging.Logger, prefix: str = "") -> None:
    """把检测结果写成 WARNING；prefix 用于区分仓库（如 "name : "）。"""
    if result.has_submodules:
        preview = " ".join(result.submodule_paths[:_SUBMODULE_PREVIEW])
        logger.warning(
            "%s检测到子模块（gitlink）共 %d 处：%s；备份与异地副本不含子模块仓库本身的内容，"
            "恢复时需按各路径记录的 commit 号另行获取",
            prefix,
            len(result.submodule_paths),
            preview,
        )
    if result.has_lfs:
        preview = " ".join(result.lfs_lines[:_LFS_PREVIEW])
        logger.warning(
            "%s检测到 Git LFS（.gitattributes 含 filter=lfs）：%s；备份只含 LFS 指针文件，不含 LFS 对象本身",
            prefix,
            preview,
        )
