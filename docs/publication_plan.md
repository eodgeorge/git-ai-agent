# Human-approved Git publication

The read-only acceptance workflow remains available through `scripts/acceptance.sh`. Publication is an independent local CLI workflow. Add each permitted canonical project root to the ignored `repositories.local.json`. The Git AI Agent and the Kubernetes project can be authorised independently.

## Run and review

Stop any running ADK server with Ctrl+C. Restart on loopback with in-memory ADK sessions. Keep the server running until the publication CLI verifies its session.

```bash
uv run --no-sync --env-file .env adk api_server --host 127.0.0.1 --port 8080 \
  --max_llm_calls 2 --session_service_uri memory:// .
```

From a second terminal in the Git AI Agent project root, use the exact canonical path in the local allowlist. Set the expected feature branch and intended base before proceeding.

```bash
REPOSITORY=/absolute/path/to/authorised/repository
FEATURE_BRANCH=ai-proj/your-feature
BASE_BRANCH=main
UV_NO_CACHE=1 bash scripts/publish.sh "$REPOSITORY" --offline
test "$(git -C "$REPOSITORY" symbolic-ref --quiet HEAD)" = "refs/heads/$FEATURE_BRANCH" &&
  UV_NO_CACHE=1 bash scripts/publish.sh "$REPOSITORY" --pr --base="$BASE_BRANCH"
```

For Git AI Agent self-publication select the configured `origin` and enter `public` at the visibility prompt. Offline planning reports local branch, HEAD, upstream configuration, inventory, findings, remote names and next commit number. It makes no service calls or writes. It cannot verify remote ancestry, protection, service readiness or the final file selection.

Online preflight checks authorisation, metadata, local fingerprint, index and inventory, Git identity and numbering when a commit is possible, canonical HTTPS destination, existing gh authentication, visibility, protection, remote refs, outgoing history and the remote base for PR mode. A read-only Git hash check detects byte conversions on candidates in an initialised worktree. Unresolved blocks stay visible and prevent selection. An ineligible staged path stops a new-commit plan before inference. Publication asks for one bounded ADK recommendation only after these checks, then validates the operator's exact selection and proposed description. Python calculates `ai-proj:<next-number>-<description>` from the highest exact matching subject reachable from HEAD, local branches or remote-tracking branches. Tags and other ref namespaces do not contribute. Refresh the relevant remote-tracking branches before planning. The workflow checks the sequence again before staging and requires fresh fingerprinted approval if it changed. Visible refs cannot guarantee unique sequences across concurrent clones.

For an uninitialised project, local inventory uses disposable Git metadata outside the project to apply ignore rules. Nested Git metadata in relevant paths and enclosing repositories are rejected. For initial repository publication, run `bash scripts/publish.sh "$REPOSITORY" --bootstrap-main`. The explicit bootstrap mode allows an approved publication on `main` only when the destination advertises no refs. A plan can initialise a project on `main` when Git metadata is absent. Existing repositories retain their current branch.

## Recommendation completion and local evidence

The original publication attempt inspected all 26 changes and stopped before selection when its final recommendation could not be verified. The first call reported STOP. The second call's original completion reason was lost when the failure response replaced it.

| Model call | Prompt | Candidate output | Thinking | Total |
| --- | ---: | ---: | ---: | ---: |
| 1 | 250 | 10 | 55 | 315 |
| 2 | 6418 | 103 | 1941 | 8462 |

The second call used 2044 candidate and thinking tokens against a 2048-token allowance, approximately 99.8%. Output exhaustion is strongly supported. The missing finish reason leaves the cause unconfirmed. The original evidence remains in `/tmp/git-ai-publication.U7cm1I07/`.

The reviewer uses `gemini-3.8-flash` with LOW thinking, up to 4096 output tokens and the model's default temperature. It requests a grouped recommendation of roughly 300–500 words when the evidence warrants it. It uses at most two model calls, one authorised read-only inspection, one attempt per model call, a 45-second SDK timeout and the existing 125-second CLI timeout. It performs no retries or continuations.

Before invoking Agents CLI, publication creates and retrieves a fresh session on the same loopback server and validates the app, the installed CLI's fixed user and the session ID. A lost or mismatched session stops the attempt. Keep the server running through final verification. The CLI submits at most one recommendation request.

The session marks completion only after successful inspection and a visible assembled report with STOP and no errors, interruption or additional tool calls. Partial chunks remain unverified. Publication checks the session marker and the recorded report text before file selection. Failures distinguish output limits, missing or invalid termination, interruption, empty output, unexpected calls, inspection failures and execution errors.

The private publication directory keeps the existing `execution.log` and `review.log` plus `metadata.json` for attempted recommendations. The metadata records configured limits, actual call count and tool names when available, per-call original finish reasons, inspection and verification status, safe failure reason, and prompt, candidate output, thinking and total token counts. Candidate output can include tool calls. Unavailable fields and incomplete aggregates are null. The CLI verifies the final session over loopback and stores only safe usage and completion metadata.

Lifecycle regression validation uses temporary repositories, bare remotes and mocked service responses. It covers a new branch based on verified remote main, intermediate sensitive commits, remote and local drift, session readiness, separate approvals and uncertain write recovery. The self-publication replay uses the corrected baseline and copies of all pending implementation files. It verifies that main stays unchanged and the runtime database and unselected content stay outside the committed tree. The 46-test baseline and 52-test final suite, Python compilation, both shell syntax checks and `git diff --check` returned `0`. The exact-path offline check found 17 pending files and zero blocked findings. Live acceptance remains an operator step.

## Resolve a false positive locally

For a new commit, run `bash scripts/publish.sh "$REPOSITORY" --review-findings`. Add `--pr` if you also want to create a pull request. After destination preflight, the CLI lists eligible findings by file and line. One group covers all findings on a line. Each entry shows the rule, one-based UTF-8 byte column and ID prefix. Inspect the file locally and verify its SHA-256. Never paste source or credentials into a prompt.

1. At the group prompt, assign a reason to every group in each file you want to include. For example, `1=DETECTOR 2-3=FIXTURE 4=RUNTIME` classifies group 1 as detection logic, groups 2 and 3 as synthetic non-working examples and group 4 as a runtime reference. Use the group numbers displayed in this run. Omit whole files to leave them blocked. Unknown codes, overlapping ranges and incomplete files stop the review.
2. Check the selected files, groups and reasons. Enter the full `RESOLVE BATCH <digest>` challenge once. It binds every selected finding ID and reason, including overlapping detections. Press Enter to stop if uncertain.
3. After the model recommendation, use **file inventory numbers** to select all resolved files and any other eligible changes. Check the plan, type `REVIEWED`, then enter the separate `PUBLISH <digest>` challenge. PR creation still requires its own approval.

For individual decisions, type `INDIVIDUAL` at the group prompt. Enter the blocked file inventory numbers, then type `RESOLVE <reason code> <finding ID>` for each finding. Use this option when different findings on the same line need different reasons.

The private `execution.log` records finding IDs, locations, fingerprints and justifications. Decisions last for one run and never release flagged content to the model. File or state changes require a new review. Only credential assignment findings and example URL credentials on reserved `.invalid` hosts are eligible, up to 128 findings per file. Path exclusions, other credential signatures, malformed source, unsafe files, secret data manifests and generated credential output stay blocked. Existing outgoing commits are screened without exceptions, including during push-only recovery after a failed push.

## Approval and execution

For publication only, `service-account.yaml` and `service-account-patch.yaml` (also `.yml`, with a hyphen, underscore or dot between service and account) can proceed to mandatory local review. Inspect the original bytes. Local and hosted Gemini reviews still withhold the file contents. All credential signatures, assignment checks, sensitive ancestor rules and exact-byte checks remain active. There is no operator override for a failed path check.

- A single v1 ServiceAccount needs a metadata name. Optional fields are namespace, ordinary labels, the GKE Workload Identity annotation and a top-level `automountServiceAccountToken` set to literal `true` or `false`.
- A YAML JSON Patch may add or replace each of `/metadata/name`, `/metadata/namespace` and `/metadata/annotations` once. The only supported annotations map contains just `iam.gke.io/gcp-service-account` with a syntactically validated service account email. Verify the target and identity locally. Screening cannot establish ownership or inspect the Kustomize target.
- The accepted subset is bounded to 8 KiB, 128 nodes and six levels of simple ASCII YAML. Comments, escapes, multiline scalars, explicit tags, aliases, anchors, merges, duplicate keys, extra fields and multiple documents remain unsupported. Credential files and Kubernetes Secret data remain blocked.

Use 1 to 120 characters for the reviewed commit description, excluding the
automatic `ai-proj:<number>-` prefix. The CLI trims surrounding whitespace.
Start with an ASCII letter or digit. Subsequent characters may also include
spaces and `. , _ / ( ) -`. Sensitive descriptions remain prohibited.
Invalid input prompts again within the same recommendation. Cancel with Ctrl+C.
Repository changes still require a fresh plan and approval.

The CLI presents branch, HEAD, state fingerprint, staged and unstaged status, complete changed-path inventory, exclusions and findings. It shows exact selected paths, SHA-256 content fingerprints or deletions, outgoing commits, proposed commit message, remote URL, visibility and required writes. Suspicious filenames use stable inventory numbers or redacted labels. Locate and review those files in the local repository before choosing them. Review the selected files even when they were omitted from the capped ADK evidence. Hard credential exclusions cannot be overridden. A reviewed benign finding, synthetic evidence or a placeholder-only `.env.example` may be included when it passes the hard checks.

Choose a configured remote or type the intended GitHub owner/name or HTTPS URL. Private is the default. Public visibility requires typing it and approving the resulting plan. Existing destinations are inspected through their effective push URLs. The CLI never replaces an existing remote. It can create an empty GitHub repository using existing `gh` authentication and configure the approved remote. GitHub credentials stay outside the model and captured reports.

Type `REVIEWED` after checking all selected and restricted material. Then type the full `PUBLISH <digest>` challenge in the interactive terminal. The challenge binds repository, branch, HEAD, index, worktree fingerprint, selected files and bytes, exclusions implied by the inventory, Git identity, commit message, outgoing commit IDs, destination, visibility, empty state, and verified feature and base tips. A local or remote change invalidates the approval. Keep the project idle throughout the run.

For feature publication, use an existing local feature branch. The remote may already host the base and other refs. First publication establishes upstream tracking. Later runs accept an existing feature tip only when it is a locally available ancestor of the branch. Mismatched tracking, detached HEAD, and direct writes to `main`, the designated `--base`, or a protected/default GitHub branch stop the run. These rules also apply to push-only plans.

A missing feature ref does not establish an empty repository. The CLI reads a bounded ref advertisement from the approved destination. A genuinely empty remote requires full history screening. A new feature on a nonempty remote requires a verified base with locally available common ancestry. Updating a feature requires the remote feature tip to be an ancestor of local HEAD. The outgoing range excludes commits reachable from the verified base and feature tips. For every outgoing commit, the CLI checks its metadata and content introduced relative to its first parent, including intermediate commits whose sensitive paths were later removed. Missing objects, unrelated history or remote divergence stop the plan. Obtain the required refs separately and replan when ancestry is unavailable.

The rejected baseline on the earlier self-publication attempt was already reachable from remote main. Its flagged Python expression read and validated a runtime value from gh. It contained no embedded credential. The scanner rules remain in force for newly introduced content. Review independently identified sensitive material in already-published history before continuing.

After approval, deterministic Python performs the required writes. It initialises the project if needed, creates or configures the approved remote if needed, stages explicit literal paths, verifies index paths and blob bytes, commits, rechecks the destination and pushes the branch without force. It verifies the local commit, branch, upstream, remote tip, visibility and remaining worktree changes. PR mode checks the committed tree against its PR merge base before push and rechecks the approved base before PR planning. It disables repository hooks, signing overrides and external Git helpers. A temporary publication-owned pre-push check verifies the advertised URL and the old and new object IDs. Git applies its ordinary non-force update rules. It uses the existing Git author identity. Unrelated staged files must be resolved separately before a commit. Unchanged repositories with no outgoing commits need no new commit.

The server uses in-memory sessions. Legacy files under `git_agent/.adk/` are ignored once untracked. A previously tracked database still appears in the plan when changed. Preserve a private, verified copy before preparing a deletion. An approved deletion removes the path from the new commit. Historical copies remain reachable, and the outgoing-history check can block first publication of a branch whose ancestry includes the database. Resolve any historical exposure with the repository operator before publishing.

Original ADK output and execution output are captured in a private directory under `/tmp/git-ai-publication.*`, outside the target repository. Output is retained to diagnose failure and the wrapper propagates the failing status. Human approval is required for Git writes independently of the ADK report.

## Pull request approval

Use `--pr` to plan a pull request after a verified feature push. The base defaults to `main`. The CLI confirms the GitHub identity, remote head at the local commit, remote base and a nonempty GitHub comparison. The title uses a screened, convention-matching commit subject when available. The description states the commit purpose, lists screened paths from the committed comparison, and records the result of a read-only Git whitespace check. It reports that the workflow did not run application tests. Optional operator-supplied outcomes are labelled independently unverified. Recovery generates the description again from the verified commits before approval.

Review the exact repository, head and base names and commits, title and description. Type the separate `CREATE PR <digest>` challenge in the terminal. The CLI rechecks local state and remote refs, checks for an existing same-repository PR, then submits once through the authenticated GitHub CLI. It returns the verified number, URL, head, base, open status and head commit. GitHub repository rules and branch protection apply. Review and merge manually through GitHub.

### Commit-bound application test evidence

Run application tests separately on the exact commit being reviewed. Keep the result file outside the worktree or in an ignored local location. Supply only the full commit ID and short labels and statuses. The CLI rejects stale commit IDs, unsupported fields, and unsafe labels. Logs and command output do not go into the PR.

```json
{
  "commit": "FULL_REVIEWED_COMMIT_SHA",
  "results": [
    {"test": "unittest suite", "status": "passed"},
    {"test": "integration suite", "status": "not_run"}
  ]
}
```

Use `passed`, `failed` or `not_run` for each status. These outcomes are operator assertions. The Git whitespace check is executed and reported separately. The result labels and statuses form part of the fingerprinted PR body.

```bash
bash scripts/publish.sh "$REPOSITORY" --pr-only --base=main --test-evidence="$EVIDENCE"
bash scripts/publish.sh "$REPOSITORY" --push-only --pr --base=main --test-evidence="$EVIDENCE"
```

Use the first command for an already published commit and the second for an existing local commit that still needs publication. If the publication will create a new commit, publish without PR creation, validate that resulting commit separately, then use PR-only with the evidence file. Recovery returns an existing matching PR without editing it.

## Recovery and limits

When a commit succeeds and its push fails, preserve the commit and use the printed recovery command. Push-only screens the remaining outgoing history and requires a fresh publication approval. When GitHub already has the commit, the CLI verifies upstream and skips the push. If tracking cannot be verified, inspect and resolve it locally. To continue directly to PR planning after push recovery, add `--pr`.

```bash
bash scripts/publish.sh "$REPOSITORY" --push-only --base=main
```

Add `--bootstrap-main` to recover an approved initial main publication while the remote still advertises no refs. If the push succeeded but PR planning or creation failed, was interrupted, or was declined, use PR-only recovery. It checks the published head and returns an existing matching open PR if found. A new PR still requires approval. Neither recovery mode invokes Gemini. PR-only performs no Git writes. The workflow preserves successful operations and performs no automatic write retries.

```bash
bash scripts/publish.sh "$REPOSITORY" --pr-only --base=main
```

Exit status `0` indicates successful execution, a verified existing PR, or a successful no-op or offline plan. Invalid CLI usage returns `2`, approval or safety failures generally return `1`, and keyboard interruptions return `130`. The wrapper preserves nonzero subprocess statuses when supplied, including the ADK review timeout status `124`. Consult the execution transcript for completed steps before recovery.

Publication supports standalone worktrees, attached branches and credential-free GitHub HTTPS remotes with one effective destination and standard tracking. It rejects shallow or grafted history, unavailable or divergent remote feature tips, and unsupported configuration. Screening covers selected files up to 1 MiB and outgoing commit snapshots within bounded commit, object, byte and time budgets. Binary or non-UTF-8 files, raw credentials, and symlinks or submodules in outgoing history fail closed. Git attribute conversions that alter approved bytes fail staging verification. Secret screening is heuristic. Selected Python files and outgoing snapshots use the same syntax-aware check for credential bindings. Recognized runtime references can proceed to local review. Hardcoded values, ambiguous credential expressions, malformed Python, and credential signatures in source or test fixtures remain blocked. Local findings report a safe file label and a source line when available. Model-facing evidence retains its conservative content filter. Keep writers idle during approval and execution. Git applies an atomic old-tip condition to the pushed feature ref. Independent base refs can still move between checks and the push or PR request. GitHub PR creation uses branch names. The CLI checks the resulting head and reports verification failure if it differs.
