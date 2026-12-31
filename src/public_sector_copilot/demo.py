"""Offline demo: ``python -m public_sector_copilot.demo [--deny] [--primary-down]``.

``--trace`` adds one line per model and tool call, ``--trace-out FILE`` also saves them as JSON
lines, and ``--replay FILE`` prints the transcript of a saved trace without running components.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from agent_harness.application.tracing import Clock, TraceExhausted, Tracer
from agent_harness.domain.loop import AgentRun, StopReason

from public_sector_copilot.bridges import Gateway
from public_sector_copilot.copilot import Copilot, replay_copilot, run_copilot, save_failed
from public_sector_copilot.tracing import export_jsonl, printable, read_trace, span_lines


def _short(value: object, limit: int = 230) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _value(args: Sequence[str], flag: str) -> str | None:
    """The argument after ``flag``, unless it is missing or is another flag."""
    rest = args[args.index(flag) + 1 :]
    return rest[0] if rest and rest[0] and not rest[0].startswith("--") else None


def _print_transcript(result: AgentRun, clean: Callable[[str], str] = str) -> None:
    for message in result.transcript:
        if message.tool_calls:
            for call in message.tool_calls:
                print(clean(f"agent -> {call.name}({_short(dict(call.arguments), 110)})"))
        if message.tool_result is not None:
            r = message.tool_result
            body = _short(r.output) if r.ok else f"REFUSED ({r.error_kind}) {r.error_message}"
            print(f"   <- {clean(body)}\n")


def _replay(path: str) -> int:
    """Print the recorded transcript; an unreadable or incomplete trace prints nothing."""
    try:
        result = replay_copilot(read_trace(path))
    except (OSError, ValueError, TraceExhausted) as error:
        print(f"cannot replay: {type(error).__name__}", file=sys.stderr)
        return 2
    if result.stop_reason is not StopReason.FINAL_ANSWER:
        print(f"cannot replay: incomplete trace ({result.stop_reason.value})", file=sys.stderr)
        return 2
    _print_transcript(result, printable)
    print(f"stop_reason={result.stop_reason.value} steps={result.steps}")
    print(f"final_answer={result.final_answer!r}")
    return 1 if save_failed(result) else 0


def main(argv: Sequence[str] | None = None, *, clock: Clock = time.monotonic) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    for flag in ("--replay", "--trace-out"):  # accept --flag=value as two arguments
        args = [
            part
            for arg in args
            for part in ((flag, arg[len(flag) + 1 :]) if arg.startswith(f"{flag}=") else (arg,))
        ]
    if any(arg.startswith("--trace=") for arg in args):
        print("--trace takes no value", file=sys.stderr)
        return 2
    if "--replay" in args:
        source = _value(args, "--replay")
        if source is None:
            print("--replay needs a file path", file=sys.stderr)
            return 2
        return _replay(source)
    trace_out: str | None = None
    if "--trace-out" in args:
        trace_out = _value(args, "--trace-out")
        if trace_out is None:
            print("--trace-out needs a file path", file=sys.stderr)
            return 2
    approve = "--deny" not in args
    copilot = Copilot(gateway=Gateway(primary_down="--primary-down" in args))
    tracer = Tracer(clock) if "--trace" in args or trace_out is not None else None
    result, confirmation = run_copilot(copilot, approve=approve, tracer=tracer)
    print(f"operator answer to confirmations: {'yes' if approve else 'no'}\n")
    _print_transcript(result)
    print(f"confirmations asked: {confirmation.asked}")
    print(f"stop_reason={result.stop_reason.value} steps={result.steps}")
    print(f"final_answer={result.final_answer!r}")
    print(f"reports saved: {sorted(copilot.reports)}")
    print(f"gateway provider calls: { {p.name: p.calls for p in copilot.gateway.providers} }")
    for title, body in sorted(copilot.reports.items()):
        print(f"\n--- {title} ---\n{body}")
    if tracer is not None:
        print("\n" + "\n".join(span_lines(tracer.spans)))
        if trace_out is not None:
            try:
                Path(trace_out).write_text(export_jsonl(tracer), encoding="utf-8")
            except (OSError, ValueError) as error:
                print(f"cannot write trace: {type(error).__name__}", file=sys.stderr)
                return 2
    return 1 if save_failed(result) else 0


if __name__ == "__main__":
    raise SystemExit(main())
