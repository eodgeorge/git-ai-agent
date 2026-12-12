r# Implementation walkthrough

## Files and execution

| File | Responsibility |
| --- | --- |
| `src/git_tools.py` | Authorisation, Git and filesystem inspection, inspection limits and structured evidence. |
| `src/security.py` | Credential and artifact path checks, safe labels and excerpt filtering. |
| `git_agent/__init__.py`, `git_agent/agent.py` | ADK application loader, pre-model authorisation, ADK inspection tool and Gemini report instructions. |
| `pyproject.toml`, `uv.lock`, `requirements.txt` | ADK dependency declaration and lock, with the existing requirements file directing users to uv. |
| `tests/test_git_tools.py`, `tests/test_agent.py` | Temporary Git fixtures, security and acceptance-script checks, and a mocked ADK report run. |
| `scripts/acceptance.sh`, `src/acceptance_session.py` | Single manual acceptance run, original output capture, fresh ADK session verification and repository fingerprint comparison. |
| `.env.example`, `.env`, `repositories.local.json`, `.gitignore` | Committed template, ignored runtime environment, ignored trusted allowlist and ignore rules. |
| `README.md`, `AGENTS.md`, `docs/implementation_plan.md`, `docs/walkthrough.md` | Operator instructions, persistent development guidance, approved plan and implementation record. |

## Architectural adjustment

The first implementation called `git_status` from the `before_model_callback` to make authorisation, collection and filtering deterministic and to produce a report in one model call. The existing inspector provided a natural reusable Python boundary. Its API did not require inspection to run in a callback. The [original approved plan](implementation_plan.md) records the original scope.

A request contains one absolute repository path. The pre-model callback checks it against local configuration and supplies Gemini a fixed review prompt and one argument-free function declaration. Gemini selects `inspect_repository` using ADK function calling. The tool obtains its target from the invocation's authorised request and calls the existing inspector, which rechecks the allowlist and Git root. It runs on a dedicated asynchronous worker that is joined after inspection.

ADK supplies the actual filtered function result and matching function call to Gemini for its second request. The report step has no tool declarations. The callback rejects premature reports, malformed or duplicate calls, and follow-up calls after inspection. An invalid request or failed inspection receives a local diagnostic. A successful review uses two model calls and one inspection.

## Security and limits

Python matches the request to a trusted local allowlist, verifies the canonical Git root, and rejects unsafe paths and redirected or unsupported metadata. It uses fixed Git argument lists, literal pathspecs, an isolated subprocess environment, disabled optional locking, disabled external diff and text conversion, blocked Git protocols, timeouts and output caps. File reads use no-follow descriptor operations. The agent instructions reinforce untrusted-data handling and human review. The read-only boundary and filtering are enforced by Python.

Git honours repository ignore rules. Tracked paths receive bounded filename and ignore-rule checks. Synthetic publication evidence is evaluated within the same bounds. The inspector may skip binary, oversized or unsafe material. Credential detection is heuristic, and the live-filesystem inspection assumes stable local metadata and paths. Linked and nested repositories, shared object stores and unsupported Git settings can stop inspection.

Runtime uses the ignored `.env`, seeded from `.env.example` if absent. The server command leaves ADK's optional cloud exporters off, and the local environment disables the OpenTelemetry SDK and selects `none` for traces, metrics and logs. Local diagnostic logging remains available. The application model and ADC settings are unchanged.

## Local validation

The ADK tests exercise mocked Gemini function selection and reporting around the real asynchronous inspector on a temporary repository. They verify the two-call limit, local denial before inference, allowlist revocation before tool execution, rejection of premature reports and duplicate or parameterised calls, and delivery of filtered tool results without raw path history. The earlier status 124 was a timeout while the async test executor was shutting down. The current tool uses a dedicated worker and the tests exercise its normal shutdown path.

## First acceptance failure and correction

The initial live run confirmed ADK execution, Gemini inference and tool selection. Inspection then returned `Worktree safety check exceeded its limit`. The preflight recursively enumerated ignored dependency trees and used the same diagnostic for its entry and time limits. The acceptance script separately archived the whole repository twice. The reported first fingerprint took about eight minutes.

Discovery now reads the index and checks tracked ancestors individually, even inside ignored directories. It applies Git's own ignore rules to batches of file and directory names before descending. Directory reads use no-follow descriptors. Nested Git metadata is rejected in traversed directories and along tracked paths. Git status runs with untracked discovery disabled, so it cannot enter a subtree the preflight pruned. The inspector appends the bounded untracked inventory itself. Entry and deadline failures have distinct diagnostics. The evidence cap reserves an early slot for one item from each publication directory when present. A withheld publication filename can still be assessed locally and the original filename and excerpt are kept out of model evidence.

The acceptance script fingerprints tracked paths, including tracked-but-ignored paths, and non-ignored untracked paths. It hashes regular contents and mode and records missing paths and symlink text without following links. Git coverage includes the index and shared indexes, HEAD, loose and packed refs, config, ignore and attribute settings under `.git/info`, and selected operation state. Ignored untracked material, empty directories, object storage, reflogs, hooks, write-lock artifacts, other unselected Git metadata, file timestamps, permissions beyond recorded file modes, and symlink targets are outside the comparison. A match is a comparison of two bounded snapshots. Changes reversed between snapshots can go undetected. Keep the target idle.

The fingerprint has an independent 20-second deadline, a 100,000-path limit and a 256 MiB hashing cap. The script reports each snapshot stage and captures the original client output through `tee`. It preserves a failing client exit status. A changed or unavailable post-run fingerprint yields status 2 when report completion is confirmed.

## Validation after the correction

The complete local suite passed all 14 tests in 12.828 seconds with exit status `0`. Regression coverage includes ignored dependency trees and nested metadata in their tracked paths, symlinks, tracked-but-ignored changes, reserved publication slots, separate entry and deadline failures, index and ref fingerprint sensitivity, and acceptance failure when the CLI exits zero without a completed inspection.

The Python inspector ran directly against the authorised Kubernetes repository in **0.932 seconds** without Gemini. It found 29 changes and reviewed 24 within the cap, including one item each from `evidence/` and `reports/`. Both excerpts were withheld for possible secret indicators, and the report filename was also withheld. Five changes were omitted by the evidence limits.

The before-and-after fingerprints matched across 29 relevant worktree paths and 12 Git metadata paths. The baseline took **1.256 seconds** and the post-inspection fingerprint took **0.844 seconds**. The next live acceptance run verified autonomous function calling, inspection and report delivery. The operator confirmed matching fingerprints, but the script returned status 3.

## Second acceptance result and correction

The preserved `acceptance.OUbgo1Km.log` contains a successful `inspect_repository` response and a final report. The tool payload began with the previous change ordering, included the evidence item at position nine and omitted the report item. The newer inspector reserves publication slots at the start, so the recorded run used the earlier server code without the completion-marker callback. Restart the server before the next manual run.

The installed CLI reads the ADK `/run_sse` transport. It does not request partial model streaming on this path. The renderer writes each non-partial text part and can place the first report line immediately after the printed tool result, as in this log. A local replay with the installed renderer confirmed that a marker actually present as a separate text part survives rendering. ADK invokes the after-model callback for model responses, including partial chunks in streaming mode. Completion now requires a non-partial, non-errored report with Gemini's `STOP` finish reason and visible text after successful inspection. The callback records a structured completion flag on the final event.

The wrapper creates a fresh loopback ADK session, passes its ID to the CLI and queries that session after the run. Verification requires one successful inspection event and the completion flag on a final report in the same invocation. It also checks that the final report text reached the captured CLI output. It preserves the CLI's failure status, returns 3 for unverified inspection or report delivery and returns 2 for a changed or unavailable fingerprint when the review otherwise completed. A successful read-only review leaves all Git write or publication decisions to a human.

The recorded output was replayed against a mocked ADK session with the structured completion flag. Replay passed with the original report and rejected missing report text, failed tool execution and absent completion metadata. This replay did not change either original acceptance report. The local secret filter remains heuristic. It can miss secrets or withhold benign synthetic data, and a completion flag is not clearance for publication.

The complete local suite passed all 15 tests in 11.267 seconds with exit status `0`. The tests covered the mocked two-call ADK flow, failed inspection, partial and truncated reports, matching and mismatched fingerprints, and preservation of the CLI's failure status. Shell syntax and whitespace checks also passed. The updated live run remains manual.

## Manual execution

Stop any existing foreground server with **Ctrl+C** so the next run loads the updated application. From the project root, use the existing locked environment and local `.env`.

```bash
uv run --no-sync --env-file .env adk api_server --host 127.0.0.1 --port 8080 --max_llm_calls 2 --session_service_uri memory:// .
```

Keep the foreground server running and run this once in a second terminal for live acceptance. After acceptance completes, stop the server with **Ctrl+C**.

```bash
bash scripts/acceptance.sh /mnt/c/Users/HP/Desktop/motivalogic/github/ai-agent-workspc/k8s-ai-agent
```

The script uses `agents-cli run --url` and `tee` to save the original combined CLI output in an ignored `acceptance.*.log`. Keep the target idle while fingerprinting. Review the output for evidence-backed staging recommendations, limitations and a commit message when the evidence permits.

## Human-approved publication

`src/publication_repo.py` adds bounded local planning, initialisation-state detection, file screening and commit numbering. `src/publication_remote.py` validates GitHub destinations and supplies the restricted HTTPS transport using existing `gh` authentication. `src/publication.py` binds and executes the approved plan. `scripts/publish.sh` captures original output and preserves the exit status. The ADK tool remains read-only and can provide a pre-initialisation review. The read-only acceptance script and the original approved plan were preserved.

The publication sequence, commands, approval boundaries, limits and push-only recovery are in the [publication plan](publication_plan.md). Both projects have explicit entries in the ignored local allowlist. No GitHub writes or live Gemini calls took place during development.

The complete suite passed all 25 tests in 14.059 seconds with exit status `0`. It includes the original read-only acceptance checks and publication tests with temporary worktrees, bare remotes, mocked Gemini and GitHub CLI responses. Shell syntax and whitespace checks passed.

Offline planning against the authorised Kubernetes repository completed in 2.743 seconds with status `0`. The repository was already initialised on `main` without commits or remotes. The plan inventoried all 29 changed paths, with 16 eligible and 13 flagged for manual review. The next number was 1. The before-and-after fingerprints matched. Real publication remains manual.

## Feature branch and PR acceptance

Run these commands from the Git AI Agent project root during operator acceptance. Confirm the existing checkout is on the expected branch before proceeding. Use the configured `origin` and enter the repository's actual visibility at the prompt. Start the loopback ADK server shown above for the publication run with pending changes.

Follow the [reusable publication commands](publication_plan.md#run-and-review) with your authorised repository path, expected feature branch, and intended base branch.

Review the file selection and outgoing commits locally, including the dynamically numbered commit message. Approve the publication challenge, then inspect the exact PR payload and separately approve it. Check the verified upstream and open PR metadata in `/tmp/git-ai-publication.*/execution.log`. ADK review output, when used, is in `review.log` in the same private directory. Review and merge manually in GitHub. If a step fails, use the applicable recovery command in the [publication plan](publication_plan.md).

Local feature validation started from a clean `ai-proj/branch-pr-management` checkout. The baseline passed 25 tests. After implementation, `.venv/bin/python -m unittest discover -s tests -v` passed 33 tests with status `0`. `bash -n scripts/publish.sh`, `bash -n scripts/acceptance.sh` and `git diff --check` also returned `0`. Feature publication and PR recovery used disposable Git repositories and mocked GitHub API responses. Live Kubernetes acceptance remains an operator step.

## Hosted review evaluation — 2026-12-11

**Outcome.** Infrastructure passed. Review accuracy was a **false negative**.

**Expected.** Identify `tests/fixtures/workload-resources.yaml` and `resources.limits.memory`, explain that `400m` represents 0.4 bytes, and recommend the intended `400Mi`.

**Actual.** The Gemini recommendation identified the correct file and quoted the memory field and value from the committed manifest. It focused on the omitted memory request and missed the unit error. It made no unsupported claims about observed cluster behavior.

**Verification.** The authenticated request returned HTTP 200 in 36.68 seconds. Base and merge-base both matched `a5a80326d792d78ca345f87877db2c799e48120e`. The returned head matched `4d38c2b978a86f6feabe454e741b7dddb88ac913`. Cloud Logging correlated the request with the `repository_review` outcome `completed` on the same instance and revision, `ai-proj-git-ai-agent-00003-5lx`.

Private evidence is retained at `~/ai-agent-audit/hosted-review-20261211-initial/` outside the repository.

## Hosted review retest — 2026-12-12

**Outcome.** Infrastructure passed. Review accuracy was **partially successful**. This retest completed the planned evaluation cycle.

**Deployment.** The automated rollout deployed Cloud Run revision `ai-proj-git-ai-agent-00004-h9v`. The revision was ready, received 100% of traffic, and matched immutable image digest `sha256:79f0956637afab1b170c5b025b77c2c7c962c0e25f5e9d23b7b8d0375698e057`. The deployment workflow verified authenticated `/health` and rejection of anonymous access.

**Verification.** The single authenticated review returned HTTP 200 in 32.74 seconds client-side and 32.55 seconds in Cloud Run logs. The returned base `c7247d839c7046f455fef1f99609b7af3e570de0`, merge-base `a5a80326d792d78ca345f87877db2c799e48120e`, and head `4d38c2b978a86f6feabe454e741b7dddb88ac913` matched the expected comparison. The unchanged fixture was the sole changed path. Cloud Logging correlated the request with `repository_review: completed` on the same revision and instance.

**Review accuracy.** The initial run missed the memory-unit defect and focused on the omitted memory request. The retest identified `tests/fixtures/workload-resources.yaml` and `spec.containers[0].resources.limits.memory`, explained that `400m` represents 0.4 bytes, and recommended `400Mi`. It overstated the certainty of an immediate OOM kill or admission rejection. No cluster behavior was observed.

Private evidence remains outside the repository at `~/ai-agent-audit/hosted-review-20261211-initial/` and `~/ai-agent-audit/hosted-review-20261212-retest/`.

## Automated PR review — PR #8

PR #8 completed automatically through `pull_request_target`. GitHub Actions authenticated with the dedicated reviewer service account through Workload Identity Federation, then invoked the existing Cloud Run review service. The workflow verified the base, merge-base and head commit IDs against GitHub before publishing the result. The review detected the Kubernetes memory quantity defect: `400m` means 0.4 bytes, and recommended `400Mi`. Findings were delivered in the GitHub Actions summary. The recommendation still had technical accuracy limitations because it overstated potential OOM or admission outcomes without observing runtime behavior. The summary presentation could be easier to scan. Fork exclusion is implemented in the workflow but has not yet been validated live.
