from dataclasses import dataclass
import os
from pathlib import Path
import tomllib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AgentProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instructions: str = Field(min_length=1)
    tools: list[str] = Field(default_factory=list)
    model: str | None = Field(default=None, max_length=180)
    output: Literal["text", "discovery_candidates"] = "text"
    max_turns: int = Field(default=6, ge=1, le=30)


def load_profiles(path: str) -> dict[str, AgentProfile]:
    if not path:
        return {
            "assistant": AgentProfile(
                instructions="Answer in the user's language. Use tools when they can verify a fact.",
                tools=["current_time", "count_words"],
            )
        }
    profiles = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("agents")
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError("Agent config must contain at least one [agents.<name>] section")
    return {name: AgentProfile.model_validate(profile) for name, profile in profiles.items()}


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Set {name} before starting kaigong-agent")
    return value


@dataclass(frozen=True)
class RuntimeSettings:
    model: str
    api_key: str
    base_url: str
    api: str
    reasoning_summary: bool
    timeout: int

    @classmethod
    def load(cls) -> "RuntimeSettings":
        api = os.getenv("KAIGONG_MODEL_API", "responses")
        if api not in {"responses", "chat_completions"}:
            raise ValueError("KAIGONG_MODEL_API must be responses or chat_completions")
        timeout = int(os.getenv("KAIGONG_RUN_TIMEOUT", "120"))
        if not 5 <= timeout <= 1800:
            raise ValueError("KAIGONG_RUN_TIMEOUT must be between 5 and 1800 seconds")
        return cls(
            model=required_env("KAIGONG_MODEL"),
            api_key=required_env("KAIGONG_MODEL_KEY"),
            base_url=os.getenv("KAIGONG_MODEL_BASE_URL", "https://api.openai.com/v1"),
            api=api,
            reasoning_summary=os.getenv("KAIGONG_REASONING_SUMMARY") == "1",
            timeout=timeout,
        )
