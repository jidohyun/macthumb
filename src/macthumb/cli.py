from __future__ import annotations

import argparse
from collections.abc import Sequence
from importlib.metadata import version


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="macthumb", description="Let AI agents see and use your iPhone over USB.")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {version('macthumb')}")
    commands = parser.add_subparsers(dest="command", required=True)
    mcp = commands.add_parser("mcp", help="run the MCP server on stdio")
    mcp.add_argument("--allow-control", action="store_true", help="also expose tap and type_text")
    mcp.add_argument("--udid", help="which iPhone to use when more than one is connected")
    mcp.add_argument(
        "--block",
        action="append",
        default=[],
        metavar="BUNDLE_PREFIX",
        help="refuse one more app by bundle id prefix (repeatable)",
    )
    args = parser.parse_args(argv)

    from agent_iphone.backend import CoreDeviceBackend

    from macthumb.server import build_server, make_service

    service = make_service(CoreDeviceBackend(udid=args.udid), extra_blocked=args.block)
    build_server(service, allow_control=args.allow_control).run()
    return 0
