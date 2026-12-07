from __future__ import annotations

import argparse
import asyncio
import signal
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
    mcp.add_argument(
        "--input",
        choices=["usb", "bt"],
        default="usb",
        help="how taps and typing reach the phone: usb, or bt to act as its Bluetooth keyboard and pointer",
    )
    pair = commands.add_parser("pair", help="pair with the iPhone once so it also works over Wi-Fi")
    pair.add_argument("--udid", help="which iPhone to pair when more than one is plugged in")
    args = parser.parse_args(argv)

    if args.command == "pair":
        from macthumb.link import pair as pair_phone

        try:
            print(asyncio.run(pair_phone(args.udid)))
        except KeyboardInterrupt:
            print("Pairing stopped.", file=sys.stderr)
            return 130
        return 0

    from agent_iphone.backend import CoreDeviceBackend

    from macthumb.link import PhoneLink, prepare_bluetooth, set_assistive_touch
    from macthumb.mirror import Mirror, build_app
    from macthumb.server import build_server, make_service

    # MCP hosts stop servers with SIGTERM; exiting through SystemExit still restores AssistiveTouch.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    bluetooth, assistive_touch_was_on = None, True
    if args.input == "bt":
        try:
            bluetooth, assistive_touch_was_on = asyncio.run(prepare_bluetooth(args.udid))
        except Exception as exc:
            parser.error(f"--input bt needs the iPhone plugged in by USB when macthumb starts ({exc})")

    try:
        backend = CoreDeviceBackend(udid=args.udid)
        service = make_service(backend, extra_blocked=args.block)
        build_server(service, Mirror(app=build_app, bluetooth=bluetooth), PhoneLink(backend, args.udid)).run()
    finally:
        if not assistive_touch_was_on:
            try:
                asyncio.run(set_assistive_touch(args.udid, False))
            except Exception as exc:
                print(f"macthumb could not turn AssistiveTouch back off: {exc}", file=sys.stderr)
    return 0
