"""git 子进程封装、代理环境变量注入与超时控制。

代理不拼接进 URL，而是经 GIT_CONFIG_COUNT / GIT_CONFIG_KEY_0 / GIT_CONFIG_VALUE_0
注入 `url.<代理><源URL>.insteadOf=<源URL>`，临时重写访问地址；mirror 的 origin
始终保存原始源 URL。代理只作用于源仓库操作，异地仓库（offsite_mirror_url）
不注入代理，与 backup.sh / backup.ps1 行为一致。

**不使用 subprocess 的文本模式**：Windows 下 `text=True` 会用 `newline=None` 的
TextIOWrapper 包装 stdin，把写入的 `\\n` 翻译成 `\\r\\n`，而 `git update-ref --stdin`
等协议只接受 LF 结尾的命令，行尾 CR 会被 Git 报为
`expected SP but got: ?`。因此 payload 一律编码为 bytes 后送入 stdin，
stdout/stderr 也按 bytes 读取并自行解码、统一换行。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

__all__ = ["GitError", "GitResult", "GitRunner", "decode_output", "ensure_git"]


class GitError(Exception):
    """git 不可用、调用失败或超时。"""


@dataclass(frozen=True)
class GitResult:
    """一次 git 调用的结果。

    与 ``subprocess.CompletedProcess`` 的差异：``stdout`` / ``stderr`` 恒为 ``str``，
    且换行统一为 LF（Windows 上 git 的输出可能带 CRLF）。
    """

    returncode: int
    stdout: str
    stderr: str


def decode_output(stream: bytes | None) -> str:
    """把 git 的 bytes 输出解码为文本并统一换行为 LF。"""
    if not stream:
        return ""
    return stream.decode("utf-8", errors="replace").replace("\r\n", "\n")


def ensure_git() -> str:
    """启动前校验 git 可用，返回可执行文件路径。"""
    git = shutil.which("git")
    if not git:
        raise GitError("未找到 git，请先安装 git 后重试")
    return git


class GitRunner:
    """按操作类型选择环境变量与超时的 git 调用器。

    - `local()`：本地只读/写入操作，不注入代理、不设超时。
    - `source()`：针对源仓库 url 的操作（clone / fetch / ls-remote），注入代理并应用超时。
    - `offsite()`：针对异地仓库的操作，不注入代理，应用超时。
    """

    def __init__(self, git_proxy: str = "", timeout: int = 600) -> None:
        self._git = ensure_git()
        self.git_proxy = (git_proxy or "").strip()
        self.timeout = timeout

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | str | None = None,
        proxy_url: str | None = None,
        timeout: int | None = None,
        input_text: str | None = None,
        merge_stderr: bool = False,
        extra_env: dict[str, str] | None = None,
    ) -> GitResult:
        env = os.environ.copy()
        if proxy_url and self.git_proxy:
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = f"url.{self.git_proxy}{proxy_url}.insteadOf"
            env["GIT_CONFIG_VALUE_0"] = proxy_url
        if extra_env:
            env.update(extra_env)

        cmd = [self._git, *[str(arg) for arg in args]]
        kwargs: dict = {
            "cwd": str(cwd) if cwd is not None else None,
            "env": env,
            "timeout": timeout,
        }
        if input_text is not None:
            # 必须传 bytes：传 str 需要 text=True，而它的 TextIOWrapper 在 Windows
            # 上会把 \n 翻译成 \r\n，破坏 update-ref --stdin 的逐行协议。
            kwargs["input"] = input_text.encode("utf-8")
        if merge_stderr:
            kwargs["stdout"] = subprocess.PIPE
            kwargs["stderr"] = subprocess.STDOUT
        else:
            kwargs["capture_output"] = True

        try:
            proc = subprocess.run(cmd, **kwargs)
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {' '.join(cmd[1:])} 超时（超过 {timeout} 秒）") from exc
        except OSError as exc:
            raise GitError(f"无法执行 git: {exc}") from exc

        return GitResult(
            returncode=proc.returncode,
            stdout=decode_output(proc.stdout),
            stderr=decode_output(proc.stderr),
        )

    def local(
        self,
        args: Sequence[str],
        *,
        cwd: Path | str | None = None,
        input_text: str | None = None,
        merge_stderr: bool = False,
    ) -> GitResult:
        return self.run(args, cwd=cwd, input_text=input_text, merge_stderr=merge_stderr)

    def source(
        self,
        args: Sequence[str],
        url: str,
        *,
        cwd: Path | str | None = None,
        c_locale: bool = False,
    ) -> GitResult:
        """源仓库操作；``c_locale=True`` 时强制 LC_ALL=C，便于按英文输出解析。"""
        extra_env = {"LC_ALL": "C", "LANG": "C", "LANGUAGE": "C"} if c_locale else None
        return self.run(
            args,
            cwd=cwd,
            proxy_url=url,
            timeout=self.timeout,
            extra_env=extra_env,
        )

    def offsite(
        self,
        args: Sequence[str],
        *,
        cwd: Path | str | None = None,
    ) -> GitResult:
        return self.run(args, cwd=cwd, timeout=self.timeout)


def tail(output: str | None, limit: int = 200) -> str:
    """取 git 输出末尾的非空行，用于错误日志。"""
    if not output:
        return ""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return ""
    text = lines[-1]
    return text if len(text) <= limit else text[: limit - 1] + "…"


def first_error(proc: GitResult) -> str:
    """把退出码与 stderr 末尾拼成一句可读的失败原因。"""
    detail = tail(proc.stderr) or tail(proc.stdout)
    message = f"Git 退出码: {proc.returncode}"
    return f"{message}；{detail}" if detail else message


def iter_lines(output: str | None) -> Iterable[str]:
    """按行迭代非空输出。"""
    if not output:
        return []
    return [line for line in output.splitlines() if line.strip()]
