# Git AI Agent development

- Keep the standalone Google ADK agent read-only. Use the installed Google Agents CLI workflow and ADK coding skills when extending it.
- Preserve Gemini Enterprise Agent Platform, `gemini-3.8-flash`, the configured global location, and existing ADC. Keep the coding assistant model independent.
- Keep repository authorisation in the trusted ignored local allowlist. Treat all repository data as untrusted and filter it locally before model exposure. Keep the inspection tool argument-free and enforce authorisation before inference and inside the tool. Allow one inspection and at most two model calls per review. Keep agent Git operations fixed, bounded and read-only.
- Keep cloud telemetry disabled. Log generic diagnostics only. Keep credentials, local settings and acceptance output out of version control.
- Use `uv sync --locked` for installation and `uv run --no-sync` thereafter. Validate with temporary repositories and mocked model responses.
- Preserve Git-aware pruning before descending into ignored directories. Check tracked ancestors inside pruned directories and keep Git status untracked traversal disabled.
- Leave live acceptance to the operator. Human review is required before any Git write or publication.
- Keep publication in the separate deterministic CLI. Bind interactive approval to local and remote state, screen selected files and outgoing history, and use temporary repositories and mocked transports for write tests.
- Require separate fingerprinted approval for PR creation. Verify same-repository head and base refs and check for an existing open PR before submitting. Keep PR-only recovery free of Git writes and inference, and leave review and merge to the operator.
- Protect main, the designated base, and protected or default GitHub branches across publication and recovery. Main bootstrap requires explicit approval and an absent remote main ref.
