from __future__ import annotations

import argparse
import asyncio
import json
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
    mcp.add_argument(
        "--screen",
        choices=["usb", "airplay"],
        default="usb",
        help="where the phone screen comes from: usb, or airplay when the iPhone mirrors to this Mac (needs --input bt)",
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
    from macthumb.mirror import CACHE_DIR, Mirror, build_app
    from macthumb.server import build_server, make_service

    airplay = args.screen == "airplay"
    if airplay and args.input != "bt":
        parser.error("--screen airplay needs --input bt: without a cable, taps and typing go over Bluetooth")
    # MCP hosts stop servers with SIGTERM; exiting through SystemExit still restores AssistiveTouch.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    bluetooth, phone_name, assistive_touch_was_on = None, None, True
    if args.input == "bt":
        remembered = CACHE_DIR / "iphone-bluetooth.json"
        try:
            bluetooth, phone_name, assistive_touch_was_on = asyncio.run(prepare_bluetooth(args.udid))
        except Exception as exc:
            if not airplay or not remembered.exists():
                parser.error(f"--input bt needs the iPhone plugged in by USB {'once' if airplay else 'when macthumb starts'} ({exc})")
            try:
                known = json.loads(remembered.read_text())
                bluetooth, phone_name = str(known["address"]), str(known["name"])
            except (ValueError, KeyError, TypeError) as bad:
                parser.error(f"{remembered} is damaged ({bad!r}); plug the iPhone in by USB once")
        else:
            try:
                remembered.parent.mkdir(parents=True, exist_ok=True)
                remembered.write_text(json.dumps({"address": bluetooth, "name": phone_name}))
            except OSError as exc:
                print(f"macthumb could not remember the phone for --screen airplay: {exc}", file=sys.stderr)
    if airplay and not (phone_name or "").strip():
        parser.error("--screen airplay needs the phone's name to find its AirPlay window; plug it in by USB once")

    try:
        backend = CoreDeviceBackend(udid=args.udid)
        service = make_service(backend, extra_blocked=args.block)
        mirror = Mirror(app=build_app, bluetooth=bluetooth, airplay=airplay, phone_name=phone_name)
        build_server(service, mirror, None if airplay else PhoneLink(backend, args.udid)).run()
    finally:
        if not assistive_touch_was_on:
            try:
                asyncio.run(set_assistive_touch(args.udid, False))
            except Exception as exc:
                print(f"macthumb could not turn AssistiveTouch back off: {exc}", file=sys.stderr)
    return 0
