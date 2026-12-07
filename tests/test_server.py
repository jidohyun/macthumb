import asyncio
from types import SimpleNamespace

import pytest
from agent_iphone.backend import CoreDeviceBackend, MockPhoneBackend
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from pymobiledevice3.bonjour import Address, ServiceInstance

from macthumb import link as link_module
from macthumb import server as server_module
from macthumb.link import PhoneLink, Route
from macthumb.mirror import Mirror
from macthumb.server import build_server, make_service


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_control_tools_always_listed():
    server = build_server(make_service(MockPhoneBackend()))

    assert {t.name for t in await server.list_tools()} == {"screenshot", "ui_tree", "open_app", "home", "tap", "type_text"}


@pytest.mark.anyio
async def test_open_app_refuses_blocked_app():
    backend = MockPhoneBackend()
    server = build_server(make_service(backend))

    with pytest.raises(ToolError, match="BLOCKED_SENSITIVE_APP"):
        await server.call_tool("open_app", {"bundle_id": "com.google.Authenticator"})
    assert backend.actions == []


@pytest.mark.anyio
async def test_tap_refused_on_account_screen():
    backend = MockPhoneBackend()
    backend.mock_ax_elements = [{"label": "로그인 및 보안", "role": "button", "caption": "로그인 및 보안, button"}]
    server = build_server(make_service(backend))

    with pytest.raises(ToolError, match="BLOCKED_SENSITIVE_SCREEN"):
        await server.call_tool("tap", {"x": 100, "y": 200})
    assert backend.actions == []


@pytest.mark.anyio
async def test_tap_refused_while_paused_in_window():
    backend = MockPhoneBackend()
    mirror = Mirror()
    server = build_server(make_service(backend), mirror)

    mirror.handle({"type": "pause"})
    with pytest.raises(ToolError, match="PAUSED_BY_HUMAN"):
        await server.call_tool("tap", {"x": 100, "y": 200})
    assert backend.actions == []

    mirror.handle({"type": "resume"})
    await server.call_tool("tap", {"x": 100, "y": 200})
    assert [a["action"] for a in backend.actions] == ["tap"]


@pytest.mark.anyio
async def test_server_works_when_window_cannot_start():
    async def no_window():
        raise RuntimeError("swift was not found")

    backend = MockPhoneBackend()
    async with Client(build_server(make_service(backend), Mirror(app=no_window))) as client:
        result = await client.call_tool("tap", {"x": 100, "y": 200})

    assert not result.is_error
    assert [a["action"] for a in backend.actions] == ["tap"]


class StuckBackend(MockPhoneBackend):
    def __init__(self):
        super().__init__()
        self.captures = 0
        self.capturing = asyncio.Event()

    async def capture_screen(self, **_):
        self.captures += 1
        self.capturing.set()
        await asyncio.Event().wait()


class SecondCallMirror(Mirror):
    def __init__(self):
        super().__init__()
        self.calls = 0
        self.second_waiting = asyncio.Event()

    def step(self, *args, **kwargs):
        self.calls += 1
        if self.calls == 2:
            self.second_waiting.set()
        return super().step(*args, **kwargs)


class FakeLink:
    def __init__(self):
        self.route = Route("usb", "phone")

    async def find(self):
        return self.route

    def use(self, route):
        pass


@pytest.mark.anyio
async def test_unplugging_the_phone_ends_running_and_queued_calls_at_once(monkeypatch):
    monkeypatch.setattr(server_module, "PHONE_POLL", 0)
    backend, mirror, link = StuckBackend(), SecondCallMirror(), FakeLink()
    async with Client(build_server(make_service(backend), mirror, link)) as client:
        running = asyncio.ensure_future(client.call_tool("screenshot", {}))
        await asyncio.wait_for(backend.capturing.wait(), 5)
        queued = asyncio.ensure_future(client.call_tool("screenshot", {}))
        await asyncio.wait_for(mirror.second_waiting.wait(), 5)
        link.route = None
        results = await asyncio.wait_for(asyncio.gather(running, queued), 5)

    assert all("DEVICE_DISCONNECTED" in r.content[0].text for r in results)
    assert backend.captures == 1


@pytest.mark.anyio
async def test_phone_link_keeps_its_phone_prefers_usb_and_rides_out_one_missed_wifi_browse(monkeypatch):
    def device(serial):
        return SimpleNamespace(serial=serial, is_usb=True, matches_udid=lambda udid: udid.replace("-", "") == serial.replace("-", ""))

    usb = [device("00008110000A")]
    advertised = [ServiceInstance("p", None, 49152, [Address("fe80::1", "en0"), Address("10.0.0.7", "en0")],
                                  {"identifier": "x", "authTag": "y"})]
    shown = {"usb": usb, "wifi": advertised}

    async def list_devices():
        return shown["usb"]

    async def browse(timeout):
        for answer in shown["wifi"]:
            yield answer

    monkeypatch.setattr(link_module.usbmux, "list_devices", list_devices)
    monkeypatch.setattr(link_module, "iter_browse_remotepairing", browse)
    monkeypatch.setattr(link_module, "iter_remote_pair_records_by_identifier",
                        lambda: [("00008110-000A", None, {link_module.PEER_ALT_IRK_KEY: b"k" * 16})])
    monkeypatch.setattr(link_module, "validate_auth_tag", lambda irk, identifier, tag: True)
    link = PhoneLink(CoreDeviceBackend())

    seen = [await link.find()]
    shown["usb"] = [device("other"), device("00008110000A")]
    seen.append(await link.find())
    shown["usb"] = []
    seen.append(await link.find())
    advertised[0].addresses.reverse()
    seen.append(await link.find())
    shown["wifi"] = []
    seen += [await link.find(), await link.find()]

    usb_route, wifi_route = Route("usb", "00008110000A"), Route("wifi", "00008110-000A", "10.0.0.7", 49152)
    assert seen == [usb_route, usb_route, wifi_route, wifi_route, wifi_route, None]
