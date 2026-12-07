"""How macthumb reaches the phone: over USB when it is plugged in, otherwise over Wi-Fi
when this Mac has paired with it (see `macthumb pair`).

The phone's Wi-Fi address is not stored. It is looked up over Bonjour each time, matched to
the pairing record by the tag the phone advertises, so a new address is picked up by itself.
"""

from __future__ import annotations

import logging
import platform
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal, Protocol

from agent_iphone.backend import DEFAULT_WIFI_PORT, CoreDeviceBackend, pair_wifi
from pymobiledevice3 import usbmux
from pymobiledevice3.bonjour import Address, ServiceInstance, iter_browse_remotepairing
from pymobiledevice3.exceptions import ConnectionFailedToUsbmuxdError
from pymobiledevice3.lockdown import UsbmuxLockdownClient, create_using_usbmux
from pymobiledevice3.pair_records import iter_remote_pair_records_by_identifier
from pymobiledevice3.remote.siphash import validate_auth_tag
from pymobiledevice3.remote.tunnel_service import PEER_ALT_IRK_KEY, PairableHostInfo, serve_pairable_host

WIFI_BROWSE_SECONDS = 2.0
# AssistiveTouch shows the pointer that Bluetooth taps move; this is the switch a Mac may set over USB.
ASSISTIVE_TOUCH = {"domain": "com.apple.Accessibility", "key": "AssistiveTouchEnabledByiTunes"}

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Route:
    transport: Literal["usb", "wifi"]
    udid: str
    host: str | None = None
    port: int | None = None


class Link(Protocol):
    async def find(self) -> Route | None: ...

    def use(self, route: Route) -> None: ...


class PhoneLink:
    def __init__(self, backend: CoreDeviceBackend, udid: str | None = None) -> None:
        self._backend = backend
        self._udid = udid
        self._last: Route | None = None
        self._missed_once = False

    async def find(self) -> Route | None:
        route = await self._find_usb() or await self._find_wifi()
        # mDNS answers get lost now and then, so one quiet browse does not drop a Wi-Fi phone.
        if route is None and self._last is not None and self._last.transport == "wifi" and not self._missed_once:
            self._missed_once = True
            return self._last
        self._missed_once = False
        self._last = route
        # The first phone found is the one this session controls, even if another shows up later.
        if route is not None:
            self._udid = route.udid
        return route

    def use(self, route: Route) -> None:
        backend = self._backend
        backend.udid = route.udid
        backend.tunnel_mode = "wifi" if route.transport == "wifi" else "auto"
        backend.wifi_host = route.host
        backend.wifi_port = route.port or DEFAULT_WIFI_PORT

    async def _find_usb(self) -> Route | None:
        try:
            devices = await usbmux.list_devices()
        except ConnectionFailedToUsbmuxdError:
            return None
        for device in devices:
            if device.is_usb and (self._udid is None or device.matches_udid(self._udid)):
                return Route("usb", device.serial)
        return None

    async def _find_wifi(self) -> Route | None:
        alt_irks = {
            udid: record[PEER_ALT_IRK_KEY]
            for udid, _, record in iter_remote_pair_records_by_identifier()
            if PEER_ALT_IRK_KEY in record and (self._udid is None or _same_phone(self._udid, udid))
        }
        if not alt_irks:
            return None
        answers = iter_browse_remotepairing(timeout=WIFI_BROWSE_SECONDS)
        try:
            async for answer in answers:
                udid = _paired_udid(answer, alt_irks)
                if udid is None or not answer.addresses:
                    continue
                hosts = sorted(answer.addresses, key=_address_rank)
                last = self._last
                if last is not None and last.transport == "wifi" and last.udid == udid and any(
                    a.full_ip == last.host for a in hosts
                ):
                    return last
                return Route("wifi", udid, hosts[0].full_ip, answer.port)
        except OSError:
            log.debug("Bonjour browse failed; treating the phone as not on Wi-Fi", exc_info=True)
        finally:
            await answers.aclose()
        return None


def _same_phone(a: str, b: str) -> bool:
    # usbmuxd may list a UDID without the dash that pairing records keep.
    return a.replace("-", "") == b.replace("-", "")


def _address_rank(address: Address) -> tuple[int, str]:
    link_local = address.ip.lower().startswith("fe80:") or address.ip.startswith("169.254.")
    return (2 if link_local else 1 if ":" in address.ip else 0, address.ip)


def _paired_udid(answer: ServiceInstance, alt_irks: dict[str, bytes]) -> str | None:
    identifier = answer.properties.get("identifier")
    tag = answer.properties.get("authTag")
    if not identifier or not tag:
        return None
    return next((udid for udid, irk in alt_irks.items() if validate_auth_tag(irk, identifier, tag)), None)


async def pair(udid: str | None) -> str:
    """Pairs this Mac with the phone for Wi-Fi: over USB if it is plugged in, else from the phone (iOS 27+)."""
    usb = await PhoneLink(CoreDeviceBackend(udid=udid), udid)._find_usb()
    if usb is not None:
        result = await pair_wifi(udid=usb.udid)
        return f"Paired over USB with {result['udid']}. Unplug it: macthumb now finds it on Wi-Fi."
    if udid is not None:
        raise SystemExit(f"iPhone {udid} is not on USB. Plug it in, or leave out --udid to pair from the phone.")

    def show_code(code: str) -> None:
        print(f"\n  Enter this code on the iPhone: {code}\n", flush=True)

    print(
        "No iPhone on USB, so pair from the phone (iOS 27 or later):\n"
        "  1. Put the iPhone on the same Wi-Fi as this Mac.\n"
        "  2. On the iPhone open Settings > Developer > Paired Macs.\n"
        f'  3. Under "Other Devices" tap "{platform.node()}" and enter the code shown here.\n'
        "Waiting (Ctrl-C to stop)...",
        file=sys.stderr,
        flush=True,
    )
    result = await serve_pairable_host(PairableHostInfo(name=platform.node()), pin_callback=show_code)
    return f"Paired over Wi-Fi with {result.peer_device.name}."


@asynccontextmanager
async def _usb_lockdown(udid: str | None) -> AsyncIterator[UsbmuxLockdownClient]:
    lockdown = await create_using_usbmux(serial=udid, autopair=False)
    try:
        yield lockdown
    finally:
        await lockdown.close()


async def prepare_bluetooth(udid: str | None) -> tuple[str, str, bool]:
    """Over USB: returns the phone's Bluetooth address, its name and whether AssistiveTouch was on, turning it on."""
    async with _usb_lockdown(udid) as lockdown:
        address = str(await lockdown.get_value(key="BluetoothAddress"))
        name = str(await lockdown.get_value(key="DeviceName"))
        was_on = bool(await lockdown.get_value(**ASSISTIVE_TOUCH))
        if not was_on:
            await lockdown.set_value(True, **ASSISTIVE_TOUCH)
    return address, name, was_on


async def set_assistive_touch(udid: str | None, on: bool) -> None:
    async with _usb_lockdown(udid) as lockdown:
        await lockdown.set_value(on, **ASSISTIVE_TOUCH)
