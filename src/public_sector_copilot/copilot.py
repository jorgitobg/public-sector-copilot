"""The agent: tools that front the four components, and the run loop.

The demo's model is a scripted policy (``policy.py``), so it is deterministic and keyless.
Everything else is real:
tool calls go through the harness registry, permission policy and operator confirmation, and
reach the MCP server process, the retrieval pipeline and the gateway.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any

from agent_harness.adapters.confirmation import ScriptedConfirmation
from agent_harness.application.agent_loop import AgentLoop, ModelClient, ToolDispatcher
from agent_harness.application.guardrails import GuardedRegistry
from agent_harness.application.registry import ToolRegistry
from agent_harness.application.tracing import (
    ReplayDispatcher,
    ReplayModel,
    TracedDispatcher,
    TracedModel,
    Tracer,
)
from agent_harness.domain.loop import AgentRun, Budget
from agent_harness.domain.policy import PermissionPolicy
from agent_harness.domain.tools import PermissionLevel, ToolSpec
from agent_harness.domain.trace import Span

from public_sector_copilot.bridges import BoeAnswers, Gateway, McpToolbox
from public_sector_copilot.policy import ScriptedPolicy

_BUDGET = Budget(max_steps=8)
TASK = "Which open tender is worth pursuing, and what do the BOE notices say about staffing?"


def _schema(**props: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


@dataclass
class Copilot:
    """Owns the component clients and the in-memory report store."""

    toolbox: McpToolbox = field(default_factory=McpToolbox)
    boe: BoeAnswers = field(default_factory=BoeAnswers)
    gateway: Gateway = field(default_factory=Gateway)
    reports: dict[str, str] = field(default_factory=lambda: {})
    _summaries: int = 0

    def find_tenders(self, args: Mapping[str, Any], *, criteria: bool = False) -> Any:
        data = self.toolbox.call("triage_tenders", {"verdict": str(args["verdict"]), "limit": 3})
        keys = ("id", "source", "verdict", "buyer", "title", *(("criteria",) if criteria else ()))
        return {
            "summary": data["summary"],
            "tenders": [{k: t[k] for k in keys} for t in data["tenders"]],
        }

    def summarize(self, args: Mapping[str, Any]) -> Any:
        self._summaries += 1
        result = self.gateway.summarize(str(args["text"]), f"copilot-{self._summaries}")
        return {"text": result["text"], "served_by": result["provider"],
                "attempts": [a["outcome"] for a in result["attempts"]]}  # fmt: skip

    def ask_boe(self, args: Mapping[str, Any]) -> Any:
        return self.boe.ask(str(args["question"]))

    def save_report(self, args: Mapping[str, Any]) -> Any:
        self.reports[str(args["title"])] = str(args["body"])
        return f"saved report {args['title']!r}"

    def close(self) -> None:
        """Stop the MCP server process; safe to call repeatedly."""
        self.toolbox.close()

    def registry(self, *, criteria: bool = False) -> ToolRegistry:
        """``criteria`` adds the screening criteria to ``find_tenders`` (offline demo only)."""
        reg = ToolRegistry()
        reg.register(
            ToolSpec("find_tenders", "List recorded tenders with a GO, REVIEW or NO_GO verdict.",
                     _schema(verdict={"type": "string", "enum": ["GO", "REVIEW", "NO_GO"]}),
                     PermissionLevel.READ),
            partial(self.find_tenders, criteria=criteria),
        )  # fmt: skip
        reg.register(
            ToolSpec("summarize", "Summarize a text through the LLM gateway.",
                     _schema(text={"type": "string", "maxLength": 2000}), PermissionLevel.READ),
            self.summarize,
        )  # fmt: skip
        reg.register(
            ToolSpec("ask_boe", "BOE answers with citations, or abstains. Ask in Spanish.",
                     _schema(question={"type": "string", "maxLength": 300}), PermissionLevel.READ),
            self.ask_boe,
        )  # fmt: skip
        reg.register(
            ToolSpec("save_report", "Save the final report (needs operator approval).",
                     _schema(title={"type": "string"}, body={"type": "string", "maxLength": 4000}),
                     PermissionLevel.WRITE),
            self.save_report,
        )  # fmt: skip
        return reg


def run_copilot(
    copilot: Copilot, *, approve: bool, tracer: Tracer | None = None
) -> tuple[AgentRun, ScriptedConfirmation]:
    """Run the scripted task. The MCP server process lives for this run only."""
    registry = copilot.registry(criteria=True)
    confirmation = ScriptedConfirmation([approve])
    guarded = GuardedRegistry(registry, PermissionPolicy(), confirmation)
    model: ModelClient = ScriptedPolicy()
    dispatcher: ToolDispatcher = guarded
    if tracer is not None:
        model = TracedModel(model, tracer, name="scripted")
        dispatcher = TracedDispatcher(dispatcher, tracer)
    loop = AgentLoop(model, registry, _BUDGET, dispatcher=dispatcher)
    try:
        result: AgentRun = loop.run(TASK)
    finally:
        copilot.close()
    return _report_save_failure(result), confirmation


def replay_copilot(spans: Sequence[Span]) -> AgentRun:
    """Rebuild a recorded run from its spans. No component is built and no tool runs."""
    loop = AgentLoop(
        ReplayModel(spans), ToolRegistry(), _BUDGET, dispatcher=ReplayDispatcher(spans)
    )
    return _report_save_failure(loop.run(TASK))


def save_failed(result: AgentRun) -> bool:
    return any(
        m.tool_result is not None and m.tool_result.name == "save_report" and not m.tool_result.ok
        for m in result.transcript
    )


def _report_save_failure(result: AgentRun) -> AgentRun:
    """A final answer must not read as success when the report was not saved."""
    save_result = next(
        (
            m.tool_result
            for m in result.transcript
            if m.tool_result is not None and m.tool_result.name == "save_report"
        ),
        None,
    )
    if save_result is not None and not save_result.ok and result.final_answer is not None:
        final = (
            f"Partial completion: {result.final_answer} "
            f"The report was not saved ({save_result.error_message or save_result.error_kind})."
        )
        transcript = (*result.transcript[:-1], replace(result.transcript[-1], content=final))
        result = replace(result, transcript=transcript, final_answer=final)
    return result
