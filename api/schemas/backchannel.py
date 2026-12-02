"""Workflow-owned listening acknowledgments."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Phrase = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)
]
Locale = Annotated[
    str, StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
]


class BackchannelLanguage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: Locale
    # An empty inventory is generated once per cached configuration at call bootstrap.
    phrases: list[Phrase] = Field(default_factory=list, max_length=5)


class BackchannelConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    mode: Literal["audio", "workflow_llm"] = "audio"
    languages: list[BackchannelLanguage] = Field(default_factory=list, max_length=5)
    pause_ms: int = Field(default=700, ge=400, le=1500)
    cooldown_seconds: float = Field(default=8, ge=5, le=60)
    volume: float = Field(default=0.6, ge=0.1, le=1)
    disabled_node_ids: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def validate_languages(self):
        locales = [entry.language.lower() for entry in self.languages]
        if len(locales) != len(set(locales)):
            raise ValueError("Backchannel languages must be unique")
        if self.enabled and not self.languages:
            raise ValueError("Choose at least one backchannel language")
        return self
