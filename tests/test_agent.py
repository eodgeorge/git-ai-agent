"""Exercise autonomous ADK function calling with real asynchronous inspection."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from google.adk.agents.run_config import RunConfig
from google.adk.models import LlmResponse
from google.adk.models.google_llm import Gemini
from google.adk.runners import InMemoryRunner
from google.genai import types

from git_agent.agent import require_evidence, root_agent
from src.acceptance_session import COMPLETION_KEY, completed_review, review_metadata
from src import git_tools


class AgentTests(IsolatedAsyncioTestCase):
    """Verify tool selection, execution and report delivery under the call limit."""

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.repo = self.base / "repository"
        self.repo.mkdir()
        subprocess.run(
            [git_tools.GIT, "-C", str(self.repo), "init", "-q", "-b", "main"],
            env=git_tools._GIT_ENV, check=True, capture_output=True,
        )
        (self.repo / "notes.txt").write_text("Synthetic lab finding\n")
        self.secret = "YOUR_TOKEN"
        (self.repo / "settings.txt").write_text(f"token: {self.secret}\n")
        self.allowlist = self.base / "repositories.json"
        self.allowlist.write_text(json.dumps([str(self.repo)]))
        config = patch.object(git_tools, "CONFIG", self.allowlist)
        config.start()
        self.addCleanup(config.stop)

    async def asyncSetUp(self) -> None:
        self.runner = await self.enterAsyncContext(
            InMemoryRunner(agent=root_agent, app_name="git_agent")
        )
        self.session = await self.runner.session_service.create_session(
            app_name="git_agent", user_id="fixture",
        )

    async def ask(self, path: Path, *, publication: bool = False):
        """Run one ADK invocation with the same call cap as the local server."""
        return [
            event async for event in self.runner.run_async(
                user_id="fixture", session_id=self.session.id,
                new_message=types.Content(role="user", parts=[
                    types.Part(text=f"publication\n{path}" if publication else str(path)),
                ]),
                run_config=RunConfig(max_llm_calls=2),
            )
        ]

    async def session_document(self) -> dict:
        """Read the persisted ADK view consumed by publication verification."""
        session = await self.runner.session_service.get_session(
            app_name="git_agent", user_id="fixture", session_id=self.session.id,
        )
        return session.model_dump(by_alias=True, mode="json", exclude_none=True)

    def test_model_configuration_and_attempt_budget(self) -> None:
        self.assertEqual(root_agent.model.model, "gemini-3.8-flash")
        self.assertTrue(root_agent.model.client_kwargs["enterprise"])
        self.assertEqual(root_agent.model.client_kwargs["http_options"].timeout, 45_000)
        self.assertEqual(root_agent.model.retry_options.attempts, 1)
        self.assertEqual(root_agent.generate_content_config.max_output_tokens, 4096)
        self.assertIsNone(root_agent.generate_content_config.temperature)
        self.assertEqual(root_agent.generate_content_config.thinking_config.thinking_level, types.ThinkingLevel.LOW)

    async def test_assembled_stop_report_preserves_usage_without_counting_partials(self) -> None:
        calls = 0

        async def mock_model(_model, request, stream=False):
            nonlocal calls
            calls += 1
            if calls == 1:
                yield LlmResponse(
                    content=types.ModelContent(parts=[
                        types.Part.from_function_call(name="inspect_repository", args={})]),
                    finish_reason=types.FinishReason.STOP,
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=250, candidates_token_count=10, thoughts_token_count=55,
                        total_token_count=315))
            else:
                usage = types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=6000, candidates_token_count=212, thoughts_token_count=72,
                    total_token_count=6284)
                for fragment in ("Review ", "the notes.", "the notes."):
                    yield LlmResponse(content=types.ModelContent(parts=[types.Part(text=fragment)]),
                                      partial=True, usage_metadata=usage)
                yield LlmResponse(
                    content=types.ModelContent(parts=[types.Part(text="hidden thought", thought=True),
                                                      types.Part(text="Review the notes.")]),
                    partial=False, usage_metadata=usage, finish_reason=types.FinishReason.STOP)

        with (patch.object(Gemini, "generate_content_async", mock_model),
              patch("git_agent.agent.git_status", return_value={"success": True})):
            events = await self.ask(self.repo)
        self.assertEqual(calls, 2)
        text = [part.text for event in events for part in (event.content.parts if event.content else [])
                if part.text]
        self.assertEqual(text, ["Review the notes."])
        document = await self.session_document()
        self.assertTrue(completed_review(document, "Review the notes."))
        metadata = review_metadata(document, verified=True)
        self.assertEqual(metadata["inspection_status"], "succeeded")
        self.assertEqual(metadata["model_call_count"], 2)
        self.assertEqual(metadata["tools_invoked"], ["inspect_repository"])
        self.assertEqual(metadata["token_counts"], {
            "prompt": 6250, "candidate_output": 222, "thinking": 127, "total": 6599,
        })
        self.assertEqual([entry["finish_reason"] for entry in metadata["model_calls"]], ["STOP", "STOP"])
        self.assertIsNone(metadata["failure_reason"])
        self.assertNotIn("hidden thought", json.dumps(metadata))

    async def test_failed_reports_capture_original_reason_and_available_usage(self) -> None:
        visible = types.ModelContent(parts=[types.Part(text="Unverified draft")])
        cases = (
            ("output_limit", LlmResponse(content=visible, finish_reason=types.FinishReason.MAX_TOKENS)),
            ("missing_finish_reason", LlmResponse(content=visible)),
            ("invalid_finish_reason", LlmResponse(content=visible, finish_reason=types.FinishReason.SAFETY)),
            ("empty_response", LlmResponse(finish_reason=types.FinishReason.STOP)),
            ("interrupted", LlmResponse(content=visible, interrupted=True, finish_reason=types.FinishReason.STOP)),
            ("interrupted", LlmResponse(content=visible, partial=True)),
            ("model_error", LlmResponse(error_code="UPSTREAM", error_message=self.secret)),
            ("model_error", RuntimeError(self.secret)),
            ("unexpected_tool_call", LlmResponse(
                content=types.ModelContent(parts=[types.Part.from_function_call(
                    name="inspect_repository", args={})]), finish_reason=types.FinishReason.STOP)),
        )
        for reason, result in cases:
            with self.subTest(reason=reason, result_type=type(result).__name__):
                self.session = await self.runner.session_service.create_session(app_name="git_agent", user_id="fixture")
                count = 0

                async def mock_model(_model, request, stream=False):
                    nonlocal count
                    count += 1
                    if count == 1:
                        yield LlmResponse(
                            content=types.ModelContent(parts=[
                                types.Part.from_function_call(name="inspect_repository", args={})]),
                            finish_reason=types.FinishReason.STOP)
                    elif isinstance(result, Exception):
                        raise result
                    else:
                        yield result.model_copy(update={"usage_metadata":
                            types.GenerateContentResponseUsageMetadata(candidates_token_count=103)})

                with (patch.object(Gemini, "generate_content_async", mock_model),
                      patch("git_agent.agent.git_status", return_value={"success": True}) as inspect):
                    events = await self.ask(self.repo)
                    inspect.assert_called_once()
                self.assertEqual(count, 2)
                self.assertFalse(any(event.actions.state_delta.get(COMPLETION_KEY) for event in events))
                document = await self.session_document()
                self.assertFalse(completed_review(document, "Unverified draft"))
                metadata = review_metadata(document, verified=False)
                self.assertEqual(metadata["failure_reason"], reason)
                self.assertEqual(metadata["model_call_count"], 2)
                self.assertIsNone(metadata["token_counts"]["candidate_output"])
                self.assertIsNone(metadata["token_counts"]["total"])
                latest = metadata["model_calls"][-1]
                self.assertEqual(latest["finish_reason"], getattr(result, "finish_reason", None))
                self.assertEqual(latest["token_counts"]["candidate_output"],
                                 None if isinstance(result, Exception) else 103)
                self.assertNotIn(self.secret, json.dumps(metadata))

    async def test_publication_provider_requests(self):
        from google.auth.credentials import AnonymousCredentials
        from google.genai import Client

        requests = []

        async def respond(method, path, body, options):
            requests.append(body)
            part = ({"functionCall": {"name": "inspect_repository", "args": {}}, "thoughtSignature": "YWJj"}
                    if len(requests) == 1 else {"text": "Review five changes."})
            return types.HttpResponse(body=json.dumps({"candidates": [{
                "content": {"role": "model", "parts": [part]}, "finishReason": "STOP",
            }]}))

        evidence = {"success": True, "changes": [{"path": f"{i}.txt"} for i in range(5)]}
        with (Client(enterprise=True, credentials=AnonymousCredentials(), project="fixture", location="global") as client,
              patch.object(client._api_client, "async_request", respond),
              patch.object(Gemini, "api_client", client),
              patch("git_agent.agent.inspection_for_publication", return_value=evidence) as inspect):
            await self.ask(self.repo, publication=True)

        inspect.assert_called_once_with(str(self.repo))
        first, second = requests
        self.assertIn("Call inspect_repository exactly once", str(first["systemInstruction"]))
        self.assertNotIn("toolConfig", first)
        self.assertEqual(first["tools"][0]["functionDeclarations"][0]["name"], "inspect_repository")
        self.assertEqual(second["tools"], first["tools"])
        self.assertEqual(second["toolConfig"], {"functionCallingConfig": {"mode": "NONE"}})
        instruction = str(second["systemInstruction"])
        self.assertIn("already been collected", instruction)
        self.assertIn("only a final textual", instruction)
        self.assertNotIn("Call inspect_repository", instruction)
        _, call, result = second["contents"]
        self.assertEqual(call["parts"][0]["thoughtSignature"], "YWJj")
        self.assertEqual(result["parts"][0]["functionResponse"]["response"], evidence)
        self.assertNotIn(str(self.repo), json.dumps(requests))
        self.assertTrue(completed_review(await self.session_document(), "Review five changes."))

    async def test_publication_rejects_mixed_or_streamed_report_calls(self):
        for partial in (False, True):
            with self.subTest(partial=partial):
                self.session = await self.runner.session_service.create_session(app_name="git_agent", user_id="fixture")
                requests = []

                async def generate(_model, request, stream=False):
                    requests.append(request)
                    tool = types.Part.from_function_call(name="inspect_repository", args={})
                    draft = types.Part(text="Unverified draft")
                    if len(requests) == 1:
                        parts = [tool]
                    elif partial:
                        yield LlmResponse(content=types.ModelContent(parts=[tool]), partial=True)
                        parts = [draft]
                    else:
                        parts = [draft, tool]
                    yield LlmResponse(content=types.ModelContent(parts=parts), finish_reason=types.FinishReason.STOP)

                with (patch.object(Gemini, "generate_content_async", generate),
                      patch("git_agent.agent.inspection_for_publication", return_value={"success": True}) as inspect):
                    events = await self.ask(self.repo, publication=True)
                inspect.assert_called_once_with(str(self.repo))
                self.assertEqual(len(requests), 2)
                self.assertFalse(any(event.actions.state_delta.get(COMPLETION_KEY) for event in events))
                document = await self.session_document()
                self.assertFalse(completed_review(document))
                self.assertNotIn("Unverified draft", json.dumps(document))
                self.assertEqual(review_metadata(document, verified=False)["failure_reason"], "unexpected_tool_call")

    async def test_autonomous_inspection_and_final_report(self) -> None:
        requests = []

        async def mock_model(_model, request, stream=False):
            requests.append(request)
            if len(requests) == 1:
                part = types.Part.from_function_call(name="inspect_repository", args={})
                part.thought_signature = b"fixture-signature"
            else:
                part = types.Part(text="Mocked review of notes.txt")
            yield LlmResponse(
                content=types.Content(role="model", parts=[part]), finish_reason=types.FinishReason.STOP,
            )

        with (
            patch.object(Gemini, "generate_content_async", mock_model),
            patch("git_agent.agent.git_status", wraps=git_tools.git_status) as inspect,
        ):
            rejected = await self.ask(self.base)
            self.assertIn("not authorised", rejected[-1].content.parts[0].text)
            self.assertEqual(requests, [])
            inspect.assert_not_called()
            reviewed = await self.ask(self.repo)
            inspect.assert_called_once_with(str(self.repo))

        self.assertTrue(reviewed[-1].is_final_response())
        self.assertEqual(reviewed[-1].content.parts[0].text, "Mocked review of notes.txt")
        session = await self.runner.session_service.get_session(
            app_name="git_agent", user_id="fixture", session_id=self.session.id,
        )
        self.assertTrue(completed_review(
            session.model_dump(by_alias=True, mode="json", exclude_none=True), "Mocked review of notes.txt",
        ))
        self.assertEqual(len(requests), 2)
        first, second = requests
        declaration, = first.config.tools[0].function_declarations
        self.assertEqual(declaration.name, "inspect_repository")
        self.assertFalse(declaration.parameters and declaration.parameters.properties)
        self.assertIsNone(first.config.tool_config)
        self.assertEqual(second.config.tools, first.config.tools)
        self.assertEqual(second.config.tool_config.function_calling_config.mode, "NONE")
        self.assertEqual(second.contents[-2].parts[-1].thought_signature, b"fixture-signature")
        payload = second.contents[-1].parts[0].function_response.response
        self.assertEqual(payload["branch"], "main")
        changes = {item["path"]: item for item in payload["changes"]}
        self.assertEqual(changes["notes.txt"]["evidence"]["untracked"], "Synthetic lab finding\n")
        self.assertEqual(changes["settings.txt"]["recommendation"], "exclude")
        self.assertNotIn("evidence", changes["settings.txt"])
        for request in requests:
            contents = str(request.contents)
            self.assertNotIn(str(self.base), contents)
            self.assertNotIn(self.secret, contents)

    async def test_unverified_reports_and_invalid_tool_calls_are_rejected(self) -> None:
        call = types.Part.from_function_call(name="inspect_repository", args={})
        invalid_cases = (
            [types.Part(text="Speculative report")],
            [call, call.model_copy()],
            [types.Part.from_function_call(name="inspect_repository", args={"path": "/other"})],
        )
        with patch("git_agent.agent.git_status", wraps=git_tools.git_status) as inspect:
            for parts in invalid_cases:
                async def mock_model(_model, request, stream=False):
                    yield LlmResponse(content=types.Content(role="model", parts=parts))

                with patch.object(Gemini, "generate_content_async", mock_model):
                    events = await self.ask(self.repo)
                self.assertIn("No repository evidence", events[-1].content.parts[0].text)
            inspect.assert_not_called()

    async def test_tool_reauthorises_if_allowlist_changes(self) -> None:
        async def mock_model(_model, request, stream=False):
            self.allowlist.write_text("[]")
            part = types.Part.from_function_call(name="inspect_repository", args={})
            yield LlmResponse(content=types.Content(role="model", parts=[part]))

        with (
            patch.object(Gemini, "generate_content_async", mock_model),
            patch.object(git_tools, "_git", wraps=git_tools._git) as git,
        ):
            events = await self.ask(self.repo)
            git.assert_not_called()
        self.assertIn("not authorised", events[-1].content.parts[0].text)
        self.assertNotIn(COMPLETION_KEY, events[-1].actions.state_delta)
        metadata = review_metadata(await self.session_document(), verified=False)
        self.assertEqual(metadata["inspection_status"], "failed")
        self.assertEqual(metadata["failure_reason"], "inspection_failed")
        self.assertEqual(metadata["model_call_count"], 1)

    def test_partial_and_truncated_reports_do_not_complete(self) -> None:
        text = types.Content(role="model", parts=[types.Part(text="Incomplete report")])
        context = Mock(custom_metadata={"local_git_review": {"success": True}}, state={})
        self.assertIsNone(require_evidence(context, LlmResponse(content=text, partial=True)).content)
        self.assertEqual(context.state, {})

        response = require_evidence(
            context, LlmResponse(content=text, finish_reason=types.FinishReason.MAX_TOKENS),
        )
        self.assertEqual(response.content.parts[0].text, "The report did not complete after inspection.")
        self.assertEqual(context.state, {})

    async def test_local_resolution_never_enters_publication_model_requests(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from src.publication import _resolve
        from src.publication_repo import repository_state

        field = "password"
        marker = "synthetic-private-marker"
        (self.repo / "sample.txt").write_text(f"{field}={marker}\n")
        out = StringIO()
        with (patch("sys.stdin.isatty", return_value=True), redirect_stdout(out),
              patch("builtins.input", side_effect=lambda _: "RESOLVE FIXTURE " +
                    out.getvalue().split("Finding ID ")[-1].splitlines()[0])):
            decision, = _resolve(repository_state(str(self.repo)), "sample.txt")
        requests = []

        async def mock_model(_model, request, stream=False):
            requests.append([part.model_dump_json() for part in request.contents])
            part = (types.Part.from_function_call(name="inspect_repository", args={})
                    if len(requests) == 1 else types.Part(text="Review the files locally."))
            yield LlmResponse(content=types.Content(role="model", parts=[part]),
                              finish_reason=types.FinishReason.STOP)

        with patch.object(Gemini, "generate_content_async", mock_model):
            events = await self.ask(self.repo, publication=True)
        self.assertTrue(events[-1].actions.state_delta[COMPLETION_KEY])
        self.assertEqual(len(requests), 2)
        payload = json.dumps(requests)
        self.assertIn("sample.txt", payload)
        self.assertIn("Synthetic lab finding", payload)
        for withheld in (marker, decision.digest, decision.finding_id, decision.justification):
            self.assertNotIn(withheld, payload)

    async def test_uninitialised_publication_review_is_read_only(self) -> None:
        project = self.base / "uninitialised"
        project.mkdir()
        (project / "README.txt").write_text("Example project.")
        self.allowlist.write_text(json.dumps([str(project)]))
        requests = []

        async def mock_model(_model, request, stream=False):
            requests.append(request)
            part = (types.Part.from_function_call(name="inspect_repository", args={})
                    if len(requests) == 1 else types.Part(text="Initialise on main after approval."))
            yield LlmResponse(content=types.Content(role="model", parts=[part]),
                              finish_reason=types.FinishReason.STOP)

        with patch.object(Gemini, "generate_content_async", mock_model):
            events = await self.ask(project, publication=True)
        self.assertEqual(len(requests), 2)
        self.assertTrue(events[-1].actions.state_delta[COMPLETION_KEY])
        evidence = requests[-1].contents[-1].parts[0].function_response.response
        self.assertFalse(evidence["initialised"])
        self.assertEqual(evidence["branch"], "main")
        self.assertFalse((project / ".git").exists())
