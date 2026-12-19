"""Validate hosted model facts at both ends of the worker pipe."""

from src.acceptance_session import MAX_MODEL_CALLS

PROVIDER_CODES = (
    "CANCELLED", "UNKNOWN", "INVALID_ARGUMENT", "DEADLINE_EXCEEDED", "NOT_FOUND",
    "ALREADY_EXISTS", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "FAILED_PRECONDITION",
    "ABORTED", "OUT_OF_RANGE", "UNIMPLEMENTED", "INTERNAL", "UNAVAILABLE",
    "DATA_LOSS", "UNAUTHENTICATED",
)


def model_facts(data: dict) -> dict:
    calls = data.get("provider_calls")
    if not isinstance(calls, list) or len(calls) > MAX_MODEL_CALLS:
        return {}
    safe = []
    count = 0
    for call in calls:
        if not isinstance(call, dict):
            return {}
        attempts = call.get("attempts")
        if not isinstance(attempts, list) or len(attempts) > 2:
            return {}
        count += len(attempts)
        if count > MAX_MODEL_CALLS + 1:
            return {}
        entries = []
        for attempt in attempts:
            if not isinstance(attempt, dict):
                return {}
            fields = {}
            for name, choices in (
                ("failure_category", ("application", "provider", "authentication", "authorization",
                                      "rate_limit", "invalid_request", "transport", "deadline")),
                ("provider_code", PROVIDER_CODES),
                ("timeout_category", ("model", "transport", "upstream")),
            ):
                if attempt.get(name) in choices:
                    fields[name] = attempt[name]
            if type(status := attempt.get("upstream_status")) is int and 400 <= status <= 599:
                fields["upstream_status"] = status
            if type(eligible := attempt.get("retry_eligible")) is bool:
                fields["retry_eligible"] = eligible
            entries.append(fields)
        item = {"attempts": entries}
        if type(duration := call.get("duration_ms")) is int and 0 <= duration <= 115000:
            item["duration_ms"] = duration
        if call.get("retry_outcome") in ("none", "returned", "failed", "declined", "exhausted", "insufficient_time"):
            item["retry_outcome"] = call["retry_outcome"]
        safe.append(item)
    return {"provider_calls": safe, "attempt_count": count}
