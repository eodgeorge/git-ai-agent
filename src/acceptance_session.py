"""Create and verify a fresh, local ADK acceptance session."""

import argparse
import json
from pathlib import Path
import sys
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

COMPLETION_KEY = "git_ai_review_completed"
METADATA_KEY = "git_ai_review_metadata"
MODEL = "gemini-3.8-flash"
THINKING_LEVEL = "LOW"
MAX_OUTPUT_TOKENS = 4096
MAX_MODEL_CALLS = 2
TOKEN_FIELDS = {
    "prompt": "prompt_token_count",
    "candidate_output": "candidates_token_count",
    "thinking": "thoughts_token_count",
    "total": "total_token_count",
}
FAILURES = {
    "output_limit": "The model reported that it reached its output limit.",
    "missing_finish_reason": "The model did not supply a completion reason.",
    "invalid_finish_reason": "The model supplied a completion reason other than STOP.",
    "interrupted": "The model response was interrupted.",
    "empty_response": "The model returned no visible recommendation text.",
    "unexpected_tool_call": "The model requested an unexpected tool call.",
    "model_error": "The model request failed.",
    "inspection_failed": "A successful repository inspection could not be verified.",
    "call_limit": "The review reached the two-call limit.",
    "session_lost": "The local server lost the verified session before invocation. Keep the same server running and start a fresh publication plan.",
    "execution_error": "The local recommendation command failed.",
    "timeout": "The local recommendation command timed out.",
    "verification_failed": "The recommendation could not be verified against the local session.",
}


def review_metadata(session: dict, *, verified: bool, failure: str | None = None) -> dict:
    """Select safe per-attempt facts from the existing verification response."""
    events = session.get("events")
    events = events if isinstance(events, list) else []
    latest = next((event.get("invocationId") for event in reversed(events)
                   if isinstance(event, dict) and event.get("invocationId")), None)
    snapshot = next((
        item for event in reversed(events)
        if isinstance(event, dict) and event.get("author") == "git_agent" and not event.get("partial")
        and latest and event.get("invocationId") == latest
        and isinstance(actions := event.get("actions"), dict)
        and isinstance(delta := actions.get("stateDelta"), dict)
        and isinstance(item := delta.get(METADATA_KEY), dict)
    ), {})
    raw_calls = snapshot.get("calls")
    calls = []
    if isinstance(raw_calls, list) and len(raw_calls) <= MAX_MODEL_CALLS and all(
        isinstance(call, dict) for call in raw_calls
    ):
        for entry in raw_calls:
            usage = entry.get("token_counts")
            counts = {
                field: value if type(value := usage.get(field) if isinstance(usage, dict) else None) is int
                and value >= 0 else None
                for field in TOKEN_FIELDS
            }
            reason = entry.get("finish_reason")
            # The agent records only SDK enum values, never backend error messages.
            if not isinstance(reason, str) or not reason.isascii() or not reason.replace("_", "").isupper()                     or not reason.replace("_", "").isalnum() or len(reason) > 64:
                reason = None
            calls.append({"finish_reason": reason, "token_counts": counts})
    counted = isinstance(raw_calls, list) and len(calls) == len(raw_calls)
    complete_usage = (
        counted and all(entry.get("usage_complete") is True for entry in raw_calls)
        and (verified or snapshot.get("failure") is not None
             or snapshot.get("inspection") == "succeeded" and len(calls) == MAX_MODEL_CALLS)
    )
    recorded_failure = snapshot.get("failure")
    tools = snapshot.get("tools")
    inspection = snapshot.get("inspection")
    return {
        "model": MODEL,
        "thinking_level": THINKING_LEVEL,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "max_model_calls": MAX_MODEL_CALLS,
        "model_call_count": len(calls) if counted else None,
        "tools_invoked": ["inspect_repository"] if tools == ["inspect_repository"] else [] if tools == [] else None,
        "model_calls": calls if counted else None,
        "token_counts": {
            field: sum(values) if complete_usage and values and all(value is not None for value in values) else None
            for field in TOKEN_FIELDS
            for values in ([call["token_counts"][field] for call in calls],)
        },
        "inspection_status": inspection if inspection in ("not_started", "started", "succeeded", "failed") else None,
        "recommendation_completed": verified,
        "failure_reason": None if verified else (
            recorded_failure if isinstance(recorded_failure, str) and recorded_failure in FAILURES
            else failure or "verification_failed"
        ),
    }
ADK_URL = "http://127.0.0.1:8080"
ADK_APP = "git_agent"
# The installed Agents CLI ADK transport uses this fixed user for /run_sse.
ADK_USER = "cli-user"
_SESSION_URL = f"{ADK_URL}/apps/{ADK_APP}/users/{ADK_USER}/sessions"
_MAX_RESPONSE = 2 * 1024 * 1024


def _request(url: str, *, create: bool = False) -> dict:
    """Read bounded session JSON over loopback without proxy discovery."""
    request = Request(url, data=b"{}" if create else None,
                      headers={"Content-Type": "application/json"})
    with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
        raw = response.read(_MAX_RESPONSE + 1)
    if len(raw) > _MAX_RESPONSE:
        raise ValueError("Session response exceeded its size limit")
    document = json.loads(raw)
    if not isinstance(document, dict):
        raise ValueError("Invalid session response")
    return document


def completed_review(session: dict, transcript: str | None = None) -> bool:
    """Require a successful inspection and a completed report in the same turn."""
    events = session.get("events")
    if not events or not isinstance(events, list):
        return False
    report = events[-1]
    content = report.get("content") or {}
    if (
        report.get("author") != "git_agent" or content.get("role") != "model"
        or not report.get("invocationId") or report.get("partial")
        or report.get("errorCode") or report.get("errorMessage") or report.get("interrupted")
        or report.get("finishReason") != "STOP"
        or (report.get("actions") or {}).get("stateDelta", {}).get(COMPLETION_KEY) is not True
        or not any(part.get("text", "").strip() and not part.get("thought")
                   for part in content.get("parts") or [])
    ):
        return False
    earlier = [
        event for event in events[:-1] if event.get("invocationId") == report["invocationId"]
        and event.get("author") == "git_agent" and not event.get("partial")
    ]
    if any((event.get("actions") or {}).get("stateDelta", {}).get(COMPLETION_KEY) is True
           for event in earlier):
        return False
    calls = [
        part["functionCall"] for event in earlier
        for part in (event.get("content") or {}).get("parts") or [] if "functionCall" in part
    ]
    if (len(calls) > 1 or any(call.get("name") != "inspect_repository" or call.get("args") for call in calls)
            or any(part.get("functionCall") or part.get("functionResponse") for part in content["parts"])):
        return False
    responses = [
        part["functionResponse"] for event in earlier
        for part in (event.get("content") or {}).get("parts") or [] if "functionResponse" in part
    ]
    if (len(responses) != 1 or responses[0].get("name") != "inspect_repository"
            or (responses[0].get("response") or {}).get("success") is not True):
        return False
    if transcript is None:
        return True
    offset = 0
    for part in content["parts"]:
        if not part.get("thought") and (text := part.get("text", "").strip()):
            offset = transcript.find(text, offset)
            if offset == -1:
                return False
            offset += len(text)
    return True


def main() -> int:
    """Print a fresh session ID or verify its structured completion."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("create", "verify"))
    parser.add_argument("session_id", nargs="?")
    parser.add_argument("log_file", nargs="?", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "create":
            session_id = _request(_SESSION_URL, create=True).get("id")
            if not isinstance(session_id, str) or not session_id:
                raise ValueError("Missing session ID")
            print(session_id)
        else:
            if not args.session_id or not args.log_file:
                raise ValueError("Missing session ID or captured output")
            session = _request(f"{_SESSION_URL}/{quote(args.session_id, safe='')}")
            with args.log_file.open(encoding="utf-8") as log:
                transcript = log.read(_MAX_RESPONSE + 1)
            if (len(transcript) > _MAX_RESPONSE or session.get("id") != args.session_id
                    or not completed_review(session, transcript)):
                print("Could not confirm a successful inspection and delivered report.", file=sys.stderr)
                return 3
    except (OSError, ValueError, TypeError, AttributeError):
        print("Could not establish or verify the local ADK session.", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
