"""A managed worker must not discover tools before its new MCP loop runs."""

import threading
import time

from tools import mcp_tool as origin
from tools import mcp_tool_loop as loop_module


def test_ensure_mcp_loop_waits_for_delayed_thread_start(monkeypatch):
    original_thread = threading.Thread
    original_loop = origin._mcp_loop
    original_mcp_thread = origin._mcp_thread
    assert original_loop is None or not original_loop.is_running()

    class DelayedThread(original_thread):
        def run(self):
            time.sleep(0.1)
            super().run()

    monkeypatch.setattr(loop_module.threading, "Thread", DelayedThread)
    try:
        loop_module._ensure_mcp_loop()
        assert loop_module._running_loop() is origin._mcp_loop
        assert loop_module._run_on_mcp_loop(lambda: _answer()) == 42
    finally:
        loop_module._stop_mcp_loop()
        origin._mcp_loop = original_loop
        origin._mcp_thread = original_mcp_thread


async def _answer():
    return 42
