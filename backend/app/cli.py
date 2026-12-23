"""The `sfs` command.

    sfs mcp [--url http://localhost:8080]    MCP server over stdio, for agents
"""
from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sfs", description="Sidewinder Flow Studio")
    sub = parser.add_subparsers(dest="command", required=True)
    mcp = sub.add_parser("mcp", help="let an agent build and run flows (MCP over stdio)",
                         description="MCP server over stdio. It forwards to a running SFS. If SFS asks for a "
                                     "password, put an API token (Meta → Settings → Sign-in) in SFS_API_TOKEN.")
    mcp.add_argument("--url", help="where SFS runs (default: SFS_URL, else localhost:8080 or :8000)")
    args = parser.parse_args(argv)
    from app.mcp.bridge import main as bridge
    return bridge(args.url)


if __name__ == "__main__":
    sys.exit(main())
