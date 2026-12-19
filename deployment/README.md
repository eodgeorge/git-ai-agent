# Cloud Run operator runbook

Cloud Run serves a one-shot, read-only ADK review at `POST /review/<alias>?head=<branch>`. Its deployment defaults are project `agent-k8s-management-516108`, region `europe-west2` and environment `production`. Those defaults retain the existing service, registry, and runtime identity names. Gemini keeps its existing Enterprise configuration, global endpoint, model, logical call limits and maximum request timeout. Cloud Run IAM authenticates callers. The attached runtime service account supplies keyless ADC and has the model prediction permission. Existing project and organisation IAM still applies.

Configure aliases with a public GitHub owner/repository and a base branch. Every invoker can review every configured alias. Use separate service boundaries for different audiences. The hosted service resolves both branch tips once, then reads immutable trees and verifies selected blob bytes against their Git object IDs. It asks GitHub to compare the pinned commits, then compares the merge-base tree with the feature head tree, equivalent to `git diff base...head`. Changes confined to the base branch stay outside the review. This endpoint accepts no arbitrary prompt, repository URL, filesystem path or credentials.

GitHub requests use anonymous HTTPS GET to the fixed API origin with redirects and proxies disabled. The image contains neither Git nor GitHub CLI, and repository configuration is never executed. The worker uses a fresh temporary workspace and in-memory ADK session. It caps GitHub downloads at 4 MiB and 20 seconds, tree metadata at 10,000 entries per tree, reviewed files via `GIT_AI_REVIEW_MAX_FILES` at 8 by default (configurable up to 24), excerpt text via `GIT_AI_REVIEW_MAX_EXCERPT_CHARS` at 2,048 characters per file or diff by default (configurable up to 8,192), aggregate serialized evidence at 48 KiB (49,152 bytes including metadata and encoding overhead), and the entire worker at 115 seconds. File selection prioritises regular changed files with readable content across added, modified, and deleted paths, using bounded-context diffs for modified files. Evidence reports reviewed, excerpted, withheld, truncated, file-limit-omitted, and budget-omitted counts. The comparison API response has a 1 MiB cap within the shared download budget. API throttling, missing ancestry, oversized responses, or verification failures stop the review. Application logs contain generic outcomes. Cloud Run request logs can include route and query metadata, so use non-sensitive aliases and public branch names. Credential filtering is heuristic. Workstation inspection and publication remain separate and retain uncommitted-change support.

## Local validation

Use Terraform 1.7 or later for the mocked provider plans.

```bash
uv sync --locked
uv run --no-sync python -m unittest discover -s tests -v
terraform fmt -check -recursive deployment
terraform -chdir=deployment/state-bootstrap init -backend=false
terraform -chdir=deployment/state-bootstrap validate
terraform -chdir=deployment/identity-bootstrap init -backend=false
terraform -chdir=deployment/identity-bootstrap validate
terraform -chdir=deployment/identity-bootstrap test
terraform -chdir=deployment/terraform init -backend=false
terraform -chdir=deployment/terraform validate
terraform -chdir=deployment/terraform test

docker build --platform linux/amd64 -t ai-proj-git-ai-agent:local .
bash deployment/smoke.sh ai-proj-git-ai-agent:local
```

These checks run without provisioning or inference.

## Production deployment sequence

Run the stages below in order from the repository root. Before bootstrap, identify the production project and GitHub repository, run the local validation above, and prepare operator keyless ADC, an authenticated `gh` CLI, Terraform, Docker, and `jq`. Use a repository and GitHub plan that support required deployment reviewers and disabling administrator bypass. Keep Terraform state, saved plans and rendered plan contents private. An authorised operator must review and approve each bootstrap plan before applying it. Configure repository variables and dispatch CI/CD only after bootstrap.

### 1. Bootstrap production state

Use the state-bootstrap, application and identity-bootstrap Terraform roots with operator-controlled keyless ADC. Keep bootstrap state in an approved protected location. State operators need bucket-scoped Storage Object Admin for state and native GCS lock objects. The runtime identity has no such access. The bucket uses versioning, uniform bucket-level access, enforced public access prevention and deletion protection. [Terraform GCS backend](https://developer.hashicorp.com/terraform/language/backend/gcs)

Set these values consistently for all three roots and replace the state writer with your approved state operator:

```bash
export TF_VAR_project_id=agent-k8s-management-516108
export TF_VAR_region=europe-west2
export TF_VAR_environment=production
export TF_VAR_state_writers='["group:REPLACE_WITH_STATE_OPERATORS"]'

terraform -chdir=deployment/state-bootstrap init
terraform -chdir=deployment/state-bootstrap plan -out=state-bootstrap.tfplan
terraform -chdir=deployment/state-bootstrap apply state-bootstrap.tfplan
```

For a new application state, read the bucket from the applied state-bootstrap root and initialise the GCS backend. Stop if the output command fails or returns an empty value.

```bash
(
  set -euo pipefail
  BUCKET="$(terraform -chdir=deployment/state-bootstrap output -raw bucket)"
  test -n "$BUCKET"
  terraform -chdir=deployment/terraform init \
    -backend-config="bucket=$BUCKET" -backend-config="prefix=git-ai-agent/$TF_VAR_environment"
)
```

For an existing deployment, back up the current state privately and use the same command with `-migrate-state` from the existing working directory. Verify the migrated resource addresses and inspect the first plan before applying. Do not create a second state for resources already under management. Keep backend locking enabled.

### 2. Bootstrap the application registry, runtime and service

For a **new registry only**, review and apply a targeted plan so the registry exists before the image is pushed. A full deployment plan requires a digest, invokers and an allowlist. Omitting the image fails planning while retaining the service resource address.

```bash
terraform -chdir=deployment/terraform plan -target=google_artifact_registry_repository.image -out=registry.tfplan
terraform -chdir=deployment/terraform apply registry.tfplan

SERVICE=ai-proj-git-ai-agent
if [ "$TF_VAR_environment" != production ]; then SERVICE="$SERVICE-$TF_VAR_environment"; fi
IMAGE="$TF_VAR_region-docker.pkg.dev/$TF_VAR_project_id/$SERVICE/git-ai-agent"
gcloud auth configure-docker "$TF_VAR_region-docker.pkg.dev"
docker build --platform linux/amd64 -t "$IMAGE:reviewed" .
docker push "$IMAGE:reviewed"
docker inspect --format '{{join .RepoDigests "\\n"}}' "$IMAGE:reviewed"
```

Create ignored `deployment/terraform/operator.tfvars`. Use the image's exact registry digest, real authorised invokers, and public repositories you approve for model access.

```hcl
image    = "europe-west2-docker.pkg.dev/agent-k8s-management-516108/ai-proj-git-ai-agent/git-ai-agent@sha256:REPLACE_WITH_DIGEST"
invokers = ["user:operator@example.invalid"]
repositories = {
  selected = { repository = "OWNER/REPOSITORY", base = "main" }
}
# Optional hosted review coverage bounds (defaults shown):
# review_max_files         = 8     # integer 1..24
# review_max_excerpt_chars = 2048  # integer 1..8192
```

#### Hosted review coverage configuration

The Cloud Run service exposes two optional environment variables to control hosted evidence coverage within the fixed 48 KiB (`49,152`-byte) aggregate serialized evidence budget:

- **`GIT_AI_REVIEW_MAX_FILES`**: Default `8`, maximum `24` (clamped to `[1, 24]`; invalid values fall back to `8`).
- **`GIT_AI_REVIEW_MAX_EXCERPT_CHARS`**: Default `2048`, maximum `8192` (clamped to `[1, 8192]` and bounded by the 48 KiB aggregate serialized evidence budget; invalid values fall back to `2048`).

Even when both variables are set to their maximums, `compare()` enforces the 48 KiB serialized JSON byte limit (including comparison metadata, limitations, and encoding overhead) before accepting each entry and reports budget-related omissions separately from file-limit omissions. Configure these limits through the managed deployment process rather than out-of-band console edits so subsequent Terraform runs preserve them:

- **Operator Terraform runs**: Set `review_max_files` and `review_max_excerpt_chars` in `deployment/terraform/operator.tfvars` (or `TF_VAR_review_max_files` / `TF_VAR_review_max_excerpt_chars`).
- **Managed GitHub Actions deployments (`.github/workflows/deploy.yml`)**: Set optional repository variables `GIT_AI_REVIEW_MAX_FILES` and `GIT_AI_REVIEW_MAX_EXCERPT_CHARS` (for example with `gh variable set`). `deployment/pipeline.sh` forwards non-empty values to `TF_VAR_review_max_files` and `TF_VAR_review_max_excerpt_chars`; Terraform validates the integer bounds at plan time and Cloud Run passes them into the isolated review worker. Leave them unset to keep the defaults (`8` and `2048`).

```bash
terraform -chdir=deployment/terraform plan -var-file=operator.tfvars -out=rollout.tfplan
terraform -chdir=deployment/terraform apply rollout.tfplan
URL="$(terraform -chdir=deployment/terraform output -raw url)"
curl -sS -o /dev/null -w '%{http_code}\n' "$URL/health"
curl --fail-with-body -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$URL/health"
```

Expect HTTP 401 or 403 without credentials and HTTP 200 with exactly `{"status":"ok"}` with a permitted identity. HTTP 404 fails either check. The health handler does not run inference or access repositories. The service starts at zero instances and caps scaling and request concurrency at one.

The previous `/healthz` route could pass direct container tests and platform probes while returning a Google Frontend 404 through both public service URLs. An authenticated request to `/` reached FastAPI, and an anonymous request was denied. Cloud Run reserves some paths ending in `z`. The evidence points to that restriction and calls for a route change without IAM or network changes. Confirm it by deploying and verifying the corrected revision. [Cloud Run reserved URL paths](https://docs.cloud.google.com/run/docs/known-issues#reserved-url-paths)

### 3. Bootstrap deployment identities and access

An authorised bootstrap operator owns API enablement, service accounts, the federation provider, IAM roles and bindings, buckets, initial Cloud Run creation, and invoker policy. First initialise the versioned production state and deploy the initial application with the commands above. Use the `git-ai-agent/production` backend prefix. The identity root attaches bindings to the existing production bucket, registry, service and runtime identity. Keep its state separately under operator control. Deployments never run either bootstrap root.

Use an operator with the required service enablement, WIF policy administration, IAM custom role and policy administration, and bucket administration permissions. Use a separate account for runtime model prediction. The planner can inspect Terraform-managed infrastructure, read production state, publish to the application registry, and create objects and list object names in the private plan bucket. It cannot read plan contents, overwrite or delete plans, update Cloud Run or write state. The deployer can read the application registry and the saved plan, update the existing Cloud Run service, act as its specific runtime identity and write state and native lock objects in the production state bucket. It cannot change IAM policy, federation, APIs, or its own privileges. Both pipeline accounts have project-level read permissions needed to refresh Terraform-managed IAM and API metadata. Each successful job obtains short-lived OIDC-based credentials, with no service account key.

Discover immutable GitHub IDs with the authenticated operator CLI, then review the bootstrap plan before applying it.

```bash
GITHUB_REPOSITORY_SLUG=OWNER/REPOSITORY
TF_VAR_github_repository="$(gh api "repos/$GITHUB_REPOSITORY_SLUG" --jq .full_name)"
TF_VAR_github_repository_id="$(gh api "repos/$GITHUB_REPOSITORY_SLUG" --jq .id)"
TF_VAR_github_owner_id="$(gh api "repos/$GITHUB_REPOSITORY_SLUG" --jq .owner.id)"
export TF_VAR_github_repository TF_VAR_github_repository_id TF_VAR_github_owner_id
export TF_VAR_plan_reviewers='["group:REPLACE_WITH_APPROVED_REVIEWERS"]'

terraform -chdir=deployment/identity-bootstrap init
terraform -chdir=deployment/identity-bootstrap plan -out=identity.tfplan
terraform -chdir=deployment/identity-bootstrap apply identity.tfplan
terraform -chdir=deployment/identity-bootstrap output
```

Add the resulting deployer service account to the application root's explicit invokers with an operator-reviewed plan. Set the complete invoker list in both the operator inputs and GitHub deployment configuration. The bootstrap IAM permissions deliberately cannot be acquired by a pipeline job.

### 4. Configure GitHub after bootstrap

Protect `main` and require review for changes to workflows, deployment scripts, the Dockerfile and Terraform. Create both environments under repository **Settings → Environments** before dispatch.

- **`production-plan`** allows deployments from the `main` branch only and receives the planner identity.
- **`production`** allows deployments from the `main` branch only. Enable **Required reviewers** and designate the maintainer. For a single maintainer, leave **Prevent self-review** unchecked so that maintainer can explicitly approve a run they dispatched after reviewing the plan. Disable **Allow administrators to bypass configured protection rules**. GitHub must still pause for manual approval before giving the job access to the deployer identity. [GitHub environment protection settings](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)

Use the same shell as bootstrap, or restore `GITHUB_REPOSITORY_SLUG`, `TF_VAR_project_id` and `TF_VAR_region` first. Set the allowlist and **complete** invoker list as JSON matching the operator-approved application inputs, including the deployer service account. The following block is a GitHub write step for the operator. It first validates the local inputs and reads all five required Terraform outputs. If an output command fails or returns an empty value, no GitHub variables are written. Use only non-secret configuration values.

```bash
GIT_AI_REPOSITORIES='{"selected":{"repository":"OWNER/REPOSITORY","base":"main"}}'
GIT_AI_INVOKERS='["user:OPERATOR_EMAIL","serviceAccount:DEPLOYER_SERVICE_ACCOUNT_EMAIL"]'

(
  set -euo pipefail

  required_output() {
    local value
    if ! value="$(terraform -chdir="$1" output -raw "$2")" || [[ -z "${value//[[:space:]]/}" ]]; then
      printf 'Missing or unreadable Terraform output %s in %s. Verify bootstrap state.\n' "$2" "$1" >&2
      return 1
    fi
    printf '%s' "$value"
  }

  : "${GITHUB_REPOSITORY_SLUG:?Set the target GitHub repository}"
  : "${TF_VAR_project_id:?Set the bootstrapped project ID}"
  : "${TF_VAR_region:?Set the bootstrapped region}"
  GCP_STATE_BUCKET="$(required_output deployment/state-bootstrap bucket)"
  GCP_PLAN_BUCKET="$(required_output deployment/identity-bootstrap plan_bucket)"
  GCP_WIF_PROVIDER="$(required_output deployment/identity-bootstrap workload_identity_provider)"
  GCP_PLANNER_SA="$(required_output deployment/identity-bootstrap planner_service_account)"
  GCP_DEPLOYER_SA="$(required_output deployment/identity-bootstrap deployer_service_account)"

  jq -e 'type == "object" and length > 0' <<< "$GIT_AI_REPOSITORIES" >/dev/null
  jq -e --arg deployer "serviceAccount:$GCP_DEPLOYER_SA" \
    'type == "array" and index($deployer) != null' <<< "$GIT_AI_INVOKERS" >/dev/null

  gh variable set GCP_PROJECT_ID --repo "$GITHUB_REPOSITORY_SLUG" --body "$TF_VAR_project_id"
  gh variable set GCP_REGION --repo "$GITHUB_REPOSITORY_SLUG" --body "$TF_VAR_region"
  gh variable set GCP_STATE_BUCKET --repo "$GITHUB_REPOSITORY_SLUG" --body "$GCP_STATE_BUCKET"
  gh variable set GCP_PLAN_BUCKET --repo "$GITHUB_REPOSITORY_SLUG" --body "$GCP_PLAN_BUCKET"
  gh variable set GCP_WIF_PROVIDER --repo "$GITHUB_REPOSITORY_SLUG" --body "$GCP_WIF_PROVIDER"
  gh variable set GCP_PLANNER_SA --repo "$GITHUB_REPOSITORY_SLUG" --body "$GCP_PLANNER_SA"
  gh variable set GCP_DEPLOYER_SA --repo "$GITHUB_REPOSITORY_SLUG" --body "$GCP_DEPLOYER_SA"
  gh variable set GIT_AI_REPOSITORIES --repo "$GITHUB_REPOSITORY_SLUG" --body "$GIT_AI_REPOSITORIES"
  gh variable set GIT_AI_INVOKERS --repo "$GITHUB_REPOSITORY_SLUG" --body "$GIT_AI_INVOKERS"

  gh variable list --repo "$GITHUB_REPOSITORY_SLUG"
)
```

Confirm all nine names appear and match the intended configuration before dispatching.

### 5. Dispatch, review and verify

CI runs on branch pushes and PRs without cloud credentials. For a PR it checks out the exact PR head so its `git-ai-validation` artifact can be used with `--test-evidence`. Review the source run, its outcome, and the full commit in the JSON before supplying it to the publication CLI. The JSON carries labels and statuses only. The existing CLI still treats supplied evidence as an operator assertion. Use required checks for merge gating separately from PR prose.

Verify that the reviewed deployment workflow is on protected `main` before dispatching.

```bash
gh workflow run deploy.yml --ref main --repo "$GITHUB_REPOSITORY_SLUG"
gh run list --workflow deploy.yml --repo "$GITHUB_REPOSITORY_SLUG"
```

Production identity bootstrap and the `/health` rollout are complete. For subsequent releases in this environment, follow the existing main-branch dispatch and approval workflow. For a new environment, complete the bootstrap and GitHub setup above before dispatching. Keep the image and both probes compatible in the same Cloud Run revision.

The workflow repeats credential-free CI on the dispatched commit. The planning job builds and smoke-tests the exact image it pushes and plans against that registry digest. Its summary contains the commit, digest, private GCS URI and SHA-256 only. It can plan without a state write or lock. The apply acquires the native GCS lock and Terraform rejects a stale saved plan. The CI/CD workflow serialises production runs. Coordinate operator applies separately.

Review the private plan with keyless operator credentials and the same Terraform version used by the workflow. Copy the URI and hash from the planning job summary. Keep the plan and its rendered output on a private workstation. Review the exact commit, image digest and complete proposed changes before approving the `production` job in GitHub.

```bash
umask 077
PRIVATE_REVIEW="$(mktemp -d)"
gcloud storage cp "$PLAN_URI" "$PRIVATE_REVIEW/deploy.tfplan"
printf '%s  %s\n' "$PLAN_SHA256" "$PRIVATE_REVIEW/deploy.tfplan" | sha256sum --check
terraform -chdir=deployment/terraform show "$PRIVATE_REVIEW/deploy.tfplan"
```

The gated job downloads that run attempt's create-only object, verifies the checksum and applies the saved plan. Both cloud jobs verify gcloud and ADC token exchange without printing tokens. The apply job requests an audience-bound ID token, requires an authenticated HTTP 200 with the exact health JSON and an anonymous HTTP 401 or 403. Confirm the new revision is ready, the intended traffic is allocated to it, and the applied change matches the reviewed plan. A failed health check can occur after a successful apply. Inspect the revision and state before retrying. If a plan becomes stale, expires, or a job fails during apply, inspect state and dispatch a new full run with a fresh plan and approval. No raw plans, state or authentication files are uploaded to GitHub. GCS retains plans for at least seven days and schedules deletion after eight days. Keep live Gemini verification under separate operator approval.

After separate approval, you can verify a live review, which may incur Gemini charges. Set `FEATURE` to an existing public feature branch.

```bash
FEATURE=ai-proj/approved-feature
curl --fail-with-body -X POST -G --data-urlencode "head=$FEATURE" \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$URL/review/selected"
```

The response identifies the exact base, merge-base and head SHAs.

## Advisory GitHub PR reviews

The `Advisory PR review` workflow runs on opened, reopened and updated same-repository PRs into `main`. It checks out the trusted base commit and excludes forks before authentication. A separate federation pool and reviewer account limit trust to the repository and owner IDs, the `pull_request_target` event, and the exact workflow on `main`. The reviewer only receives Cloud Run Invoker access on the existing service. Planner and deployer trust and production approvals are unchanged. The result is an advisory job summary. Keep it outside required checks.

Configure the GitHub Actions execution policy `ai-proj-pr-review-policy` with target `.github/workflows/pr-review.yml`, enforcement **Active**, and allowed event `pull_request_target` only. Fork PR exclusion is implemented by the workflow and must be validated independently.

Before enabling reviews, merge the reviewed workflow to protected `main`. Leave `GIT_AI_PR_REVIEW_ENABLED` unset until provisioning is complete. Use the same operator credentials, inputs and state directories as the existing production bootstrap.

1. From the repository root, review and apply the identity-bootstrap plan. For a new installation expect the reviewer account, separate pool, both review providers and both federation members. For an existing Git reviewer see the Kubernetes instructions below. Stop if the plan changes existing deployment trust or permissions.

   ```bash
   terraform -chdir=deployment/identity-bootstrap plan -out=reviewer.tfplan
   terraform -chdir=deployment/identity-bootstrap show reviewer.tfplan
   terraform -chdir=deployment/identity-bootstrap apply reviewer.tfplan
   ```

2. Add `serviceAccount:<reviewer_service_account output>` to the complete `invokers` list in the existing application inputs in `deployment/terraform/operator.tfvars`. Preserve the live image digest, alias configuration, and every existing invoker. Review an operator plan that changes only the existing service's invoker binding. That binding is authoritative, so use the application root to manage it.

   ```bash
   terraform -chdir=deployment/terraform plan -var-file=operator.tfvars -out=reviewer-invoker.tfplan
   terraform -chdir=deployment/terraform show reviewer-invoker.tfplan
   terraform -chdir=deployment/terraform apply reviewer-invoker.tfplan
   ```

3. Mirror the updated invoker list in `GIT_AI_INVOKERS` so future deploys preserve it. Keep the rollout disabled until the live test is approved. Set `GIT_AI_REVIEW_ALIAS` to the existing alias for this repository and base `main`. From the same operator shell used for production setup, with `GIT_AI_INVOKERS` set to the complete approved JSON list:

   ```bash
   (
     set -euo pipefail
     PROVIDER="$(terraform -chdir=deployment/identity-bootstrap output -raw review_workload_identity_provider)"
     REVIEWER="$(terraform -chdir=deployment/identity-bootstrap output -raw reviewer_service_account)"
     REVIEW_URL="$(terraform -chdir=deployment/terraform output -raw url)"
     test -n "$PROVIDER" && test -n "$REVIEWER" && test -n "$REVIEW_URL" || exit 1
     jq -e --arg member "serviceAccount:$REVIEWER" 'type == "array" and index($member) != null' <<< "$GIT_AI_INVOKERS" >/dev/null
     gh variable set GIT_AI_INVOKERS --repo "$GITHUB_REPOSITORY_SLUG" --body "$GIT_AI_INVOKERS"
     gh variable set GCP_REVIEW_WIF_PROVIDER --repo "$GITHUB_REPOSITORY_SLUG" --body "$PROVIDER"
     gh variable set GCP_REVIEWER_SA --repo "$GITHUB_REPOSITORY_SLUG" --body "$REVIEWER"
     gh variable set GIT_AI_REVIEW_URL --repo "$GITHUB_REPOSITORY_SLUG" --body "$REVIEW_URL"
     gh variable set GIT_AI_REVIEW_ALIAS --repo "$GITHUB_REPOSITORY_SLUG" --body git-ai-agent
     gh variable list --repo "$GITHUB_REPOSITORY_SLUG"
   )
   ```

4. After approval for live Gemini validation, enable the workflow and open or reopen one reviewed same-repository PR into `main`. Keep its head and base stable during the run. Compare the three full SHAs in the Actions summary with the PR's head, main tip and GitHub comparison merge-base. Check that the recommendation appears only in the summary. Confirm a fork PR skips the job before auth. Disable the workflow through the enable variable if a rollout must pause.

   ```bash
   gh variable set GIT_AI_PR_REVIEW_ENABLED --repo "$GITHUB_REPOSITORY_SLUG" --body true
   gh run list --workflow pr-review.yml --repo "$GITHUB_REPOSITORY_SLUG"
   ```

The hosted API takes a branch name and resolves its own comparison. The workflow verifies the event against current PR and base metadata before the request, compares returned SHAs with GitHub's pinned comparison, and rechecks current state before publishing the summary. If refs move, the result is discarded. A request already in flight may still incur inference charges. There is no automatic retry. The service-level role can invoke any alias configured for this service. The workflow always calls the configured GitHub repository alias.

### Add Kubernetes review to an existing installation

Keep the Git AI Agent bootstrap inputs and state unchanged. With Kubernetes review disabled, inspect the identity-bootstrap plan above. Expect only provider `github-k8s-pr-main`, one additive `roles/iam.workloadIdentityUser` member on the reviewer account and the new provider output. Stop on any other change. Subjects are shared across the review pool. Verify only the two trusted GitHub providers can issue their respective subjects, Git `129409230:1476446214` and Kubernetes `129409230:1477146406`, with no broader grants. Both require `pull_request_target`, main ref and base, and their own exact `.github/workflows/pr-review.yml@refs/heads/main`.

After operator approval and identity apply, verify the existing service Invoker grant and hosted alias `k8s-ai-agent` → `eodgeorge/k8s-ai-agent` on `main`. Skip the application rollout. Protect the workflow and client on main and enforce the execution policy above in the Kubernetes repository. Set its Actions variables only after approval.

| Variable | Value |
| --- | --- |
| `GCP_REVIEW_WIF_PROVIDER` | Full `k8s_review_workload_identity_provider` output |
| `GCP_REVIEWER_SA` | Existing `reviewer_service_account` output |
| `GIT_AI_REVIEW_URL` | Application `url` output without a trailing slash, also the token audience |
| `GIT_AI_REVIEW_ALIAS` | `k8s-ai-agent` |
| `GIT_AI_PR_REVIEW_ENABLED` | Unset or `false` until separate paid review approval, then `true` |

Repeat the same-repository SHA and fork checks in step 4 for Kubernetes. Keep the job advisory.

### Investigating hosted failures

Use Cloud Logging with the service, revision and time window of the affected workflow. Correlate the request status and latency with the instance and the application event. For the two incidents on 17 and 19 December 2026 the original revision was `ai-proj-git-ai-agent-00010-qq7`.

```text
resource.type="cloud_run_revision"
resource.labels.service_name="ai-proj-git-ai-agent"
resource.labels.location="europe-west2"
jsonPayload.event="repository_review"
```

The service maps multiple worker failures to HTTP 502. Check the stage and failure reason first. Repository comparison uses separate GitHub diagnostics. An application HTTP 504 with `worker_execution` means the parent killed the worker group. A model HTTP 504 is identified by `upstream_status` inside an attempt. A Cloud Run deadline can end a request without a corresponding completed application event. The service's busy response (429) is separate from a model rate limit.

Previously, the agent's `model_failed` callback reduced non-cancellation exceptions to `model_error`. The session snapshot preserved the generic reason and available usage. The worker detected the missing verified report during completion verification. Neither that stage nor missing usage identifies the originating exception. A roughly 61-second workflow failure is compatible with startup, GitHub comparison and a 45-second request. Earlier provider 504 observations support investigating this possibility. They cannot establish the cause of either historical failure.

The hosted adapter records bounded facts before that callback. Both ends of the worker pipe validate them. Example synthetic application records follow.

```json
{"severity":"INFO","event":"repository_review","outcome":"completed","review_duration_ms":32100,"attempt_count":3,"provider_calls":[{"duration_ms":5200,"attempts":[{"failure_category":"rate_limit","upstream_status":429,"provider_code":"RESOURCE_EXHAUSTED","retry_eligible":true},{}],"retry_outcome":"returned"},{"duration_ms":18000,"attempts":[{}],"retry_outcome":"none"}]}
{"severity":"INFO","event":"repository_review","outcome":"failed","review_duration_ms":65500,"stage":"completion_verification","failure_reason":"model_error","failure_category":"deadline","model_call_count":1,"model_calls":[{"finish_reason":null,"token_counts":{"prompt":null,"candidate_output":null,"thinking":null,"total":null}}],"attempt_count":1,"provider_calls":[{"duration_ms":44900,"attempts":[{"failure_category":"deadline","upstream_status":504,"provider_code":"DEADLINE_EXCEEDED","timeout_category":"upstream","retry_eligible":true}],"retry_outcome":"insufficient_time"}]}
```

Each provider_calls entry covers one logical generation including any backoff. An empty attempt object means no classified exception. A returned retry still requires successful completion and outbound screening. Eligibility describes the failure type. The outcome records any budget or guidance veto. An attempt counts entry into the generation adapter, even if credentials or transport fail before reaching the provider. A killed worker may leave no attempt metadata. Missing token counts cannot establish zero cost.

### Hosted execution budget

| Boundary | Previous | Current |
| --- | --- | --- |
| GitHub comparison downloads | 4 s per request, shared 20 s | unchanged |
| Model request | 45 s SDK setting | up to 45 s SDK and cooperative wall clock, clipped to remaining time |
| Review inference | two logical turns, up to two provider attempts | two logical turns, up to three provider attempts, one inspection |
| Shared inference cutoff | worker kill only | 110 s from just before worker launch, including setup and comparison |
| Worker group | 115 s | unchanged, leaving about 5 s for verification and cleanup |
| Cloud Run | 130 s | unchanged |
| Both advisory clients | curl 140 s, subprocess 145 s, job 5 min | unchanged |

The parent passes a monotonic cutoff to the worker. Turn one leaves 30 seconds for the final turn and intervening work. A retry requires at least 15 seconds after backoff and any reservation, checked again on wake-up. These are scheduling thresholds, not latency guarantees. A blocked event loop remains subject to the parent kill. Cold start and network overhead can consume the outer margins.

ADK 2.15.1 merges the agent's single-attempt retry option into the GenAI 2.34.0 client. The locked environment uses HTTPX. The prior path had no additional application retry. The hosted clone also pins one SDK attempt per request, disables automatic function calling and HTTP redirects, and accepts only non-streaming generation. Only a failed generation before any yielded output can be repeated. GitHub comparison, agent invocation, tool execution and verification are never replayed. Local publication retains its original model configuration.

* HTTP 429 can indicate capacity or quota. Wait 2–3 seconds once for a plain rate limit. Decline structured quota or delay details.
* HTTP 500 (internal or unknown), 502 (gateway), 503 (unavailable) and 504 (upstream deadline) permit one retry with 1–2 seconds of jittered delay when the canonical status is absent or consistent. For all statuses, integer Retry-After values through four seconds set a minimum before jitter. Decline longer or ambiguous guidance. See [Google's model API error guidance](https://docs.cloud.google.com/gemini-enterprise-agent-platform/reference/models/api-errors).
* Only an HTTPX connect timeout qualifies among transport exceptions. Read/write failures, ambiguous connection or TLS failures, application timeouts, authentication, permission and validation failures stop. No retry follows a returned response that fails filtering or verification.

One additional request may incur another prompt and up to the existing 4,096 output-token limit, including when a gateway times out after upstream work. The model, LOW thinking level and evidence ceilings stay fixed. Compare retry frequency, provider status, duration and billing after rollout. Avoid recording prompts, responses, headers, raw errors or worker stderr.

### Operator acceptance after release

After human review and merge, follow step 5 above for the approved main commit. Verify the image digest, unchanged service timeout and identity, and reject unrelated plan changes. No new IAM, infrastructure or caller configuration is required. Confirm the authenticated health check and serving revision. With operator approval, run one advisory review on a small, same-repository fixture PR using the trusted workflow. Verify the base, merge-base and head against GitHub and check the advisory summary. Confirm the new revision's completed event and at most three attempts. Do not induce production failures. If a failure occurs, compare the event with provider metrics for the same window and check the stage before deciding on rollback. Keep acceptance output private.

## Rollback and teardown

Pause or cancel queued GitHub production runs before an operator rollback. For rollback, keep the previous approved digest available, set it in `operator.tfvars`, and restore both probe paths from the same known-good configuration. Review and apply the combined in-place Terraform plan. Confirm revision readiness and traffic allocation. Rolling back to the prior revision may restore application availability and will retain its known external `/healthz` limitation.

For intentional teardown, disable the deployment workflow and revoke GitHub federation before changing the application. After retention and archival requirements are met, review and apply a destruction plan for the identity root while its referenced service, registry and state bucket still exist.

```bash
gh workflow disable deploy.yml --repo "$GITHUB_REPOSITORY_SLUG"
terraform -chdir=deployment/identity-bootstrap plan -destroy -out=identity-teardown.tfplan
terraform -chdir=deployment/identity-bootstrap apply identity-teardown.tfplan
```

For intentional application teardown, first review and apply a plan disabling Cloud Run deletion protection, then review and apply a destruction plan. Shared APIs stay enabled. Preserve required images and state before destroying the application registry.

```bash
terraform -chdir=deployment/terraform plan -var-file=operator.tfvars \
  -var=deletion_protection=false -out=unlock.tfplan
terraform -chdir=deployment/terraform apply unlock.tfplan
terraform -chdir=deployment/terraform plan -destroy -var-file=operator.tfvars \
  -var=deletion_protection=false -out=teardown.tfplan
terraform -chdir=deployment/terraform apply teardown.tfplan
```

Retain the versioned state bucket and bootstrap state. The bootstrap root intentionally prevents bucket destruction. Any later removal requires separate approval and an explicit state retention decision.
