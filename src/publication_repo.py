"""Bounded local repository state and content checks for publication."""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from .fingerprint import fingerprint, _file_state
from .git_tools import (
    GIT, _GIT_ENV, MAX_EVIDENCE, MAX_FILES, InspectionError, _authorise, _discover_worktree,
    _git, _inspect_change, _parts, _read_process, _tracked_paths, _verify_metadata,
    _worktree_file,
)
from .security import filtered_text, has_secret, path_finding, safe_label

MAX_CONTENT = 1024 * 1024
MAX_HISTORY = 256
MAX_HISTORY_OBJECTS = 2048
MAX_HISTORY_BYTES = 16 * 1024 * 1024
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SEQUENCE = re.compile(r"ai-proj:([1-9][0-9]{0,17})-.+")
_HARD = re.compile(
    r"-----BEGIN [^-\n]*PRIVATE KEY-----|\b(?:gh[pousr]_\w{16,}|github_pat_\w{20,}|"
    r"AKIA[A-Z0-9]{16}|ASIA[A-Z0-9]{16}|AIza[\w-]{30,}|xox[baprs]-[\w-]{10,}|"
    r"sk-[\w-]{16,}|ya29\.[\w.-]+|eyJ[\w-]{6,}\.[\w-]{6,}\.[\w-]+)\b|"
    r"\b(?:Bearer|Basic)\s+[\w+/=.-]{8,}|://[^\s/@:]+:[^\s/@]+@",
    re.IGNORECASE,
)
_ASSIGNMENT = re.compile(
    r"""(?im)(?:^|(?<=[{,]))[ \t]*(?:export\s+)?["']?(?:[\w-]*[_-])?"""
    r"""(?:password|passwd|token|secret|api[_-]?key|private[_-]?key|client[_-]?secret|auth)"""
    r"""["']?[ \t]*[:=][ \t]*("[^"\r\n]*"|'[^'\r\n]*'|[^,\r\n]*)"""
)
_PLACEHOLDER = re.compile(
    r"""(?i)(?:\s*|\$\{[A-Z_][A-Z_0-9]*\}|"""
    r"""(?:<)?(?:your[ _-]?(?:api[ _-]?key|token|secret|password)|"""
    r"""replace[ _-]?me|example|placeholder|changeme)(?:>)?)"""
)
_LOCAL_ONLY = {"repositories.local.json", "application_default_credentials.json"}
_GIT_BASE = (
    GIT, "--no-optional-locks", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
    "-c", "core.attributesFile=/dev/null", "-c", "commit.gpgsign=false",
    "-c", "core.autocrlf=false", "-c", "maintenance.auto=false", "-c", "gc.auto=0",
)
_PUBLICATION_ENV = {**_GIT_ENV, "GIT_NO_REPLACE_OBJECTS": "1"}


class PublicationError(Exception):
    """A safe diagnostic with a shell status."""

    def __init__(self, message: str, status: int = 1):
        super().__init__(message)
        self.status = status


def git_read(repo: Path, args: tuple[str, ...], limit: int = 2 * 1024 * 1024) -> bytes:
    """Run a fixed read command supplied by publication code, with bounded output."""
    if not args or args[0] not in {
        "symbolic-ref", "for-each-ref", "log", "merge-base", "rev-list",
        "cat-file", "ls-tree", "diff", "ls-files", "show", "diff-tree", "rev-parse",
    }:
        raise PublicationError("Unsupported publication Git read command.")
    return _read_process([*_GIT_BASE, "--no-replace-objects", "-C", str(repo), *args], limit, 5)


def git_write(repo: Path, args: tuple[str, ...], env: dict[str, str] | None = None) -> None:
    """Run one explicit approved write without hooks or ambient Git configuration."""
    match args:
        case ("init", "--template=", "--initial-branch=main"):
            pass
        case ("remote", "add", "--", name, url):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", name):
                raise PublicationError("Invalid remote name.")
            if not re.fullmatch(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+\.git", url):
                raise PublicationError("Invalid remote URL.")
        case ("add", "--", *paths) if paths:
            for path in paths:
                _parts(path)
        case ("commit", "--no-gpg-sign", "-m", message) if _SEQUENCE.fullmatch(message):
            pass
        case ("push", "--set-upstream", "--", name, refspec):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", name):
                raise PublicationError("Invalid remote name.")
            source, separator, target = refspec.partition(":")
            if not separator or source != target or not source.startswith("refs/heads/"):
                raise PublicationError("Only an explicit branch-to-same-branch push is supported.")
            validate_branch(source.removeprefix("refs/heads/"))
        case _:
            raise PublicationError("Unsupported publication Git command.")
    try:
        result = subprocess.run(
            [*_GIT_BASE, "--no-replace-objects", "-C", str(repo), *args], env=env or _PUBLICATION_ENV,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PublicationError(f"Git {args[0]} did not complete; inspect local state before recovery.") from error
    if result.returncode:
        raise PublicationError(f"Git {args[0]} failed; inspect local state before recovery.", result.returncode)


def validate_branch(branch: str) -> str:
    """Accept a conservative branch syntax for explicit fully qualified refs."""
    if (not _BRANCH.fullmatch(branch) or ".." in branch or branch.endswith((".", "/"))
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))):
        raise PublicationError("Unsupported branch name or detached HEAD.")
    return branch


def oid(value: str) -> str:
    """Validate a Git object ID before it is used as an argument."""
    if not _OID.fullmatch(value):
        raise PublicationError("Invalid Git object ID.")
    return value


def publication_risk(path: str, raw: bytes) -> tuple[str, str] | None:
    """Distinguish hard exclusions from material eligible for informed review."""
    _parts(path)
    name = Path(path).name.lower()
    finding = path_finding(path)
    is_example = name == ".env.example"
    # Only the filename exception applies to templates. Ancestor credential
    # directories retain their hard exclusion.
    if is_example:
        finding = path_finding(str(Path(path).with_name("example.txt")))
    if name in _LOCAL_ONLY or finding == "Potential credential material":
        return "blocked", "Credential or local configuration path"
    if finding:
        return "blocked", finding
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        return "blocked", "Binary or non-UTF-8 content cannot be screened"
    if _HARD.search(path) or _HARD.search(text):
        return "blocked", "Credential signature"
    if (re.search(r"(?mi)^\s*kind\s*:\s*Secret\s*$", text)
            and re.search(r"(?mi)^\s*(?:data|stringData)\s*:", text)):
        return "blocked", "Kubernetes Secret data manifest"
    assignments = [match.group(1).strip().strip("\"' ,;") for match in _ASSIGNMENT.finditer(text)]
    if any(not _PLACEHOLDER.fullmatch(value) for value in assignments):
        return "blocked", "Non-placeholder credential assignment"
    if not path.isprintable():
        return "blocked", "Unsafe filename"
    # Template placeholders have already received the stricter assignment check.
    _, reason = filtered_text(raw)
    if reason or has_secret(path):
        if is_example and assignments and reason and reason.startswith("Possible secret") and not has_secret(path):
            remaining = _ASSIGNMENT.sub("", text)
            if not has_secret(remaining):
                return None
        return "review", reason or "Filename withheld by local filtering"
    return None


def _uninitialised_paths(repo: Path, deadline: float) -> set[str]:
    """Evaluate Git ignores with disposable metadata outside the project."""
    for parent in repo.parents:
        metadata = parent / ".git"
        if os.path.lexists(metadata) and (
            metadata.is_symlink() or not metadata.is_dir()
            or any(os.path.lexists(metadata / item) for item in ("HEAD", "objects", "refs", "commondir"))
        ):
            raise PublicationError("Project is inside another Git worktree.")
    if repo in {Path("/"), Path("/tmp")}:
        raise PublicationError("Project must be separate from the runtime report directory.")
    with TemporaryDirectory(prefix="git-ai-inventory-", dir="/tmp") as temporary:
        scratch = Path(temporary)
        metadata = scratch / "metadata"
        metadata.mkdir()
        (metadata / "HEAD").write_text("ref: refs/heads/main\n")
        (metadata / "objects").mkdir()
        (metadata / "refs").mkdir()
        return _discover_worktree(repo, set(), deadline, ignore_git_dir=metadata)


@dataclass(frozen=True)
class RepositoryState:
    """Local state bound to an approval."""

    repository: Path
    initialised: bool
    branch: str
    head: str | None
    digest: str
    index: tuple
    changes: dict[str, str]
    staged: frozenset[str]


def repository_state(repository: str) -> RepositoryState:
    """Discover every changed path and fingerprint the approval state."""
    end = monotonic() + 20
    repo = _authorise(repository)
    if not os.path.lexists(repo / ".git"):
        paths = _uninitialised_paths(repo, end)
        digest = sha256()
        budget = MAX_HISTORY_BYTES
        for path in sorted(paths):
            state, size = _file_state(repo, path, end, budget)
            budget -= size
            digest.update(json.dumps((path, state), ensure_ascii=True).encode("ascii") + b"\n")
        return RepositoryState(repo, False, "main", None, digest.hexdigest(), ("absent",),
                               dict.fromkeys(sorted(paths), "??"), frozenset())

    _verify_metadata(repo, end)
    if any(os.path.lexists(repo / ".git" / path) for path in ("shallow", "info/grafts")):
        raise PublicationError("Shallow or grafted history cannot be published by this workflow.")
    branch = validate_branch(git_read(repo, ("symbolic-ref", "--quiet", "--short", "HEAD"), 512).decode().strip())
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"):
        if os.path.lexists(repo / ".git" / name):
            raise PublicationError("Finish the in-progress Git operation before publication.")
    ref = f"refs/heads/{branch}"
    heads = git_read(repo, ("for-each-ref", "--format=%(refname) %(objectname)", ref))
    head = next((oid(object_id) for name, object_id in (
        line.split() for line in heads.decode().splitlines()
    ) if name == ref), None)
    tracked = _tracked_paths(repo, end)
    untracked = _discover_worktree(repo, tracked, end)
    raw = _git(repo, "status", deadline=end).split(b"\0")
    changes = dict.fromkeys(sorted(untracked), "??")
    for record in filter(None, raw[1:]):
        path = os.fsdecode(record[3:])
        _parts(path)
        status = record[:2].decode("ascii")
        if status in {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}:
            raise PublicationError("Resolve unmerged index entries first.")
        changes[path] = status
    staged = frozenset(path for path, status in changes.items() if status[0] not in " ?")
    index, _ = _file_state(repo / ".git", "index", end, MAX_HISTORY_BYTES)
    return RepositoryState(repo, True, branch, head, fingerprint(repository), index, changes, staged)


def inspection_for_publication(repository: str) -> dict:
    """Return the existing filtered Git review or a bounded pre-init inventory."""
    try:
        repo = _authorise(repository)
        if os.path.lexists(repo / ".git"):
            from .git_tools import git_status
            return git_status(repository)
        end = monotonic() + 20
        paths = sorted(_uninitialised_paths(repo, end))
        changes = []
        remaining = MAX_EVIDENCE
        for number, path in enumerate(paths[:MAX_FILES], 1):
            if monotonic() >= end:
                break
            item = _inspect_change(repo, "??", path, number, end)
            remaining -= len(json.dumps(item))
            if remaining < 0:
                break
            changes.append(item)
        return {"success": True, "branch": "main", "initialised": False, "changes": changes,
                "change_count": len(paths), "limitations": [
                    "No Git repository exists. Initialisation requires human approval.",
                    f"{len(paths) - len(changes)} paths omitted from model review.",
                    "Local credential checks are heuristic.",
                ]}
    except (OSError, InspectionError, PublicationError, RuntimeError, ValueError):
        return {"success": False, "error": "Local publication inventory failed or is not authorised."}


def next_number(state: RepositoryState) -> int:
    """Calculate the next sequence from the current branch's subjects only."""
    if not state.head:
        return 1
    subjects = git_read(state.repository, ("log", "--format=%s", state.head, "--")).decode("utf-8", "replace")
    highest = max((int(match[1]) for line in subjects.splitlines()
                   if (match := _SEQUENCE.fullmatch(line))), default=0)
    if highest >= 10**18 - 1:
        raise PublicationError("Commit numbering limit reached.")
    return highest + 1


def changed_file(state: RepositoryState, path: str) -> tuple[str | None, tuple[str, str] | None]:
    """Fingerprint the exact bytes proposed for staging, or an explicit deletion."""
    status = state.changes[path]
    try:
        raw = _worktree_file(state.repository, path, read=True, size_limit=MAX_CONTENT)
    except FileNotFoundError:
        if "D" in status:
            return None, None
        return None, ("blocked", "Path is absent")
    except (OSError, InspectionError):
        return None, ("blocked", "File is oversized, unsafe or inaccessible")
    return sha256(raw).hexdigest(), publication_risk(path, raw)


def show_path(path: str, number: int) -> str:
    """Render local plan names without exposing unsafe filename text."""
    label = safe_label(path, number)
    scope, _, _ = path.partition("/")
    if label != path and scope in {"evidence", "reports"}:
        return f"{scope}/{label}"
    return label
