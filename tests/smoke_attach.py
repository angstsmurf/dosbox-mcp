#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.0"]
# ///
"""Attach-mode smoke test.

Starts a DOSBox-X process *outside* the MCP, then drives it via the
``dosbox_attach`` tool. Verifies that:

- The MCP recognises an externally-managed instance.
- ``dosbox_stop`` only disconnects (does not kill the process).
- ``dosbox_detach`` is equivalent.
- ``dosbox_restart`` refuses while attached.
"""
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


REPO_ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_listener(port: int, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.1)
            try:
                s.connect(("127.0.0.1", port))
                return
            except OSError:
                pass
        time.sleep(0.1)
    raise TimeoutError(f"listener on :{port} never opened")


async def main() -> int:
    binary = os.environ.get("DOSBOX_X_BIN")
    if not binary:
        print("DOSBOX_X_BIN must be set", file=sys.stderr)
        return 2

    gdb_port = _free_port()
    qmp_port = _free_port()
    if qmp_port == gdb_port:
        qmp_port = _free_port()

    conf = tempfile.NamedTemporaryFile(
        prefix="dosbox-attach-test-", suffix=".conf",
        delete=False, mode="w")
    conf.write(
        f"[dosbox]\n"
        f"gdbserver = true\n"
        f"gdbserver port = {gdb_port}\n"
        f"qmpserver = true\n"
        f"qmpserver port = {qmp_port}\n")
    conf.close()

    log = tempfile.NamedTemporaryFile(
        prefix="dosbox-attach-test-", suffix=".log",
        delete=False, mode="w+b")

    env = os.environ.copy()
    env.setdefault("SDL_VIDEODRIVER", "dummy")
    env.setdefault("SDL_AUDIODRIVER", "dummy")

    print(f"[smoke] starting DOSBox-X externally on :{gdb_port}/:{qmp_port}")
    proc = subprocess.Popen(
        [binary, "-conf", conf.name],
        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        env=env, preexec_fn=os.setsid)

    try:
        _wait_listener(gdb_port)
        _wait_listener(qmp_port)
        print("[smoke] external DOSBox-X is up\n")

        # Now spin up the MCP server and exercise attach-mode.
        params = StdioServerParameters(
            command="uv",
            args=["run", "--directory", str(REPO_ROOT), "dosbox-mcp"],
            env={**os.environ})

        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                print("[smoke] MCP session up")

                # ---- attach
                r = await session.call_tool(
                    "dosbox_attach",
                    {"host": "127.0.0.1", "gdb_port": gdb_port,
                     "qmp_port": qmp_port})
                payload = json.loads(r.content[0].text)
                assert payload["ok"], f"attach: {payload}"
                assert payload["externally_managed"] is True
                assert payload["running"] is True
                print(f"[smoke] attached: ports {gdb_port}/{qmp_port}, "
                      "externally_managed=True\n")

                # ---- restart should refuse while attached
                r = await session.call_tool("dosbox_restart", {})
                payload = json.loads(r.content[0].text)
                assert not payload["ok"], "restart should have refused"
                print(f"[smoke] dosbox_restart correctly refused: "
                      f"{payload['error']}\n")

                # ---- a real round-trip via attach
                r = await session.call_tool(
                    "dosbox_wait_for_text",
                    {"needle": "Z:\\", "timeout_s": 20})
                payload = json.loads(r.content[0].text)
                assert payload["ok"] and payload["found"]
                print(f"[smoke] prompt at row {payload['row']}")

                r = await session.call_tool(
                    "dosbox_type", {"text": "ver\n"})
                assert json.loads(r.content[0].text)["ok"]
                r = await session.call_tool(
                    "dosbox_wait_for_text",
                    {"needle": "DOSBox-X", "timeout_s": 5})
                assert json.loads(r.content[0].text)["found"]
                print("[smoke] typed `ver` and saw DOSBox-X echo\n")

                # ---- stop should NOT kill the external process
                r = await session.call_tool("dosbox_stop", {})
                assert json.loads(r.content[0].text)["ok"]
                assert proc.poll() is None, \
                    "external DOSBox-X was killed by dosbox_stop!"
                print("[smoke] dosbox_stop disconnected, did NOT kill the "
                      "external DOSBox-X\n")

                # ---- re-attach + detach
                r = await session.call_tool(
                    "dosbox_attach",
                    {"host": "127.0.0.1", "gdb_port": gdb_port,
                     "qmp_port": qmp_port})
                assert json.loads(r.content[0].text)["ok"]
                r = await session.call_tool("dosbox_detach", {})
                assert json.loads(r.content[0].text)["ok"]
                assert proc.poll() is None, \
                    "external DOSBox-X was killed by dosbox_detach!"
                print("[smoke] dosbox_detach also leaves external alive\n")

        print("[smoke] all attach-mode assertions passed.")
        return 0
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=3)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
