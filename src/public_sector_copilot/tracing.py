"""Presentation of the harness tracer's spans; recording and replay live in agent-harness."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any, cast

from agent_harness.application.tracing import Tracer
from agent_harness.domain.trace import Span

_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH", re.IGNORECASE)


def _private_values(environ: Mapping[str, str]) -> list[str]:
    """Secret-named values from 4 characters, any other value from 8; longest first.

    Shorter values (``1``, ``true``, ``C.UTF``) would blank ordinary text and identify nothing.
    """
    found = {v for k, v in environ.items() if len(v) >= (4 if _SECRET_NAME.search(k) else 8)}
    return sorted(found, key=len, reverse=True)


def _scrub(value: object, private: Sequence[str]) -> object:
    if isinstance(value, str):
        for secret in private:
            value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, dict):
        items = cast("dict[str, object]", value).items()
        return {str(_scrub(k, private)): _scrub(v, private) for k, v in items}
    if isinstance(value, list):
        return [_scrub(v, private) for v in cast("list[object]", value)]
    return value


def export_jsonl(tracer: Tracer) -> str:
    """The harness's JSON lines, with environment values removed from every string."""
    private = _private_values(os.environ)
    return "".join(
        json.dumps(_scrub(json.loads(line), private), sort_keys=True) + "\n"
        for line in tracer.to_jsonl().splitlines()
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
        lines.append(line)
    return lines
