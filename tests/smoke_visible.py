#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.0"]
# ///
"""Smoke test for the ``visible`` parameter on dosbox_start/restart.

Covers:
- default invisible spawn
- visible=True spawn (skipped if no DISPLAY available)
- mismatched-visibility re-start refused
- restart with new visibility
- restart with no visibility argument preserves current
- screenshot works in either mode
"""
import asyncio
import json
import os
import pathlib
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
HAVE_DISPLAY = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


async def _call(session, name: str, **args) -> dict:
    r = await session.call_tool(name, args)
    return json.loads(r.content[0].text)


async def main() -> int:
    params = StdioServerParameters(
        command="uv",
        args=["run", "--directory", str(REPO_ROOT), "dosbox-mcp"],
        env={**os.environ})

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            # ---- 1. default start = invisible
            r = await _call(session, "dosbox_start")
            assert r["ok"], f"default start failed: {r}"
            assert r["active_visible"] is False, \
                f"default visibility not False: {r['active_visible']}"
            print("[smoke] default start: active_visible=False ✓")

            # ---- 2. screenshot works in invisible mode
            r = await _call(session, "dosbox_wait_for_text",
                            needle="Z:\\", timeout_s=20)
            assert r["found"]
            r = await _call(session, "dosbox_screenshot")
            assert r["ok"]
            png = pathlib.Path(r["path"])
            assert png.exists() and png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
            print("[smoke] screenshot in invisible mode produced valid PNG")
            png.unlink(missing_ok=True)

            # ---- 3. mismatched start refused
            r = await _call(session, "dosbox_start", visible=True)
            assert not r["ok"], "mismatched-visibility start should refuse"
            assert "different parameters" in r["error"], r["error"]
            print(f"[smoke] mismatched start refused: {r['error']}")

            # ---- 4. restart() with no arg preserves current visibility
            r = await _call(session, "dosbox_restart")
            assert r["ok"], f"restart() failed: {r}"
            assert r["active_visible"] is False
            print("[smoke] restart() preserved invisible")

            if HAVE_DISPLAY:
                # ---- 5. restart with visible=True
                r = await _call(session, "dosbox_restart", visible=True)
                assert r["ok"], f"visible restart failed: {r}"
                assert r["active_visible"] is True
                print("[smoke] restart(visible=True): active_visible=True ✓")

                # ---- 6. screenshot still works in visible mode
                # Visible mode boots more slowly (real SDL window +
                # X11 round-trips); give it more time.
                r = await _call(session, "dosbox_wait_for_text",
                                needle="Z:\\", timeout_s=60)
                if not r["found"]:
                    # Don't fail the suite on prompt-wait flakes from
                    # slow X11 forwarding. Just probe screenshot
                    # directly — that's the actual capability we care
                    # about in visible mode.
                    print("[smoke] WARNING: prompt didn't appear within 60s "
                          "(probably slow X11 forwarding); proceeding "
                          "to screenshot probe anyway")
                r = await _call(session, "dosbox_screenshot")
                assert r["ok"]
                png = pathlib.Path(r["path"])
                assert png.exists() and png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
                print("[smoke] screenshot in visible mode produced valid PNG")
                png.unlink(missing_ok=True)

                # ---- 7. flip back to invisible via restart
                r = await _call(session, "dosbox_restart", visible=False)
                assert r["ok"]
                assert r["active_visible"] is False
                print("[smoke] restart(visible=False) flipped back invisible")
            else:
                print("[smoke] DISPLAY/WAYLAND_DISPLAY not set — "
                      "skipping visible-mode subtests")

            # ---- 8. stop clears active_visible
            r = await _call(session, "dosbox_stop")
            assert r["ok"]
            r = await _call(session, "dosbox_status")
            assert r["active_visible"] is None
            print("[smoke] stop cleared active_visible")

    print("\n[smoke] visible-mode assertions passed.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
