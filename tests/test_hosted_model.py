"""Hosted-only budget and error handling without ADC or network access."""

import json
import os
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

import httpx
from fastapi import Request
from google.adk.models import LlmRequest, LlmResponse
from google.adk.models.google_llm import Gemini
from google.genai import types
from google.genai.errors import APIError
from google.oauth2.credentials import Credentials

from git_agent.agent import root_agent
from src import cloud_review, git_tools
from src.hosted_diagnostics import model_facts
from src.hosted_model import HostedGemini, classify, retry_delay


class BudgetTests(IsolatedAsyncioTestCase):
    async def invoke(self, error, *, deadline=110, partial=False):
        model = HostedGemini.for_review(root_agent.model, deadline)
        requests = []

        async def generate(_self, request, stream):
            requests.append(request)
            if partial:
                yield LlmResponse(partial=True)
            raise error

        with (patch.object(Gemini, "generate_content_async", generate),
              patch("src.hosted_model.monotonic", return_value=0),
              patch("src.hosted_model.asyncio.sleep") as sleep,
              self.assertRaises(type(error))):
            async for _ in model.generate_content_async(LlmRequest()):
                self.fail("Failed attempt yielded output")
        self.assertLessEqual(sleep.await_count, 1)
        facts = model_facts({"provider_calls": model.calls})
        self.assertEqual(facts["attempt_count"], len(requests))
        self.assertNotIn("PRIVATE", json.dumps(facts))
        return facts["provider_calls"][0]

    async def test_persistent_and_permanent_errors(self):
        for status in (429, 500, 502, 503, 504, 400, 401, 403, 404):
            with self.subTest(status=status):
                call = await self.invoke(APIError(status, {"message": "PRIVATE"}))
                self.assertEqual(len(call["attempts"]), 2 if status in (429, 500, 502, 503, 504) else 1)
                self.assertEqual(call["attempts"][0]["upstream_status"], status)
        for error in (httpx.ReadTimeout("PRIVATE"), httpx.ConnectError("PRIVATE"),
                      TimeoutError(), APIError(503, {"status": "PERMISSION_DENIED"}),
                      APIError(500, {"status": ["PRIVATE"]})):
            self.assertEqual(len((await self.invoke(error))["attempts"]), 1)
        self.assertEqual(len((await self.invoke(httpx.ConnectTimeout("PRIVATE")))["attempts"]), 2)

    async def test_partial_and_deadline(self):
        error = APIError(504, {"status": "DEADLINE_EXCEEDED"})
        partial = await self.invoke(error, partial=True)
        self.assertEqual(len(partial["attempts"]), 1)
        self.assertFalse(partial["attempts"][0]["retry_eligible"])
        self.assertEqual(partial["attempts"][0]["timeout_category"], "upstream")
        short = await self.invoke(error, deadline=45)
        self.assertEqual(short["retry_outcome"], "insufficient_time")
        self.assertEqual(len(short["attempts"]), 1)

    async def test_backoff_consumes_budget_and_rechecks_clock(self):
        model = HostedGemini.for_review(root_agent.model, 110)
        clock = [16]
        limits = []

        async def generate(_model, request, stream):
            limits.append(request.config.http_options.timeout)
            clock[0] += 45
            raise APIError(504, {})
            yield  # pragma: no cover

        async def oversleep(delay):
            self.assertTrue(1 <= delay <= 2)
            clock[0] += 5

        with (patch.object(Gemini, "generate_content_async", generate),
              patch("src.hosted_model.monotonic", side_effect=lambda: clock[0]),
              patch("src.hosted_model.asyncio.sleep", oversleep), self.assertRaises(TimeoutError)):
            async for _ in model.generate_content_async(LlmRequest()):
                self.fail()
        self.assertEqual(limits, [45000])
        self.assertEqual(model.calls[0]["duration_ms"], 50000)
        self.assertEqual(model.calls[0]["retry_outcome"], "insufficient_time")

    async def test_real_sdk_transport_and_shared_budget(self):
        # Run both logical turns through ADK, GenAI and HTTPX, replacing only I/O.
        model = HostedGemini.for_review(root_agent.model, 110)
        model.client_kwargs.update(project="fixture-project", location="global",
                                   credentials=Credentials(token="fixture"))
        request = LlmRequest(model=model.model, contents=[types.Content(role="user", parts=[types.Part(text="test")])])
        statuses = iter([429, 200, 503])

        async def send(_client, wire, **kwargs):
            status = next(statuses)
            body = {"error": {"message": "PRIVATE"}} if status != 200 else {
                "candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
            }
            return httpx.Response(status, request=wire, json=body)

        with (patch.object(httpx.AsyncClient, "send", autospec=True, side_effect=send) as transport,
              patch("src.hosted_model.monotonic", return_value=0),
              patch("src.hosted_model.asyncio.sleep") as sleep):
            self.assertEqual(len([item async for item in model.generate_content_async(request)]), 1)
            with self.assertRaises(APIError):
                async for _ in model.generate_content_async(request):
                    self.fail()
            self.assertEqual(transport.await_count, 3)
            sleep.assert_awaited_once()
            self.assertEqual(model.calls[1]["retry_outcome"], "exhausted")

    async def test_second_turn_retry_keeps_single_inspection(self):
        requests = []

        async def generate(_model, request, stream):
            requests.append(request)
            if len(requests) == 2:
                raise APIError(504, {"status": "DEADLINE_EXCEEDED"})
            part = (types.Part.from_function_call(name="inspect_repository", args={})
                    if len(requests) == 1 else types.Part(text="Check resource limits."))
            yield LlmResponse(content=types.Content(role="model", parts=[part]), finish_reason="STOP")

        facts = {}
        with (TemporaryDirectory() as directory, patch.object(git_tools, "CONFIG"),
              patch.object(cloud_review, "compare", return_value=({"success": True, "changes": []}, {})) as compare,
              patch.object(Gemini, "generate_content_async", generate),
              patch("src.hosted_model.asyncio.sleep")):
            repo = Path(directory) / "repository"
            repo.mkdir()
            result = await cloud_review._worker(repo, "owner/project", "main", "feature", facts)
        compare.assert_called_once()
        self.assertEqual(result, {"recommendation": "Check resource limits."})
        self.assertEqual(len(facts["model_calls"]), 2)
        self.assertEqual(model_facts(facts)["attempt_count"], 3)
        self.assertEqual(requests[1].contents, requests[2].contents)
        self.assertEqual(facts["provider_calls"][1]["retry_outcome"], "returned")


class DiagnosticsTests(TestCase):
    def test_untrusted_fields_and_guidance(self):
        error = APIError(429, {}, httpx.Response(429, headers={"Retry-After": "4"}))
        self.assertTrue(4 <= retry_delay(error) <= 5)
        error.response.headers["Retry-After"] = "90"
        self.assertIsNone(retry_delay(error))
        error.code = True
        self.assertFalse(classify(error)["retry_eligible"])
        attempt = {"provider_code": "PRIVATE", "upstream_status": True, "failure_category": [],
                   "timeout_category": "PRIVATE", "retry_eligible": 1, "message": "PRIVATE"}
        call = {"attempts": [attempt], "duration_ms": -1, "retry_outcome": "PRIVATE"}
        self.assertEqual(model_facts({"provider_calls": [call]}),
                         {"attempt_count": 1, "provider_calls": [{"attempts": [{}]}]})
        self.assertEqual(model_facts({"provider_calls": [call] * 3}), {})

    def test_recovery_facts_only_reach_log(self):
        request = Request({"type": "http", "query_string": b"head=feature", "headers": []})
        facts = {"provider_calls": [{"attempts": [{"upstream_status": 502, "extra": "PRIVATE"}, {}],
                                     "retry_outcome": "returned", "duration_ms": 1700}]}
        result = {"_diagnostics": facts, "recommendation": "Checked."}
        with (patch.object(cloud_review, "configured_target", return_value=("owner/project", "main")),
              patch.object(cloud_review, "_run_worker", return_value=result), patch("builtins.print") as log):
            response = cloud_review.review("fixture", request)
        self.assertEqual(json.loads(response.body), {"recommendation": "Checked."})
        record = json.loads(log.call_args.args[0])
        self.assertEqual(record["attempt_count"], 2)
        self.assertEqual(record["outcome"], "completed")
        self.assertGreaterEqual(record["review_duration_ms"], 0)
        self.assertNotIn("PRIVATE", json.dumps(record))
        self.assertNotIn("Checked.", json.dumps(record))

    def test_failure_round_trip(self):
        attempt = classify(APIError(504, {"status": "DEADLINE_EXCEEDED", "message": "PRIVATE"}))
        facts = {"stage": "completion_verification", "failure_reason": "model_error", "model_calls": [{}],
                 "provider_calls": [{"attempts": [attempt], "retry_outcome": "insufficient_time"}]}
        for _ in range(2):
            facts = cloud_review._worker_failure(json.loads(json.dumps(facts))).fields
        self.assertEqual(cloud_review.failure_category(facts), "deadline")
        self.assertEqual(facts["attempt_count"], 1)
        self.assertEqual(facts["provider_calls"][0]["attempts"][0]["provider_code"], "DEADLINE_EXCEEDED")
        self.assertNotIn("PRIVATE", json.dumps(facts))

    def test_worker_timeout_kills_group_and_drains(self):
        with (patch.dict(os.environ, GOOGLE_CLOUD_PROJECT="fixture-project"),
              patch.object(subprocess, "Popen") as popen, patch.object(os, "killpg") as kill,
              self.assertRaises(subprocess.TimeoutExpired)):
            process = popen.return_value.__enter__.return_value
            process.communicate.side_effect = [subprocess.TimeoutExpired("worker", 115), (b"", None)]
            cloud_review._run_worker(Path("."), Path("."), "owner/project", "main", "feature")
        kill.assert_called_once_with(process.pid, signal.SIGKILL)
        self.assertEqual(process.communicate.call_count, 2)
        self.assertIs(popen.call_args.kwargs["stderr"], subprocess.DEVNULL)
