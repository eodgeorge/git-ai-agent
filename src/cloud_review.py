"""Serve isolated, read-only ADK reviews of allowlisted public GitHub repositories."""

import asyncio
from http.client import HTTPException as HTTPProtocolError
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from urllib.error import HTTPError, URLError

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from src.acceptance_session import FAILURES, MAX_MODEL_CALLS, TOKEN_FIELDS, completed_review, review_metadata
from src.github_review import DownloadDeadline, DownloadLimit, EvidenceFilterError, compare, valid_repository
from src.git_tools import InspectionError
from src.hosted_diagnostics import model_facts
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


class ReviewFailure(ValueError):
    """Carry only validated diagnostic fields to the request log."""

    def __init__(self, stage: str, reason: str = "execution_error", **fields):
        super().__init__("Review failed.")
        self.fields = {"stage": stage, "failure_reason": reason, **fields}


_COMPARISON_REASONS = {
    "github_rate_limit", "github_http_error", "request_timeout", "dns_error", "tls_error",
    "network_error", "download_deadline", "download_limit", "invalid_json", "validation_failed",
}


def _comparison_reason(error: Exception) -> str:
    """Classify failures without logging URLs, header values or exception text."""
    if isinstance(error, HTTPError):
        if error.code == 429 or (error.code == 403 and error.headers
                                 and error.headers.get("X-RateLimit-Remaining") == "0"):
            return "github_rate_limit"
        return "github_http_error"
    if isinstance(error, URLError):
        if not isinstance(error.reason, OSError):
            return "network_error"
        error = error.reason
    for kind, reason in (
        (TimeoutError, "request_timeout"), (socket.gaierror, "dns_error"), (ssl.SSLError, "tls_error"),
        ((OSError, HTTPProtocolError), "network_error"), (DownloadDeadline, "download_deadline"),
        (DownloadLimit, "download_limit"), ((json.JSONDecodeError, UnicodeDecodeError), "invalid_json"),
        ((ValueError, KeyError, TypeError, InspectionError, PublicationError), "validation_failed"),
    ):
        if isinstance(error, kind):
            return reason
    return "execution_error"


def _worker_failure(data: dict) -> ReviewFailure:
    """Rebuild the log from fixed vocabulary and bounded integers only."""
    stage = data.get("stage")
    reason = data.get("failure_reason")
    if stage not in ("worker_setup", "repository_comparison", "evidence_filtering", "adk_execution",
                     "completion_verification", "recommendation_filtering", "worker_response"):
        return ReviewFailure("worker_response")
    if stage == "repository_comparison":
        fields = {}
        operation = data.get("operation")
        if operation in ("repository", "base_branch", "head_branch", "merge_base", "merge_tree", "head_tree", "blob"):
            fields["operation"] = operation
        status = data.get("github_status")
        if type(status) is int and 300 <= status <= 599:
            fields["github_status"] = status
        if not isinstance(reason, str) or reason not in _COMPARISON_REASONS:
            reason = "execution_error"
        return ReviewFailure(stage, reason, **fields)
    if not isinstance(reason, str) or (reason not in FAILURES and reason not in (
        "recommendation_filtered", "recommendation_too_large",
    )):
        return ReviewFailure("worker_response")
    calls = data.get("model_calls")
    if not isinstance(calls, list) or len(calls) > MAX_MODEL_CALLS or not all(isinstance(c, dict) for c in calls):
        return ReviewFailure(stage, reason, **model_facts(data))
    safe_calls = []
    for call in calls:
        finish = call.get("finish_reason")
        usage = call.get("token_counts")
        safe_calls.append({
            "finish_reason": finish if finish in (
                "STOP", "MAX_TOKENS", "SAFETY", "RECITATION", "LANGUAGE", "OTHER", "BLOCKLIST",
                "PROHIBITED_CONTENT", "SPII", "MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL",
                "TOO_MANY_TOOL_CALLS", "FINISH_REASON_UNSPECIFIED",
            ) else None,
            "token_counts": {
                key: n if isinstance(usage, dict) and type(n := usage.get(key)) is int and 0 <= n <= 10_000_000 else None
                for key in TOKEN_FIELDS
            },
        })
    return ReviewFailure(stage, reason, model_call_count=len(calls), model_calls=safe_calls, **model_facts(data))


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
    env["REVIEW_DEADLINE"] = str(monotonic() + 110)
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
    if len(output) > MAX_RESPONSE or process.returncode not in (0, 1):
        raise ReviewFailure("worker_response")
    try:
        result = json.loads(output)
    except (ValueError, RecursionError):
        raise ReviewFailure("worker_response") from None
    if not isinstance(result, dict):
        raise ReviewFailure("worker_response")
    if process.returncode:
        raise _worker_failure(result)
    report = result.get("recommendation")
    if not isinstance(report, str) or not report.strip() or "stage" in result:
        raise ReviewFailure("worker_response")
    return result


def failure_category(fields: dict) -> str:
    calls = fields.get("provider_calls")
    if calls:
        last = calls[-1]
        if last["attempts"] and "failure_category" in last["attempts"][-1]:
            return last["attempts"][-1]["failure_category"]
        if last.get("retry_outcome") == "insufficient_time":
            return "deadline"
    if fields["failure_reason"] == "inspection_failed":
        return "validation"
    if fields["stage"] == "completion_verification":
        return "completion"
    if fields["stage"] == "repository_comparison" and fields["failure_reason"] != "validation_failed":
        return "comparison"
    if fields["stage"] in ("worker_setup", "worker_response", "adk_execution"):
        return "application"
    return "validation"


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
    started = monotonic()
    diagnostics = {}
    outcome = "failed"
    try:
        with TemporaryDirectory(prefix="git-ai-review-") as directory:
            workspace = Path(directory)
            repo = workspace / "repository"
            repo.mkdir(mode=0o700)
            result = _run_worker(workspace, repo, slug, base, head)
        facts = result.pop("_diagnostics", {})
        if isinstance(facts, dict):
            diagnostics = model_facts(facts)
        outcome = "completed"
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except subprocess.TimeoutExpired:
        outcome = "timeout"
        diagnostics = {"stage": "worker_execution", "failure_reason": "timeout"}
        raise HTTPException(504, "Review exceeded its time limit.") from None
    except (OSError, ValueError, RuntimeError) as error:
        diagnostics = error.fields if isinstance(error, ReviewFailure) else {
            "stage": "worker_setup", "failure_reason": "execution_error",
        }
        raise HTTPException(502, "Repository review could not be completed.") from None
    finally:
        _BUSY.release()
        diagnostics["review_duration_ms"] = int((monotonic() - started) * 1000)
        if outcome == "timeout":
            diagnostics.update(failure_category="deadline", timeout_category="worker")
        elif outcome == "failed":
            diagnostics["failure_category"] = failure_category(diagnostics)
        print(json.dumps({"severity": "INFO", "event": "repository_review", "outcome": outcome, **diagnostics}), flush=True)


async def _worker(repo: Path, slug: str, base: str, head: str, diagnostics: dict | None = None) -> dict:
    """Authorise the single copy and require the workstation agent's completion gate."""
    from google.adk.agents.run_config import RunConfig
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    from git_agent.agent import HOSTED_COMPARISON, root_agent
    from src import git_tools
    from src.hosted_model import HostedGemini
    from src.security import safe_recommendation

    # This override is process-local. The agent and its tool still authorise the path.
    git_tools.CONFIG = repo.parent / "allowlist.json"
    git_tools.CONFIG.write_text(json.dumps([str(repo)]), encoding="utf-8")
    git_tools._authorise(str(repo))
    if diagnostics is None:
        diagnostics = {}
    deadline = float(os.environ.get("REVIEW_DEADLINE", monotonic() + 110))
    diagnostics["stage"] = "repository_comparison"
    try:
        evidence, refs = compare(slug, base, head, progress=diagnostics)
    except EvidenceFilterError:
        diagnostics["stage"] = "evidence_filtering"
        raise
    except Exception as error:
        diagnostics["failure_reason"] = _comparison_reason(error)
        if isinstance(error, HTTPError):
            diagnostics["github_status"] = error.code
        raise
    # Snapshot before handing evidence to ADK. Never derive exceptions from model text.
    paths = {change["path"] for change in evidence.get("changes", [])}
    commits = {refs[key] for key in ("base_sha", "merge_base_sha", "head_sha") if key in refs}
    diagnostics["stage"] = "adk_execution"
    # The worker process terminates after this one request.
    model = HostedGemini.for_review(root_agent.model, deadline)
    agent = root_agent.clone(update={"model": model})
    diagnostics["provider_calls"] = model.calls
    binding = HOSTED_COMPARISON.set((str(repo), evidence))
    try:
        async with InMemoryRunner(agent=agent, app_name="git_agent") as runner:
            service = runner.session_service
            session = await service.create_session(app_name="git_agent", user_id="review")
            message = types.Content(role="user", parts=[types.Part(text=str(repo))])
            async for _ in runner.run_async(
                user_id="review", session_id=session.id, new_message=message,
                run_config=RunConfig(max_llm_calls=MAX_MODEL_CALLS),
            ):
                pass
            session = await service.get_session(app_name="git_agent", user_id="review", session_id=session.id)
            diagnostics["stage"] = "completion_verification"
            document = session.model_dump(by_alias=True, mode="json", exclude_none=True) if session else {}
            verified = completed_review(document)
            metadata = review_metadata(document, verified=verified)
            diagnostics["model_calls"] = metadata["model_calls"]
            if not verified:
                diagnostics["failure_reason"] = metadata["failure_reason"]
                raise ValueError("Unverified recommendation.")
            diagnostics["stage"] = "recommendation_filtering"
            parts = session.events[-1].content.parts
            report = "\n".join(part.text for part in parts if part.text and not part.thought)
            raw = report.encode()
            if len(raw) > MAX_RESPONSE // 2:
                diagnostics["failure_reason"] = "recommendation_too_large"
                raise ValueError("Excessive recommendation.")
            if not safe_recommendation(report, paths=paths, commits=commits):
                diagnostics["failure_reason"] = "recommendation_filtered"
                raise ValueError("Unsafe or excessive recommendation.")
            diagnostics["stage"] = "adk_execution"
        return {"recommendation": report, **refs}
    finally:
        HOSTED_COMPARISON.reset(binding)


if __name__ == "__main__":
    if len(sys.argv) != 6 or sys.argv[1] != "--worker":
        sys.exit(2)
    logging.disable(logging.CRITICAL)
    diagnostics = {"stage": "worker_setup", "failure_reason": "execution_error"}
    try:
        result = asyncio.run(_worker(Path(sys.argv[2]), *sys.argv[3:], diagnostics=diagnostics))
        diagnostics["stage"] = "worker_response"
        result["_diagnostics"] = model_facts(diagnostics)
        output = json.dumps(result)
        if len(output) > MAX_RESPONSE - 1:
            raise ValueError("Excessive worker response.")
        print(output)
    except Exception:
        print(json.dumps(_worker_failure(diagnostics).fields))
        sys.exit(1)
