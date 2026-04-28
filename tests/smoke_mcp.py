#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.0"]
# ///
"""End-to-end smoke test: spawn the dosbox-mcp server as a subprocess,
drive it over stdio with the official MCP client SDK, exercise enough
of the tool surface to trust the integration.

Run:
    DOSBOX_X_BIN=/home/jd/DOSBox/dosbox-x-remotedebug/src/dosbox-x \\
    uv run tests/smoke_mcp.py
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


REPO_ROOT = Path(__file__).resolve().parents[1]


async def main() -> int:
    params = StdioServerParameters(
        command="uv",
        args=["run", "--directory", str(REPO_ROOT), "dosbox-mcp"],
        env={**os.environ},
    )

    print("[smoke] launching dosbox-mcp server...")
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            print("[smoke] session initialised\n")

            # ---- 1. tools/list
            tools = await session.list_tools()
            names = [t.name for t in tools.tools]
            print(f"[smoke] {len(names)} tools advertised:")
            for n in names:
                print(f"        {n}")
            assert "dosbox_status" in names
            assert "dosbox_screen" in names
            assert "dosbox_type" in names
            print()

            # ---- 2. dosbox_status before any spawn
            r = await session.call_tool("dosbox_status", {})
            payload = json.loads(r.content[0].text)
            print("[smoke] dosbox_status (pre-spawn):", payload)
            assert payload["ok"] is True
            assert payload["running"] is False, "expected not running yet"
            print()

            # ---- 3. dosbox_start triggers spawn-on-demand
            print("[smoke] calling dosbox_start — should spawn DOSBox-X...")
            t0 = time.monotonic()
            r = await session.call_tool("dosbox_start", {})
            payload = json.loads(r.content[0].text)
            dt = time.monotonic() - t0
            assert payload["ok"], f"start failed: {payload}"
            print(f"[smoke] dosbox-x running after {dt:.1f}s "
                  f"(listener up; DOS still booting)")

            # ---- 4. wait for the DOS prompt (DOS init takes a few seconds
            # past listener-up).
            r = await session.call_tool(
                "dosbox_wait_for_text",
                {"needle": "Z:\\", "timeout_s": 20})
            payload = json.loads(r.content[0].text)
            assert payload["ok"] and payload["found"], f"prompt: {payload}"
            print(f"[smoke] prompt at row {payload['row']}: "
                  f"{payload['line']!r}")
            print()

            # ---- 5. type 'dir', read screen, assert listing
            r = await session.call_tool("dosbox_type", {"text": "dir\n"})
            assert json.loads(r.content[0].text)["ok"]

            r = await session.call_tool(
                "dosbox_wait_for_text",
                {"needle": "AUTOEXEC", "timeout_s": 5})
            payload = json.loads(r.content[0].text)
            assert payload["ok"] and payload["found"], \
                f"AUTOEXEC not found: {payload}"
            print(f"[smoke] DIR listed AUTOEXEC at row {payload['row']}\n")

            # ---- 6. CPU read
            r = await session.call_tool("dosbox_read_registers", {})
            payload = json.loads(r.content[0].text)
            assert payload["ok"]
            regs = payload["registers"]
            assert "eip" in regs and "cs" in regs
            print(f"[smoke] eip=0x{regs['eip']:x}  cs=0x{regs['cs']:x}")

            # ---- 7. memory: read VGA text page first 16 bytes
            r = await session.call_tool(
                "dosbox_read_memory", {"address": "0xb8000", "length": 16})
            payload = json.loads(r.content[0].text)
            assert payload["ok"]
            assert len(payload["hex"]) == 32
            print(f"[smoke] VGA[0..16] = {payload['hex']}\n")

            # ---- 8. dosbox_stop -- clean shutdown
            r = await session.call_tool("dosbox_stop", {})
            payload = json.loads(r.content[0].text)
            assert payload["ok"]
            print("[smoke] dosbox_stop ok")

            r = await session.call_tool("dosbox_status", {})
            payload = json.loads(r.content[0].text)
            assert payload["running"] is False
            print(f"[smoke] post-stop status: {payload}\n")

    print("[smoke] all assertions passed.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
