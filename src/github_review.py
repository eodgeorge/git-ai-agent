"""Collect bounded, filtered evidence from immutable public GitHub objects."""

from base64 import b64decode
from hashlib import sha1
import json
import re
from time import monotonic
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .git_tools import MAX_EVIDENCE, MAX_FILE, MAX_FILES, _parts
from .publication_repo import validate_branch
from .security import filtered_text, has_secret, path_finding, safe_label

_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")
_SHA = re.compile(r"[0-9a-f]{40}")
MAX_DOWNLOAD = 4 * 1024 * 1024
MAX_ENTRIES = 10_000
MAX_EXCERPTS = 8


def valid_repository(value: str) -> bool:
    """Accept only a public GitHub repository identifier, with no URL or credentials."""
    return bool(_REPOSITORY.fullmatch(value)) and not value.lower().endswith(".git") and not has_secret(value)


def _sha(value: object) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError("Invalid GitHub object ID.")
    return value


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Keep all reads on the fixed GitHub API origin."""
        return None


class PublicGitHub:
    """Use anonymous GET requests with a shared deadline and download cap."""

    def __init__(self, repository: str) -> None:
        if not valid_repository(repository):
            raise ValueError("Invalid reviewed repository.")
        self.repository = repository
        self.deadline = monotonic() + 20
        self.remaining = MAX_DOWNLOAD
        self.opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _get(self, endpoint: str, limit: int) -> dict:
        timeout = min(4, self.deadline - monotonic())
        if timeout <= 0 or self.remaining <= 0:
            raise ValueError("GitHub review download limit reached.")
        request = Request(f"https://api.github.com/repos/{self.repository}{endpoint}", headers={
            "Accept": "application/vnd.github+json", "User-Agent": "ai-proj-git-ai-agent",
        })
        cap = min(limit, self.remaining)
        data = bytearray()
        with self.opener.open(request, timeout=timeout) as response:
            while True:
                if monotonic() >= self.deadline:
                    raise ValueError("GitHub review download deadline reached.")
                block = response.read1(min(16_384, cap + 1 - len(data)))
                if not block:
                    break
                data.extend(block)
                if len(data) > cap:
                    raise ValueError("GitHub review download limit reached.")
        self.remaining -= len(data)
        payload = json.loads(data)
        if not isinstance(payload, dict):
            raise ValueError("Invalid GitHub response.")
        return payload

    def verify_repository(self) -> None:
        """Fail closed if the configured name resolves to a different or non-public repo."""
        data = self._get("", 65_536)
        name = data.get("full_name")
        if (not isinstance(name, str) or name.lower() != self.repository.lower()
                or data.get("private") is not False or data.get("visibility") != "public"):
            raise ValueError("GitHub repository identity or visibility did not match.")

    def resolve(self, branch: str) -> tuple[str, str]:
        """Resolve a branch once to a commit ID and its tree ID."""
        data = self._get(f"/branches/{quote(validate_branch(branch), safe='')}", 65_536)
        if data.get("name") != branch:
            raise ValueError("GitHub returned a different branch.")
        commit = data["commit"]
        return _sha(commit["sha"]), _sha(commit["commit"]["tree"]["sha"])

    def merge_base(self, base: str, head: str) -> tuple[str, str]:
        """Resolve the common ancestor of the exact commits from GitHub."""
        data = self._get(f"/compare/{_sha(base)}...{_sha(head)}?per_page=1", 1024 * 1024)
        try:
            if _sha(data["base_commit"]["sha"]) != base:
                raise ValueError("GitHub comparison returned a different base.")
            ancestor = data["merge_base_commit"]
            return _sha(ancestor["sha"]), _sha(ancestor["commit"]["tree"]["sha"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("GitHub could not verify the merge-base.") from error

    def tree(self, tree_id: str) -> dict[str, tuple[str, str, int | None]]:
        """Read complete bounded tree metadata without following links or submodules."""
        data = self._get(f"/git/trees/{_sha(tree_id)}?recursive=1", 2 * 1024 * 1024)
        entries = data.get("tree")
        if (data.get("sha") != tree_id or data.get("truncated") is not False
                or not isinstance(entries, list) or len(entries) > MAX_ENTRIES):
            raise ValueError("GitHub tree could not be reviewed within limits.")
        files = {}
        seen = set()
        for entry in entries:
            path, mode, kind = entry["path"], entry["mode"], entry["type"]
            _parts(path)
            if path in seen or len(path) > 4096 or (mode, kind) not in {
                ("040000", "tree"), ("100644", "blob"), ("100755", "blob"),
                ("120000", "blob"), ("160000", "commit"),
            }:
                raise ValueError("Invalid GitHub tree entry.")
            seen.add(path)
            if kind == "tree":
                continue
            size = entry.get("size")
            if kind == "blob" and (type(size) is not int or size < 0):
                raise ValueError("Invalid GitHub blob size.")
            files[path] = (mode, _sha(entry["sha"]), size)
        return files

    def excerpt(self, entry: tuple[str, str, int | None]) -> tuple[str | None, str | None]:
        """Verify the bytes of one bounded regular blob before filtering it."""
        mode, digest, size = entry
        if mode not in {"100644", "100755"} or size is None or size > MAX_FILE:
            return None, "Unsupported or oversized blob withheld"
        blob = self._get(f"/git/blobs/{digest}", 2 * MAX_FILE + 1024)
        if blob.get("sha") != digest or blob.get("size") != size or blob.get("encoding") != "base64":
            raise ValueError("GitHub blob metadata did not match.")
        raw = b64decode("".join(blob["content"].split()), validate=True)
        if len(raw) != size or sha1(f"blob {size}\0".encode() + raw).hexdigest() != digest:
            raise ValueError("GitHub blob contents did not match.")
        return filtered_text(raw)


def compare(repository: str, base: str, head: str) -> tuple[dict, dict[str, str]]:
    """Report the committed changes from the verified merge-base to the pinned head."""
    client = PublicGitHub(repository)
    client.verify_repository()
    base_sha, base_tree = client.resolve(base)
    head_sha, head_tree = client.resolve(head)
    merge_sha, merge_tree = client.merge_base(base_sha, head_sha)
    for commit, tree in ((base_sha, base_tree), (head_sha, head_tree)):
        if merge_sha == commit and merge_tree != tree:
            raise ValueError("GitHub returned inconsistent merge-base tree metadata.")
    before, after = ({}, {}) if merge_tree == head_tree else (client.tree(merge_tree), client.tree(head_tree))
    changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
    changes = []
    remaining = MAX_EVIDENCE
    excerpts = 0
    for number, path in enumerate(changed[:MAX_FILES], 1):
        label = safe_label(path, number)
        status = "added" if path not in before else "removed" if path not in after else "modified"
        item = {"path": label, "status": status, "recommendation": "review"}
        finding = path_finding(path)
        if finding or label != path:
            item["findings"] = [finding or "Filename withheld by local filtering"]
        elif excerpts < MAX_EXCERPTS:
            excerpts += 1
            evidence = {}
            for side, tree in (("merge_base", before), ("head", after)):
                if path in tree:
                    excerpt, reason = client.excerpt(tree[path])
                    if reason:
                        item["findings"] = [reason]
                        break
                    if excerpt:
                        evidence[side] = excerpt[:2048]
            else:
                if evidence:
                    item["evidence"] = evidence
        else:
            item["findings"] = ["Blob excerpts omitted due to inspection limits"]
        remaining -= len(json.dumps(item))
        if remaining < 0:
            break
        changes.append(item)
    refs = {"base": safe_label(base, 0), "base_sha": base_sha,
            "merge_base_sha": merge_sha, "head": safe_label(head, 0), "head_sha": head_sha}
    comparison = {key: value[:12] if key.endswith("_sha") else value for key, value in refs.items()}
    evidence = {"success": True, "branch": refs["head"], "comparison": comparison, "changes": changes,
                "change_count": len(changed), "limitations": [
                    "Comparison of the merge-base against the feature head. No index or working-tree changes were inspected.",
                    "Blob excerpts are bounded and locally filtered. Credential detection is heuristic.",
                    f"{len(changed) - len(changes)} changed paths omitted due to inspection limits.",
                ]}
    return evidence, refs
