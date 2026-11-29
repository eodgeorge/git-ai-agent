"""Compute bounded local acceptance fingerprints without archiving ignored files."""

import argparse
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import stat
import sys
from time import monotonic

from .git_tools import (
    InspectionError, _authorise, _discover_worktree, _parent_directory,
    _tracked_paths, _verify_metadata,
)

LOGGER = logging.getLogger(__name__)
MAX_BYTES = 256 * 1024 * 1024
MAX_PATHS = 100_000
_METADATA = (
    "HEAD", "index", "packed-refs", "config", "shallow", "info/exclude",
    "info/attributes", "ORIG_HEAD", "MERGE_HEAD", "CHERRY_PICK_HEAD",
    "REVERT_HEAD", "FETCH_HEAD",
)


def _file_state(root: Path, path: str, deadline: float, budget: int) -> tuple[tuple, int]:
    """Hash regular contents or symlink text, recording absent paths explicitly."""
    if monotonic() >= deadline:
        raise InspectionError("Fingerprint reached its deadline")
    try:
        with _parent_directory(root, path) as (directory, name):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                return ("symlink", os.readlink(name, dir_fd=directory)), 0
            if stat.S_ISDIR(info.st_mode):
                return ("directory", info.st_mode), 0
            if not stat.S_ISREG(info.st_mode):
                raise InspectionError("Fingerprint encountered a special file")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise InspectionError("Fingerprint encountered a special file")
                if before.st_size > budget:
                    raise InspectionError("Fingerprint exceeded its byte limit")
                digest = sha256()
                total = 0
                while block := stream.read(128 * 1024):
                    if monotonic() >= deadline:
                        raise InspectionError("Fingerprint reached its deadline")
                    total += len(block)
                    if total > budget:
                        raise InspectionError("Fingerprint exceeded its byte limit")
                    digest.update(block)
                after = os.fstat(stream.fileno())
                if (before.st_size != total or before.st_mtime_ns != after.st_mtime_ns
                        or before.st_ctime_ns != after.st_ctime_ns):
                    raise InspectionError("File changed during fingerprinting")
                return ("file", before.st_mode, digest.hexdigest()), total
    except FileNotFoundError:
        return ("absent",), 0


def fingerprint(repository: str) -> str:
    """Fingerprint relevant worktree paths, index, HEAD, refs and selected metadata."""
    deadline = monotonic() + 20
    repo = _authorise(repository)
    _verify_metadata(repo, deadline)
    LOGGER.info("Discovering relevant worktree paths")
    tracked = _tracked_paths(repo, deadline)
    worktree = tracked | _discover_worktree(repo, tracked, deadline)
    metadata = repo / ".git"
    refs = set()
    directories = [metadata / "refs"]
    while directories:
        directory = directories.pop()
        if monotonic() >= deadline:
            raise InspectionError("Fingerprint reached its deadline")
        if not directory.exists():
            continue
        with os.scandir(directory) as entries:
            for entry in entries:
                if monotonic() >= deadline:
                    raise InspectionError("Fingerprint reached its deadline")
                if entry.is_dir(follow_symlinks=False):
                    directories.append(Path(entry.path))
                else:
                    refs.add(Path(entry.path).relative_to(metadata).as_posix())
                if len(refs) + len(directories) > MAX_PATHS:
                    raise InspectionError("Fingerprint exceeded its entry limit")

    digest = sha256()
    remaining = MAX_BYTES
    meta_paths = refs | set(_METADATA) | {
        path.name for path in metadata.glob("sharedindex.*")
    }
    if len(worktree) + len(meta_paths) > MAX_PATHS:
        raise InspectionError("Fingerprint exceeded its entry limit")
    LOGGER.info("Hashing %d worktree paths and %d Git metadata paths", len(worktree), len(meta_paths))
    for scope, root, paths in (("worktree", repo, worktree), ("git", metadata, meta_paths)):
        for path in sorted(paths):
            state, size = _file_state(root, path, deadline, remaining)
            remaining -= size
            digest.update(json.dumps((scope, path, state), ensure_ascii=True).encode("ascii") + b"\n")
    return digest.hexdigest()


def main() -> int:
    """Print only the digest to stdout and safe progress to stderr."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        print(fingerprint(args.repository))
    except InspectionError as error:
        LOGGER.error("Fingerprint failed: %s", error)
        return 2
    except (OSError, ValueError, RuntimeError):
        LOGGER.error("Fingerprint failed: repository path or metadata is unsafe or inaccessible")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
