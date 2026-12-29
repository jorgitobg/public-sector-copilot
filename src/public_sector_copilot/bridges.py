"""Adapters from the four components to agent-harness tools.

Each component is reached the way a real deployment would reach it:
- mcp-toolbox over MCP/stdio, as a separate server process spoken to by the official client;
- sovereign-rag as a library (retrieval plus mandatory-citation answers);
- llm-gateway over HTTP (in-process ASGI transport here, so no port is opened).
The agent loop is synchronous, so async calls run on a private event loop.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import re
import sys
import threading
from dataclasses import dataclass, field
from typing import Any, cast

import anyio
import httpx
from llm_gateway.app import create_app
from llm_gateway.errors import ProviderUnavailable
from llm_gateway.logging_setup import ACCESS_LOGGER
from llm_gateway.providers import CompletionRequest, Provider, ProviderChain
from llm_gateway.settings import Settings
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import CONNECTION_CLOSED, CallToolResult
from sovereign_rag.adapters.extractive import ExtractiveModel
from sovereign_rag.application.answer import answer_question
from sovereign_rag.wiring import build_retriever, default_corpus_dir

_TEXT = re.compile(r"<<<TEXT\n(.*?)\nTEXT>>>", re.DOTALL)

# The mcp-toolbox tools that only read, so sending one a second time is harmless. A tool that is
# not listed here is never re-sent.
_READ_ONLY_TOOLS = frozenset({"search_boe", "get_boe_document", "get_tender", "triage_tenders"})


class McpToolboxError(RuntimeError):
    """A failed toolbox call. The message names the tool and the cause."""


def _cause(error: BaseException) -> str:
    """Type and message of the first underlying error; never empty."""
    while isinstance(error, BaseExceptionGroup):
        error = cast("BaseExceptionGroup[BaseException]", error).exceptions[0]
    name = type(error).__name__
    message = str(error)[:200]
    if message:
        return f"{name}: {message}"
    if isinstance(error, anyio.ClosedResourceError | anyio.BrokenResourceError):
        return f"{name}: the connection to the server process is closed"
    return name


def _is_transport_failure(error: BaseException) -> bool:
    if isinstance(error, McpError):
        return error.error.code == CONNECTION_CLOSED
    # CancelledError: the session task ended while the request was waiting for its answer.
    return isinstance(
        error,
        anyio.ClosedResourceError
        | anyio.BrokenResourceError
        | anyio.EndOfStream
        | ConnectionError
        | concurrent.futures.CancelledError,
    )


class McpToolbox:
    """Calls the real mcp-toolbox server process over one long-lived stdio session.

    The agent loop is synchronous, so the session lives on a private event loop in a helper
    thread. The server process starts lazily on the first call, is reused by every later call
    and is stopped by ``close()`` (or leaving the ``with`` block). A call after ``close()``
    starts a fresh session.

    If the connection to the server is lost, the session is closed; a read-only tool is then
    sent once more to a new process, any other tool fails without being re-sent. A call that
    times out also closes the session and is not re-sent. Every failure is a
    ``McpToolboxError``. ``call_timeout_s`` bounds each startup and each request separately.
    """

    def __init__(
        self, params: StdioServerParameters | None = None, *, call_timeout_s: float = 60.0
    ) -> None:
        self._params = params or StdioServerParameters(
            command=sys.executable, args=["-m", "mcp_toolbox"]
        )
        self.call_timeout_s = call_timeout_s
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._session: ClientSession | None = None

    def __enter__(self) -> McpToolbox:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        # Calls, recovery and close() are serialised: close() waits for the call in flight
        # (bounded by the timeouts) and a call never runs on a session being torn down.
        with self._lock:
            result = self._call_with_recovery(tool, arguments)
        first = result.content[0] if result.content else None
        text = str(getattr(first, "text", ""))
        if result.isError:
            raise McpToolboxError(f"mcp tool {tool} failed: {text[:200]}")
        try:
            return json.loads(text)
        except json.JSONDecodeError as error:
            raise McpToolboxError(f"mcp tool {tool} failed: {_cause(error)}") from error

    def close(self) -> None:
        with self._lock:
            self._stop_session()

    def _call_with_recovery(self, tool: str, arguments: dict[str, Any]) -> CallToolResult:
        attempts = 2 if tool in _READ_ONLY_TOOLS else 1
        lost = ""
        for attempt in range(1, attempts + 1):
            if self._thread is not None and not self._thread.is_alive():
                self._stop_session()  # it ended on its own: nothing has been sent to it
            try:
                session, loop = self._ensure_started()
            except (Exception, concurrent.futures.CancelledError) as error:
                cause = (
                    f"no response within {self.call_timeout_s:g}s"
                    if isinstance(error, TimeoutError)
                    else _cause(error)
                )
                after = f" after a lost connection ({lost})" if lost else ""
                raise McpToolboxError(
                    f"mcp tool {tool}: server failed to start{after} ({cause})"
                ) from error
            try:
                return self._send(session, loop, tool, arguments)
            except TimeoutError as error:
                self._stop_session()  # a server that stopped answering is not reused
                raise McpToolboxError(
                    f"mcp tool {tool} timed out after {self.call_timeout_s:g}s"
                ) from error
            except (Exception, concurrent.futures.CancelledError) as error:
                if not _is_transport_failure(error):
                    raise McpToolboxError(f"mcp tool {tool} failed: {_cause(error)}") from error
                self._stop_session()
                lost = _cause(error)
                if attempt == attempts:
                    how = (
                        f"after {attempts} attempts"
                        if attempts > 1
                        else "and was not retried because it is not known to be read-only"
                    )
                    raise McpToolboxError(
                        f"mcp tool {tool} lost the server connection {how} ({lost})"
                    ) from error
        raise AssertionError("unreachable")  # pragma: no cover

    def _send(
        self,
        session: ClientSession,
        loop: asyncio.AbstractEventLoop,
        tool: str,
        arguments: dict[str, Any],
    ) -> CallToolResult:
        request = session.call_tool(tool, arguments)
        try:
            future = asyncio.run_coroutine_threadsafe(request, loop)
        except RuntimeError as error:  # the loop closed after the liveness check
            request.close()
            raise anyio.ClosedResourceError from error
        try:
            return future.result(timeout=self.call_timeout_s)
        except TimeoutError:
            future.cancel()
            raise

    def _stop_session(self) -> None:
        """Stop the server process and its thread. The caller holds the lock."""
        thread, loop, stop = self._thread, self._loop, self._stop
        self._thread = self._loop = self._stop = self._session = None
        if thread is None or loop is None or stop is None:
            return
        with contextlib.suppress(RuntimeError):  # the loop is already closed
            loop.call_soon_threadsafe(stop.set)
        thread.join(timeout=15)

    def _ensure_started(self) -> tuple[ClientSession, asyncio.AbstractEventLoop]:
        if self._session is not None and self._loop is not None:
            return self._session, self._loop
        loop = asyncio.new_event_loop()
        ready: concurrent.futures.Future[tuple[ClientSession, asyncio.Event]] = (
            concurrent.futures.Future()
        )
        serve = loop.create_task(self._serve(ready))  # loop is not running yet: safe
        thread = threading.Thread(
            target=self._run, args=(loop, serve), name="mcp-toolbox-session", daemon=True
        )
        thread.start()
        try:
            session, stop = ready.result(timeout=self.call_timeout_s)
        except BaseException:
            # Startup failed or timed out: cancel the serving task so its process is stopped.
            with contextlib.suppress(RuntimeError):  # the loop is already closed
                loop.call_soon_threadsafe(serve.cancel)
            thread.join(timeout=15)
            raise
        self._thread, self._loop, self._stop, self._session = thread, loop, stop, session
        return session, loop

    @staticmethod
    def _run(loop: asyncio.AbstractEventLoop, serve: asyncio.Task[None]) -> None:
        try:
            loop.run_until_complete(serve)
        except asyncio.CancelledError:
            pass
        finally:
            # A request still waiting on a session that ended by itself must not hang until its
            # timeout: cancel what is left and let it finish before closing the loop.
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    async def _serve(
        self, ready: concurrent.futures.Future[tuple[ClientSession, asyncio.Event]]
    ) -> None:
        # The transport and session contexts must be entered and left by this one task.
        stop = asyncio.Event()
        try:
            async with (
                stdio_client(self._params) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                ready.set_result((session, stop))
                await stop.wait()
        except BaseException as error:
            if not ready.done():
                ready.set_exception(error)
            elif not isinstance(error, Exception):
                raise


class BoeAnswers:
    """Cited answers from sovereign-rag. Abstains when the corpus has no evidence."""

    def __init__(self) -> None:
        self._retriever, _ = build_retriever(default_corpus_dir())
        self._model = ExtractiveModel()

    def ask(self, question: str) -> dict[str, Any]:
        answer = answer_question(question, self._retriever, self._model)
        seen: dict[str, str] = {}
        for citation in answer.citations:
            seen.setdefault(citation.url, citation.title)
        return {
            "answer": answer.text,
            "abstained": answer.abstained,
            "reason": answer.reason,
            "sources": [{"title": title, "url": url} for url, title in seen.items()],
        }


class LeadLinesProvider:
    """Offline stand-in for a language model: returns the first lines of the text it is given.

    It is NOT a model and cannot paraphrase. It exists so the gateway path (limits, versioned
    prompt, failover, breaker) runs with no key and no network.
    """

    def __init__(self, name: str, *, down: bool = False, max_lines: int = 4) -> None:
        self.name = name
        self.down = down
        self.max_lines = max_lines
        self.calls = 0

    async def complete(self, request: CompletionRequest) -> str:
        self.calls += 1
        if self.down:
            raise ProviderUnavailable("simulated outage")
        match = _TEXT.search(request.prompt)
        body = match.group(1) if match else request.prompt
        return "\n".join(body.splitlines()[: self.max_lines])


@dataclass
class Gateway:
    """llm-gateway reached over HTTP. ``primary_down`` shows failover without a real outage."""

    primary_down: bool = False
    providers: list[LeadLinesProvider] = field(default_factory=lambda: [])

    def __post_init__(self) -> None:
        self.providers = [
            LeadLinesProvider("primary", down=self.primary_down),
            LeadLinesProvider("backup"),
        ]
        providers: list[Provider] = [*self.providers]
        chain = ProviderChain(providers, timeout_s=2.0, breaker_threshold=2)
        self._app = create_app(chain=chain, settings=Settings(max_prompt_chars=4000))
        logging.getLogger(ACCESS_LOGGER).setLevel(logging.CRITICAL)  # keep demo output readable

    def summarize(self, text: str, request_id: str) -> dict[str, Any]:
        return asyncio.run(self._summarize(text, request_id))

    async def _summarize(self, text: str, request_id: str) -> dict[str, Any]:
        transport = httpx.ASGITransport(app=self._app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as client:
            response = await client.post(
                "/v1/summarize", json={"text": text}, headers={"x-request-id": request_id}
            )
        if response.status_code != 200:
            raise RuntimeError(f"gateway returned {response.status_code}")
        return dict(response.json())


__all__ = ["BoeAnswers", "Gateway", "LeadLinesProvider", "McpToolbox", "McpToolboxError"]
