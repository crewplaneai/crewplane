"""Filing labels are available only on unique, currently permitted revisions."""

from crewplane.core.memory.models import digest_payload

from .permissions import Permission
from .snapshot import SourceSnapshot


def verified_section_topics(
    snapshot: SourceSnapshot, permissions: dict[str, Permission]
) -> dict[tuple[str, str], str]:
    matcher = snapshot.lesson_matcher
    return {
        (section.path, digest_payload(section.content)): entry.topic
        for section in matcher.sections
        if (entry := permissions.get(section.identity))
        and entry.topic
        and len(matcher.find_equivalent_copies(section)) == 1
    }
