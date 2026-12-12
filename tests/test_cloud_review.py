"""Exercise hosted isolation and immutable public GitHub evidence without network."""

from base64 import b64encode
from hashlib import sha1
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from fastapi.testclient import TestClient

from src import cloud_review
from src.github_review import PublicGitHub, compare

HEAD = "ai-proj/feature"
TARGETS = json.dumps({"fixture": {"repository": "owner/project", "base": "main"}})
ROUTE = "/review/fixture"
QUERY = {"head": HEAD}


class CloudReviewTests(TestCase):
    """Only an allowed repository and a valid head reach a bounded workspace."""

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.client = TestClient(cloud_review.app)
        self.addCleanup(self.client.close)
        patcher = patch.dict(os.environ, {"GIT_AI_REPOSITORIES": TARGETS})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_health_is_independent_of_review_configuration_and_execution(self) -> None:
        with (patch.object(cloud_review, "configured_target") as target,
              patch.object(cloud_review, "_run_worker") as worker,
              patch.object(cloud_review, "compare") as compare_repository):
            response = self.client.get("/health")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b'{"status":"ok"}')
            self.assertEqual(self.client.get("/healthz").status_code, 404)
            self.assertNotIn("/health", cloud_review.app.openapi()["paths"])
            target.assert_not_called()
            worker.assert_not_called()
            compare_repository.assert_not_called()

    def test_rejected_requests_never_run_a_worker(self) -> None:
        with patch.object(cloud_review, "_run_worker") as worker:
            self.assertEqual(self.client.post("/review/unknown", params=QUERY).status_code, 404)
            for query in ({}, {"head": "main"}, {"head": ".."}, {"head": "https://other.invalid"},
                          {"head": [HEAD, HEAD]}, {**QUERY, "repository": "other/project"}):
                self.assertEqual(self.client.post(ROUTE, params=query).status_code, 400)
            self.assertEqual(self.client.post(ROUTE, params=QUERY, content="/etc").status_code, 400)
            self.assertEqual(self.client.post("/run_sse").status_code, 404)
            with patch.dict(os.environ, {"GIT_AI_REPOSITORIES": '{"fixture":{"repository":"https://other","base":"main"}}'}):
                self.assertEqual(self.client.post(ROUTE, params=QUERY).status_code, 503)
            worker.assert_not_called()

    def test_requests_cleanup_separate_workspaces_on_success_and_failure(self) -> None:
        workspaces = []

        def run(workspace: Path, repo: Path, slug: str, base: str, head: str) -> dict:
            self.assertEqual((slug, base, head), ("owner/project", "main", HEAD))
            self.assertEqual(list(repo.iterdir()), [])
            workspaces.append(workspace)
            (repo / "notes.txt").write_text("Request-local data")
            if len(workspaces) == 2:
                raise ValueError("Fixture worker failure")
            return {"recommendation": "Review approved changes."}

        with patch.object(cloud_review, "_run_worker", side_effect=run):
            response = self.client.post(ROUTE, params=QUERY)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(self.client.post(ROUTE, params=QUERY).status_code, 502)
        self.assertEqual(len(set(workspaces)), 2)
        self.assertTrue(all(not path.exists() for path in workspaces))

    def test_timeout_and_busy_responses(self) -> None:
        with patch.object(cloud_review, "_run_worker", side_effect=subprocess.TimeoutExpired("worker", 115)):
            self.assertEqual(self.client.post(ROUTE, params=QUERY).status_code, 504)
        with cloud_review._BUSY, patch.object(cloud_review, "_run_worker") as worker:
            self.assertEqual(self.client.post(ROUTE, params=QUERY).status_code, 429)
            worker.assert_not_called()

    def test_worker_uses_keyless_environment(self) -> None:
        with (patch.dict(os.environ, {
            "GOOGLE_CLOUD_PROJECT": "fixture-project",
            "GOOGLE_APPLICATION_CREDENTIALS": "/private/credentials",
            "GOOGLE_API_KEY": "YOUR_API_KEY", "GH_TOKEN": "YOUR_TOKEN",
        }), patch.object(cloud_review.subprocess, "Popen") as popen):
            process = popen.return_value.__enter__.return_value
            process.returncode = 0
            process.communicate.return_value = (b'{"recommendation":"Verified"}', None)
            result = cloud_review._run_worker(self.root, self.root, "owner/project", "main", HEAD)
            self.assertEqual(result, {"recommendation": "Verified"})
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["GOOGLE_CLOUD_LOCATION"], "global")
        self.assertEqual(env["GOOGLE_GENAI_USE_ENTERPRISE"], "true")
        for key in ("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_API_KEY", "GH_TOKEN"):
            self.assertNotIn(key, env)


class GitHubEvidenceTests(TestCase):
    """Verify pinned refs, byte limits, and credential filtering."""

    def test_comparison_reads_pinned_trees_and_verifies_only_eligible_blobs(self) -> None:
        base, head, base_tree, head_tree, merge, merge_tree = (value * 40 for value in "abcd12")
        raw = b"Curated note"
        blob = sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
        responses = {
            "": {"full_name": "owner/project", "private": False, "visibility": "public"},
            "/branches/main": {"name": "main", "commit": {"sha": base, "commit": {"tree": {"sha": base_tree}}}},
            "/branches/ai-proj%2Ffeature": {"name": HEAD, "commit": {"sha": head, "commit": {"tree": {"sha": head_tree}}}},
            f"/compare/{base}...{head}?per_page=1": {
                "base_commit": {"sha": base},
                "merge_base_commit": {"sha": merge, "commit": {"tree": {"sha": merge_tree}}},
            },
            f"/git/trees/{merge_tree}?recursive=1": {"sha": merge_tree, "truncated": False, "tree": []},
            f"/git/trees/{head_tree}?recursive=1": {"sha": head_tree, "truncated": False, "tree": [
                {"path": "notes.txt", "mode": "100644", "type": "blob", "sha": blob, "size": len(raw)},
                {"path": ".env", "mode": "100644", "type": "blob", "sha": "e" * 40, "size": 10},
                {"path": "link", "mode": "120000", "type": "blob", "sha": "f" * 40, "size": 12},
            ]},
            f"/git/blobs/{blob}": {"sha": blob, "size": len(raw), "encoding": "base64",
                                 "content": b64encode(raw).decode()},
        }
        expected_endpoints = list(responses)
        responses[f"/git/trees/{base_tree}?recursive=1"] = {
            "sha": base_tree, "truncated": False, "tree": [
                {"path": "base-only.txt", "mode": "100644", "type": "blob", "sha": blob, "size": len(raw)},
            ],
        }
        with patch.object(PublicGitHub, "_get", side_effect=lambda endpoint, limit: responses[endpoint]) as get:
            evidence, refs = compare("owner/project", "main", HEAD)
            self.assertEqual([call.args[0] for call in get.call_args_list], expected_endpoints)
        changes = {item["path"]: item for item in evidence["changes"]}
        self.assertEqual(changes["notes.txt"]["evidence"]["head"], "Curated note")
        self.assertNotIn("evidence", changes[".env"])
        self.assertNotIn("evidence", changes["link"])
        self.assertNotIn("base-only.txt", changes)
        for name, sha in (("base_sha", base), ("merge_base_sha", merge), ("head_sha", head)):
            self.assertEqual(refs[name], sha)
            self.assertEqual(evidence["comparison"][name], sha[:12])

    def test_identical_merge_base_and_head_trees_return_no_changes(self) -> None:
        base, merge, head, base_tree, shared_tree = (value * 40 for value in "abcde")
        with (patch.object(PublicGitHub, "verify_repository"),
              patch.object(PublicGitHub, "resolve", side_effect=[(base, base_tree), (head, shared_tree)]),
              patch.object(PublicGitHub, "merge_base", return_value=(merge, shared_tree)) as ancestry,
              patch.object(PublicGitHub, "tree") as tree):
            evidence, refs = compare("owner/project", "main", HEAD)
        ancestry.assert_called_once_with(base, head)
        tree.assert_not_called()
        self.assertEqual(evidence["changes"], [])
        self.assertEqual(refs["merge_base_sha"], merge)

    def test_unavailable_ancestry_fails_before_tree_downloads(self) -> None:
        base, head, tree_sha = (value * 40 for value in "abc")
        endpoint = f"/compare/{base}...{head}?per_page=1"
        for response in ({"base_commit": {"sha": base}, "merge_base_commit": None},
                         HTTPError(endpoint, 404, "Not Found", None, None)):
            with (self.subTest(response_type=type(response).__name__),
                  patch.object(PublicGitHub, "verify_repository"),
                  patch.object(PublicGitHub, "resolve", side_effect=[(base, tree_sha), (head, tree_sha)]),
                  patch.object(PublicGitHub, "_get", side_effect=[response]) as get,
                  patch.object(PublicGitHub, "tree") as tree):
                with self.assertRaises((ValueError, HTTPError)):
                    compare("owner/project", "main", HEAD)
                get.assert_called_once_with(endpoint, 1024 * 1024)
                tree.assert_not_called()

    def test_public_identity_truncated_tree_and_blob_mismatch_fail_closed(self) -> None:
        client = PublicGitHub("owner/project")
        with patch.object(client, "_get", return_value={"full_name": "owner/project", "private": True}):
            with self.assertRaisesRegex(ValueError, "identity or visibility"):
                client.verify_repository()
        with patch.object(client, "_get", return_value={"sha": "a" * 40, "truncated": True, "tree": []}):
            with self.assertRaisesRegex(ValueError, "within limits"):
                client.tree("a" * 40)
        with patch.object(client, "_get", return_value={
            "sha": "a" * 40, "size": 1, "encoding": "base64", "content": "YQ==",
        }):
            with self.assertRaisesRegex(ValueError, "contents did not match"):
                client.excerpt(("100644", "a" * 40, 1))

    def test_download_is_bounded_and_anonymous(self) -> None:
        client = PublicGitHub("owner/project")
        client.remaining = 6
        with patch.object(client.opener, "open", return_value=BytesIO(b'{"more":42}')) as opened:
            with self.assertRaisesRegex(ValueError, "download limit"):
                client._get("", 64)
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.github.com/repos/owner/project")
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.get_header("Authorization"))


class WorkerTests(IsolatedAsyncioTestCase):
    """Exercise the ADK completion gate without invoking Git or a model service."""

    async def test_worker_completes_two_mocked_calls_with_filtered_evidence(self) -> None:
        from google.adk.models import LlmResponse
        from google.adk.models.google_llm import Gemini
        from google.genai import types

        from src import git_tools

        with TemporaryDirectory() as directory:
            repo = Path(directory) / "repository"
            repo.mkdir()
            requests = []
            refs = {"base": "main", "head": HEAD, "base_sha": "a" * 40,
                    "merge_base_sha": "c" * 40, "head_sha": "b" * 40}
            evidence = {"success": True, "branch": HEAD, "comparison": refs,
                        "changes": [{"path": "deployment/settings.yaml",
                                     "evidence": {"head": "resources:\n  limits:\n    memory: 512Mi\n"}}]}

            async def generate(_model, request, stream=False):
                requests.append(request)
                if len(requests) == 1:
                    part = types.Part.from_function_call(name="inspect_repository", args={})
                else:
                    part = types.Part(text="Review the workload resource settings.")
                yield LlmResponse(content=types.Content(role="model", parts=[part]),
                                  finish_reason=types.FinishReason.STOP)

            with (patch.object(git_tools, "CONFIG"), patch.object(git_tools, "_git") as git,
                  patch.object(cloud_review, "compare", return_value=(evidence, refs)),
                  patch.object(Gemini, "generate_content_async", generate)):
                result = await cloud_review._worker(repo, "owner/project", "main", HEAD)
            self.assertEqual(result, {"recommendation": "Review the workload resource settings.", **refs})
            self.assertEqual(len(requests), 2)
            self.assertIn("Check resource quantities, units, and case-sensitive\nsuffixes.",
                          requests[1].config.system_instruction)
            self.assertEqual(requests[1].contents[-1].parts[0].function_response.response, evidence)
            self.assertEqual(list(repo.iterdir()), [])
            git.assert_not_called()
