# Git AI Agent

A local, read-only Git reviewer using Google ADK, Google Agents CLI and Gemini Enterprise Agent Platform. It inspects staged, unstaged and untracked changes, then proposes staging decisions and a commit message with supporting evidence. Human review is required before any Git write or publication.

## Setup and run

Run from this project root in Ubuntu WSL2 with Python 3.12, system Git, uv, Agents CLI 1.16.0 and the existing Google Cloud ADC.

```bash
uv sync --locked
cp -n .env.example .env
```

Keep a trusted `repositories.local.json` at the project root with a JSON array of canonical absolute paths, for example `["/home/me/projects/example"]`. The local file is ignored and is configured in this workspace for the authorised Kubernetes repository. Authorise each new repository by editing this file locally. Pass exactly one allowlisted path as the agent message.

The committed `.env.example` is a template for the ignored local `.env`. An existing `.env` is preserved. Verify the local file uses the verified Enterprise project and global location and retains the telemetry settings from the template. Keep the existing ADC and leave API key and custom Gemini endpoint overrides unset. The app uses `gemini-3.8-flash` with LOW thinking, a 4096-token output allowance and the model’s default temperature.

```bash
uv run --no-sync --env-file .env adk api_server --host 127.0.0.1 --port 8080 --max_llm_calls 2 --session_service_uri memory:// .
```

Stop it with **Ctrl+C** in the server terminal. Cloud telemetry is disabled by the environment settings. Keep the unauthenticated server on loopback and use a trusted local account.

## Validation

```bash
.venv/bin/python -m unittest discover -s tests -v
```

The tests use temporary Git repositories and a mocked model. Run the following **manually** in a second terminal after starting the server. It performs one live Gemini review, captures the original combined CLI output through `tee` in a private, ignored `acceptance.*.log`, and preserves a failing agent command's exit status. It compares bounded before-and-after fingerprints of tracked and non-ignored untracked paths, the index, HEAD, refs and selected metadata. Ignored untracked files, Git objects and reflogs are outside the comparison. Keep the target idle while those snapshots run. The script also fails if the agent produces no completed inspection report, even when the client exits successfully.

```bash
bash scripts/acceptance.sh /mnt/c/Users/HP/Desktop/motivalogic/github/ai-agent-workspc/k8s-ai-agent
```

Confirm the fingerprints match and the review cites actual changes, distinguishes staged from unstaged work, gives staging and exclusion reasons, surfaces findings and uncertainty, and proposes a message for the identified changes when evidence permits.

## Inspection boundaries

Python checks the allowlist before inference. Gemini can select the argument-free inspection tool, which rechecks authorisation and filters evidence locally. A second model call writes the report from the tool result. Credential-like paths are withheld and suspected secrets suppress affected excerpts. Synthetic lab evidence and reports are evaluated by content. Credential detection is heuristic. Review the source and the captured report before publication.

The inspector supports standalone working trees with standard Git configuration. Repositories with linked or nested Git metadata, shared object stores, executable Git configuration or unsupported Git settings fail closed. The allowlist accepts the exact VS Code metadata key `branch.<name>.vscode-merge-base` for valid branch names, including names with slashes. Git operations do not use its value. Publication reports a safe label for rejected keys without showing their values. Discovery uses Git ignore rules to prune ignored directories before reading their contents. Tracked paths remain in scope even when ignored. Git status uses the index for tracked changes and the inspector supplies the untracked inventory. User and system Git configuration is isolated. Unchanged tracked paths are checked by name and ignore rules within limits.

Local checks cap metadata and worktree entry counts, Git subprocess runtime and output, diff and file sizes, and evidence count and size. A review uses at most two bounded model requests, for tool selection and reporting. Ignored untracked files, submodule contents, binary excerpts and excess changes are outside the review. The inspection reads a live filesystem and assumes trusted local control over repository metadata and no concurrent replacement of paths or config.

## Human-approved publication

Choose a canonical project path from `repositories.local.json`. Interactive publication with pending edits uses the local server for one read-only ADK recommendation. Review the exact files, content fingerprints, commit message, outgoing history, destination and visibility before approving publication. The default visibility is private. A feature push establishes or verifies upstream tracking.

```bash
bash scripts/publish.sh "$REPOSITORY" --offline
bash scripts/publish.sh "$REPOSITORY" --pr --base=main
```

Omit `--pr` for branch publication alone. PR creation prompts for separate approval after the push. Use `--push-only` for an existing local commit and `--pr-only` for an already-published feature branch. Both recovery modes run without Gemini. Main bootstrap requires `--bootstrap-main` and an absent remote main branch. The CLI uses the existing Git identity and authenticated `gh` and captures private reports outside the target repository. [Publication workflow and limits](docs/publication_plan.md)

## Cloud Run

The hosted service reviews explicitly allowlisted public GitHub branches by immutable commit SHA in isolated temporary workspaces. The workstation retains its separate human-approved publication CLI. [Cloud Run build, deployment, verification, rollback and teardown](deployment/README.md)
