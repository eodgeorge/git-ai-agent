"""Serve isolated, read-only ADK reviews of allowlisted public GitHub repositories."""

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from src.github_review import compare, valid_repository
from src.publication_repo import PublicationError, validate_branch

APP_ROOT = Path(__file__).resolve().parents[1]
MAX_RESPONSE = 64 * 1024
_ALIAS = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_BUSY = Lock()
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def configured_target(alias: str) -> tuple[str, str] | None:
    """Resolve an operator-configured alias without trusting caller URLs or paths."""
    if not _ALIAS.fullmatch(alias):
        return None
    raw = os.environ.get("GIT_AI_REPOSITORIES", "{}")
    if len(raw) > 8192:
        raise ValueError("Repository allowlist exceeds its limit.")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Invalid repository allowlist.")
    entry = data.get(alias)
    if entry is None:
        return None
    if not isinstance(entry, dict) or set(entry) != {"repository", "base"}:
        raise ValueError("Invalid repository allowlist entry.")
    repository, base = entry["repository"], entry["base"]
    if not isinstance(repository, str) or not valid_repository(repository) or not isinstance(base, str):
        raise ValueError("Invalid repository allowlist entry.")
    return repository, validate_branch(base)


@app.get("/health", include_in_schema=False)
def healthy() -> dict[str, str]:
    """Liveness probe with no repository access or inference."""
    return {"status": "ok"}


def _run_worker(workspace: Path, repo: Path, slug: str, base: str, head: str) -> dict:
    """Bound one process and its Git children, with only keyless ADC settings."""
    project = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
        raise ValueError("Invalid runtime project.")
    env = {
        "PATH": "/usr/bin:/bin", "HOME": str(workspace), "TMPDIR": str(workspace),
        "GOOGLE_CLOUD_PROJECT": project, "GOOGLE_CLOUD_LOCATION": "global",
        "GOOGLE_GENAI_USE_ENTERPRISE": "true", "OTEL_SDK_DISABLED": "true",
        "OTEL_TRACES_EXPORTER": "none", "OTEL_METRICS_EXPORTER": "none", "OTEL_LOGS_EXPORTER": "none",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for key in ("GIT_AI_REVIEW_MAX_FILES", "GIT_AI_REVIEW_MAX_EXCERPT_CHARS"):
        if (value := os.environ.get(key)) is not None:
            env[key] = value
    with subprocess.Popen(
        [sys.executable, "-m", "src.cloud_review", "--worker", str(repo), slug, base, head],
        cwd=APP_ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True,
    ) as process:
        try:
            output, _ = process.communicate(timeout=115)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise
    if process.returncode or len(output) > MAX_RESPONSE:
        raise ValueError("Review did not complete.")
    result = json.loads(output)
    if not isinstance(result, dict) or not isinstance(result.get("recommendation"), str):
        raise ValueError("Invalid review response.")
    return result


@app.post("/review/{alias}")
def review(alias: str, request: Request) -> JSONResponse:
    """Review a feature branch of an operator-allowlisted public repo."""
    if (set(request.query_params) != {"head"} or len(request.query_params.getlist("head")) != 1
            or request.headers.get("content-length", "0") != "0" or "transfer-encoding" in request.headers):
        raise HTTPException(400, "Supply a repository alias and exactly one head branch.")
    try:
        head = validate_branch(request.query_params["head"])
    except PublicationError:
        raise HTTPException(400, "Invalid head branch.") from None
    try:
        target = configured_target(alias)
    except (PublicationError, ValueError, RecursionError):
        raise HTTPException(503, "Repository allowlist is invalid.") from None
    if target is None:
        raise HTTPException(404, "Unknown repository alias.")
    slug, base = target
    if head == base:
        raise HTTPException(400, "Head must differ from the configured base.")
    if not _BUSY.acquire(blocking=False):
        raise HTTPException(429, "A review is already running.")
    outcome = "failed"
    try:
        with TemporaryDirectory(prefix="git-ai-review-") as directory:
            workspace = Path(directory)
            repo = workspace / "repository"
            repo.mkdir(mode=0o700)
            result = _run_worker(workspace, repo, slug, base, head)
        outcome = "completed"
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except subprocess.TimeoutExpired:
        outcome = "timeout"
        raise HTTPException(504, "Review exceeded its time limit.") from None
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(502, "Repository review could not be completed.") from None
    finally:
        _BUSY.release()
        print(json.dumps({"severity": "INFO", "event": "repository_review", "outcome": outcome}), flush=True)


async def _worker(repo: Path, slug: str, base: str, head: str) -> dict:
    """Authorise the single copy and require the workstation agent's completion gate."""
    from google.adk.agents.run_config import RunConfig
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    from git_agent.agent import HOSTED_COMPARISON, root_agent
    from src import git_tools
    from src.acceptance_session import MAX_MODEL_CALLS, completed_review
    from src.security import filtered_text

    # This override is process-local. The agent and its tool still authorise the path.
    git_tools.CONFIG = repo.parent / "allowlist.json"
    git_tools.CONFIG.write_text(json.dumps([str(repo)]), encoding="utf-8")
    git_tools._authorise(str(repo))
    evidence, refs = compare(slug, base, head)
    # The worker process terminates after this one request.
    binding = HOSTED_COMPARISON.set((str(repo), evidence))
    try:
        async with InMemoryRunner(agent=root_agent, app_name="git_agent") as runner:
            service = runner.session_service
            session = await service.create_session(app_name="git_agent", user_id="review")
            message = types.Content(role="user", parts=[types.Part(text=str(repo))])
            async for _ in runner.run_async(
                user_id="review", session_id=session.id, new_message=message,
                run_config=RunConfig(max_llm_calls=MAX_MODEL_CALLS),
            ):
                pass
            session = await service.get_session(app_name="git_agent", user_id="review", session_id=session.id)
            if session is None or not completed_review(session.model_dump(by_alias=True, mode="json", exclude_none=True)):
                raise ValueError("Unverified recommendation.")
            parts = session.events[-1].content.parts
            report = "\n".join(part.text for part in parts if part.text and not part.thought)
            raw = report.encode()
            if len(raw) > MAX_RESPONSE // 2 or filtered_text(raw)[0] is None:
                raise ValueError("Unsafe or excessive recommendation.")
            return {"recommendation": report, **refs}
    finally:
        HOSTED_COMPARISON.reset(binding)


if __name__ == "__main__":
    if len(sys.argv) != 6 or sys.argv[1] != "--worker":
        sys.exit(2)
    logging.disable(logging.CRITICAL)
    try:
        print(json.dumps(asyncio.run(_worker(Path(sys.argv[2]), *sys.argv[3:]))))
    except Exception:
        sys.exit(1)
