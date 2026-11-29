"""Plan and execute an explicitly approved Git publication."""

import argparse
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from time import monotonic

from .acceptance_session import _SESSION_URL, _request, completed_review
from .git_tools import InspectionError, _GIT_ENV, GIT, _parts
from .publication_remote import Destination, GitHub, destination_for, existing_slug, remote_config
from .publication_repo import (
    MAX_CONTENT, MAX_HISTORY, MAX_HISTORY_BYTES, MAX_HISTORY_OBJECTS,
    PublicationError, RepositoryState, changed_file, git_read, git_write, next_number,
    oid, publication_risk, repository_state, show_path,
)
from .security import has_secret

_DESCRIPTION = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,_/()-]{0,78}")
_IDENTITY = re.compile(r"([^<>\r\n]+) <([^<>\r\n ]+)> \d+ [+-]\d{4}")
_MAX_PLAN_FILES = 2048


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
    """Screen every outgoing commit and the file contents of its tree."""
    if not state.head:
        if destination.tip:
            raise PublicationError("An unborn branch cannot overwrite a remote branch.")
        return (), set()
    repo = state.repository
    if destination.tip:
        try:
            git_read(repo, ("merge-base", "--is-ancestor", destination.tip, state.head))
        except InspectionError as error:
            raise PublicationError("Remote history is divergent or unavailable locally.") from error
    terms = (state.head,) + ((f"^{destination.tip}",) if destination.tip else ())
    commits = tuple(oid(line.decode()) for line in git_read(
        repo, ("rev-list", f"--max-count={MAX_HISTORY + 1}", *terms, "--"),
    ).splitlines())
    if len(commits) > MAX_HISTORY:
        raise PublicationError("Outgoing history exceeds the commit screening limit.")
    end = monotonic() + 25
    cache: dict[str, bytes] = {}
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
        for record in filter(None, git_read(repo, ("ls-tree", "-r", "-z", commit)).split(b"\0")):
            entries_seen += 1
            if entries_seen > 20_000 or monotonic() >= end:
                raise PublicationError("Outgoing tree screening exceeded its entry or time limit.")
            fields, _, path_bytes = record.partition(b"\t")
            mode, kind, blob = fields.split()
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
            risk = publication_risk(path, cache[key])
            if risk and risk[0] == "blocked":
                raise PublicationError("Outgoing history contains blocked content. Nothing can be pushed.")
            if risk:
                reviews.add(f"{commit[:12]}:{path}")
    return commits, reviews


def make_plan(
    state: RepositoryState, destination: Destination, selected: tuple[str, ...],
    description: str | None, *, push_only: bool = False,
) -> Plan:
    """Build a plan, screening all selected paths and every outgoing commit."""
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
    files = []
    reviews = set()
    for path in sorted(selected):
        digest, risk = changed_file(state, path)
        if risk and risk[0] == "blocked":
            raise PublicationError("A selected path is blocked by local publication screening.")
        if risk:
            reviews.add(path)
        files.append((path, digest))
    message = None
    identity = ()
    if selected:
        if not description or not _DESCRIPTION.fullmatch(description) or has_secret(description):
            raise PublicationError("Use a short, single-line, non-sensitive commit description.")
        message = f"ai-proj:{next_number(state)}-{description}"
        identity = _identity(state.repository)
    outgoing, history_reviews = _outgoing(state, destination)
    reviews.update(history_reviews)
    return Plan(state, destination, tuple(files), outgoing, tuple(sorted(reviews)), message, identity)


def _stage_paths(repo: Path, plan: Plan) -> None:
    """Stage explicit paths and verify the complete index delta and each staged blob."""
    paths = tuple(path for path, _ in plan.files)
    if sum(len(os.fsencode(path)) + 1 for path in paths) > 96 * 1024:
        raise PublicationError("Selected path list exceeds the staging argument limit.")
    git_write(repo, ("add", "--", *paths))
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


def _remote_unchanged(client: GitHub, plan: Plan, *, created: bool = False) -> None:
    """Recheck visibility and remote tip without changing the approved target."""
    destination = plan.destination
    visibility = client.visibility(destination.slug)
    expected = destination.visibility if created or not destination.create else None
    if visibility != expected:
        raise PublicationError("Remote existence or visibility changed. Obtain fresh approval.")
    if visibility is not None and client.tip(destination, plan.state.branch) != destination.tip:
        raise PublicationError("Remote branch changed. Obtain fresh approval.")


def execute(client: GitHub, plan: Plan, approval: str, *, interactive: bool) -> None:
    """Execute the approved writes with checkpoints and no rollback or retry."""
    if not interactive or approval != plan.challenge:
        raise PublicationError("Explicit interactive approval was not provided.")
    state, destination = plan.state, plan.destination
    repo = state.repository
    if repository_state(str(repo)) != state:
        raise PublicationError("Local repository changed. Obtain fresh approval.")
    if plan.message and _identity(repo) != plan.identity:
        raise PublicationError("Git identity changed. Obtain fresh approval.")
    _remote_unchanged(client, plan)
    if repository_state(str(repo)) != state:
        raise PublicationError("Local repository changed. Obtain fresh approval.")
    if not plan.message and state.head == destination.tip and not destination.configure:
        print("No changes and no outgoing commit. No writes performed.", flush=True)
        return
    if not state.initialised:
        try:
            (repo / ".git").mkdir(mode=0o700, exist_ok=False)
        except FileExistsError as error:
            raise PublicationError("Git metadata appeared. Obtain fresh approval.") from error
        git_write(repo, ("init", "--template=", "--initial-branch=main"))
        print("Completed: initialised Git on main.", flush=True)
    if destination.create:
        client.create(destination)
        print("Completed: created approved GitHub repository.", flush=True)
        _remote_unchanged(client, plan, created=True)
    if destination.configure:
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
        _stage_paths(repo, plan)
        print("Completed: staged and verified approved paths.", flush=True)
        if git_read(repo, ("symbolic-ref", "--quiet", "--short", "HEAD"), 512).decode().strip() != state.branch:
            raise PublicationError("Branch changed before commit.")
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
    _remote_unchanged(client, plan, created=destination.create)
    # Config and ref mutations above are bounded. Reject drift before network writes.
    actual_remote = remote_config(repo, True).get(destination.name, {})
    if existing_slug(destination.name, actual_remote).lower() != destination.slug.lower():
        raise PublicationError("Effective Git push destination changed.")
    latest = repository_state(str(repo))
    if latest.head != commit or latest.branch != state.branch:
        raise PublicationError("Local HEAD changed before push.")
    client.push(repo, destination, state.branch)
    print("Completed: pushed the approved branch.", flush=True)
    verified = repository_state(str(repo))
    upstream = git_read(repo, ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"), 512).decode().strip()
    if (verified.head != commit or verified.branch != state.branch
            or client.visibility(destination.slug) != destination.visibility
            or client.tip(destination, state.branch) != commit
            or upstream != f"{destination.name}/{state.branch}"):
        raise PublicationError("Publication verification failed. Inspect local and remote state.")
    print(f"Verified: {commit} on {state.branch}, upstream {upstream}; "
          f"{len(verified.changes)} remaining worktree changes.", flush=True)
    for index, (path, status) in enumerate(sorted(verified.changes.items()), 1):
        print(f"  {status} {show_path(path, index)}", flush=True)


def _inventory(state: RepositoryState) -> list[str]:
    """Show all changed paths including ones omitted from Gemini's bounded review."""
    print(f"Repository: {state.repository}\nInitialised: {state.initialised}\n"
          f"Branch: {state.branch}\nHEAD: {state.head or 'unborn'}\nState fingerprint: {state.digest}")
    paths = sorted(state.changes)
    if len(paths) > _MAX_PLAN_FILES:
        raise PublicationError("Changed paths exceed the publication inventory limit.")
    end = monotonic() + 25
    for number, path in enumerate(paths, 1):
        if monotonic() >= end:
            raise PublicationError("Publication inventory reached its screening deadline.")
        _, risk = changed_file(state, path)
        finding = f" [{risk[0]}: {risk[1]}]" if risk else ""
        print(f"  {number}: {state.changes[path]} {show_path(path, number)}{finding}")
    print("Review every selected file locally, including any files omitted or withheld by Gemini. "
          "Ignored untracked files are excluded.")
    return paths


def _read_selection(paths: list[str]) -> tuple[str, ...]:
    """Resolve operator-entered numbers to exact local filenames."""
    value = input("Enter the numbers of the reviewed files to stage (comma separated): ").strip()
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
          f"remote tip {dest.tip or 'empty or to create'}")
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
    if plan.reviews:
        print("Manually review these restricted items in the repository or commit history:")
        for number, path in enumerate(plan.reviews, 1):
            print(f"  {show_path(path, numbers.get(path, number))}")
    if plan.files or plan.reviews:
        if input("Type REVIEWED after checking all selected and restricted items locally: ") != "REVIEWED":
            raise PublicationError("Selected or restricted content was not manually reviewed.")
    print(f"Approval binds Git identity, exact paths and bytes, index, branch, HEAD, destination and visibility.\n"
          f"Type exactly: {plan.challenge}", flush=True)


def _recommend(repository: Path, report_dir: Path) -> None:
    """Run precisely one ADK review and retain its original filtered output."""
    cli = shutil.which("agents-cli", path=f"/usr/bin:/bin:/usr/local/bin:{Path.home() / '.local/bin'}")
    if not cli:
        raise PublicationError("Google Agents CLI is required and was not found.")
    session_id = _request(_SESSION_URL, create=True).get("id")
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
        raise PublicationError("Could not create a fresh local ADK session.")
    print("Requesting one read-only ADK recommendation.", flush=True)
    log = report_dir / "review.log"
    try:
        with log.open("xb") as capture:
            response = subprocess.run(
                [cli, "run", "--url", "http://127.0.0.1:8080", "--mode", "adk",
                 "--app-name", "git_agent", "--session-id", session_id, "--",
                 f"publication\n{repository}"],
                stdin=subprocess.DEVNULL, stdout=capture, stderr=subprocess.STDOUT,
                timeout=125, check=False,
            )
    except subprocess.TimeoutExpired as error:
        raise PublicationError("Read-only recommendation timed out. See the captured report.", 124) from error
    with log.open("rb") as capture:
        output = capture.read(2 * 1024 * 1024 + 1)
    if len(output) > 2 * 1024 * 1024:
        raise PublicationError("Recommendation exceeded its output limit.")
    sys.stdout.flush()
    sys.stdout.buffer.write(output)
    sys.stdout.buffer.flush()
    if response.returncode:
        raise PublicationError("Read-only recommendation failed.", response.returncode)
    session = _request(f"{_SESSION_URL}/{session_id}")
    if session.get("id") != session_id or not completed_review(session, output.decode("utf-8")):
        raise PublicationError("ADK did not deliver a verified inspection report.")


def main() -> int:
    """Run offline planning or require an interactive terminal for publication."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository")
    parser.add_argument("--offline", action="store_true", help="Inspect local planning state without ADK or GitHub")
    parser.add_argument("--push-only", action="store_true", help="Approve and push existing commits without staging")
    parser.add_argument("--report-dir", type=Path)
    args = parser.parse_args()
    try:
        if not args.offline and not sys.stdin.isatty():
            raise PublicationError("Publication approval requires an interactive terminal.")
        state = repository_state(args.repository)
        paths = _inventory(state)
        if args.offline:
            configured = remote_config(state.repository, state.initialised)
            print(f"Next commit number: {next_number(state)}")
            print("Configured remote names: " + (", ".join(sorted(configured)) or "none"))
            print("Offline planning only. No files, destination or write operations were approved.")
            return 0
        if args.report_dir is None or args.report_dir.resolve().is_relative_to(state.repository):
            raise PublicationError("The report directory must be outside the target repository.")
        if not state.head and not paths:
            print("No changes. No initialisation, commit or push needed.")
            return 0
        if not args.push_only:
            _recommend(state.repository, args.report_dir)
        remotes = remote_config(state.repository, state.initialised)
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
                                      name, slug, visibility)
        selection = () if args.push_only or not paths else _read_selection(paths)
        if not selection and not args.push_only and state.head == destination.tip:
            print("No files selected and no outgoing commit. No writes performed.")
            return 0
        description = input("Enter the reviewed commit description without numbering: ").strip() if selection else None
        plan = make_plan(state, destination, selection, description, push_only=args.push_only)
        _report_plan(plan)
        execute(client, plan, input("Approval: "), interactive=sys.stdin.isatty())
    except PublicationError as error:
        print(f"Publication stopped: {error}", file=sys.stderr, flush=True)
        return error.status if 0 < error.status <= 255 else 1
    except (InspectionError, OSError, ValueError, RuntimeError, EOFError):
        print("Publication stopped: a prerequisite or bounded safety check failed. "
              "Review completed steps and current Git state before recovery.", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        print("Publication interrupted. Inspect current Git state before recovery.", file=sys.stderr, flush=True)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
