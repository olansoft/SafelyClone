"""git 子进程封装、代理环境变量注入与超时控制。

代理不拼接进 URL，而是经 GIT_CONFIG_COUNT / GIT_CONFIG_KEY_0 / GIT_CONFIG_VALUE_0
注入 `url.<代理><源URL>.insteadOf=<源URL>`，临时重写访问地址；mirror 的 origin
始终保存原始源 URL。代理只作用于源仓库操作，异地仓库（offsite_mirror_url）
不注入代理，与 backup.sh / backup.ps1 行为一致。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Iterable, Sequence

__all__ = ["GitError", "GitRunner", "ensure_git"]


class GitError(Exception):
    """git 不可用、调用失败或超时。"""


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
    ) -> subprocess.CompletedProcess[str]:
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
            "input": input_text,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
        }
        if merge_stderr:
            kwargs["stdout"] = subprocess.PIPE
            kwargs["stderr"] = subprocess.STDOUT
        else:
            kwargs["capture_output"] = True

        try:
            return subprocess.run(cmd, **kwargs)
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {' '.join(cmd[1:])} 超时（超过 {timeout} 秒）") from exc
        except OSError as exc:
            raise GitError(f"无法执行 git: {exc}") from exc

    def local(
        self,
        args: Sequence[str],
        *,
        cwd: Path | str | None = None,
        input_text: str | None = None,
        merge_stderr: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        return self.run(args, cwd=cwd, input_text=input_text, merge_stderr=merge_stderr)

    def source(
        self,
        args: Sequence[str],
        url: str,
        *,
        cwd: Path | str | None = None,
        c_locale: bool = False,
    ) -> subprocess.CompletedProcess[str]:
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
    ) -> subprocess.CompletedProcess[str]:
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


def first_error(proc: subprocess.CompletedProcess[str]) -> str:
    """把退出码与 stderr 末尾拼成一句可读的失败原因。"""
    detail = tail(proc.stderr) or tail(proc.stdout)
    message = f"Git 退出码: {proc.returncode}"
    return f"{message}；{detail}" if detail else message


def iter_lines(output: str | None) -> Iterable[str]:
    """按行迭代非空输出。"""
    if not output:
        return []
    return [line for line in output.splitlines() if line.strip()]
