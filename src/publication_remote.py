"""Validate GitHub destinations and run fixed remote operations."""

from base64 import b64encode
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from .git_tools import _GIT_ENV, _git
from .publication_repo import _GIT_BASE, PublicationError, git_write, oid

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}")
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")
_URL = "https://github.com/"


def github_slug(value: str) -> str:
    """Accept only an explicit GitHub slug or credential-free HTTPS Git URL."""
    if value.startswith(_URL):
        value = value.removeprefix(_URL).removesuffix(".git")
    if not _SLUG.fullmatch(value) or value.split("/")[1].endswith(".git"):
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
                if not _NAME.fullmatch(name):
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
        if data.get("full_name", "").lower() != slug.lower() or data.get("visibility") not in {"private", "public"}:
            raise PublicationError("GitHub returned an unexpected repository or visibility.")
        return data["visibility"]

    def create(self, destination: Destination) -> None:
        """Create an empty repository with the expressly approved visibility."""
        self._gh("repo", "create", github_slug(destination.slug), f"--{destination.visibility}")

    def _env(self) -> dict[str, str]:
        token = self._gh("auth", "token", "--hostname", "github.com").strip()
        if not re.fullmatch(rb"[A-Za-z0-9_]{12,400}", token):
            raise PublicationError("GitHub CLI did not provide a usable authentication token.")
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

    def tip(self, destination: Destination, branch: str) -> str | None:
        """Verify the destination's branch and reject unrelated nonempty remotes."""
        try:
            result = subprocess.run(
                [*_GIT_BASE, "ls-remote", "--refs", "--", destination.url],
                cwd="/", env=self._env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=20, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise PublicationError("Remote reference verification failed.") from error
        if result.returncode or len(result.stdout) > 1024 * 1024:
            raise PublicationError("Could not verify remote refs. Check GitHub permissions.", result.returncode or 1)
        refs = dict(line.decode().split("\t", 1)[::-1] for line in result.stdout.splitlines())
        tip = refs.get(f"refs/heads/{branch}")
        if tip is None and refs:
            raise PublicationError("The destination is nonempty and has no matching branch.")
        return oid(tip) if tip else None

    def push(self, repo: Path, destination: Destination, branch: str) -> None:
        """Push only the approved branch, without force, and set its upstream."""
        ref = f"refs/heads/{branch}"
        git_write(repo, ("push", "--set-upstream", "--", destination.name, f"{ref}:{ref}"), self._env())


def destination_for(
    client: GitHub, repo: Path, initialised: bool, branch: str, name: str,
    slug: str | None, visibility: str,
) -> Destination:
    """Bind remote creation, configuration and current remote head to the plan."""
    if not _NAME.fullmatch(name) or visibility not in {"public", "private"}:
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
    destination = Destination(name, slug, visibility, not remotes, actual is None, None)
    tip = None if destination.create else client.tip(destination, branch)
    return Destination(name, slug, visibility, not remotes, actual is None, tip)
