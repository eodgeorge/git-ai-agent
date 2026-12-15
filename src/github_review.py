"""Collect bounded, filtered evidence from immutable public GitHub objects."""

from base64 import b64decode
from difflib import unified_diff
from hashlib import sha1
import json
import os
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
MAX_EVIDENCE_BYTES = MAX_EVIDENCE
DEFAULT_REVIEW_FILES = 8
MAX_REVIEW_FILES = min(24, MAX_FILES)
DEFAULT_EXCERPT_CHARS = 2048
MAX_EXCERPT_CHARS = min(8192, MAX_EVIDENCE_BYTES)


class DownloadDeadline(ValueError):
    """The shared GitHub time budget expired."""


class DownloadLimit(ValueError):
    """An individual or aggregate byte cap was reached."""


class EvidenceFilterError(ValueError):
    """Local evidence screening failed, as distinct from normal withholding."""


def _filter_evidence(raw: bytes, **options):
    try:
        return filtered_text(raw, **options)
    except Exception:
        raise EvidenceFilterError("Evidence screening failed.") from None


def _review_limit(name: str, default: int, ceiling: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        value = default
    return max(1, min(value, max(1, ceiling)))


def _review_limits() -> tuple[int, int]:
    """Return effective file and excerpt caps bounded by the aggregate budget."""
    file_ceiling = min(MAX_REVIEW_FILES, MAX_FILES)
    char_ceiling = min(MAX_EXCERPT_CHARS, MAX_EVIDENCE_BYTES)
    return (
        _review_limit("GIT_AI_REVIEW_MAX_FILES", DEFAULT_REVIEW_FILES, file_ceiling),
        _review_limit("GIT_AI_REVIEW_MAX_EXCERPT_CHARS", DEFAULT_EXCERPT_CHARS, char_ceiling),
    )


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
        if timeout <= 0:
            raise DownloadDeadline("GitHub review download deadline reached.")
        if self.remaining <= 0:
            raise DownloadLimit("GitHub review download limit reached.")
        request = Request(f"https://api.github.com/repos/{self.repository}{endpoint}", headers={
            "Accept": "application/vnd.github+json", "User-Agent": "ai-proj-git-ai-agent",
        })
        cap = min(limit, self.remaining)
        data = bytearray()
        with self.opener.open(request, timeout=timeout) as response:
            while True:
                if monotonic() >= self.deadline:
                    raise DownloadDeadline("GitHub review download deadline reached.")
                block = response.read1(min(16_384, cap + 1 - len(data)))
                if not block:
                    break
                data.extend(block)
                if len(data) > cap:
                    raise DownloadLimit("GitHub review download limit reached.")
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

    def excerpt(self, entry: tuple[str, str, int | None], *, path: str = "") -> tuple[str | None, str | None]:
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
        return _filter_evidence(raw, path=path)


def _is_readable_entry(entry: tuple[str, str, int | None]) -> bool:
    mode, _, size = entry
    return mode in {"100644", "100755"} and size is not None and size <= MAX_FILE


def _selection_priority(path: str, before: dict, after: dict) -> tuple[int, str]:
    """Prioritise regular readable changed files (added, modified, deleted), then sensitive findings."""
    finding = path_finding(path)
    present = [tree[path] for tree in (before, after) if path in tree]
    readable = bool(present) and all(_is_readable_entry(entry) for entry in present)
    if finding is None and safe_label(path, 1) == path and readable:
        return (0, path)
    if finding == "Potential credential material" or safe_label(path, 1) != path:
        return (1, path)
    return (2, path)


def _unified_diff_text(label: str, before_text: str, after_text: str) -> str:
    """Build a bounded-context unified diff for a modified text file."""
    diff_lines = unified_diff(
        before_text.splitlines(keepends=True),
        after_text.splitlines(keepends=True),
        fromfile=f"merge_base/{label}",
        tofile=f"head/{label}",
        n=3,
    )
    return "".join(
        line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n"
        for line in diff_lines
    )


def _bounded_excerpt(text: str, limit: int) -> tuple[str, bool]:
    return text[:limit], len(text) > limit


def _diff_excerpt(diff: str, limit: int) -> tuple[str, bool]:
    """Return filtered diff text and whether any changed content was lost."""
    if len(diff) <= limit:
        return diff, False
    # Skip the two file headers by position. Changed lines can also start with +++ or ---.
    lines = diff.splitlines(keepends=True)[2:]
    compact = "".join(line for line in lines if not line.startswith(" "))
    if len(compact) <= limit:
        return compact, False
    changes = [line for line in lines if line.startswith(("-", "+"))]
    body = "".join(changes)
    if len(body) <= limit:
        return body, False

    # A replacement lists all removals first. Reserve room for both sides
    # and give unused space on either side to the other.
    removed = "".join(line for line in changes if line.startswith("-"))
    added = "".join(line for line in changes if line.startswith("+"))
    cut = min(len(removed), max(limit // 2, limit - len(added)))
    prefix = removed[:cut]
    if prefix and added and not prefix.endswith("\n"):
        prefix = prefix[:-1] + "\n"
    return prefix + added[:limit - cut], True


def _serialized_bytes(payload: dict) -> int:
    return len(json.dumps(payload).encode("utf-8"))


def compare(repository: str, base: str, head: str, *, progress: dict | None = None) -> tuple[dict, dict[str, str]]:
    """Report the committed changes from the verified merge-base to the pinned head."""
    def read(operation, method, *args, **kwargs):
        # Retain the failed operation only. Never retain arguments or responses.
        if progress is not None:
            progress["operation"] = operation
        result = method(*args, **kwargs)
        if progress is not None:
            progress.pop("operation")
        return result

    client = PublicGitHub(repository)
    read("repository", client.verify_repository)
    base_sha, base_tree = read("base_branch", client.resolve, base)
    head_sha, head_tree = read("head_branch", client.resolve, head)
    merge_sha, merge_tree = read("merge_base", client.merge_base, base_sha, head_sha)
    for commit, tree in ((base_sha, base_tree), (head_sha, head_tree)):
        if merge_sha == commit and merge_tree != tree:
            raise ValueError("GitHub returned inconsistent merge-base tree metadata.")
    before, after = ({}, {}) if merge_tree == head_tree else (
        read("merge_tree", client.tree, merge_tree), read("head_tree", client.tree, head_tree),
    )
    changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
    file_limit, char_limit = _review_limits()
    ordered = sorted(changed, key=lambda path: _selection_priority(path, before, after))
    selected = ordered[:file_limit]
    omitted_file_limit = max(0, len(ordered) - len(selected))

    # resolve() validates each branch and confirms its exact name on GitHub.
    # Keep those names for client verification, and filter only the model copy.
    refs = {"base": base, "base_sha": base_sha,
            "merge_base_sha": merge_sha, "head": head, "head_sha": head_sha}
    comparison = {
        "base": safe_label(base, 0), "head": safe_label(head, 0),
        "base_sha": base_sha[:12], "merge_base_sha": merge_sha[:12], "head_sha": head_sha[:12],
    }

    def build_evidence(candidate_changes: list[dict], candidate_truncated: int) -> dict:
        reviewed = len(candidate_changes)
        excerpted = sum(1 for entry in candidate_changes if "evidence" in entry)
        withheld = sum(1 for entry in candidate_changes if "evidence" not in entry and "findings" in entry)
        omitted_budget = max(0, len(selected) - reviewed)
        omitted_total = max(0, len(changed) - reviewed)
        limitations = [
            "Comparison of the merge-base against the feature head. No index or working-tree changes were inspected.",
            "Blob excerpts are bounded and locally filtered. Credential detection is heuristic.",
        ]
        if omitted_budget:
            limitations.append(
                f"{omitted_budget} changed paths omitted due to aggregate evidence budget ({MAX_EVIDENCE_BYTES} bytes)."
            )
        if omitted_file_limit:
            limitations.append(
                f"{omitted_file_limit} changed paths omitted due to file limit ({file_limit})."
            )
        if candidate_truncated:
            limitations.append(f"{candidate_truncated} file excerpts truncated to inspection bounds.")
        if any(entry.get("changed_content_omitted") for entry in candidate_changes):
            limitations.append("Truncated diffs marked changed_content_omitted omit some changed text.")
        if withheld:
            limitations.append(f"{withheld} file excerpts withheld by local filtering or blob limits.")
        return {
            "success": True,
            "branch": comparison["head"],
            "comparison": comparison,
            "changes": candidate_changes,
            "change_count": len(changed),
            "reviewed_count": reviewed,
            "excerpted_count": excerpted,
            "withheld_count": withheld,
            "skipped_count": omitted_total,
            "omitted_file_limit_count": omitted_file_limit,
            "omitted_budget_count": omitted_budget,
            "truncated_count": candidate_truncated,
            "limitations": limitations,
        }

    changes: list[dict] = []
    truncated = 0
    for number, path in enumerate(selected, 1):
        label = safe_label(path, number)
        status = "added" if path not in before else "removed" if path not in after else "modified"
        item: dict = {"path": label, "status": status, "recommendation": "review"}
        finding = path_finding(path)
        item_truncated = False
        if finding or label != path:
            item["findings"] = [finding or "Filename withheld by local filtering"]
        elif status == "added":
            excerpt, reason = read("blob", client.excerpt, after[path], path=path)
            if reason:
                item["findings"] = [reason]
            elif excerpt:
                bounded, item_truncated = _bounded_excerpt(excerpt, char_limit)
                item["evidence"] = {"head": bounded}
        elif status == "removed":
            excerpt, reason = read("blob", client.excerpt, before[path], path=path)
            if reason:
                item["findings"] = [reason]
            elif excerpt:
                bounded, item_truncated = _bounded_excerpt(excerpt, char_limit)
                item["evidence"] = {"merge_base": bounded}
        elif before[path][1] == after[path][1]:
            excerpt, reason = read("blob", client.excerpt, after[path], path=path)
            mode_note = f"File mode changed ({before[path][0]} to {after[path][0]})"
            if reason:
                item["findings"] = [reason, mode_note]
            else:
                item["mode_change"] = mode_note
                if excerpt:
                    bounded, item_truncated = _bounded_excerpt(excerpt, char_limit)
                    item["evidence"] = {"head": bounded}
        else:
            before_text, before_reason = read("blob", client.excerpt, before[path], path=path)
            if before_reason:
                item["findings"] = [before_reason]
            else:
                after_text, after_reason = read("blob", client.excerpt, after[path], path=path)
                if after_reason:
                    item["findings"] = [after_reason]
                else:
                    diff_text = _unified_diff_text(label, before_text or "", after_text or "")
                    if diff_text:
                        safe_diff, diff_reason = _filter_evidence(diff_text.encode("utf-8"), path=path, diff=True)
                        if diff_reason:
                            item["findings"] = [diff_reason]
                        elif safe_diff:
                            bounded, omitted = _diff_excerpt(safe_diff, char_limit)
                            item_truncated = len(bounded) < len(safe_diff)
                            if omitted:
                                item["changed_content_omitted"] = True
                            item["evidence"] = {"diff": bounded}
                    elif before[path][0] != after[path][0]:
                        item["mode_change"] = f"File mode changed ({before[path][0]} to {after[path][0]})"
        if item_truncated:
            item["truncated"] = True

        candidate_truncated = truncated + (1 if item_truncated else 0)
        candidate = build_evidence(changes + [item], candidate_truncated)
        if _serialized_bytes(candidate) > MAX_EVIDENCE_BYTES:
            if not changes and "evidence" in item:
                # Ensure a single multi-byte excerpt cannot overflow or drop the only item.
                key, full_text = next(iter(item["evidence"].items()))
                low, high = 1, len(full_text)
                best = None
                while low <= high:
                    mid = (low + high) // 2
                    probe_item = {**item, "truncated": True}
                    if key == "diff":
                        sample, omitted = _diff_excerpt(safe_diff, mid)
                        if omitted:
                            probe_item["changed_content_omitted"] = True
                    else:
                        sample = full_text[:mid]
                    probe_item["evidence"] = {key: sample}
                    if _serialized_bytes(build_evidence([probe_item], 1)) <= MAX_EVIDENCE_BYTES:
                        best = probe_item
                        low = mid + 1
                    else:
                        high = mid - 1
                if best is not None:
                    changes.append(best)
                    truncated = 1
            break
        changes.append(item)
        truncated = candidate_truncated

    return build_evidence(changes, truncated), refs
