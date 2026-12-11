"""SafelyClone 端到端测试。

用本地 file:// 裸仓库模拟 upstream 与 offsite，全部离线可运行：
    python3 tests/test_e2e.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from safelyclone import cli, git_ops  # noqa: E402
from safelyclone.config import load_config  # noqa: E402

REPO_NAME = "demo"
STATE_FILE = "safelyclone-upstream-refs.txt"
RUN_ID_RE = re.compile(r"^(\d{8}-\d{6}-\d{3})\s", re.MULTILINE)


class SafelyCloneTestCase(unittest.TestCase):
    """每个用例一套独立的 upstream / offsite / backup_root。"""

    maxDiff = None

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory(prefix="safelyclone-test-")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()

        self.upstream = self.root / "upstream.git"
        self.offsite = self.root / "offsite.git"
        self.work = self.root / "work"
        self.backup_root = self.root / "backup"
        self.config_path = self.root / "config.json"

        self._env_backup = dict(os.environ)
        self.addCleanup(self._restore_env)
        os.environ.update(self._isolated_git_env())

        self.init_bare(self.upstream)
        self.init_bare(self.offsite)
        self.clone(self.upstream, self.work)

    # ---------- 环境与 git 助手 ----------

    def _isolated_git_env(self) -> dict[str, str]:
        empty_config = self.root / "empty.gitconfig"
        empty_config.write_text("", encoding="utf-8")
        xdg = self.root / "xdg"
        xdg.mkdir(exist_ok=True)
        return {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(empty_config),
            "XDG_CONFIG_HOME": str(xdg),
            "GIT_AUTHOR_NAME": "SafelyClone Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "SafelyClone Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
        }

    def _restore_env(self) -> None:
        os.environ.clear()
        os.environ.update(self._env_backup)

    def git(self, *args, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            ["git", *[str(arg) for arg in args]],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            env=os.environ,
        )
        if check and proc.returncode != 0:
            self.fail(f"git {' '.join(str(arg) for arg in args)} 失败: {proc.stderr.strip()}")
        return proc

    def init_bare(self, path: Path) -> None:
        self.git("init", "--bare", str(path))
        self.git("-C", str(path), "symbolic-ref", "HEAD", "refs/heads/main")

    def clone(self, source: Path, dest: Path) -> None:
        self.git("clone", str(source), str(dest))

    def commit(self, relpath: str, content: str, message: str, repo: Path | None = None) -> None:
        target = (repo or self.work) / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.git("-C", str(repo or self.work), "add", "-A")
        self.git("-C", str(repo or self.work), "commit", "-m", message)

    def push(self, branch: str = "main", force: bool = False) -> None:
        args = ["-C", str(self.work), "push"]
        if force:
            args.append("--force")
        args += ["origin", f"HEAD:refs/heads/{branch}"]
        self.git(*args)

    def seed_upstream(self) -> None:
        self.commit("README.md", "hello\n", "init")
        self.push()

    # ---------- CLI 助手 ----------

    def run_cli(self, *args) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main([str(arg) for arg in args])
        return code, stdout.getvalue(), stderr.getvalue()

    def run_cli_stdin(self, stdin_text: str, *args) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(stdin_text)
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main([str(arg) for arg in args])
        finally:
            sys.stdin = old_stdin
        return code, stdout.getvalue(), stderr.getvalue()

    def pause_path(self, name: str = REPO_NAME) -> Path:
        return self.backup_root / "state" / f"{name}.pause.json"

    def read_pause(self, name: str = REPO_NAME) -> dict:
        return json.loads(self.pause_path(name).read_text(encoding="utf-8"))

    def events_path(self, name: str = REPO_NAME) -> Path:
        return self.backup_root / "state" / f"{name}.events.jsonl"

    def read_events(self, name: str = REPO_NAME) -> list[dict]:
        path = self.events_path(name)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def base_config(self, **overrides) -> dict:
        config = {
            "backup_root": str(self.backup_root),
            "repositories": [
                {
                    "name": REPO_NAME,
                    "url": self.upstream.as_uri(),
                    "offsite_mirror_url": "",
                }
            ],
        }
        config.update(overrides)
        return config

    def write_config(self, **overrides) -> Path:
        self.config_path.write_text(
            json.dumps(self.base_config(**overrides), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return self.config_path

    def write_offsite_config(self, **overrides) -> Path:
        return self.write_config(
            repositories=[
                {
                    "name": REPO_NAME,
                    "url": self.upstream.as_uri(),
                    "offsite_mirror_url": self.offsite.as_uri(),
                }
            ],
            **overrides,
        )

    def backup(self, *extra) -> tuple[int, str, str]:
        return self.run_cli("-c", self.config_path, "backup", *extra)

    # ---------- 断言助手 ----------

    def mirror_path(self, name: str = REPO_NAME) -> Path:
        return self.backup_root / "repos" / f"{name}.git"

    def log_text(self) -> str:
        path = self.backup_root / "logs" / "backup.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    @staticmethod
    def _round_ids_from_refs(refnames) -> list[str]:
        ids = set()
        for ref in refnames:
            parts = ref.split("/")
            if len(parts) >= 3 and parts[0] == "refs" and parts[1] == "backup":
                ids.add(parts[2])
        return sorted(ids)

    @classmethod
    def _round_ids(cls, ls_output: str) -> list[str]:
        """解析 git ls-remote 输出（<sha> <refname>）。"""
        return cls._round_ids_from_refs(line.split()[1] for line in ls_output.splitlines() if len(line.split()) >= 2)

    def local_round_ids(self, name: str = REPO_NAME) -> list[str]:
        proc = self.git("-C", str(self.mirror_path(name)), "for-each-ref", "--format=%(refname)", "refs/backup")
        return self._round_ids_from_refs(proc.stdout.split())

    def offsite_round_ids(self) -> list[str]:
        return self._round_ids(self.git("ls-remote", str(self.offsite)).stdout)

    def snapshot_files(self) -> set[Path]:
        directory = self.backup_root / "snapshots"
        return set(directory.glob("*.txt")) if directory.is_dir() else set()


class ConfigValidationTests(SafelyCloneTestCase):
    def run_with_config(self, config: dict) -> tuple[int, str]:
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        code, out, err = self.run_cli("-c", self.config_path, "backup")
        return code, out + err

    def test_missing_backup_root(self):
        config = self.base_config()
        config.pop("backup_root")
        code, output = self.run_with_config(config)
        self.assertEqual(code, 1)
        self.assertIn("backup_root", output)
        self.assertFalse(self.backup_root.exists())

    def test_empty_repositories(self):
        code, output = self.run_with_config(self.base_config(repositories=[]))
        self.assertEqual(code, 1)
        self.assertIn("repositories", output)

    def test_duplicate_repo_name(self):
        config = self.base_config()
        config["repositories"] = [
            {"name": REPO_NAME, "url": self.upstream.as_uri()},
            {"name": REPO_NAME, "url": self.offsite.as_uri()},
        ]
        code, output = self.run_with_config(config)
        self.assertEqual(code, 1)
        self.assertIn("重复", output)

    def test_invalid_snapshot_keep_days(self):
        for bad in ("abc", True, 1.5, 2**64):
            with self.subTest(value=bad):
                code, output = self.run_with_config(self.base_config(snapshot_keep_days=bad))
                self.assertEqual(code, 1)
                self.assertIn("snapshot_keep_days", output)

    def test_invalid_ref_drop_alert_ratio(self):
        for bad in (101, -1, True, "x", 1.5):
            with self.subTest(value=bad):
                code, output = self.run_with_config(self.base_config(ref_drop_alert_ratio=bad))
                self.assertEqual(code, 1)
                self.assertIn("ref_drop_alert_ratio", output)

    def test_auto_pause_on_anomaly_legacy_must_be_strict_bool(self):
        for bad in ("true", 1, 0, "False"):
            with self.subTest(value=bad):
                code, output = self.run_with_config(self.base_config(auto_pause_on_anomaly=bad))
                self.assertEqual(code, 1)
                self.assertIn("auto_pause_on_anomaly", output)

    def test_anomaly_policy_defaults_and_legacy_mapping(self):
        cases = [
            ({}, "pause"),
            ({"anomaly_policy": None}, "pause"),
            ({"auto_pause_on_anomaly": None}, "pause"),
            ({"auto_pause_on_anomaly": True}, "pause"),
            ({"auto_pause_on_anomaly": False}, "off"),
            ({"anomaly_policy": "local-only"}, "local-only"),
            ({"anomaly_policy": " off "}, "off"),
            # anomaly_policy 显式提供时覆盖旧字段
            ({"anomaly_policy": "local-only", "auto_pause_on_anomaly": False}, "local-only"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.config_path.write_text(json.dumps(self.base_config(**raw)), encoding="utf-8")
                self.assertEqual(load_config(self.config_path).anomaly_policy, expected)

    def test_invalid_anomaly_policy_is_rejected(self):
        for bad in ("Pause", "local_only", "paused", "", 1, True, ["pause"]):
            with self.subTest(value=bad):
                code, output = self.run_with_config(self.base_config(anomaly_policy=bad))
                self.assertEqual(code, 1)
                self.assertIn("anomaly_policy", output)

    def test_numeric_strings_and_defaults_are_accepted(self):
        self.config_path.write_text(
            json.dumps(
                self.base_config(
                    snapshot_keep_days="30",
                    ref_drop_alert_ratio="80",
                    git_proxy="  https://proxy.example/  ",
                    git_timeout="900",
                )
            ),
            encoding="utf-8",
        )
        config = load_config(self.config_path)
        self.assertEqual(config.snapshot_keep_days, 30)
        self.assertEqual(config.ref_drop_alert_ratio, 80)
        self.assertEqual(config.git_timeout, 900)
        self.assertEqual(config.git_proxy, "https://proxy.example/")

        self.config_path.write_text(json.dumps(self.base_config()), encoding="utf-8")
        defaults = load_config(self.config_path)
        self.assertEqual(defaults.snapshot_keep_days, 0)
        self.assertEqual(defaults.ref_drop_alert_ratio, 0)
        self.assertEqual(defaults.git_timeout, 600)
        self.assertEqual(defaults.git_proxy, "")

    def test_unknown_repo_option_fails_fast(self):
        self.seed_upstream()
        self.write_config()
        code, _, err = self.backup("--repo", "missing")
        self.assertEqual(code, 1)
        self.assertIn("missing", err)
        self.assertFalse(self.mirror_path().exists())


class BackupDeduplicationTests(SafelyCloneTestCase):
    def test_repeated_runs_skip_duplicate_round_and_new_commit_creates_one(self):
        self.seed_upstream()
        self.write_config()

        self.assertEqual(self.backup()[0], 0)
        self.assertEqual(len(self.local_round_ids()), 1)

        # 上游无变更：跳过重复轮次，退出码仍为 0
        self.assertEqual(self.backup()[0], 0)
        self.assertEqual(len(self.local_round_ids()), 1)
        self.assertIn("跳过写入新轮次", self.log_text())

        # 上游新增提交：当轮即补写新的保护轮次
        self.commit("second.txt", "second\n", "second")
        self.push()
        self.assertEqual(self.backup()[0], 0)
        self.assertEqual(len(self.local_round_ids()), 2)
        self.assertIn("Backup Finished", self.log_text())

    def test_snapshot_and_state_files_are_written(self):
        self.seed_upstream()
        self.write_config()
        self.assertEqual(self.backup()[0], 0)
        self.assertEqual(len(self.snapshot_files()), 1)
        state = self.mirror_path() / STATE_FILE
        self.assertTrue(state.read_text(encoding="utf-8").strip())


class ForcePushRecoveryTests(SafelyCloneTestCase):
    def test_restore_recovers_pre_incident_content(self):
        self.seed_upstream()
        self.commit("important.txt", "precious content\n", "add important file")
        self.push()
        self.write_config()
        self.assertEqual(self.backup()[0], 0)

        # 上游强制改写历史并清空文件
        (self.work / "important.txt").write_text("", encoding="utf-8")
        self.git("-C", str(self.work), "add", "-A")
        self.git("-C", str(self.work), "commit", "--amend", "-m", "rewritten history")
        self.push(force=True)
        self.assertEqual(self.backup()[0], 0)

        code, out, err = self.run_cli("-c", self.config_path, "list", REPO_NAME)
        self.assertEqual(code, 0, err)
        run_ids = RUN_ID_RE.findall(out)
        self.assertTrue(run_ids, out)
        pre_incident_id = sorted(run_ids)[0]

        out_dir = self.root / "recovered"
        code, out, err = self.run_cli(
            "-c", self.config_path, "restore", REPO_NAME, "--run-id", pre_incident_id, "-o", str(out_dir)
        )
        self.assertEqual(code, 0, err)
        self.assertEqual((out_dir / "important.txt").read_text(encoding="utf-8"), "precious content\n")

        # 恢复出的仓库不含 refs/backup/*，且不残留指向临时目录的 origin
        backup_refs = self.git("-C", str(out_dir), "for-each-ref", "--format=%(refname)", "refs/backup").stdout
        self.assertEqual(backup_refs.strip(), "")
        self.assertEqual(self.git("-C", str(out_dir), "remote").stdout.strip(), "")

    def test_protected_tags_are_restored_without_tag_following(self):
        self.seed_upstream()
        self.git("-C", str(self.work), "tag", "v1.0")
        self.git("-C", str(self.work), "push", "origin", "v1.0")
        self.write_config()
        self.assertEqual(self.backup()[0], 0)

        # 事故后上游新增提交与 tag：恢复旧轮次时不应把新 tag 一起带进来
        self.commit("second.txt", "second\n", "second")
        self.git("-C", str(self.work), "tag", "v2.0")
        self.push()
        self.git("-C", str(self.work), "push", "origin", "v2.0")
        self.assertEqual(self.backup()[0], 0)

        round_ids = self.local_round_ids()
        self.assertGreaterEqual(len(round_ids), 1)
        out_dir = self.root / "tagged"
        code, _, err = self.run_cli(
            "-c", self.config_path, "restore", REPO_NAME, "--run-id", round_ids[0], "-o", str(out_dir)
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.git("-C", str(out_dir), "tag").stdout.split(), ["v1.0"])

    def test_restore_refuses_non_empty_output_dir(self):
        self.seed_upstream()
        self.write_config()
        self.assertEqual(self.backup()[0], 0)

        out_dir = self.root / "occupied"
        out_dir.mkdir()
        (out_dir / "keep.txt").write_text("keep\n", encoding="utf-8")
        code, _, err = self.run_cli("-c", self.config_path, "restore", REPO_NAME, "-o", str(out_dir))
        self.assertEqual(code, 1)
        self.assertIn("非空", err)
        self.assertTrue((out_dir / "keep.txt").exists())

    def test_restore_rejects_unknown_run_id(self):
        self.seed_upstream()
        self.write_config()
        self.assertEqual(self.backup()[0], 0)
        code, _, err = self.run_cli(
            "-c", self.config_path, "restore", REPO_NAME, "--run-id", "20000101-000000-000", "-o", str(self.root / "x")
        )
        self.assertEqual(code, 1)
        self.assertIn("不存在保护轮次", err)


class UpstreamWipeAndDropAlertTests(SafelyCloneTestCase):
    def test_emptied_upstream_blocks_offsite_push(self):
        self.seed_upstream()
        # 关闭自动暂停以保持原行为：基线写空、不生成暂停状态（自动暂停路径见 AutoPauseTests）
        self.write_offsite_config(auto_pause_on_anomaly=False)
        self.assertEqual(self.backup()[0], 0)
        offsite_before = self.offsite_round_ids()
        self.assertTrue(offsite_before)

        refs = self.git("-C", str(self.upstream), "for-each-ref", "--format=%(refname)").stdout.split()
        self.assertTrue(refs)
        for ref in refs:
            self.git("-C", str(self.upstream), "update-ref", "-d", ref)

        code, _, _ = self.backup()
        self.assertEqual(code, 1)
        self.assertIn("源仓库可能已被清空", self.log_text())
        # 异地端没有被清空，状态文件被写为空
        self.assertEqual(self.offsite_round_ids(), offsite_before)
        self.assertTrue(self.git("ls-remote", str(self.offsite)).stdout.strip())
        self.assertEqual((self.mirror_path() / STATE_FILE).read_text(encoding="utf-8"), "")

    def test_ref_drop_alert_lists_vanished_branches_and_keeps_snapshot(self):
        self.commit("README.md", "hello\n", "init")
        self.push()
        for branch in ("b1", "b2", "b3"):
            self.git("-C", str(self.work), "branch", branch)
            self.git("-C", str(self.work), "push", "origin", branch)

        self.write_config(ref_drop_alert_ratio=50)
        self.assertEqual(self.backup()[0], 0)
        snapshots_before = self.snapshot_files()

        for branch in ("b1", "b2", "b3"):
            self.git("-C", str(self.upstream), "update-ref", "-d", f"refs/heads/{branch}")

        code, _, _ = self.backup()
        self.assertEqual(code, 1)
        log = self.log_text()
        self.assertIn("消失的 ref", log)
        for branch in ("b1", "b2", "b3"):
            self.assertIn(f"refs/heads/{branch}", log)
        # 骤减只告警，snapshot 仍正常生成
        self.assertGreater(len(self.snapshot_files()), len(snapshots_before))


class OffsiteGuardAndRestoreTests(SafelyCloneTestCase):
    def test_push_mirror_refused_after_local_loss_and_offsite_restore_works(self):
        self.commit("important.txt", "v1\n", "add important file")
        self.push()
        self.write_offsite_config()
        self.assertEqual(self.backup()[0], 0)
        offsite_before = self.offsite_round_ids()
        self.assertTrue(offsite_before)

        # 本地镜像丢失后从上游重建：异地端仍有灾难前轮次，必须拒绝 push --mirror
        shutil.rmtree(self.mirror_path())
        code, _, _ = self.backup()
        self.assertEqual(code, 1)
        self.assertIn("已拒绝推送", self.log_text())
        self.assertEqual(self.offsite_round_ids(), offsite_before)

        out_dir = self.root / "offsite-restore"
        code, out, err = self.run_cli(
            "-c",
            self.config_path,
            "restore",
            REPO_NAME,
            "--from-offsite",
            "--mode",
            "bare",
            "-o",
            str(out_dir),
        )
        self.assertEqual(code, 0, err)
        self.assertIn("push --mirror", out)
        content = self.git("-C", str(out_dir), "cat-file", "-p", "refs/heads/main:important.txt").stdout
        self.assertEqual(content, "v1\n")
        backup_refs = self.git("-C", str(out_dir), "for-each-ref", "--format=%(refname)", "refs/backup").stdout
        self.assertEqual(backup_refs.strip(), "")


class SubmoduleAndLfsDetectionTests(SafelyCloneTestCase):
    def test_submodule_and_lfs_warn_without_failing(self):
        self.commit("README.md", "hello\n", "init")
        self.commit(".gitattributes", "*.bin filter=lfs diff=lfs merge=lfs -text\n", "add lfs attributes")
        # 合成一个 gitlink（子模块指针），无需真实子模块仓库
        fake_commit = "1" * 40
        self.git(
            "-C",
            str(self.work),
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{fake_commit},vendor/sub",
        )
        self.git("-C", str(self.work), "commit", "-m", "add submodule pointer")
        self.push()

        self.write_config()
        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        log = self.log_text()
        self.assertIn("Git LFS", log)
        self.assertIn("子模块", log)
        self.assertIn("vendor/sub", log)

        out_dir = self.root / "recovered"
        code, out, err = self.run_cli("-c", self.config_path, "restore", REPO_NAME, "-o", str(out_dir))
        self.assertEqual(code, 0, err)
        self.assertIn("Git LFS", out)
        self.assertIn("子模块", out)


class GitRunnerStdinProtocolTests(unittest.TestCase):
    """`git update-ref --stdin` 的 payload 必须以 bytes 送入，避免平台换行转换。

    Windows 下 ``subprocess`` 的文本模式用 ``newline=None`` 的 TextIOWrapper 包装
    stdin，会把 ``\n`` 翻译成 ``\r\n``；Git 的行式协议只认 LF，行尾 CR 会报
    ``expected SP but got: ?``（回归用例，锁定根因而非平台现象）。
    """

    def test_payload_is_sent_as_lf_bytes_without_text_mode(self):
        payload = (
            "update refs/backup/20261211-164447-446/heads/diag/165-state-publish "
            + "1" * 40
            + "\nupdate refs/backup/20261211-164447-446/heads/main "
            + "2" * 40
            + "\n"
        )
        captured: dict = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured.update(kwargs)
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with mock.patch.object(git_ops, "ensure_git", lambda: "git"), mock.patch.object(
            git_ops.subprocess, "run", fake_run
        ):
            runner = git_ops.GitRunner()
            result = runner.local(["update-ref", "--stdin"], input_text=payload)

        stdin = captured["input"]
        self.assertIsInstance(stdin, bytes)
        self.assertEqual(stdin, payload.encode("utf-8"))
        self.assertNotIn(b"\r", stdin)
        # 未开启文本模式：传 str 需要 text=True，而它会触发平台换行翻译
        self.assertNotIn("text", captured)
        self.assertNotIn("encoding", captured)

        # 返回值封装为 str，且换行统一为 LF
        self.assertEqual(result.returncode, 0)
        self.assertIsInstance(result.stdout, str)

    def test_decode_output_normalizes_crlf(self):
        self.assertEqual(git_ops.decode_output(b"a\r\nb\r\n"), "a\nb\n")
        self.assertEqual(git_ops.decode_output(b"a\nb\n"), "a\nb\n")
        self.assertEqual(git_ops.decode_output(None), "")
        self.assertEqual(git_ops.decode_output(b""), "")


class ProtectedRefStdinIntegrationTests(SafelyCloneTestCase):
    """带斜杠的 ref 名（如 heads/diag/165-state-publish）必须能写入保护轮次。"""

    def test_nested_branch_names_are_pinned_and_files_use_lf(self):
        self.commit("README.md", "hello\n", "init")
        self.push()
        for branch in ("diag/165-state-publish", "release/2026/q4"):
            self.git("-C", str(self.work), "branch", branch)
            self.git("-C", str(self.work), "push", "origin", branch)

        self.write_config()
        code, _, err = self.backup()
        self.assertEqual(code, 0, err)

        round_id = self.local_round_ids()[-1]
        refs = self.git(
            "-C", str(self.mirror_path()), "for-each-ref", "--format=%(refname)", f"refs/backup/{round_id}"
        ).stdout.split()
        for branch in ("diag/165-state-publish", "release/2026/q4"):
            self.assertIn(f"refs/backup/{round_id}/heads/{branch}", refs)

        # 快照与上游状态文件只允许 LF，杜绝跨平台换行污染
        for path in [self.mirror_path() / STATE_FILE, *sorted(self.snapshot_files())]:
            self.assertNotIn("\r", path.read_text(encoding="utf-8"))


class RunLockTests(SafelyCloneTestCase):
    def _create_lock(self, owner: str) -> Path:
        lock_dir = self.backup_root / "safelyclone-lock"
        lock_dir.mkdir(parents=True, exist_ok=True)
        (lock_dir / "owner").write_text(owner, encoding="utf-8")
        return lock_dir

    def test_live_pid_lock_blocks_run(self):
        self.seed_upstream()
        self.write_config()
        lock_dir = self._create_lock(f"{os.getpid()}\n")

        code, _, err = self.backup()
        self.assertEqual(code, 1)
        self.assertIn("另一实例正在运行", err)
        self.assertTrue(lock_dir.exists())

    def test_stale_lock_is_reclaimed(self):
        self.seed_upstream()
        self.write_config()
        lock_dir = self._create_lock("999999999\n")

        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        self.assertFalse(lock_dir.exists())
        self.assertIn("残留运行锁", self.log_text())

    def test_invalid_owner_content_is_reclaimed(self):
        self.seed_upstream()
        self.write_config()
        lock_dir = self._create_lock("not-a-pid\n")

        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        self.assertFalse(lock_dir.exists())


class SnapshotExpiryTests(SafelyCloneTestCase):
    def test_expired_snapshots_are_removed(self):
        self.seed_upstream()
        self.write_config(snapshot_keep_days=1)

        snapshots = self.backup_root / "snapshots"
        snapshots.mkdir(parents=True, exist_ok=True)
        expired = snapshots / f"{REPO_NAME}-20200101-000000-000.txt"
        expired.write_text("old\n", encoding="utf-8")
        stale = time.time() - 3 * 86400
        os.utime(expired, (stale, stale))
        fresh = snapshots / f"{REPO_NAME}-20990101-000000-000.txt"
        fresh.write_text("new\n", encoding="utf-8")

        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        self.assertFalse(expired.exists())
        self.assertTrue(fresh.exists())


class ListAndQueryTests(SafelyCloneTestCase):
    def test_summary_table_lists_all_repositories(self):
        self.seed_upstream()
        self.write_config()
        self.assertEqual(self.backup()[0], 0)

        code, out, err = self.run_cli("-c", self.config_path, "list")
        self.assertEqual(code, 0, err)
        self.assertIn("NAME", out)
        self.assertIn("LOCAL_EXISTS", out)
        self.assertIn(REPO_NAME, out)

    def test_rounds_are_listed_newest_first(self):
        self.seed_upstream()
        self.write_config()
        self.assertEqual(self.backup()[0], 0)
        self.commit("second.txt", "second\n", "second")
        self.push()
        self.assertEqual(self.backup()[0], 0)

        code, out, err = self.run_cli("-c", self.config_path, "list", REPO_NAME)
        self.assertEqual(code, 0, err)
        run_ids = RUN_ID_RE.findall(out)
        self.assertEqual(run_ids, sorted(run_ids, reverse=True))
        self.assertIn("DEFAULT_HEAD", out)

    def test_offsite_listing_shows_short_hash_only(self):
        self.seed_upstream()
        self.write_offsite_config()
        self.assertEqual(self.backup()[0], 0)

        code, out, err = self.run_cli("-c", self.config_path, "list", REPO_NAME, "--from-offsite")
        self.assertEqual(code, 0, err)
        self.assertTrue(RUN_ID_RE.findall(out), out)
        # 异地模式不拉取提交信息，因此不出现日期括号
        self.assertNotIn("(", out)

    def test_unknown_repo_is_rejected(self):
        self.seed_upstream()
        self.write_config()
        code, _, err = self.run_cli("-c", self.config_path, "list", "missing")
        self.assertEqual(code, 1)
        self.assertIn("missing", err)


class ConfigCliTests(SafelyCloneTestCase):
    def test_interactive_init_with_retry_and_derived_name(self):
        target = self.root / "generated.json"
        stdin = "\n".join(
            [
                str(self.backup_root),  # backup_root
                "",  # git_proxy 跳过
                "",  # snapshot_keep_days 默认 30
                "200",  # ref_drop_alert_ratio 非法 → 重试
                "50",
                "",  # git_timeout 默认 600
                "",  # anomaly_policy 默认 pause
                self.upstream.as_uri(),  # url（upstream.git → name 推导为 upstream）
                "",  # name 采纳推导值
                "",  # offsite 跳过
                "n",  # 是否继续添加下一个仓库
                "",  # 确认写入（默认 Y）
            ]
        ) + "\n"
        code, out, err = self.run_cli_stdin(stdin, "-c", target, "init")
        self.assertEqual(code, 0, err)
        self.assertIn("ref_drop_alert_ratio", out)

        raw_text = target.read_text(encoding="utf-8")
        self.assertTrue(raw_text.endswith("\n"))
        self.assertFalse(raw_text.startswith("\ufeff"))
        data = json.loads(raw_text)
        self.assertEqual(data["backup_root"], str(self.backup_root))
        self.assertEqual(data["git_proxy"], "")
        self.assertEqual(data["snapshot_keep_days"], 30)
        self.assertEqual(data["ref_drop_alert_ratio"], 50)
        self.assertEqual(data["git_timeout"], 600)
        self.assertEqual(data["anomaly_policy"], "pause")
        self.assertNotIn("auto_pause_on_anomaly", data)
        self.assertEqual(
            data["repositories"],
            [{"name": "upstream", "url": self.upstream.as_uri(), "offsite_mirror_url": ""}],
        )
        # 原子写入产物可被常规配置加载接受
        loaded = load_config(target)
        self.assertEqual(loaded.repositories[0].name, "upstream")

    def test_init_overwrite_protection_and_force(self):
        target = self.root / "existing.json"
        target.write_text("sentinel\n", encoding="utf-8")

        # 交互拒绝覆盖：退出码 0 且原文件不破坏
        code, _, err = self.run_cli_stdin("n\n", "-c", target, "init")
        self.assertEqual(code, 0, err)
        self.assertEqual(target.read_text(encoding="utf-8"), "sentinel\n")

        # 非交互且文件已存在、未加 --force：报错退出 1，原文件不变
        code, _, err = self.run_cli(
            "-c", target, "init", "--non-interactive",
            "--backup-root", str(self.backup_root),
            "--repo", f"demo={self.upstream.as_uri()}",
        )
        self.assertEqual(code, 1)
        self.assertEqual(target.read_text(encoding="utf-8"), "sentinel\n")

        # --force 直接覆盖
        code, _, err = self.run_cli(
            "-c", target, "init", "--force", "--non-interactive",
            "--backup-root", str(self.backup_root),
            "--repo", f"demo={self.upstream.as_uri()}",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(load_config(target).repositories[0].name, "demo")

    def test_add_interactive_and_non_interactive(self):
        self.write_config()

        # 交互模式：url → name 自动推导（offsite.git → offsite）→ offsite 跳过 → 确认
        stdin = f"{self.offsite.as_uri()}\n\n\n\n"
        code, _, err = self.run_cli_stdin(stdin, "-c", self.config_path, "add")
        self.assertEqual(code, 0, err)
        names = [repo["name"] for repo in json.loads(self.config_path.read_text(encoding="utf-8"))["repositories"]]
        self.assertEqual(names, [REPO_NAME, "offsite"])

        # 非交互模式：--url 触发，name 从 url 推导
        extra = self.root / "extra.git"
        self.init_bare(extra)
        code, _, err = self.run_cli("-c", self.config_path, "add", "--url", extra.as_uri())
        self.assertEqual(code, 0, err)
        loaded = load_config(self.config_path)
        self.assertEqual([repo.name for repo in loaded.repositories], [REPO_NAME, "offsite", "extra"])

    def test_add_rejects_duplicate_name(self):
        self.write_config()
        code, _, err = self.run_cli(
            "-c", self.config_path, "add", "--url", self.offsite.as_uri(), "--name", REPO_NAME
        )
        self.assertEqual(code, 1)
        self.assertIn("重复", err)
        self.assertEqual([repo.name for repo in load_config(self.config_path).repositories], [REPO_NAME])

    def test_add_without_existing_config_prompts_init(self):
        missing = self.root / "missing.json"
        code, _, err = self.run_cli("-c", missing, "add", "--url", self.upstream.as_uri())
        self.assertEqual(code, 1)
        self.assertIn("init", err)

    def test_init_non_interactive_policy_flags(self):
        target = self.root / "policy.json"
        code, _, err = self.run_cli(
            "-c", target, "init", "--non-interactive",
            "--backup-root", str(self.backup_root),
            "--repo", f"demo={self.upstream.as_uri()}",
            "--anomaly-policy", "local-only",
        )
        self.assertEqual(code, 0, err)
        data = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(data["anomaly_policy"], "local-only")
        self.assertNotIn("auto_pause_on_anomaly", data)

        # --no-auto-pause 作为兼容别名等价于 off
        target2 = self.root / "alias.json"
        code, _, err = self.run_cli(
            "-c", target2, "init", "--non-interactive",
            "--backup-root", str(self.backup_root),
            "--repo", f"demo={self.upstream.as_uri()}",
            "--no-auto-pause",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(target2.read_text(encoding="utf-8"))["anomaly_policy"], "off")

    def test_interactive_init_asks_anomaly_policy_with_retry(self):
        target = self.root / "policy-interactive.json"
        stdin = "\n".join(
            [
                str(self.backup_root),
                "",
                "",
                "",
                "",
                "bogus",  # 非法策略 → 重问
                "local-only",
                self.upstream.as_uri(),
                "",
                "",
                "n",
                "",
            ]
        ) + "\n"
        code, out, err = self.run_cli_stdin(stdin, "-c", target, "init")
        self.assertEqual(code, 0, err)
        self.assertIn("anomaly_policy", out)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["anomaly_policy"], "local-only")


class PauseScopeCompatTests(SafelyCloneTestCase):
    def test_legacy_pause_file_without_scope_is_treated_as_all(self):
        self.write_config()
        self.pause_path().parent.mkdir(parents=True, exist_ok=True)
        self.pause_path().write_text(
            json.dumps(
                {
                    "paused_at": "2026-12-10T10:00:00+08:00",
                    "reason": "ref_drop",
                    "detail": "旧版本写出的状态文件",
                    "run_id": "20261210-100000-000",
                }
            ),
            encoding="utf-8",
        )
        code, out, err = self.run_cli("-c", self.config_path, "list")
        self.assertEqual(code, 0, err)
        self.assertIn("paused (ref_drop)", out)
        self.assertNotIn("local-only", out)

        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        self.assertFalse(self.mirror_path().exists())


class AutoPauseTests(SafelyCloneTestCase):
    def _seed_branches(self, *branches: str) -> None:
        self.commit("README.md", "hello\n", "init")
        self.push()
        for branch in branches:
            self.git("-C", str(self.work), "branch", branch)
            self.git("-C", str(self.work), "push", "origin", branch)

    def _delete_upstream_refs(self, *refnames: str) -> None:
        for ref in refnames:
            self.git("-C", str(self.upstream), "update-ref", "-d", ref)

    def test_upstream_empty_auto_pauses_then_skips_without_error(self):
        self.seed_upstream()
        self.write_offsite_config()
        self.assertEqual(self.backup()[0], 0)
        offsite_before = self.offsite_round_ids()
        self.assertTrue(offsite_before)

        refs = self.git("-C", str(self.upstream), "for-each-ref", "--format=%(refname)").stdout.split()
        self.assertTrue(refs)
        self._delete_upstream_refs(*refs)

        code, _, _ = self.backup()
        self.assertEqual(code, 1)
        self.assertTrue(self.pause_path().is_file())
        pause = self.read_pause()
        self.assertEqual(pause["reason"], "upstream_empty")
        self.assertTrue(pause["run_id"])
        self.assertIn("已自动标记为暂停", self.log_text())
        # 旧基线保留不覆写，异地未同步空状态
        self.assertTrue((self.mirror_path() / STATE_FILE).read_text(encoding="utf-8").strip())
        self.assertEqual(self.offsite_round_ids(), offsite_before)

        snapshots_before = self.snapshot_files()
        rounds_before = self.local_round_ids()
        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        self.assertIn("仓库处于暂停状态", self.log_text())
        self.assertIn(f"safelyclone resume {REPO_NAME}", self.log_text())
        self.assertEqual(self.snapshot_files(), snapshots_before)
        self.assertEqual(self.local_round_ids(), rounds_before)

    def test_ref_drop_auto_pauses_skips_offsite_and_resume_rebuilds_baseline(self):
        self._seed_branches("b1", "b2", "b3")
        self.write_offsite_config(ref_drop_alert_ratio=50)
        self.assertEqual(self.backup()[0], 0)
        snapshots_before = self.snapshot_files()
        offsite_before = self.git("ls-remote", str(self.offsite)).stdout

        self._delete_upstream_refs("refs/heads/b1", "refs/heads/b2", "refs/heads/b3")

        code, _, _ = self.backup()
        self.assertEqual(code, 1)
        pause = self.read_pause()
        self.assertEqual(pause["reason"], "ref_drop")
        self.assertTrue(pause["run_id"])
        # 本地仍生成 snapshot（保留异常现场），异地未被推送覆盖
        self.assertGreater(len(self.snapshot_files()), len(snapshots_before))
        self.assertIn("跳过异地推送", self.log_text())
        self.assertEqual(self.git("ls-remote", str(self.offsite)).stdout, offsite_before)

        code, out, err = self.run_cli("-c", self.config_path, "list")
        self.assertEqual(code, 0, err)
        self.assertIn("STATUS", out)
        self.assertIn("paused (ref_drop)", out)

        code, _, err = self.run_cli("-c", self.config_path, "resume", REPO_NAME)
        self.assertEqual(code, 0, err)
        self.assertFalse(self.pause_path().exists())
        self.assertFalse((self.mirror_path() / STATE_FILE).exists())

        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        self.assertTrue((self.mirror_path() / STATE_FILE).read_text(encoding="utf-8").strip())

        code, out, err = self.run_cli("-c", self.config_path, "list")
        self.assertEqual(code, 0, err)
        self.assertIn("active", out)
        self.assertNotIn("paused", out)

    def test_auto_pause_disabled_does_not_write_pause_state(self):
        self._seed_branches("b1", "b2", "b3")
        self.write_offsite_config(ref_drop_alert_ratio=50, auto_pause_on_anomaly=False)
        self.assertEqual(self.backup()[0], 0)

        self._delete_upstream_refs("refs/heads/b1", "refs/heads/b2", "refs/heads/b3")

        code, _, _ = self.backup()
        self.assertEqual(code, 1)
        self.assertFalse(self.pause_path().exists())

    def test_manual_pause_before_first_clone(self):
        self.seed_upstream()
        self.write_config()

        code, out, err = self.run_cli("-c", self.config_path, "pause", REPO_NAME)
        self.assertEqual(code, 0, err)
        pause = self.read_pause()
        self.assertEqual(pause["reason"], "manual")
        self.assertIsNone(pause["run_id"])

        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        self.assertFalse(self.mirror_path().exists())
        self.assertIn("仓库处于暂停状态", self.log_text())

        code, _, err = self.run_cli("-c", self.config_path, "resume", REPO_NAME)
        self.assertEqual(code, 0, err)
        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        self.assertTrue(self.mirror_path().is_dir())

    def test_pause_resume_unknown_and_not_paused(self):
        self.write_config()
        code, _, err = self.run_cli("-c", self.config_path, "pause", "missing")
        self.assertEqual(code, 1)
        self.assertIn("missing", err)

        code, _, err = self.run_cli("-c", self.config_path, "resume", "missing")
        self.assertEqual(code, 1)
        self.assertIn("missing", err)

        # 未暂停时 resume 为成功返回
        code, out, err = self.run_cli("-c", self.config_path, "resume", REPO_NAME)
        self.assertEqual(code, 0, err)
        self.assertIn("未处于暂停状态", out)


class LocalOnlyPolicyTests(SafelyCloneTestCase):
    """anomaly_policy="local-only"：本地继续拉取，只停异地推送。"""

    def _seed_branches(self, *branches: str) -> None:
        self.commit("README.md", "hello\n", "init")
        self.push()
        for branch in branches:
            self.git("-C", str(self.work), "branch", branch)
            self.git("-C", str(self.work), "push", "origin", branch)

    def test_local_only_full_cycle(self):
        self._seed_branches("b1", "b2", "b3")
        self.write_offsite_config(ref_drop_alert_ratio=50, anomaly_policy="local-only")
        self.assertEqual(self.backup()[0], 0)
        offsite_before = self.git("ls-remote", str(self.offsite)).stdout
        self.assertTrue(offsite_before.strip())

        # 上游 4 分支删掉 3 个 → 第 1 轮：ERROR + scope=offsite + 事件 + 跳过异地推送
        for branch in ("b1", "b2", "b3"):
            self.git("-C", str(self.upstream), "update-ref", "-d", f"refs/heads/{branch}")

        code, _, _ = self.backup()
        self.assertEqual(code, 1)
        pause = self.read_pause()
        self.assertEqual(pause["scope"], "offsite")
        self.assertEqual(pause["reason"], "ref_drop")
        events = self.read_events()
        self.assertEqual([event["reason"] for event in events], ["ref_drop"])
        self.assertTrue(events[0]["clean_run_id"])
        self.assertEqual(self.git("ls-remote", str(self.offsite)).stdout, offsite_before)
        self.assertIn("已进入 local-only 模式", self.log_text())

        # 上游继续新增提交 → 第 2 轮：返回 0，本地拉到新内容，异地仍停在异常前
        self.commit("after-rdrop.txt", "new\n", "after ref drop")
        self.push()
        rounds_before = self.local_round_ids()
        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        self.assertIn("local-only 状态", self.log_text())
        self.assertGreater(len(self.local_round_ids()), len(rounds_before))
        self.assertEqual(self.git("ls-remote", str(self.offsite)).stdout, offsite_before)
        head = self.git("-C", str(self.mirror_path()), "rev-parse", "refs/heads/main").stdout.strip()
        self.assertEqual(
            self.git("-C", str(self.mirror_path()), "cat-file", "-p", f"{head}:after-rdrop.txt").stdout,
            "new\n",
        )

        code, out, err = self.run_cli("-c", self.config_path, "list")
        self.assertEqual(code, 0, err)
        self.assertIn("local-only (ref_drop)", out)

        # resume 后第 3 轮：正常同步异地，状态恢复 active
        code, _, err = self.run_cli("-c", self.config_path, "resume", REPO_NAME)
        self.assertEqual(code, 0, err)
        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        self.assertNotEqual(self.git("ls-remote", str(self.offsite)).stdout, offsite_before)
        code, out, err = self.run_cli("-c", self.config_path, "list")
        self.assertEqual(code, 0, err)
        self.assertIn("active", out)
        self.assertNotIn("local-only", out)

    def test_local_only_upstream_empty_still_skips_snapshot(self):
        self.seed_upstream()
        self.write_offsite_config(anomaly_policy="local-only")
        self.assertEqual(self.backup()[0], 0)
        snapshots_before = self.snapshot_files()

        refs = self.git("-C", str(self.upstream), "for-each-ref", "--format=%(refname)").stdout.split()
        for ref in refs:
            self.git("-C", str(self.upstream), "update-ref", "-d", ref)

        code, _, _ = self.backup()
        self.assertEqual(code, 1)
        self.assertEqual(self.read_pause()["scope"], "offsite")
        self.assertEqual(self.read_events()[-1]["reason"], "upstream_empty")
        self.assertEqual(self.snapshot_files(), snapshots_before)

    def test_manual_pause_with_offsite_scope_keeps_local_backup(self):
        self.seed_upstream()
        self.write_offsite_config()
        self.assertEqual(self.backup()[0], 0)
        offsite_before = self.git("ls-remote", str(self.offsite)).stdout

        code, out, err = self.run_cli("-c", self.config_path, "pause", REPO_NAME, "--scope", "offsite")
        self.assertEqual(code, 0, err)
        self.assertIn("local-only", out)
        self.assertEqual(self.read_pause()["scope"], "offsite")

        self.commit("second.txt", "second\n", "second")
        self.push()
        rounds_before = self.local_round_ids()
        code, _, err = self.backup()
        self.assertEqual(code, 0, err)
        self.assertGreater(len(self.local_round_ids()), len(rounds_before))
        self.assertEqual(self.git("ls-remote", str(self.offsite)).stdout, offsite_before)

        code, out, err = self.run_cli("-c", self.config_path, "list")
        self.assertEqual(code, 0, err)
        self.assertIn("local-only (manual)", out)


class AnomalyEventTests(SafelyCloneTestCase):
    """强制改写事件、clean_run_id 锚定与语义化恢复。"""

    def _first_round_id(self) -> str:
        return self.local_round_ids()[0]

    def test_forced_update_event_and_restore_before_last_anomaly(self):
        self.seed_upstream()
        self.commit("important.txt", "precious content\n", "add important file")
        self.push()
        self.write_config()
        self.assertEqual(self.backup()[0], 0)
        clean_id = self._first_round_id()

        # 上游无变更再跑一轮：去重，不生成新轮次
        self.assertEqual(self.backup()[0], 0)
        self.assertEqual(len(self.local_round_ids()), 1)
        self.assertFalse(self.events_path().exists())

        # 上游 reset --hard 强推改写历史
        self.git("-C", str(self.work), "reset", "--hard", "HEAD~1")
        self.commit("important.txt", "rewritten history\n", "rewritten")
        self.push(force=True)

        code, _, err = self.backup()
        self.assertEqual(code, 0, err)  # forced_update 不置错误
        events = self.read_events()
        self.assertEqual([event["reason"] for event in events], ["forced_update"])
        self.assertEqual(events[0]["clean_run_id"], clean_id)
        self.assertIn("检测到上游强推改写", self.log_text())

        code, out, err = self.run_cli("-c", self.config_path, "list", REPO_NAME)
        self.assertEqual(code, 0, err)
        self.assertIn("ANOMALY: forced_update", out)
        self.assertIn("异常前最后干净轮次", out)
        self.assertIn("NOTE", out)

        out_dir = self.root / "before-anomaly"
        code, out, err = self.run_cli(
            "-c", self.config_path, "restore", REPO_NAME, "--before-last-anomaly", "-o", str(out_dir)
        )
        self.assertEqual(code, 0, err)
        self.assertIn(clean_id, out)
        self.assertIn("forced_update", out)
        self.assertEqual((out_dir / "important.txt").read_text(encoding="utf-8"), "precious content\n")

    def test_restore_mutual_exclusions_and_missing_events(self):
        self.seed_upstream()
        self.write_config()
        self.assertEqual(self.backup()[0], 0)

        # 没有事件文件时 --before-last-anomaly 报错退出 1
        code, _, err = self.run_cli(
            "-c", self.config_path, "restore", REPO_NAME, "--before-last-anomaly", "-o", str(self.root / "noev")
        )
        self.assertEqual(code, 1)
        self.assertIn("异常事件", err)

        # 与 --run-id 互斥：argparse 直接退出
        with self.assertRaises(SystemExit) as caught:
            self.run_cli(
                "-c",
                self.config_path,
                "restore",
                REPO_NAME,
                "--before-last-anomaly",
                "--run-id",
                self._first_round_id(),
                "-o",
                str(self.root / "mutex"),
            )
        self.assertEqual(caught.exception.code, 2)

        # 与 --from-offsite 互斥：显式报错
        code, _, err = self.run_cli(
            "-c",
            self.config_path,
            "restore",
            REPO_NAME,
            "--before-last-anomaly",
            "--from-offsite",
            "-o",
            str(self.root / "mutex2"),
        )
        self.assertEqual(code, 1)
        self.assertIn("--from-offsite", err)

    def test_list_skips_events_older_than_window_and_tolerates_corrupt_lines(self):
        self.commit("README.md", "hello\n", "init")
        self.push()
        self.write_config()
        self.assertEqual(self.backup()[0], 0)

        # 手工写入一条早于窗口的事件与一条损坏行
        self.events_path().parent.mkdir(parents=True, exist_ok=True)
        self.events_path().write_text(
            json.dumps(
                {
                    "timestamp": "2020-01-01T00:00:00+08:00",
                    "run_id": "20000101-000000-000",
                    "clean_run_id": self._first_round_id(),
                    "reason": "ref_drop",
                    "detail": "history",
                }
            )
            + "\n"
            + "{not json\n",
            encoding="utf-8",
        )

        self.commit("second.txt", "second\n", "second")
        self.push()
        self.assertEqual(self.backup()[0], 0)

        code, out, err = self.run_cli("-c", self.config_path, "list", REPO_NAME, "-n", "1")
        self.assertEqual(code, 0, err)
        self.assertIn("损坏的异常事件行", err)
        self.assertNotIn("ANOMALY", out)


if __name__ == "__main__":
    unittest.main()
