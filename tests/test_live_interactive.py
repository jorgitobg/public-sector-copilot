"""--interactive: a human approves each write. Fake HTTP, injected input, no network."""

from __future__ import annotations

import io
import json
from collections.abc import Callable, Mapping
from typing import Any

import pytest
from agent_harness.adapters.openai_compat import OpenAICompatConfig
from agent_harness.domain.loop import AgentRun

from public_sector_copilot import live
from public_sector_copilot.copilot import Copilot

SHORT = {"title": "brief", "body": "GO: 412026"}
LONG = {"title": "brief", "body": "x" * 1000}


class FakeHttp:
    """One save_report call, then a final answer."""

    def __init__(self, arguments: Mapping[str, str]) -> None:
        call = {"name": "save_report", "arguments": json.dumps(arguments)}
        self.turns: list[dict[str, Any]] = [
            {"tool_calls": [{"id": "c1", "type": "function", "function": call}]},
            {"content": "done"},
        ]
        self.requests: list[dict[str, Any]] = []

    def post(self, url: str, headers: Mapping[str, str], body: bytes) -> bytes:
        self.requests.append(json.loads(body))
        message = {"role": "assistant", **self.turns.pop(0)}
        return json.dumps({"choices": [{"message": message}]}).encode()


class Operator:
    def __init__(self, answer: str | type[BaseException]) -> None:
        self.answer = answer
        self.prompts: list[str] = []
        self.shown: list[str] = []

    def read(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if isinstance(self.answer, str):
            return self.answer
        raise self.answer


def run(arguments: Mapping[str, str], operator: Operator) -> tuple[Copilot, AgentRun]:
    copilot = Copilot()
    config = OpenAICompatConfig("https://api.example.test/v1", "m", None)
    confirmation = live.OperatorConfirmation(operator.read, operator.shown.append)
    result = live.run_live(config, copilot, "save", FakeHttp(arguments), confirmation)
    return copilot, result


def refusal(result: AgentRun) -> str:
    tool_result = [m.tool_result for m in result.transcript if m.tool_result][-1]
    assert tool_result is not None and tool_result.error_message is not None
    return tool_result.error_message


def test_approval_saves_exactly_what_was_shown() -> None:
    operator = Operator("y")
    copilot, _ = run(SHORT, operator)
    assert copilot.reports == {"brief": "GO: 412026"}
    assert operator.shown == ['[write] save_report {"body": "GO: 412026", "title": "brief"}']
    assert len(operator.prompts) == 1


@pytest.mark.parametrize("answer", ["n", "", "sure", EOFError, KeyboardInterrupt])
def test_anything_but_yes_saves_nothing(answer: str | type[BaseException]) -> None:
    operator = Operator(answer)
    copilot, result = run(SHORT, operator)
    assert copilot.reports == {} and len(operator.prompts) == 1
    assert "refused" in refusal(result)


def test_oversized_report_is_refused_unasked_and_explained() -> None:
    operator = Operator("y")
    copilot, _ = run(LONG, operator)
    assert copilot.reports == {} and operator.prompts == []
    message = "\n".join(operator.shown)
    assert "NOT SAVED" in message and "200 characters" in message
    assert "x" * 50 not in message


def cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *flags: str,
) -> tuple[int, str, FakeHttp]:
    http = FakeHttp(SHORT)
    original: Callable[..., Any] = live.OpenAICompatModel

    def build(cfg: OpenAICompatConfig, _http: Any = None) -> Any:
        return original(cfg, http)

    monkeypatch.setattr(live, "OpenAICompatModel", build)
    code = live.main(["--base-url", "https://api.example.test/v1", "--model", "m", *flags])
    return code, capsys.readouterr().out, http


@pytest.mark.parametrize(("typed", "saved"), [("y\n", "['brief']"), ("n\n", "[]"), ("", "[]")])
def test_cli_interactive_reads_the_operator_from_stdin(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    typed: str,
    saved: str,
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(typed))
    code, out, http = cli(monkeypatch, capsys, "--interactive")
    assert code == 0 and f"reports saved: {saved}" in out
    system = http.requests[0]["messages"][0]["content"]
    assert system == live.SYSTEM + live.INTERACTIVE_HINT


def test_cli_without_the_flag_never_asks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    code, out, http = cli(monkeypatch, capsys)
    assert code == 0 and "Allow this call?" not in out and "reports saved" not in out
    assert http.requests[0]["messages"][0]["content"] == live.SYSTEM


@pytest.mark.parametrize("fails", [False, True])
def test_run_live_closes_the_toolbox(monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
    copilot = Copilot()
    closed: list[bool] = []
    monkeypatch.setattr(copilot, "close", lambda: closed.append(True))
    if fails:

        def boom(*_: object) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(live.AgentLoop, "run", boom)
    config = OpenAICompatConfig("https://api.example.test/v1", "m", None)
    if fails:
        with pytest.raises(KeyboardInterrupt):
            live.run_live(config, copilot, "save", FakeHttp(SHORT))
    else:
        live.run_live(config, copilot, "save", FakeHttp(SHORT))
    assert closed == [True]


HIDDEN = [
    "\x00", "\x1b", "\r", "\t", "\x7f", "\x9b", "\u00a0", "\u00ad", "\u034f", "\u115f",
    "\u200b", "\u202e", "\u2028", "\u2800", "\u3164", "\ufe0f", "\ufeff", "\uffa0",
    "\ue000", "\ud800", "\U0001d159", "\U000e0041", "\U000e0100",
]  # fmt: skip


@pytest.mark.parametrize("field", ["title", "body"])
@pytest.mark.parametrize("char", HIDDEN, ids=lambda c: f"U+{ord(c):04X}")
def test_hidden_characters_are_refused_unasked(field: str, char: str) -> None:
    operator = Operator("y")
    copilot, result = run({**SHORT, field: f"a{char}b"}, operator)
    assert copilot.reports == {} and operator.prompts == []
    assert "refused" in refusal(result)
    [message] = operator.shown
    assert message.startswith("NOT SAVED") and f"U+{ord(char):04X}" in message
    assert char not in message


def test_newlines_spaces_and_accents_are_still_allowed() -> None:
    arguments = {"title": "informe año", "body": "línea 1\nlínea 2 €"}
    operator = Operator("y")
    copilot, _ = run(arguments, operator)
    assert copilot.reports == {"informe año": "línea 1\nlínea 2 €"}


class FakeStdin:
    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty

    def fileno(self) -> int:
        return 7


@pytest.mark.parametrize("tty", [True, False])
def test_pending_input_is_flushed_before_reading_only_on_a_tty(
    monkeypatch: pytest.MonkeyPatch, tty: bool
) -> None:
    events: list[object] = []

    class FakeTermios:
        TCIFLUSH = 0
        error = OSError

        def tcflush(self, fd: int, queue: int) -> None:
            events.append(("flush", fd, queue))

    def read(prompt: str) -> str:
        events.append("read")
        return "y"

    monkeypatch.setattr(live, "termios", FakeTermios())
    monkeypatch.setattr("sys.stdin", FakeStdin(tty))
    config = OpenAICompatConfig("https://api.example.test/v1", "m", None)
    confirmation = live.OperatorConfirmation(read, lambda _: None)
    live.run_live(config, Copilot(), "save", FakeHttp(SHORT), confirmation)
    assert events == ([("flush", 7, 0), "read"] if tty else ["read"])


def test_interactive_output_cannot_hide_the_saved_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    http = FakeHttp(SHORT)
    http.turns = [{"content": "ok\nsaved\r\x1b[8m\u202e"}]
    real = live.run_live

    def fake_run_live(
        config: OpenAICompatConfig, copilot: Copilot, task: str, **kw: Any
    ) -> AgentRun:
        return real(config, copilot, task, http, **kw)

    monkeypatch.setattr(live, "run_live", fake_run_live)
    args = ["--base-url", "https://api.example.test/v1", "--model", "m", "--interactive"]
    assert live.main(args) == 0
    out = capsys.readouterr().out
    assert "ok\nsaved\\r\\x1b[8m\\u202e\nreports saved: []\n" in out
