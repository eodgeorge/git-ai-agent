"""Plan, approve and verify same-repository GitHub pull requests."""

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from .publication_description import SUBJECT as _COMMIT_SUBJECT
from .git_tools import InspectionError
from .publication_remote import Destination, GitHub, existing_slug, github_slug, remote_config
from .publication_repo import PublicationError, RepositoryState, git_read, oid, repository_state, validate_branch
from .security import has_secret, path_finding


@dataclass(frozen=True)
class PullRequest:
    """Verified metadata for an open pull request."""

    number: int
    url: str
    head: str
    base: str
    commit: str
    status: str


@dataclass(frozen=True)
class PullRequestPlan:
    """Approval inputs for one exact PR against verified refs."""

    repository: str
    local_digest: str
    destination: Destination
    head: str
    base: str
    commit: str
    base_commit: str
    title: str
    body: str

    @property
    def challenge(self) -> str:
        """Bind the approval to the exact local and GitHub state and PR payload."""
        return "CREATE PR " + sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


def _endpoint(destination: Destination) -> str:
    return f"repos/{github_slug(destination.slug)}"


def _result(data: object, destination: Destination, head: str, base: str) -> PullRequest:
    """Verify canonical URL, same-repository endpoints, branch names and status."""
    slug = destination.slug.lower()
    if not isinstance(data, dict):
        raise PublicationError("Unexpected GitHub pull request response.")
    number = data.get("number")
    url = data.get("html_url")
    if (type(number) is not int or number <= 0 or not isinstance(url, str)
            or url.lower() != f"https://github.com/{slug}/pull/{number}"
            or data.get("state") != "open"):
        raise PublicationError("Unexpected GitHub pull request metadata.")
    for key, ref in (("head", head), ("base", base)):
        side = data.get(key)
        repo = side.get("repo") if isinstance(side, dict) else None
        full_name = repo.get("full_name") if isinstance(repo, dict) else None
        if not isinstance(full_name, str) or full_name.lower() != slug or side.get("ref") != ref:
            raise PublicationError("Unexpected GitHub pull request repository or refs.")
    return PullRequest(number, url, head, base, oid(str(data["head"].get("sha"))), "open")


def _open_pr(client: GitHub, destination: Destination, head: str, base: str) -> PullRequest | None:
    """Query GitHub for an open PR on this exact same-repository branch pair."""
    data = client.api("GET", f"{_endpoint(destination)}/pulls",
                      "-f", "state=open", "-f", f"head={destination.slug.split('/')[0]}:{head}",
                      "-f", f"base={base}", "-F", "per_page=2")
    if not isinstance(data, list) or len(data) > 1:
        raise PublicationError("GitHub did not return a unique matching open pull request.")
    return _result(data[0], destination, head, base) if data else None


def _remote_state(client: GitHub, state: RepositoryState, destination: Destination, base: str) -> str:
    """Verify local destination plus current GitHub repository and exact branch tips."""
    if (not state.head or state.branch in {"main", base} or destination.create or destination.configure
            or destination.tip != state.head):
        raise PublicationError("PR creation requires a published feature branch and a different base.")
    settings = remote_config(state.repository, state.initialised).get(destination.name, {})
    if (existing_slug(destination.name, settings).lower() != destination.slug.lower()
            or client.visibility(destination.slug) != destination.visibility):
        raise PublicationError("PR repository identity or visibility changed.")
    head, base_commit = client.tips(destination, state.branch, base)
    if head != state.head or not base_commit:
        raise PublicationError("PR head differs from the local commit or the remote base is missing.")
    return base_commit


@dataclass(frozen=True)
class TestEvidence:
    """Operator assertions associated with one exact published commit."""

    commit: str
    results: tuple[tuple[str, str], ...]


def read_test_evidence(path: Path, head: str | None) -> TestEvidence:
    """Read bounded evidence metadata without importing logs or trusting test outcomes."""
    try:
        with path.open("rb") as source:
            raw = source.read(16_385)
        if len(raw) > 16_384:
            raise ValueError("Evidence exceeds its byte limit.")
        data = json.loads(raw)
    except (OSError, ValueError, RecursionError) as error:
        raise PublicationError("Test evidence must be a readable JSON file within 16 KiB.") from error
    if not isinstance(data, dict) or set(data) != {"commit", "results"}:
        raise PublicationError("Test evidence must contain exactly commit and results.")
    if head is None or data["commit"] != head:
        raise PublicationError("Test evidence is stale or does not match the exact feature commit.")
    entries = data["results"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 20:
        raise PublicationError("Provide between one and twenty test results.")
    results = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"test", "status"}:
            raise PublicationError("Each evidence entry requires only test and status.")
        name, status = entry["test"], entry["status"]
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._()/+-]{0,95}", name)
                or has_secret(name) or name in results or status not in ("passed", "failed", "not_run")):
            raise PublicationError("Evidence contains an invalid test label or status.")
        results[name] = status
    return TestEvidence(head, tuple(results.items()))


def _description(repo: Path, head: str, base: str, purpose: str, test_evidence: TestEvidence | None) -> str:
    """Summarise the committed comparison and independently run a read-only Git check."""
    try:
        common = oid(git_read(repo, ("merge-base", base, head), 128).decode().strip())
        changes = git_read(repo, ("diff", "--name-status", "-z", "--no-renames",
                                  "--no-ext-diff", "--no-textconv", common, head, "--"))
    except InspectionError as error:
        raise PublicationError("PR comparison objects are unavailable locally. Verify the approved base and replan.") from error
    fields = changes.rstrip(b"\0").split(b"\0") if changes else []
    if not fields or len(fields) % 2:
        raise PublicationError("The local committed PR comparison could not be verified.")
    labels = {b"A": "Add", b"D": "Remove", b"M": "Update", b"T": "Change type of"}
    entries = []
    omitted = 0
    for status, raw_path in zip(fields[::2], fields[1::2]):
        path = os.fsdecode(raw_path)
        if (status not in labels or not re.fullmatch(r"[A-Za-z0-9_./-]{1,160}", path)
                or has_secret(path, file_path=True) or path_finding(path) or len(entries) >= 12):
            omitted += 1
            continue
        entries.append(f"- {labels[status]} `{path}`")
    if omitted:
        entries.append(f"- {omitted} additional paths omitted from this summary.")
    try:
        git_read(repo, ("diff", "--check", "--no-ext-diff", "--no-textconv", common, head, "--"))
    except InspectionError:
        whitespace = "Git whitespace check did not pass or could not be completed."
    else:
        whitespace = "Git whitespace check passed on the committed comparison."
    validation = "- Application tests were not run by this workflow."
    if test_evidence is None:
        validation += " No external test evidence was supplied."
    else:
        statuses = {"passed": "passed", "failed": "failed", "not_run": "not run"}
        validation += "\n\nOperator-supplied application test outcomes, independently unverified:"
        validation += "".join(f"\n- {name}: {statuses[result]}" for name, result in test_evidence.results)
    return (f"## Purpose\n{purpose}\n\n## Changes\n" + "\n".join(entries)
            + f"\n\n## Validation\n- {whitespace}\n"
            f"{validation}\n"
            f"- Verified head `{head}` against base `{base}`.")


def make_pr_plan(
    client: GitHub, state: RepositoryState, destination: Destination, base: str,
    *, test_evidence: TestEvidence | None = None,
) -> PullRequestPlan | PullRequest:
    """Verify a published comparison and produce a deterministic PR payload."""
    validate_branch(base)
    if test_evidence is not None and test_evidence.commit != state.head:
        raise PublicationError("Test evidence is stale or does not match the exact feature commit.")
    base_commit = _remote_state(client, state, destination, base)
    assert state.head is not None
    existing = _open_pr(client, destination, state.branch, base)
    if existing:
        if existing.commit != state.head:
            raise PublicationError("An existing open PR has an unexpected head commit. Check GitHub.")
        return existing
    comparison = client.api("GET", f"{_endpoint(destination)}/compare/{base_commit}...{state.head}",
                            "-F", "per_page=1", "-F", "page=1",
                            "--jq", "{status, ahead_by, file_count: (.files | length)}")
    if (not isinstance(comparison, dict) or comparison.get("status") not in ("ahead", "diverged")
            or type(comparison.get("ahead_by")) is not int or comparison["ahead_by"] <= 0
            or type(comparison.get("file_count")) is not int or comparison["file_count"] <= 0):
        raise PublicationError("GitHub did not verify feature changes relative to the base.")
    subject = git_read(state.repository, ("show", "-s", "--format=%s", state.head), 4096).decode().strip()
    match = _COMMIT_SUBJECT.fullmatch(subject)
    title = match[1] if match and not has_secret(subject) else f"Publish feature commit {state.head[:12]}"
    purpose = match[1] if match and not has_secret(subject) else "Publish the committed feature changes listed below."
    body = _description(state.repository, state.head, base_commit, purpose, test_evidence)
    return PullRequestPlan(str(state.repository), state.digest, destination, state.branch,
                           base, state.head, base_commit, title, body)


def execute_pr(
    client: GitHub, plan: PullRequestPlan, approval: str, *, interactive: bool,
) -> PullRequest:
    """Revalidate approval, submit once and reconcile an uncertain response."""
    if not interactive or approval != plan.challenge:
        raise PublicationError("Explicit interactive PR approval was not provided.")
    state = repository_state(plan.repository)
    if (state.digest, state.branch, state.head) != (plan.local_digest, plan.head, plan.commit):
        raise PublicationError("Local repository changed after PR planning.")
    existing = _open_pr(client, plan.destination, plan.head, plan.base)
    if _remote_state(client, state, plan.destination, plan.base) != plan.base_commit:
        raise PublicationError("Remote base changed after PR planning.")
    if repository_state(plan.repository) != state:
        raise PublicationError("Local repository changed after PR planning.")
    if existing:
        if existing.commit != plan.commit:
            raise PublicationError("An existing open PR has an unexpected head commit. Check GitHub.")
        return existing
    try:
        data = client.api("POST", f"{_endpoint(plan.destination)}/pulls",
                          "-f", f"head={plan.head}", "-f", f"base={plan.base}",
                          "-f", f"title={plan.title}", "-f", f"body={plan.body}")
        created = _result(data, plan.destination, plan.head, plan.base)
    except (PublicationError, ValueError, KeyboardInterrupt) as error:
        existing = _open_pr(client, plan.destination, plan.head, plan.base)
        if existing and existing.commit == plan.commit:
            return existing
        status = 130 if isinstance(error, KeyboardInterrupt) else getattr(error, "status", 1)
        raise PublicationError("PR creation could not be confirmed. Use PR-only recovery.", status) from error
    verified = _open_pr(client, plan.destination, plan.head, plan.base)
    if created != verified or created.commit != plan.commit:
        raise PublicationError("PR creation could not be verified. Use PR-only recovery.")
    if _remote_state(client, state, plan.destination, plan.base) != plan.base_commit:
        raise PublicationError("A PR is open, but the base moved during creation. Use PR-only recovery.")
    return created
