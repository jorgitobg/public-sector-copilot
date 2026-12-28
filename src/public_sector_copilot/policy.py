"""The scripted policy that stands in for a model in the offline demo.

It is NOT a model: the order of the calls and the two questions are fixed. What it sends to
``summarize`` and ``save_report`` is copied from the earlier tool results. Those results are
untrusted text, so every value is flattened to one printable line of bounded length, and a
value that is missing, failed or uncited is written as an explicit GAP.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast
from urllib.parse import urlsplit

from agent_harness.domain.loop import Message, ModelTurn, Usage
from agent_harness.domain.tools import ToolCall, ToolResult, ToolSpec

STAFFING_QUESTION = "¿Cuántas plazas de Subalterno convoca el Ayuntamiento de Torrox?"
OUTSIDE_QUESTION = "¿Cuál es la capital de Francia?"
_COUNT = {0: "no", 1: "one", 2: "two", 3: "three"}


def _line(value: object, limit: int) -> str:
    """One printable line: no newlines, control or bidi characters."""
    if not isinstance(value, str):
        return ""
    text = "".join(c if c.isprintable() else " " for c in value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _dict(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _list(value: object) -> list[object]:
    return cast("list[object]", value) if isinstance(value, list) else []


def _failure(tool: str, result: ToolResult | None) -> str:
    """Only the typed error kind: an error message is untrusted text too."""
    if result is None:
        return f"GAP - {tool} was not called"
    kind = result.error_kind.value if result.error_kind else "error"
    return f"GAP - {tool} failed ({kind})"


def _first_tender(result: ToolResult | None) -> dict[str, Any]:
    if result is None or not result.ok:
        return {}
    tenders = _list(_dict(result.output).get("tenders"))
    return _dict(tenders[0]) if tenders else {}


def _notice(tender: dict[str, Any]) -> str:
    """The text to summarize: the title, then every screening criterion on one line."""
    title = _line(tender.get("title"), 900)
    criteria: list[str] = []
    for name, raw in _dict(tender.get("criteria")).items():
        item = _dict(raw)
        evidence = _line(item.get("evidence"), 200)
        outcome = _line(item.get("outcome"), 20) or "unknown"
        entry = f"{_line(name, 40)}: {outcome}"
        criteria.append(f"{entry} ({evidence})" if evidence else entry)
    listed = _line("; ".join(criteria), 900) or "GAP - no criteria returned"
    return f"{title or 'GAP - no title returned'}\n{listed}"


def _boe_url(sources: object) -> str:
    """The first source that really is an https boe.es URL, unmodified, or nothing."""
    for source in _list(sources):
        url = _dict(source).get("url")
        if not isinstance(url, str) or len(url) > 500 or url != _line(url, 500) or " " in url:
            continue
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme == "https" and parts.netloc in ("boe.es", "www.boe.es"):
            return url
    return ""


def _boe(result: ToolResult | None) -> tuple[str, str]:
    """(answer, source) lines; both are gaps unless the answer is cited."""
    if result is None or not result.ok:
        gap = _failure("ask_boe", result)
        return gap, gap
    data = _dict(result.output)
    if data.get("abstained") is not False:
        reason = _line(data.get("reason"), 80) or "no reason given"
        gap = f"GAP - ask_boe abstained ({reason})"
        return gap, gap
    url = _boe_url(data.get("sources"))
    answer = _line(data.get("answer"), 800)
    if not url or not answer:
        gap = "GAP - ask_boe returned no answer with a boe.es source"
        return gap, gap
    return answer, url


class ScriptedPolicy:
    """A ``ModelClient`` whose turns are a pure function of the transcript."""

    def complete(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> ModelTurn:
        step = sum(1 for m in messages if m.tool_calls)
        results = {m.tool_result.call_id: m.tool_result for m in messages if m.tool_result}
        found = results.get("t1")
        tender = _first_tender(found)

        if step == 0:
            return self._call(
                "Start with tenders already screened as GO.", "t1", "find_tenders", verdict="GO"
            )
        # Nothing to summarize without a tender: skip that call and keep the step ids.
        if step == 1 and tender:
            return self._call(
                "Summarize the tender's title and criteria.", "t2", "summarize",
                text=_notice(tender),
            )  # fmt: skip
        asked = sum(1 for m in messages for c in m.tool_calls if c.name == "ask_boe")
        if asked == 0:
            return self._call(
                "Now check staffing notices in the BOE.", "t3", "ask_boe",
                question=STAFFING_QUESTION,
            )  # fmt: skip
        if asked == 1:
            return self._call(
                "One more question outside the corpus.", "t4", "ask_boe",
                question=OUTSIDE_QUESTION,
            )  # fmt: skip
        if not any(c.name == "save_report" for m in messages for c in m.tool_calls):
            return self._call(
                "Save the report; this needs approval.", "t5", "save_report",
                title="tender-brief", body=self._report(results),
            )  # fmt: skip
        return ModelTurn(text=self._final(results), usage=self._usage())

    def _report(self, results: dict[str, ToolResult]) -> str:
        found, summary = results.get("t1"), results.get("t2")
        tender = _first_tender(found)
        if tender:
            tender_id = _line(tender.get("id"), 80) or "GAP - no id returned"
            buyer = _line(tender.get("buyer"), 300) or "GAP - no buyer returned"
        else:
            failed = found is None or not found.ok
            tender_id = _failure("find_tenders", found) if failed else "GAP - no GO tender returned"
            buyer = "GAP - no tender"

        if not tender:
            digest = "GAP - no tender to summarize"
        elif summary is None or not summary.ok:
            digest = _failure("summarize", summary)
        else:
            lines = str(_dict(summary.output).get("text") or "").splitlines()
            digest = _line(" | ".join(lines), 1500) or "GAP - summarize returned no text"

        answer, source = _boe(results.get("t3"))
        outside = results.get("t4")
        if outside is None or not outside.ok:
            other = _failure("ask_boe", outside)
        elif _dict(outside.output).get("abstained") is True:
            other = "GAP - not answered, ask_boe abstained"
        else:
            other, url = _boe(outside)
            other = f"{other} {url}" if url != other else other
        return "\n".join(
            [
                f"Tender: {tender_id}",
                f"Buyer: {buyer}",
                f"Summary: {digest}",
                f"BOE question: {STAFFING_QUESTION}",
                f"BOE answer: {answer}",
                f"BOE source: {source}",
                f"Other question: {OUTSIDE_QUESTION}",
                f"Other answer: {other}",
            ]
        )

    def _final(self, results: dict[str, ToolResult]) -> str:
        tenders = 1 if _first_tender(results.get("t1")) else 0
        asked = [r for r in (results.get("t3"), results.get("t4")) if r is not None]
        cited = sum(1 for r in asked if not _boe(r)[0].startswith("GAP - "))
        abstained = sum(1 for r in asked if r.ok and _dict(r.output).get("abstained") is True)
        return (
            f"Finished: {_COUNT[tenders]} GO tender, {_COUNT[cited]} cited BOE answer, "
            f"{_COUNT[abstained]} abstention."
        )

    @staticmethod
    def _usage() -> Usage:
        return Usage(input_tokens=200, output_tokens=40, cost_usd=0.0)

    def _call(self, say: str, call_id: str, name: str, /, **arguments: Any) -> ModelTurn:
        return ModelTurn(
            text=say, tool_calls=(ToolCall(call_id, name, arguments),), usage=self._usage()
        )
