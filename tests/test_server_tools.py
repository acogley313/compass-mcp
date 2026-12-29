"""Tests for how the MCP server runs its tools."""
from __future__ import annotations

import inspect
import subprocess
import sys
import threading
from pathlib import Path

import anyio

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import server  # noqa: E402


class Client:
    def __init__(self, ping):
        self.ping = ping


def test_waiting_training_call_does_not_hold_up_production(monkeypatch):
    waiting, release = threading.Event(), threading.Event()

    def sign_in_pending():
        waiting.set()
        assert release.wait(10)
        return {"response": "trn"}
    monkeypatch.setattr(server, "_compass_trn", Client(sign_in_pending))
    monkeypatch.setattr(server, "_compass_prod", Client(lambda: {"response": "prd"}))
    order = []

    async def call(name):
        await server.mcp.call_tool(name, {})
        order.append(name)

    async def main():
        async with anyio.create_task_group() as tg:
            tg.start_soon(call, "ping_compass_trn")
            assert await anyio.to_thread.run_sync(waiting.wait, 5)
            try:
                with anyio.fail_after(5):
                    await call("ping_compass")
            finally:
                release.set()
    anyio.run(main)
    assert order == ["ping_compass", "ping_compass_trn"]


def test_exports_take_turns():
    running, most = 0, 0
    mcp = server._ThreadedMCP("test")

    @mcp.tool()
    def export_something(n: int) -> int:
        nonlocal running, most
        running += 1
        most = max(most, running)
        threading.Event().wait(0.05)
        running -= 1
        return n

    async def main():
        async with anyio.create_task_group() as tg:
            for n in range(3):
                tg.start_soon(mcp.call_tool, "export_something", {"n": n})
    anyio.run(main)
    assert most == 1


def export_tool():
    """An MCP server whose export blocks until released, and what it ran."""
    mcp = server._ThreadedMCP("test")
    started, release, ran = threading.Event(), threading.Event(), []

    @mcp.tool()
    def export_something(n: int) -> int:
        ran.append(n)
        started.set()
        assert release.wait(10)
        return n

    @mcp.tool()
    def ping() -> str:
        return "pong"
    return mcp, started, release, ran


def test_cancelled_export_leaves_the_queue():
    mcp, started, release, ran = export_tool()

    async def main():
        async with anyio.create_task_group() as tg:
            tg.start_soon(mcp.call_tool, "export_something", {"n": 1})
            assert await anyio.to_thread.run_sync(started.wait, 5)
            with anyio.move_on_after(0.1) as queued:
                await mcp.call_tool("export_something", {"n": 2})
            release.set()
            assert queued.cancelled_caught
    anyio.run(main)
    assert ran == [1]


def test_queued_exports_leave_worker_threads_free():
    mcp, started, release, ran = export_tool()

    async def main():
        workers = int(anyio.to_thread.current_default_thread_limiter().total_tokens)
        async with anyio.create_task_group() as tg:
            for n in range(workers + 1):
                tg.start_soon(mcp.call_tool, "export_something", {"n": n})
            await anyio.sleep(0.1)
            try:
                with anyio.fail_after(2):
                    await mcp.call_tool("ping", {})
            finally:
                release.set()
    anyio.run(main)


def test_tools_keep_their_arguments_and_descriptions():
    tools = {t.name: t for t in anyio.run(server.mcp.list_tools)}
    assert len(tools) == 10
    for name, tool in tools.items():
        fn = getattr(server, name)
        assert tool.description == fn.__doc__
        assert list(tool.inputSchema["properties"]) == list(inspect.signature(fn).parameters)


def test_self_test_fails_with_a_message_when_it_cannot_connect(tmp_path):
    r = subprocess.run(
        [sys.executable, str(ROOT / "server.py"), "--selftest"], capture_output=True, text=True,
        cwd=tmp_path, env={"IONAPI_FILE": str(tmp_path / "missing.ionapi"), "HOME": str(tmp_path)})
    assert r.returncode == 1
    assert "ERROR:" in r.stderr and "Traceback" not in r.stderr
