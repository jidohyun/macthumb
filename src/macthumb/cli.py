from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from importlib.metadata import version


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="macthumb", description="Let AI agents see and use your iPhone over USB or Wi-Fi.")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {version('macthumb')}")
    commands = parser.add_subparsers(dest="command", required=True)
    mcp = commands.add_parser("mcp", help="run the MCP server on stdio")
    mcp.add_argument("--udid", help="which iPhone to use when more than one is connected")
    mcp.add_argument(
        "--block",
        action="append",
        default=[],
        metavar="BUNDLE_PREFIX",
        help="refuse one more app by bundle id prefix (repeatable)",
    )
    pair = commands.add_parser("pair", help="pair with the iPhone once so it also works over Wi-Fi")
    pair.add_argument("--udid", help="which iPhone to pair when more than one is plugged in")
    args = parser.parse_args(argv)

    if args.command == "pair":
        import asyncio

        from macthumb.link import pair as pair_phone

        try:
            print(asyncio.run(pair_phone(args.udid)))
        except KeyboardInterrupt:
            print("Pairing stopped.", file=sys.stderr)
            return 130
        return 0

    from agent_iphone.backend import CoreDeviceBackend

    from macthumb.link import PhoneLink
    from macthumb.mirror import Mirror, build_app
    from macthumb.server import build_server, make_service

    backend = CoreDeviceBackend(udid=args.udid)
    service = make_service(backend, extra_blocked=args.block)
    build_server(service, Mirror(app=build_app), PhoneLink(backend, args.udid)).run()
    return 0
