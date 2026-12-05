"""Validate GitHub destinations and run fixed remote operations."""

from base64 import b64encode
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import quote

from .git_tools import InspectionError, _GIT_ENV, _git, _read_git_pipe
from .publication_repo import _GIT_BASE, PublicationError, git_write, oid, validate_branch
from .security import has_secret

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}")
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")
_URL = "https://github.com/"


def github_slug(value: str) -> str:
    """Accept only an explicit GitHub slug or credential-free HTTPS Git URL."""
    if value.startswith(_URL):
        value = value.removeprefix(_URL).removesuffix(".git")
    if not _SLUG.fullmatch(value) or has_secret(value) or value.split("/")[1].lower().endswith(".git"):
        raise PublicationError("Use an explicit GitHub owner/name or credential-free HTTPS URL.")
    return value


@dataclass(frozen=True)
class Destination:
    """Description of the exact remote relationship to approve."""

    name: str
    slug: str
    visibility: str
    configure: bool
    create: bool
    tip: str | None
    protected: bool = False
    base_tip: str | None = None
    empty: bool | None = None

    @property
    def url(self) -> str:
        """Return the canonical HTTPS repository URL."""
        return f"{_URL}{self.slug}.git"


def remote_config(repo: Path, initialised: bool) -> dict[str, dict[str, list[str]]]:
    """Read all configured destinations without printing their URLs."""
    remotes: dict[str, dict[str, list[str]]] = {}
    if initialised:
        for line in _git(repo, "config").split(b"\0"):
            key, _, value = line.partition(b"\n")
            if key.startswith(b"remote."):
                name, _, setting = key[7:].decode("utf-8").rpartition(".")
                if not _NAME.fullmatch(name) or has_secret(name):
                    raise PublicationError("Unsupported configured remote name.")
                remotes.setdefault(name, {}).setdefault(setting, []).append(value.decode("utf-8"))
    return remotes


def existing_slug(name: str, settings: dict[str, list[str]]) -> str:
    """Require one canonical fetch and push destination and safe tracking mapping."""
    urls = settings.get("url", [])
    pushes = settings.get("pushurl", urls)
    fetch = f"+refs/heads/*:refs/remotes/{name}/*"
    if (len(urls) != 1 or len(pushes) != 1 or settings.get("fetch") != [fetch]
            or not urls[0].startswith(_URL) or not pushes[0].startswith(_URL)):
        raise PublicationError("Remote must have one GitHub HTTPS destination and standard fetch mapping.")
    slug = github_slug(pushes[0])
    if github_slug(urls[0]).lower() != slug.lower():
        raise PublicationError("Configured fetch and push repositories differ.")
    return slug


class GitHub:
    """Use the existing gh authentication with a restricted Git HTTPS transport."""

    @staticmethod
    def _gh(*args: str, expected: tuple[int, ...] = (0,)) -> bytes:
        gh = shutil.which("gh", path=f"/usr/bin:/bin:/usr/local/bin:{Path.home() / '.local/bin'}")
        if not gh:
            raise PublicationError("GitHub CLI is required and was not found.")
        env = {key: value for key, value in os.environ.items()
               if key in {"HOME", "XDG_CONFIG_HOME", "GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN"}}
        env.update(PATH="/usr/bin:/bin", GH_HOST="github.com", GH_PROMPT_DISABLED="1",
                   GH_NO_UPDATE_NOTIFIER="1", GH_NO_EXTENSION_UPDATE_NOTIFIER="1")
        try:
            result = subprocess.run([gh, *args], cwd="/", env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=20, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise PublicationError("GitHub CLI command did not complete.") from error
        if result.returncode not in expected or len(result.stdout) > 1024 * 1024:
            raise PublicationError("GitHub CLI failed. Check authentication and repository permissions.",
                                   result.returncode or 1)
        return result.stdout

    def visibility(self, slug: str) -> str | None:
        """Read canonical identity and visibility, distinguishing API 404."""
        raw = self._gh("api", "--hostname", "github.com", "--method", "GET",
                       "--include", f"repos/{github_slug(slug)}", expected=(0, 1))
        headers, separator, body = raw.replace(b"\r\n", b"\n").partition(b"\n\n")
        status = headers.splitlines()[0].split() if headers else []
        if len(status) >= 2 and status[1] == b"404":
            return None
        if not separator or len(status) < 2 or status[1] != b"200":
            raise PublicationError("GitHub repository metadata could not be verified.")
        data = json.loads(body)
        if (not isinstance(data, dict) or not isinstance(data.get("full_name"), str)
                or data["full_name"].lower() != slug.lower() or data.get("visibility") not in ("private", "public")):
            raise PublicationError("GitHub returned an unexpected repository or visibility.")
        return data["visibility"]

    def create(self, destination: Destination) -> None:
        """Create an empty repository with the expressly approved visibility."""
        self._gh("repo", "create", github_slug(destination.slug), f"--{destination.visibility}")

    def _env(self) -> dict[str, str]:
        """Build the HTTPS environment using only a validated GitHub CLI token."""
        match = re.fullmatch(
            rb"[A-Za-z0-9_]{12,400}",
            self._gh("auth", "token", "--hostname", "github.com").strip(),
        )
        if match is None:
            raise PublicationError("GitHub CLI did not provide a usable authentication token.")
        token = match[0]
        authorization = b64encode(b"x-access-token:" + token).decode("ascii")
        settings = (
            ("protocol.allow", "never"), ("protocol.https.allow", "always"),
            ("credential.helper", ""), ("http.followRedirects", "false"),
            ("http.https://github.com/.extraheader", "Authorization: Basic " + authorization),
        )
        env = {**_GIT_ENV, "GIT_ALLOW_PROTOCOL": "https", "GIT_CONFIG_COUNT": str(len(settings))}
        for index, (key, value) in enumerate(settings):
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
        return env

    def protected(self, destination: Destination, branch: str) -> bool:
        """Check the repository default and protection on an existing head."""
        endpoint = f"repos/{github_slug(destination.slug)}"
        data = self.api("GET", endpoint)
        if (not isinstance(data, dict) or not isinstance(data.get("full_name"), str)
                or data["full_name"].lower() != destination.slug.lower()
                or not isinstance(data.get("default_branch"), str)):
            raise PublicationError("GitHub default branch could not be verified.")
        if branch == validate_branch(data["default_branch"]):
            return True
        if destination.tip is None:
            return False
        data = self.api("GET", f"{endpoint}/branches/{quote(validate_branch(branch), safe='')}")
        if (not isinstance(data, dict) or data.get("name") != branch
                or type(data.get("protected")) is not bool):
            raise PublicationError("GitHub branch protection could not be verified.")
        return data["protected"]

    def api(self, method: str, endpoint: str, *fields: str) -> object:
        """Call a fixed GitHub API route supplied by publication code."""
        return json.loads(self._gh("api", "--hostname", "github.com", "--method", method,
                                   endpoint, *fields))

    def _refs(self, destination: Destination, requested: tuple[str, ...] = ()) -> dict[str, str]:
        """Read a bounded advertisement from the canonical HTTPS destination."""
        env = self._env()
        try:
            output = _read_git_pipe(
                [*_GIT_BASE, "ls-remote", "--refs", "--", destination.url, *requested],
                1024 * 1024, monotonic() + 20, subprocess.DEVNULL, env=env,
            )
        except (InspectionError, OSError) as error:
            raise PublicationError("Could not verify remote refs. Check GitHub permissions and ref limits.") from error
        refs = {}
        for line in output.splitlines():
            value, separator, raw_ref = line.partition(b"\t")
            ref = os.fsdecode(raw_ref)
            if (not separator or not ref.startswith("refs/") or ref in refs
                    or (requested and ref not in requested)):
                raise PublicationError("GitHub returned unexpected remote refs.")
            refs[ref] = oid(value.decode("ascii"))
        return refs

    def tips(self, destination: Destination, *branches: str) -> tuple[str | None, ...]:
        """Read exact requested branch refs in one HTTPS query."""
        requested = tuple(f"refs/heads/{validate_branch(branch)}" for branch in branches)
        refs = self._refs(destination, requested)
        return tuple(refs.get(ref) for ref in requested)

    def history_refs(self, destination: Destination, branch: str, base: str) -> tuple[str | None, str | None, bool]:
        """Verify both branch tips and whether the destination advertises any refs."""
        head_ref = f"refs/heads/{validate_branch(branch)}"
        base_ref = f"refs/heads/{validate_branch(base)}"
        refs = self._refs(destination)
        return refs.get(head_ref), refs.get(base_ref), not refs

    def tip(self, destination: Destination, branch: str) -> str | None:
        """Read the exact remote branch, allowing a new feature branch."""
        return self.tips(destination, branch)[0]

    def _push_location(self, repo: Path, destination: Destination) -> str:
        """Verify the URL expected by Git's pre-push check."""
        settings = remote_config(repo, True).get(destination.name, {})
        if existing_slug(destination.name, settings).lower() != destination.slug.lower():
            raise PublicationError("Effective Git push destination changed.")
        return (settings.get("pushurl") or settings["url"])[0]

    def push(self, repo: Path, destination: Destination, branch: str, commit: str) -> None:
        """Push a normal refspec only if Git advertises the approved old and new IDs."""
        ref = f"refs/heads/{validate_branch(branch)}"
        old = oid(destination.tip) if destination.tip else "0" * len(oid(commit))
        env = {**self._env(), "PUBLICATION_REF": ref,
               "PUBLICATION_OLD": old, "PUBLICATION_NEW": oid(commit),
               "PUBLICATION_URL": self._push_location(repo, destination)}
        # Git checks the advertised old ID atomically when the server updates the ref.
        # This private hook checks that advertisement without enabling force or repository hooks.
        with TemporaryDirectory(prefix="git-ai-push-", dir="/tmp") as directory:
            hooks = Path(directory)
            hook = hooks / "pre-push"
            hook.write_text(
                '#!/bin/sh\n'
                '[ "$2" = "$PUBLICATION_URL" ] || exit 1\n'
                'IFS=" " read -r source new target old || exit 1\n'
                '[ "$source" = "$PUBLICATION_REF" ] && [ "$target" = "$PUBLICATION_REF" ] && '
                '[ "$old" = "$PUBLICATION_OLD" ] && [ "$new" = "$PUBLICATION_NEW" ] || exit 1\n'
                'if read -r extra; then exit 1; fi\n'
            )
            hook.chmod(0o700)
            git_write(repo, ("push", "--set-upstream", "--", destination.name, f"{ref}:{ref}"),
                      env, hooks=hooks)


def destination_for(
    client: GitHub, repo: Path, initialised: bool, branch: str, name: str,
    slug: str | None, visibility: str, *, base: str = "main",
) -> Destination:
    """Bind remote creation, configuration and current remote head to the plan."""
    if not _NAME.fullmatch(name) or has_secret(name) or visibility not in {"public", "private"}:
        raise PublicationError("Invalid remote name or visibility.")
    remotes = remote_config(repo, initialised)
    if remotes:
        if name not in remotes:
            raise PublicationError("Select a configured remote. Existing remotes cannot be replaced.")
        configured = existing_slug(name, remotes[name])
        if slug is not None and github_slug(slug).lower() != configured.lower():
            raise PublicationError("Requested destination differs from the configured remote.")
        slug = configured
    if slug is None:
        raise PublicationError("The intended GitHub repository is required.")
    slug = github_slug(slug)
    actual = client.visibility(slug)
    if actual is None and remotes:
        raise PublicationError("The configured GitHub repository is missing or inaccessible.")
    if actual is not None and actual != visibility:
        raise PublicationError("Actual GitHub visibility differs from the requested visibility.")
    destination = Destination(name, slug, visibility, not remotes, actual is None, None, empty=True)
    if destination.create:
        return destination
    tip, base_tip, empty = client.history_refs(destination, branch, base)
    destination = replace(destination, tip=tip, base_tip=base_tip, empty=empty)
    return replace(destination, protected=client.protected(destination, branch))
