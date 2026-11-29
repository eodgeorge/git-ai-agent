"""Create and verify a fresh, local ADK acceptance session."""

import argparse
import json
from pathlib import Path
import sys
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

COMPLETION_KEY = "git_ai_review_completed"
_SESSION_URL = "http://127.0.0.1:8080/apps/git_agent/users/cli-user/sessions"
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
    responses = [
        part["functionResponse"]
        for event in events[:-1]
        if event.get("invocationId") == report["invocationId"]
        and event.get("author") == "git_agent"
        for part in (event.get("content") or {}).get("parts") or []
        if part.get("functionResponse", {}).get("name") == "inspect_repository"
    ]
    if len(responses) != 1 or (responses[0].get("response") or {}).get("success") is not True:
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
