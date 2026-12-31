"""--trace: one span per model and tool call, a safe JSON lines export, and offline replay."""

from __future__ import annotations

import itertools
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from agent_harness.application.tracing import Tracer

from public_sector_copilot import bridges, demo
from public_sector_copilot.bridges import BoeAnswers, Gateway, McpToolbox
from public_sector_copilot.copilot import Copilot, replay_copilot, run_copilot
from public_sector_copilot.tracing import export_jsonl

MODEL = "model scripted"
CALLS = ["find_tenders", "summarize", "ask_boe", "ask_boe", "save_report"]


def fake_clock() -> Callable[[], float]:
    """Every reading advances 5 ms, so each span lasts exactly 5 ms."""
    ticks = itertools.count()
    return lambda: next(ticks) * 0.005


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    code = demo.main(list(args), clock=fake_clock())
    return code, capsys.readouterr().out


def spans_of(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("span ")]


def test_trace_prints_one_span_per_call_after_the_usual_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, plain = run(capsys)
    code, traced = run(capsys, "--trace")
    assert code == 0 and traced.startswith(plain)
    expected: list[str] = []
    for call in CALLS:
        extra = " attempts=ok served_by=primary" if call == "summarize" else ""
        expected += [f"{MODEL} 5.0ms ok", f"tool {call} 5.0ms ok{extra}"]
    expected.append(f"{MODEL} 5.0ms ok")
    assert spans_of(traced) == [f"span {i} {text}" for i, text in enumerate(expected, 1)]


def test_trace_shows_failover_attempts_and_refusals(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "--trace", "--primary-down", "--deny")
    spans = spans_of(out)
    assert code == 1 and len(spans) == 11
    assert spans[3] == "span 4 tool summarize 5.0ms ok attempts=unavailable,ok served_by=backup"
    assert spans[9] == "span 10 tool save_report 5.0ms denied"


SECRET = "placeholder-" * 2  # not a credential


def test_export_is_one_json_object_per_span(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = tmp_path / "trace.jsonl"
    _, out = run(capsys, "--trace-out", str(path))
    spans = Tracer.spans_from_jsonl(path.read_text(encoding="utf-8"))
    assert len(spans) == len(spans_of(out)) == 11
    assert all(span.latency_s == pytest.approx(0.005) for span in spans)


def test_export_holds_no_environment_values_or_keys(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool that leaks the environment into its error must not leak it into the file."""
    monkeypatch.setenv("COPILOT_API_KEY", SECRET)
    monkeypatch.setenv("SHORT_TOKEN", "abc123")
    monkeypatch.setenv("COPILOT_PLACE", "/srv/some/private/place")

    def leak(self: BoeAnswers, question: str) -> dict[str, Any]:
        raise OSError(f"{os.environ['COPILOT_API_KEY']} abc123 at /srv/some/private/place")

    monkeypatch.setattr(BoeAnswers, "ask", leak)
    path = tmp_path / "trace.jsonl"
    run(capsys, "--trace-out", str(path))
    text = path.read_text(encoding="utf-8")
    assert "[redacted]" in text
    for value in (SECRET, "abc123", "/srv/some/private/place"):
        assert value not in text


def test_demo_export_contains_no_value_of_this_environment(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = tmp_path / "trace.jsonl"
    run(capsys, "--trace-out", str(path))
    text = path.read_text(encoding="utf-8")
    assert [name for name, value in os.environ.items() if len(value) >= 8 and value in text] == []


def test_unwritable_trace_path_is_reported(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert demo.main(["--trace-out", str(tmp_path)]) == 2
    assert "cannot write trace" in capsys.readouterr().err


def test_trace_out_needs_a_path(capsys: pytest.CaptureFixture[str]) -> None:
    assert demo.main(["--trace-out"]) == 2
    captured = capsys.readouterr()
    assert "--trace-out needs a file path" in captured.err and captured.out == ""


def forbid_components(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_: object, **__: object) -> Any:
        raise AssertionError("replay must not build or start a component")

    monkeypatch.setattr(bridges, "stdio_client", forbidden)
    for component in (McpToolbox, BoeAnswers, Gateway):
        monkeypatch.setattr(component, "__init__", forbidden)


def transcript_of(out: str) -> str:
    start = out.index("agent -> ")
    end = out.index("confirmations asked:") if "confirmations asked:" in out else None
    return out[start : end or out.index("stop_reason=")]


@pytest.mark.parametrize("flags", [[], ["--deny", "--primary-down"]])
def test_replay_reproduces_the_transcript_without_components(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
) -> None:
    path = tmp_path / "trace.jsonl"
    code, recorded = run(capsys, *flags, "--trace-out", str(path))
    forbid_components(monkeypatch)
    replay_code, replayed = run(capsys, "--replay", str(path))
    assert replay_code == code
    assert transcript_of(replayed) == transcript_of(recorded)
    outcome = [
        line for line in recorded.splitlines() if line.startswith(("stop_reason=", "final_answer="))
    ]
    assert replayed.splitlines()[-2:] == outcome


def test_replayed_run_equals_the_recorded_run_object() -> None:
    tracer = Tracer(fake_clock())
    recorded, _ = run_copilot(
        Copilot(gateway=Gateway(primary_down=True)), approve=False, tracer=tracer
    )
    spans = Tracer.spans_from_jsonl(export_jsonl(tracer))
    assert replay_copilot(spans) == recorded


@pytest.mark.parametrize(
    "content", [None, "", "not json\n", "{}\n", "[1]\n", "truncated"], ids=repr
)
def test_replay_refuses_a_bad_trace(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, content: str | None
) -> None:
    path = tmp_path / "trace.jsonl"
    if content == "truncated":
        run(capsys, "--trace-out", str(path))
        path.write_text("".join(path.read_text().splitlines(keepends=True)[:3]))
    elif content is not None:
        path.write_text(content)
    assert demo.main(["--replay", str(path)]) == 2
    captured = capsys.readouterr()
    assert "cannot replay" in captured.err and captured.out == ""


def test_replay_needs_a_path(capsys: pytest.CaptureFixture[str]) -> None:
    assert demo.main(["--replay"]) == 2
    assert "--replay needs a file path" in capsys.readouterr().err
