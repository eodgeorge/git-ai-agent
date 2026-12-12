"""Run one advisory review of a verified, same-repository GitHub PR."""

from html import escape
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import quote, urlencode

_SHA = re.compile(r"[0-9a-f]{40}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_ACTIONS = {"opened", "reopened", "synchronize"}


class ReviewError(Exception):
    """A safe diagnostic for the Actions log."""


def comparison(pr: dict, repo_id: int) -> tuple[str, str, str]:
    """Return the eligible head ref and exact base and head commit IDs."""
    head, base = pr["head"], pr["base"]
    branch = head["ref"]
    if (pr["state"] != "open" or base["ref"] != "main" or branch == "main"
            or head["repo"]["id"] != repo_id or base["repo"]["id"] != repo_id
            or head["repo"]["fork"] is not False or not _BRANCH.fullmatch(branch)
            or not _SHA.fullmatch(base["sha"]) or not _SHA.fullmatch(head["sha"])):
        raise ReviewError("Only open same-repository PRs into main are eligible.")
    return branch, base["sha"], head["sha"]


def get_json(url: str, credential: str, *, hosted: bool = False) -> dict:
    """Request bounded JSON without redirects, credential logging, or retries."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", credential):
        raise ReviewError("Missing or malformed authentication credential.")
    label = "Hosted review" if hosted else "GitHub verification"
    timeout = 140 if hosted else 15
    try:
        result = subprocess.run(
            ["curl", "--disable", "--config", "-", "--silent", "--max-time", str(timeout),
             "--max-filesize", str(64 * 1024 if hosted else 1024 * 1024), "--write-out", "\n%{http_code}",
             "--request", "POST" if hosted else "GET", url],
            input=f'header = "Authorization: Bearer {credential}"\n'.encode(),
            capture_output=True, timeout=timeout + 5, check=False,
        )
    except subprocess.TimeoutExpired:
        raise ReviewError(f"{label} timed out.") from None
    if result.returncode == 28:
        raise ReviewError(f"{label} timed out.")
    if result.returncode:
        raise ReviewError(f"{label} failed to return a bounded response.")
    raw, _, status = result.stdout.rpartition(b"\n")
    if status in {b"401", b"403"}:
        raise ReviewError(f"{label} authentication or authorisation failed.")
    if status != b"200":
        code = status.decode() if status in {b"400", b"404", b"429", b"500", b"502", b"503", b"504"} else "unexpected"
        raise ReviewError(f"{label} did not complete successfully (HTTP {code}).")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ReviewError(f"{label} returned invalid JSON.") from None
    if not isinstance(data, dict):
        raise ReviewError(f"{label} returned an invalid response object.")
    return data


def recommendation(data: dict, branch: str, base: str, merge: str, head: str) -> str:
    """Require a complete recommendation for the intended immutable comparison."""
    if tuple(data.get(key) for key in ("base", "head", "base_sha", "merge_base_sha", "head_sha")) != (
        "main", branch, base, merge, head,
    ):
        raise ReviewError("Hosted review returned a stale or mismatched comparison.")
    report = data.get("recommendation")
    if not isinstance(report, str) or not report.strip() or len(report.encode()) > 32 * 1024:
        raise ReviewError("Hosted review returned an incomplete recommendation.")
    if any(not char.isprintable() and char not in "\n\r\t" for char in report):
        raise ReviewError("Hosted review returned invalid recommendation text.")
    return report


def run(event: dict, repository: str, service: str, alias: str, github_credential: str,
        reviewer_credential: str) -> str:
    """Check the PR immediately before and after a single hosted request."""
    if (event["action"] not in _ACTIONS or event["repository"]["full_name"] != repository
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            or type(event["number"]) is not int or event["number"] < 1):
        raise ReviewError("Invalid or unsupported GitHub PR event.")
    if (not re.fullmatch(r"https://(?:[a-z0-9-]+\.)+run\.app", service)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", alias)):
        raise ReviewError("Invalid hosted reviewer URL or alias configuration.")
    project = f"https://api.github.com/repos/{repository}"
    pull_url = f"{project}/pulls/{event['number']}"
    repo_id = event["repository"]["id"]
    intended = comparison(event["pull_request"], repo_id)
    branch, base, head = intended

    def confirm_current() -> None:
        current = comparison(get_json(pull_url, github_credential), repo_id)
        tip = get_json(f"{project}/branches/main", github_credential)["commit"]["sha"]
        if current != intended or tip != base:
            raise ReviewError("PR changed since the triggering event. Review result discarded.")

    compared = get_json(f"{project}/compare/{base}...{head}?per_page=1", github_credential)
    merge = compared["merge_base_commit"]["sha"]
    if compared["base_commit"]["sha"] != base or not _SHA.fullmatch(merge):
        raise ReviewError("GitHub returned invalid comparison evidence.")
    confirm_current()
    url = f"{service}/review/{quote(alias, safe='')}?{urlencode({'head': branch})}"
    result = get_json(url, reviewer_credential, hosted=True)
    report = recommendation(result, branch, base, merge, head)
    confirm_current()
    return (f"## Advisory Git AI Agent review\n\n"
            f"| Comparison | Reference | Commit |\n| --- | --- | --- |\n"
            f"| Base | `main` | `{base}` |\n"
            f"| Merge-base | — | `{merge}` |\n"
            f"| Head | `{branch}` | `{head}` |\n\n"
            f"### Findings\n\n<pre>{escape(report)}</pre>\n")


def main() -> int:
    """Write only safe diagnostics or a verified advisory summary."""
    try:
        if os.environ["GITHUB_EVENT_NAME"] != "pull_request_target":
            raise ReviewError("Trusted pull_request_target context is required.")
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
        report = run(event, os.environ["GITHUB_REPOSITORY"], os.environ["REVIEW_URL"],
                     os.environ["REVIEW_ALIAS"], os.environ["GITHUB_API_CREDENTIAL"], os.environ["REVIEW_TOKEN"])
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
            summary.write(report)
    except ReviewError as error:
        print(error)
        return 1
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        print("Review could not complete because configuration or comparison data was invalid.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
