#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.0"]
# ///
"""Stress test for the screendump pending/path race.

Reproduces (and verifies the fix for) the upstream bug where
QMP screendump returns 'Screenshot capture failed - no file
created' while DOSBox-X has actually written the PNG. The race
fires more often when PNG encoding is slow (high resolution,
graphics modes).

Strategy:
- Boot DOSBox-X, switch to MODE 132,60 (≈3× the data of the
  default 80×25). Run 30 rapid back-to-back screenshots.
- Then go back to text mode and do another 30. Rapid-fire
  exercises the timing window from both sides.
- Verify every screenshot succeeded AND wrote a valid PNG.

Without the hardware.cpp fix this test is expected to produce
several '"no file created"' errors per run. With the fix, zero.
"""
import asyncio
import json
import os
import pathlib
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
ROUNDS_PER_PHASE = 30


async def _call(session, name: str, **args) -> dict:
    r = await session.call_tool(name, args)
    return json.loads(r.content[0].text)


async def _rapidfire(session, label: str, n: int) -> tuple[int, int]:
    """Run n screenshots back-to-back. Return (success, fail)."""
    success = 0
    fail = 0
    failures: list[str] = []
    t0 = time.monotonic()
    for i in range(n):
        r = await _call(session, "dosbox_screenshot")
        if r["ok"]:
            png = pathlib.Path(r["path"])
            if png.exists() and png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n":
                success += 1
                png.unlink(missing_ok=True)
            else:
                fail += 1
                failures.append(f"#{i}: ok-but-not-png at {png}")
        else:
            fail += 1
            failures.append(f"#{i}: {r.get('error','?')}")
    dt = time.monotonic() - t0
    print(f"[{label}] {success}/{n} succeeded in {dt:.1f}s "
          f"({n/dt:.1f} screenshots/s)")
    for f in failures[:5]:
        print(f"   fail: {f}")
    if len(failures) > 5:
        print(f"   ... and {len(failures)-5} more")
    return success, fail


async def main() -> int:
    params = StdioServerParameters(
        command="uv",
        args=["run", "--directory", str(REPO_ROOT), "dosbox-mcp"],
        env={**os.environ})

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            # ---- 1. boot, wait for prompt
            r = await _call(session, "dosbox_start")
            assert r["ok"], f"start: {r}"
            r = await _call(session, "dosbox_wait_for_text",
                            needle="Z:\\", timeout_s=20)
            assert r["found"]
            print("[setup] booted to Z:\\>")

            # ---- 2. baseline: 80x25 text mode (smaller frames; bug rare)
            ok_a, fail_a = await _rapidfire(
                session, "80x25 text", ROUNDS_PER_PHASE)

            # ---- 3. Switch to MODE 132,60 — that's about 3x the data
            # of 80x25 (132*60*2 = 15840 bytes vs 80*25*2 = 4000).
            # Encoding takes meaningfully longer and stresses the
            # bug's timing window.
            r = await _call(session, "dosbox_type", text="mode 132,60\n")
            assert r["ok"]
            await asyncio.sleep(1.5)  # let mode change settle
            ok_b, fail_b = await _rapidfire(
                session, "132x60 text", ROUNDS_PER_PHASE)

            # ---- 4. summary
            await _call(session, "dosbox_stop")

            total_n = ROUNDS_PER_PHASE * 2
            total_ok = ok_a + ok_b
            total_fail = fail_a + fail_b
            print()
            print(f"[summary] {total_ok}/{total_n} succeeded "
                  f"({total_fail} failures)")
            if total_fail:
                print("[summary] FAILURES — race not fully fixed.")
                return 1
            print("[summary] all screenshots round-tripped cleanly.")
            return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
