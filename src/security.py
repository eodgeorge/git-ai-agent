"""Classify risky paths and withhold excerpts with secret indicators."""

import re
from pathlib import PurePosixPath

from .runtime_values import python_keys

_SECRET = re.compile(
    r"-----BEGIN [^-\n]*(?:PRIVATE KEY|PGP MESSAGE)-----"
    r"|\b(?:gh[pousr]_[\w]{16,}|github_pat_[\w]{20,}|AKIA[A-Z0-9]{16}"
    r"|ASIA[A-Z0-9]{16}|AIza[\w-]{30,}|xox[baprs]-[\w-]{10,}|sk-[\w-]{16,}"
    r"|ya29\.[\w.-]+|eyJ[\w-]{6,}\.[\w-]{6,}\.[\w-]+)\b"
    r"|\b(?:bearer|basic)\s+[\w+/=.-]{8,}"
    r"|://[^\s/@:]+:[^\s/@]+@"
    r"|\bkind\s*:\s*[\"']?Secret\b",
    re.IGNORECASE,
)
_BINDING = re.compile(
    r"(?:password|passwd|secret|token|api[ _-]?key|credential|authorization|auth|"
    r"private[ _-]?key|client[ _-]?secret)[\"']?\s*(?:\]\s*)?[:=]\s*\S",
    re.IGNORECASE,
)
_OPAQUE = re.compile(r"[A-Za-z0-9_+/=-]{24,}")


def path_finding(path: str) -> str | None:
    """Return a reason for withholding content based on its repository path."""
    parts = [p.lower() for p in PurePosixPath(path).parts]
    name = parts[-1]
    if (
        name == ".env"
        or name.startswith(".env.")
        or name
        in {
            ".netrc",
            ".npmrc",
            ".pypirc",
            ".git-credentials",
            "auth-token",
            "id_rsa",
            "id_ed25519",
            "id_ecdsa",
            "id_dsa",
            "kubeconfig",
            "config.json.bak",
            "credentials",
            "secrets",
        }
        or name.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx"))
        or any(part in {".ssh", ".aws", ".gnupg", ".kube", "secrets"} for part in parts)
        or re.search(r"(?:credential|secret|service.account|kubeconfig)", name)
    ):
        return "Potential credential material"
    if (
        any(
            part in {".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
            for part in parts
        )
        or (
            parts[0] not in {"evidence", "reports"}
            and name.endswith((".pyc", ".log", ".swp", ".tmp"))
        )
        or name in {".ds_store", "thumbs.db"}
    ):
        return "Local runtime or generated artifact"
    return None


_SHELL_GENERATION = re.compile(
    r"""(?m)^[ \t]*(?:export[ \t]+)?(?P<key>[A-Za-z_]\w*)="\$\((?:\.venv/bin/)?python3? """
    r"""-c 'import secrets; print\(secrets\.token_(?:hex|urlsafe)\((?:16|24|32|48|64)\)\)'\)"[ \t]*\r?$"""
)


_SHELL_OUTPUT = re.compile(r"\b(?:echo|printf|logger)\b[^\n]*")


def generation_keys(text: str) -> set[int] | None:
    """Return generation offsets, or None if any generated variable is printed."""
    printed = {
        name
        for command in _SHELL_OUTPUT.findall(re.sub(r"\\\r?\n", "", text))
        for name in re.findall(r"\$\{?[!#]?([A-Za-z_]\w*)", command)
    }
    offsets = set()
    for match in _SHELL_GENERATION.finditer(text):
        if match["key"] in printed:
            return None
        offsets.add(match.start("key"))
    return offsets


def _python_view(text: str, diff: bool) -> tuple[str, str]:
    # Keep each side independent, including shared context rows.
    if "\r" in text.replace("\r\n", ""):
        return text, text
    original = text.split("\n")
    lines = original.copy()
    opaque = original.copy()

    def screen(indices: list[int], prefix: int) -> set[tuple[int, int, int, bool]]:
        try:
            source = "\n".join(original[i][prefix:] for i in indices)
            # A hunk may end just before the body of a top-level suite.
            if diff and source.rstrip().endswith(":"):
                source += "\n    pass"
            keys = list(python_keys(source))
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            return set()
        return {
            (indices[row], start + prefix, size, binding)
            for row, start, size, binding in keys
        }

    if not diff:
        approved = screen(list(range(len(lines))), 0)
    else:
        # Never assemble an expression across hunks or mix removed and added lines.
        approved = set()
        hunks = [i for i, line in enumerate(lines) if line.startswith("@@ ")]
        for first, last in zip(hunks, [*hunks[1:], len(lines)]):
            context = []
            for marker in ("+", "-"):
                indices = [
                    i
                    for i in range(first + 1, last)
                    if original[i].startswith((marker, " "))
                ]
                keys = screen(indices, 1)
                approved.update(
                    key for key in keys if original[key[0]].startswith(marker)
                )
                context.append(keys)
            approved.update(context[0] & context[1])
    for i, start, size, binding in approved:
        if not binding:
            opaque[i] = opaque[i][:start] + " " + opaque[i][start + size :]
            continue
        lines[i] = lines[i][:start] + "_" * size + lines[i][start + size :]
    return "\n".join(lines), "\n".join(opaque)


def has_secret(value: str, *, file_path: bool = False) -> bool:
    """Look for credential formats, assignments, and long mixed opaque strings."""
    # A single high-entropy component may be shorter than the whole-text threshold.
    if file_path and any(
        len(set(part)) >= 8
        and sum(c.isdigit() for c in part) >= 3
        and any(c.isalpha() for c in part)
        for part in re.findall(r"[A-Za-z0-9]{12,}", value)
    ):
        return True
    return bool(_BINDING.search(value)) or _signature(value, paths=file_path)


# Only treat separators as path boundaries in an actual file or document link.
_PATH_WORDS = re.compile(r"[a-z][a-z0-9]{0,15}(?:[_-][a-z][a-z0-9]{0,15})*")
_EXPORT_OPTION = re.compile(
    r"[A-Z][A-Z0-9]{0,7}(?:_[A-Z]{2,10}){2,}=[a-z]{2,12}-[a-z]{2,12}"
)


def _ordinary_path(token: str) -> bool:
    parts = token.split("/")
    return len(parts) > 1 and all(
        (
            len(part) < 24
            and _PATH_WORDS.fullmatch(part)
            and sum(c.isdigit() for c in part) <= 1
        )
        or re.fullmatch(r"[a-z]+(?:-[a-z]+)+-20[0-9]{6}", part)
        for part in parts
    )


def _structured(match: re.Match[str], paths: bool, path: str, diff: bool) -> bool:
    token, text = match[0], match.string
    before = text[max(0, match.start() - 256) : match.start()].split("\n")[-1]
    after = text[match.end() : match.end() + 256].split("\n")[0]
    if path.lower().endswith((".md", ".sh")) and _EXPORT_OPTION.fullmatch(token):
        return bool(
            re.fullmatch(r"[+ -]?[ \t]*export[ \t]+", before)
            and (not after or after.startswith(" "))
        )
    if not _ordinary_path(token) or not re.match(r"\.[a-z]{1,8}\b", after):
        return False
    if paths:
        return match.start() == 0
    if diff and before.startswith(("diff --git ", "--- ", "+++ ", "-- ", "++ ")):
        return any(
            (token + after).split(" ")[0] == prefix + path
            for prefix in ("a/", "b/", "head/", "merge_base/")
        )
    if path.lower().endswith(".md"):
        return (before.endswith("](") and ")" in after) or bool(
            re.fullmatch(r"[+ -]?[\w./-]+ -m [\w-]+ [\w./ -]* ", before)
        )
    return False


def _signature(
    value: str,
    *,
    paths: bool = False,
    path: str = "",
    diff: bool = False,
    opaque: str | None = None,
) -> bool:
    if _SECRET.search(value):
        return True
    for match in _OPAQUE.finditer(value if opaque is None else opaque):
        token = match[0]
        if (
            len(set(token)) >= 13
            and any(char.isdigit() for char in token)
            and any(char.isalpha() for char in token)
        ):
            if (paths or path) and _structured(match, paths, path, diff):
                continue
            return True
    return False


def safe_label(path: str, number: int) -> str:
    """Keep suspicious or terminal-unsafe filename text out of model evidence."""
    if (
        len(path) > 240
        or not path.isprintable()
        or has_secret(path, file_path=number > 0)
    ):
        return f"[withheld filename {number}]"
    return path


def filtered_text(
    raw: bytes, *, path: str = "", diff: bool = False
) -> tuple[str | None, str | None]:
    """Return complete UTF-8 text only when local checks permit disclosure."""
    try:
        value = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "Binary or non-UTF-8 content withheld"
    if any(not char.isprintable() and char not in "\n\r\t" for char in value):
        return None, "Control characters found in content"
    # Diff markers can split multiline credentials across added or removed lines.
    view = opaque = value
    if path.lower().endswith(".py") and (
        _BINDING.search(value) or _OPAQUE.search(value)
    ):
        view, opaque = _python_view(value, diff)
    for original, candidate, scan in (
        (value, view, opaque),
        tuple(re.sub(r"(?m)^[+ -]", "", item) for item in (value, view, opaque)),
    ):
        if path and not path.lower().endswith(".py"):
            if diff:
                candidate = re.sub(r"(?m)^[+-]", "", candidate)
            generated = generation_keys(candidate)
            if generated is None:
                return None, "Possible secret detected. Entire excerpt withheld"
            candidate = _SHELL_GENERATION.sub("", candidate)
        if _signature(original, path=path, diff=diff, opaque=scan) or _BINDING.search(
            candidate
        ):
            return None, "Possible secret detected. Entire excerpt withheld"
    return value, None


def safe_recommendation(text: str, *, paths: set[str], commits: set[str]) -> bool:
    """Screen hosted output using only pinned comparison metadata for opaque matches."""
    if any(not char.isprintable() and char not in "\n\r\t" for char in text):
        return False
    references = {sha for sha in commits if re.fullmatch(r"[0-9a-f]{40}", sha)}
    references.update(
        path for path in paths
        if "/" in path and safe_label(path, 1) == path and not path_finding(path)
        and re.fullmatch(r"[a-z0-9_/-]+\.[a-z]{1,8}", path)
        and _ordinary_path(path.rsplit(".", 1)[0])
    )
    # Require a whole reference, never a substring of another value. Only the
    # opaque heuristic sees this view. Signatures and bindings see original text.
    opaque = re.sub(
        r"(?<![^\s`(\[])[a-z0-9_/-]+(?:\.[a-z]{1,8})?(?=[`),;\]]|[.:]?(?:\s|$))",
        lambda match: " " if match[0] in references else match[0],
        text,
    )
    for original, scan in (
        (text, opaque),
        (re.sub(r"(?m)^[+ -]", "", text), re.sub(r"(?m)^[+ -]", "", opaque)),
    ):
        if _signature(original, opaque=scan) or _BINDING.search(original):
            return False
        # Markdown formatting must not turn an assignment or header into a reference.
        if original != scan:
            plain = original.replace("`", "").replace("*", "")
            if _SECRET.search(plain) or _BINDING.search(plain):
                return False
    return True
