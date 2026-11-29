"""Classify risky paths and withhold excerpts with secret indicators."""

import re
from pathlib import PurePosixPath

_SECRET = re.compile(
    r"-----BEGIN [^-\n]*(?:PRIVATE KEY|PGP MESSAGE)-----"
    r"|\b(?:gh[pousr]_[\w]{16,}|github_pat_[\w]{20,}|AKIA[A-Z0-9]{16}"
    r"|ASIA[A-Z0-9]{16}|AIza[\w-]{30,}|xox[baprs]-[\w-]{10,}|sk-[\w-]{16,}"
    r"|ya29\.[\w.-]+|eyJ[\w-]{6,}\.[\w-]{6,}\.[\w-]+)\b"
    r"|\b(?:bearer|basic)\s+[\w+/=.-]{8,}"
    r"|://[^\s/@:]+:[^\s/@]+@"
    r"|\bkind\s*:\s*[\"']?Secret\b"
    r"|(?:password|passwd|secret|token|api[ _-]?key|credential|authorization|auth|"
    r"private[ _-]?key|client[ _-]?secret)[\"']?\s*[:=]\s*\S",
    re.IGNORECASE,
)
_OPAQUE = re.compile(r"[A-Za-z0-9_+/=-]{24,}")


def path_finding(path: str) -> str | None:
    """Return a reason for withholding content based on its repository path."""
    parts = [p.lower() for p in PurePosixPath(path).parts]
    name = parts[-1]
    if (
        name == ".env" or name.startswith(".env.")
        or name in {".netrc", ".npmrc", ".pypirc", ".git-credentials", "auth-token",
                    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "kubeconfig",
                    "config.json.bak", "credentials", "secrets"}
        or name.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx"))
        or any(part in {".ssh", ".aws", ".gnupg", ".kube", "secrets"} for part in parts)
        or re.search(r"(?:credential|secret|service.account|kubeconfig)", name)
    ):
        return "Potential credential material"
    if (
        any(part in {".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
            for part in parts)
        or (parts[0] not in {"evidence", "reports"} and name.endswith((".pyc", ".log", ".swp", ".tmp")))
        or name in {".ds_store", "thumbs.db"}
    ):
        return "Local runtime or generated artifact"
    return None


def has_secret(value: str) -> bool:
    """Look for credential formats, assignments, and long mixed opaque strings."""
    if _SECRET.search(value):
        return True
    return any(
        len(set(token)) >= 13 and any(char.isdigit() for char in token)
        and any(char.isalpha() for char in token)
        for token in _OPAQUE.findall(value)
    )


def safe_label(path: str, number: int) -> str:
    """Keep suspicious or terminal-unsafe filename text out of model evidence."""
    if len(path) > 240 or not path.isprintable() or has_secret(path):
        return f"[withheld filename {number}]"
    return path


def filtered_text(raw: bytes) -> tuple[str | None, str | None]:
    """Return complete UTF-8 text only when local checks permit disclosure."""
    try:
        value = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "Binary or non-UTF-8 content withheld"
    if any(not char.isprintable() and char not in "\n\r\t" for char in value):
        return None, "Control characters found in content"
    # Diff markers can split multiline credentials across added or removed lines.
    if has_secret(value) or has_secret(re.sub(r"(?m)^[+ -]", "", value)):
        return None, "Possible secret detected. Entire excerpt withheld"
    return value, None
