"""--trace: one span per model and tool call, a safe JSON lines export, and offline replay."""

from __future__ import annotations

import itertools
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from agent_harness.application.tracing import Tracer
from agent_harness.domain.tools import ToolCall, ToolResult
from agent_harness.domain.trace import Span, SpanKind

from public_sector_copilot import bridges, demo
from public_sector_copilot.bridges import BoeAnswers, Gateway, McpToolbox
from public_sector_copilot.copilot import Copilot, replay_copilot, run_copilot
from public_sector_copilot.tracing import export_jsonl, parse_trace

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


def model_span(**turn: Any) -> dict[str, Any]:
    usage = {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0}
    defaults: dict[str, Any] = {"text": "done", "tool_calls": [], "usage": usage}
    body = defaults | turn
    return {"kind": "model", "name": "scripted", "latency_s": 0.0, "turn": body}


def one_call(name: str = "ask_boe", **result: Any) -> list[dict[str, Any]]:
    call: dict[str, Any] = {"call_id": "t1", "name": name, "arguments": {}}
    fields: dict[str, Any] = {
        "call_id": "t1", "name": name, "ok": True, "output": "x",
        "error_kind": None, "error_message": None, "issues": [],
    }  # fmt: skip
    body = fields | result
    tool: dict[str, Any] = {
        "kind": "tool",
        "name": name,
        "latency_s": 0.0,
        "call": call,
        "result": body,
    }
    return [model_span(tool_calls=[call]), tool, model_span()]


def jsonl(spans: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(s) + "\n" for s in spans).encode()


def nested(depth: int) -> bytes:
    return jsonl(one_call(output="HERE")).replace(b'"HERE"', b"[" * depth + b"]" * depth)


GOOD = jsonl(one_call())
BAD = {
    "deep": nested(100_000),
    "nested": nested(100),
    "latency-int": GOOD.replace(b'"latency_s": 0.0', b'"latency_s": 1' + b"0" * 400),
    "latency-nan": GOOD.replace(b'"latency_s": 0.0', b'"latency_s": NaN'),
    "cost": GOOD.replace(b'"cost_usd": 0.0', b'"cost_usd": 1' + b"0" * 400),
    "surrogate-name": jsonl(one_call(name="\ud800")),
    "surrogate-output": jsonl(one_call(output="\ud800")),
    "surrogate-key": jsonl(one_call(output={"\ud800": 1})),
    "ok-string": jsonl(one_call(ok="false")),
    "text-int": jsonl([model_span(text=123)]),
    "text-null": jsonl([model_span(text=None)]),
    "message-int": jsonl(one_call(ok=False, error_kind="denied", error_message=5)),
    "extra-field": jsonl([model_span() | {"extra": 1}]),
    "too-big": GOOD + b" " * 2_000_000,
    "not-utf8": b"\xff\n",
}


def refused(capsys: pytest.CaptureFixture[str], path: str) -> None:
    assert demo.main(["--replay", path]) == 2
    captured = capsys.readouterr()
    assert "cannot replay" in captured.err and captured.out == ""


def test_the_handwritten_trace_is_valid(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    (tmp_path / "t").write_bytes(GOOD)
    assert demo.main(["--replay", str(tmp_path / "t")]) == 0


@pytest.mark.parametrize("case", list(BAD))
def test_replay_rejects_hostile_content(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, case: str
) -> None:
    (tmp_path / "t").write_bytes(BAD[case])
    refused(capsys, str(tmp_path / "t"))


def test_replay_reads_only_regular_files(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    os.mkfifo(tmp_path / "fifo")
    for path in ("/dev/null", str(tmp_path / "fifo"), str(tmp_path)):
        refused(capsys, path)


HOSTILE = "a\x1b[2J\rb\x9bc\u202ed\ne"


@pytest.mark.parametrize(
    "spans",
    [
        one_call(name=HOSTILE),
        one_call(output=HOSTILE),
        one_call(ok=False, output=None, error_kind="denied", error_message=HOSTILE),
        one_call(name="save_report", ok=False, error_kind="denied", error_message=HOSTILE),
    ],
)
def test_replay_escapes_control_characters(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, spans: list[dict[str, Any]]
) -> None:
    (tmp_path / "t").write_bytes(jsonl(spans))
    demo.main(["--replay", str(tmp_path / "t")])
    out = capsys.readouterr().out
    assert "9b" in out
    assert [c for c in out if c != "\n" and not c.isprintable()] == []
    assert not any(line in ("e", "b") for line in out.splitlines())


def test_export_redacts_values_only_and_stays_replayable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in {"DB_PWD": "q7w8", "CARD_PIN": "4921", "SMTP_PASS": "hunt"}.items():
        monkeypatch.setenv(name, value)
    for name, value in {"A": "find_tenders", "B": "question", "C": "tool_calls"}.items():
        monkeypatch.setenv(f"STRUCT_{name}", value)
    tracer = Tracer(fake_clock())
    call = ToolCall("t1", "find_tenders", {"question": "q7w8 4921 hunt \ud800"})
    result = ToolResult.success(call, {"question": "find_tenders"})
    tracer.spans.append(Span(SpanKind.TOOL, call.name, 0.0, call=call, result=result))
    [span] = parse_trace(export_jsonl(tracer))
    assert span.name == "find_tenders" and span.call is not None and span.result is not None
    assert span.call.arguments == {"question": "[redacted] [redacted] [redacted] ?"}
    assert span.result.output == {"question": "[redacted]"}


def test_equals_forms(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    assert demo.main([f"--trace-out={path}"]) == 0 and path.exists()
    capsys.readouterr()
    assert demo.main([f"--replay={path}"]) == 0
    assert capsys.readouterr().out.startswith("agent -> find_tenders")


@pytest.mark.parametrize("arg", ["--replay=", "--trace-out=", "--trace=x"])
def test_malformed_flags_are_rejected(capsys: pytest.CaptureFixture[str], arg: str) -> None:
    assert demo.main([arg]) == 2
    assert capsys.readouterr().out == ""
