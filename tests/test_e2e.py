"""SafelyClone 端到端测试。

用本地 file:// 裸仓库模拟 upstream 与 offsite，全部离线可运行：
    python -m unittest discover -s tests -t .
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

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from safelyclone import cli  # noqa: E402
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
        self.write_offsite_config()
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


if __name__ == "__main__":
    unittest.main()
