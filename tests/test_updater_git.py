"""Regression tests for Git update checks with nonstandard fetch refspecs."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from opticbench.updater import UpdateManager


@unittest.skipUnless(shutil.which("git"), "git not installed")
class GitUpdateRefTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.upstream = root / "upstream"
        self.upstream.mkdir()
        self.checkout = root / "checkout"
        self.git(self.upstream, "init", "-b", "main")
        self.git(self.upstream, "commit", "--allow-empty", "-m", "initial")
        self.git(root, "clone", str(self.upstream), str(self.checkout))
        self.manager = UpdateManager(self.checkout, feed_url_getter=lambda: "")
        self.git(self.upstream, "commit", "--allow-empty", "-m", "new upstream commit")
        self.remote_sha = self.git(self.upstream, "rev-parse", "HEAD")

    @staticmethod
    def git(cwd, *args):
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Tester", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "Tester", "GIT_COMMITTER_EMAIL": "t@example.com",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        }
        return subprocess.run(
            ["git", *args], cwd=cwd, env=env, check=True,
            capture_output=True, text=True, encoding="utf-8",
        ).stdout.strip()

    def assert_update_detected(self):
        result = self.manager.check_for_updates()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["has_update"], result)
        self.assertTrue(result["can_auto_update"], result)
        self.assertEqual(result["remote_sha"], self.remote_sha)
        self.assertEqual(result["behind_count"], 1)
        self.assertEqual(result["ahead_count"], 0)
        self.assertEqual(result["pending_commits"][0]["subject"], "new upstream commit")

    def test_default_fetch_refspec(self):
        self.assert_update_detected()

    def test_stale_tracking_ref_with_custom_refspec(self):
        self.git(self.checkout, "config", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/other")
        self.assert_update_detected()

    def test_missing_tracking_ref_with_custom_refspec(self):
        self.git(self.checkout, "config", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/other")
        self.git(self.checkout, "update-ref", "-d", "refs/remotes/origin/main")
        self.assert_update_detected()

    def test_overlapping_fetch_cannot_replace_checked_commit(self):
        self.git(self.upstream, "branch", "other", "HEAD^")
        actual = self.manager._run_git

        def overlap(args, **kwargs):
            result = actual(args, **kwargs)
            if args[0] == "fetch" and result[0] == 0:
                self.git(self.checkout, "fetch", "origin", "other")
            return result

        with patch.object(self.manager, "_run_git", side_effect=overlap):
            self.assert_update_detected()
        self.assertEqual(self.git(self.checkout, "rev-parse", "FETCH_HEAD"),
                         self.git(self.checkout, "rev-parse", "HEAD"))
        self.assertFalse(self.git(self.checkout, "for-each-ref", "refs/opticbench/checks"))

    def test_failed_resolution_cleans_private_ref(self):
        actual = self.manager._run_git

        def fail_resolution(args, **kwargs):
            if args[:2] == ["rev-parse", "--verify"] and args[-1].endswith("^{commit}"):
                return 128, "", "cannot resolve"
            return actual(args, **kwargs)

        with patch.object(self.manager, "_run_git", side_effect=fail_resolution):
            result = self.manager.check_for_updates()
        self.assertFalse(result["ok"])
        self.assertFalse(result["can_auto_update"])
        self.assertFalse(self.git(self.checkout, "for-each-ref", "refs/opticbench/checks"))

    def test_cleanup_failure_is_reported(self):
        actual = self.manager._run_git

        def fail_cleanup(args, **kwargs):
            if args[:2] == ["update-ref", "-d"]:
                return 1, "", "ref locked"
            return actual(args, **kwargs)

        with patch.object(self.manager, "_run_git", side_effect=fail_cleanup):
            result = self.manager.check_for_updates()
        self.assertFalse(result["ok"])
        self.assertFalse(result["can_auto_update"])
        self.assertIn("清理", result["error"])

    def test_comparison_error_is_not_latest(self):
        actual_run_git = self.manager._run_git

        def flaky_git(args, **kwargs):
            if args[0] == "rev-list":
                return 128, "", "comparison failed"
            return actual_run_git(args, **kwargs)

        with patch.object(self.manager, "_run_git", side_effect=flaky_git):
            result = self.manager.check_for_updates()
        self.assertFalse(result["ok"], result)
        self.assertFalse(result["can_auto_update"])
        self.assertIn("比较", result["error"])
        self.assertFalse(self.manager.get_status()["last_check"]["ok"])


if __name__ == "__main__":
    unittest.main()
