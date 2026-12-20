"""Provider-neutral, bounded observations from one accepted invocation attempt."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_CHECKS = 8
MAX_TARGETS = 8
MAX_CHECK_BYTES = 10 * 1024
TestTarget = Annotated[str, Field(pattern=r"^test_[A-Za-z0-9_]+$", max_length=96)]
Count = Annotated[int, Field(strict=True, ge=0, le=999_999_999)]


class CheckObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["test"] = "test"
    targets: tuple[TestTarget, ...] = Field(default=(), max_length=MAX_TARGETS)
    result: Literal["passed", "failed", "skipped"]
    passed: Count
    failed: Count
    skipped: Count
    errors: Count = 0
    attempt: int = Field(default=1, strict=True, gt=0)
    ordinal: int = Field(strict=True, gt=0)
    incomplete: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_counts(self) -> Self:
        if not (self.passed or self.failed or self.skipped or self.errors):
            raise ValueError("No tests ran.")
        expected = (
            "failed"
            if self.failed or self.errors
            else "passed"
            if self.passed
            else "skipped"
        )
        if expected != self.result:
            raise ValueError("Check outcome disagrees with the observed counts.")
        return self


class CheckCapture(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    observations: tuple[CheckObservation, ...] = Field(
        default=(), max_length=MAX_CHECKS
    )
    incomplete: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_capture(self) -> Self:
        ordinals = [item.ordinal for item in self.observations]
        if (
            ordinals != sorted(set(ordinals))
            or len(self.model_dump_json()) > MAX_CHECK_BYTES
        ):
            raise ValueError("Invalid observation order or oversized check capture.")
        return self

    def at_attempt(self, attempt: int) -> Self:
        return self.model_copy(
            update={
                "observations": tuple(
                    item.model_copy(update={"attempt": attempt})
                    for item in self.observations
                )
            }
        )

    @classmethod
    def from_event(cls, value: object, attempt: object) -> Self | None:
        if value is None:
            return None
        capture = cls.model_validate(value)
        if type(attempt) is not int or any(
            item.attempt != attempt for item in capture.observations
        ):
            raise ValueError("Check observations must belong to the accepted attempt.")
        return capture
