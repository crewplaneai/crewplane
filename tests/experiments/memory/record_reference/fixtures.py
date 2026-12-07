from crewplane.version import SCHEMA_VERSION

from .candidates import CandidateDocument, LessonProposal
from .lifecycle import Decision, accept_batch, import_candidates
from .models import MemorySnapshot, ProposalProvenance


def lesson_document(*lessons: LessonProposal) -> CandidateDocument:
    return CandidateDocument(schema_version=SCHEMA_VERSION, lessons=lessons)


def accepted_snapshot(*lessons: LessonProposal) -> MemorySnapshot:
    snapshot, identities = import_candidates(
        MemorySnapshot(),
        lesson_document(*lessons),
        ProposalProvenance(author="human", source_identity="test-author"),
        {},
    )
    return accept_batch(
        snapshot,
        tuple(
            Decision(
                item.record_id,
                item.revision_id,
                item.candidate_digest,
                item.expected_accepted_revision,
                "accept",
            )
            for item in identities.candidates
        ),
    )
