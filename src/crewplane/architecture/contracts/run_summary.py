"""Persisted run-summary header shared by rendering and recovery."""

LEARNING_START = "\n<!-- crewplane:learning:v1 -->\n## Project memory\n"
LEARNING_END = "\n<!-- /crewplane:learning:v1 -->\n"


def split_learning_summary(summary: str) -> tuple[str, str]:
    execution, marker, learning = summary.partition(LEARNING_START)
    return execution, marker + learning


_STATUS_PREFIX = "- Status: "


def run_summary_header_lines(workflow_name: str, run_id: str, status: str) -> list[str]:
    return [
        "# Run Summary",
        "",
        f"- Workflow: {workflow_name}",
        f"- Run ID: {run_id}",
        f"{_STATUS_PREFIX}{status}",
    ]


def run_summary_status_lines(summary: str) -> list[str]:
    execution, _ = split_learning_summary(summary)
    return [line for line in execution.splitlines() if line.startswith(_STATUS_PREFIX)]
