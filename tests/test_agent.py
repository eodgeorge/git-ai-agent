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
from src.acceptance_session import COMPLETION_KEY, completed_review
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
        self.secret = "fixture-token-value"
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
        self.assertIsNone(second.config.tools)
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
