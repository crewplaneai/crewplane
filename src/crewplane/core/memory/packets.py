from __future__ import annotations

import json
from typing import Literal

from pydantic import Field, field_validator, model_validator

from crewplane.version import SCHEMA_VERSION

from .models import (
    PARTIAL_VERIFICATION,
    Digest,
    EvidenceReceipt,
    FrozenModel,
    Nonempty,
    digest_payload,
)


class NodeEvidenceContext(FrozenModel):
    node_id: Nonempty
    task_scope: tuple[str, ...]
    recalled_revisions: tuple[tuple[Nonempty, Digest], ...] = ()
    failed_invocations: int | None = Field(strict=True, ge=0)
    qualifications: tuple[str, ...]
    provenance: tuple[str, ...]

    @property
    def report_qualifications(self) -> tuple[str, ...]:
        if self.failed_invocations:
            return (*self.qualifications, PARTIAL_VERIFICATION)
        return self.qualifications


class PacketContents(FrozenModel):
    schema_version: str = SCHEMA_VERSION
    parent_run_id: Nonempty
    parent_run_key: Nonempty
    workflow_signature: Digest
    parent_outcome: Literal["succeeded", "failed"]
    captured_at: Nonempty
    qualifications: tuple[str, ...]
    nodes: tuple[NodeEvidenceContext, ...]
    evidence: tuple[EvidenceReceipt, ...]
    omissions: tuple[str, ...] = ()

    @field_validator("schema_version")
    @classmethod
    def validate_schema(cls, value: str) -> str:
        if value != SCHEMA_VERSION:
            raise ValueError("Unsupported memory evidence packet schema.")
        return value

    def _digest(self) -> str:
        return digest_payload(
            {
                "parent_run_id": self.parent_run_id,
                "parent_run_key": self.parent_run_key,
                "workflow_signature": self.workflow_signature,
                "parent_outcome": self.parent_outcome,
                "qualifications": self.qualifications,
                "nodes": [node.model_dump(mode="json") for node in self.nodes],
                "evidence": [item.semantic_payload() for item in self.evidence],
                "omissions": self.omissions,
            }
        )

    def seal(self) -> EvidencePacket:
        return EvidencePacket.model_validate(
            {**dict(self), "packet_digest": self._digest()}
        )


class EvidencePacket(PacketContents):
    packet_digest: Digest

    def answers(self) -> dict[str, EvidenceReceipt]:
        return {
            item.evidence_id: item
            for item in self.evidence
            if item.kind == "agent_output"
        }

    def answer_input(self) -> str:
        return json.dumps(
            [
                {"evidence_id": key, "answer": item.excerpt}
                for key, item in self.answers().items()
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @model_validator(mode="after")
    def validate_identity(self) -> EvidencePacket:
        if self.packet_digest != self._digest():
            raise ValueError(
                "Memory evidence packet identity does not match its retained contents."
            )
        if len({node.node_id for node in self.nodes}) != len(self.nodes):
            raise ValueError("Duplicate node evidence context.")
        if len({item.evidence_id for item in self.evidence}) != len(self.evidence):
            raise ValueError("Host evidence IDs must be unique.")
        if any(item.run_id != self.parent_run_id for item in self.evidence):
            raise ValueError("Retained evidence must belong to the parent run.")
        return self
