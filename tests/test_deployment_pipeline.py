"""Exercise the production shell gates with local fixture commands only."""

from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase

PIPELINE = Path(__file__).resolve().parents[1] / "deployment" / "pipeline.sh"
SERVICE = "google_cloud_run_v2_service.review[0]"
URL = "https://fixture.a.run.app"


class DeploymentPipelineTests(TestCase):
    """Validate HTTP acceptance and the unchanged saved-plan checks offline."""

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.env = {"PATH": f"{self.root}:{os.defpath}"}

    def stub(self, name: str, script: str) -> None:
        command = self.root / name
        command.write_text("#!/bin/bash\nset -euo pipefail\n" + script)
        command.chmod(0o700)

    def pipeline(self, mode: str, **values: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(PIPELINE), mode], cwd=self.root, env={**self.env, **values},
            capture_output=True, text=True, timeout=10, check=False,
        )

    def test_health_requires_authenticated_200_with_exact_json_and_anonymous_denial(self) -> None:
        self.stub("curl", """
[[ ${@: -1} == https://fixture.a.run.app/health ]]
if [[ $1 == --config ]]; then
  [[ $(<"$2") == 'header = "Authorization: Bearer example"' ]]
  [[ ! -v HEALTH_TOKEN ]]
  mode=authenticated
  code=$AUTH_CODE
else
  mode=anonymous
  code=$ANON_CODE
fi
printf '%s\\n' "$mode" >> requests
while (( $# )); do
  if [[ $1 == --output ]]; then
    printf '%s' "$BODY" > "$2"
    break
  fi
  shift
done
printf '%s' "$code"
if [[ $mode == authenticated && $code == 404 ]]; then exit 22; fi
""")
        for auth, anonymous, body, error in (
            ("200", "401", '{"status":"ok"}', ""),
            ("200", "403", '{"status":"ok"}', ""),
            ("404", "403", '{"status":"ok"}', "health request failed"),
            ("302", "403", '{"status":"ok"}', "did not return HTTP 200"),
            ("200", "403", '{"status":"ok","extra":true}', "response did not match"),
            ("200", "403", '{"status":"ok"} {"status":"ok"}', "response did not match"),
            ("200", "404", '{"status":"ok"}', "did not deny anonymous access"),
            ("200", "200", '{"status":"ok"}', "did not deny anonymous access"),
        ):
            with self.subTest(auth=auth, anonymous=anonymous, body=body):
                (self.root / "requests").unlink(missing_ok=True)
                result = self.pipeline("health", SERVICE_URL=URL, HEALTH_TOKEN="example",
                                       AUTH_CODE=auth, ANON_CODE=anonymous, BODY=body)
                self.assertEqual(result.returncode, int(bool(error)), result.stderr)
                if error:
                    self.assertIn(error, result.stderr)
                else:
                    self.assertIn("Authenticated health and anonymous denial verified", result.stdout)
                expected = ["authenticated"]
                if auth == "200" and body == '{"status":"ok"}':
                    expected.append("anonymous")
                self.assertEqual((self.root / "requests").read_text().splitlines(), expected)
                self.assertNotIn("example", result.stdout + result.stderr)

    def test_saved_plan_allows_health_rollout_and_rejects_unsafe_changes(self) -> None:
        commit = "a" * 40
        image_prefix = "europe-west2-docker.pkg.dev/fixture-project/ai-proj-git-ai-agent/git-ai-agent"
        image = f"{image_prefix}@sha256:" + "b" * 64
        previous_image = f"{image_prefix}@sha256:" + "c" * 64

        def template(reference: str, path: str) -> list:
            probe = [{"http_get": [{"path": path}]}]
            return [{"containers": [{"image": reference, "startup_probe": probe, "liveness_probe": probe}]}]

        before = {"template": template(previous_image, "/healthz"), "deletion_protection": True,
                  "invoker_iam_disabled": False}
        after = {**before, "template": template(image, "/health")}
        resource = {"address": SERVICE, "values": after}
        plan = {"errored": False,
                "planned_values": {"root_module": {"resources": [resource]}},
                "resource_changes": [{"address": SERVICE,
                                      "change": {"actions": ["update"], "before": before, "after": after}}]}
        credentials = self.root / "adc.json"
        credentials.write_text(json.dumps({
            "type": "external_account",
            "service_account_impersonation_url": "https://iamcredentials.googleapis.com/fixture",
        }))
        self.stub("git", '[[ "$*" == "rev-parse HEAD" ]]\nprintf "%s" "$GITHUB_SHA"\n')
        self.stub("gcloud", """
case "$1 $2" in
  "auth print-access-token"|"auth application-default") ;;
  "storage cp") cp fixture.tfplan "$4" ;;
  *) exit 1 ;;
esac
""")
        self.stub("terraform", """
[[ $1 == -chdir=deployment/terraform ]]
case "$2" in
  init) ;;
  show) [[ $3 == -json ]]; cat "$4" ;;
  apply) [[ $3 == -lock-timeout=2m ]]; touch applied ;;
  output) [[ "$3 $4" == "-raw url" ]]; echo https://fixture.a.run.app ;;
  *) exit 1 ;;
esac
""")
        self.env.update({
            "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_SHA": commit,
            "GITHUB_RUN_ID": "12", "GITHUB_RUN_ATTEMPT": "1", "PROJECT": "fixture-project",
            "REGION": "europe-west2", "STATE_BUCKET": "fixture-project-git-ai-production-state",
            "PLAN_BUCKET": "fixture-project-git-ai-production-plans", "PLANNED_IMAGE": image,
            "GOOGLE_APPLICATION_CREDENTIALS": str(credentials),
            "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE": str(credentials), "GITHUB_OUTPUT": "output",
        })
        for case in ("rollout", "other resource", "delete", "replace", "disable deletion protection",
                     "disable invoker IAM", "wrong image", "checksum mismatch"):
            with self.subTest(case=case):
                (self.root / "applied").unlink(missing_ok=True)
                candidate = deepcopy(plan)
                change = candidate["resource_changes"][0]
                values = candidate["planned_values"]["root_module"]["resources"][0]["values"]
                if case == "other resource":
                    change["address"] = "google_project_iam_member.fixture"
                elif case in {"delete", "replace"}:
                    change["change"]["actions"] = ["delete"] if case == "delete" else ["delete", "create"]
                elif case == "disable deletion protection":
                    values["deletion_protection"] = False
                elif case == "disable invoker IAM":
                    values["invoker_iam_disabled"] = True
                elif case == "wrong image":
                    values["template"][0]["containers"][0]["image"] = previous_image
                raw = json.dumps(candidate).encode()
                (self.root / "fixture.tfplan").write_bytes(raw)
                checksum = "0" * 64 if case == "checksum mismatch" else sha256(raw).hexdigest()
                result = self.pipeline("apply", PLAN_CHECKSUM=checksum)
                if case == "rollout":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue((self.root / "applied").exists())
                    self.assertEqual((self.root / "output").read_text(), f"url={URL}\n")
                else:
                    self.assertEqual(result.returncode, 1)
                    self.assertFalse((self.root / "applied").exists())
                    expected = "integrity verification failed" if case == "checksum mismatch" else "deployment safeguards"
                    self.assertIn(expected, result.stderr)

    def test_plan_forwards_optional_review_limit_variables_only_when_non_empty(self) -> None:
        commit = "a" * 40
        image_prefix = "europe-west2-docker.pkg.dev/fixture-project/ai-proj-git-ai-agent/git-ai-agent"
        image = f"{image_prefix}@sha256:" + "b" * 64
        plan = {
            "errored": False,
            "planned_values": {"root_module": {"resources": [{"address": SERVICE, "values": {
                "deletion_protection": True, "invoker_iam_disabled": False,
                "template": [{"containers": [{"image": image}]}],
            }}]}},
            "resource_changes": [{"address": SERVICE, "change": {"actions": ["update"]}}],
        }
        (self.root / "fixture.json").write_text(json.dumps(plan))
        credentials = self.root / "adc.json"
        credentials.write_text(json.dumps({
            "type": "external_account",
            "service_account_impersonation_url": "https://iamcredentials.googleapis.com/fixture",
        }))
        self.stub("git", '[[ "$*" == "rev-parse HEAD" ]]\nprintf "%s" "$GITHUB_SHA"\n')
        self.stub("docker", f'if [[ $1 == image && $2 == inspect ]]; then printf \'%s\' \'["{image}"]\'; fi\n')
        self.stub("gcloud", 'exit 0\n')
        self.stub("terraform", """
[[ $1 == -chdir=deployment/terraform ]]
case "$2" in
  init) ;;
  plan)
    printf 'files=%s;chars=%s\\n' "${TF_VAR_review_max_files-<unset>}" "${TF_VAR_review_max_excerpt_chars-<unset>}" > recorded_vars
    out="${@: -1}"
    cp fixture.json "${out#-out=}"
    ;;
  show) cat "$4" ;;
  *) exit 1 ;;
esac
""")
        base_env = {
            "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_SHA": commit,
            "GITHUB_RUN_ID": "12", "GITHUB_RUN_ATTEMPT": "1", "PROJECT": "fixture-project",
            "REGION": "europe-west2", "STATE_BUCKET": "fixture-project-git-ai-production-state",
            "PLAN_BUCKET": "fixture-project-git-ai-production-plans",
            "GOOGLE_APPLICATION_CREDENTIALS": str(credentials),
            "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE": str(credentials),
            "GITHUB_OUTPUT": str(self.root / "output"), "GITHUB_STEP_SUMMARY": str(self.root / "summary"),
        }
        empty = self.pipeline("plan", **base_env, GIT_AI_REVIEW_MAX_FILES="", GIT_AI_REVIEW_MAX_EXCERPT_CHARS="")
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual((self.root / "recorded_vars").read_text(), "files=<unset>;chars=<unset>\n")

        configured = self.pipeline("plan", **base_env, GIT_AI_REVIEW_MAX_FILES="16", GIT_AI_REVIEW_MAX_EXCERPT_CHARS="4096")
        self.assertEqual(configured.returncode, 0, configured.stderr)
        self.assertEqual((self.root / "recorded_vars").read_text(), "files=16;chars=4096\n")
