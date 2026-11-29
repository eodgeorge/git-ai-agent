#!/usr/bin/env bash
# Run one live review and compare local worktree and Git metadata fingerprints.
set -uo pipefail
umask 077

if [[ $# -ne 1 || "$1" != /* ]]; then
    printf 'Usage: bash scripts/acceptance.sh /absolute/authorised/repository\n' >&2
    exit 2
fi
repository=$1
snapshot() {
    uv run --no-sync python -m src.fingerprint "$repository"
}

printf 'Computing baseline fingerprint.\n'
before=$(snapshot) || exit 2
session_id=$(uv run --no-sync python -m src.acceptance_session create) || exit 3
log_file=$(mktemp ./acceptance.XXXXXXXX.log) || exit 2
uv run --no-sync agents-cli run --url http://127.0.0.1:8080 \
    --mode adk --app-name git_agent --session-id "$session_id" -- "$repository" 2>&1 | tee "$log_file"
statuses=("${PIPESTATUS[@]}")
printf 'Captured output in %s\n' "$log_file"

printf 'Computing post-inspection fingerprint.\n'
verification=0
if after=$(snapshot) && [[ "$before" == "$after" ]]; then
    printf 'Relevant worktree and Git metadata fingerprints match.\n'
else
    printf 'Repository fingerprint changed or could not be verified.\n' >&2
    verification=2
fi
if (( statuses[0] != 0 )); then
    exit "${statuses[0]}"
fi
if (( statuses[1] != 0 )); then
    exit "${statuses[1]}"
fi
if ! uv run --no-sync python -m src.acceptance_session verify "$session_id" "$log_file"; then
    printf 'Inspection did not produce a completed report. See the captured output.\n' >&2
    exit 3
fi
exit "$verification"
