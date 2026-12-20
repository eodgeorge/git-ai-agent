"""Exercise publication using disposable repositories and a mocked GitHub transport."""

from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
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
from urllib.error import HTTPError, URLError
from urllib.parse import urlunsplit

from src import git_tools
from src.acceptance_session import COMPLETION_KEY, METADATA_KEY
from src.publication import _recommend, _resolve, _review_findings, _verify_stage, execute, main, make_plan
from src.publication_pr import execute_pr, make_pr_plan, read_test_evidence
from src.publication_remote import Destination, GitHub, destination_for, github_slug
from src.publication_repo import (
    PublicationError, inspection_for_publication, next_number, publication_risk, repository_state,
)
from src.security import filtered_text

ACCOUNT = b"""apiVersion: v1
kind: ServiceAccount
metadata:
  name: investigator
automountServiceAccountToken: false
"""
PATCH = b"""- op: replace
  path: /metadata/name
  value: ai-proj-k8s-dev-investigator
- op: add
  path: /metadata/namespace
  value: ai-proj-k8s-dev
- op: add
  path: /metadata/annotations
  value:
    iam.gke.io/gcp-service-account: ai-proj-k8s-dev-runtime@example-project.iam.gserviceaccount.com
"""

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
        self.push_calls = 0
        self.protected_branches = {"main"}
        self.prs = []
        self.post_calls = 0
        self.post_failure = None
        self.comparison = {"status": "ahead", "ahead_by": 1, "file_count": 1}

    def visibility(self, slug: str) -> str | None:
        assert slug == "fixture/project"
        return "private" if self.created else None

    def create(self, destination: Destination) -> None:
        assert destination.slug == "fixture/project" and destination.visibility == "private"
        git(self.bare, "init", "--bare", "--initial-branch=main")
        self.created = True

    def protected(self, destination: Destination, branch: str) -> bool:
        return branch in self.protected_branches

    def _env(self) -> dict[str, str]:
        return {**git_tools._GIT_ENV, "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"url.{self.bare.as_uri()}.insteadOf",
                "GIT_CONFIG_VALUE_0": "https://github.com/fixture/project.git"}

    def _push_location(self, repo: Path, destination: Destination) -> str:
        super()._push_location(repo, destination)
        return self.bare.as_uri()

    def push(self, repo: Path, destination: Destination, branch: str, commit: str) -> None:
        self.push_calls += 1
        if self.fail_push:
            raise PublicationError("Fixture push failed.", 17)
        super().push(repo, destination, branch, commit)

    def api(self, method: str, endpoint: str, *fields: str) -> object:
        assert endpoint.startswith("repos/fixture/project/")
        if "/compare/" in endpoint:
            return self.comparison
        assert endpoint == "repos/fixture/project/pulls"
        if method == "GET":
            assert "state=open" in fields
            return list(self.prs)
        assert method == "POST"
        self.post_calls += 1
        if self.post_failure == "before":
            raise PublicationError("Fixture PR failure.", 19)
        payload = dict(field.split("=", 1) for field in fields if "=" in field)
        assert payload["title"] and payload["body"]
        head, base = payload["head"], payload["base"]
        destination = Destination("origin", "fixture/project", "private", False, False, None)
        result = {
            "number": 1, "html_url": "https://github.com/fixture/project/pull/1", "state": "open",
            "head": {"repo": {"full_name": "fixture/project"}, "ref": head,
                     "sha": self.tip(destination, head)},
            "base": {"repo": {"full_name": "fixture/project"}, "ref": base},
        }
        self.prs.append(result)
        if self.post_failure == "after":
            raise KeyboardInterrupt
        return result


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
        state = self.state()
        plan = make_plan(state, self.destination(), files, description, bootstrap=state.branch == "main")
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
        git(self.repo, "switch", "-c", "ai-proj/fixture")
        self.assertEqual(self.state().upstream, ())
        (self.repo / "readme.txt").write_text("Updated content\n")
        second, _ = self.publish(description="Update the fixture")
        self.assertEqual(second.message, "ai-proj:2-Update the fixture")
        self.assertIsNone(second.destination.tip)
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "@{upstream}"), "origin/ai-proj/fixture")
        (self.repo / "readme.txt").write_text("Tracking branch update\n")
        third, _ = self.publish(description="Update the tracking branch")
        self.assertEqual(third.message, "ai-proj:3-Update the tracking branch")
        self.assertIsNotNone(third.destination.tip)
        self.assertEqual(set(self.state().changes), {".gitignore", "leave.txt"})

    def test_approval_and_drift_prevent_all_writes(self) -> None:
        content = self.repo / "readme.txt"
        content.write_text("Before approval")
        state = self.state()
        plan = make_plan(state, self.destination(state), ("readme.txt",), "Initial plan", bootstrap=True)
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
            make_plan(state, self.destination(state), ("readme.txt",), "Stage", bootstrap=True)
        plan = make_plan(state, self.destination(state), ("readme.txt", "elsewhere"), "Stage", bootstrap=True)
        with redirect_stdout(StringIO()), self.assertRaisesRegex(PublicationError, "Staged content"):
            execute(self.client, plan, plan.challenge, interactive=True)
        self.assertIsNone(self.state().head)
        self.assertIsNone(self.client.tip(plan.destination, "main"))

    def test_local_finding_review_requires_each_exact_decision(self):
        self.published_feature(publish=False)
        path = self.repo / "example.py"
        field = "token"
        path.write_text(f'{field} = "synthetic-value"\nclient({field}="other-value")\n')
        state = self.state()
        dest = self.destination()
        selected = (path.name,)
        out = StringIO()

        def answer(prompt):
            return "RESOLVE FIXTURE " + out.getvalue().split("Finding ID ")[-1].splitlines()[0]

        with (patch("sys.stdin.isatty", return_value=True), redirect_stdout(out)):
            with patch("builtins.input", return_value="RESOLVE FIXTURE wrong"), self.assertRaises(PublicationError):
                _resolve(state, path.name)
            with patch("builtins.input", side_effect=answer):
                decisions = _resolve(state, path.name)
        self.assertEqual(len(decisions), 2)
        self.assertNotEqual(decisions[0].finding_id, decisions[1].finding_id)
        self.assertNotIn("synthetic-value", out.getvalue())
        for invalid in ((), decisions[:1], decisions[::-1], (decisions[0],) * 2):
            with self.assertRaises(PublicationError):
                make_plan(state, dest, selected, "Fixture", resolutions=invalid)
        plan = make_plan(state, dest, selected, "Fixture", resolutions=decisions)
        self.assertEqual(plan.reviews, selected)
        with self.assertRaisesRegex(PublicationError, "approval"):
            execute(self.client, plan, decisions[0].finding_id, interactive=True)
        first, second = decisions
        for invalid in ((), (first,), (first, first), (replace(first, justification=""), second),
                        (replace(first, finding=second.finding), second),
                        (replace(first, digest="0" * 64), second)):
            altered = replace(plan, resolutions=invalid)
            self.assertNotEqual(plan.challenge, altered.challenge)
            with (self.subTest(count=len(invalid)), patch("src.publication._stage_paths") as stage,
                  patch("src.publication.git_write") as write):
                with self.assertRaises(PublicationError):
                    execute(self.client, altered, altered.challenge, interactive=True)
                stage.assert_not_called()
                write.assert_not_called()
        path.write_text(path.read_text() + "# unrelated change\n")
        with self.assertRaises(PublicationError):
            make_plan(self.state(), dest, selected, "Fixture", resolutions=decisions)
        with self.assertRaisesRegex(PublicationError, "changed"):
            execute(self.client, plan, plan.challenge, interactive=True)
        self.assertEqual(self.state().head, state.head)
        self.assertFalse(self.state().staged)

    def test_resolution_cannot_transfer_to_identical_file_or_outgoing_history(self):
        self.published_feature(publish=False)
        field = "password"
        for name in ("one.txt", "two.txt"):
            (self.repo / name).write_text(f"{field}=synthetic-value\n")
        state = self.state()
        dest = self.destination()
        out = StringIO()
        with (patch("sys.stdin.isatty", return_value=True), redirect_stdout(out),
              patch("builtins.input", side_effect=lambda _: "RESOLVE FIXTURE " +
                    out.getvalue().split("Finding ID ")[-1].splitlines()[0])):
            decisions = _resolve(state, "one.txt")
        for paths in (("two.txt",), ("one.txt", "two.txt"), ("readme.txt",)):
            with self.subTest(paths=paths), self.assertRaises(PublicationError):
                make_plan(state, dest, paths, "Fixture", resolutions=decisions)
        with self.assertRaises(PublicationError):
            make_plan(state, dest, ("two.txt",), "Fixture",
                      resolutions=(replace(decisions[0], path="two.txt"),))
        git(self.repo, "add", "one.txt")
        git(self.repo, "commit", "-m", "Unpublished example")
        with self.assertRaisesRegex(PublicationError, "Outgoing history contains blocked content"):
            make_plan(self.state(), dest, (), None, push_only=True)

    def test_finding_review_rejects_missing_or_ambiguous_input(self):
        field = "password"
        name = "example.txt"
        (self.repo / name).write_text(f"{field}=synthetic-value\n")
        state = self.state()
        out = StringIO()
        with patch("sys.stdin.isatty", return_value=True), redirect_stdout(out):
            for response in ("", "REVIEWED", "RESOLVE UNKNOWN {id}", "RESOLVE FIXTURE {id} extra",
                             "RESOLVE FIXTURE {id} RESOLVE RUNTIME {id}"):
                def answer(prompt, template=response):
                    code = out.getvalue().split("Finding ID ")[-1].splitlines()[0]
                    return template.format(id=code)
                with (self.subTest(response=response), patch("builtins.input", side_effect=answer),
                      self.assertRaises(PublicationError)):
                    _resolve(state, name)

    def test_finding_review_never_clears_hard_exclusions(self):
        field = "password"
        for name, tail in (
            (".env", b""),
            ("example.py", b"bad("),
            ("binary.txt", b"\xff"),
            ("mixed.txt", b"ghp_" + b"x" * 32),
            ("mixed.txt", b"kind: Secret\ndata:\n  key: sample"),
            ("mixed.txt", b"https://" + b"demo:demo@real.example.org"),
            ("mixed.txt", b"https://" + b"demo:demo@example.invalid'@remote.example/"),
            *(("mixed.txt", b"-----BEGIN " + label + b"-----")
              for label in (b"PGP PRIVATE KEY BLOCK", b"PGP MESSAGE", b"PRIVATE KEY")),
            ("mixed.txt", b"\x00"),
            (".git-credentials", b""),
            ("repositories.local.json", b""),
        ):
            with self.subTest(name=name):
                (self.repo / name).write_bytes(f'{field} = "sample"\n'.encode() + tail)
                with (patch("sys.stdin.isatty", return_value=True), patch("builtins.input") as prompt,
                      self.assertRaises(PublicationError)):
                    _resolve(self.state(), name)
                prompt.assert_not_called()

    def test_reserved_example_url_still_requires_interactive_review(self):
        path = self.repo / "guide.md"
        url = urlunsplit(("https", "demo:sample@example.invalid", "/", "", ""))
        path.write_text(url)
        state = self.state()
        with patch("sys.stdin.isatty", return_value=False), self.assertRaises(PublicationError):
            _resolve(state, path.name)
        out = StringIO()
        with (patch("sys.stdin.isatty", return_value=True), redirect_stdout(out),
              patch("builtins.input", side_effect=lambda _: "RESOLVE FIXTURE " +
                    out.getvalue().split("Finding ID ")[-1].splitlines()[0])):
            decisions = _resolve(state, path.name)
        self.assertEqual(len(decisions), 1)
        self.assertNotIn(url, out.getvalue())
        self.assertIsNone(filtered_text(path.read_bytes(), path=path.name)[0])
        self.assertIsNotNone(publication_risk(path.name, path.read_bytes()))
        path.write_text(url + "\n" + "ghp_" + "x" * 32)
        with patch("sys.stdin.isatty", return_value=True), self.assertRaises(PublicationError):
            _resolve(self.state(), path.name)

    def _batch_review(self, answer, *, confirm=None, during=None):
        state = self.state()
        paths = sorted(state.changes)
        out = StringIO()

        def respond(prompt):
            if prompt.startswith("Enter group reasons"):
                return answer
            self.assertEqual(prompt, "Batch approval: ")
            if during:
                during()
            if confirm is not None:
                return confirm
            return out.getvalue().split("Type exactly: ")[-1].splitlines()[0]

        with (patch("sys.stdin.isatty", return_value=True), redirect_stdout(out),
              patch("builtins.input", side_effect=respond)):
            decisions = _review_findings(state, paths, set(paths))
        return decisions, out.getvalue()

    def test_batch_groups_preserve_all_ids_and_bind_decisions(self):
        field = "password"
        url = urlunsplit(("https", "demo:sample@example.invalid", "/", "", ""))
        (self.repo / "a.py").write_text(f'endpoint = "{url}"\n{field} = "demo"\n')
        (self.repo / "b.txt").write_text(f"{field}=example-value\n")
        (self.repo / ".env").write_text("private content")
        decisions, output = self._batch_review("1-2=FIXTURE 3=DETECTOR")
        self.assertEqual(len(decisions), 4)
        self.assertEqual(output.count("Group 1  line 1"), 1)
        self.assertEqual(output.count("Type exactly: RESOLVE BATCH "), 1)
        self.assertEqual(len({item.finding_id for item in decisions}), 4)
        self.assertEqual(len({item.approval for item in decisions}), 1)
        for item in decisions:
            self.assertIn(item.finding_id, output)
        for hidden in (url, "private content", "example-value"):
            self.assertNotIn(hidden, output)
        state = self.state()
        dest = self.destination(state)
        selected = ("a.py", "b.txt")
        plan = make_plan(state, dest, selected, "Review", bootstrap=True, resolutions=decisions)
        self.assertEqual(plan.resolutions, decisions)
        self.assertNotEqual(plan.challenge, decisions[0].approval)
        with self.assertRaises(PublicationError):
            execute(self.client, plan, decisions[0].approval, interactive=True)
        for changed in (decisions[:-1], decisions[::-1], decisions + decisions[:1],
                        (replace(decisions[0], justification="RUNTIME"), *decisions[1:]),
                        (replace(decisions[0], approval=""), *decisions[1:])):
            with self.assertRaises(PublicationError):
                make_plan(state, dest, selected, "Review", bootstrap=True, resolutions=changed)
            altered = replace(plan, resolutions=changed)
            with self.assertRaises(PublicationError):
                execute(self.client, altered, altered.challenge, interactive=True)
        with self.assertRaises(PublicationError):
            make_plan(state, dest, ("a.py",), "Review", bootstrap=True, resolutions=decisions[:-1])
        with self.assertRaises(PublicationError):
            make_plan(state, dest, (*selected, ".env"), "Review", bootstrap=True, resolutions=decisions)
        subset, _ = self._batch_review("3=DETECTOR")
        self.assertEqual([item.path for item in subset], ["b.txt"])
        self.assertNotEqual(subset[0].approval, decisions[0].approval)
        with self.assertRaises(PublicationError):
            make_plan(state, dest, selected, "Review", bootstrap=True, resolutions=subset)
        self.assertFalse(self.client.created)
        self.assertFalse((self.repo / ".git").exists())

    def test_batch_rejects_invalid_ambiguous_stale_or_unauthorised_approval(self):
        path = self.repo / "example.txt"
        field = "password"
        path.write_text(f"{field}=alpha\n{field}=beta\n")
        for invalid in ("", "1=FIXTURE", "1-2=UNKNOWN", "0=DETECTOR", "1-3=FIXTURE",
                        "2-1=FIXTURE", "1-2=RUNTIME 2=FIXTURE", "1-2=FIXTURE 1=FIXTURE",
                        "01-2=FIXTURE", "1=DETECTOR,2=FIXTURE", "ALL=FIXTURE"):
            with self.subTest(invalid=invalid), self.assertRaises(PublicationError):
                self._batch_review(invalid)
        selection = "1-2=FIXTURE"
        approved, _ = self._batch_review(selection)
        for invalid in ("", "REVIEWED", "RESOLVE BATCH wrong", approved[0].approval + " extra"):
            with self.subTest(invalid=invalid), self.assertRaises(PublicationError):
                self._batch_review(selection, confirm=invalid)
        with self.assertRaises(PublicationError):
            self._batch_review("1-2=DETECTOR", confirm=approved[0].approval)
        with self.assertRaises(PublicationError):
            self._batch_review(selection, during=lambda: path.write_text(path.read_text() + "changed\n"))
        with self.assertRaises(PublicationError):
            self._batch_review(selection, confirm=approved[0].approval)
        with (patch("sys.stdin.isatty", return_value=False), patch("builtins.input") as prompt,
              self.assertRaises(PublicationError)):
            _review_findings(self.state(), [path.name], {path.name})
        prompt.assert_not_called()
        with self.assertRaises(git_tools.InspectionError):
            self._batch_review(selection, during=lambda: self.allowlist.write_text("[]"))

    def test_cli_batch_demo_keeps_model_and_publication_approval_separate(self):
        self.published_feature(publish=False)
        field = "token"
        url = urlunsplit(("https", "demo:sample@example.invalid", "/", "", ""))
        (self.repo / "detector.py").write_text(f'{field} = re.compile("pattern")\n')
        (self.repo / "example.py").write_text(f'url = "{url}"\n{field} = "example-value"\n')
        (self.repo / "readme.txt").write_text(f"{field}=runtime_lookup()\n")
        state = self.state()
        argv = ["publication", str(self.repo), "--report-dir", str(self.base), "--review-findings"]
        out = StringIO()
        prompts = []

        def respond(prompt):
            prompts.append(prompt)
            if prompt.startswith("Enter group reasons"):
                return "1=DETECTOR 2-3=FIXTURE 4=RUNTIME"
            if prompt in ("Batch approval: ", "Approval: "):
                return out.getvalue().split("Type exactly: ")[-1].splitlines()[0]
            return {
                "Enter the configured remote to publish to: ": "origin",
                "Visibility [private/public, default private]: ": "",
                "Enter the numbers of the reviewed files to stage (comma separated): ": "1,2,3",
                "Enter the reviewed commit description without numbering: ": "Review synthetic examples",
                "Type REVIEWED after checking all selected and restricted items locally: ": "REVIEWED",
            }[prompt]

        def recommendation(repo, report_dir):
            evidence = inspection_for_publication(str(repo))
            self.assertTrue(evidence["success"])
            self.assertEqual(len(evidence["changes"]), 3)
            for item in evidence["changes"]:
                self.assertNotIn("evidence", item)
            for hidden in (url, "example-value", "runtime_lookup", "RESOLVE BATCH", "DETECTOR"):
                self.assertNotIn(hidden, json.dumps(evidence))

        with (patch("sys.argv", argv), patch("sys.stdin.isatty", return_value=True),
              patch("builtins.input", side_effect=respond), patch("src.publication.GitHub", return_value=self.client),
              patch("src.publication._recommend", side_effect=recommendation) as review,
              patch("src.publication.execute", return_value=None) as publish,
              redirect_stdout(out), redirect_stderr(out)):
            self.assertEqual(main(), 0, out.getvalue())
        review.assert_called_once()
        publish.assert_called_once()
        _, plan, approval = publish.call_args.args
        self.assertEqual(len(plan.resolutions), 5)
        self.assertEqual(prompts.count("Batch approval: "), 1)
        self.assertEqual(prompts.count("Approval: "), 1)
        self.assertIn("Selected 5 findings in 4 groups.", out.getvalue())
        self.assertEqual(approval, plan.challenge)
        self.assertNotEqual(approval, plan.resolutions[0].approval)
        self.assertEqual(self.state(), state)

    def test_cli_finding_review_preserves_redaction_and_final_approval(self):
        self.published_feature(publish=False)
        field = "token"
        path = self.repo / "readme.txt"
        path.write_text(f"{field}: synthetic-value\n")
        out = StringIO()
        argv = ["publication", str(self.repo), "--report-dir", str(self.base), "--review-findings"]

        def recommendation(repo, report_dir):
            evidence = inspection_for_publication(str(repo))
            self.assertTrue(evidence["success"])
            self.assertNotIn("synthetic-value", json.dumps(evidence))
            self.assertNotIn("evidence", evidence["changes"][0])
            self.assertNotIn("FIXTURE", json.dumps(evidence))

        def approve(prompt):
            if prompt.startswith("Enter group reasons"):
                return "INDIVIDUAL"
            if prompt.startswith("Type RESOLVE"):
                return "RESOLVE FIXTURE " + out.getvalue().split("Finding ID ")[-1].splitlines()[0]
            if prompt == "Approval: ":
                return out.getvalue().split("Type exactly: ")[-1].splitlines()[0]
            return {
                "Enter the configured remote to publish to: ": "origin",
                "Visibility [private/public, default private]: ": "",
                "Enter blocked file numbers for local finding review (comma separated): ": "1",
                "Enter the numbers of the reviewed files to stage (comma separated): ": "1",
                "Enter the reviewed commit description without numbering: ": "Verify fixture",
                "Type REVIEWED after checking all selected and restricted items locally: ": "REVIEWED",
            }[prompt]

        with (patch("sys.argv", argv), patch("sys.stdin.isatty", return_value=True),
              patch("builtins.input", side_effect=approve), patch("src.publication.GitHub", return_value=self.client),
              patch("src.publication._recommend", side_effect=recommendation) as review,
              redirect_stdout(out), redirect_stderr(out)):
            self.assertEqual(main(), 0, out.getvalue())
        review.assert_called_once()
        self.assertIn("Synthetic non-working example", out.getvalue())
        self.assertNotIn("synthetic-value", out.getvalue())
        self.assertEqual(git(self.repo, "show", "HEAD:readme.txt"), path.read_text().strip())
        self.assertEqual(self.destination().tip, self.state().head)

    def test_publication_withholds_clean_hunk_in_blocked_file(self):
        self.published_feature(publish=False)
        field = "token"
        path = self.repo / "example.py"
        path.write_text(f'{field} = "fixture"\n' + "context = 1\n" * 24)
        git(self.repo, "add", path.name)
        git(self.repo, "commit", "-m", "Fixture")
        path.write_text(path.read_text() + "# private hunk\n")
        evidence = inspection_for_publication(str(self.repo))
        self.assertTrue(evidence["success"])
        self.assertNotIn("private hunk", json.dumps(evidence))
        self.assertIn("Publication content withheld", json.dumps(evidence))

    def test_account_selection_exact_bytes_and_outgoing_history(self):
        from hashlib import sha256

        from src.publication_repo import reviewable_findings

        git(self.repo, "init", "--initial-branch=ai-proj/account")
        files = {"service-account.yaml": ACCOUNT.replace(b"\n", b"\r\n"), "service-account-patch.yml": PATCH}
        for path, raw in files.items():
            (self.repo / path).write_bytes(raw)
        state = self.state()
        plan = make_plan(state, self.destination(state), tuple(files), "Review account")
        self.assertEqual(set(plan.reviews), set(files))
        self.assertEqual(dict(plan.files), {path: sha256(raw).hexdigest() for path, raw in files.items()})
        for inspect in (git_tools.git_status, inspection_for_publication):
            review = inspect(str(self.repo))
            self.assertTrue(review["success"])
            self.assertEqual(len(review["changes"]), 2)
            for change in review["changes"]:
                self.assertNotIn("evidence", change)
                self.assertIn("Potential credential material", change["findings"])
        git(self.repo, "add", "--", *files)
        _verify_stage(self.repo, plan)
        git(self.repo, "commit", "-m", "Account fixture")
        state = self.state()
        history = make_plan(state, self.destination(state), (), None, push_only=True)
        self.assertEqual({entry.split(":", 1)[1] for entry in history.reviews}, set(files))

        path = "service-account.yaml"
        raw = ACCOUNT + b"unexpected: true\n"
        (self.repo / path).write_bytes(raw)
        state = self.state()
        with self.assertRaises(PublicationError):
            reviewable_findings(state, path, sha256(raw).hexdigest())
        with self.assertRaisesRegex(PublicationError, "blocked"):
            make_plan(state, self.destination(state), (path,), "Reject extra field")
        git(self.repo, "add", "--", path)
        with self.assertRaises(PublicationError):
            _verify_stage(self.repo, plan)
        git(self.repo, "commit", "-m", "Unsupported fixture")
        state = self.state()
        with self.assertRaisesRegex(PublicationError, "history.*blocked"):
            make_plan(state, self.destination(state), (), None, push_only=True)

    def test_account_hosted_evidence_stays_withheld(self):
        from src.github_review import PublicGitHub, compare

        tree = {path: ("100644", "f" * 40, 100) for path in ("service-account.yaml", "service-account-patch.yml")}
        with (patch.object(PublicGitHub, "verify_repository"),
              patch.object(PublicGitHub, "resolve", side_effect=[("a" * 40, "b" * 40), ("c" * 40, "d" * 40)]),
              patch.object(PublicGitHub, "merge_base", return_value=("a" * 40, "b" * 40)),
              patch.object(PublicGitHub, "tree", side_effect=[{}, tree]),
              patch.object(PublicGitHub, "excerpt") as excerpt):
            evidence, _ = compare("owner/project", "main", "feature")
        self.assertEqual(evidence["withheld_count"], 2)
        excerpt.assert_not_called()

    def test_account_publication_requires_local_review(self):
        labels = b"  labels:\n    app.kubernetes.io/name: worker\n    environment: staging\n"
        metadata = labels + b"  annotations:\n    " + PATCH.split(b"    ")[-1]
        for suffix in ("yaml", "yml"):
            for raw in (ACCOUNT, ACCOUNT.replace(b"false", b"true"), ACCOUNT.replace(b"automount", metadata + b"automount"),
                        ACCOUNT.split(b"automount")[0], PATCH,
                        PATCH.replace(b"ai-proj-k8s-dev", b"test-eu-2").replace(b"example-project", b"sample-12345")):
                path = "infra/service-account" + ("-patch." if raw.startswith(b"-") else ".") + suffix
                with self.subTest(path=path, size=len(raw)):
                    self.assertEqual(publication_risk(path, raw)[0], "review")
        for raw in (ACCOUNT, PATCH):
            self.assertIsNone(filtered_text(raw, path="example.yaml")[0])

    def test_account_hard_exclusions(self):
        name = "service-account.yaml"
        for path in ("service-account.json", "service-account.txt", "service-account-secret.yaml",
                     "kubeconfig", "credentials.yaml", ".env", "repositories.local.json",
                     "credentials/" + name, "SECRETS/config/" + name, ".ssh/" + name,
                     ".aws/" + name, ".kube/" + name, "node_modules/" + name):
            with self.subTest(path=path):
                self.assertEqual(publication_risk(path, ACCOUNT)[0], "blocked")
        fake = json.dumps({"type": "service_account", "private_key": "example"}).encode()
        self.assertEqual(publication_risk("service-account.json", fake)[0], "blocked")
        for number, raw in enumerate((
            fake, b"\x00", b"\xff", b"[]", b"kind: [", b"[" * 1000, ACCOUNT + b" " * 8192,
            ACCOUNT + b"---\nkind: Secret\ndata: {}\n", ACCOUNT + b"---\n" + ACCOUNT,
            b"kind: Secret\nstringData: {}\n", b"kind: Secret\ndata: {}\n",
            ACCOUNT + b"data: {}\n", ACCOUNT + b"secrets: []\n", ACCOUNT + b"kind: ServiceAccount\n",
            ACCOUNT + b"# " + b"Bearer " + b"synthetic-only\n",
            ACCOUNT + b"-" * 5 + b"BEGIN " + b"PRIVATE KEY-----\n",
            ACCOUNT.replace(b"investigator", b"1e5"), ACCOUNT.replace(b"investigator", b"08"),
            ACCOUNT.replace(b"investigator", b"worker\n  labels: {app: first, app: second}"),
            ACCOUNT.replace(b"investigator", b"worker\n  labels: {app: [" + b"a," * 150 + b"]}"),
            ACCOUNT.replace(b"v1", b"v2"), ACCOUNT.replace(b"metadata:", b"metadata: &anchor"),
            ACCOUNT.replace(b"investigator", b"*alias"), ACCOUNT.replace(b"name:", b"<<: {}\n  name:"),
            ACCOUNT.replace(b"name:", b"name: previous\n  name:"),
            ACCOUNT.replace(b"investigator", b"!!python/object:fixture {}"),
            ACCOUNT.replace(b"investigator", b"!!str sample"),
            ACCOUNT.replace(b"investigator", b"worker\n  labels:\n    auth-token: synthetic"),
            ACCOUNT.replace(b"investigator", b"worker\n  annotations: {other: synthetic}"),
            ACCOUNT.replace(b"investigator", b"worker\n  labels: {app: 123}"),
            ACCOUNT.replace(b"investigator", b"worker\n  labels: {app: sk-" + b"x" * 18 + b"}"),
            *(ACCOUNT.replace(b"false", value) for value in (b'"false"', b"0", b"yes", b"null", b"synthetic", b"[]")),
        )):
            with self.subTest(case=number):
                self.assertEqual(publication_risk(name, raw), ("blocked", "Credential or local configuration path"))

    def test_account_patch_is_closed_to_unknown_operations_and_values(self):
        for number, raw in enumerate((
            PATCH.split(b"- op: add")[0] * 2,
            PATCH.replace(b"replace", b"copy"), PATCH.replace(b"replace", b"test"),
            PATCH + PATCH, PATCH + b"---\n{}\n", PATCH.replace(b"replace", b"remove"),
            PATCH.replace(b"replace", b"add\n  op: replace"), PATCH.replace(b"replace", b"add\n  from: /other"),
            PATCH.replace(b"/metadata/name\n", b"/data/key\n"),
            PATCH.replace(b"ai-proj-k8s-dev-investigator", b"true"),
            PATCH.replace(b"ai-proj-k8s-dev-investigator", b"invalid/path"),
            PATCH.replace(b"ai-proj-k8s-dev-investigator", b"Bearer " + b"synthetic-only"),
            PATCH.replace(b"iam.gke.io/gcp-service-account", b"other/key"),
            PATCH + b"    other: synthetic\n", PATCH.replace(b".com", b".com.invalid"),
            PATCH.replace(b"example-project", b"bad_project"), PATCH.replace(b"@example", b"@@example"),
            PATCH.replace(b"ai-proj-k8s-dev-runtime", b"abc"),
        )):
            with self.subTest(case=number):
                self.assertEqual(publication_risk("service-account-patch.yml", raw)[0], "blocked")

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
                make_plan(state, destination, (path,), "Inspect", bootstrap=True)
        plan = make_plan(state, destination, (".env.example", "evidence/fixture.txt", "a25.txt"), "Inspect", bootstrap=True)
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
            make_plan(state, self.destination(state), (), None, push_only=True, bootstrap=True)

    def test_numbering_includes_divergent_local_and_remote_tracking_branches(self) -> None:
        self.assertEqual(next_number(self.state()), 1)
        git(self.repo, "init", "--initial-branch=ai-proj/reviewer")
        self.assertEqual(next_number(self.state()), 1)
        git(self.repo, "commit", "--allow-empty", "-m", "ai-proj:5-Common base")
        base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "commit", "--allow-empty", "-m", "ai-proj:90")
        tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        other = git(self.repo, "commit-tree", tree, "-p", base, "-m", "ai-proj:6-Validation")
        excluded = git(self.repo, "commit-tree", tree, "-p", base, "-m", "ai-proj:99-Excluded")
        git(self.repo, "tag", "excluded", excluded)
        git(self.repo, "update-ref", "refs/notes/excluded", excluded)
        self.assertEqual(next_number(self.state()), 6)
        git(self.repo, "branch", "ai-proj/validation", other)
        self.assertEqual(next_number(self.state()), 7)
        git(self.repo, "update-ref", "refs/remotes/origin/ai-proj/validation", other)
        git(self.repo, "branch", "-D", "ai-proj/validation")
        self.assertEqual(next_number(self.state()), 7)

    def test_numbering_drift_after_approval_stops_before_staging(self) -> None:
        from src.publication_repo import changed_file

        self.published_feature(publish=False)
        git(self.repo, "commit", "--allow-empty", "-m", "ai-proj:5-Common base")
        (self.repo / "readme.txt").write_text("Approved bytes\n")
        state = self.state()
        tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        other = git(self.repo, "commit-tree", tree, "-m", "ai-proj:6-Validation")
        plan = make_plan(state, self.destination(state), ("readme.txt",), "Review")
        self.assertEqual(plan.message, "ai-proj:6-Review")
        attempts: list[str] = []

        def advance_ref(current, path):
            git(self.repo, "update-ref", "refs/remotes/origin/ai-proj/validation", other)
            return changed_file(current, path)

        # Simulate a concurrent ref update after the general state checks.
        with (patch("src.publication.changed_file", side_effect=advance_ref),
              self.assertRaisesRegex(PublicationError, "Commit sequence changed.*fresh approval")):
            execute(self.client, plan, plan.challenge, interactive=True, write_attempts=attempts)
        self.assertEqual(self.state().head, state.head)
        self.assertFalse(self.state().staged)
        self.assertEqual(attempts, [])

    def test_python_runtime_credential_handling_still_withholds_model_evidence(self) -> None:
        field = "token"
        expressions = (
            'subprocess.check_output(\n'
            '    [*admin, "create", "token", ACCOUNT, "--duration=15m"],\n'
            '    text=True, timeout=8, stderr=subprocess.DEVNULL).strip()',
            'investigation_run.set(run)',
            'config["users"][0]["user"]["token"]',
            'os.getenv("SERVICE_TOKEN")',
            'os.environ.get("SERVICE_TOKEN")',
            'settings.get("api_token", None)',
            'fetch_token()',
        )
        sources = [f"{field} = {expression}\n" for expression in expressions]
        sources.extend((
            f'def kubeconfig(endpoint: str, ca: str, {field}: str) -> dict:\n'
            f'    return {{"users": [{{"user": {{{field!r}: {field}}}}}]}}\n',
            f'{field} == ""\n',
            f'{field}: str = "YOUR_TOKEN"\n',
        ))
        for source in sources:
            with self.subTest(source=source):
                raw = source.encode()
                risk = publication_risk("runtime.py", raw)
                self.assertTrue(risk is None or risk[0] == "review", risk)
                self.assertIsNone(filtered_text(raw)[0])
        self.assertEqual(publication_risk("runtime.txt", b'token = os.getenv("SERVICE_TOKEN")')[0],
                         "blocked")

    def test_python_literals_ambiguous_values_and_signatures_stay_blocked(self) -> None:
        provider_signature = "ghp_" + "a" * 32
        # Exercise signature detection with invalid key material and a reserved domain.
        pem_label = "PRIVATE KEY"
        fake_pem = f"-----BEGIN {pem_label}-----\nnot-base64!\n-----END {pem_label}-----"
        fake_url = urlunsplit(("https", "user:pass@example.invalid", "/", "", ""))
        cases = (
            ('token = "hardcoded-value"\n', "Non-placeholder", 1),
            ('token = load(wrap("hardcoded-value"))\n', "Non-placeholder", 1),
            ('token = os.getenv("SERVICE_TOKEN", "embedded-default")\n', "Non-placeholder", 1),
            ('token = arbitrary.get("embedded-default")\n', "Non-placeholder", 1),
            ('publish(token=obtain("literal-value"))\n', "Non-placeholder", 1),
            ('def load(token: str = "literal-value"): pass\n', "Non-placeholder", 1),
            ('token == "literal-value"\n', "Non-placeholder", 1),
            ('token = make(\n', "Malformed Python", 1),
            ('token = "literal-a" if flag else get_token()\n', "ambiguous", 1),
            (f'configure(fetch({provider_signature!r}))\n', "Credential signature", 1),
            ('configure("' + r'\x67hp_' + 'a' * 32 + '")\n', "Credential signature", 1),
            (f'# synthetic fixture\nfixture = {fake_pem!r}\n', "Credential signature", 2),
            (f'# synthetic fixture\nfixture = {fake_url!r}\n', "Credential signature", 2),
        )
        for path in ("source.py", "tests/test_source.py"):
            for source, reason, line in cases:
                with self.subTest(path=path, reason=reason):
                    risk = publication_risk(path, source.encode())
                    self.assertEqual(risk[0], "blocked")
                    self.assertIn(reason, risk[1])
                    self.assertIn(f"line {line}", risk[1])
                    self.assertNotIn(provider_signature, risk[1])
        risk = publication_risk("manifest.yaml", b"kind: Secret\nstringData:\n  item: literal\n")
        self.assertEqual(risk, ("blocked", "Kubernetes Secret data manifest at line 1"))

    def test_python_screening_agrees_for_selection_and_outgoing_history(self) -> None:
        git(self.repo, "init", "--initial-branch=ai-proj/screening")
        path = self.repo / "runtime.py"
        path.write_text('token = os.getenv("SERVICE_TOKEN")\n')
        state = self.state()
        destination = self.destination(state)
        plan = make_plan(state, destination, ("runtime.py",), "Review runtime lookup")
        self.assertFalse(plan.reviews)
        git(self.repo, "add", "runtime.py")
        git(self.repo, "commit", "-m", "Add runtime lookup")
        state = self.state()
        history = make_plan(state, self.destination(state), (), None, push_only=True)
        self.assertFalse(history.reviews)

        path.write_text('token = load("literal-value")\n')
        state = self.state()
        with self.assertRaisesRegex(PublicationError, r"runtime\.py.*blocked.*line 1") as selected:
            make_plan(state, self.destination(state), ("runtime.py",), "Review literal")
        self.assertNotIn("literal-value", str(selected.exception))
        git(self.repo, "add", "runtime.py")
        git(self.repo, "commit", "-m", "Add fixture literal")
        state = self.state()
        with self.assertRaisesRegex(PublicationError, r"history.*blocked.*runtime\.py.*line 1") as outgoing:
            make_plan(state, self.destination(state), (), None, push_only=True)
        self.assertNotIn("literal-value", str(outgoing.exception))

    def test_workflow_oidc_permissions_need_the_exact_workflow_context(self) -> None:
        path = ".github/workflows/fixture.yml"
        field = "id-token"
        workflow = "on: push\njobs:\n  deploy:\n    uses: ./.github/workflows/reusable.yml\n"
        accepted = (
            f"{workflow}    permissions:\n      {field}: write # Request OIDC\n",
            f"permissions: {{contents: read, '{field}': 'none'}}\n{workflow}",
        )
        for source in accepted:
            raw = source.encode()
            self.assertIsNone(publication_risk(path, raw))
            self.assertIsNone(filtered_text(raw)[0])
            for other_path in ("workflow.yml", ".github/workflows/nested/fixture.yml"):
                self.assertEqual(publication_risk(other_path, raw)[0], "blocked")

        rejected = (
            f"{workflow}    permissions:\n      {field}: read\n",
            f"{workflow}    env:\n      {field}: write\n",
            f"env:\n  permissions:\n    {field}: write\n{workflow}",
            f"permissions:\n  {field}: write\n",
            f"{workflow}    permissions:\n      {field}: write\n      {field}: none\n",
            f"{workflow}    permissions: &shared\n      {field}: write\n"
            "  reuse:\n    uses: ./.github/workflows/reusable.yml\n    permissions: *shared\n",
            f"{workflow}    permissions:\n      {field}: write\ninvalid: [\n",
            f"on: push\njobs:\n  deploy:\n    permissions:\n      {field}: write\n",
            f"on: push\njobs:\n  deploy:\n    runs-on: ubuntu-latest\n    steps:\n"
            f"      - run: |\n          {field}: write\n",
        )
        for source in rejected:
            with self.subTest(source=source):
                self.assertEqual(publication_risk(path, source.encode())[0], "blocked")

    def test_workflow_credentials_remain_blocked_alongside_oidc_permissions(self) -> None:
        field = "id-token"
        assignment = "api-token"
        workflow = "on: push\njobs:\n  deploy:\n    uses: ./.github/workflows/reusable.yml\n"
        for credential, reason in (
            (f"env:\n  {assignment}: literal-credential\n", "Non-placeholder credential assignment"),
            ("env:\n  KEY: " + "ghp_" + "x" * 32 + "\n", "Credential signature"),
        ):
            for permissions in ("", f"permissions:\n  {field}: write\n"):
                source = workflow + permissions + credential
                with self.subTest(reason=reason, oidc=bool(permissions)):
                    line = (workflow + permissions).count("\n") + 2
                    self.assertEqual(publication_risk(".github/workflows/fixture.yaml", source.encode()),
                                     ("blocked", f"{reason} at line {line}"))
                    self.assertIsNone(filtered_text(source.encode())[0])

    def test_workflow_id_token_output_is_reviewable_only_from_a_pinned_auth_step(self) -> None:
        field = "id-token"
        variable = "HEALTH_TOKEN"
        reference = "${{ steps.auth.outputs.id_token }}"
        pin = "a" * 40
        workflow = (
            f"on: push\npermissions:\n  {field}: write\n"
            "jobs:\n  deploy:\n    runs-on: ubuntu-latest\n    steps:\n"
            f"      - uses: google-github-actions/auth@{pin}\n        id: auth\n"
            "        with:\n          token_format: id_token\n"
            f"      - run: health\n        env:\n          {variable}: {reference}\n"
        )
        path = ".github/workflows/fixture.yml"
        self.assertEqual(publication_risk(path, workflow.encode())[0], "review")
        self.assertIsNone(filtered_text(workflow.encode())[0])
        for source in (
            workflow.replace(pin, "v2"),
            workflow.replace("token_format: id_token", "token_format: access_token"),
            workflow.replace("steps.auth", "steps.other"),
            workflow.replace(reference, "literal-credential"),
            workflow + f"          OTHER_TOKEN: literal-credential\n",
        ):
            self.assertEqual(publication_risk(path, source.encode())[0], "blocked")

    def test_workflow_oidc_screening_agrees_in_inventory_selection_index_and_history(self) -> None:
        git(self.repo, "init", "--initial-branch=ai-proj/screening")
        relative = ".github/workflows/fixture.yml"
        path = self.repo / relative
        path.parent.mkdir(parents=True)
        field = "id-token"
        valid = (f"on: push\npermissions:\n  {field}: write\n"
                 "jobs:\n  deploy:\n    uses: ./.github/workflows/reusable.yml\n")
        argv = ["publication", str(self.repo), "--offline"]
        for blocked in (False, True):
            path.write_text(valid + (f"env:\n  {field}: literal-credential\n" if blocked else ""))
            state = self.state()
            with patch("sys.argv", argv), redirect_stdout(StringIO()) as output:
                self.assertEqual(main(), 0)
            self.assertIn(f"Changed paths: 1; blocked: {int(blocked)}; restricted: 0.", output.getvalue())
            if blocked:
                with self.assertRaisesRegex(PublicationError, "Selected path .* is blocked"):
                    make_plan(state, self.destination(state), (relative,), "Review workflow")
                git(self.repo, "add", relative)
                with self.assertRaisesRegex(PublicationError, "Staged content differs"):
                    _verify_stage(self.repo, plan)
            else:
                plan = make_plan(state, self.destination(state), (relative,), "Review workflow")
                self.assertFalse(plan.reviews)
                git(self.repo, "add", relative)
                _verify_stage(self.repo, plan)
            git(self.repo, "commit", "-m", "Review workflow fixture")
            state = self.state()
            if blocked:
                with self.assertRaisesRegex(PublicationError, "Outgoing history contains blocked content"):
                    make_plan(state, self.destination(state), (), None, push_only=True)
            else:
                history = make_plan(state, self.destination(state), (), None, push_only=True)
                self.assertEqual(history.outgoing, (state.head,))
                self.assertFalse(history.reviews)

    def test_failed_push_recovery_keeps_commit_and_no_change_is_a_noop(self) -> None:
        (self.repo / "readme.txt").write_text("New content")
        state = self.state()
        plan = make_plan(state, self.destination(state), ("readme.txt",), "Review content", bootstrap=True)
        self.client.fail_push = True
        with redirect_stdout(StringIO()) as output, self.assertRaises(PublicationError) as failed:
            execute(self.client, plan, plan.challenge, interactive=True)
        self.assertEqual(failed.exception.status, 17)
        self.assertIn("Preserve it", output.getvalue())
        head = self.state().head
        self.assertIsNotNone(head)
        self.client.fail_push = False
        state = self.state()
        recovery = make_plan(state, self.destination(state), (), None, push_only=True, bootstrap=True)
        self.assertEqual(recovery.outgoing, (head,))
        self.assertIsNone(recovery.message)
        with redirect_stdout(StringIO()):
            execute(self.client, recovery, recovery.challenge, interactive=True)
        state = self.state()
        self.assertEqual(state.head, head)
        self.assertEqual(next_number(state), 2)
        git(self.repo, "switch", "-c", "ai-proj/recovery")
        outgoing = make_plan(self.state(), self.destination(), (), None, push_only=True)
        with redirect_stdout(StringIO()):
            execute(self.client, outgoing, outgoing.challenge, interactive=True)
        state = self.state()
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

    def test_github_https_environment_validates_token_before_encoding(self) -> None:
        client = GitHub()
        sample = b"a" * 16
        with patch.object(client, "_gh", return_value=sample + b"\n") as cli:
            env = client._env()
            cli.assert_called_once_with("auth", "token", "--hostname", "github.com")
        encoded = b64encode(b"x-access-token:" + sample).decode("ascii")
        self.assertEqual(env["GIT_CONFIG_VALUE_4"], "Authorization: Basic " + encoded)
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
        with patch.object(client, "_gh", return_value=b"invalid value"):
            with self.assertRaisesRegex(PublicationError, "usable authentication token"):
                client._env()

    def test_tracked_runtime_deletion_keeps_binary_blocked_in_outgoing_history(self) -> None:
        branch = "ai-proj/runtime-cleanup"
        git(self.repo, "init", "--initial-branch", branch)
        path = "git_agent/.adk/session.db"
        artifact = self.repo / path
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b"SQLite format 3\0\xff")
        git(self.repo, "add", path)
        git(self.repo, "commit", "-m", "Fixture baseline with runtime database")
        inherited = self.state().head
        destination = Destination("origin", "fixture/project", "private", False, False, None)
        self.client.create(destination)
        git(self.repo, "remote", "add", "origin", destination.url)
        # A tracked path still requires screening even when the ignore rule matches.
        (self.repo / ".gitignore").write_text("/git_agent/.adk/\n")
        artifact.write_bytes(artifact.read_bytes() + b"changed")
        with self.assertRaisesRegex(PublicationError, "Selected path .*blocked"):
            make_plan(self.state(), self.destination(), (path,), "Remove runtime database")
        artifact.unlink()
        with self.assertRaisesRegex(PublicationError, "Outgoing history contains blocked content"):
            make_plan(self.state(), self.destination(), (path, ".gitignore"), "Remove runtime database")
        self.assertEqual(self.client.push_calls, 0)

        # Simulate a destination that already has this baseline as its branch tip.
        subprocess.run([git_tools.GIT, "-C", str(self.repo), "push", "--", self.client.bare.as_uri(),
                        f"refs/heads/{branch}:refs/heads/{branch}"],
                       env={**git_tools._GIT_ENV, "GIT_ALLOW_PROTOCOL": "file"},
                       check=True, capture_output=True, timeout=10)
        state = self.state()
        destination = self.destination(state)
        self.assertEqual(destination.tip, inherited)
        plan = make_plan(state, destination, (path, ".gitignore"), "Remove runtime database")
        self.assertIsNone(dict(plan.files)[path])
        with self.assertRaisesRegex(PublicationError, "approval"):
            execute(self.client, plan, "no", interactive=True)
        self.assertEqual(self.state(), state)
        with redirect_stdout(StringIO()):
            execute(self.client, plan, plan.challenge, interactive=True)
        self.assertNotIn(path, git(self.client.bare, "ls-tree", "-r", "--name-only", f"refs/heads/{branch}"))
        self.assertEqual(git(self.client.bare, "ls-tree", "-r", "--name-only", inherited), path)
        artifact.write_bytes(b"SQLite format 3\0\xff")
        self.assertNotIn(path, self.state().changes)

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

    def published_feature(self, *, publish: bool = True) -> Destination:
        """Set up an approved bootstrap and a feature branch in disposable repos."""
        (self.repo / "readme.txt").write_text("Base content\n")
        self.publish()
        git(self.repo, "switch", "-c", "ai-proj/fixture")
        (self.repo / "readme.txt").write_text("Feature content\n")
        if publish:
            self.publish(description="Explain feature changes")
        return self.destination()

    def test_protected_branch_and_detached_head(self) -> None:
        self.published_feature()
        for base in ("ai-proj/fixture", "main"):
            if base == "main":
                git(self.repo, "switch", "main")
            for bootstrap in (False, True):
                with self.assertRaisesRegex(PublicationError, "protected"):
                    make_plan(self.state(), self.destination(), (), None, push_only=True,
                              bootstrap=bootstrap, base=base)
        git(self.repo, "switch", "--detach")
        with self.assertRaisesRegex(PublicationError, "attached"):
            self.state()

    def test_remote_divergence_and_push_advertisement_drift(self) -> None:
        destination = self.published_feature(publish=False)
        state = self.state()
        plan = make_plan(state, destination, ("readme.txt",), "Feature changes")
        real_push = self.client.push

        def raced_push(repo, remote, branch, commit):
            git(self.client.bare, "update-ref", f"refs/heads/{branch}", state.head)
            real_push(repo, remote, branch, commit)

        with patch.object(self.client, "push", side_effect=raced_push), redirect_stdout(StringIO()) as out:
            with self.assertRaisesRegex(PublicationError, "push failed"):
                execute(self.client, plan, plan.challenge, interactive=True)
        self.assertIn("--push-only", out.getvalue())
        self.assertEqual(self.client.tip(destination, state.branch), state.head)
        git(self.repo, "switch", "main")
        git(self.repo, "commit", "--allow-empty", "-m", "Divergent commit")
        divergent = git(self.repo, "rev-parse", "HEAD")
        subprocess.run([git_tools.GIT, "-C", str(self.repo), "push", self.client.bare.as_uri(),
                        f"main:refs/heads/{state.branch}"],
                       env={**git_tools._GIT_ENV, "GIT_ALLOW_PROTOCOL": "file"},
                       check=True, capture_output=True, timeout=10)
        git(self.repo, "switch", state.branch)
        self.assertEqual(self.destination().tip, divergent)
        with self.assertRaisesRegex(PublicationError, "divergent"):
            make_plan(self.state(), self.destination(), (), None, push_only=True)

    def test_remote_protection_change_invalidates_approved_plan(self) -> None:
        self.published_feature()
        state = self.state()
        destination = self.destination(state)
        (self.repo / "readme.txt").write_text("Approved follow-up")
        state = self.state()
        plan = make_plan(state, destination, ("readme.txt",), "Follow up")
        self.client.protected_branches.add(state.branch)
        pushes = self.client.push_calls
        with self.assertRaisesRegex(PublicationError, "protected"):
            execute(self.client, plan, plan.challenge, interactive=True)
        self.assertEqual(self.client.push_calls, pushes)
        self.assertEqual(self.state(), state)

    def test_cli_rejected_publication_performs_no_writes(self) -> None:
        self.published_feature(publish=False)
        state = self.state()
        args = ["publication", str(self.repo), "--report-dir", str(self.base), "--pr"]
        with (patch("sys.argv", args), patch("sys.stdin.isatty", return_value=True),
              patch("builtins.input", side_effect=["origin", "", "1", "Reviewed changes", "REVIEWED", "no"]),
              patch("src.publication.GitHub", return_value=self.client), patch("src.publication._recommend"),
              redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
            self.assertEqual(main(), 1)
        self.assertIn("Explicit interactive approval", errors.getvalue())
        self.assertEqual(self.state(), state)
        self.assertEqual(self.client.push_calls, 1)
        self.assertEqual(self.client.post_calls, 0)

    def test_pr_verification_approval_and_duplicate_prevention(self) -> None:
        destination = self.published_feature()
        plan = make_pr_plan(self.client, self.state(), destination, "main")
        self.assertEqual(plan.title, "Explain feature changes")
        self.assertIn(self.state().head, plan.body)
        self.assertIn("Git whitespace check passed", plan.body)
        self.assertIn("Application tests were not run", plan.body)
        self.assertIn("No external test evidence was supplied", plan.body)
        self.assertIn("Update `readme.txt`", plan.body)
        for approval, interactive in (("no", True), (plan.challenge, False)):
            with self.assertRaisesRegex(PublicationError, "PR approval"):
                execute_pr(self.client, plan, approval, interactive=interactive)
        self.assertEqual(self.client.post_calls, 0)
        result = execute_pr(self.client, plan, plan.challenge, interactive=True)
        self.assertEqual((result.number, result.url, result.head, result.base, result.status),
                         (1, "https://github.com/fixture/project/pull/1", self.state().branch, "main", "open"))
        self.assertEqual(make_pr_plan(self.client, self.state(), destination, "main"), result)
        self.assertEqual(execute_pr(self.client, plan, plan.challenge, interactive=True), result)
        self.assertEqual(self.client.post_calls, 1)
        self.client.prs[0]["head"]["repo"]["full_name"] = "other/project"
        with self.assertRaisesRegex(PublicationError, "repository"):
            make_pr_plan(self.client, self.state(), destination, "main")

    def test_pr_recovery_reports_failed_whitespace_check_from_committed_bytes(self) -> None:
        self.published_feature(publish=False)
        (self.repo / "readme.txt").write_text("Trailing spaces  \n")
        self.publish(description="Explain the changed fixture")
        plan = make_pr_plan(self.client, self.state(), self.destination(), "main")
        self.assertIn("Explain the changed fixture", plan.body)
        self.assertIn("Git whitespace check did not pass", plan.body)
        self.assertIn("Application tests were not run", plan.body)
        self.assertEqual(self.client.post_calls, 0)
        with self.assertRaisesRegex(PublicationError, "approval"):
            execute_pr(self.client, plan, "wrong", interactive=True)
        self.assertEqual(self.client.post_calls, 0)

    def test_pr_test_evidence_is_commit_bound_and_requires_new_approval(self) -> None:
        self.published_feature()
        state = self.state()
        file = self.base / "test-evidence.json"
        cases = [{"test": "unittest suite", "status": "passed"},
                 {"test": "integration suite", "status": "not_run"}]
        file.write_text(json.dumps({"commit": "a" * 40, "results": cases}))
        with self.assertRaisesRegex(PublicationError, "stale"):
            read_test_evidence(file, state.head)
        file.write_text(json.dumps({"commit": state.head, "results": cases}))
        evidence = read_test_evidence(file, state.head)
        plain = make_pr_plan(self.client, state, self.destination(), "main")
        plan = make_pr_plan(self.client, state, self.destination(), "main", test_evidence=evidence)
        self.assertIn("Git whitespace check passed", plan.body)
        self.assertIn("independently unverified", plan.body)
        self.assertIn("unittest suite: passed", plan.body)
        self.assertIn("integration suite: not run", plan.body)
        with self.assertRaisesRegex(PublicationError, "approval"):
            execute_pr(self.client, plan, plain.challenge, interactive=True)
        self.assertEqual(self.client.post_calls, 0)
        with patch.object(self.client, "api", wraps=self.client.api) as api:
            result = execute_pr(self.client, plan, plan.challenge, interactive=True)
        submission = next(call for call in api.call_args_list if call.args[0] == "POST")
        self.assertIn(f"body={plan.body}", submission.args)
        self.assertEqual(make_pr_plan(self.client, state, self.destination(), "main", test_evidence=evidence), result)
        self.assertEqual(self.client.post_calls, 1)

    def test_pr_test_evidence_rejects_log_payloads_and_stale_cli_recovery(self) -> None:
        self.published_feature()
        state = self.state()
        file = self.base / "test-evidence.json"
        file.write_text(json.dumps({"commit": state.head, "results": [
            {"test": "unittest", "status": "passed", "log": "Private content"}
        ]}))
        with self.assertRaisesRegex(PublicationError, "only test and status"):
            read_test_evidence(file, state.head)
        file.write_text(json.dumps({"commit": "a" * 40, "results": [
            {"test": "unittest", "status": "passed"}
        ]}))
        argv = ["publication", str(self.repo), "--pr-only", f"--test-evidence={file}"]
        with (patch("sys.argv", argv), patch("sys.stdin.isatty", return_value=True),
              patch("src.publication.GitHub") as client, redirect_stderr(StringIO()) as stderr):
            self.assertEqual(main(), 1)
        client.assert_not_called()
        self.assertIn("stale", stderr.getvalue())

    def test_pr_checks_comparison_and_revalidates_remote_and_local_state(self) -> None:
        destination = self.published_feature()
        state = self.state()
        with self.assertRaisesRegex(PublicationError, "base is missing"):
            make_pr_plan(self.client, state, destination, "missing")
        with patch.object(self.client, "tips", return_value=(None, state.head)):
            with self.assertRaisesRegex(PublicationError, "head differs"):
                make_pr_plan(self.client, state, destination, "main")
        with patch.object(self.client, "comparison", {"status": "ahead", "ahead_by": 1, "file_count": 0}):
            with self.assertRaisesRegex(PublicationError, "relative"):
                make_pr_plan(self.client, state, destination, "main")
        plan = make_pr_plan(self.client, state, destination, "main")
        git(self.client.bare, "update-ref", "refs/heads/main", state.head)
        with self.assertRaisesRegex(PublicationError, "base changed"):
            execute_pr(self.client, plan, plan.challenge, interactive=True)
        (self.repo / "local.txt").write_text("Worktree drift")
        with self.assertRaisesRegex(PublicationError, "Local repository changed"):
            execute_pr(self.client, plan, plan.challenge, interactive=True)
        self.assertEqual(self.client.post_calls, 0)

    def test_cli_partial_success_pr_only_recovery_and_uncertain_post(self) -> None:
        self.published_feature(publish=False)
        self.client.post_failure = "before"

        def approve(prompt: str) -> str:
            answers = {
                "Enter the configured remote to publish to: ": "origin",
                "Visibility [private/public, default private]: ": "",
                "Enter the numbers of the reviewed files to stage (comma separated): ": "1",
                "Enter the reviewed commit description without numbering: ": "Reviewed changes",
                "Type REVIEWED after checking all selected and restricted items locally: ": "REVIEWED",
            }
            if prompt in {"Approval: ", "PR approval: "}:
                return out.getvalue().split("Type exactly: ")[-1].splitlines()[0]
            return answers[prompt]

        def run(*options: str) -> tuple[int, str]:
            nonlocal out
            out = StringIO()
            args = ["publication", str(self.repo), "--report-dir", str(self.base), *options]
            with (patch("sys.argv", args), patch("sys.stdin.isatty", return_value=True),
                  patch("builtins.input", side_effect=approve), patch("src.publication.GitHub", return_value=self.client),
                  patch("src.publication._recommend") as review, redirect_stdout(out), redirect_stderr(out)):
                status = main()
                self.assertEqual(review.call_count, int("--pr" in options))
            return status, out.getvalue()

        out = StringIO()
        status, output = run("--pr")
        self.assertEqual(status, 19)
        self.assertIn("Branch publication verified", output)
        self.assertIn("--pr-only", output)
        commit = self.state().head
        pushes = self.client.push_calls
        self.client.post_failure = "after"
        status, output = run("--pr-only")
        self.assertEqual(status, 0, output)
        self.assertIn("Verified PR #1", output)
        self.assertEqual(run("--pr-only")[0], 0)
        self.assertEqual(self.client.post_calls, 2)
        self.assertEqual(self.client.push_calls, pushes)
        self.assertEqual(self.state().head, commit)

    def test_offline_cli_avoids_model_and_github(self) -> None:
        self.published_feature()
        for branch in ("ai-proj/fixture", "ai-proj/live-kubernetes-integration", "ai-proj/branch-pr-management"):
            git(self.repo, "config", f"branch.{branch}.vscode-merge-base", "origin/main")
        before = self.state()
        argv = ["publication", str(self.repo), "--offline"]
        with (patch("sys.argv", argv), patch("src.publication.GitHub") as client,
              patch("src.publication._recommend") as review, redirect_stdout(StringIO()) as output):
            self.assertEqual(main(), 0)
        client.assert_not_called()
        review.assert_not_called()
        self.assertIn("Configured upstream: origin/ai-proj/fixture", output.getvalue())
        self.assertIn("Next commit number: 3", output.getvalue())
        self.assertEqual(self.state(), before)

    def test_offline_cli_reports_only_safe_rejected_config_key(self) -> None:
        self.published_feature()
        argv = ["publication", str(self.repo), "--offline"]
        token = "YOUR_TOKEN"
        git(self.repo, "config", "credential.helper", f"!echo {token}")
        with (patch("sys.argv", argv), patch("src.publication.GitHub") as client,
              patch("src.publication._recommend") as review, redirect_stderr(StringIO()) as errors):
            self.assertEqual(main(), 1)
        self.assertIn("credential.helper", errors.getvalue())
        self.assertNotIn(token, errors.getvalue())
        client.assert_not_called()
        review.assert_not_called()

    @staticmethod
    def fresh_session() -> dict:
        """Match the local ADK response for the installed CLI application and user."""
        return {"id": "fixture-session", "appName": "git_agent", "userId": "cli-user", "events": []}

    def test_unready_local_adk_session_never_invokes_cli(self) -> None:
        fresh = self.fresh_session()
        cases = (
            ([URLError("offline")], "server is unavailable"),
            ([HTTPError("fixture", 403, "", {}, None)], "creation was rejected"),
            ([fresh, HTTPError("fixture", 404, "", {}, None)], "lost before invocation"),
            ([fresh, {**fresh, "userId": "other"}], "application or user differs"),
            ([fresh, {**fresh, "appName": "other"}], "application or user differs"),
            ([fresh, {**fresh, "id": "other"}], "session ID"),
            ([fresh, {**fresh, "events": [{}]}], "verified as fresh"),
        )
        for responses, message in cases:
            with (self.subTest(message=message),
                  patch("src.publication.shutil.which", return_value="/fixture/agents-cli"),
                  patch("src.publication._request", side_effect=responses),
                  patch("src.publication.subprocess.run") as run):
                with self.assertRaisesRegex(PublicationError, message):
                    _recommend(self.repo, self.base)
                run.assert_not_called()

    def seed_ref(self, source: str, target: str) -> None:
        """Transfer fixture objects to the local bare destination."""
        subprocess.run([git_tools.GIT, "-C", str(self.repo), "push", "--", self.client.bare.as_uri(),
                        f"{source}:{target}"], env={**git_tools._GIT_ENV, "GIT_ALLOW_PROTOCOL": "file"},
                       check=True, capture_output=True, timeout=10)

    def test_cli_new_feature_uses_verified_main_and_completes_pr(self) -> None:
        git(self.repo, "init", "--initial-branch=main")
        source = self.repo / "remote.py"
        field = "token"
        legacy = f'def runtime_value():\n    {field} = run_cli("auth", "{field}").strip()\n'
        source.write_text(legacy)
        self.assertEqual(publication_risk("remote.py", legacy.encode())[0], "blocked")
        (self.repo / ".gitignore").write_text("/git_agent/.adk/\n")
        git(self.repo, "add", "--", "remote.py", ".gitignore")
        git(self.repo, "commit", "-m", "ai-proj:2-Existing runtime lookup")
        baseline = git(self.repo, "rev-parse", "HEAD")
        self.client.create(Destination("origin", "fixture/project", "private", False, True, None))
        self.seed_ref("refs/heads/main", "refs/heads/main")
        git(self.repo, "remote", "add", "origin", "https://github.com/fixture/project.git")
        branch = "ai-proj/lifecycle"
        git(self.repo, "switch", "-c", branch)
        self.assertEqual(self.state().upstream, ())
        source.write_text(f"def runtime_value():\n    {field} = retrieve_runtime_value()\n")
        (self.repo / "leave.txt").write_text("Excluded local file\n")
        runtime = self.repo / "git_agent" / ".adk"
        runtime.mkdir(parents=True)
        (runtime / "session.db").write_bytes(b"SQLite fixture\0\xff")
        out = StringIO()
        fresh = self.fresh_session()
        final = {**fresh, "events": [
            {"author": "git_agent", "invocationId": "turn", "content": {"parts": [
                {"functionResponse": {"name": "inspect_repository", "response": {"success": True}}}
            ]}},
            {"author": "git_agent", "invocationId": "turn", "finishReason": "STOP",
             "content": {"role": "model", "parts": [{"text": "Review the runtime lookup."}]},
             "actions": {"stateDelta": {COMPLETION_KEY: True}}},
        ]}
        real_run = subprocess.run
        cli_calls = []

        def mock_process(argv, **kwargs):
            if argv[0] != "/fixture/agents-cli":
                return real_run(argv, **kwargs)
            cli_calls.append(argv)
            self.assertEqual(request.call_count, 2)
            self.assertIn("screened 0 outgoing commits", out.getvalue())
            kwargs["stdout"].write(b"Review the runtime lookup.\n")
            return subprocess.CompletedProcess(argv, 0)

        def approve(prompt: str) -> str:
            if prompt in {"Approval: ", "PR approval: "}:
                if prompt == "Approval: ":
                    self.assertEqual(self.state().head, baseline)
                    self.assertEqual(self.client.push_calls, 0)
                else:
                    self.assertEqual(self.client.push_calls, 1)
                    self.assertEqual(self.client.post_calls, 0)
                return out.getvalue().split("Type exactly: ")[-1].splitlines()[0]
            return {
                "Enter the configured remote to publish to: ": "origin",
                "Visibility [private/public, default private]: ": "",
                "Enter the numbers of the reviewed files to stage (comma separated): ": "2",
                "Enter the reviewed commit description without numbering: ": "Clarify runtime lookup",
                "Type REVIEWED after checking all selected and restricted items locally: ": "REVIEWED",
            }[prompt]

        class Transcript(StringIO):
            """Expose a binary facade for the captured CLI transcript."""
            @property
            def buffer(self):
                return self
            def write(self, value):
                return super().write(value.decode() if isinstance(value, bytes) else value)

        out = Transcript()
        argv = ["publication", str(self.repo), "--report-dir", str(self.base), "--pr"]
        with (patch("sys.argv", argv), patch("sys.stdin.isatty", return_value=True),
              patch("builtins.input", side_effect=approve), patch("src.publication.GitHub", return_value=self.client),
              patch("src.publication.shutil.which", return_value="/fixture/agents-cli"),
              patch("src.publication._request", side_effect=[fresh, fresh, final]) as request,
              patch("src.publication.subprocess.run", side_effect=mock_process),
              redirect_stdout(out), redirect_stderr(out)):
            self.assertEqual(main(), 0, out.getvalue())
        self.assertEqual(len(cli_calls), 1)
        self.assertEqual(request.call_count, 3)
        self.assertIn("Verified PR #1", out.getvalue())
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s"), "ai-proj:3-Clarify runtime lookup")
        self.assertEqual(git(self.repo, "rev-parse", "@{upstream}"), self.state().head)
        self.assertEqual(git(self.client.bare, "rev-parse", "refs/heads/main"), baseline)
        self.assertEqual(git(self.repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines(),
                         [".gitignore", "remote.py"])
        self.assertEqual(set(self.state().changes), {"leave.txt"})

    def test_verified_base_missing_unrelated_or_moved_fails_closed(self) -> None:
        self.published_feature(publish=False)
        state = self.state()
        destination = self.destination()
        self.assertEqual(destination.base_tip, state.head)
        self.assertFalse(destination.empty)
        plan = make_plan(state, destination, ("readme.txt",), "Review changes")
        bare = self.client.bare
        tree = git(bare, "rev-parse", "refs/heads/main^{tree}")
        remote_only = git(bare, "commit-tree", tree, "-p", state.head, "-m", "Remote-only change")
        git(bare, "update-ref", "refs/heads/main", remote_only)
        with self.assertRaisesRegex(PublicationError, "base.*changed"):
            execute(self.client, plan, plan.challenge, interactive=True)
        self.assertEqual(self.state(), state)
        with self.assertRaisesRegex(PublicationError, "unavailable locally"):
            make_plan(state, self.destination(), ("readme.txt",), "Review changes")

        unrelated = git(self.repo, "commit-tree", tree, "-m", "Unrelated fixture root")
        self.seed_ref(unrelated, "refs/heads/other")
        git(bare, "update-ref", "refs/heads/main", unrelated)
        with self.assertRaisesRegex(PublicationError, "unrelated"):
            make_plan(state, self.destination(), ("readme.txt",), "Review changes")
        git(bare, "update-ref", "-d", "refs/heads/main")
        with self.assertRaisesRegex(PublicationError, "base is missing"):
            make_plan(state, self.destination(), ("readme.txt",), "Review changes")

    def test_outgoing_intermediate_credential_blocks_cli_before_inference(self) -> None:
        self.published_feature(publish=False)
        field = "token"
        path = self.repo / "intermediate.py"
        path.write_text(f'{field} = "hardcoded-value"\n')
        git(self.repo, "add", "intermediate.py")
        git(self.repo, "commit", "-m", "Temporary fixture")
        git(self.repo, "rm", "intermediate.py")
        git(self.repo, "commit", "-m", "Remove temporary fixture")
        state = self.state()
        argv = ["publication", str(self.repo), "--report-dir", str(self.base), "--pr"]
        with (patch("sys.argv", argv), patch("sys.stdin.isatty", return_value=True),
              patch("builtins.input", side_effect=["origin", ""]),
              patch("src.publication.GitHub", return_value=self.client),
              patch("src.publication._recommend") as review, redirect_stdout(StringIO()), redirect_stderr(StringIO()) as err):
            self.assertEqual(main(), 1)
        review.assert_not_called()
        self.assertIn("Outgoing history contains blocked content", err.getvalue())
        self.assertIn("Inference: not attempted", err.getvalue())
        self.assertEqual(self.state(), state)

    def test_uncertain_successful_push_is_verified_without_repeat(self) -> None:
        destination = self.published_feature(publish=False)
        state = self.state()
        plan = make_plan(state, destination, ("readme.txt",), "Review feature changes")
        real_push = self.client.push

        def uncertain(*args):
            real_push(*args)
            raise PublicationError("Fixture connection closed after upload.")

        with (patch.object(self.client, "push", side_effect=uncertain),
              redirect_stdout(StringIO()) as output, self.assertRaisesRegex(PublicationError, "closed")):
            execute(self.client, plan, plan.challenge, interactive=True)
        self.assertIn("--push-only", output.getvalue())
        committed = self.state()
        self.assertEqual(self.destination().tip, committed.head)
        recovery = make_plan(committed, self.destination(), (), None, push_only=True)
        with (patch.object(self.client, "push") as repeat, redirect_stdout(StringIO())):
            self.assertEqual(execute(self.client, recovery, recovery.challenge, interactive=True), committed.head)
        repeat.assert_not_called()
        self.assertEqual(committed, self.state())

    def test_staging_conversion_and_post_recommendation_drift_stop_cli(self) -> None:
        self.published_feature(publish=False)
        path = self.repo / "readme.txt"
        (self.repo / ".gitattributes").write_text("*.txt text eol=lf\n")
        path.write_bytes(b"Line ending\r\n")
        git(self.repo, "add", "readme.txt")
        argv = ["publication", str(self.repo), "--report-dir", str(self.base)]
        with (patch("sys.argv", argv), patch("sys.stdin.isatty", return_value=True),
              patch("builtins.input", side_effect=["origin", ""]),
              patch("src.publication.GitHub", return_value=self.client),
              patch("src.publication._recommend") as review, redirect_stdout(StringIO()) as out,
              redirect_stderr(StringIO()) as err):
            self.assertEqual(main(), 1)
        review.assert_not_called()
        self.assertIn("Git converts the approved bytes", out.getvalue())
        self.assertIn("index contains blocked content", err.getvalue())

        path.write_text("Normalized follow-up\n")
        def drift(*args):
            path.write_text("Changed during recommendation\n")
        with (patch("sys.argv", argv), patch("sys.stdin.isatty", return_value=True),
              patch("builtins.input", side_effect=["origin", ""]) as prompt,
              patch("src.publication.GitHub", return_value=self.client),
              patch("src.publication._recommend", side_effect=drift) as review,
              redirect_stdout(StringIO()), redirect_stderr(StringIO()) as err):
            self.assertEqual(main(), 1)
        review.assert_called_once()
        self.assertEqual(prompt.call_count, 2)
        self.assertIn("Local repository changed after preflight", err.getvalue())

    def test_recommendation_metadata_uses_existing_verification_request(self) -> None:
        for status, finish_reason in ((0, "STOP"), (0, "MAX_TOKENS"), (17, "MAX_TOKENS"), (124, None)):
            with self.subTest(status=status, finish_reason=finish_reason), TemporaryDirectory() as temporary:
                valid = finish_reason == "STOP"
                fresh = self.fresh_session()
                session = {
                    **fresh,
                    "events": [
                        {"author": "git_agent", "invocationId": "fixture-turn", "content": {"parts": [
                            {"functionResponse": {"name": "inspect_repository", "response": {"success": True}}},
                        ]}},
                        {"author": "git_agent", "invocationId": "fixture-turn", "finishReason": finish_reason,
                         "content": {"role": "model", "parts": [{"text": "Fixture report"}]},
                         "actions": {"stateDelta": {COMPLETION_KEY: valid, METADATA_KEY: {
                             "calls": [
                                 {"finish_reason": "STOP", "token_counts": {"total": 315}, "usage_complete": True},
                                 {"finish_reason": finish_reason, "token_counts": {"total": 8462},
                                  "usage_complete": finish_reason is not None},
                             ],
                             "inspection": "succeeded", "tools": ["inspect_repository"],
                             "failure": "output_limit" if finish_reason == "MAX_TOKENS" else None,
                         }}}},
                    ],
                }

                def command(argv, **kwargs):
                    kwargs["stdout"].write(b"Fixture report\n")
                    if status == 124:
                        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                    return subprocess.CompletedProcess(argv, status)

                report_dir = Path(temporary)
                with (patch("src.publication.shutil.which", return_value="/fixture/agents-cli"),
                      patch("src.publication._request", side_effect=[fresh, fresh, session]) as request,
                      patch("src.publication.subprocess.run", side_effect=command) as run,
                      patch("src.publication.sys.stdout")):
                    if valid:
                        _recommend(self.repo, report_dir)
                    else:
                        with self.assertRaises(PublicationError) as error:
                            _recommend(self.repo, report_dir)
                        self.assertEqual(error.exception.status, status or 1)
                    self.assertEqual(request.call_count, 3)
                    self.assertTrue(request.call_args_list[0].kwargs["create"])
                    self.assertTrue(request.call_args_list[1].args[0].endswith("/fixture-session"))
                    self.assertEqual(request.call_args_list[1], request.call_args_list[2])
                    run.assert_called_once()
                    self.assertEqual(run.call_args.kwargs["timeout"], 125)
                metadata = json.loads((report_dir / "metadata.json").read_text())
                self.assertEqual(metadata["recommendation_completed"], valid)
                self.assertEqual(metadata["model_call_count"], 2)
                self.assertEqual(metadata["token_counts"]["total"], 8777 if finish_reason else None)
                self.assertEqual(metadata["failure_reason"], None if valid else (
                    "timeout" if status == 124 else "output_limit"))
                self.assertEqual((report_dir / "review.log").read_text(), "Fixture report\n")

    def test_incomplete_recommendation_stops_before_selection_or_publication(self) -> None:
        self.published_feature(publish=False)
        before = self.state()
        args = ["publication", str(self.repo), "--report-dir", str(self.base), "--pr"]
        with (patch("sys.argv", args), patch("sys.stdin.isatty", return_value=True),
              patch("builtins.input", side_effect=["origin", ""]) as prompt,
              patch("src.publication.GitHub", return_value=self.client),
              patch("src.publication._recommend", side_effect=PublicationError("Unverified report.")) as review,
              patch("src.publication.execute") as execute_plan, patch("src.publication.execute_pr") as execute_pull,
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            self.assertEqual(main(), 1)
        review.assert_called_once()
        self.assertEqual(prompt.call_count, 2)
        execute_plan.assert_not_called()
        execute_pull.assert_not_called()
        self.assertEqual(self.state(), before)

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
