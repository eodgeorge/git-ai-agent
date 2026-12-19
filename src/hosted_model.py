"""One non-streaming Gemini retry budget per isolated hosted runner."""

import asyncio
import random
from time import monotonic

import httpx
from google.adk.models.google_llm import Gemini
from google.auth.exceptions import GoogleAuthError
from google.genai import types
from google.genai.errors import APIError
from pydantic import PrivateAttr

from src.acceptance_session import MAX_MODEL_CALLS
from src.hosted_diagnostics import PROVIDER_CODES

TRANSIENT = {
    429: ("RESOURCE_EXHAUSTED",),
    500: ("INTERNAL", "UNKNOWN"),
    502: ("UNAVAILABLE",),
    503: ("UNAVAILABLE",),
    504: ("DEADLINE_EXCEEDED",),
}
MIN_RETRY_SECONDS = 15
FINAL_TURN_RESERVE = 30


def classify(error: Exception) -> dict:
    """Never stringify exceptions or retain arbitrary provider data."""
    facts = {"failure_category": "application", "retry_eligible": False}
    if isinstance(error, APIError):
        status = error.code
        code = error.status
        facts["failure_category"] = "provider"
        if type(status) is int and 400 <= status <= 599:
            facts["upstream_status"] = status
            facts["failure_category"] = {
                400: "invalid_request", 401: "authentication", 403: "authorization",
                429: "rate_limit", 504: "deadline",
            }.get(status, "provider")
            if status == 504:
                facts["timeout_category"] = "upstream"
            facts["retry_eligible"] = status in TRANSIENT and (
                code is None or type(code) is str and code in TRANSIENT[status]
            )
        if type(code) is str and code in PROVIDER_CODES:
            facts["provider_code"] = code
    elif isinstance(error, GoogleAuthError):
        facts["failure_category"] = "authentication"
    elif isinstance(error, httpx.TimeoutException):
        facts.update(failure_category="transport", timeout_category="transport",
                     retry_eligible=isinstance(error, httpx.ConnectTimeout))
    elif isinstance(error, httpx.TransportError):
        facts["failure_category"] = "transport"
    elif isinstance(error, TimeoutError):
        facts.update(failure_category="deadline", timeout_category="model")
    return facts


def retry_delay(error: Exception) -> float | None:
    """Decline ambiguous or long provider instructions instead of shortening them."""
    delay = 2 if isinstance(error, APIError) and error.code == 429 else 1
    if isinstance(error, APIError):
        headers = getattr(error.response, "headers", {})
        if not isinstance(headers, (dict, httpx.Headers)):
            return None
        value = headers.get("retry-after", headers.get("Retry-After"))
        if value is not None:
            if type(value) is not str or value not in ("0", "1", "2", "3", "4"):
                return None
            delay = max(delay, int(value))
        # Structured hints and quota violations require separate interpretation.
        if not isinstance(error.details, dict):
            return None
        body = error.details.get("error", error.details)
        if not isinstance(body, dict) or body.get("details"):
            return None
    return delay + random.uniform(0, 1)


class HostedGemini(Gemini):
    """Keep physical attempts outside session state and ADK's logical call count."""

    _deadline: float = PrivateAttr()
    _retried: bool = PrivateAttr(default=False)
    _calls: list = PrivateAttr(default_factory=list)

    @classmethod
    def for_review(cls, model: Gemini, deadline: float):
        options = model.client_kwargs["http_options"].model_copy(update={
            "async_client_args": {"follow_redirects": False},
        })
        instance = cls(model=model.model, retry_options=types.HttpRetryOptions(attempts=1),
                       client_kwargs={**model.client_kwargs, "http_options": options})
        instance._deadline = deadline
        return instance

    @property
    def calls(self):
        return self._calls

    async def generate_content_async(self, llm_request, stream=False):
        if stream or len(self.calls) >= MAX_MODEL_CALLS:
            raise ValueError("Unsupported hosted invocation.")
        started = monotonic()
        attempts = []
        call = {"attempts": attempts, "retry_outcome": "none"}
        self.calls.append(call)
        reserve = FINAL_TURN_RESERVE if len(self.calls) == 1 else 0
        try:
            while True:
                # ADK mutates requests during preprocessing. Start each attempt fresh.
                request = llm_request.model_copy(deep=True)
                remaining = self._deadline - monotonic() - reserve
                limit = min(self.client_kwargs["http_options"].timeout / 1000, remaining)
                if limit <= 0 or (attempts and limit < MIN_RETRY_SECONDS):
                    call["retry_outcome"] = "insufficient_time"
                    raise TimeoutError
                request.config.http_options = types.HttpOptions(
                    timeout=max(1, int(limit * 1000)), retry_options=types.HttpRetryOptions(attempts=1),
                )
                request.config.automatic_function_calling = types.AutomaticFunctionCallingConfig(disable=True)
                attempt = {}
                attempts.append(attempt)
                responses = []
                try:
                    async with asyncio.timeout(limit):
                        async for response in super().generate_content_async(request, stream=False):
                            responses.append(response)
                except Exception as error:
                    attempt.update(classify(error))
                    if responses:
                        attempt["retry_eligible"] = False
                    if not attempt["retry_eligible"]:
                        call["retry_outcome"] = "failed" if len(attempts) > 1 else "declined"
                        raise
                    if self._retried:
                        call["retry_outcome"] = "failed" if len(attempts) > 1 else "exhausted"
                        raise
                    delay = retry_delay(error)
                    if delay is None:
                        call["retry_outcome"] = "declined"
                        raise
                    if self._deadline - monotonic() - reserve < delay + MIN_RETRY_SECONDS:
                        call["retry_outcome"] = "insufficient_time"
                        raise
                    self._retried = True
                    await asyncio.sleep(delay)
                    continue
                if len(attempts) > 1:
                    call["retry_outcome"] = "returned"
                break
        finally:
            call["duration_ms"] = int((monotonic() - started) * 1000)
        for response in responses:
            yield response
