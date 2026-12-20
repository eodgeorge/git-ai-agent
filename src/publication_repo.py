"""Bounded local repository state and content checks for publication."""

import ast
from bisect import bisect_right
from dataclasses import dataclass
from hashlib import new as new_hash, sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

import yaml
from yaml.events import AliasEvent
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from .fingerprint import fingerprint, _file_state
from .git_tools import (
    GIT, _GIT_ENV, MAX_EVIDENCE, MAX_FILES, InspectionError, _authorise, _discover_worktree,
    _git, _inspect_change, _parts, _read_process, _tracked_paths, _verify_metadata,
    _worktree_file,
)
from .runtime_values import CREDENTIAL_KEY, CREDENTIAL_NAME, Provenance, bindings, runtime_binding
from .security import filtered_text, generation_keys, has_secret, path_finding, safe_label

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
_LOOKUP_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
_ASSIGNMENT = re.compile(
    r"""(?im)(?:^|(?<=[{,]))[ \t]*(?:export\s+)?(?P<key>["']?"""
    + CREDENTIAL_NAME + r"""["']?)[ \t]*[:=][ \t]*(?P<value>"[^"\r\n]*"|'[^'\r\n]*'|[^,\r\n]*)"""
)
_PLACEHOLDER = re.compile(
    r"""(?i)(?:\s*|\$\{[A-Z_][A-Z_0-9]*\}|"""
    r"""(?:<)?(?:your[ _-]?(?:api[ _-]?key|token|secret|password)|"""
    r"""replace[ _-]?me|example|placeholder|changeme)(?:>)?)"""
)
_LOCAL_ONLY = {"repositories.local.json", "application_default_credentials.json"}
_WORKFLOW_OIDC_KEY = re.compile(r"""['"]?id-token['"]?""")
_WORKFLOW_ID_OUTPUT = re.compile(r"\$\{\{[ \t]*steps\.([A-Za-z_][A-Za-z0-9_-]*)\.outputs\.id_token[ \t]*\}\}")
_GOOGLE_AUTH_ACTION_PIN = re.compile(r"google-github-actions/auth@[0-9a-f]{40}")
_GIT_BASE = (
    GIT, "--no-optional-locks", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c", "core.commitGraph=false",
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


def git_write(
    repo: Path, args: tuple[str, ...], env: dict[str, str] | None = None, *,
    hooks: Path | None = None,
) -> None:
    """Run one explicit approved write without hooks or ambient Git configuration."""
    match args:
        case ("init", "--template=", "--initial-branch=main"):
            pass
        case ("remote", "add", "--", name, url):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", name):
                raise PublicationError("Invalid remote name.")
            if not re.fullmatch(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+\.git", url):
                raise PublicationError("Invalid remote URL.")
        case ("add", "--", *paths) | ("update-index", "--force-remove", "--", *paths) if paths:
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
    if hooks is not None and args[0] != "push":
        raise PublicationError("Only the publication push can use the verification hook.")
    override = ("-c", f"core.hooksPath={hooks}") if hooks else ()
    try:
        result = subprocess.run(
            [*_GIT_BASE, *override, "--no-replace-objects", "-C", str(repo), *args], env=env or _PUBLICATION_ENV,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PublicationError(f"Git {args[0]} did not complete; inspect local state before recovery.") from error
    if result.returncode:
        raise PublicationError(f"Git {args[0]} failed; inspect local state before recovery.", result.returncode)


def validate_branch(branch: str) -> str:
    """Accept a conservative branch syntax for explicit fully qualified refs."""
    if (not _BRANCH.fullmatch(branch) or _HARD.search(branch) or ".." in branch or branch.endswith((".", "/"))
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))):
        raise PublicationError("Unsupported branch name or detached HEAD.")
    return branch


def oid(value: str) -> str:
    """Validate a Git object ID before it is used as an argument."""
    if not _OID.fullmatch(value):
        raise PublicationError("Invalid Git object ID.")
    return value


def _lookup_key(node: ast.expr) -> bool:
    """Recognize an identifier used as a mapping or environment selector."""
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and bool(_LOOKUP_KEY.fullmatch(node.value)) and not has_secret(node.value))


def _token_command(node: ast.Call) -> bool:
    """Recognize a bounded Kubernetes TokenRequest command argument pattern."""
    if not (isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess" and node.func.attr == "check_output"
            and len(node.args) == 1 and isinstance(node.args[0], ast.List)):
        return False
    match node.args[0].elts:
        case [ast.Starred(value=ast.Name()), ast.Constant(value="create"), ast.Constant(value="token"),
              ast.Name(), ast.Constant(value=str(flag))]:
            return bool(re.fullmatch(r"--duration=[0-9]+[smh]", flag))
        case _:
            return False


def _runtime_value(node: ast.expr) -> bool:
    """Accept references and narrowly understood runtime expressions without embedded secrets."""
    match node:
        case ast.Name():
            return True
        case ast.Attribute(value=value):
            return _runtime_value(value)
        case ast.Constant(value=value):
            return value is None or type(value) is bool or (
                isinstance(value, str) and bool(_PLACEHOLDER.fullmatch(value)))
        case ast.Subscript(value=value, slice=index):
            return _runtime_value(value) and (
                _lookup_key(index) or isinstance(index, ast.Constant) and type(index.value) is int
                or isinstance(index, ast.Name))
        case ast.Compare(left=left, comparators=items):
            return all(_runtime_value(item) for item in (left, *items))
        case ast.Call(func=func, args=args, keywords=keywords):
            if not isinstance(func, (ast.Name, ast.Attribute)) or not _runtime_value(func):
                return False
            lookup = (
                isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                and (func.value.id == "os" and func.attr == "getenv"
                     or func.value.id in {"config", "settings", "environ"} and func.attr == "get")
                or isinstance(func, ast.Attribute) and func.attr == "get"
                and isinstance(func.value, ast.Attribute) and func.value.attr == "environ"
                and isinstance(func.value.value, ast.Name) and func.value.value.id == "os"
            )
            if lookup and args and _lookup_key(args[0]):
                args = args[1:]
            elif _token_command(node):
                return all(item.arg and (
                    _runtime_value(item.value)
                    or item.arg == "timeout" and isinstance(item.value, ast.Constant)
                    and type(item.value.value) is int
                ) for item in keywords)
            return all(_runtime_value(arg) for arg in args) and all(
                item.arg and _runtime_value(item.value) for item in keywords)
        case _:
            return False


@dataclass(frozen=True)
class Finding:
    """Location only. Never copy the matched value into a plan or transcript."""

    rule: str
    line: int
    column: int


def _record(findings: list[Finding] | None, rule: str, line: int, column: int) -> bool:
    if findings is None:
        return False
    if len(findings) >= 128:
        raise PublicationError("Too many findings for individual review.")
    findings.append(Finding(rule, line, column + 1))
    return True


def _signatures(text: str, findings: list[Finding] | None, literal: ast.Constant | None = None) -> int | None:
    """Strong signatures stay final. Only example URLs on reserved .invalid hosts qualify."""
    if findings is not None and re.search(r"-----BEGIN PGP (?:PRIVATE KEY BLOCK|MESSAGE)-----", text, re.IGNORECASE):
        raise PublicationError("Protected material cannot be resolved as a false positive.")
    for match in _HARD.finditer(text):
        line = literal.lineno if literal else _line_at(text, match.start())
        if (findings is None or not match[0].startswith("://")
                or re.match(r"[^/\s]*@", text[match.end():])
                or not re.match(r"[a-zA-Z0-9.-]+\.invalid(?=[/'\"\s]|$)", text[match.end():])
                or _HARD.search(match[0][3:])):
            return line
        if literal:
            _record(findings, f"Python example URL at literal offset {match.start()}", line, literal.col_offset)
        else:
            start = text.rfind("\n", 0, match.start()) + 1
            _record(findings, "Example URL", line, len(text[start:match.start()].encode()))
    return None


def _python_credential_positions(text: str, findings: list[Finding] | None = None) -> tuple[set[tuple[int, int]], tuple[int, str] | None]:
    """Find proven Python credential bindings and block literal or ambiguous values."""
    try:
        tree = ast.parse(text)
        origins = Provenance(tree)
        safe: set[tuple[int, int]] = set()

        def binding(key: ast.expr | ast.arg | ast.keyword, name: str, value: ast.expr | None) -> tuple[int, str] | None:
            if not CREDENTIAL_KEY.fullmatch(name):
                return None
            if value is not None and not runtime_binding(name, value) and not _runtime_value(value):
                return key.lineno, "Non-placeholder or ambiguous Python credential value"
            if origins.origin(value) == "literal":
                return key.lineno, "Non-placeholder Python credential reference"
            safe.add((key.lineno, key.col_offset))
            return None

        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
                value = node.value
                decoded = value if isinstance(value, str) else value.decode("utf-8", "replace")
                if _signatures(decoded, findings, node):
                    return safe, (node.lineno, "Credential signature in Python literal")
            pairs = list(bindings(node))
            if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and _runtime_value(node):
                pairs.append((node.left, node.left.id, None))
            for key, name, value in pairs:
                if finding := binding(key, name, value):
                    if not _record(findings, finding[1], key.lineno, key.col_offset):
                        return safe, finding
                    # The text assignment at this exact coordinate is the same binding.
                    safe.add((key.lineno, key.col_offset))
        return safe, None
    except SyntaxError as error:
        return set(), (error.lineno or 1, "Malformed Python source cannot be screened")
    except (ValueError, RecursionError):
        return set(), (1, "Python source exceeds screening limits")


def _line_at(text: str, position: int) -> int:
    """Return a one-based source line without rendering the source."""
    return text.count("\n", 0, position) + 1


class _WorkflowLoader(yaml.BaseLoader):
    """Compose YAML nodes without constructing objects or resolving alias references."""

    def compose_node(self, parent: Node | None, index: Node | int | None) -> Node:
        if self.check_event(AliasEvent):
            raise yaml.YAMLError("Alias references are unsupported for OIDC screening.")
        return super().compose_node(parent, index)


def _workflow_mapping(node: Node | None) -> dict[str, tuple[ScalarNode, Node]]:
    """Return unambiguous string-keyed entries for a workflow mapping."""
    if not isinstance(node, MappingNode) or node.tag != "tag:yaml.org,2002:map":
        return {}
    entries = {}
    for key, value in node.value:
        if (not isinstance(key, ScalarNode) or key.tag != "tag:yaml.org,2002:str"
                or key.value == "<<" or key.value in entries):
            return {}
        entries[key.value] = (key, value)
    return entries


def _workflow_scalar(fields: dict[str, tuple[ScalarNode, Node]], name: str) -> str:
    """Read a literal string field without YAML type conversion."""
    _, value = fields.get(name, (None, None))
    if isinstance(value, ScalarNode) and value.tag == "tag:yaml.org,2002:str":
        return value.value
    return ""


def _workflow_id_outputs(steps: Node) -> set[int]:
    """Recognize step environments receiving an ID token from an earlier pinned auth step."""
    if not isinstance(steps, SequenceNode):
        return set()
    seen = set()
    producers = set()
    offsets = set()
    for step in steps.value:
        fields = _workflow_mapping(step)
        if not fields:
            return set()
        environment = _workflow_mapping(fields.get("env", (None, None))[1])
        for key, value in environment.values() if ("run" in fields) != ("uses" in fields) else ():
            if not isinstance(value, ScalarNode) or value.tag != "tag:yaml.org,2002:str" or value.style is not None:
                continue
            match = _WORKFLOW_ID_OUTPUT.fullmatch(value.value)
            if match and match[1] in producers and value.start_mark.line == value.end_mark.line:
                offsets.add(key.start_mark.index)
        step_id = _workflow_scalar(fields, "id")
        if not step_id:
            continue
        if step_id in seen:
            return set()
        seen.add(step_id)
        options = _workflow_mapping(fields.get("with", (None, None))[1])
        if ("run" not in fields and _GOOGLE_AUTH_ACTION_PIN.fullmatch(_workflow_scalar(fields, "uses"))
                and _workflow_scalar(options, "token_format") == "id_token"):
            producers.add(step_id)
    return offsets


def _publication_workflow_text(path: str, text: str) -> tuple[str, set[int]]:
    """Mask verified permission keys and locate runtime credential references for local review."""
    if not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path) or "id-token" not in text:
        return text, set()
    try:
        root = _workflow_mapping(yaml.compose(text, Loader=_WorkflowLoader))
    except (yaml.YAMLError, RecursionError):
        return text, set()
    if "on" not in root or "jobs" not in root:
        return text, set()
    jobs = []
    for key, job in _workflow_mapping(root["jobs"][1]).items():
        fields = _workflow_mapping(job[1])
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key) and (
            isinstance(fields.get("uses", (None, None))[1], ScalarNode)
            or ("runs-on" in fields and isinstance(fields.get("steps", (None, None))[1], SequenceNode))
        ):
            jobs.append(fields)
    if not jobs:
        return text, set()
    offsets = set()
    for fields in (root, *jobs):
        if "permissions" not in fields:
            continue
        permissions = _workflow_mapping(fields["permissions"][1])
        if "id-token" not in permissions:
            continue
        key, value = permissions["id-token"]
        if (isinstance(value, ScalarNode) and value.tag == "tag:yaml.org,2002:str"
                and value.value in {"write", "none"}
                and _WORKFLOW_OIDC_KEY.fullmatch(text[key.start_mark.index:key.end_mark.index])
                and text[value.start_mark.index:value.end_mark.index]
                in {value.value, f"'{value.value}'", f'"{value.value}"'}):
            offsets.add(key.start_mark.index)
    permissions_text = _WORKFLOW_OIDC_KEY.sub(
        lambda match: match[0].replace("token", "scope") if match.start() in offsets else match[0], text)
    runtime_offsets = set()
    for fields in jobs:
        if "steps" in fields:
            runtime_offsets.update(_workflow_id_outputs(fields["steps"][1]))
    return permissions_text, runtime_offsets


class _AccountLoader(yaml.SafeLoader):
    """Bound composition before descending. Only simple literal YAML is supported."""

    depth = 0
    remaining = 128

    def compose_node(self, parent, index):
        event = self.peek_event()
        if (self.depth >= 6 or self.remaining <= 0 or isinstance(event, AliasEvent)
                or event.anchor is not None or event.tag is not None):
            raise yaml.YAMLError("Unsupported resource structure")
        self.remaining -= 1
        self.depth += 1
        node = super().compose_node(parent, index)
        self.depth -= 1
        if isinstance(node, ScalarNode) and (
            node.start_mark.line != node.end_mark.line or node.style in ("|", ">")
            # Numeric resolution differs between YAML readers. Require quotes here.
            or node.style is None and re.fullmatch(r"[0-9]+(?:[eE][+-]?[0-9]+)?", node.value)
            or node.tag != "tag:yaml.org,2002:str" and not (
                node.tag == "tag:yaml.org,2002:bool" and node.value in ("true", "false")
            )
        ):
            raise yaml.YAMLError("Unsupported resource scalar")
        return node

    def construct_mapping(self, node, deep=False):
        keys = set()
        for key, _ in node.value:
            if (not isinstance(key, ScalarNode) or key.tag != "tag:yaml.org,2002:str"
                    or key.value == "<<" or key.value in keys):
                raise yaml.YAMLError("Ambiguous resource mapping")
            keys.add(key.value)
        return super().construct_mapping(node, deep)


_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LABEL_PART = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9_.-]{0,61}[a-zA-Z0-9])?")
_IDENTITY = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z][a-z0-9-]{4,28}[a-z0-9]\.iam\.gserviceaccount\.com")


def _dns_name(value: object) -> bool:
    return (isinstance(value, str) and len(value) <= 253
            and all(_DNS_LABEL.fullmatch(part) for part in value.split("."))
            and not any(has_secret(part) for part in re.split("[.-]", value)))


def _account_labels(labels: object) -> bool:
    if not isinstance(labels, dict) or not labels:
        return False
    for key, value in labels.items():
        prefix, separator, name = key.rpartition("/")
        if ((separator and not _dns_name(prefix)) or not _LABEL_PART.fullmatch(name)
                or re.search(r"password|passwd|secret|token|key|credential|auth", key, re.IGNORECASE)
                or not isinstance(value, str) or not _LABEL_PART.fullmatch(value)
                or has_secret(key) or has_secret(value)):
            return False
    return True


def _account_metadata(field: str, value: object) -> bool:
    if field == "name":
        return _dns_name(value)
    if field == "namespace":
        return _dns_name(value) and "." not in value
    if field == "labels":
        return _account_labels(value)
    if field == "annotations" and isinstance(value, dict) and set(value) == {"iam.gke.io/gcp-service-account"}:
        identity = value["iam.gke.io/gcp-service-account"]
        return isinstance(identity, str) and bool(_IDENTITY.fullmatch(identity))
    return False


def _service_account(raw: bytes) -> bool:
    """Recognise a small publication-only subset. Never transform the approved bytes."""
    if len(raw) > 8192 or re.search(rb'[^\x20-\x7e\r\n]|[#%\\]|\r(?!\n)', raw):
        return False
    try:
        document = yaml.load(raw.decode("ascii"), Loader=_AccountLoader)
    except (yaml.YAMLError, ValueError, RecursionError):
        return False
    if isinstance(document, dict):
        metadata = document.get("metadata")
        return (document.get("apiVersion") == "v1" and document.get("kind") == "ServiceAccount"
                and set(document) <= {"apiVersion", "kind", "metadata", "automountServiceAccountToken"}
                and isinstance(document.get("automountServiceAccountToken", False), bool)
                and isinstance(metadata, dict) and "name" in metadata
                and all(_account_metadata(key, value) for key, value in metadata.items()))
    if not isinstance(document, list) or not 1 <= len(document) <= 3:
        return False
    seen = set()
    for step in document:
        if (not isinstance(step, dict) or set(step) != {"op", "path", "value"}
                or step["op"] not in ("add", "replace")
                or step["path"] not in ("/metadata/name", "/metadata/namespace", "/metadata/annotations")
                or step["path"] in seen or not _account_metadata(step["path"].split("/")[-1], step["value"])):
            return False
        seen.add(step["path"])
    return True


def publication_risk(path: str, raw: bytes) -> tuple[str, str] | None:
    """Distinguish hard exclusions from material eligible for informed review."""
    return _screen(path, raw, None)


def _screen(path: str, raw: bytes, findings: list[Finding] | None) -> tuple[str, str] | None:
    parts = _parts(path)
    name = Path(path).name.lower()
    finding = path_finding(path)
    is_example = name == ".env.example"
    # Only the filename exception applies to templates. Ancestor credential
    # directories retain their hard exclusion.
    if is_example:
        finding = path_finding(str(Path(path).with_name("example.txt")))
    # Keep sensitive ancestors, unrelated filename rules and all raw-content checks.
    account = bool(
        finding == "Potential credential material"
        and re.fullmatch(r"service[-_.]account(?:-patch)?\.ya?ml", name)
        and not any(path_finding(part) for part in parts[:-1])
        and not path_finding(str(Path(path).with_name("resource.yaml")))
        and _service_account(raw)
    )
    if account:
        finding = None
    if name in _LOCAL_ONLY or finding == "Potential credential material":
        return "blocked", "Credential or local configuration path"
    if finding:
        return "blocked", finding
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        return "blocked", "Binary or non-UTF-8 content cannot be screened"
    if _HARD.search(path):
        return "blocked", "Credential signature in path"
    if line := _signatures(text, findings):
        return "blocked", f"Credential signature at line {line}"
    if (manifest := re.search(r"(?mi)^[ \t]*kind[^\S\n]*:[^\S\n]*Secret[^\S\n]*$", text)) and re.search(
        r"(?mi)^\s*(?:data|stringData)\s*:", text
    ):
        return "blocked", f"Kubernetes Secret data manifest at line {_line_at(text, manifest.start())}"
    positions, python_finding = _python_credential_positions(text, findings) if name.endswith(".py") else (set(), None)
    if python_finding:
        line, reason = python_finding
        return "blocked", f"{reason} at line {line}"
    screening_text, workflow_outputs = _publication_workflow_text(path, text)
    generated = generation_keys(text) if not name.endswith(".py") else set()
    if generated is None:
        return "blocked", "Generated credential exposed by shell output"
    assignments = list(_ASSIGNMENT.finditer(screening_text))
    line_starts = [0, *(end.end() for end in re.finditer("\n", text))] if assignments else []
    for match in assignments:
        if _PLACEHOLDER.fullmatch(match["value"].strip().strip("\"' ,;")):
            continue
        offset = match.start("key")
        if offset in workflow_outputs or offset in generated:
            continue
        line = bisect_right(line_starts, offset)
        column = len(text[line_starts[line - 1]:offset].encode("utf-8"))
        if (line, column) not in positions and not _record(findings, "Credential assignment", line, column):
            return "blocked", f"Non-placeholder credential assignment at line {line}"
    if not path.isprintable():
        return "blocked", "Unsafe filename"
    # Template placeholders have already received the stricter assignment check.
    _, reason = filtered_text(raw if screening_text is text else screening_text.encode("utf-8"), path=path)
    if reason or has_secret(path, file_path=True):
        if is_example and assignments and reason and reason.startswith("Possible secret") and not has_secret(path, file_path=True):
            remaining = _ASSIGNMENT.sub("", text)
            if not has_secret(remaining):
                return None
        return "review", reason or "Filename withheld by local filtering"
    if account:
        return "review", "ServiceAccount content withheld from model evidence"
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
    upstream: tuple[tuple[str, str], ...] = ()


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
    try:
        ref = git_read(repo, ("symbolic-ref", "--quiet", "HEAD"), 512).decode().strip()
    except InspectionError as error:
        raise PublicationError("Publication requires an attached local branch.") from error
    if not ref.startswith("refs/heads/"):
        raise PublicationError("Publication requires an attached local branch.")
    branch = validate_branch(ref.removeprefix("refs/heads/"))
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
    keys = {f"branch.{branch}.{key}".encode() for key in ("remote", "merge", "pushremote")}
    upstream = tuple((key.decode().rpartition(".")[2], value.decode())
                     for record in _git(repo, "config", deadline=end).split(b"\0")
                     for key, _, value in (record.partition(b"\n"),) if key in keys)
    return RepositoryState(repo, True, branch, head, fingerprint(repository), index, changes, staged, upstream)


def _withhold_publication_findings(repo: Path, item: dict) -> None:
    """A clean diff fragment does not clear a finding in the complete worktree file."""
    if "evidence" not in item:
        return
    try:
        path = item["path"]
        raw = _worktree_file(repo, path, read=True, size_limit=MAX_CONTENT)
        if not publication_risk(path, raw):
            return
    except (OSError, InspectionError):
        pass
    del item["evidence"]
    item["recommendation"] = "review"
    item.setdefault("findings", []).append("Publication content withheld for local review")


def inspection_for_publication(repository: str) -> dict:
    """Return the existing filtered Git review or a bounded pre-init inventory."""
    try:
        repo = _authorise(repository)
        if os.path.lexists(repo / ".git"):
            from .git_tools import git_status
            result = git_status(repository)
            for item in result.get("changes", []):
                _withhold_publication_findings(repo, item)
            return result
        end = monotonic() + 20
        paths = sorted(_uninitialised_paths(repo, end))
        changes = []
        remaining = MAX_EVIDENCE
        for number, path in enumerate(paths[:MAX_FILES], 1):
            if monotonic() >= end:
                break
            item = _inspect_change(repo, "??", path, number, end)
            _withhold_publication_findings(repo, item)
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
    """Calculate the next sequence from commits reachable through visible branches."""
    if not state.initialised:
        return 1
    head = (state.head,) if state.head else ()
    subjects = git_read(
        state.repository, ("log", "--format=%s", "--branches", "--remotes", *head, "--"),
    ).decode("utf-8", "replace")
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


def reviewable_findings(state: RepositoryState, path: str, digest: str) -> tuple[Finding, ...]:
    """Continue past each eligible finding, failing closed on any other block."""
    if (path not in state.changes or path_finding(path) or show_path(path, 1) != path):
        raise PublicationError("This path is not eligible for finding review.")
    raw = _worktree_file(state.repository, path, read=True, size_limit=MAX_CONTENT)
    if sha256(raw).hexdigest() != digest:
        raise PublicationError("Content changed during finding review.")
    findings: list[Finding] = []
    risk = _screen(path, raw, findings)
    if not findings or (risk and (risk[0] == "blocked" or not risk[1].startswith("Possible secret"))):
        raise PublicationError("This file has a non-reviewable exclusion.")
    return tuple(findings)


def conversion_blocks(state: RepositoryState, paths: list[str]) -> set[str]:
    """Check Git's clean conversions without changing the index or writing objects."""
    if not state.initialised or not paths:
        return set()
    algorithm = git_read(state.repository, ("rev-parse", "--show-object-format"), 32).decode().strip()
    if algorithm not in {"sha1", "sha256"}:
        raise PublicationError("Git object format could not be verified.")
    blocked = set()
    end = monotonic() + 25
    for path in paths:
        if monotonic() >= end:
            raise PublicationError("Read-only staging preflight reached its deadline.")
        try:
            raw = _worktree_file(state.repository, path, read=True, size_limit=MAX_CONTENT)
        except FileNotFoundError:
            if "D" in state.changes[path]:
                continue
            raise PublicationError("A candidate disappeared during staging preflight.")
        expected = new_hash(algorithm, f"blob {len(raw)}\0".encode() + raw).hexdigest()
        # Without -w, hash-object applies Git attributes and computes the ID only.
        actual = _read_process(
            [*_GIT_BASE, "--no-replace-objects", "-C", str(state.repository),
             "hash-object", f"--path={path}", "--stdin"],
            128, min(5, end - monotonic()), input_data=raw,
        ).decode().strip()
        if actual != expected:
            blocked.add(path)
    return blocked


def show_path(path: str, number: int) -> str:
    """Render local plan names without exposing unsafe filename text."""
    label = safe_label(path, number)
    scope, _, _ = path.partition("/")
    if label != path and scope in {"evidence", "reports"}:
        return f"{scope}/{label}"
    return label
