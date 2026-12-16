from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from agents import Agent, ModelSettings, OpenAIChatCompletionsModel, OpenAIResponsesModel, Runner
from agents import function_tool, set_tracing_disabled
from openai import AsyncOpenAI
from openai.types.shared.reasoning import Reasoning

from kaigong.discovery import DISCOVERY_TOOLS, DiscoveryContext, validate_findings
from kaigong.settings import AgentProfile, RuntimeSettings


@function_tool
def current_time(timezone: str = "UTC") -> str:
    """Return the current time in an IANA time zone such as Asia/Shanghai."""
    try:
        return datetime.now(ZoneInfo(timezone)).isoformat(timespec="seconds")
    except (ValueError, ZoneInfoNotFoundError):
        return "Use a supported IANA time zone such as UTC or Asia/Shanghai."


@function_tool
def count_words(text: str) -> str:
    """Count whitespace-separated words and Unicode characters in a string."""
    return f"{len(text.split())} words, {len(text)} characters"


TOOLS = {tool.name: tool for tool in (current_time, count_words, *DISCOVERY_TOOLS)}
Emit = Callable[[str, dict[str, Any]], Awaitable[None]]


class Runtime:
    def __init__(self, settings: RuntimeSettings, profiles: dict[str, AgentProfile]):
        for name, profile in profiles.items():
            unknown = set(profile.tools) - TOOLS.keys()
            if unknown:
                raise ValueError(f"Unknown tools for {name}: {', '.join(sorted(unknown))}")

        set_tracing_disabled(True)
        self.client = AsyncOpenAI(
            api_key=settings.api_key, base_url=settings.base_url, max_retries=0,
        )
        model_type = (
            OpenAIChatCompletionsModel if settings.api == "chat_completions" else OpenAIResponsesModel
        )
        self.model_type = model_type
        self.settings = settings
        self.profiles = profiles
        self.http = httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False)

    async def close(self):
        await self.http.aclose()
        await self.client.close()

    async def run(self, name: str, task: str, emit: Emit, snapshot: dict | None) -> tuple[str, list[dict] | None, dict]:
        profile = AgentProfile.model_validate(snapshot) if snapshot is not None else self.profiles[name]
        state = DiscoveryContext.load(self.http)
        model_id = profile.model or self.settings.model
        instructions = profile.instructions
        if profile.output == "discovery_candidates":
            instructions += (
                f"\n当前北京时间 {datetime.now(ZoneInfo('Asia/Shanghai')).date()}。请逐条核对 official_url 和每条 evidence_urls，"
                "只使用 read_official_page 成功返回的原始 url，保留路径、末尾斜杠和查询参数。"
                "搜索结果或页面内的链接仍需单独读取。对每个产品调用 lookup_catalog。"
                "只输出核实完整的候选，未核实的请省略。"
            )
        agent = Agent(
            name=name,
            instructions=instructions,
            model=self.model_type(model=model_id, openai_client=self.client),
            tools=[TOOLS[tool] for tool in profile.tools],
            model_settings=ModelSettings(
                reasoning=Reasoning(summary="auto")
                if self.settings.api == "responses" and self.settings.reasoning_summary else None,
            ),
        )
        stream = Runner.run_streamed(agent, input=task, max_turns=profile.max_turns, context=state)
        tool_names: dict[str, str] = {}
        thinking = False
        try:
            await emit("progress", {"phase": "model_started", "model": model_id})
            async for event in stream.stream_events():
                if event.type == "raw_response_event":
                    kind = getattr(event.data, "type", "")
                    delta = getattr(event.data, "delta", None)
                    if kind == "response.reasoning_summary_text.delta" and isinstance(delta, str) and delta:
                        if not thinking:
                            await emit("progress", {"phase": "thinking"})
                            thinking = True
                        if agent.model_settings.reasoning is not None:
                            await emit("reasoning_summary_delta", {"text": delta})
                    elif kind == "response.output_text.delta" and isinstance(delta, str) and delta:
                        thinking = False
                        if profile.output == "text":
                            await emit("text_delta", {"text": delta})
                elif event.type == "run_item_stream_event" and event.name == "tool_called":
                    thinking = False
                    call = event.item.raw_item
                    if not isinstance(call, dict) and call.type == "function_call":
                        tool_names[call.call_id] = call.name
                        await emit("tool_started", {"tool": call.name, "call_id": call.call_id})
                elif event.type == "run_item_stream_event" and event.name == "tool_output":
                    call_id = event.item.call_id
                    if call_id in tool_names:
                        await emit("tool_finished", {"tool": tool_names.pop(call_id), "call_id": call_id})
            output = str(stream.final_output or "")
            metrics = stream.context_wrapper.usage
            usage = {field: getattr(metrics, field) for field in ("requests", "input_tokens", "output_tokens", "total_tokens")}
            if profile.output == "discovery_candidates":
                findings, rejected = validate_findings(output, state)
                for item in rejected:
                    await emit("finding_rejected", item)
                if rejected and not findings:
                    raise ValueError("All candidates rejected")
                return f"通过 {len(findings)} 条，驳回 {len(rejected)} 条。", findings, usage
            return output, None, usage
        finally:
            if not stream.is_complete:
                stream.cancel()
