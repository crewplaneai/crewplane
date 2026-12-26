import time
from dataclasses import replace
from pathlib import Path
from tempfile import mkdtemp
from unittest.mock import patch

import pytest

from crewplane.adapters.invokers.mock import (
    MemoryExtractionMockAdapter,
    MockInvokerAdapter,
)
from crewplane.architecture.contracts import InvocationContext
from crewplane.architecture.contracts.invocation_failures import InvocationFailureError
from crewplane.core.config import AgentConfig
from crewplane.core.memory.candidates import parse_candidates
from crewplane.core.workflow.keywords import ProviderRole
from crewplane.runtime.agent import failures
from crewplane.runtime.execution.activity.events import failure_event_fields
from crewplane.runtime.execution.consensus import (
    VERDICT_NO_FINDINGS,
    ParsedReviewResult,
    parse_review_result,
    render_review_contract,
)
from crewplane.runtime.execution.provider_call.display import (
    ProviderCallDisplay,
    invoke_with_display,
)
from crewplane.version import SCHEMA_VERSION
from tests.integration.adapters.mock_invoker.mock_invoker_test_case import (
    MockInvokerAdapterTestCase,
)


class MockInvokerOutputModeTests(MockInvokerAdapterTestCase):
    @pytest.fixture(autouse=True)
    def temporary_directory_root(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path

    async def test_default_options_write_lorem_output(self) -> None:
        adapter = MockInvokerAdapter()
        invoker = adapter.create_invoker(
            config=self._build_config(),
            options=self._options(),
        )
        tmp_dir = mkdtemp(dir=self.tmp_path)
        output_file = Path(tmp_dir) / "out.md"
        await invoker.invoke(
            config=AgentConfig(cli_cmd=["echo"], default_model="model-a"),
            model="model-a",
            prompt="hello world",
            output_file=output_file,
            cwd=(output_file).parent,
            invocation_context=self._context(),
        )
        text = output_file.read_text(encoding="utf-8")

        self.assertIn("# Mock Invocation Output", text)
        self.assertIn("- Node: node.a", text)
        self.assertIn("## Summary", text)

    async def test_lorem_keeps_extraction_examples_in_ordinary_prompts(self) -> None:
        config = self._build_config()
        invoker = MockInvokerAdapter().create_invoker(
            config=config, options=self._options()
        )
        example = f'```crewplane-memory-candidates\n{{"schema_version":"{SCHEMA_VERSION}","lessons":[]}}\n```'
        for node, prompt, findings in (
            ("extract", f"Review this example.\n{example}", False),
            ("other", example, False),
            ("extract", f"{example}\nReview this format.", False),
            ("extract", f"{example}\nReview this format.", True),
        ):
            output = self.tmp_path / f"{node}.md"
            await invoker.invoke(
                config.agents["alpha"],
                "model-a",
                prompt,
                output,
                self.tmp_path,
                invocation_context=replace(
                    self._context(), node_id=node, findings_enabled=findings
                ),
            )
            rendered = output.read_text(encoding="utf-8")
            self.assertIn("# Mock Invocation Output", rendered)
            self.assertEqual(rendered.count("<!-- findings -->"), int(findings))

    async def test_default_options_accept_none_model(self) -> None:
        adapter = MockInvokerAdapter()
        invoker = adapter.create_invoker(
            config=self._build_config(),
            options=self._options(),
        )
        tmp_dir = mkdtemp(dir=self.tmp_path)
        output_file = Path(tmp_dir) / "out.md"
        await invoker.invoke(
            config=AgentConfig(cli_cmd=["echo"]),
            model=None,
            prompt="hello world",
            output_file=output_file,
            cwd=(output_file).parent,
            invocation_context=self._context(),
        )
        text = output_file.read_text(encoding="utf-8")

        self.assertIn("# Mock Invocation Output", text)

    async def test_echo_mode_writes_prompt_exactly(self) -> None:
        adapter = MockInvokerAdapter()
        invoker = adapter.create_invoker(
            config=self._build_config(),
            options=self._options(output_mode="echo"),
        )
        prompt = "exact prompt\nline two"
        tmp_dir = mkdtemp(dir=self.tmp_path)
        output_file = Path(tmp_dir) / "echo.md"
        await invoker.invoke(
            config=AgentConfig(cli_cmd=["echo"], default_model="model-a"),
            model="model-a",
            prompt=prompt,
            output_file=output_file,
            cwd=(output_file).parent,
            invocation_context=InvocationContext(
                node_id="node.echo",
                task_id="alpha_executor_0",
                provider="alpha",
                role=ProviderRole.EXECUTOR,
                round_num=1,
                findings_enabled=True,
            ),
        )
        self.assertEqual(output_file.read_text(encoding="utf-8"), prompt)

    async def test_echo_mode_scopes_empty_lessons_to_extraction_adapter(self) -> None:
        config = self._build_config()
        prompt = "Extract lessons from these answers."
        for adapter in (MockInvokerAdapter, MemoryExtractionMockAdapter):
            invoker = adapter.create_invoker(config, self._options(output_mode="echo"))
            output = self.tmp_path / f"{adapter.__name__}.md"
            await invoker.invoke(
                config.agents["alpha"],
                "model-a",
                prompt,
                output,
                self.tmp_path,
                invocation_context=replace(self._context(), node_id="extract"),
            )
            rendered = output.read_text(encoding="utf-8")
            if adapter is MemoryExtractionMockAdapter:
                self.assertEqual(parse_candidates(rendered).lessons, ())
            else:
                self.assertEqual(rendered, prompt)

    async def test_echo_mode_writes_structured_review_contract_for_reviewer(
        self,
    ) -> None:
        adapter = MockInvokerAdapter()
        invoker = adapter.create_invoker(
            config=self._build_config(),
            options=self._options(output_mode="echo"),
        )
        prompt = "review this output"
        tmp_dir = mkdtemp(dir=self.tmp_path)
        output_file = Path(tmp_dir) / "review.md"
        await invoker.invoke(
            config=AgentConfig(cli_cmd=["echo"], default_model="model-a"),
            model="model-a",
            prompt=prompt,
            output_file=output_file,
            cwd=(output_file).parent,
            invocation_context=self._context(role=ProviderRole.REVIEWER),
        )
        text = output_file.read_text(encoding="utf-8")

        self.assertNotEqual(text, prompt)
        self.assertEqual(parse_review_result(text).verdict, VERDICT_NO_FINDINGS)
        self.assertEqual(
            text,
            render_review_contract(
                ParsedReviewResult(
                    verdict=VERDICT_NO_FINDINGS,
                    major_issues="None",
                    minor_issues="None",
                    nitpicks="None",
                )
            ),
        )

    async def test_lorem_mode_adds_findings_block_when_enabled(self) -> None:
        adapter = MockInvokerAdapter()
        invoker = adapter.create_invoker(
            config=self._build_config(),
            options=self._options(output_mode="lorem", seed=42),
        )
        tmp_dir = mkdtemp(dir=self.tmp_path)
        output_file = Path(tmp_dir) / "out.md"
        await invoker.invoke(
            config=AgentConfig(cli_cmd=["echo"], default_model="model-a"),
            model="model-a",
            prompt="review the repository",
            output_file=output_file,
            cwd=(output_file).parent,
            invocation_context=InvocationContext(
                node_id="review.context",
                task_id="alpha_executor_0",
                provider="alpha",
                role=ProviderRole.EXECUTOR,
                round_num=1,
                findings_enabled=True,
            ),
        )

        text = output_file.read_text(encoding="utf-8")

        self.assertEqual(text.count("<!-- findings -->"), 1)
        self.assertIn("<!-- /findings -->", text)
        self.assertIn("Synthetic finding for review.context", text)

    async def test_lorem_mode_writes_structured_review_contract_for_reviewer(
        self,
    ) -> None:
        adapter = MockInvokerAdapter()
        invoker = adapter.create_invoker(
            config=self._build_config(),
            options=self._options(output_mode="lorem", seed=42),
        )
        tmp_dir = mkdtemp(dir=self.tmp_path)
        output_file = Path(tmp_dir) / "review.md"
        await invoker.invoke(
            config=AgentConfig(cli_cmd=["echo"], default_model="model-a"),
            model="model-a",
            prompt="review the repository",
            output_file=output_file,
            cwd=(output_file).parent,
            invocation_context=self._context(role=ProviderRole.REVIEWER),
        )
        text = output_file.read_text(encoding="utf-8")

        self.assertEqual(parse_review_result(text).verdict, VERDICT_NO_FINDINGS)
        self.assertNotIn("# Mock Invocation Output", text)
        self.assertEqual(
            text,
            render_review_contract(
                ParsedReviewResult(
                    verdict=VERDICT_NO_FINDINGS,
                    major_issues="None",
                    minor_issues="None",
                    nitpicks="None",
                )
            ),
        )

    async def test_delay_seconds_enforces_minimum_elapsed_duration(self) -> None:
        adapter = MockInvokerAdapter()
        invoker = adapter.create_invoker(
            config=self._build_config(),
            options=self._options(delay_seconds=0.05),
        )
        tmp_dir = mkdtemp(dir=self.tmp_path)
        output_file = Path(tmp_dir) / "delay.md"
        started_at = time.perf_counter()
        await invoker.invoke(
            config=AgentConfig(cli_cmd=["echo"], default_model="model-a"),
            model="model-a",
            prompt="delay",
            output_file=output_file,
            cwd=(output_file).parent,
        )
        elapsed = time.perf_counter() - started_at
        self.assertGreaterEqual(elapsed, 0.045)

    async def test_fail_when_matches_single_selector(self) -> None:
        adapter = MockInvokerAdapter()
        invoker = adapter.create_invoker(
            config=self._build_config(),
            options=self._options(fail_when=[{"node_id": "node.fail"}]),
        )
        tmp_dir = mkdtemp(dir=self.tmp_path)
        output_file = Path(tmp_dir) / "out.md"
        with self.assertRaisesRegex(InvocationFailureError, "forced failure") as caught:
            await invoker.invoke(
                config=AgentConfig(cli_cmd=["echo"], default_model="model-a"),
                model="model-a",
                prompt="x",
                output_file=output_file,
                cwd=(output_file).parent,
                invocation_context=InvocationContext(
                    node_id="node.fail",
                    task_id="alpha_executor_0",
                    provider="alpha",
                    role=ProviderRole.EXECUTOR,
                    round_num=1,
                ),
            )

        failure = caught.exception
        self.assertIs(failures.InvocationFailureError, InvocationFailureError)
        failure.add_note("adapter failure note")
        with (
            patch.object(invoker, "invoke", side_effect=failure),
            self.assertRaises(InvocationFailureError) as propagated,
        ):
            await invoke_with_display(
                ProviderCallDisplay(telemetry=None),
                invoker,
                AgentConfig(cli_cmd=["echo"]),
                None,
                "x",
                output_file,
                output_file.parent,
                None,
                self._context(),
            )
        self.assertIs(propagated.exception, failure)
        self.assertIsNone(failure.log_file)
        self.assertIsNone(failure.__cause__)
        self.assertEqual(failure.__notes__, ["adapter failure note"])
        self.assertEqual(
            failure_event_fields(failure),
            {
                "failure_kind": "provider_error",
                "failure_phase": "provider_transport",
                "failure_source": "none",
                "failure_advice": "The mock invoker reported a deterministic provider failure.",
            },
        )

    async def test_fail_when_matches_composite_selector(self) -> None:
        adapter = MockInvokerAdapter()
        invoker = adapter.create_invoker(
            config=self._build_config(),
            options=self._options(
                fail_when=[
                    {
                        "node_id": "summary.final",
                        "provider": "alpha",
                        "role": "reviewer",
                        "round_num": 2,
                    }
                ]
            ),
        )
        tmp_dir = mkdtemp(dir=self.tmp_path)
        output_file = Path(tmp_dir) / "out.md"
        with self.assertRaisesRegex(RuntimeError, "forced failure"):
            await invoker.invoke(
                config=AgentConfig(cli_cmd=["echo"], default_model="model-a"),
                model="model-a",
                prompt="x",
                output_file=output_file,
                cwd=(output_file).parent,
                invocation_context=InvocationContext(
                    node_id="summary.final",
                    task_id="alpha_reviewer_0",
                    provider="alpha",
                    role=ProviderRole.REVIEWER,
                    round_num=2,
                ),
            )

    async def test_fail_when_matches_audit_round_selector(self) -> None:
        adapter = MockInvokerAdapter()
        invoker = adapter.create_invoker(
            config=self._build_config(),
            options=self._options(
                fail_when=[
                    {
                        "node_id": "review.node",
                        "audit_round_num": 2,
                        "round_num": 1,
                    }
                ]
            ),
        )
        tmp_dir = mkdtemp(dir=self.tmp_path)
        output_file = Path(tmp_dir) / "out.md"
        with self.assertRaisesRegex(RuntimeError, "forced failure"):
            await invoker.invoke(
                config=AgentConfig(cli_cmd=["echo"], default_model="model-a"),
                model="model-a",
                prompt="x",
                output_file=output_file,
                cwd=(output_file).parent,
                invocation_context=InvocationContext(
                    node_id="review.node",
                    task_id="alpha_reviewer_0",
                    provider="alpha",
                    role=ProviderRole.REVIEWER,
                    audit_round_num=2,
                    round_num=1,
                ),
            )
