"""Project memory settings for recall and learning."""

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StrictBool,
    field_validator,
)

from crewplane.core.provider_names import normalize_provider_name


class MemorySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool = True
    extractor: str | None = None
    max_records: int = Field(default=5, strict=True, gt=0)
    max_chars: int = Field(default=8000, strict=True, gt=0)
    extraction_timeout_seconds: FiniteFloat = Field(default=120.0, strict=True, gt=0)

    @field_validator("extractor", mode="before")
    @classmethod
    def validate_extractor(cls, value: object) -> object:
        return (
            None
            if value is None
            else normalize_provider_name(value, "memory extractor")
        )
