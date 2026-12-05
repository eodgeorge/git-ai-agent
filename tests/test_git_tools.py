"""Exercise the inspector against disposable Git repositories."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from time import monotonic
from unittest.mock import patch

from src import git_tools
from src.fingerprint import fingerprint
from src.security import filtered_text


def _github_signature_fixture() -> str:
    """Return a deliberately repetitive non-functional signature for filter tests."""
    return "ghp_" + "a" * 32


class RepositoryTests(unittest.TestCase):
    """Check local authorisation, bounded inspection and Git read-only behaviour."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.repo = self.directory / "repo"
        self.repo.mkdir()
        allowlist = self.directory / "allowlist.json"
        allowlist.write_text(json.dumps([str(self.repo)]))
        config_patch = patch.object(git_tools, "CONFIG", allowlist)
        config_patch.start()
        self.addCleanup(config_patch.stop)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Fixture")
        self.write("main.txt", "Before\n")
        self.write(".gitignore", "*.ignored\n.env\n")
        self.write(".env", "fixture only")
        self.git("add", ".")
        self.git("add", "-f", ".env")
        self.git("commit", "-qm", "Fixture")

    def git(self, *args: str) -> None:
        subprocess.run(
            [git_tools.GIT, "-C", str(self.repo), *args],
            env=git_tools._GIT_ENV, check=True, capture_output=True,
        )

    def write(self, name: str, content: str) -> Path:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def inspect(self) -> dict:
        return git_tools.git_status(str(self.repo))

    def snapshot(self) -> dict:
        return {
            path.relative_to(self.repo): (path.stat().st_mtime_ns, path.read_bytes())
            for path in self.repo.rglob("*") if path.is_file()
        }

    def test_changes_and_ignore_rules_without_writes(self) -> None:
        self.write("main.txt", "Staged\n")
        self.git("add", "main.txt")
        self.write("main.txt", "Unstaged\n")
        self.write("evidence/results.json", '{"state": "healthy"}')
        self.write("evidence/observations.log", "Synthetic lab observation")
        self.write("reports/notes.txt", "Synthetic lab report")
        self.write("private.ignored", "omitted")
        before = self.snapshot()
        result = self.inspect()
        self.assertTrue(result["success"], result)
        self.assertEqual(result["branch"], "main")
        items = {item["path"]: item for item in result["changes"]}
        self.assertEqual(set(items), {
            "main.txt", "reports/notes.txt", "evidence/results.json", "evidence/observations.log",
        })
        self.assertIn("+Staged", items["main.txt"]["evidence"]["staged"])
        self.assertIn("+Unstaged", items["main.txt"]["evidence"]["unstaged"])
        self.assertEqual(items["reports/notes.txt"]["recommendation"], "stage candidate")
        self.assertEqual(items["evidence/observations.log"]["recommendation"], "stage candidate")
        self.assertEqual(result["tracked_findings"][0]["path"], ".env")
        self.assertEqual(self.snapshot(), before)

    def test_authorisation_and_exact_root(self) -> None:
        subdirectory = self.repo / "sub"
        subdirectory.mkdir()
        link = self.directory / "alias"
        link.symlink_to(self.repo, target_is_directory=True)
        for path in (self.directory, subdirectory, link, self.repo / ".." / "repo"):
            self.assertFalse(git_tools.git_status(str(path))["success"])
        git_tools.CONFIG.write_text(json.dumps([str(subdirectory), str(link)]))
        self.assertFalse(git_tools.git_status(str(subdirectory))["success"])
        self.assertFalse(git_tools.git_status(str(link))["success"])

    def test_symlinks_and_nested_gitfile(self) -> None:
        outside = self.directory / "outside.txt"
        outside.write_text("external file sentinel")
        (self.repo / "link").symlink_to(outside)
        result = self.inspect()
        self.assertTrue(result["success"], result)
        self.assertNotIn("external file sentinel", json.dumps(result))
        self.assertEqual(result["changes"][0]["recommendation"], "review")
        with self.assertRaises(git_tools.InspectionError):
            git_tools._worktree_file(self.repo, "link", read=True)
        self.write("nested/.git", f"gitdir: {self.directory}")
        self.assertIn("Nested Git metadata", self.inspect()["error"])

    def test_symlinked_git_metadata_is_rejected(self) -> None:
        metadata = self.repo / ".git"
        elsewhere = self.directory / "metadata"
        metadata.rename(elsewhere)
        metadata.symlink_to(elsewhere, target_is_directory=True)
        self.assertFalse(self.inspect()["success"])

    def test_commands_and_executable_config(self) -> None:
        for operation in ("add", "commit", "push", "reset", "checkout"):
            with self.assertRaises(git_tools.InspectionError):
                git_tools._git(self.repo, operation)
        with self.assertRaises(git_tools.InspectionError):
            git_tools._git(self.repo, "diff", path="../outside")
        with patch.object(git_tools, "_read_process", return_value=b"") as run:
            git_tools._git(self.repo, "diff", path="--output=unexpected", staged=True)
            argv = run.call_args.args[0]
            self.assertEqual(argv[-2:], ["--", "--output=unexpected"])
            self.assertIn("--literal-pathspecs", argv)
            self.assertIn("--no-ext-diff", argv)
            self.assertIn("--no-textconv", argv)
        marker = self.directory / "helper-ran"
        self.git("config", "filter.fixture.clean", f"touch {marker}")
        self.assertFalse(self.inspect()["success"])
        self.assertFalse(marker.exists())

    def test_vscode_merge_base_is_inert_branch_metadata(self) -> None:
        marker = self.directory / "editor-value-ran"
        branches = ("ai-proj/live-kubernetes-integration", "ai-proj/branch-pr-management",
                    "feature/nested/change.v2")
        for branch in branches:
            self.git("config", f"branch.{branch}.vscode-merge-base", f"!touch {marker}")
        self.git("switch", "-c", branches[0])
        before = self.snapshot()
        result = self.inspect()
        self.assertTrue(result["success"], result)
        self.assertEqual(result["branch"], branches[0])
        self.assertIsNone(result["upstream"])
        self.assertFalse(marker.exists())
        self.assertEqual(self.snapshot(), before)

    def test_unsupported_config_is_rejected_with_safe_key_labels(self) -> None:
        marker = self.directory / "helper-ran"
        token = _github_signature_fixture()
        cases = {
            "alias.run": "alias.run",
            "credential.helper": "credential.helper",
            "core.fsmonitor": "core.fsmonitor",
            "core.worktree": "core.worktree",
            "include.path": "include.path",
            "includeif.onbranch:main.path": "[withheld key]",
            "url.https://other.invalid/.insteadof": "[withheld key]",
            "branch.ai-proj/fixture.vscode-merge-base-extra": "branch.ai-proj/fixture.vscode-merge-base-extra",
            "branch.ai-proj/fixture.description": "branch.ai-proj/fixture.description",
            "branch.ai-proj//fixture.vscode-merge-base": "branch.ai-proj//fixture.vscode-merge-base",
            "branch.ai-proj/.hidden.vscode-merge-base": "branch.ai-proj/.hidden.vscode-merge-base",
            "branch.ai-proj/fixture.lock.vscode-merge-base": "branch.ai-proj/fixture.lock.vscode-merge-base",
            f"branch.{token}.description": "[withheld key]",
            f"branch.{'a' * 100}.description": "[withheld key]",
        }
        config = self.repo / ".git" / "config"
        original = config.read_bytes()
        for key, label in cases.items():
            with self.subTest(key=label):
                config.write_bytes(original)
                self.git("config", "--file", str(config), key, f"!touch {marker} {token}")
                with self.assertRaises(git_tools.UnsupportedGitConfig) as rejected:
                    git_tools._verify_metadata(self.repo, monotonic() + 5)
                self.assertEqual(rejected.exception.key_label, label)
                self.assertEqual(str(rejected.exception), "Repository has unsupported Git configuration")
                self.assertFalse(marker.exists())
        self.assertEqual(git_tools.UnsupportedGitConfig(b"branch.test\x1b.description").key_label, "[withheld key]")

    def test_inherited_git_environment_is_ignored(self) -> None:
        with patch.dict(os.environ, {"GIT_DIR": "/missing", "GIT_EXTERNAL_DIFF": "/missing"}):
            self.assertTrue(self.inspect()["success"])

    def test_secret_content_and_filename_are_withheld(self) -> None:
        token = _github_signature_fixture()
        self.write("main.txt", f"token: {token}\n")
        self.git("add", "main.txt")
        self.write("main.txt", "ready\n")
        self.write(f"check-{token}.txt", "example")
        self.write("cloud.json", '{"private_key": "placeholder"}')
        self.write("private.pem", "redaction fixture")
        self.write("reports/k8s.yaml", "kind: Secret\ndata:\n  example: eHl6\n")
        result = self.inspect()
        self.assertTrue(result["success"], result)
        self.assertNotIn(token, json.dumps(result))
        self.assertNotIn("redaction fixture", json.dumps(result))
        self.assertNotIn("eHl6", json.dumps(result))
        self.assertTrue(all("evidence" not in item for item in result["changes"]))
        # A correctly framed text block with a payload that cannot decode to a key.
        pem_label = "PRIVATE KEY"
        specimen = f"-----BEGIN {pem_label}-----\nnot-base64!\n-----END {pem_label}-----"
        self.assertIsNone(filtered_text(specimen.encode())[0])

    def test_size_entry_and_pipe_limits(self) -> None:
        self.write("main.txt", "x" * (git_tools.MAX_FILE + 1))
        self.write("oversized.txt", "y" * (git_tools.MAX_FILE + 1))
        items = self.inspect()["changes"]
        self.assertTrue(all("size limit" in item["findings"][0] for item in items))
        with patch.object(git_tools, "MAX_FILES", 1):
            result = self.inspect()
            self.assertEqual(len(result["changes"]), 1)
            self.assertIn("omitted", result["limitations"][-1])
        with self.assertRaisesRegex(git_tools.InspectionError, "exceeded"):
            git_tools._read_process(["/usr/bin/printf", "%s", "12345"], 4, 1)
        with self.assertRaisesRegex(git_tools.InspectionError, "timed out"):
            git_tools._read_process(["/usr/bin/sleep", "1"], 4, 0.02)
        with patch.object(git_tools, "MAX_DIFF", 10):
            self.write("main.txt", "small edit\n")
            finding = self.inspect()["changes"][0]["findings"][0]
            self.assertIn("discarded", finding)

    def test_prunes_ignored_dependencies_and_keeps_indexed_paths(self) -> None:
        self.write(".gitignore", "node_modules/\n.venv/\n.cache/\nfixtures/\n")
        self.write("node_modules/published/fixture.txt", "Original\n")
        self.git("add", "-f", "node_modules/published/fixture.txt")
        self.write("node_modules/published/fixture.txt", "Changed\n")
        self.write("fixtures/kept.txt", "Original\n")
        self.git("add", "-f", "fixtures/kept.txt")
        self.write("fixtures/kept.txt", "Changed\n")
        self.write("node_modules/unrelated/.git", "gitdir: /unavailable")
        for directory in ("node_modules", ".venv", ".cache"):
            for number in range(30):
                self.write(f"{directory}/deep/{number}/dependency.txt", "ignored")
        self.write("evidence/notes.log", "synthetic finding")
        self.write("reports/summary.txt", "synthetic report")
        self.write(":(glob)literal.txt", "literal filename")

        with patch.object(git_tools, "MAX_WORKTREE_ENTRIES", 20):
            result = self.inspect()
        self.assertTrue(result["success"], result)
        items = {item["path"]: item for item in result["changes"]}
        self.assertEqual(items["node_modules/published/fixture.txt"]["recommendation"], "review")
        self.assertIn("+Changed", items["fixtures/kept.txt"]["evidence"]["unstaged"])
        self.assertIn("evidence", items["evidence/notes.log"])
        self.assertIn("evidence", items["reports/summary.txt"])
        self.assertIn(":(glob)literal.txt", items)
        self.assertIn("node_modules/published/fixture.txt", {
            item["path"] for item in result["tracked_findings"]
        })
        self.assertFalse(any("/deep/" in path for path in items))
        with patch.object(git_tools, "MAX_FILES", 2):
            self.assertEqual(
                [item["path"] for item in self.inspect()["changes"]],
                ["evidence/notes.log", "reports/summary.txt"],
            )
        with patch.object(git_tools, "MAX_WORKTREE_ENTRIES", 1):
            self.assertIn("entry limit", self.inspect()["error"])
        with self.assertRaisesRegex(git_tools.InspectionError, "deadline"):
            git_tools._discover_worktree(self.repo, set(), monotonic() - 1)

        self.write("node_modules/published/.git", "gitdir: /unavailable")
        self.assertIn("Nested Git metadata", self.inspect()["error"])

    def test_fingerprint_covers_relevant_changes_and_never_follows_symlinks(self) -> None:
        self.write(".gitignore", "*.ignored\n")
        ignored = self.write("scratch.ignored", "before")
        self.write("published.txt", "original")
        outside = self.directory / "outside"
        outside.write_text("external")
        (self.repo / "link").symlink_to(outside)

        initial = fingerprint(str(self.repo))
        ignored.write_text("ignored change")
        outside.write_text("external change")
        self.assertEqual(fingerprint(str(self.repo)), initial)
        self.write("published.txt", "changed")
        edited = fingerprint(str(self.repo))
        self.assertNotEqual(edited, initial)
        self.git("add", "published.txt")
        staged = fingerprint(str(self.repo))
        self.assertNotEqual(staged, edited)
        self.git("branch", "another")
        branched = fingerprint(str(self.repo))
        self.assertNotEqual(branched, staged)
        self.git("symbolic-ref", "HEAD", "refs/heads/another")
        self.assertNotEqual(fingerprint(str(self.repo)), branched)

    def test_acceptance_captures_output_and_checks_status_and_fingerprint(self) -> None:
        script = Path(__file__).resolve().parents[1] / "scripts" / "acceptance.sh"
        stub = self.directory / "uv"
        stub.write_text(
            '#!/bin/bash\n'
            'if [[ "$5" == src.fingerprint ]]; then cat ./--no-sync.digest; exit $?; fi\n'
            'if [[ "$5" == src.acceptance_session ]]; then\n'
            '    if [[ "$6" == create ]]; then printf "fixture-session\\n"; exit 0; fi\n'
            '    [[ "$7" == fixture-session && -f "$8" && "$REVIEW_OK" == 1 ]]; exit $?\n'
            'fi\n'
            'printf "original stdout\\n"\n'
            'printf "original stderr\\n" >&2\n'
            'if [[ "$CHANGE_DIGEST" == 1 ]]; then printf changed > ./--no-sync.digest; fi\n'
            'exit "$CLIENT_EXIT"\n'
        )
        # The digest file lives outside the disposable target repository.
        digest = self.directory / "--no-sync.digest"
        stub.chmod(0o700)
        for code, complete, drift, expected in ((17, 0, 0, 17), (0, 0, 0, 3), (0, 1, 1, 2), (0, 1, 0, 0)):
            with self.subTest(client=code, complete=complete, drift=drift):
                digest.write_text("baseline")
                result = subprocess.run(
                    ["/bin/bash", str(script), str(self.repo)], cwd=self.directory,
                    env={**os.environ, "PATH": f"{self.directory}:/usr/bin:/bin",
                         "CLIENT_EXIT": str(code), "REVIEW_OK": str(complete),
                         "CHANGE_DIGEST": str(drift)},
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, expected, result)
                self.assertIn("changed" if drift else "fingerprints match", result.stdout + result.stderr)
                log, = self.directory.glob("acceptance.*.log")
                expected_output = "original stdout\noriginal stderr\n"
                self.assertEqual(log.read_text(), expected_output)
                log.unlink()


if __name__ == "__main__":
    unittest.main()
