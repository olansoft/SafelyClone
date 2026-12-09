"""argparse 入口、子命令路由与退出码处理。

退出码：全部成功 0；配置错误、锁冲突、任一仓库出现 ERROR、查询或恢复失败 1。
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import Config, ConfigError, load_config, resolve_config_path
from .git_ops import GitError

__all__ = ["EXIT_ERROR", "EXIT_OK", "create_console_logger", "create_file_logger", "main"]

EXIT_OK = 0
EXIT_ERROR = 1


class _LogFileHandler(logging.Handler):
    """以 UTF-8 + LF 追加写入日志文件（Windows 下也保持 LF）。"""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = Path(path)
        self._handle = None

    def _open(self):
        if self._handle is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = open(self._path, "a", encoding="utf-8", newline="\n")
        return self._handle

    def emit(self, record: logging.LogRecord) -> None:
        try:
            handle = self._open()
            handle.write(self.format(record) + "\n")
            handle.flush()
        except Exception:  # pragma: no cover - 与 logging 自身语义一致
            self.handleError(record)

    def close(self) -> None:
        try:
            if self._handle is not None:
                self._handle.close()
                self._handle = None
        finally:
            super().close()


class _ConsoleHandler(logging.Handler):
    """ERROR 写 stderr，其余写 stdout。"""

    def emit(self, record: logging.LogRecord) -> None:
        stream = sys.stderr if record.levelno >= logging.ERROR else sys.stdout
        try:
            stream.write(self.format(record) + "\n")
            stream.flush()
        except Exception:  # pragma: no cover - 与 logging 自身语义一致
            self.handleError(record)


def _new_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    return logger


def create_file_logger(log_file: Path, *, quiet: bool = False, name: str = "safelyclone.backup") -> logging.Logger:
    """备份日志：全部级别写入 backup.log；终端输出普通进度，quiet 时只输出 ERROR。"""
    logger = _new_logger(name)

    file_handler = _LogFileHandler(log_file)
    file_handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    file_handler.setLevel(logging.DEBUG)
    logger.addHandler(file_handler)

    console = _ConsoleHandler()
    console.setFormatter(logging.Formatter("%(message)s"))
    console.setLevel(logging.ERROR if quiet else logging.INFO)
    logger.addHandler(console)
    return logger


def create_console_logger(name: str = "safelyclone.query") -> logging.Logger:
    """查询与恢复日志：只输出到终端，不写 backup.log。"""
    logger = _new_logger(name)
    console = _ConsoleHandler()
    console.setFormatter(logging.Formatter("%(message)s"))
    console.setLevel(logging.INFO)
    logger.addHandler(console)
    return logger


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="safelyclone",
        description="SafelyClone — Git 镜像备份、查询与恢复",
    )
    parser.add_argument(
        "-c",
        "--config",
        metavar="PATH",
        default=None,
        help="配置文件路径（缺省依次查找 ./config.json 与可执行入口同目录的 config.json）",
    )
    parser.add_argument("--version", action="version", version=f"safelyclone {__version__}")

    # 子命令同样接受 -c/--config；SUPPRESS 保证未传入时不覆盖全局值
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-c", "--config", metavar="PATH", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    backup_parser = subparsers.add_parser("backup", parents=[common], help="备份配置中的仓库")
    backup_parser.add_argument("--repo", action="append", metavar="NAME", help="仅备份指定仓库（可重复）")
    backup_parser.add_argument("-q", "--quiet", action="store_true", help="不在终端输出普通进度日志")

    list_parser = subparsers.add_parser("list", parents=[common], help="查询保护轮次")
    list_parser.add_argument("repo", nargs="?", metavar="REPO", help="仓库名；缺省列出全部仓库摘要")
    list_parser.add_argument("-n", "--limit", type=int, default=20, metavar="N", help="最多显示条数，0 表示不限制")
    list_parser.add_argument("--from-offsite", action="store_true", help="改为查询异地镜像的轮次")

    restore_parser = subparsers.add_parser("restore", parents=[common], help="从保护轮次恢复")
    restore_parser.add_argument("repo", metavar="REPO", help="仓库名")
    restore_parser.add_argument("-o", "--out", required=True, metavar="DEST", help="输出目标路径（必须不存在或为空目录）")
    restore_parser.add_argument("--run-id", metavar="ID", help="指定保护轮次；缺省取最新一轮")
    restore_parser.add_argument("--mode", choices=("worktree", "bare"), default="worktree", help="输出形态")
    restore_parser.add_argument("--from-offsite", action="store_true", help="从异地镜像恢复")

    return parser


def _run_backup(config: Config, args: argparse.Namespace) -> int:
    names = list(args.repo or [])
    if names:
        known = {repo.name for repo in config.repositories}
        unknown = [name for name in names if name not in known]
        if unknown:
            print(f"错误: 配置中不存在仓库: {', '.join(unknown)}", file=sys.stderr)
            return EXIT_ERROR

    quiet = bool(args.quiet)

    def logger_factory(log_file: Path) -> logging.Logger:
        return create_file_logger(log_file, quiet=quiet)

    from . import backup  # 延迟导入：--help 与配置校验不依赖具体子命令实现

    return backup.run_backup(config, repo_names=names or None, logger_factory=logger_factory)


def _run_list(config: Config, args: argparse.Namespace) -> int:
    if args.limit < 0:
        print("错误: --limit 不能为负数", file=sys.stderr)
        return EXIT_ERROR

    from . import restore

    return restore.run_list(
        config,
        repo_name=args.repo,
        limit=args.limit,
        from_offsite=args.from_offsite,
        logger=create_console_logger(),
    )


def _run_restore(config: Config, args: argparse.Namespace) -> int:
    from . import restore

    return restore.run_restore(
        config,
        repo_name=args.repo,
        out=args.out,
        run_id=args.run_id,
        mode=args.mode,
        from_offsite=args.from_offsite,
        logger=create_console_logger(),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_ERROR

    try:
        config = load_config(resolve_config_path(args.config))
    except ConfigError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return EXIT_ERROR

    # 延迟导入：--help 与配置校验不依赖具体子命令实现，backup 也不依赖 restore
    if args.command == "backup":
        try:
            return _run_backup(config, args)
        except GitError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return EXIT_ERROR

    from .restore import RestoreError

    try:
        if args.command == "list":
            return _run_list(config, args)
        if args.command == "restore":
            return _run_restore(config, args)
    except (GitError, RestoreError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return EXIT_ERROR

    return EXIT_ERROR
