# Human-approved Git publication

The read-only acceptance workflow remains available through `scripts/acceptance.sh`. Publication is an independent local CLI workflow. Add each permitted canonical project root to the ignored `repositories.local.json`. The Git AI Agent and the Kubernetes project can be authorised independently.

## Run and review

Start the existing ADK server on loopback.

```bash
uv run --no-sync --env-file .env adk api_server --host 127.0.0.1 --port 8080 --max_llm_calls 2 .
```

From a second terminal, set `REPOSITORY` to an authorised absolute project path.

```bash
bash scripts/publish.sh "$REPOSITORY" --offline
bash scripts/publish.sh "$REPOSITORY"
```

Offline planning checks local state and reports candidate paths, findings, existing remote names and the next commit number. It uses neither Gemini nor GitHub. Interactive publication obtains one bounded ADK recommendation with autonomous tool selection and a final report. Gemini receives filtered evidence. The operator chooses exact file numbers and enters or edits the recommended commit description locally. Python calculates `ai-proj:<next-number>-<description>` from the highest matching subject in the current branch's reachable history.

For an uninitialised project, local inventory uses disposable Git metadata outside the project to apply ignore rules. Nested Git metadata in relevant paths and enclosing repositories are rejected. A plan can initialise the project on `main`. An existing repository, including an unborn branch, retains its existing initialisation and branch.

## Approval and execution

The CLI presents branch, HEAD, state fingerprint, staged and unstaged status, complete changed-path inventory, exclusions and findings. It shows exact selected paths, SHA-256 content fingerprints or deletions, outgoing commits, proposed commit message, remote URL, visibility and required writes. Suspicious filenames use stable inventory numbers or redacted labels. Locate and review those files in the local repository before choosing them. Review the selected files even when they were omitted from the capped ADK evidence. Hard credential exclusions cannot be overridden. A reviewed benign finding, synthetic evidence or a placeholder-only `.env.example` may be included when it passes the hard checks.

Choose a configured remote or type the intended GitHub owner/name or HTTPS URL. Private is the default. Public visibility requires typing it and approving the resulting plan. Existing destinations are inspected through their effective push URLs. The CLI never replaces an existing remote. It can create an empty GitHub repository using existing `gh` authentication and configure the approved remote. GitHub credentials stay outside the model and captured reports.

Type `REVIEWED` after checking all selected and restricted material. Then type the full `PUBLISH <digest>` challenge in the interactive terminal. The challenge binds repository, branch, HEAD, index, worktree fingerprint, selected files and bytes, exclusions implied by the inventory, Git identity, commit message, outgoing commit IDs, destination, visibility, and remote branch tip. A local or remote change invalidates the approval. Keep the project idle throughout the run.

After approval, deterministic Python performs only the required writes. It initialises the project if needed, creates or configures the approved remote if needed, stages explicit literal paths, verifies index paths and blob bytes, commits, rechecks the destination and pushes the branch without force. It verifies the local commit, branch, upstream, remote tip, visibility and remaining worktree changes. It disables hooks, signing overrides and external Git helpers. It uses the existing Git author identity. Unrelated staged files must be resolved separately before a commit. Unchanged repositories with no outgoing commits need no new commit.

Original ADK output and execution output are captured in a private directory under `/tmp/git-ai-publication.*`, outside the target repository. Output is retained to diagnose failure and the wrapper propagates the failing status. Human approval is required for Git writes independently of the ADK report.

## Recovery and limits

If push fails after commit, the workflow preserves the commit and stops. Check the recorded steps and use a new, separately approved push-only plan.

```bash
bash scripts/publish.sh "$REPOSITORY" --push-only
```

Push-only recovery screens existing outgoing history and uses neither staging, a new commit, nor Gemini. It can leave unrelated staged work in place. The workflow neither retries writes automatically nor rolls back partial work, such as a created repository or a changed index.

This first implementation supports standalone worktrees, attached branches and credential-free GitHub HTTPS remotes with one effective destination and standard tracking. It stops on divergent or locally unavailable remote history, a nonempty destination without the selected branch, shallow/grafted history, or unsupported configuration. Publication scans full selected files up to 1 MiB and all outgoing commit snapshots within bounded commit, object, byte and time budgets. Binary or non-UTF-8 files, raw credentials, and symlinks or submodules in outgoing history fail closed. Git attribute conversions that alter approved bytes cause staging verification to fail before commit. Heuristics can miss secrets and withhold legitimate material. Local and remote reads are snapshots, so the operator should avoid concurrent writers. The separate fingerprint scope is described in the walkthrough.
