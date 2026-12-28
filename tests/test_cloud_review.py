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

from scripts.pr_review import recommendation
from src import cloud_review
from src.github_review import PublicGitHub, compare
from src.publication_repo import PublicationError

REVIEW_PATH = "apps/production/kubernetes/v1/deployment.yaml"
PINNED_SHA = "0123456789abcdef" * 2 + "01234567"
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

    def test_completion_categories_survive_worker_transport(self) -> None:
        from src.acceptance_session import FAILURES, METADATA_KEY, review_metadata

        for reason in FAILURES:
            with self.subTest(reason=reason):
                snapshot = {"failure": reason, "calls": [], "untrusted": "PRIVATE"}
                session = {"events": [{"invocationId": "fixture", "author": "git_agent",
                                       "actions": {"stateDelta": {METADATA_KEY: snapshot}}}]}
                metadata = review_metadata(session, verified=False)
                fields = cloud_review._worker_failure({"stage": "completion_verification", **metadata}).fields
                self.assertEqual(fields, {"stage": "completion_verification", "failure_reason": reason,
                                          "model_call_count": 0, "model_calls": []})

    def test_worker_failures_emit_only_bounded_fields(self) -> None:
        failure = {"stage": "completion_verification", "failure_reason": "output_limit",
                   "extra": "PRIVATE", "model_calls": [
                       {"finish_reason": "PRIVATE", "token_counts": {"prompt": True, "thinking": 10**20}},
                       {"finish_reason": "MAX_TOKENS", "token_counts": {"total": 42}},
                   ]}
        for code, output, expected in (
            (1, json.dumps(failure).encode(), "completion_verification"),
            (1, b'{"stage":"PRIVATE","failure_reason":"PRIVATE"}', "worker_response"),
            (1, b"", "worker_response"), (-9, b"PRIVATE", "worker_response"),
            (0, b"PRIVATE", "worker_response"), (0, b'{"recommendation":42}', "worker_response"),
            (0, b"x" * (cloud_review.MAX_RESPONSE + 1), "worker_response"),
        ):
            with (self.subTest(code=code, size=len(output)),
                  patch.dict(os.environ, {"GOOGLE_CLOUD_PROJECT": "fixture-project"}),
                  patch.object(cloud_review.subprocess, "Popen") as popen, patch("builtins.print") as log):
                process = popen.return_value.__enter__.return_value
                process.returncode = code
                process.communicate.return_value = (output, b"PRIVATE")
                response = self.client.post(ROUTE, params=QUERY)
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json(), {"detail": "Repository review could not be completed."})
                log.assert_called_once()
                line = log.call_args.args[0]
                self.assertNotIn("PRIVATE", line)
                event = json.loads(line)
                self.assertEqual(event["stage"], expected)
                if expected == "completion_verification":
                    self.assertEqual(event["model_call_count"], 2)
                    first, last = event["model_calls"]
                    self.assertIsNone(first["finish_reason"])
                    self.assertTrue(all(n is None for n in first["token_counts"].values()))
                    self.assertEqual(last["token_counts"]["total"], 42)
                    self.assertEqual(last["finish_reason"], "MAX_TOKENS")
        failure["model_calls"] *= 2
        self.assertNotIn("model_calls", cloud_review._worker_failure(failure).fields)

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

    def test_worker_forwards_review_limit_env_vars_only(self) -> None:
        with (patch.dict(os.environ, {
            "GOOGLE_CLOUD_PROJECT": "fixture-project",
            "GIT_AI_REVIEW_MAX_FILES": "12",
            "GIT_AI_REVIEW_MAX_EXCERPT_CHARS": "4096",
            "GOOGLE_API_KEY": "YOUR_API_KEY",
        }), patch.object(cloud_review.subprocess, "Popen") as popen):
            process = popen.return_value.__enter__.return_value
            process.returncode = 0
            process.communicate.return_value = (b'{"recommendation":"Verified"}', None)
            cloud_review._run_worker(self.root, self.root, "owner/project", "main", HEAD)
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["GIT_AI_REVIEW_MAX_FILES"], "12")
        self.assertEqual(env["GIT_AI_REVIEW_MAX_EXCERPT_CHARS"], "4096")
        self.assertNotIn("GOOGLE_API_KEY", env)


class GitHubEvidenceTests(TestCase):
    """Verify pinned refs, byte limits, and credential filtering."""

    def test_exact_response_refs_and_filtered_model_labels(self) -> None:
        branch = "ai-proj/k8s-review-identity"
        base, merge, head, tree = (value * 40 for value in "abcd")
        for base_name, head_name in (("main", branch), (branch, HEAD)):
            with self.subTest(base=base_name, head=head_name):
                responses = [
                    {"full_name": "owner/project", "private": False, "visibility": "public"},
                    {"name": base_name, "commit": {"sha": base, "commit": {"tree": {"sha": tree}}}},
                    {"name": head_name, "commit": {"sha": head, "commit": {"tree": {"sha": tree}}}},
                    {"base_commit": {"sha": base},
                     "merge_base_commit": {"sha": merge, "commit": {"tree": {"sha": tree}}}},
                ]
                with patch.object(PublicGitHub, "_get", side_effect=responses):
                    evidence, refs = compare("owner/project", base_name, head_name)
                self.assertEqual(refs, {
                    "base": base_name, "head": head_name,
                    "base_sha": base, "merge_base_sha": merge, "head_sha": head,
                })
                self.assertNotIn(branch, json.dumps(evidence))
                self.assertEqual(evidence["branch"], evidence["comparison"]["head"])
                field = "head" if head_name == branch else "base"
                self.assertEqual(evidence["comparison"][field], "[withheld filename 0]")
                if base_name == "main":
                    response = {**refs, "recommendation": "Checked"}
                    self.assertEqual(recommendation(response, branch, base, merge, head), "Checked")

    def test_invalid_or_unconfirmed_refs_cannot_become_metadata(self) -> None:
        with patch.object(PublicGitHub, "verify_repository"), patch.object(PublicGitHub, "_get") as get:
            for invalid in ("feature/../main", "feature/ghp_" + "x" * 36):
                get.reset_mock()
                with self.assertRaises(PublicationError):
                    compare("owner/project", invalid, HEAD)
                get.assert_not_called()
                get.return_value = {"name": "main", "commit": {"sha": "a" * 40, "commit": {"tree": {"sha": "b" * 40}}}}
                with self.assertRaises(PublicationError):
                    compare("owner/project", "main", invalid)
                get.assert_called_once()
            get.return_value = {"name": "different"}
            with self.assertRaisesRegex(ValueError, "different branch"):
                compare("owner/project", "main", HEAD)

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

    def test_review_limits_are_bounded_and_invalid_values_use_defaults(self) -> None:
        from src import github_review

        with patch.dict(os.environ, {"GIT_AI_REVIEW_MAX_FILES": "999", "GIT_AI_REVIEW_MAX_EXCERPT_CHARS": "0"}):
            self.assertEqual(github_review._review_limit("GIT_AI_REVIEW_MAX_FILES", 8, 24), 24)
            self.assertEqual(github_review._review_limit("GIT_AI_REVIEW_MAX_EXCERPT_CHARS", 2048, 8192), 1)
            self.assertEqual(github_review._review_limits(), (24, 1))
        with patch.dict(os.environ, {"GIT_AI_REVIEW_MAX_FILES": "invalid", "GIT_AI_REVIEW_MAX_EXCERPT_CHARS": "99999"}):
            self.assertEqual(github_review._review_limits(), (8, 8192))
        with patch.object(github_review, "MAX_EVIDENCE_BYTES", 1024), patch.dict(
            os.environ, {"GIT_AI_REVIEW_MAX_FILES": "99", "GIT_AI_REVIEW_MAX_EXCERPT_CHARS": "8192"}
        ):
            self.assertEqual(github_review._review_limits(), (24, 1024))

    def test_modified_file_prioritises_changed_lines_and_deleted_regular_files(self) -> None:
        base, head, base_tree, head_tree, merge, merge_tree = (value * 40 for value in "abcd12")
        header = "".join(f"line {i:03d}: unchanged context padding\n" for i in range(1, 140))
        before_mod = (header + "  memory: 400m\n" + "footer: true\n").encode()
        after_mod = (header + "  memory: 400Mi\n" + "footer: true\n").encode()
        added_raw = b"new_setting: enabled\n"
        deleted_raw = b"legacy_setting: removed\n"

        def blob_entry(path: str, raw: bytes) -> tuple[dict, str]:
            digest = sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
            return {"path": path, "mode": "100644", "type": "blob", "sha": digest, "size": len(raw)}, digest

        mod_b_entry, mod_b_sha = blob_entry("z_app.yaml", before_mod)
        mod_a_entry, mod_a_sha = blob_entry("z_app.yaml", after_mod)
        add_entry, add_sha = blob_entry("added.yaml", added_raw)
        del_entry, del_sha = blob_entry("deleted.yaml", deleted_raw)
        link_entry = {"path": "a_link", "mode": "120000", "type": "blob", "sha": "e" * 40, "size": 10}
        responses = {
            "": {"full_name": "owner/project", "private": False, "visibility": "public"},
            "/branches/main": {"name": "main", "commit": {"sha": base, "commit": {"tree": {"sha": base_tree}}}},
            "/branches/ai-proj%2Ffeature": {"name": HEAD, "commit": {"sha": head, "commit": {"tree": {"sha": head_tree}}}},
            f"/compare/{base}...{head}?per_page=1": {
                "base_commit": {"sha": base},
                "merge_base_commit": {"sha": merge, "commit": {"tree": {"sha": merge_tree}}},
            },
            f"/git/trees/{merge_tree}?recursive=1": {"sha": merge_tree, "truncated": False, "tree": [
                mod_b_entry, del_entry,
            ]},
            f"/git/trees/{head_tree}?recursive=1": {"sha": head_tree, "truncated": False, "tree": [
                link_entry, add_entry, mod_a_entry,
            ]},
            f"/git/blobs/{mod_b_sha}": {"sha": mod_b_sha, "size": len(before_mod), "encoding": "base64",
                                       "content": b64encode(before_mod).decode()},
            f"/git/blobs/{mod_a_sha}": {"sha": mod_a_sha, "size": len(after_mod), "encoding": "base64",
                                       "content": b64encode(after_mod).decode()},
            f"/git/blobs/{add_sha}": {"sha": add_sha, "size": len(added_raw), "encoding": "base64",
                                      "content": b64encode(added_raw).decode()},
            f"/git/blobs/{del_sha}": {"sha": del_sha, "size": len(deleted_raw), "encoding": "base64",
                                      "content": b64encode(deleted_raw).decode()},
        }
        with (patch.dict(os.environ, {"GIT_AI_REVIEW_MAX_FILES": "3", "GIT_AI_REVIEW_MAX_EXCERPT_CHARS": "400"}),
              patch.object(PublicGitHub, "_get", side_effect=lambda endpoint, limit: responses[endpoint])):
            evidence, _ = compare("owner/project", "main", HEAD)
        changes = {item["path"]: item for item in evidence["changes"]}
        self.assertEqual(set(changes), {"added.yaml", "deleted.yaml", "z_app.yaml"})
        self.assertNotIn("a_link", changes)
        self.assertIn("-  memory: 400m", changes["z_app.yaml"]["evidence"]["diff"])
        self.assertIn("+  memory: 400Mi", changes["z_app.yaml"]["evidence"]["diff"])
        self.assertNotIn("line 001:", changes["z_app.yaml"]["evidence"]["diff"])
        self.assertEqual(changes["added.yaml"]["evidence"]["head"], "new_setting: enabled\n")
        self.assertEqual(changes["deleted.yaml"]["evidence"]["merge_base"], "legacy_setting: removed\n")
        self.assertEqual(evidence["reviewed_count"], 3)
        self.assertEqual(evidence["omitted_file_limit_count"], 1)
        self.assertEqual(evidence["omitted_budget_count"], 0)
        self.assertEqual(evidence["truncated_count"], 0)

    def test_aggregate_budget_enforced_with_overhead_and_distinguishes_omissions(self) -> None:
        from src import github_review

        base, head, base_tree, head_tree, merge, merge_tree = (value * 40 for value in "abcd12")
        # Include non-ASCII text that expands in json.dumps to exercise encoding overhead.
        payload_a = ("é" * 200).encode("utf-8")
        payload_b = ("é" * 200).encode("utf-8")
        payload_c = b"small c\n"
        entries = []
        blobs = {}
        for name, raw in (("a.txt", payload_a), ("b.txt", payload_b), ("c.txt", payload_c), ("d.txt", payload_c)):
            digest = sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
            entries.append({"path": name, "mode": "100644", "type": "blob", "sha": digest, "size": len(raw)})
            blobs[f"/git/blobs/{digest}"] = {
                "sha": digest, "size": len(raw), "encoding": "base64", "content": b64encode(raw).decode(),
            }
        responses = {
            "": {"full_name": "owner/project", "private": False, "visibility": "public"},
            "/branches/main": {"name": "main", "commit": {"sha": base, "commit": {"tree": {"sha": base_tree}}}},
            "/branches/ai-proj%2Ffeature": {"name": HEAD, "commit": {"sha": head, "commit": {"tree": {"sha": head_tree}}}},
            f"/compare/{base}...{head}?per_page=1": {
                "base_commit": {"sha": base},
                "merge_base_commit": {"sha": merge, "commit": {"tree": {"sha": merge_tree}}},
            },
            f"/git/trees/{merge_tree}?recursive=1": {"sha": merge_tree, "truncated": False, "tree": []},
            f"/git/trees/{head_tree}?recursive=1": {"sha": head_tree, "truncated": False, "tree": entries},
            **blobs,
        }
        with (patch.object(github_review, "MAX_EVIDENCE_BYTES", 2400),
              patch.dict(os.environ, {"GIT_AI_REVIEW_MAX_FILES": "3", "GIT_AI_REVIEW_MAX_EXCERPT_CHARS": "4096"}),
              patch.object(PublicGitHub, "_get", side_effect=lambda endpoint, limit: responses[endpoint])):
            evidence, _ = compare("owner/project", "main", HEAD)
        serialized = json.dumps(evidence).encode("utf-8")
        self.assertLessEqual(len(serialized), 2400)
        self.assertEqual(evidence["reviewed_count"], 1)
        self.assertEqual(evidence["omitted_budget_count"], 2)
        self.assertEqual(evidence["omitted_file_limit_count"], 1)
        self.assertEqual(evidence["skipped_count"], 3)
        self.assertTrue(any("aggregate evidence budget" in line for line in evidence["limitations"]))
        self.assertTrue(any("file limit" in line for line in evidence["limitations"]))

    def test_long_context_does_not_displace_changed_lines(self) -> None:
        context = "a" * 2500 + "\n"
        evidence = self._modified_evidence(context + "memory: 400m\n", context + "memory: 400Mi\n")
        change = evidence["changes"][0]
        self.assertIn("-memory: 400m\n+memory: 400Mi", change["evidence"]["diff"])
        self.assertNotIn("changed_content_omitted", change)
        self.assertEqual(evidence["truncated_count"], 1)

    def _modified_evidence(self, before: str, after: str, mode: str = "100644") -> dict:
        with patch("src.github_review.PublicGitHub") as client:
            api = client.return_value
            api.resolve.side_effect = [("a" * 40, "base"), ("b" * 40, "head")]
            api.merge_base.return_value = ("a" * 40, "base")
            api.tree.side_effect = [
                {"app.yaml": ("100644", "c" * 40, len(before.encode()))},
                {"app.yaml": (mode, ("c" if before == after else "d") * 40, len(after.encode()))},
            ]
            api.excerpt.side_effect = [(before, None), (after, None)]
            return compare("owner/project", "main", HEAD)[0]

    def test_empty_mode_change_is_not_withheld(self) -> None:
        evidence = self._modified_evidence("", "", "100755")
        self.assertEqual(evidence["withheld_count"], 0)
        self.assertIn("100644 to 100755", evidence["changes"][0]["mode_change"])
        self.assertFalse(any("withheld" in note for note in evidence["limitations"]))

    def test_aggregate_budget_preserves_both_sides_of_replacement(self) -> None:
        with patch("src.github_review.MAX_EVIDENCE_BYTES", 1500):
            evidence = self._modified_evidence("old 😀\n" * 100, "new 😀\n" * 100)
        self.assertLessEqual(len(json.dumps(evidence).encode()), 1500)
        change = evidence["changes"][0]
        self.assertIn("-old 😀", change["evidence"]["diff"])
        self.assertIn("+new 😀", change["evidence"]["diff"])
        self.assertTrue(change["changed_content_omitted"])
        self.assertEqual(evidence["truncated_count"], 1)

    def test_truncated_diff_and_single_multibyte_excerpt_stay_within_budget(self) -> None:
        from src import github_review

        base, head, base_tree, head_tree, merge, merge_tree = (value * 40 for value in "abcd12")
        before_mod = ("old line\n" * 60).encode()
        after_mod = ("new line\n" * 60).encode()
        mod_b_sha = sha1(f"blob {len(before_mod)}\0".encode() + before_mod).hexdigest()
        mod_a_sha = sha1(f"blob {len(after_mod)}\0".encode() + after_mod).hexdigest()
        emoji_raw = ("😀" * 500).encode("utf-8")
        emoji_sha = sha1(f"blob {len(emoji_raw)}\0".encode() + emoji_raw).hexdigest()

        def tree_resp(tree_id: str, entries: list[dict]) -> dict:
            return {"sha": tree_id, "truncated": False, "tree": entries}

        responses = {
            "": {"full_name": "owner/project", "private": False, "visibility": "public"},
            "/branches/main": {"name": "main", "commit": {"sha": base, "commit": {"tree": {"sha": base_tree}}}},
            "/branches/ai-proj%2Ffeature": {"name": HEAD, "commit": {"sha": head, "commit": {"tree": {"sha": head_tree}}}},
            f"/compare/{base}...{head}?per_page=1": {
                "base_commit": {"sha": base},
                "merge_base_commit": {"sha": merge, "commit": {"tree": {"sha": merge_tree}}},
            },
            f"/git/trees/{merge_tree}?recursive=1": tree_resp(merge_tree, [
                {"path": "mod.txt", "mode": "100644", "type": "blob", "sha": mod_b_sha, "size": len(before_mod)},
            ]),
            f"/git/trees/{head_tree}?recursive=1": tree_resp(head_tree, [
                {"path": "mod.txt", "mode": "100644", "type": "blob", "sha": mod_a_sha, "size": len(after_mod)},
            ]),
            f"/git/blobs/{mod_b_sha}": {"sha": mod_b_sha, "size": len(before_mod), "encoding": "base64",
                                       "content": b64encode(before_mod).decode()},
            f"/git/blobs/{mod_a_sha}": {"sha": mod_a_sha, "size": len(after_mod), "encoding": "base64",
                                       "content": b64encode(after_mod).decode()},
        }
        with (patch.dict(os.environ, {"GIT_AI_REVIEW_MAX_EXCERPT_CHARS": "120"}),
              patch.object(PublicGitHub, "_get", side_effect=lambda endpoint, limit: responses[endpoint])):
            evidence, _ = compare("owner/project", "main", HEAD)
        self.assertEqual(evidence["truncated_count"], 1)
        self.assertTrue(evidence["changes"][0]["truncated"])
        change = evidence["changes"][0]
        self.assertLessEqual(len(change["evidence"]["diff"]), 120)
        self.assertIn("-old line", change["evidence"]["diff"])
        self.assertIn("+new line", change["evidence"]["diff"])
        self.assertTrue(change["changed_content_omitted"])
        self.assertTrue(any("omit some changed text" in note for note in evidence["limitations"]))
        self.assertTrue(any("truncated" in line for line in evidence["limitations"]))

        responses[f"/git/trees/{merge_tree}?recursive=1"] = tree_resp(merge_tree, [])
        responses[f"/git/trees/{head_tree}?recursive=1"] = tree_resp(head_tree, [
            {"path": "emoji.txt", "mode": "100644", "type": "blob", "sha": emoji_sha, "size": len(emoji_raw)},
        ])
        responses[f"/git/blobs/{emoji_sha}"] = {"sha": emoji_sha, "size": len(emoji_raw), "encoding": "base64",
                                                 "content": b64encode(emoji_raw).decode()}
        with (patch.object(github_review, "MAX_EVIDENCE_BYTES", 1500),
              patch.dict(os.environ, {"GIT_AI_REVIEW_MAX_EXCERPT_CHARS": "8192"}),
              patch.object(PublicGitHub, "_get", side_effect=lambda endpoint, limit: responses[endpoint])):
            evidence, _ = compare("owner/project", "main", HEAD)
        self.assertLessEqual(len(json.dumps(evidence).encode("utf-8")), 1500)
        self.assertEqual(evidence["reviewed_count"], 1)
        self.assertEqual(evidence["truncated_count"], 1)
        self.assertLess(len(evidence["changes"][0]["evidence"]["head"]), 500)

    def test_sensitive_paths_and_secret_excerpts_remain_withheld(self) -> None:
        base, head, base_tree, head_tree, merge, merge_tree = (value * 40 for value in "abcd12")
        synthetic_value = "sk-" + "x" * 22
        synthetic_name = "ghp_" + "y" * 22
        secret_raw = f"api_key: {synthetic_value}\n".encode()
        secret_sha = sha1(f"blob {len(secret_raw)}\0".encode() + secret_raw).hexdigest()
        clean_raw = b"ok: true\n"
        clean_sha = sha1(f"blob {len(clean_raw)}\0".encode() + clean_raw).hexdigest()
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
                {"path": "config.py", "mode": "100644", "type": "blob", "sha": secret_sha, "size": len(secret_raw)},
                {"path": f"{synthetic_name}.txt", "mode": "100644", "type": "blob",
                 "sha": clean_sha, "size": len(clean_raw)},
                {"path": "safe.txt", "mode": "100644", "type": "blob", "sha": clean_sha, "size": len(clean_raw)},
            ]},
            f"/git/blobs/{secret_sha}": {"sha": secret_sha, "size": len(secret_raw), "encoding": "base64",
                                         "content": b64encode(secret_raw).decode()},
            f"/git/blobs/{clean_sha}": {"sha": clean_sha, "size": len(clean_raw), "encoding": "base64",
                                        "content": b64encode(clean_raw).decode()},
        }
        with patch.object(PublicGitHub, "_get", side_effect=lambda endpoint, limit: responses[endpoint]):
            evidence, _ = compare("owner/project", "main", HEAD)
        serialized = json.dumps(evidence)
        self.assertNotIn(synthetic_value, serialized)
        self.assertNotIn(synthetic_name, serialized)
        self.assertEqual(evidence["excerpted_count"], 1)
        self.assertEqual(evidence["withheld_count"], 2)
        self.assertEqual(evidence["omitted_budget_count"], 0)
        self.assertEqual(evidence["omitted_file_limit_count"], 0)
        self.assertFalse(any("omitted" in line for line in evidence["limitations"]))

    def test_hosted_instructions_keep_publication_guidance_workstation_only(self) -> None:
        from git_agent.agent import REPORT_INSTRUCTION

        hosted, workstation = REPORT_INSTRUCTION.split("For workstation review", 1)
        self.assertIn("hosted committed-source review", hosted.lower())
        self.assertIn("potential operational risks", REPORT_INSTRUCTION.lower())
        self.assertIn("observed\nruntime outcomes", REPORT_INSTRUCTION.lower())
        for phrase in ("what to stage", "leave staged", "staged and unstaged", "commit message", "uninitialised"):
            self.assertNotIn(phrase, hosted.lower())
            self.assertIn(phrase, workstation.lower())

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

    def test_comparison_operation_and_budget_diagnostics(self) -> None:
        from src import github_review

        for operation in ("repository", "base_branch", "head_branch", "merge_base", "merge_tree", "head_tree", "blob"):
            progress = {}
            with self.subTest(operation=operation), patch.object(github_review, "PublicGitHub") as client:
                api = client.return_value
                failure = ValueError("PRIVATE")
                api.verify_repository.side_effect = failure if operation == "repository" else None
                api.resolve.side_effect = [
                    failure if operation == "base_branch" else ("a", "before"),
                    failure if operation == "head_branch" else ("b", "after"),
                ]
                api.merge_base.side_effect = failure if operation == "merge_base" else None
                api.merge_base.return_value = ("a", "before")
                api.tree.side_effect = [
                    failure if operation == "merge_tree" else {},
                    failure if operation == "head_tree" else {"app.py": ("100644", "c", 1)},
                ]
                api.excerpt.side_effect = failure
                with self.assertRaises(ValueError):
                    compare("owner/project", "main", HEAD, progress=progress)
                self.assertEqual(progress, {"operation": operation})
        for field, expected in (("deadline", "download_deadline"), ("remaining", "download_limit")):
            client = PublicGitHub("owner/project")
            setattr(client, field, 0)
            with self.assertRaises(ValueError) as caught:
                client.verify_repository()
            self.assertEqual(cloud_review._comparison_reason(caught.exception), expected)
        self.assertEqual(cloud_review._worker_failure({
            "stage": "repository_comparison", "operation": "PRIVATE", "github_status": 999,
            "failure_reason": "PRIVATE",
        }).fields, {"stage": "repository_comparison", "failure_reason": "execution_error"})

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


class RecommendationTests(TestCase):
    def test_review_references_and_discussion(self) -> None:
        from src.security import filtered_text, safe_recommendation

        for reference in (REVIEW_PATH, PINNED_SHA):
            self.assertIsNone(filtered_text(reference.encode())[0])
            for report in (f"Review {reference}.", f"Check `{reference}` before rollout."):
                self.assertTrue(safe_recommendation(report, paths={REVIEW_PATH}, commits={PINNED_SHA}))
                self.assertFalse(safe_recommendation(report, paths=set(), commits=set()))
        self.assertTrue(safe_recommendation(
            "Verify authentication through WIF. Avoid logging credentials or the Authorization header. "
            "Check `serviceAccountName`, `secretKeyRef` and `automountServiceAccountToken`.",
            paths=set(), commits=set(),
        ))

    def test_references_never_hide_other_findings(self) -> None:
        from src.security import safe_recommendation

        disguised = "q9mfx839w47r/z28ldk518efn.py"
        for unsafe in (
            "ghp_" + "a" * 25, "AKIA" + "A" * 16, "password: short", "api_key=abc",
            f"`token`: `{PINNED_SHA}`", f"**Bearer** `{PINNED_SHA}`",
            f"token={PINNED_SHA}", f"Authorization: Bearer {PINNED_SHA}", f"Basic {REVIEW_PATH}",
            f"Bearer\n+{PINNED_SHA}", f"https://user:{PINNED_SHA}@example.invalid",
            "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5, "kind: Secret", "unsafe\x00",
            "AB7C_XYZWKLPQ_MNOPQRS_VZTR", PINNED_SHA[:-1], PINNED_SHA + "a", "x" + PINNED_SHA,
            REVIEW_PATH + ".bak", REVIEW_PATH + "/extra", "other/" + REVIEW_PATH, disguised,
            f"commit {PINNED_SHA[::-1]}", f"```yaml\ntoken: {REVIEW_PATH}\n```",
            "apps/production/kubernetes/v1/secret.yaml", "sk-" + "y" * 24 + "/settings.yaml",
        ):
            report = f"Review `{REVIEW_PATH}` at commit {PINNED_SHA}.\n{unsafe}"
            with self.subTest(case=unsafe[:4]):
                self.assertFalse(safe_recommendation(
                    report, paths={REVIEW_PATH, disguised, "apps/production/kubernetes/v1/secret.yaml"},
                    commits={PINNED_SHA, disguised},
                ))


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
                    "merge_base_sha": "c" * 40, "head_sha": PINNED_SHA}
            report = f"Check authentication and `serviceAccountName` in `{REVIEW_PATH}` at commit {PINNED_SHA}."
            evidence = {"success": True, "branch": HEAD, "comparison": refs,
                        "changes": [{"path": REVIEW_PATH,
                                     "evidence": {"head": "resources:\n  limits:\n    memory: 512Mi\n"}}]}

            async def generate(_model, request, stream=False):
                requests.append(request)
                if len(requests) == 1:
                    part = types.Part.from_function_call(name="inspect_repository", args={})
                else:
                    part = types.Part(text=report)
                yield LlmResponse(content=types.Content(role="model", parts=[part]),
                                  finish_reason=types.FinishReason.STOP)

            with (patch.object(git_tools, "CONFIG"), patch.object(git_tools, "_git") as git,
                  patch.object(cloud_review, "compare", return_value=(evidence, refs)),
                  patch.object(Gemini, "generate_content_async", generate)):
                result = await cloud_review._worker(repo, "owner/project", "main", HEAD)
            self.assertEqual(result, {"recommendation": report, **refs})
            self.assertEqual(len(requests), 2)
            self.assertIn("Call inspect_repository exactly once", requests[0].config.system_instruction)
            self.assertEqual(requests[1].config.tool_config.function_calling_config.mode, "NONE")
            self.assertIn("Check resource quantities, units, and case-sensitive\nsuffixes.",
                          requests[1].config.system_instruction)
            self.assertEqual(requests[1].contents[-1].parts[0].function_response.response, evidence)
            self.assertEqual(list(repo.iterdir()), [])
            git.assert_not_called()

    async def test_github_failures_stop_before_adk_and_survive_log_validation(self) -> None:
        import socket
        import ssl
        from urllib.error import URLError
        from src import git_tools

        for error, reason in (
            (HTTPError("PRIVATE", 403, "PRIVATE", {"X-RateLimit-Remaining": "0"}, None), "github_rate_limit"),
            (HTTPError("PRIVATE", 403, "PRIVATE", {}, None), "github_http_error"),
            (HTTPError("PRIVATE", 429, "PRIVATE", {}, None), "github_rate_limit"),
            (HTTPError("PRIVATE", 503, "PRIVATE", {}, None), "github_http_error"),
            (URLError(socket.gaierror("PRIVATE")), "dns_error"),
            (URLError(ssl.SSLError("PRIVATE")), "tls_error"),
            (URLError(TimeoutError("PRIVATE")), "request_timeout"),
            (ConnectionResetError("PRIVATE"), "network_error"),
            (json.JSONDecodeError("PRIVATE", "PRIVATE", 0), "invalid_json"),
            (RuntimeError("PRIVATE"), "execution_error"),
        ):
            with (self.subTest(reason=reason), TemporaryDirectory() as directory,
                  patch.object(git_tools, "CONFIG"), patch.object(PublicGitHub, "_get", side_effect=error),
                  patch("google.adk.runners.InMemoryRunner") as runner):
                repo = Path(directory) / "repository"
                repo.mkdir()
                diagnostics = {}
                with self.assertRaises(type(error)):
                    await cloud_review._worker(repo, "owner/project", "main", HEAD, diagnostics)
                runner.assert_not_called()
                expected = {"stage": "repository_comparison", "operation": "repository", "failure_reason": reason}
                if isinstance(error, HTTPError):
                    expected["github_status"] = error.code
                fields = cloud_review._worker_failure(diagnostics).fields
                self.assertEqual(cloud_review._worker_failure(json.loads(json.dumps(fields))).fields, expected)

    async def test_pre_inference_failures(self) -> None:
        from src import git_tools, github_review

        def screen(*args, **kwargs):
            return github_review._filter_evidence(b"PRIVATE")

        for effect, expected in ((ValueError("PRIVATE"), "repository_comparison"),
                                 (screen, "evidence_filtering"), (None, "adk_execution")):
            diagnostics = {}
            with (self.subTest(stage=expected), TemporaryDirectory() as directory,
                  patch.object(git_tools, "CONFIG"), patch.object(cloud_review, "compare", side_effect=effect, return_value=({}, {})),
                  patch.object(github_review, "filtered_text", side_effect=RuntimeError("PRIVATE")),
                  patch("google.adk.runners.InMemoryRunner", side_effect=RuntimeError("PRIVATE"))):
                repo = Path(directory) / "repository"
                repo.mkdir()
                with self.assertRaises((ValueError, RuntimeError)):
                    await cloud_review._worker(repo, "owner/project", "main", HEAD, diagnostics)
                self.assertEqual(diagnostics["stage"], expected)
                if expected == "repository_comparison":
                    self.assertEqual(diagnostics["failure_reason"], "validation_failed")

    async def test_mocked_model_failure_diagnostics(self) -> None:
        from google.adk.models import LlmResponse
        from google.adk.models.google_llm import Gemini
        from google.genai import types
        from src import git_tools

        for report, finish, reason in (
            ("Check apps/production/kubernetes/v2/deployment.yaml", "STOP", "recommendation_filtered"),
            ("Review commit " + "0123456789abcdef" * 2, "STOP", "recommendation_filtered"),
            (f"Check {REVIEW_PATH} at {PINNED_SHA}. token=unsafe", "STOP", "recommendation_filtered"),
            ("x" * 32769, "STOP", "recommendation_too_large"),
            ("PRIVATE", "MAX_TOKENS", "output_limit"),
            ("PRIVATE", "SAFETY", "invalid_finish_reason"),
            ("PRIVATE", None, "missing_finish_reason"),
            (" ", "STOP", "empty_response"),
            (None, "STOP", "model_error"),
        ):
            diagnostics = {"failure_reason": "execution_error"}
            attempts = []

            async def generate(_model, request, stream=False):
                attempts.append(1)
                if len(attempts) == 1:
                    part = types.Part.from_function_call(name="inspect_repository", args={})
                    stop = "STOP"
                elif report is None:
                    raise RuntimeError("PRIVATE")
                else:
                    part = types.Part(text=report)
                    stop = finish
                yield LlmResponse(content=types.Content(role="model", parts=[part]), finish_reason=stop,
                                  usage_metadata=types.GenerateContentResponseUsageMetadata(total_token_count=37))

            with (self.subTest(reason=reason), TemporaryDirectory() as directory,
                  patch.object(git_tools, "CONFIG"),
                  patch.object(cloud_review, "compare", return_value=(
                      {"success": True, "changes": [{"path": REVIEW_PATH}]}, {"head_sha": PINNED_SHA},
                  )),
                  patch.object(Gemini, "generate_content_async", generate)):
                repo = Path(directory) / "repository"
                repo.mkdir()
                with self.assertRaises(ValueError):
                    await cloud_review._worker(repo, "owner/project", "main", HEAD, diagnostics)
                fields = cloud_review._worker_failure(diagnostics).fields
                self.assertEqual(fields["failure_reason"], reason)
                self.assertEqual(fields["attempt_count"], 2)
                self.assertEqual(len(attempts), 2)
                self.assertEqual(fields["stage"], "recommendation_filtering" if reason.startswith("recommendation")
                                 else "completion_verification")
                self.assertEqual(fields["model_call_count"], 2)
                self.assertEqual(fields["model_calls"][0]["token_counts"]["total"], 37)
                self.assertNotIn("PRIVATE", json.dumps(fields))
