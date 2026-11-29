"""Exercise publication using disposable repositories and a mocked GitHub transport."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src import git_tools
from src.publication import execute, make_plan
from src.publication_remote import Destination, GitHub, destination_for, github_slug
from src.publication_repo import PublicationError, inspection_for_publication, next_number, repository_state

IDENTITY = {
    "GIT_AUTHOR_NAME": "Publication Fixture", "GIT_AUTHOR_EMAIL": "author@example.invalid",
    "GIT_COMMITTER_NAME": "Publication Fixture", "GIT_COMMITTER_EMAIL": "author@example.invalid",
}


def git(repo: Path, *args: str) -> str:
    """Run fixture-only Git commands with a synthetic identity."""
    return subprocess.run([git_tools.GIT, "-C", str(repo), *args],
                          env={**git_tools._GIT_ENV, **IDENTITY}, check=True,
                          capture_output=True, text=True, timeout=10).stdout.strip()


class LocalGitHub(GitHub):
    """Model GitHub metadata and route writes to a disposable local bare repo."""

    def __init__(self, bare: Path) -> None:
        self.bare = bare
        self.created = False
        self.fail_push = False

    def visibility(self, slug: str) -> str | None:
        assert slug == "fixture/project"
        return "private" if self.created else None

    def create(self, destination: Destination) -> None:
        assert destination.slug == "fixture/project" and destination.visibility == "private"
        git(self.bare, "init", "--bare", "--initial-branch=main")
        self.created = True

    def tip(self, destination: Destination, branch: str) -> str | None:
        return git(self.bare, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}") or None

    def push(self, repo: Path, destination: Destination, branch: str) -> None:
        if self.fail_push:
            raise PublicationError("Fixture push failed.", 17)
        subprocess.run(
            [git_tools.GIT, "-C", str(repo), "-c", f"url.{self.bare.as_uri()}.insteadOf={destination.url}",
             "push", "--set-upstream", "--", destination.name, f"refs/heads/{branch}:refs/heads/{branch}"],
            env={**git_tools._GIT_ENV, "GIT_ALLOW_PROTOCOL": "file"},
            check=True, capture_output=True, timeout=10,
        )


class PublicationTests(unittest.TestCase):
    """Cover approval, exact content, numbering, remote checks and recovery."""

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.repo = self.base / "project"
        self.repo.mkdir()
        bare = self.base / "remote"
        bare.mkdir()
        self.client = LocalGitHub(bare)
        self.allowlist = self.base / "allowlist.json"
        self.allowlist.write_text(json.dumps([str(self.repo)]))
        patcher = patch.object(git_tools, "CONFIG", self.allowlist)
        patcher.start()
        self.addCleanup(patcher.stop)
        identity = patch.dict(os.environ, IDENTITY)
        identity.start()
        self.addCleanup(identity.stop)

    def state(self):
        return repository_state(str(self.repo))

    def destination(self, state=None, slug="fixture/project", visibility="private"):
        state = state or self.state()
        return destination_for(self.client, self.repo, state.initialised, state.branch,
                               "origin", slug, visibility)

    def publish(self, files=("readme.txt",), description="Explain the fixture"):
        plan = make_plan(self.state(), self.destination(), files, description)
        with redirect_stdout(StringIO()) as output:
            execute(self.client, plan, plan.challenge, interactive=True)
        return plan, output.getvalue()

    def test_initialise_exact_files_and_subsequent_update(self) -> None:
        (self.repo / "readme.txt").write_text("Initial content\n")
        (self.repo / "leave.txt").write_text("Keep local\n")
        (self.repo / ".gitignore").write_text("node_modules/\n")
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules" / "ignored").write_text("Ignored\n")
        review = inspection_for_publication(str(self.repo))
        self.assertTrue(review["success"], review)
        self.assertNotIn("node_modules/ignored", self.state().changes)
        self.assertFalse((self.repo / ".git").exists())
        plan, output = self.publish()
        self.assertEqual(plan.message, "ai-proj:1-Explain the fixture")
        self.assertIn("Verified:", output)
        self.assertEqual(git(self.repo, "ls-tree", "--name-only", "HEAD"), "readme.txt")
        self.assertEqual(self.client.tip(plan.destination, "main"), self.state().head)
        (self.repo / "readme.txt").write_text("Updated content\n")
        second, _ = self.publish(description="Update the fixture")
        self.assertEqual(second.message, "ai-proj:2-Update the fixture")
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "@{upstream}"), "origin/main")
        self.assertEqual(set(self.state().changes), {".gitignore", "leave.txt"})

    def test_approval_and_drift_prevent_all_writes(self) -> None:
        content = self.repo / "readme.txt"
        content.write_text("Before approval")
        state = self.state()
        plan = make_plan(state, self.destination(state), ("readme.txt",), "Initial plan")
        for approval, interactive in (("no", True), (plan.challenge, False)):
            with self.assertRaisesRegex(PublicationError, "approval"):
                execute(self.client, plan, approval, interactive=interactive)
        content.write_text("Changed")
        with self.assertRaisesRegex(PublicationError, "changed"):
            execute(self.client, plan, plan.challenge, interactive=True)
        self.assertFalse(self.client.created)
        self.assertFalse((self.repo / ".git").exists())

    def test_existing_index_and_staged_content_verification(self) -> None:
        git(self.repo, "init", "--initial-branch=main")
        (self.repo / "readme.txt").write_bytes(b"Line ending\r\n")
        (self.repo / ".gitattributes").write_text("*.txt text eol=lf\n")
        (self.repo / "elsewhere").write_text("Unrelated\n")
        git(self.repo, "add", "elsewhere")
        state = self.state()
        with self.assertRaisesRegex(PublicationError, "unrelated"):
            make_plan(state, self.destination(state), ("readme.txt",), "Stage")
        plan = make_plan(state, self.destination(state), ("readme.txt", "elsewhere"), "Stage")
        with redirect_stdout(StringIO()), self.assertRaisesRegex(PublicationError, "Staged content"):
            execute(self.client, plan, plan.challenge, interactive=True)
        self.assertIsNone(self.state().head)
        self.assertIsNone(self.client.tip(plan.destination, "main"))

    def test_hard_exclusions_and_review_omitted_files(self) -> None:
        (self.repo / ".env").write_text("example")
        (self.repo / ".env.example").write_text("API_KEY=YOUR_API_KEY\n")
        (self.repo / "evidence").mkdir()
        (self.repo / "evidence" / "fixture.txt").write_text("kind: Secret\n# Synthetic example\n")
        (self.repo / "report.txt").write_text("token: not-a-placeholder\n")
        for number in range(26):
            (self.repo / f"a{number}.txt").write_text("safe example")
        state = self.state()
        destination = self.destination(state)
        self.assertGreater(len(state.changes), len(inspection_for_publication(str(self.repo))["changes"]))
        for path in (".env", "report.txt"):
            with self.assertRaisesRegex(PublicationError, "blocked"):
                make_plan(state, destination, (path,), "Inspect")
        plan = make_plan(state, destination, (".env.example", "evidence/fixture.txt", "a25.txt"), "Inspect")
        self.assertEqual(plan.reviews, ("evidence/fixture.txt",))

    def test_history_numbering_and_blocked_outgoing_history(self) -> None:
        git(self.repo, "init", "--initial-branch=main")
        (self.repo / "readme.txt").write_text("Safe content\n")
        git(self.repo, "add", "readme.txt")
        git(self.repo, "commit", "-m", "ai-proj:8-Previous")
        self.assertEqual(next_number(self.state()), 9)
        (self.repo / ".env").write_text("Blocked material\n")
        git(self.repo, "add", ".env")
        git(self.repo, "commit", "-m", "ai-proj:2-Older number")
        git(self.repo, "rm", ".env")
        git(self.repo, "commit", "-m", "Remove fixture")
        state = self.state()
        self.assertEqual(next_number(state), 9)
        with self.assertRaisesRegex(PublicationError, "history contains blocked"):
            make_plan(state, self.destination(state), (), None, push_only=True)

    def test_failed_push_recovery_keeps_commit_and_no_change_is_a_noop(self) -> None:
        (self.repo / "readme.txt").write_text("New content")
        state = self.state()
        plan = make_plan(state, self.destination(state), ("readme.txt",), "Review content")
        self.client.fail_push = True
        with redirect_stdout(StringIO()) as output, self.assertRaises(PublicationError) as failed:
            execute(self.client, plan, plan.challenge, interactive=True)
        self.assertEqual(failed.exception.status, 17)
        self.assertIn("Preserve it", output.getvalue())
        head = self.state().head
        self.assertIsNotNone(head)
        self.client.fail_push = False
        state = self.state()
        recovery = make_plan(state, self.destination(state), (), None, push_only=True)
        self.assertEqual(recovery.outgoing, (head,))
        self.assertIsNone(recovery.message)
        with redirect_stdout(StringIO()):
            execute(self.client, recovery, recovery.challenge, interactive=True)
        state = self.state()
        self.assertEqual(state.head, head)
        self.assertEqual(next_number(state), 2)
        no_op = make_plan(state, self.destination(state), (), None, push_only=True)
        with redirect_stdout(StringIO()) as output:
            execute(self.client, no_op, no_op.challenge, interactive=True)
        self.assertIn("No writes performed", output.getvalue())

    def test_reject_unauthorised_path_destination_and_nested_project(self) -> None:
        with self.assertRaises(git_tools.InspectionError):
            repository_state(str(self.base))
        for destination in ("https://evil.invalid/fixture/project", "git@github.com:fixture/project",
                            "https://token@github.com/fixture/project"):
            with self.assertRaises(PublicationError):
                github_slug(destination)
        nested = self.repo / "nested"
        nested.mkdir()
        git(nested, "init")
        self.assertFalse(inspection_for_publication(str(self.repo))["success"])
        self.assertFalse(self.client.created)

    def test_github_metadata_and_creation_commands(self) -> None:
        client = GitHub()
        with patch.object(client, "_gh") as cli:
            cli.return_value = b'HTTP/2.0 200 OK\r\n\r\n{"full_name":"fixture/project","visibility":"public"}'
            self.assertEqual(client.visibility("fixture/project"), "public")
            with self.assertRaisesRegex(PublicationError, "visibility"):
                destination_for(client, self.repo, False, "main", "origin", "fixture/project", "private")
            cli.return_value = b'HTTP/2.0 404 Not Found\r\n\r\n{}'
            plan = destination_for(client, self.repo, False, "main", "origin", "fixture/project", "private")
            self.assertTrue(plan.create)
            client.create(plan)
            cli.assert_called_with("repo", "create", "fixture/project", "--private")

    def test_wrapper_preserves_status_and_original_capture(self) -> None:
        stub = self.base / "uv"
        stub.write_text(
            '#!/bin/bash\n'
            'if [[ "$4" == -c ]]; then exit 0; fi\n'
            'printf "original stdout\\n"\n'
            'printf "original stderr\\n" >&2\n'
            'exit 17\n'
        )
        stub.chmod(0o700)
        script = Path(__file__).resolve().parents[1] / "scripts" / "publish.sh"
        result = subprocess.run(
            ["/bin/bash", str(script), str(self.repo)], cwd=self.base,
            env={**os.environ, "PATH": f"{self.base}:/usr/bin:/bin"}, capture_output=True,
            text=True, timeout=10,
        )
        match = re.search(r"Publication reports: (.*)", result.stdout)
        self.assertIsNotNone(match, result.stdout + result.stderr)
        directory = Path(match[1])
        self.addCleanup(shutil.rmtree, directory)
        self.assertEqual(result.returncode, 17)
        self.assertFalse(directory.is_relative_to(self.repo))
        self.assertEqual((directory / "execution.log").read_text(), "original stdout\noriginal stderr\n")


if __name__ == "__main__":
    unittest.main()
