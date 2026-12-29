import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parent.parent


class TestGitHooks(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.linked = self.root / "linked"
        self.repo.mkdir()
        self.run_command("git", "init", "-q", cwd=self.repo)
        self.run_command("git", "config", "user.name", "Test User", cwd=self.repo)
        self.run_command(
            "git", "config", "user.email", "test@example.com", cwd=self.repo
        )
        self.run_command("git", "config", "commit.gpgsign", "false", cwd=self.repo)
        (self.repo / "initial").write_text("initial\n")
        self.run_command("git", "add", "initial", cwd=self.repo)
        self.run_command(
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "Initial",
            cwd=self.repo,
        )
        self.run_command(
            "git", "worktree", "add", "-qb", "linked", str(self.linked), cwd=self.repo
        )

        binaries = self.root / "bin"
        binaries.mkdir()
        gitleaks = binaries / "gitleaks"
        gitleaks.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = version ]; then echo "gitleaks version 8.0"; fi\n'
            'if [ "$1" = git ] && [ "${GITLEAKS_TEST_FAIL:-}" = 1 ]; then exit 1; fi\n'
        )
        gitleaks.chmod(0o755)
        self.environment = dict(os.environ, PATH=f"{binaries}:{os.environ['PATH']}")

    def run_command(self, *command, cwd, check=True):
        return subprocess.run(
            command,
            cwd=cwd,
            env=getattr(self, "environment", None),
            capture_output=True,
            text=True,
            check=check,
        )

    def marker(self, cwd):
        path = self.run_command(
            "git", "rev-parse", "--git-path", ".gitleaks_passed", cwd=cwd
        ).stdout.strip()
        return Path(path) if Path(path).is_absolute() else cwd / path

    def test_installed_hooks_sign_commits_from_normal_and_linked_worktrees(self):
        installer = SOURCE_ROOT / "tools" / "dci-install-git-hooks"
        self.run_command(str(installer), str(self.linked), cwd=self.repo)
        hooks = self.repo / ".git" / "hooks"
        for name in ("pre-commit", "commit-msg", "post-rewrite"):
            self.assertTrue((hooks / name).is_symlink())

        for cwd in (self.linked, self.repo):
            (cwd / "change").write_text("change\n")
            self.run_command("git", "add", "change", cwd=cwd)
            self.run_command("git", "commit", "-qm", "Change", cwd=cwd)
            message = self.run_command(
                "git", "log", "-1", "--format=%B", cwd=cwd
            ).stdout
            self.assertIn("Gitleaks-Sign:", message)
            self.assertIn("Gitleaks-Hash:", message)
            self.assertFalse(self.marker(cwd).exists())

    def test_installer_accepts_normal_checkout(self):
        installer = SOURCE_ROOT / "tools" / "dci-install-git-hooks"
        self.run_command(str(installer), str(self.repo), cwd=self.linked)
        self.assertTrue((self.repo / ".git" / "hooks" / "commit-msg").is_symlink())

    def test_installer_honors_core_hooks_path(self):
        custom = self.root / "custom-hooks"
        self.run_command("git", "config", "core.hooksPath", str(custom), cwd=self.repo)
        installer = SOURCE_ROOT / "tools" / "dci-install-git-hooks"
        self.run_command(str(installer), str(self.repo), cwd=self.repo)
        for name in ("pre-commit", "commit-msg", "post-rewrite"):
            self.assertTrue((custom / name).is_symlink())

        # git must actually run the hooks from the configured directory
        (self.repo / "custom").write_text("custom\n")
        self.run_command("git", "add", "custom", cwd=self.repo)
        self.run_command("git", "commit", "-qm", "Custom", cwd=self.repo)
        message = self.run_command(
            "git", "log", "-1", "--format=%B", cwd=self.repo
        ).stdout
        self.assertIn("Gitleaks-Sign:", message)

    def test_installer_replaces_broken_symlinks(self):
        hooks = self.repo / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        (hooks / "pre-commit").symlink_to(self.root / "removed" / "pre-commit")
        installer = SOURCE_ROOT / "tools" / "dci-install-git-hooks"
        result = self.run_command(str(installer), str(self.repo), cwd=self.repo)
        self.assertIn("Replacing broken symlink pre-commit", result.stdout)
        self.assertTrue((hooks / "pre-commit").is_symlink())
        self.assertTrue((hooks / "pre-commit").exists())

    def test_precommit_markers_are_private_to_each_worktree(self):
        precommit = SOURCE_ROOT / "hooks" / "pre-commit"
        commit_msg = SOURCE_ROOT / "hooks" / "commit-msg"
        for cwd in (self.repo, self.linked):
            self.run_command(str(precommit), cwd=cwd)
            self.assertTrue(self.marker(cwd).is_file())

        message = self.root / "message"
        message.write_text("Change\n")
        self.run_command(str(commit_msg), str(message), cwd=self.linked)
        self.assertFalse(self.marker(self.linked).exists())
        self.assertTrue(self.marker(self.repo).exists())
        self.assertIn("Gitleaks-Sign:", message.read_text())

        self.environment["GITLEAKS_TEST_FAIL"] = "1"
        result = self.run_command(str(precommit), cwd=self.repo, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.marker(self.repo).exists())

    def test_precommit_framework_hook_installs_and_signs_in_worktree(self):
        precommit = SOURCE_ROOT / ".pre-commit-hooks" / "gitleaks-with-signature.sh"
        hook_source = self.linked / ".pre-commit-hooks"
        hook_source.mkdir()
        shutil.copy2(
            SOURCE_ROOT / ".pre-commit-hooks" / "append-gitleaks-signature.sh",
            hook_source / "append-gitleaks-signature.sh",
        )
        result = self.run_command(str(precommit), cwd=self.linked)
        installed = self.repo / ".git" / "hooks" / "commit-msg"
        self.assertTrue(installed.is_file(), result.stderr)
        self.assertFalse(installed.is_symlink())
        self.assertTrue(os.access(installed, os.X_OK))
        self.assertTrue(self.marker(self.linked).is_file())

        message = self.root / "message"
        message.write_text("Change\n")
        self.run_command(str(installed), str(message), cwd=self.linked)
        self.assertIn("Gitleaks-Sign:", message.read_text())
        self.assertFalse(self.marker(self.linked).exists())

        self.marker(self.linked).write_text("stale\n")
        self.environment["GITLEAKS_TEST_FAIL"] = "1"
        result = self.run_command(str(precommit), cwd=self.linked, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.marker(self.linked).exists())

    def test_precommit_framework_hook_replaces_broken_commit_msg_symlink(self):
        precommit = SOURCE_ROOT / ".pre-commit-hooks" / "gitleaks-with-signature.sh"
        hook_source = self.linked / ".pre-commit-hooks"
        hook_source.mkdir()
        shutil.copy2(
            SOURCE_ROOT / ".pre-commit-hooks" / "append-gitleaks-signature.sh",
            hook_source / "append-gitleaks-signature.sh",
        )
        installed = self.repo / ".git" / "hooks" / "commit-msg"
        installed.parent.mkdir(parents=True, exist_ok=True)
        installed.symlink_to(self.root / "removed" / "commit-msg")
        self.assertFalse(installed.exists())

        self.run_command(str(precommit), cwd=self.linked)

        self.assertTrue(installed.is_file())
        self.assertFalse(installed.is_symlink())
        message = self.root / "message"
        message.write_text("Change\n")
        self.run_command(str(installed), str(message), cwd=self.linked)
        self.assertIn("Gitleaks-Sign:", message.read_text())

    def test_precommit_framework_hook_tolerates_missing_commit_msg_source(self):
        precommit = SOURCE_ROOT / ".pre-commit-hooks" / "gitleaks-with-signature.sh"
        # Simulate a consuming repo that vendored only gitleaks-with-signature.sh
        (self.linked / ".pre-commit-hooks").mkdir()

        result = self.run_command(str(precommit), cwd=self.linked, check=False)

        self.assertEqual(result.returncode, 0)
        self.assertIn("Warning", result.stderr)
        self.assertTrue(self.marker(self.linked).is_file())
        self.assertFalse((self.repo / ".git" / "hooks" / "commit-msg").exists())


if __name__ == "__main__":
    unittest.main()
