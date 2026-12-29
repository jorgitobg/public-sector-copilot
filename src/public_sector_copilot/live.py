"""Run the copilot with a real OpenAI-compatible model choosing the tools.

    COPILOT_API_KEY=... python -m public_sector_copilot.live --base-url URL --model NAME

The key is read from the environment only. The same tools, permissions and components as the
offline demo; only the model is real. By default no operator is attached, so the write tool is
refused: that run can read and answer, not save. With --interactive you are asked in the terminal
before each save; only "y" or "yes" approves.
Reports with control, invisible or blank-filler characters are refused unasked.
Saved reports live in memory until the run ends.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import unicodedata
from collections.abc import Callable, Sequence

from agent_harness.adapters.cli_confirmation import MAX_ARGS_CHARS, CliConfirmation
from agent_harness.adapters.confirmation import ScriptedConfirmation
from agent_harness.adapters.openai_compat import HttpPost, OpenAICompatConfig, OpenAICompatModel
from agent_harness.application.agent_loop import AgentLoop
from agent_harness.application.guardrails import ConfirmationPort, GuardedRegistry
from agent_harness.domain.loop import AgentRun, Budget
from agent_harness.domain.policy import PermissionPolicy
from agent_harness.domain.tools import ToolCall, ToolSpec

from public_sector_copilot.copilot import Copilot

try:
    import termios
except ImportError:  # not available on Windows
    termios = None

SYSTEM = (
    "You are a public-sector analyst. Use the tools: find_tenders for screened tenders, "
    "ask_boe for BOE questions (answers carry citations or abstain), summarize for long text. "
    "Do not invent facts that tools did not return. Be brief."
)
INTERACTIVE_HINT = (
    f" An operator must approve save_report and can only review it if the JSON of title and body"
    f" is at most {MAX_ARGS_CHARS} characters, so keep the body to a few short lines."
)
LIVE_TASK = (
    "Find the tender screened as GO and give its id and buyer. Then ask the BOE how many "
    "Subalterno posts the Ayuntamiento de Torrox offers. Report both, with the BOE source URL."
)


# Default_Ignorable_Code_Point (DerivedCoreProperties.txt) plus characters that render blank.
_INVISIBLE = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5),
    (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x2800, 0x2800),
    (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8),
    (0x16FE4, 0x16FE4), (0x1BCA0, 0x1BCA3), (0x1D159, 0x1D159), (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)  # fmt: skip


def _hidden(char: str) -> bool:
    """True for anything an operator cannot see, other than a space or a newline."""
    if char in " \n":
        return False
    # C*: control, format, surrogate, private use, unassigned. Z*: other spaces and separators.
    if unicodedata.category(char)[0] in "CZ":
        return True
    return any(low <= ord(char) <= high for low, high in _INVISIBLE)


def _visible(text: str) -> str:
    """Escape hidden characters so model text cannot rewrite or conceal terminal output."""
    return "".join(c.encode("unicode_escape").decode() if _hidden(c) else c for c in text)


def _flush_pending_input() -> None:
    """Drop type-ahead, so only an answer given after the preview counts."""
    if termios is None or not sys.stdin.isatty():
        return
    # Best effort: the prompt still requires an explicit yes.
    with contextlib.suppress(OSError, termios.error):
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)


class OperatorConfirmation:
    """The harness terminal prompt, plus an explanation when a call is too long to show."""

    def __init__(self, read: Callable[[str], str], write: Callable[[str], None]) -> None:
        self._read = read
        self._write = write

    def confirm(self, call: ToolCall, spec: ToolSpec) -> bool:
        hidden = sorted({c for v in call.arguments.values() for c in str(v) if _hidden(c)})
        if hidden:
            found = ", ".join(f"U+{ord(c):04X}" for c in hidden[:5])
            self._write(
                f"NOT SAVED: you were not asked, because {call.name} contains invisible or "
                f"control characters ({found}) that the preview cannot show faithfully."
            )
            return False
        prompted = False

        def read(prompt: str) -> str:
            nonlocal prompted
            prompted = True
            _flush_pending_input()
            return self._read(prompt)

        approved = CliConfirmation(read, self._write).confirm(call, spec)
        if not prompted:
            self._write(
                f"NOT SAVED: you were not asked, because {call.name} is too long to show in full. "
                f"The approval preview holds at most {MAX_ARGS_CHARS} characters for all its "
                "arguments (title and body), and you only approve what you can see. "
                "Ask for a shorter report."
            )
        return approved


def run_live(
    config: OpenAICompatConfig,
    copilot: Copilot,
    task: str,
    http: HttpPost | None = None,
    confirmation: ConfirmationPort | None = None,
) -> AgentRun:
    """Run one task and close the copilot. Without ``confirmation`` every write is refused."""
    registry = copilot.registry()
    guarded = GuardedRegistry(
        registry, PermissionPolicy(), confirmation or ScriptedConfirmation([])
    )
    loop = AgentLoop(
        OpenAICompatModel(config, http), registry, Budget(max_steps=8, timeout_s=180.0),
        dispatcher=guarded,
    )  # fmt: skip
    try:
        return loop.run(task)
    finally:
        copilot.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="public-sector-copilot-live", description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--task", default=LIVE_TASK)
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument(
        "--interactive", action="store_true", help="ask in the terminal before saving a report"
    )
    args = parser.parse_args(argv)
    system = SYSTEM + INTERACTIVE_HINT if args.interactive else SYSTEM
    config = OpenAICompatConfig(
        args.base_url, args.model, os.environ.get("COPILOT_API_KEY") or None,
        max_tokens=args.max_tokens, system_prompt=system,
    )  # fmt: skip
    copilot = Copilot()
    confirmation = OperatorConfirmation(input, print) if args.interactive else None
    run = run_live(config, copilot, args.task, confirmation=confirmation)
    for message in run.transcript:
        for call in message.tool_calls:
            name = _visible(call.name) if args.interactive else call.name
            print(f"agent -> {name}({dict(call.arguments)})")
    print(f"stop_reason={run.stop_reason.value} steps={run.steps} tokens={run.usage.total_tokens}")
    if run.final_answer:
        print(_visible(run.final_answer) if args.interactive else run.final_answer)
    if args.interactive:
        print(f"reports saved: {sorted(copilot.reports)}")
    return 0 if run.final_answer is not None else 1


if __name__ == "__main__":
    sys.exit(main())
