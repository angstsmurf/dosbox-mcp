#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.0"]
# ///
"""Smoke test for dosbox_screenshot and dosbox_press_combo."""
import asyncio
import json
import os
import pathlib
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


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

            # ---- 1. tool list contains the new ones
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            assert "dosbox_screenshot" in names, "screenshot not advertised"
            assert "dosbox_press_combo" in names, "press_combo not advertised"
            print(f"[smoke] {len(names)} tools; new ones present.")

            # ---- 2. boot to DOS prompt
            r = await _call(session, "dosbox_start")
            assert r["ok"], f"start: {r}"
            r = await _call(session, "dosbox_wait_for_text",
                            needle="Z:\\", timeout_s=20)
            assert r["found"]

            # ---- 3. dosbox_screenshot to a temp path we control
            png_path = "/tmp/dosbox-mcp-smoke.png"
            try:
                pathlib.Path(png_path).unlink()
            except FileNotFoundError:
                pass
            r = await _call(session, "dosbox_screenshot", path=png_path)
            assert r["ok"], f"screenshot: {r}"
            assert r["path"] == png_path, f"path round-trip: {r}"
            assert r["format"] == "png"
            assert isinstance(r["size"], int) and r["size"] > 0
            data = pathlib.Path(png_path).read_bytes()
            # PNG magic.
            assert data[:8] == b"\x89PNG\r\n\x1a\n", \
                f"file at {png_path} doesn't look like a PNG: {data[:16].hex()}"
            print(f"[smoke] screenshot {r['size']} B at {png_path} (valid PNG)")

            # ---- 4. dosbox_screenshot with no path -> tempfile
            r = await _call(session, "dosbox_screenshot")
            assert r["ok"]
            tmp_path = pathlib.Path(r["path"])
            assert tmp_path.exists()
            assert tmp_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
            print(f"[smoke] auto-tempfile screenshot at {tmp_path}")
            tmp_path.unlink(missing_ok=True)

            # ---- 5. dosbox_press_combo: empty list refused
            r = await _call(session, "dosbox_press_combo", keys=[])
            assert not r["ok"]
            assert "non-empty" in r["error"]
            print("[smoke] empty combo correctly refused")

            # ---- 6. dosbox_press_combo: ctrl+f5 should trigger DOSBox-X's
            # screenshot keybinding. We don't try to verify that side-effect
            # here (it's hard to detect race-free); we just check the combo
            # tool itself reports OK and key state is clean afterwards.
            r = await _call(session, "dosbox_press_combo",
                            keys=["ctrl", "f5"], hold_ms=50)
            assert r["ok"], f"combo: {r}"
            assert r["combo"] == ["ctrl", "f5"]
            print("[smoke] ctrl+f5 combo reports OK")

            # ---- 7. another combo (alt+enter — fullscreen toggle)
            r = await _call(session, "dosbox_press_combo",
                            keys=["alt", "ret"], hold_ms=50)
            assert r["ok"]
            print("[smoke] alt+ret combo reports OK")

            # ---- 8. confirm subsequent normal interaction still works
            # (i.e., we didn't leave any keys stuck down).
            r = await _call(session, "dosbox_type", text="ver\n")
            assert r["ok"]
            r = await _call(session, "dosbox_wait_for_text",
                            needle="DOSBox-X", timeout_s=5)
            assert r["found"], "post-combo `ver` didn't echo — stuck modifier?"
            print("[smoke] post-combo typing still works (no stuck mods)")

            # cleanup
            await _call(session, "dosbox_stop")
            pathlib.Path(png_path).unlink(missing_ok=True)

    print("\n[smoke] all extras assertions passed.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
