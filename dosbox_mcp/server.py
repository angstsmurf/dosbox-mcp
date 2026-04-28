"""FastMCP server entry point for dosbox-mcp.

Registers every callable from `dosbox_mcp.tools.ALL_TOOLS` with the
MCP server and runs the stdio transport. That's it — no other plumbing
lives here.
"""
from __future__ import annotations

import atexit
import signal
import sys

from mcp.server.fastmcp import FastMCP

from . import tools
from .state import get_state


def _build_server() -> FastMCP:
    mcp = FastMCP(
        name="dosbox-mcp",
        instructions=(
            "Drive a DOSBox-X emulator instance for LLM-driven automation "
            "and reverse engineering. The emulator is spawned automatically "
            "the first time any tool is called (or call dosbox_start). All "
            "addresses are linear (post-segmentation) — see the README "
            "address-convention note. After errors, dosbox_status will "
            "tell you whether the process and the GDB/QMP clients are "
            "still healthy."),
    )
    for fn in tools.ALL_TOOLS:
        # FastMCP picks up the docstring as the description and the
        # type hints as the schema. We pass an explicit name so the
        # `dosbox_` prefix is preserved.
        mcp.add_tool(fn, name=fn.__name__,
                     description=fn.__doc__.strip() if fn.__doc__ else None)
    return mcp


def _install_shutdown_hooks() -> None:
    """Best-effort: kill the DOSBox-X subprocess on SIGTERM/SIGINT/exit."""
    state = get_state()

    def _shutdown(*_):
        state.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    atexit.register(state.stop)


def main() -> None:
    _install_shutdown_hooks()
    server = _build_server()
    server.run("stdio")


if __name__ == "__main__":
    main()
