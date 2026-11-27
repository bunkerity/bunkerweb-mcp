"""Smoke-test an MCP stdio server: ``initialize`` then ``tools/list``.

Usage: ``python scripts/smoke_stdio.py <command> [args...]``. The command runs as a child
process with this process's environment. Prints the tool count and exits 0 when at least one
tool is listed; any failure or an empty list exits non-zero.
"""

import asyncio
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

TIMEOUT_SECONDS = 60


async def smoke(command: str, args: list[str]) -> int:
    """Run ``initialize`` and ``tools/list`` against a stdio server.

    Args:
        command: Executable that speaks MCP over stdio.
        args: Arguments passed to the executable.

    Returns:
        The number of tools the server lists.
    """
    params = StdioServerParameters(command=command, args=args, env=dict(os.environ))
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.list_tools()
        return len(result.tools)


def main(argv: list[str]) -> int:
    """Entry point; returns the process exit code."""
    if len(argv) < 2:
        print("usage: smoke_stdio.py <command> [args...]", file=sys.stderr)
        return 2
    try:
        count = asyncio.run(asyncio.wait_for(smoke(argv[1], argv[2:]), TIMEOUT_SECONDS))
    except Exception as exc:  # any failure must fail the smoke check
        print(f"smoke failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if count < 1:
        print("smoke failed: tools/list returned no tools", file=sys.stderr)
        return 1
    print(f"tools: {count}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
