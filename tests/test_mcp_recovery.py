"""A dead or unstartable MCP server: one bounded restart for reads, readable errors otherwise."""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from agent_harness.domain.tools import ToolCall
from mcp import StdioServerParameters
from test_mcp_session import pids, recording, wait_gone

from public_sector_copilot.bridges import McpToolbox, McpToolboxError
from public_sector_copilot.copilot import Copilot

GO: dict[str, Any] = {"verdict": "GO", "limit": 1}

# A minimal stdio server whose failures can be chosen, which the real one cannot do on demand.
# "die": exits on receiving a tool call, without answering it.
# "deaf": answers one call, then closes its input but stays alive.
# "garbled": answers with text that is not JSON.
_FAKE = """
import json, os, sys, time
mode, pid_file, calls = sys.argv[1:4]
open(pid_file, "a").write(f"{os.getpid()}\\n")
while line := sys.stdin.readline():
    request = json.loads(line)
    method = request.get("method")
    if method == "initialize":
        result = {"protocolVersion": request["params"]["protocolVersion"],
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": "0"}}
    elif method == "tools/call":
        open(calls, "a").write(request["params"]["name"] + "\\n")
        if mode == "die":
            os._exit(3)
        result = {"content": [{"type": "text", "text": "oops" if mode == "garbled" else "{}"}]}
    elif method == "tools/list":
        result = {"tools": []}
    else:
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
    if method == "tools/list" and mode == "deaf":
        os.close(0)
        time.sleep(60)
"""

# Starts the real server the first time; every later start exits at once.
_ONCE = (
    "import os, runpy, sys;"
    "first = not os.path.exists(sys.argv[1]);"
    "open(sys.argv[1], 'a').write(str(os.getpid()) + '\\n');"
    "first or sys.exit(3);"
    "sys.argv = ['mcp_toolbox'];"
    "runpy.run_module('mcp_toolbox', run_name='__main__')"
)


def fake(mode: str, tmp_path: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-c", _FAKE, mode, str(tmp_path / "pids"), str(tmp_path / "calls")],
    )


_earlier_threads: set[threading.Thread] = set()


@pytest.fixture(autouse=True)
def ignore_threads_of_earlier_tests() -> None:
    _earlier_threads.clear()
    _earlier_threads.update(threading.enumerate())


def session_threads() -> list[threading.Thread]:
    return [
        t
        for t in threading.enumerate()
        if t.name == "mcp-toolbox-session" and t not in _earlier_threads
    ]


def kill(pid: int) -> None:
    os.kill(pid, signal.SIGKILL)
    time.sleep(0.5)  # let the client notice the closed pipe, as between two agent steps


def assert_nothing_left(pid_file: Path) -> None:
    assert all(wait_gone(pid) for pid in pids(pid_file))
    assert not session_threads()


def test_a_read_after_the_server_is_killed_uses_a_new_process(tmp_path: Path) -> None:
    pid_file = tmp_path / "pids"
    with McpToolbox(recording(pid_file)) as toolbox:
        toolbox.call("triage_tenders", GO)
        kill(pids(pid_file)[0])
        assert toolbox.call("triage_tenders", GO)["count"] == 1
        assert toolbox.call("triage_tenders", GO)["count"] == 1
    first, second = pids(pid_file)
    assert first != second
    assert_nothing_left(pid_file)


def test_a_server_killed_during_a_read_is_replaced(tmp_path: Path) -> None:
    pid_file = tmp_path / "pids"
    with McpToolbox(recording(pid_file), call_timeout_s=20.0) as toolbox:
        toolbox.call("triage_tenders", GO)
        first = pids(pid_file)[0]
        os.kill(first, signal.SIGSTOP)  # the next request stays in flight
        killer = threading.Timer(0.5, os.kill, (first, signal.SIGKILL))
        killer.start()
        assert toolbox.call("triage_tenders", GO)["count"] == 1
        killer.join()
    assert len(pids(pid_file)) == 2
    assert_nothing_left(pid_file)


def test_concurrent_reads_after_a_kill_share_one_new_process(tmp_path: Path) -> None:
    pid_file = tmp_path / "pids"
    results: list[int] = []
    with McpToolbox(recording(pid_file)) as toolbox:
        toolbox.call("triage_tenders", GO)
        kill(pids(pid_file)[0])
        workers = [
            threading.Thread(
                target=lambda: results.append(toolbox.call("triage_tenders", GO)["count"])
            )
            for _ in range(4)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=60)
    assert results == [1, 1, 1, 1] and len(pids(pid_file)) == 2
    assert_nothing_left(pid_file)


def test_close_during_recovery_leaves_nothing_running(tmp_path: Path) -> None:
    pid_file = tmp_path / "pids"
    toolbox = McpToolbox(recording(pid_file))
    toolbox.call("triage_tenders", GO)
    kill(pids(pid_file)[0])
    results: list[int] = []
    worker = threading.Thread(
        target=lambda: results.append(toolbox.call("triage_tenders", GO)["count"])
    )
    worker.start()
    deadline = time.monotonic() + 30
    while len(pids(pid_file)) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)  # the replacement is starting
    toolbox.close()
    worker.join(timeout=60)
    assert results == [1]
    assert_nothing_left(pid_file)


def test_a_read_is_attempted_at_most_twice(tmp_path: Path) -> None:
    with McpToolbox(fake("die", tmp_path), call_timeout_s=20.0) as toolbox:
        with pytest.raises(McpToolboxError, match=r"triage_tenders.*2 attempts.*Connection closed"):
            toolbox.call("triage_tenders", GO)
        assert len((tmp_path / "calls").read_text().split()) == 2
        assert len(pids(tmp_path / "pids")) == 2
    assert_nothing_left(tmp_path / "pids")


def test_a_tool_not_known_to_be_read_only_is_never_sent_twice(tmp_path: Path) -> None:
    with McpToolbox(fake("die", tmp_path), call_timeout_s=20.0) as toolbox:
        with pytest.raises(McpToolboxError, match=r"delete_everything.*not retried"):
            toolbox.call("delete_everything", {})
        assert (tmp_path / "calls").read_text().split() == ["delete_everything"]
    assert_nothing_left(tmp_path / "pids")


def test_an_unreadable_answer_is_a_typed_failure_and_is_not_retried(tmp_path: Path) -> None:
    with McpToolbox(fake("garbled", tmp_path), call_timeout_s=20.0) as toolbox:
        with pytest.raises(McpToolboxError, match=r"triage_tenders.*JSONDecodeError"):
            toolbox.call("triage_tenders", GO)
        assert (tmp_path / "calls").read_text().split() == ["triage_tenders"]
    assert_nothing_left(tmp_path / "pids")


def test_a_broken_pipe_to_a_live_server_is_recovered_and_the_old_one_stopped(
    tmp_path: Path,
) -> None:
    with McpToolbox(fake("deaf", tmp_path), call_timeout_s=20.0) as toolbox:
        assert toolbox.call("triage_tenders", GO) == {}
        time.sleep(0.5)
        assert toolbox.call("triage_tenders", GO) == {}
        assert len(pids(tmp_path / "pids")) == 2
    assert_nothing_left(tmp_path / "pids")


def test_a_hung_server_is_discarded_after_a_timeout_without_resending(tmp_path: Path) -> None:
    pid_file = tmp_path / "pids"
    with McpToolbox(recording(pid_file)) as toolbox:
        toolbox.call("triage_tenders", GO)
        os.kill(pids(pid_file)[0], signal.SIGSTOP)
        toolbox.call_timeout_s = 1.0
        with pytest.raises(McpToolboxError, match=r"triage_tenders timed out after 1"):
            toolbox.call("triage_tenders", GO)
        assert len(pids(pid_file)) == 1 and wait_gone(pids(pid_file)[0])
        toolbox.call_timeout_s = 60.0
        assert toolbox.call("triage_tenders", GO)["count"] == 1
    assert_nothing_left(pid_file)


def test_a_restart_that_fails_reports_both_causes(tmp_path: Path) -> None:
    pid_file = tmp_path / "pids"
    once = StdioServerParameters(command=sys.executable, args=["-c", _ONCE, str(pid_file)])
    with McpToolbox(once, call_timeout_s=20.0) as toolbox:
        toolbox.call("triage_tenders", GO)
        kill(pids(pid_file)[0])
        with pytest.raises(McpToolboxError) as caught:
            toolbox.call("triage_tenders", GO)
    message = str(caught.value)
    assert "triage_tenders" in message and "failed to start" in message
    assert "Connection closed" in message and "lost connection" in message
    assert len(pids(pid_file)) == 2
    assert_nothing_left(pid_file)


@pytest.mark.parametrize(
    ("params", "cause"),
    [
        (StdioServerParameters(command="/nonexistent/mcp-server"), "FileNotFoundError"),
        (StdioServerParameters(command=sys.executable, args=["-c", "raise SystemExit(3)"]), ""),
        (
            StdioServerParameters(
                command=sys.executable, args=["-c", "import time; time.sleep(60)"]
            ),
            "no response within 2",
        ),
    ],
    ids=["missing-command", "exits-at-once", "never-answers"],
)
def test_a_server_that_cannot_start_is_a_typed_failed_result(
    params: StdioServerParameters, cause: str
) -> None:
    copilot = Copilot(toolbox=McpToolbox(params, call_timeout_s=2.0))
    started = time.monotonic()
    result = copilot.registry().dispatch(ToolCall("x", "find_tenders", {"verdict": "GO"}))
    elapsed = time.monotonic() - started
    copilot.close()
    assert not result.ok and result.error_kind is not None
    message = result.error_message or ""
    assert "McpToolboxError: mcp tool triage_tenders: server failed to start (" in message
    assert not message.endswith("()") and cause in message
    assert elapsed < 2.0 + 8.0  # the timeout plus stopping the process
    assert not session_threads()
