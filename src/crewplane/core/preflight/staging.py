"""Structural preflight capture and frozen role validation before finalization."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from crewplane.core.memory.policy import within_compilation_deadline
from crewplane.core.memory.selection import MemorySelection

if TYPE_CHECKING:
    from crewplane.core.config import Config
    from crewplane.core.memory.retrieval import RoleRetrieval

    from .compile_state import CompileState, PreflightCompileOptions
    from .compiled_records import DependencyEdge, PreflightExecutionNode, RenderPlan
    from .runtime_config import RuntimeConfigSnapshot
    from .source import PreflightWorkflowSource


@dataclass(frozen=True)
class CapturedCompilation:
    """Preflight inputs, runtime configuration, and plan state captured before recall.

    Each memory role retains its retrieval inputs and Markdown snapshot so
    finalization can validate selections without rereading project files.
    """

    source: PreflightWorkflowSource
    inventory: PreflightWorkflowSource
    config: Config
    runtime_snapshot: RuntimeConfigSnapshot
    options: PreflightCompileOptions
    state: CompileState
    execution_order: list[str]
    render_plans: list[RenderPlan]
    memory_roles: tuple[RoleRetrieval, ...]
    nodes: list[PreflightExecutionNode]
    dependency_graph: list[DependencyEdge]
    default_memory_extractor: str | None

    def validate_selections(self, selections: tuple[MemorySelection, ...]) -> None:
        """Require one valid selection per captured role, checked in capture order.

        Raises:
            ValueError: Roles are missing, duplicated, or unexpected, or a selection
                fails model validation or disagrees with its role inputs, retrieval
                eligibility, or Markdown snapshot.
            TimeoutError: The memory compilation deadline expires during validation.
        """
        expected = {
            (role.node_id, role.role, role.item_index): role
            for role in self.memory_roles
        }
        actual = {
            (selection.node_id, selection.role, selection.item_index): selection
            for selection in selections
        }
        if len(actual) != len(selections) or expected.keys() != actual.keys():
            raise ValueError("Finalization requires exactly the captured memory roles.")
        for role_key, role in within_compilation_deadline(
            expected.items(), self.options.memory_deadline
        ):
            selection = actual[role_key]
            MemorySelection.model_validate(selection.model_dump(mode="json"))
            _validate_role_binding(role, selection)
            _validate_snapshot(role, selection)


def _validate_role_binding(role: RoleRetrieval, selection: MemorySelection) -> None:
    if (
        selection.query,
        selection.max_records,
        selection.max_chars,
        selection.append_after_fragment_count,
    ) != (
        role.query,
        role.max_records,
        role.max_chars,
        role.append_after_fragment_count,
    ):
        raise ValueError("Memory selection does not bind the captured role inputs.")

    if (
        role.eligible != (selection.retrieval_mode != "none")
        and selection.snapshot_id == role.corpus.snapshot_id
    ):
        raise ValueError(
            "Memory retrieval mode differs from the captured role eligibility."
        )


def _validate_snapshot(role: RoleRetrieval, selection: MemorySelection) -> None:
    corpus = role.corpus
    if (
        selection.snapshot_id != corpus.snapshot_id
        or selection.memory_status != corpus.status
        or any(
            section_id not in corpus.by_id
            for section_id in (*selection.budget_exclusions, *selection.duplicates)
        )
        or any(rank.section_id not in corpus.by_id for rank in selection.ranks)
        or any(corpus.by_id.get(item.identity) != item for item in selection.selected)
    ):
        raise ValueError(
            "Memory selection differs from its captured Markdown snapshot."
        )
