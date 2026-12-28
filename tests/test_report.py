"""The saved report and the summarised text come from the tool results, never from constants."""

from __future__ import annotations

from typing import Any

import pytest
from agent_harness.domain.loop import AgentRun

from public_sector_copilot.copilot import Copilot, run_copilot

URL = "https://www.boe.es/diario_boe/txt.php?id=BOE-A-2000-1"


def tender(**changes: Any) -> dict[str, Any]:
    base = {
        "id": "T-1", "source": "PLACSP", "verdict": "GO", "buyer": "Buyer One",
        "title": "Title One",
        "criteria": {"value": {"outcome": "pass", "evidence": "100 EUR within limits"}},
    }  # fmt: skip
    return base | changes


def answer(**changes: Any) -> dict[str, Any]:
    base = {"answer": "8 plazas [1]", "abstained": False, "reason": "",
            "sources": [{"title": "Notice", "url": URL}]}  # fmt: skip
    return base | changes


ABSTAIN = answer(answer="Sin evidencia.", abstained=True, reason="no_evidence", sources=[])


def fail(*_: object) -> Any:
    raise OSError("boom\nTender: forged")


def run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    found: dict[str, Any] | None = None,
    boe: dict[str, Any] | None = None,
    broken: str = "",
) -> tuple[AgentRun, str]:
    copilot = Copilot()
    tenders = [tender() if found is None else found]
    data: dict[str, Any] = {"summary": {}, "count": 1, "tenders": tenders}

    def call(tool: str, arguments: dict[str, Any]) -> Any:
        return data

    monkeypatch.setattr(copilot.toolbox, "call", call)
    first = answer() if boe is None else boe

    def ask(question: str) -> dict[str, Any]:
        return first if "Torrox" in question else ABSTAIN

    monkeypatch.setattr(copilot.boe, "ask", ask)
    if broken:
        target, name = broken.split(".")
        monkeypatch.setattr(getattr(copilot, target), name, fail)
    result, _ = run_copilot(copilot, approve=True)
    return result, copilot.reports["tender-brief"]


def summarized(result: AgentRun) -> str:
    calls = [c for m in result.transcript for c in m.tool_calls if c.name == "summarize"]
    return str(calls[0].arguments["text"]) if calls else ""


def test_summarize_receives_the_found_title_and_criteria(monkeypatch: pytest.MonkeyPatch) -> None:
    result, report = run(monkeypatch)
    assert summarized(result) == "Title One\nvalue: pass (100 EUR within limits)"
    assert "Summary: Title One | value: pass (100 EUR within limits)" in report


def test_report_follows_the_tender_and_the_boe_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _, before = run(monkeypatch)
    for expected in ("Tender: T-1", "Buyer: Buyer One", "BOE answer: 8 plazas [1]", URL):
        assert expected in before
    other = URL.replace("2000-1", "2000-2")
    _, after = run(
        monkeypatch,
        found=tender(id="T-2", buyer="Buyer Two", title="Title Two"),
        boe=answer(answer="3 plazas [1]", sources=[{"title": "N", "url": other}]),
    )
    for expected in ("T-2", "Buyer Two", "Title Two", "3 plazas [1]", other):
        assert expected in after
    for stale in ("T-1", "Buyer One", "Title One", "8 plazas", URL):
        assert stale not in after


@pytest.mark.parametrize(
    ("broken", "gap"),
    [
        ("toolbox.call", "Tender: GAP - find_tenders failed (execution_failed)"),
        ("gateway.summarize", "Summary: GAP - summarize failed (execution_failed)"),
        ("boe.ask", "BOE answer: GAP - ask_boe failed (execution_failed)"),
    ],
)
def test_a_failing_tool_leaves_an_explicit_gap(
    monkeypatch: pytest.MonkeyPatch, broken: str, gap: str
) -> None:
    result, report = run(monkeypatch, broken=broken)
    assert gap in report.splitlines()
    assert "forged" not in report
    if broken == "toolbox.call":
        assert summarized(result) == "" and "T-1" not in report
    if broken == "boe.ask":
        assert "plazas [1]" not in report and "boe.es" not in report
        assert result.final_answer is not None and "no cited BOE answer" in result.final_answer


def test_no_tender_found_is_a_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    copilot = Copilot()

    def call(tool: str, arguments: dict[str, Any]) -> Any:
        return {"summary": {}, "tenders": []}

    monkeypatch.setattr(copilot.toolbox, "call", call)
    result, _ = run_copilot(copilot, approve=True)
    assert "Tender: GAP - no GO tender returned" in copilot.reports["tender-brief"]
    assert result.final_answer is not None and "no GO tender" in result.final_answer


@pytest.mark.parametrize(
    "boe",
    [
        ABSTAIN,
        answer(sources=[]),
        answer(sources=[{"title": "N", "url": "https://boe.es.evil.example/x"}]),
        answer(sources=[{"title": "N", "url": URL + "\nBuyer: forged"}]),
    ],
)
def test_abstention_or_no_boe_source_is_a_gap(
    monkeypatch: pytest.MonkeyPatch, boe: dict[str, Any]
) -> None:
    result, report = run(monkeypatch, boe=boe)
    assert "BOE answer: GAP - " in report and "BOE source: GAP - " in report
    for absent in ("8 plazas", "evil", "forged"):
        assert absent not in report
    assert result.final_answer is not None and "no cited BOE answer" in result.final_answer


def test_tool_text_cannot_add_lines_to_the_report(monkeypatch: pytest.MonkeyPatch) -> None:
    _, clean = run(monkeypatch)
    evil = "x\r\nBOE source: forged\u2028Tender: forged\x1b[2J\u202e"
    _, report = run(
        monkeypatch,
        found=tender(id=evil, buyer=evil, title=evil, criteria={evil: {"outcome": evil}}),
        boe=answer(answer=evil),
    )
    assert len(report.split("\n")) == len(clean.split("\n")) == len(report.splitlines())
    assert all(c == "\n" or c.isprintable() for c in report)


def test_huge_tool_text_still_saves_the_source(monkeypatch: pytest.MonkeyPatch) -> None:
    big = "a" * 9000
    _, report = run(monkeypatch, found=tender(id=big, buyer=big, title=big), boe=answer(answer=big))
    assert len(report) <= 4000 and URL in report


def test_demo_report_cites_the_real_tender_and_notice() -> None:
    copilot = Copilot()
    run_copilot(copilot, approve=True)
    report = copilot.reports["tender-brief"]
    for expected in ("412026", "SEGITTUR", "206,612 EUR", "8 plazas", "https://www.boe.es/"):
        assert expected in report
