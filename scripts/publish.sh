#!/usr/bin/env bash
# Keep publication transcripts private and outside the authorised repository.
set -uo pipefail
umask 077

if [[ $# -lt 1 || "$1" != /* || "$1" == / || "$1" == /tmp ]]; then
    printf 'Usage: bash scripts/publish.sh /absolute/authorised/project [--offline|--push-only|--pr-only] [--pr] [--review-findings] [--base=BRANCH] [--bootstrap-main] [--test-evidence=FILE]\n' >&2
    exit 2
fi
repository=$1
shift
# The Python parser validates publication modes and branch names.
for option in "$@"; do
    case "$option" in
        --offline|--push-only|--pr-only|--pr|--review-findings|--base=*|--bootstrap-main|--test-evidence=*) ;;
        *) printf 'Unsupported publication option. Use --base=BRANCH.\n' >&2; exit 2 ;;
    esac
done
uv run --no-sync python -c '
import sys
from src.git_tools import InspectionError, _authorise
try:
    _authorise(sys.argv[1])
except (InspectionError, OSError, RuntimeError, ValueError):
    raise SystemExit("Publication requires a canonical, authorised project directory.")
' "$repository" || exit "$?"
report_dir=$(mktemp -d /tmp/git-ai-publication.XXXXXXXX) || exit 2
printf 'Publication reports: %s\n' "$report_dir"
PYTHONUNBUFFERED=1 uv run --no-sync python -m src.publication "$repository" --report-dir "$report_dir" "$@" \
    2>&1 | tee "$report_dir/execution.log"
statuses=("${PIPESTATUS[@]}")
if (( statuses[0] != 0 )); then
    exit "${statuses[0]}"
fi
exit "${statuses[1]}"
