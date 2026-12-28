"""Plan and execute an explicitly approved Git publication."""

import argparse
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import re
import shutil
import subprocess
import sys
from time import monotonic
from urllib.error import HTTPError, URLError

from .acceptance_session import (
    ADK_APP, ADK_URL, ADK_USER, FAILURES, _SESSION_URL, _request, completed_review, review_metadata,
)
from .git_tools import InspectionError, UnsupportedGitConfig, _GIT_ENV, GIT, _parts
from .publication_remote import Destination, GitHub, destination_for, remote_config
from .publication_pr import PullRequest, TestEvidence, execute_pr, make_pr_plan, read_test_evidence
from .publication_repo import (
    MAX_CONTENT, MAX_HISTORY, MAX_HISTORY_BYTES, MAX_HISTORY_OBJECTS,
    Finding, PublicationError, RepositoryState, changed_file, conversion_blocks, git_read, git_write, next_number,
    oid, publication_risk, repository_state, reviewable_findings, show_path, validate_branch,
)
from .publication_description import DESCRIPTION as _DESCRIPTION
from .publication_description import MAX_DESCRIPTION
from .security import has_secret

_IDENTITY = re.compile(r"([^<>\r\n]+) <([^<>\r\n ]+)> \d+ [+-]\d{4}")
_MAX_PLAN_FILES = 2048


_JUSTIFICATIONS = {
    "DETECTOR": "Detection logic, no embedded credential",
    "FIXTURE": "Synthetic non-working example or test data",
    "RUNTIME": "Runtime reference, no embedded credential",
}


@dataclass(frozen=True)
class Resolution:
    path: str
    digest: str
    finding: Finding
    justification: str
    finding_id: str
    approval: str


def _finding_id(state: RepositoryState, path: str, digest: str, finding: Finding) -> str:
    scope = [str(state.repository), state.branch, state.digest, path, digest, asdict(finding)]
    return sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def _pending_findings(state: RepositoryState, path: str) -> tuple[Resolution, ...]:
    digest, risk = changed_file(state, path)
    if not sys.stdin.isatty() or not digest or not risk or risk[0] != "blocked":
        raise PublicationError("Finding review requires a blocked file and an interactive terminal.")
    return tuple(Resolution(path, digest, finding, "", _finding_id(state, path, digest, finding), "")
                 for finding in reviewable_findings(state, path, digest))


def _resolve(state: RepositoryState, path: str) -> tuple[Resolution, ...]:
    """Collect local, single-use decisions without rendering repository content."""
    items = _pending_findings(state, path)
    print(f"Inspect {path} locally. SHA-256 {items[0].digest}. Never paste source or credentials.")
    for code, reason in _JUSTIFICATIONS.items():
        print(f"  {code} = {reason}")
    decisions = []
    for item in items:
        finding, challenge = item.finding, item.finding_id
        print(f"{finding.rule} at line {finding.line}, byte column {finding.column}. Finding ID {challenge}")
        answer = input("Type RESOLVE <reason code> <finding ID> or press Enter to stop: ").split()
        if (len(answer) != 3 or answer[0] != "RESOLVE" or answer[1] not in _JUSTIFICATIONS
                or answer[2] != challenge):
            raise PublicationError("Unresolved finding. Publication remains blocked.")
        decisions.append(replace(item, justification=answer[1], approval=" ".join(answer)))
        print(f"Operator resolved {challenge}: {_JUSTIFICATIONS[answer[1]]}", flush=True)
    return tuple(decisions)


def _batch_challenge(items: tuple[Resolution, ...]) -> str:
    # Each finding ID already commits to the repository, state, path, bytes and location.
    scope = [(item.finding_id, item.justification) for item in items]
    return "RESOLVE BATCH " + sha256(json.dumps(scope).encode()).hexdigest()


def _group_reasons(answer: str, count: int) -> dict[int, str]:
    reasons: dict[int, str] = {}
    for entry in answer.split():
        match = re.fullmatch(r"([1-9][0-9]{0,5})(?:-([1-9][0-9]{0,5}))?=([A-Z]+)", entry)
        if not match or match[3] not in _JUSTIFICATIONS:
            raise PublicationError("Invalid finding group or reason code.")
        first, last = int(match[1]), int(match[2] or match[1])
        if last > count or (match[2] and last <= first):
            raise PublicationError("Invalid finding group range.")
        for number in range(first, last + 1):
            if number in reasons:
                raise PublicationError("Overlapping or duplicate group selections.")
            reasons[number] = match[3]
    if not reasons:
        raise PublicationError("No findings approved.")
    return reasons


def _review_findings(state: RepositoryState, paths: list[str], blocked: set[str]) -> tuple[Resolution, ...]:
    """Group the existing local findings without changing their individual identities."""
    if not sys.stdin.isatty():
        raise PublicationError("Finding review requires an interactive terminal.")
    candidates: dict[str, tuple[Resolution, ...]] = {}
    groups: dict[tuple[str, int], int] = {}
    print("Inspect files locally. Never paste source or credentials. "
          "Use group numbers for reasons and file numbers for staging.")
    for number, path in enumerate(paths, 1):
        if path not in blocked:
            continue
        try:
            items = _pending_findings(state, path)
        except PublicationError:
            print(f"File {number} stays blocked and is unavailable for finding review.")
            continue
        candidates[path] = items
        print(f"File {number}: {path}  SHA-256 {items[0].digest}")
        lines: dict[int, list[str]] = {}
        for item in sorted(items, key=lambda entry: entry.finding.column):
            finding = item.finding
            lines.setdefault(finding.line, []).append(
                f"byte column {finding.column} {finding.rule} [{item.finding_id[:12]}]"
            )
        for line, details in sorted(lines.items()):
            group = len(groups) + 1
            groups[path, line] = group
            print(f"  Group {group}  line {line}  " + " | ".join(details))
    if not candidates:
        return ()
    for code, reason in _JUSTIFICATIONS.items():
        print(f"  {code} = {reason}")
    print("Select every group of each file you want to include. Other files stay blocked.")
    answer = input("Enter group reasons (e.g. 1=DETECTOR 2-4=FIXTURE) or INDIVIDUAL: ")
    if answer == "INDIVIDUAL":
        selected = _read_selection(paths, review=True)
        if len(set(selected)) != len(selected) or any(path not in candidates for path in selected):
            raise PublicationError("Choose unique eligible blocked file numbers.")
        return tuple(item for path in selected for item in _resolve(state, path))

    reasons = _group_reasons(answer, len(groups))
    decisions = []
    for path, items in candidates.items():
        selected_items = []
        for item in items:
            group = groups[path, item.finding.line]
            if group in reasons:
                selected_items.append(replace(item, justification=reasons[group]))
        if selected_items and len(selected_items) != len(items):
            raise PublicationError("Incomplete batch. Resolve every group in a selected file.")
        decisions.extend(selected_items)
    batch = tuple(decisions)
    if len({item.finding_id for item in batch}) != len(batch):
        raise PublicationError("Ambiguous finding identity.")
    print(f"Selected {len(batch)} findings in {len(reasons)} groups.")
    for path in candidates:
        for code in _JUSTIFICATIONS:
            numbers = [str(group) for (file, _), group in groups.items()
                       if file == path and reasons.get(group) == code]
            if numbers:
                print(f"  {path}  {code}  groups {', '.join(numbers)}")
    challenge = _batch_challenge(batch)
    print(f"Type exactly: {challenge}", flush=True)
    if input("Batch approval: ") != challenge or not sys.stdin.isatty():
        raise PublicationError("Batch approval missing or incorrect.")
    if repository_state(str(state.repository)) != state:
        raise PublicationError("Repository changed during batch review. Start a fresh plan.")
    approved = tuple(replace(item, approval=challenge) for item in batch)
    _screen_selection(state, tuple(dict.fromkeys(item.path for item in approved)), approved)
    print(f"Operator approved {challenge}")
    for item in approved:
        print(f"  Group {groups[item.path, item.finding.line]} {item.finding_id} {item.justification}")
    return approved


@dataclass(frozen=True)
class Plan:
    """Immutable approval inputs for one scoped Git publication."""

    state: RepositoryState
    destination: Destination
    files: tuple[tuple[str, str | None], ...]
    outgoing: tuple[str, ...]
    reviews: tuple[str, ...]
    message: str | None
    identity: tuple[tuple[str, str], ...] = ()
    base: str = "main"
    bootstrap: bool = False
    request_pr: bool = False
    resolutions: tuple[Resolution, ...] = ()

    @property
    def challenge(self) -> str:
        """Bind the interactive acknowledgement to all execution inputs."""
        value = asdict(self)
        value["state"]["repository"] = str(self.state.repository)
        value["state"]["staged"] = sorted(self.state.staged)
        return "PUBLISH " + sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _identity(repo: Path) -> tuple[tuple[str, str], ...]:
    """Read the configured author and committer without changing configuration."""
    env = {key: value for key, value in _GIT_ENV.items() if key != "GIT_CONFIG_GLOBAL"}
    for key in ("HOME", "XDG_CONFIG_HOME", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        if key in os.environ:
            env[key] = os.environ[key]
    identities = []
    for role in ("AUTHOR", "COMMITTER"):
        try:
            result = subprocess.run(
                [GIT, "-C", str(repo), "var", f"GIT_{role}_IDENT"], env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=5, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise PublicationError("Could not verify the existing Git identity.") from error
        parsed = _IDENTITY.fullmatch(result.stdout.decode("utf-8", "replace").strip())
        if result.returncode or parsed is None:
            raise PublicationError("Existing Git author and committer identity is required.")
        identities.extend(((f"GIT_{role}_NAME", parsed[1]), (f"GIT_{role}_EMAIL", parsed[2])))
    return tuple(identities)


def _outgoing(state: RepositoryState, destination: Destination) -> tuple[tuple[str, ...], set[str]]:
    """Screen commit metadata and paths introduced beyond verified remote ancestry."""
    if destination.empty is None:
        raise PublicationError("Destination history was not verified.")
    if not destination.empty and not (destination.tip or destination.base_tip):
        raise PublicationError("Destination is nonempty and the approved base is missing. Select an existing base.")
    if not state.head:
        if not destination.empty:
            raise PublicationError("An unborn branch cannot publish into existing destination history.")
        return (), set()
    repo = state.repository
    anchors = tuple(dict.fromkeys(tip for tip in (destination.tip, destination.base_tip) if tip))
    for anchor in anchors:
        try:
            if git_read(repo, ("cat-file", "-t", anchor), 32) != b"commit\n":
                raise InspectionError("Remote branch tip is not a commit")
        except InspectionError as error:
            raise PublicationError(
                "A verified remote tip is unavailable locally. Fetch the approved remote refs separately and replan."
            ) from error
    try:
        if destination.tip:
            git_read(repo, ("merge-base", "--is-ancestor", destination.tip, state.head))
        if destination.base_tip:
            git_read(repo, ("merge-base", destination.base_tip, state.head), 128)
        commits = tuple(oid(line.decode()) for line in git_read(
            repo, ("rev-list", f"--max-count={MAX_HISTORY + 1}", state.head,
                   *(f"^{anchor}" for anchor in anchors), "--"),
        ).splitlines())
    except InspectionError as error:
        raise PublicationError(
            "Remote history is divergent, unrelated or incomplete locally. Verify ancestry before replanning."
        ) from error
    if len(commits) > MAX_HISTORY:
        raise PublicationError("Outgoing history exceeds the commit screening limit.")
    end = monotonic() + 25
    cache: dict[str, bytes] = {}
    findings: dict[tuple[str, str], tuple[str, str] | None] = {}
    remaining = MAX_HISTORY_BYTES
    reviews = set()
    entries_seen = 0
    for commit in commits:
        if monotonic() >= end:
            raise PublicationError("Outgoing history screening reached its deadline.")
        raw = git_read(repo, ("cat-file", "commit", commit), MAX_CONTENT)
        header, _, message = raw.partition(b"\n\n")
        identities = b"\n".join(line for line in header.splitlines()
                               if line.startswith((b"author ", b"committer ")))
        if publication_risk("commit-message.txt", identities + b"\n" + message):
            raise PublicationError("Outgoing commit metadata requires independent review or cleanup.")
        parents = [oid(line[7:].decode()) for line in header.splitlines() if line.startswith(b"parent ")]
        # A first-parent delta screens content introduced by merges too. Unchanged
        # paths are inherited from a screened commit or from verified remote ancestry.
        comparison = (parents[0], commit) if parents else ("--root", commit)
        changed = set(git_read(repo, ("diff-tree", "-r", "--no-commit-id", "--name-only", "-z",
                                     "--no-renames", "--no-ext-diff", "--no-textconv",
                                     "--ignore-submodules=none", *comparison, "--")).split(b"\0"))
        for record in filter(None, git_read(repo, ("ls-tree", "-r", "-z", commit)).split(b"\0")):
            entries_seen += 1
            if entries_seen > 20_000 or monotonic() >= end:
                raise PublicationError("Outgoing tree screening exceeded its entry or time limit.")
            fields, _, path_bytes = record.partition(b"\t")
            mode, kind, blob = fields.split()
            if path_bytes not in changed:
                continue
            path = os.fsdecode(path_bytes)
            _parts(path)
            if mode not in {b"100644", b"100755"} or kind != b"blob":
                raise PublicationError("Outgoing history contains a symlink, submodule or unsupported entry.")
            key = oid(blob.decode())
            if key not in cache:
                if len(cache) >= MAX_HISTORY_OBJECTS or remaining <= 0:
                    raise PublicationError("Outgoing history exceeds the object screening limit.")
                try:
                    cache[key] = git_read(repo, ("cat-file", "blob", key), min(remaining, MAX_CONTENT))
                except InspectionError as error:
                    raise PublicationError("An outgoing blob exceeds screening limits or is unavailable.") from error
                remaining -= len(cache[key])
            entry = (path, key)
            if entry not in findings:
                findings[entry] = publication_risk(path, cache[key])
            risk = findings[entry]
            if risk and risk[0] == "blocked":
                label = show_path(path, entries_seen)
                raise PublicationError(
                    f"Outgoing history contains blocked content in {commit[:12]} {label}: {risk[1]}."
                )
            if risk:
                reviews.add(f"{commit[:12]}:{path}")
    return commits, reviews


def _publication_policy(
    state: RepositoryState, destination: Destination, base: str, bootstrap: bool,
) -> None:
    """Enforce branch and tracking policy for planning, execution and recovery."""
    validate_branch(base)
    if state.branch in {"main", base} or destination.protected:
        if not (bootstrap and state.branch == "main" and destination.empty and destination.tip is None):
            raise PublicationError("Direct publication to a protected base branch is blocked.")
    elif bootstrap:
        raise PublicationError("Main bootstrapping requires the local main branch.")
    expected = {"remote": destination.name, "merge": f"refs/heads/{state.branch}",
                "pushremote": destination.name}
    settings = dict(state.upstream)
    if (len(settings) != len(state.upstream)
            or any(expected[key] != value for key, value in state.upstream)
            or ("remote" in settings) != ("merge" in settings)):
        raise PublicationError("Configured upstream or push remote differs from the intended branch.")


def _recovery(repo: Path, *options: str) -> None:
    """Print an exact command for a newly approved recovery plan."""
    print("Recovery command: " + shlex.join(("bash", "scripts/publish.sh", str(repo), *options)), flush=True)


def _screen_selection(
    state: RepositoryState, selected: tuple[str, ...], resolutions: tuple[Resolution, ...],
) -> tuple[tuple[tuple[str, str | None], ...], set[str], tuple[Resolution, ...]]:
    """Require an exact match for every resolution at planning and before any write."""
    files = []
    reviews = set()
    verified = []
    if any(item.justification not in _JUSTIFICATIONS or item.finding_id !=
           _finding_id(state, item.path, item.digest, item.finding) for item in resolutions):
        raise PublicationError("Invalid or stale finding resolution.")
    if any(item.approval != f"RESOLVE {item.justification} {item.finding_id}" for item in resolutions):
        challenge = _batch_challenge(resolutions)
        if any(item.approval != challenge for item in resolutions):
            raise PublicationError("Missing or modified batch approval.")
    for number, path in enumerate(sorted(selected), 1):
        digest, risk = changed_file(state, path)
        if risk and risk[0] == "blocked":
            decisions = tuple(item for item in resolutions if item.path == path and item.digest == digest)
            if (not digest or not decisions or tuple(item.finding for item in decisions)
                    != reviewable_findings(state, path, digest)):
                raise PublicationError(f"Selected path {show_path(path, number)} is blocked: {risk[1]}.")
            verified.extend(decisions)
        if risk:
            reviews.add(path)
        files.append((path, digest))
    if len(verified) != len(resolutions):
        raise PublicationError("Unused or stale finding resolution. Start a fresh plan.")
    return tuple(files), reviews, tuple(verified)


def _description_error(value: str | None) -> str | None:
    """Return a fixed diagnostic without disclosing the operator's input."""
    if not value or not value.strip():
        return "A commit description is required."
    if len(value) > MAX_DESCRIPTION:
        return f"Commit description exceeds {MAX_DESCRIPTION} characters before numbering."
    if not _DESCRIPTION.fullmatch(value):
        return ("Use one line starting with an ASCII letter or digit. "
                "Allowed punctuation is . , _ / ( ) - and spaces are permitted.")
    if has_secret(value):
        return "Potentially sensitive description. Remove sensitive content."
    return None


def _read_description() -> str:
    while True:
        value = input("Enter the reviewed commit description without numbering: ").strip()
        error = _description_error(value)
        if error is None:
            return value
        print(error, file=sys.stderr, flush=True)


def make_plan(
    state: RepositoryState, destination: Destination, selected: tuple[str, ...],
    description: str | None, *, push_only: bool = False, base: str = "main", bootstrap: bool = False,
    request_pr: bool = False, resolutions: tuple[Resolution, ...] = (),
) -> Plan:
    """Build a plan, screening all selected paths and every outgoing commit."""
    _publication_policy(state, destination, base, bootstrap)
    if push_only and (selected or not state.head):
        raise PublicationError("Push-only recovery requires an existing commit and no staged selection.")
    if not selected and not push_only:
        raise PublicationError("No files selected. Use --push-only to publish an existing outgoing commit.")
    if len(selected) != len(set(selected)) or any(path not in state.changes for path in selected):
        raise PublicationError("Selection must contain only unique changed paths.")
    if len(selected) > _MAX_PLAN_FILES:
        raise PublicationError("Selection exceeds the publication path limit.")
    if not push_only and state.staged - set(selected):
        raise PublicationError("The index contains unrelated staged changes. Resolve them separately.")
    files, reviews, verified = _screen_selection(state, selected, resolutions)
    message = None
    identity = ()
    if selected:
        if error := _description_error(description):
            raise PublicationError(error)
        message = f"ai-proj:{next_number(state)}-{description}"
        identity = _identity(state.repository)
    outgoing, history_reviews = _outgoing(state, destination)
    reviews.update(history_reviews)
    return Plan(state, destination, files, outgoing, tuple(sorted(reviews)), message, identity, base, bootstrap, request_pr, verified)


def _stage_paths(repo: Path, plan: Plan) -> None:
    """Stage explicit paths and verify the complete index delta and each staged blob."""
    paths = tuple(path for path, _ in plan.files)
    if sum(len(os.fsencode(path)) + 1 for path in paths) > 96 * 1024:
        raise PublicationError("Selected path list exceeds the staging argument limit.")
    updates = tuple(path for path, digest in plan.files if digest is not None)
    deletions = tuple(path for path, digest in plan.files if digest is None)
    if updates:
        git_write(repo, ("add", "--", *updates))
    if deletions:
        # Remove only the approved index entries. Git add rejects deleted paths
        # under a newly ignored directory and could read bytes if one reappeared.
        git_write(repo, ("update-index", "--force-remove", "--", *deletions))
    _verify_stage(repo, plan)


def _verify_stage(repo: Path, plan: Plan) -> None:
    """Compare staged paths and canonical blob bytes with the approved selection."""
    staged = git_read(repo, ("diff", "--cached", "--name-only", "-z", "--no-renames",
                             "--no-ext-diff", "--no-textconv", "--")).split(b"\0")
    if {os.fsdecode(path) for path in staged if path} != {path for path, _ in plan.files}:
        raise PublicationError("Staged paths differ from the approved plan.")
    end = monotonic() + 25
    for path, digest in plan.files:
        if monotonic() >= end:
            raise PublicationError("Staged-content verification reached its deadline.")
        records = git_read(repo, ("ls-files", "--stage", "-z", "--", path), 8192).rstrip(b"\0")
        if digest is None:
            if records:
                raise PublicationError("An approved deletion remains in the index.")
            continue
        header, _, name = records.partition(b"\t")
        fields = header.split()
        if name != os.fsencode(path) or len(fields) != 3 or fields[0] not in {b"100644", b"100755"} or fields[2] != b"0":
            raise PublicationError("Staged entry has an unexpected path, mode or conflict.")
        key = oid(fields[1].decode())
        blob = git_read(repo, ("cat-file", "blob", key), MAX_CONTENT)
        if sha256(blob).hexdigest() != digest:
            raise PublicationError("Staged content differs from the approved worktree bytes.")


def _verify_commit_contents(repo: Path, commit: str, plan: Plan) -> None:
    """Verify the committed tree against approved bytes before push."""
    end = monotonic() + 25
    for path, expected in plan.files:
        if monotonic() >= end:
            raise PublicationError("Committed-content verification reached its deadline.")
        record = git_read(repo, ("ls-tree", "-z", commit, "--", path), 8192).rstrip(b"\0")
        if expected is None and not record:
            continue
        header, _, actual_path = record.partition(b"\t")
        fields = header.split()
        if (expected is None or actual_path != os.fsencode(path) or len(fields) != 3
                or fields[0] not in {b"100644", b"100755"} or fields[1] != b"blob"):
            raise PublicationError("Committed tree differs from the approved plan.")
        blob = git_read(repo, ("cat-file", "blob", oid(fields[2].decode())), MAX_CONTENT)
        if sha256(blob).hexdigest() != expected:
            raise PublicationError("Committed content differs from the approved plan.")


def _remote_unchanged(
    client: GitHub, state: RepositoryState, destination: Destination, base: str, *, created: bool = False,
) -> None:
    """Recheck the approved destination identity, protection and ancestry."""
    visibility = client.visibility(destination.slug)
    expected = destination.visibility if created or not destination.create else None
    if visibility != expected:
        raise PublicationError("Remote existence or visibility changed. Obtain fresh approval.")
    if visibility is not None:
        actual = client.history_refs(destination, state.branch, base)
        if actual != (destination.tip, destination.base_tip, destination.empty):
            raise PublicationError("Remote branch, base or empty state changed. Obtain fresh approval.")
        protected = client.protected(destination, state.branch)
        if protected and not (state.branch == "main" and destination.empty and destination.tip is None):
            raise PublicationError("Direct publication to a protected branch is blocked.")
        if not created and protected != destination.protected:
            raise PublicationError("Remote branch protection changed. Obtain fresh approval.")


def _verified_upstream(repo: Path, destination: Destination, branch: str, commit: str) -> str:
    """Verify the configured tracking ref and its object after publication."""
    expected = f"refs/remotes/{destination.name}/{branch}"
    try:
        ref = git_read(repo, ("rev-parse", "--symbolic-full-name", "@{upstream}"), 512).decode().strip()
        tip = git_read(repo, ("rev-parse", "--verify", "@{upstream}"), 512).decode().strip()
    except InspectionError as error:
        raise PublicationError("The remote already has the commit. Verify local tracking separately or use --pr-only.") from error
    if ref != expected or tip != commit:
        raise PublicationError("The remote already has the commit but tracking differs. Verify tracking or use --pr-only.")
    return ref.removeprefix("refs/remotes/")


def _require_pr_changes(repo: Path, base_tip: str | None, head: str) -> None:
    """Check the local three-dot comparison before pushing a branch intended for a PR."""
    if not base_tip:
        raise PublicationError("The approved remote PR base is missing.")
    common = oid(git_read(repo, ("merge-base", base_tip, head), 128).decode().strip())
    if not git_read(repo, ("diff-tree", "-r", "--no-commit-id", "--name-only", "-z",
                           "--no-renames", common, head, "--")):
        raise PublicationError("The feature tree has no changes relative to its PR merge base.")


def execute(
    client: GitHub, plan: Plan, approval: str, *, interactive: bool, write_attempts: list[str] | None = None,
) -> str | None:
    """Execute the approved writes with checkpoints and no rollback or retry."""
    if not interactive or approval != plan.challenge:
        raise PublicationError("Explicit interactive approval was not provided.")
    state, destination = plan.state, plan.destination
    repo = state.repository
    attempts = write_attempts if write_attempts is not None else []
    _publication_policy(state, destination, plan.base, plan.bootstrap)
    if repository_state(str(repo)) != state:
        raise PublicationError("Local repository changed. Obtain fresh approval.")
    if plan.message and _identity(repo) != plan.identity:
        raise PublicationError("Git identity changed. Obtain fresh approval.")
    _remote_unchanged(client, state, destination, plan.base)
    if repository_state(str(repo)) != state:
        raise PublicationError("Local repository changed. Obtain fresh approval.")
    files, reviews, verified = _screen_selection(state, tuple(path for path, _ in plan.files), plan.resolutions)
    if files != plan.files or verified != plan.resolutions or not reviews.issubset(plan.reviews):
        raise PublicationError("Publication findings changed. Obtain fresh approval.")
    if not plan.message and state.head == destination.tip and not destination.configure:
        assert state.head is not None
        _verified_upstream(repo, destination, state.branch, state.head)
        print("No changes and no outgoing commit. No writes performed.", flush=True)
        return state.head
    if not state.initialised:
        attempts.append("initialisation")
        try:
            (repo / ".git").mkdir(mode=0o700, exist_ok=False)
        except FileExistsError as error:
            raise PublicationError("Git metadata appeared. Obtain fresh approval.") from error
        git_write(repo, ("init", "--template=", "--initial-branch=main"))
        print("Completed: initialised Git on main.", flush=True)
    if destination.create:
        attempts.append("remote repository creation")
        client.create(destination)
        print("Completed: created approved GitHub repository.", flush=True)
        _remote_unchanged(client, state, destination, plan.base, created=True)
    if destination.configure:
        attempts.append("remote configuration")
        git_write(repo, ("remote", "add", "--", destination.name, destination.url))
        print("Completed: configured approved remote.", flush=True)
    current = repository_state(str(repo))
    if (current.branch != state.branch or current.head != state.head or current.staged != state.staged
            or current.index != state.index):
        raise PublicationError("Branch or index drifted before staging.")
    commit = state.head
    if plan.message:
        for path, digest in plan.files:
            if path not in current.changes or changed_file(current, path)[0] != digest:
                raise PublicationError("Approved worktree content changed before staging.")
        if not plan.message.startswith(f"ai-proj:{next_number(current)}-"):
            raise PublicationError("Commit sequence changed before staging. Obtain fresh approval.")
        attempts.append("staging")
        _stage_paths(repo, plan)
        print("Completed: staged and verified approved paths.", flush=True)
        ref = git_read(repo, ("symbolic-ref", "--quiet", "HEAD"), 512).decode().strip()
        if ref != f"refs/heads/{state.branch}":
            raise PublicationError("Branch changed before commit.")
        attempts.append("commit")
        git_write(repo, ("commit", "--no-gpg-sign", "-m", plan.message), {**_GIT_ENV, **dict(plan.identity)})
        committed = repository_state(str(repo))
        commit = committed.head
        if not commit or committed.branch != state.branch or committed.staged:
            raise PublicationError("Local commit verification failed.")
        actual = git_read(repo, ("show", "-s", "--format=%P%n%s", commit), 4096).decode().splitlines()
        if actual != [state.head or "", plan.message]:
            raise PublicationError("Local commit parent or message differs from the approved plan.")
        actual_paths = git_read(repo, ("diff-tree", "--root", "-r", "--no-commit-id",
                                      "--name-only", "-z", "--no-renames", commit)).split(b"\0")
        if {os.fsdecode(path) for path in actual_paths if path} != {path for path, _ in plan.files}:
            raise PublicationError("Local commit paths differ from the approved plan.")
        _verify_commit_contents(repo, commit, plan)
        print(f"Completed: created commit {commit}. Preserve it if push fails.", flush=True)
    assert commit is not None
    try:
        if plan.request_pr:
            _require_pr_changes(repo, destination.base_tip, commit)
        latest = repository_state(str(repo))
        if latest.head != commit or latest.branch != state.branch:
            raise PublicationError("Local HEAD changed before push.")
        _publication_policy(latest, destination, plan.base, plan.bootstrap)
        _remote_unchanged(client, state, destination, plan.base, created=destination.create)
        attempts.append("push")
        client.push(repo, destination, state.branch, commit)
        print("Completed: pushed the approved branch.", flush=True)
        verified = repository_state(str(repo))
        if (verified.head != commit or verified.branch != state.branch
                or client.visibility(destination.slug) != destination.visibility
                or client.tip(destination, state.branch) != commit):
            raise PublicationError("Publication verification failed. Inspect local and remote state.")
        upstream = _verified_upstream(repo, destination, state.branch, commit)
        print(f"Verified: {commit} on {state.branch}, upstream {upstream}; "
              f"{len(verified.changes)} remaining worktree changes.", flush=True)
        for index, (path, status) in enumerate(sorted(verified.changes.items()), 1):
            print(f"  {status} {show_path(path, index)}", flush=True)
        return commit
    except (PublicationError, InspectionError, OSError, ValueError, RuntimeError, KeyboardInterrupt):
        options = ["--push-only", f"--base={plan.base}"]
        if plan.bootstrap:
            options.append("--bootstrap-main")
        if plan.request_pr:
            options.append("--pr")
        _recovery(repo, *options)
        raise


def _inventory(state: RepositoryState) -> tuple[list[str], set[str]]:
    """Show all changed paths including ones omitted from Gemini's bounded review."""
    print(f"Repository: {state.repository}\nInitialised: {state.initialised}\n"
          f"Branch: {state.branch}\nHEAD: {state.head or 'unborn'}\nState fingerprint: {state.digest}")
    settings = dict(state.upstream)
    remote, merge = settings.get("remote"), settings.get("merge")
    tracking = f"{remote}/{merge.removeprefix('refs/heads/')}" if remote and merge else "none"
    print(f"Configured upstream: {tracking if re.fullmatch(r'[A-Za-z0-9_./-]+', tracking) and not has_secret(tracking) else '[withheld]'}")
    paths = sorted(state.changes)
    if len(paths) > _MAX_PLAN_FILES:
        raise PublicationError("Changed paths exceed the publication inventory limit.")
    end = monotonic() + 25
    blocked = set()
    restricted = 0
    for number, path in enumerate(paths, 1):
        if monotonic() >= end:
            raise PublicationError("Publication inventory reached its screening deadline.")
        _, risk = changed_file(state, path)
        finding = f" [{risk[0]}: {risk[1]}]" if risk else ""
        if risk and risk[0] == "blocked":
            blocked.add(path)
        elif risk:
            restricted += 1
        print(f"  {number}: {state.changes[path]} {show_path(path, number)}{finding}")
    print(f"Changed paths: {len(paths)}; blocked: {len(blocked)}; restricted: {restricted}.")
    print("Review every selected file locally, including any files omitted or withheld by Gemini. "
          "Ignored untracked files are excluded.")
    return paths, blocked


def _read_selection(paths: list[str], *, review: bool = False) -> tuple[str, ...]:
    """Resolve operator-entered numbers to exact local filenames."""
    prompt = ("Enter blocked file numbers for local finding review (comma separated): " if review else
              "Enter the numbers of the reviewed files to stage (comma separated): ")
    value = input(prompt).strip()
    if not value:
        return ()
    parts = value.split(",")
    if any(not re.fullmatch(r"[1-9][0-9]{0,5}", part.strip()) for part in parts):
        raise PublicationError("Invalid file selection.")
    numbers = [int(part) for part in parts]
    if any(number > len(paths) for number in numbers):
        raise PublicationError("Selected file number is outside the inventory.")
    return tuple(paths[number - 1] for number in numbers)


def _report_plan(plan: Plan) -> None:
    """Display all approval inputs without exposing credential-like filenames."""
    dest = plan.destination
    print(f"Destination: {dest.url} ({dest.visibility}); remote {dest.name}; "
          f"remote branch tip {dest.tip or 'absent'}; remote base tip {dest.base_tip or 'absent'}; "
          f"remote empty={dest.empty}")
    print(f"Protected base: {plan.base}; bootstrap main: {plan.bootstrap}")
    print(f"Operations: initialise={not plan.state.initialised}, create={dest.create}, "
          f"configure={dest.configure}, commit={plan.message or 'none'}, push={plan.state.branch}")
    numbers = {path: number for number, path in enumerate(sorted(plan.state.changes), 1)}
    print("Exact staged files and content fingerprints:")
    for path, digest in plan.files:
        number = numbers[path]
        print(f"  {number}: {show_path(path, number)}  {digest or 'delete'}")
    excluded = set(plan.state.changes) - dict(plan.files).keys()
    print("Other changed files will be excluded:")
    for path in sorted(excluded):
        number = numbers[path]
        print(f"  {number}: {show_path(path, number)}")
    print("Existing outgoing commits: " + (", ".join(plan.outgoing) or "none"))
    if plan.resolutions and plan.resolutions[0].approval.startswith("RESOLVE BATCH "):
        print(f"Resolved locally: {len(plan.resolutions)} findings. {plan.resolutions[0].approval}")
    else:
        for item in plan.resolutions:
            print(f"Resolved locally: {item.path} {item.finding.line}:{item.finding.column} "
                  f"{item.finding.rule} ({_JUSTIFICATIONS[item.justification]})")
    if plan.reviews:
        print("Manually review these restricted items in the repository or commit history:")
        for number, path in enumerate(plan.reviews, 1):
            print(f"  {show_path(path, numbers.get(path, number))}")
    if plan.files or plan.reviews:
        if input("Type REVIEWED after checking all selected and restricted items locally: ") != "REVIEWED":
            raise PublicationError("Selected or restricted content was not manually reviewed.")
    print(f"Approval binds Git identity, exact paths and bytes, index, branch, HEAD, destination, visibility and verified remote history.\n"
          f"Type exactly: {plan.challenge}", flush=True)


class SessionReadinessError(PublicationError):
    """The CLI did not send a recommendation request."""


def _session_identity(session: dict, session_id: str) -> bool:
    """Match the installed CLI's ADK application, user and session tuple."""
    return (session.get("id"), session.get("appName"), session.get("userId")) == (
        session_id, ADK_APP, ADK_USER,
    )


def _ready_session() -> str:
    """Create and retrieve the same fresh session before any inference."""
    try:
        created = _request(_SESSION_URL, create=True)
    except HTTPError as error:
        raise SessionReadinessError("ADK session creation was rejected. Check the loopback server and application.") from error
    except URLError as error:
        raise SessionReadinessError("The local ADK server is unavailable. Start it on 127.0.0.1:8080.") from error
    except (OSError, ValueError) as error:
        raise SessionReadinessError("ADK session creation did not return a usable response.") from error
    session_id = created.get("id")
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
        raise SessionReadinessError("ADK session creation did not supply a valid session ID.")
    if not _session_identity(created, session_id):
        raise SessionReadinessError("The created ADK session has an unexpected application or user.")
    try:
        current = _request(f"{_SESSION_URL}/{session_id}")
    except HTTPError as error:
        if error.code == 404:
            raise SessionReadinessError("The fresh ADK session was lost before invocation. Keep the same server running.") from error
        raise SessionReadinessError("ADK session retrieval was rejected. Check the local server.") from error
    except (OSError, ValueError) as error:
        raise SessionReadinessError("Could not retrieve the fresh ADK session. Check the local server.") from error
    if not _session_identity(current, session_id):
        raise SessionReadinessError("The retrieved ADK session ID, application or user differs from the created session.")
    if current.get("events") != []:
        raise SessionReadinessError("The ADK session could not be verified as fresh. Start a new publication plan.")
    return session_id


def _recommend(repository: Path, report_dir: Path) -> None:
    """Run precisely one ADK review and retain its original filtered output."""
    cli = shutil.which("agents-cli", path=f"/usr/bin:/bin:/usr/local/bin:{Path.home() / '.local/bin'}")
    if not cli:
        raise SessionReadinessError("Google Agents CLI is required and was not found.")
    session_id = _ready_session()
    print("Requesting one read-only ADK recommendation.", flush=True)
    log = report_dir / "review.log"
    failure = None
    status = 1
    try:
        with log.open("xb") as capture:
            response = subprocess.run(
                [cli, "run", "--url", ADK_URL, "--mode", "adk",
                 "--app-name", ADK_APP, "--session-id", session_id, "--",
                 f"publication\n{repository}"],
                stdin=subprocess.DEVNULL, stdout=capture, stderr=subprocess.STDOUT,
                env={**os.environ, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"},
                timeout=125, check=False,
            )
        if response.returncode:
            failure, status = "execution_error", response.returncode
    except subprocess.TimeoutExpired:
        failure, status = "timeout", 124
    except KeyboardInterrupt:
        failure, status = "interrupted", 130
    except OSError:
        failure = "execution_error"

    transcript = None
    try:
        with log.open("rb") as capture:
            output = capture.read(2 * 1024 * 1024 + 1)
        if len(output) <= 2 * 1024 * 1024:
            transcript = output.decode("utf-8")
            sys.stdout.flush()
            sys.stdout.buffer.write(output)
            sys.stdout.buffer.flush()
        else:
            failure = failure or "verification_failed"
    except (OSError, UnicodeError):
        failure = failure or "execution_error"

    if (failure == "execution_error" and transcript
            and f"Session {session_id} was not found on the local server." in transcript):
        failure = "session_lost"

    # Use the final session verification request once, including on unsuccessful runs.
    session = {}
    try:
        candidate = _request(f"{_SESSION_URL}/{session_id}")
        if _session_identity(candidate, session_id):
            session = candidate
    except (OSError, ValueError):
        pass
    try:
        verified = failure is None and transcript is not None and completed_review(session, transcript)
    except (TypeError, AttributeError, KeyError):
        verified = False
    metadata = review_metadata(session, verified=verified, failure=failure)
    with (report_dir / "metadata.json").open("x", encoding="utf-8") as capture:
        json.dump(metadata, capture, indent=2)
        capture.write("\n")
    if not verified:
        detail = FAILURES[metadata["failure_reason"]]
        raise PublicationError(f"ADK did not deliver a verified inspection report. {detail}", status)


def _pull_request(
    client: GitHub, repo: Path, destination: Destination, base: str, test_evidence: TestEvidence | None = None,
) -> None:
    """Show the exact PR plan and require a separate interactive approval."""
    plan = make_pr_plan(client, repository_state(str(repo)), destination, base, test_evidence=test_evidence)
    if isinstance(plan, PullRequest):
        result = plan
        print("Existing open pull request found.")
    else:
        print(f"PR repository: {plan.destination.slug}\nHead: {plan.head} ({plan.commit})\n"
              f"Base: {plan.base} ({plan.base_commit})\nTitle: {plan.title}\n"
              f"Description:\n{plan.body}\nType exactly: {plan.challenge}", flush=True)
        result = execute_pr(client, plan, input("PR approval: "), interactive=sys.stdin.isatty())
    print(f"Verified PR #{result.number}: {result.url} | {result.head} -> {result.base} | "
          f"{result.status} | {result.commit}", flush=True)


def _stopped(stage: str, inference: str, attempts: list[str]) -> None:
    """Summarize safe checkpoints and distinguish a fresh plan from recovery."""
    writes = "none" if not attempts else "attempted " + ", ".join(attempts)
    print(f"Failed stage: {stage}. Inference: {inference}. Git publication writes: {writes}.",
          file=sys.stderr, flush=True)
    if attempts:
        print("Check the completed steps and current state before using the applicable recovery command.",
              file=sys.stderr, flush=True)
    elif stage != "PR recovery":
        print("After resolving the failure, start a fresh publication plan.", file=sys.stderr, flush=True)


def main() -> int:
    """Run offline planning or require an interactive terminal for publication."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--offline", action="store_true", help="Inspect local planning state without ADK or GitHub")
    modes.add_argument("--push-only", action="store_true", help="Approve and push existing commits without staging")
    modes.add_argument("--pr-only", action="store_true", help="Approve a PR for the already-published branch")
    parser.add_argument("--pr", action="store_true", help="Plan a PR after verified feature publication")
    parser.add_argument("--base", default="main", help="Protected base and PR target (default: main)")
    parser.add_argument("--bootstrap-main", action="store_true", help="Allow explicitly approved initial main publication")
    parser.add_argument("--test-evidence", type=Path, help="Commit-bound operator evidence for PR-only or push-only with PR")
    parser.add_argument("--review-findings", action="store_true", help="Review false positives locally in a batch or individually")
    parser.add_argument("--report-dir", type=Path)
    args = parser.parse_args()
    if args.review_findings and (args.offline or args.push_only or args.pr_only):
        parser.error("--review-findings requires a new commit plan.")
    if (args.pr and (args.offline or args.pr_only)
            or args.bootstrap_main and (args.pr or args.pr_only or args.offline)):
        parser.error("Incompatible publication options.")
    if args.test_evidence and not (args.pr_only or args.push_only and args.pr):
        parser.error("--test-evidence requires --pr-only or --push-only --pr with an existing commit.")
    stage = "local preflight"
    inference = "not attempted"
    attempts: list[str] = []
    try:
        validate_branch(args.base)
        if not args.offline and not sys.stdin.isatty():
            raise PublicationError("Publication approval requires an interactive terminal.")
        state = repository_state(args.repository)
        test_evidence = read_test_evidence(args.test_evidence, state.head) if args.test_evidence else None
        paths, blocked = _inventory(state)
        if args.offline:
            configured = remote_config(state.repository, state.initialised)
            print(f"Next commit number: {next_number(state)}")
            print("Configured remote names: " + (", ".join(sorted(configured)) or "none"))
            print("Offline planning only. Local inventory and numbering checked. Remote identity, ancestry, "
                  "protection and service readiness require online preflight. Exact staging and approval depend on selection.")
            return 0
        if args.report_dir is None or args.report_dir.resolve().is_relative_to(state.repository):
            raise PublicationError("The report directory must be outside the target repository.")
        if (args.pr or args.pr_only) and (state.branch in {"main", args.base} or not state.initialised):
            raise PublicationError("Pull requests require an existing feature branch distinct from the base.")
        if not state.head and not paths:
            print("No changes. No initialisation, commit or push needed.")
            return 0
        stage = "destination preflight"
        remotes = remote_config(state.repository, state.initialised)
        if args.pr_only and not remotes:
            raise PublicationError("PR-only requires a configured GitHub remote.")
        if remotes:
            print("Configured remote names: " + ", ".join(sorted(remotes)))
            name = input("Enter the configured remote to publish to: ").strip()
            slug = None
        else:
            name = "origin"
            slug = input("Enter the intended GitHub owner/name or HTTPS URL: ").strip()
        visibility = input("Visibility [private/public, default private]: ").strip() or "private"
        client = GitHub()
        destination = destination_for(client, state.repository, state.initialised, state.branch,
                                      name, slug, visibility, base=args.base)
        if args.pr_only:
            stage = "PR recovery"
            try:
                _pull_request(client, state.repository, destination, args.base, test_evidence)
            except (PublicationError, InspectionError, OSError, ValueError, RuntimeError, EOFError, KeyboardInterrupt):
                _recovery(state.repository, "--pr-only", f"--base={args.base}")
                raise
            return 0
        stage = "publication preflight"
        _publication_policy(state, destination, args.base, args.bootstrap_main)
        if args.push_only and not state.head:
            raise PublicationError("Push-only recovery requires an existing commit.")
        if args.pr and not destination.base_tip:
            raise PublicationError("The approved remote PR base is missing. Choose an existing base.")
        outgoing, _ = _outgoing(state, destination)
        commit_candidates = bool(paths and not args.push_only)
        resolutions: tuple[Resolution, ...] = ()
        if commit_candidates:
            if args.review_findings:
                resolutions = _review_findings(state, paths, blocked)
                blocked.difference_update(item.path for item in resolutions)
            converted = conversion_blocks(state, [path for path in paths if path not in blocked])
            for number, path in enumerate(paths, 1):
                if path in converted:
                    print(f"  {number}: {show_path(path, number)} [blocked: Git converts the approved bytes]")
            blocked.update(converted)
            if state.staged & blocked:
                raise PublicationError("The index contains blocked content. Resolve it locally before replanning.")
            if blocked == set(paths):
                raise PublicationError("All changed paths are blocked. Review the inventory before replanning.")
            next_number(state)
            _identity(state.repository)
        elif state.head:
            if state.head == destination.tip and not destination.configure and (args.push_only or args.pr):
                _verified_upstream(state.repository, destination, state.branch, state.head)
            elif args.pr:
                _require_pr_changes(state.repository, destination.base_tip, state.head)
        if repository_state(str(state.repository)) != state:
            raise PublicationError("Local repository changed during preflight. Start a fresh plan.")
        print(f"Preflight verified remote ancestry and screened {len(outgoing)} outgoing commits. "
              "Exact staged bytes and approval depend on the selection.", flush=True)
        if commit_candidates:
            if destination.create:
                client._env()  # Validate existing gh credentials before recommending a bootstrap.
            _remote_unchanged(client, state, destination, args.base)
            stage = "ADK recommendation"
            inference = "attempted or outcome uncertain"
            _recommend(state.repository, args.report_dir)
            inference = "verified"
        stage = "final publication planning"
        if repository_state(str(state.repository)) != state:
            raise PublicationError("Local repository changed after preflight. Start a fresh plan.")
        selection = () if args.push_only or not paths else _read_selection(paths)
        if any(path in blocked for path in selection):
            raise PublicationError("A selected path is blocked. Review the inventory and start a fresh plan.")
        if not selection and not args.push_only and state.head == destination.tip and not args.pr:
            print("No files selected and no outgoing commit. No writes performed.")
            return 0
        description = _read_description() if selection else None
        if selection and repository_state(str(state.repository)) != state:
            raise PublicationError("Local repository changed during description entry. Start a fresh plan.")
        plan = make_plan(state, destination, selection, description,
                         push_only=args.push_only or (not selection and bool(state.head)),
                         base=args.base, bootstrap=args.bootstrap_main, request_pr=args.pr, resolutions=resolutions)
        _remote_unchanged(client, state, destination, args.base)
        if args.pr and not plan.message and state.head != destination.tip and state.head:
            _require_pr_changes(state.repository, destination.base_tip, state.head)
        stage = "publication approval"
        _report_plan(plan)
        approval = input("Approval: ")
        if approval != plan.challenge or not sys.stdin.isatty():
            raise PublicationError("Explicit interactive approval was not provided.")
        stage = "publication execution"
        commit = execute(client, plan, approval, interactive=True, write_attempts=attempts)
        if args.pr and commit:
            stage = "PR planning or execution"
            published = replace(destination, configure=False, create=False, tip=commit, empty=False)
            try:
                if client.tip(published, args.base) != destination.base_tip:
                    raise PublicationError("The approved base moved after publication. Replan the PR separately.")
                _pull_request(client, state.repository, published, args.base, test_evidence)
            except (PublicationError, InspectionError, OSError, ValueError, RuntimeError, EOFError, KeyboardInterrupt):
                print(f"Branch publication verified at {commit}. PR step did not complete.", flush=True)
                _recovery(state.repository, "--pr-only", f"--base={args.base}")
                raise
    except PublicationError as error:
        if isinstance(error, SessionReadinessError):
            inference = "not attempted"
        print(f"Publication stopped: {error}", file=sys.stderr, flush=True)
        _stopped(stage, inference, attempts)
        return error.status if 0 < error.status <= 255 else 1
    except UnsupportedGitConfig as error:
        print(f"Publication stopped: {error} ({error.key_label}).", file=sys.stderr, flush=True)
        _stopped(stage, inference, attempts)
        return 1
    except InspectionError as error:
        print(f"Publication stopped: {error}.", file=sys.stderr, flush=True)
        _stopped(stage, inference, attempts)
        return 1
    except (OSError, ValueError, RuntimeError, EOFError):
        print("Publication stopped: a prerequisite or bounded safety check failed. "
              "Review completed steps and current Git state before recovery.", file=sys.stderr, flush=True)
        _stopped(stage, inference, attempts)
        return 1
    except KeyboardInterrupt:
        print("Publication interrupted. Inspect current Git state before recovery.", file=sys.stderr, flush=True)
        _stopped(stage, inference, attempts)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
