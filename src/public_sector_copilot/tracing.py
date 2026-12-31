"""Presentation of the harness tracer's spans; recording and replay live in agent-harness."""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any, cast

from agent_harness.application.tracing import Tracer
from agent_harness.domain.tools import ToolErrorKind
from agent_harness.domain.trace import Span, span_from_dict

_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASS|PWD|PIN|CREDENTIAL|AUTH", re.IGNORECASE)


def _private_values(environ: Mapping[str, str]) -> list[str]:
    """Secret-named values from 4 characters, any other value from 8; longest first.

    Shorter values (``1``, ``true``, ``C.UTF``) would blank ordinary text and identify nothing.
    """
    found = {v for k, v in environ.items() if len(v) >= (4 if _SECRET_NAME.search(k) else 8)}
    return sorted(found, key=len, reverse=True)


_MAX_BYTES = 1_000_000
_MAX_DEPTH = 32
_MAX_ITEMS = 256  # spans in a trace, and tool calls in one model turn


def _utf8(value: str) -> str:
    """Lone surrogates cannot be encoded; they become ``?``."""
    return value.encode("utf-8", "replace").decode("utf-8")


def _clean(value: object, private: Sequence[str]) -> object:
    """Scrub and re-encode a free-text value. Dictionary keys are kept, only made encodable."""
    if isinstance(value, str):
        for secret in private:
            value = value.replace(secret, "[redacted]")
        return _utf8(value)
    if isinstance(value, dict):
        items = cast("dict[str, object]", value).items()
        return {_utf8(k): _clean(v, private) for k, v in items}
    if isinstance(value, list):
        return [_clean(v, private) for v in cast("list[object]", value)]
    return value


def export_jsonl(tracer: Tracer) -> str:
    """The harness's JSON lines, with environment values removed from free-text values.

    Raises ``ValueError`` rather than return a trace that replay would refuse.
    """
    private = _private_values(os.environ)
    lines: list[str] = []
    for line in tracer.to_jsonl().splitlines():
        span = cast("dict[str, Any]", json.loads(line))
        turn = span.get("turn", {})
        result = span.get("result", {})
        for call in (*turn.get("tool_calls", ()), span.get("call", {})):
            if "arguments" in call:
                call["arguments"] = _clean(call["arguments"], private)
        for owner, key in ((turn, "text"), (result, "output"), (result, "error_message")):
            if key in owner:
                owner[key] = _clean(owner[key], private)
        for issue in result.get("issues", ()):
            issue["message"] = _clean(issue["message"], private)
        lines.append(json.dumps(span, sort_keys=True) + "\n")
    text = "".join(lines)
    parse_trace(text)
    return text


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid trace")


def _object(value: object, required: str, optional: str = "") -> dict[str, Any]:
    _require(isinstance(value, dict))
    found = cast("dict[str, Any]", value)
    names = set(required.split())
    _require(names <= found.keys() <= names | set(optional.split()))
    return found


def _items(value: object) -> list[object]:
    _require(isinstance(value, list) and len(cast("list[object]", value)) <= _MAX_ITEMS)
    return cast("list[object]", value)


def _strings(*values: object) -> None:
    _require(all(isinstance(v, str) for v in values))


def _number(value: object, kinds: tuple[type, ...] = (int, float)) -> None:
    # type(), not isinstance: bool is not a number here. NaN fails the comparison.
    _require(type(value) in kinds and 0 <= cast("float", value) <= 1e12)


def _check_json(value: object, depth: int = 0) -> None:
    """Bounded nesting, and every string (keys too) can be printed as UTF-8."""
    _require(depth <= _MAX_DEPTH)
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in cast("dict[str, object]", value).items():
            _check_json(key, depth + 1)
            _check_json(item, depth + 1)
    elif isinstance(value, list):
        for item in cast("list[object]", value):
            _check_json(item, depth + 1)


def _check_call(value: object) -> None:
    call = _object(value, "call_id name arguments")
    _strings(call["call_id"], call["name"])
    _require(isinstance(call["arguments"], dict))


def _check_span(value: object) -> dict[str, Any]:
    _check_json(value)
    span = _object(value, "kind name latency_s", "error turn call result")
    _strings(span["kind"], span["name"], span.get("error", ""))
    _number(span["latency_s"])
    if span["kind"] == "model":
        _require("call" not in span and "result" not in span)
        if "turn" in span:
            turn = _object(span["turn"], "text tool_calls usage")
            _strings(turn["text"])
            for call in _items(turn["tool_calls"]):
                _check_call(call)
            usage = _object(turn["usage"], "input_tokens output_tokens cost_usd")
            _number(usage["input_tokens"], (int,))
            _number(usage["output_tokens"], (int,))
            if usage["cost_usd"] is not None:
                _number(usage["cost_usd"])
        return span
    _require(span["kind"] == "tool" and "turn" not in span)
    _check_call(span.get("call"))
    result = _object(span.get("result"), "call_id name ok output error_kind error_message issues")
    _strings(result["call_id"], result["name"])
    _require(type(result["ok"]) is bool)
    _require(result["error_kind"] is None or result["error_kind"] in list(ToolErrorKind))
    _require(result["error_message"] is None or isinstance(result["error_message"], str))
    for issue in _items(result["issues"]):
        found = _object(issue, "path message")
        _strings(found["path"], found["message"])
    return span


def parse_trace(text: str) -> list[Span]:
    """Spans from untrusted JSON lines; anything unexpected is a ``ValueError``."""
    _require(len(text) <= _MAX_BYTES)
    lines = [line for line in text.split("\n") if line.strip()]
    _require(len(lines) <= _MAX_ITEMS)
    try:
        return [span_from_dict(_check_span(json.loads(line))) for line in lines]
    except RecursionError:
        raise ValueError("invalid trace") from None


def read_trace(path: str) -> list[Span]:
    """Parse a trace file: a regular file only, read up to the size limit."""
    # Non-blocking, so that opening a FIFO returns instead of waiting for a writer.
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as file:
        _require(stat.S_ISREG(os.fstat(file.fileno()).st_mode))
        data = file.read(_MAX_BYTES + 1)
    _require(len(data) <= _MAX_BYTES)
    return parse_trace(data.decode("utf-8"))


def printable(text: str) -> str:
    """Show control, format, separator and unassigned characters as escapes."""
    return "".join(
        c.encode("unicode_escape").decode("ascii")
        if unicodedata.category(c)[0] == "C" or unicodedata.category(c) in ("Zl", "Zp")
        else c
        for c in text
    )


def span_lines(spans: Sequence[Span]) -> list[str]:
    """One line per model or tool call; a gateway-backed tool also shows its attempts."""
    lines: list[str] = []
    for number, span in enumerate(spans, 1):
        line = (
            f"span {number} {span.kind.value} {span.name} "
            f"{span.latency_s * 1000:.1f}ms {span.error or 'ok'}"
        )
        result = span.result
        payload: object = None if result is None else result.output
        if isinstance(payload, dict):
            output = cast("dict[str, Any]", payload)
            if "attempts" in output:
                line += f" attempts={','.join(output['attempts'])} served_by={output['served_by']}"
        lines.append(printable(line))
    return lines
