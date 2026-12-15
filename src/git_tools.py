"""Read-only Git inspection for explicitly authorised local repositories."""

from collections.abc import Iterator
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import stat
import subprocess
from tempfile import TemporaryFile
from typing import BinaryIO
from time import monotonic
from typing import Any

from .security import filtered_text, has_secret, path_finding, safe_label

LOGGER = logging.getLogger(__name__)
CONFIG = Path(__file__).resolve().parents[1] / "repositories.local.json"
GIT = "/usr/bin/git"
MAX_FILES = 24
MAX_STATUS = 64 * 1024
MAX_FILE = 32 * 1024
MAX_DIFF = 12 * 1024
MAX_EVIDENCE = 48 * 1024
MAX_WORKTREE_ENTRIES = 100_000
MAX_DISCOVERY_BYTES = 2 * 1024 * 1024
MAX_METADATA_ENTRIES = 100_000
_GIT_ENV = {
    "PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
    "GIT_ATTR_NOSYSTEM": "1", "GIT_PAGER": "",
}
_CONFIG_KEY = re.compile(
    rb"(?:core\.(?:repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|"
    rb"symlinks|autocrlf|eol|safecrlf|precomposeunicode|checkstat|trustctime|"
    rb"protectntfs|protecthfs|abbrev)|"
    rb"(?:remote|branch)\.[^\n]+\.(?:url|pushurl|fetch|remote|merge|pushremote)|"
    rb"user\.(?:name|email|signingkey)|init\.defaultbranch|"
    rb"commit\.gpgsign|pull\.(?:rebase|ff)|push\.default|receive\.denynonfastforwards)"
)
_VSCODE_MERGE_BASE = re.compile(rb"branch\.(.+)\.vscode-merge-base")
_UNSAFE_REF_BYTES = re.compile(rb"[\x00-\x20\x7f~^:?*\[\\]")
_COMMANDS = {
    "root": ("rev-parse", "--show-toplevel"),
    "status": ("status", "--porcelain=v1", "-z", "--branch", "--no-ahead-behind",
               "--no-renames", "--untracked-files=no", "--ignore-submodules=all"),
    "config": ("config", "--no-includes", "--null"),
    "ignore": ("check-ignore", "--no-index", "-z", "--stdin"),
    "tracked": ("ls-files", "--cached", "-z"),
    "tracked_ignored": ("ls-files", "--cached", "--ignored", "--exclude-standard", "-z"),
    "diff": ("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
             "--no-color", "--ignore-submodules=all", "--no-relative", "--"),
}


class InspectionError(Exception):
    """An inspection failure with a safe diagnostic for the caller."""


class UnsupportedGitConfig(InspectionError):
    """Expose a bounded key label to local operators and keep inspection errors generic."""

    def __init__(self, key: bytes) -> None:
        super().__init__("Repository has unsupported Git configuration")
        self.key_label = "[withheld key]"
        if re.fullmatch(rb"[A-Za-z0-9_./-]{1,96}", key):
            label = key.decode("ascii")
            if not has_secret(label):
                self.key_label = label


def _vscode_merge_base_key(key: bytes) -> bool:
    """Accept the exact editor metadata key for a literal valid Git branch name."""
    match = _VSCODE_MERGE_BASE.fullmatch(key)
    if not match:
        return False
    branch = match[1]
    return (
        branch not in {b"@", b"HEAD"}
        and not branch.startswith(b"-")
        and not branch.endswith(b".")
        and b".." not in branch
        and b"@{" not in branch
        and not _UNSAFE_REF_BYTES.search(branch)
        and all(part and not part.startswith(b".") and not part.endswith(b".lock")
                for part in branch.split(b"/"))
    )


def _canonical_path(value: str) -> Path:
    """Require an absolute canonical path without traversal or symlink aliases."""
    if not isinstance(value, str) or not value or len(value) > 4096 or not value.isprintable():
        raise InspectionError("Invalid repository path")
    path = Path(value)
    if (
        not path.is_absolute() or ".." in path.parts or str(path) != value
        or path.resolve(strict=True) != path or not path.is_dir()
    ):
        raise InspectionError("Expected an absolute canonical repository directory")
    return path


def _authorise(value: str) -> Path:
    """Read the trusted allowlist before touching the requested repository."""
    try:
        with CONFIG.open("rb") as config:
            raw = config.read(16385)
        if len(raw) > 16384:
            raise ValueError
        allowed = json.loads(raw)
        if not isinstance(allowed, list) or not all(isinstance(item, str) for item in allowed):
            raise ValueError
    except (OSError, ValueError) as error:
        raise InspectionError("Local repository allowlist is missing or invalid") from error
    if value not in allowed:
        raise InspectionError("Repository path is not authorised")
    return _canonical_path(value)


def _parts(path: str) -> tuple[str, ...]:
    """Validate a literal, repository-relative filename obtained from Git."""
    parts = PurePosixPath(path).parts
    if (
        not parts or PurePosixPath(path).is_absolute()
        or any(part.lower() in {".", "..", ".git"} for part in parts)
        or "/".join(parts) != path or "\x00" in path
    ):
        raise InspectionError("Unsafe repository-relative path")
    return parts


def _read_process(
    argv: list[str], limit: int, timeout: float, *, input_data: bytes | None = None,
) -> bytes:
    """Read a bounded pipe and kill Git on timeout or overflow."""
    deadline = monotonic() + timeout
    if timeout <= 0:
        raise InspectionError("Inspection deadline reached before Git command")
    if input_data is None:
        return _read_git_pipe(argv, limit, deadline, subprocess.DEVNULL)
    with TemporaryFile() as input_file:
        input_file.write(input_data)
        input_file.seek(0)
        return _read_git_pipe(argv, limit, deadline, input_file, allow_no_matches=True)


def _read_git_pipe(argv: list[str], limit: int, deadline: float, stdin: BinaryIO | int,
                   *, allow_no_matches: bool = False, env: dict[str, str] | None = None) -> bytes:
    """Drain Git's bounded stdout without risking a duplex pipe deadlock."""
    output = bytearray()
    with subprocess.Popen(
        argv, cwd="/", env=_GIT_ENV if env is None else env, stdin=stdin,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise InspectionError("Git command timed out")
                    block = os.read(process.stdout.fileno(), min(8192, limit + 1 - len(output)))
                    if not block:
                        break
                    output.extend(block)
                    if len(output) > limit:
                        raise InspectionError("Git output exceeded its limit and was discarded")
            if process.wait(timeout=max(0, deadline - monotonic())) not in (
                (0, 1) if allow_no_matches else (0,)
            ):
                raise InspectionError("Git command failed")
        except subprocess.TimeoutExpired as error:
            raise InspectionError("Git command timed out") from error
        finally:
            if process.poll() is None:
                process.kill()
    return bytes(output)


def _git(
    repo: Path, operation: str, *, path: str | None = None, staged: bool = False,
    deadline: float | None = None, paths: tuple[str, ...] = (),
    ignore_git_dir: Path | None = None,
) -> bytes:
    """Run one of the fixed read-only Git operations with literal path handling."""
    if operation not in _COMMANDS or (operation == "diff") != (path is not None):
        raise InspectionError("Unsupported Git operation")
    if ignore_git_dir is not None and operation != "ignore":
        raise InspectionError("Unsupported Git directory override")
    args = list(_COMMANDS[operation])
    command = [GIT, "--no-optional-locks", "--literal-pathspecs", "-c",
               "core.fsmonitor=false", "-c", "core.untrackedCache=false",
               "-c", "core.attributesFile=/dev/null", "-c", "core.bigFileThreshold=32k"]
    limit = MAX_STATUS
    input_data = None
    if operation == "ignore":
        for candidate in paths:
            _parts(candidate.removesuffix("/"))
        # check-ignore rejects literal pathspec mode. Prefix inputs to prevent
        # interpreting a filename that starts with ':' as pathspec magic.
        command.remove("--literal-pathspecs")
        input_data = b"".join(b"./" + os.fsencode(candidate) + b"\0" for candidate in paths)
        if not input_data or len(input_data) > MAX_DISCOVERY_BYTES:
            raise InspectionError("Git ignore query exceeded its input limit")
        limit = len(input_data)
    elif paths:
        raise InspectionError("Unsupported Git arguments")
    if operation in {"tracked", "tracked_ignored"}:
        limit = MAX_DISCOVERY_BYTES
    if operation == "config":
        args.extend(("--file", str(repo / ".git" / "config"), "--list"))
    elif ignore_git_dir is not None:
        command.extend(("-C", str(repo), "--git-dir", str(ignore_git_dir), "--work-tree", str(repo)))
    else:
        command.extend(("-C", str(repo)))
    if path is not None:
        _parts(path)
        if staged:
            args.insert(1, "--cached")
        args.append(path)
        limit = MAX_DIFF
    timeout = min(5.0, deadline - monotonic()) if deadline is not None else 5.0
    if input_data is not None:
        return _read_process(command + args, limit, timeout, input_data=input_data)
    return _read_process(command + args, limit, timeout)


def _verify_metadata(repo: Path, deadline: float) -> None:
    """Reject redirected Git metadata and configuration that can invoke helpers."""
    metadata = repo / ".git"
    if not stat.S_ISDIR(metadata.lstat().st_mode):
        raise InspectionError("Expected a standalone .git directory")
    count = 0
    directories = [metadata]
    while directories:
        with os.scandir(directories.pop()) as entries:
            for entry in entries:
                count += 1
                if monotonic() >= deadline:
                    raise InspectionError("Git metadata safety check reached its deadline")
                if count > MAX_METADATA_ENTRIES:
                    raise InspectionError("Git metadata safety check exceeded its entry limit")
                entry_path = Path(entry.path)
                if entry_path.relative_to(metadata).as_posix().lower() in {
                    "commondir", "objects/info/alternates", "objects/info/http-alternates",
                }:
                    raise InspectionError("Redirected Git metadata is unsupported")
                if entry.is_dir(follow_symlinks=False):
                    directories.append(entry_path)
                elif not entry.is_file(follow_symlinks=False):
                    raise InspectionError("Symlink or special file in Git metadata")
    for record in _git(repo, "config", deadline=deadline).split(b"\0"):
        key = record.partition(b"\n")[0]
        # Git does not interpret vscode-merge-base. Leave its opaque value to VS Code.
        if record and not (_CONFIG_KEY.fullmatch(key) or _vscode_merge_base_key(key)):
            raise UnsupportedGitConfig(key)
    root = _git(repo, "root", deadline=deadline)
    if root != os.fsencode(repo) + b"\n":
        raise InspectionError("Requested directory is not the Git root")


def _tracked_paths(repo: Path, deadline: float) -> set[str]:
    """Read the bounded index pathname inventory without walking the worktree."""
    tracked = {os.fsdecode(path) for path in _git(repo, "tracked", deadline=deadline).split(b"\0") if path}
    for path in tracked:
        _parts(path)
    return tracked


def _verify_tracked_ancestors(repo: Path, tracked: set[str], deadline: float) -> None:
    """Check the tracked paths inside pruned directories without listing siblings."""
    checked = {repo}
    for path in sorted(tracked):
        if monotonic() >= deadline:
            raise InspectionError("Tracked path safety check reached its deadline")
        current = repo
        for part in _parts(path):
            current /= part
            if current in checked:
                continue
            try:
                if not stat.S_ISDIR(current.lstat().st_mode):
                    break
            except FileNotFoundError:
                break
            if os.path.lexists(current / ".git"):
                raise InspectionError("Nested Git metadata is unsupported")
            checked.add(current)
            if len(checked) > MAX_WORKTREE_ENTRIES:
                raise InspectionError("Tracked path safety check exceeded its entry limit")


def _discover_worktree(
    repo: Path, tracked: set[str], deadline: float, *, ignore_git_dir: Path | None = None,
) -> set[str]:
    """Discover untracked paths using Git ignore rules before descending directories.

    Git status runs with untracked traversal disabled. Ignored directories are
    inspected only along indexed paths, and worktree symlinks are never followed.
    """
    _verify_tracked_ancestors(repo, tracked, deadline)
    untracked: set[str] = set()
    directories = [""]
    count = 0
    while directories:
        candidates: list[str] = []
        for directory in directories:
            if monotonic() >= deadline:
                raise InspectionError("Worktree discovery reached its deadline")
            parts = _parts(directory) if directory else ()
            with _open_directory(repo, parts) as descriptor, os.scandir(descriptor) as entries:
                for entry in entries:
                    count += 1
                    if monotonic() >= deadline:
                        raise InspectionError("Worktree discovery reached its deadline")
                    if count > MAX_WORKTREE_ENTRIES:
                        raise InspectionError("Worktree discovery exceeded its entry limit")
                    if entry.name.lower() == ".git":
                        if directory or entry.name != ".git" or ignore_git_dir is not None:
                            raise InspectionError("Nested Git metadata is unsupported")
                        continue
                    path = f"{directory}/{entry.name}" if directory else entry.name
                    if entry.is_dir(follow_symlinks=False):
                        candidates.append(path + "/")
                    elif path not in tracked:
                        candidates.append(path)
        directories = []
        for offset in range(0, len(candidates), 128):
            batch = tuple(candidates[offset:offset + 128])
            ignored = {os.fsdecode(path).removeprefix("./") for path in _git(
                repo, "ignore", paths=batch, deadline=deadline, ignore_git_dir=ignore_git_dir,
            ).split(b"\0") if path}
            for path in batch:
                if path in ignored:
                    continue
                if path.endswith("/"):
                    directories.append(path[:-1])
                else:
                    untracked.add(path)
    return untracked


@contextmanager
def _open_directory(repo: Path, parts: tuple[str, ...]) -> Iterator[int]:
    """Open a validated directory chain without following symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(repo, flags)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


@contextmanager
def _parent_directory(repo: Path, path: str) -> Iterator[tuple[int, str]]:
    """Open the parent of a validated repository-relative filename."""
    parts = _parts(path)
    with _open_directory(repo, parts[:-1]) as directory:
        yield directory, parts[-1]


def _worktree_file(repo: Path, path: str, *, read: bool, size_limit: int = MAX_FILE) -> bytes:
    """Inspect a bounded regular file without following symlinks."""
    with _parent_directory(repo, path) as (directory, name):
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise InspectionError("Symlink, directory or special file was skipped")
        if info.st_size > size_limit:
            raise InspectionError("File exceeded its size limit")
        if not read:
            return b""
        descriptor = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > size_limit:
                raise InspectionError("File type or size is outside inspection limits")
            content = stream.read(size_limit + 1)
            if len(content) > size_limit:
                raise InspectionError("File exceeded its size limit")
            return content


def _inspect_change(
    repo: Path, status: str, path: str, number: int, deadline: float,
) -> dict[str, Any]:
    """Build the filtered evidence and initial guidance for one status entry."""
    label = safe_label(path, number)
    filename_withheld = label != path
    scope = path.split("/", 1)[0]
    publication_material = scope in {"evidence", "reports"} and "/" in path
    if filename_withheld and publication_material:
        label = f"{scope}/{label}"
    item: dict[str, Any] = {"path": label, "status": status, "recommendation": "review"}
    finding = path_finding(path)
    if finding or (filename_withheld and not publication_material):
        item.update(recommendation="exclude" if status == "??" and not publication_material else "review",
                    findings=[finding or "Filename withheld by local filtering"])
        return item

    findings = ["Filename and excerpt withheld by local filtering"] if filename_withheld else []
    if status in {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}:
        return {**item, "findings": ["Unmerged path. Resolve the conflict manually"]}
    excerpts: dict[str, str] = {}
    try:
        if status == "??":
            candidates = [("untracked", _worktree_file(repo, path, read=True))]
        else:
            try:
                _worktree_file(repo, path, read=False)
            except FileNotFoundError:
                if "D" not in status:
                    raise
            candidates = []
            for index, source in enumerate(("staged", "unstaged")):
                if status[index] != " ":
                    try:
                        data = _git(repo, "diff", path=path, staged=index == 0, deadline=deadline)
                    except InspectionError as error:
                        findings.append(f"{source}: {error}")
                    else:
                        candidates.append((source, data))
        for source, data in candidates:
            if any(line.startswith(b"Binary files ") for line in data.splitlines()):
                findings.append(f"{source}: Binary diff withheld")
                continue
            if source != "untracked" and re.search(
                rb"(?m)^(?:(?:old|new|new file|deleted file) mode |index .* )(?:120000|160000)$",
                data,
            ):
                findings.append(f"{source}: Symlink or submodule diff withheld")
                continue
            excerpt, reason = filtered_text(data, path=path, diff=source != "untracked")
            if reason:
                findings.append(f"{source}: {reason}")
            elif excerpt and not filename_withheld:
                excerpts[source] = excerpt
        if not excerpts and not findings:
            findings.append("No textual diff available")
    except InspectionError as error:
        findings.append(str(error))
    except OSError:
        findings.append("File was inaccessible or its path was unsafe")

    if findings:
        item["findings"] = findings
        if any("secret" in finding for finding in findings):
            excerpts.clear()
            if status == "??":
                item["recommendation"] = "exclude"
    if excerpts:
        item["evidence"] = excerpts
        if not findings:
            item["recommendation"] = "already staged" if status[1] == " " else "stage candidate"
    return item


def _tracked_findings(repo: Path, tracked: set[str], deadline: float, limits: list[str]) -> list[dict[str, str]]:
    """Flag risky tracked names and tracked paths matching ignore rules."""
    findings = {path: reason for path in sorted(tracked) if (reason := path_finding(path))}
    try:
        for path in _git(repo, "tracked_ignored", deadline=deadline).split(b"\0"):
            if path:
                findings.setdefault(os.fsdecode(path), "Tracked path matches an ignore rule")
    except InspectionError as error:
        limits.append(f"Tracked ignore check: {error}")
    if len(findings) > MAX_FILES:
        limits.append("Additional tracked path findings omitted")
    return [
        {"path": safe_label(path, number), "reason": reason}
        for number, (path, reason) in enumerate(list(findings.items())[:MAX_FILES], 1)
    ]


def git_status(repo_path: str) -> dict[str, Any]:
    """Inspect one authorised root and return bounded, filtered change evidence."""
    deadline = monotonic() + 20
    try:
        repo = _authorise(repo_path)
        _verify_metadata(repo, deadline)
        LOGGER.info("Checking tracked paths and discovering non-ignored changes")
        tracked = _tracked_paths(repo, deadline)
        untracked = _discover_worktree(repo, tracked, deadline)
        records = _git(repo, "status", deadline=deadline).rstrip(b"\0").split(b"\0")
        if not records[0].startswith(b"## "):
            raise InspectionError("Unexpected Git status format")
        pending = records[1:] + [
            b"?? " + os.fsencode(path) for path in sorted(untracked, key=os.fsencode)
        ]
        # Reserve one early slot per publication directory before applying caps.
        publication = [
            match for prefix in (b"evidence/", b"reports/")
            if (match := next((entry for entry in pending if entry[3:].startswith(prefix)), None))
        ]
        pending = publication + [entry for entry in pending if entry not in publication]
        changes = []
        remaining = MAX_EVIDENCE
        for number, record in enumerate(pending[:MAX_FILES], 1):
            if monotonic() >= deadline:
                break
            if len(record) < 4 or record[2:3] != b" " or not re.fullmatch(rb"[ MADTUC?]{2}", record[:2]):
                raise InspectionError("Unexpected Git change status")
            path = os.fsdecode(record[3:])
            _parts(path)
            item = _inspect_change(repo, record[:2].decode("ascii"), path, number, deadline)
            size = len(json.dumps(item))
            if size > remaining:
                break
            remaining -= size
            changes.append(item)
        LOGGER.info("Repository inspection completed with %d change records", len(changes))
        limits = [
            "Ignored untracked files and submodule contents are omitted",
            "Credential detection is heuristic and cannot establish publication safety",
            "Git status and evidence are a best-effort view of a live working tree",
        ]
        if len(changes) < len(pending):
            limits.append(f"{len(pending) - len(changes)} changes omitted due to inspection limits")
        tracked_findings = _tracked_findings(repo, tracked, deadline, limits)
        branch = os.fsdecode(records[0][3:]).removeprefix("No commits yet on ")
        branch, _, upstream = branch.partition("...")
        return {
            "success": True, "branch": safe_label(branch, 0),
            "upstream": safe_label(upstream, 0) if upstream else None,
            "changes": changes, "change_count": len(pending),
            "tracked_findings": tracked_findings, "limitations": limits,
        }
    except InspectionError as error:
        LOGGER.warning("Repository inspection failed: %s", error)
        return {"success": False, "error": str(error)}
    except (OSError, RuntimeError, ValueError):
        LOGGER.warning("Repository inspection failed")
        return {"success": False, "error": "Repository or Git metadata is inaccessible"}
