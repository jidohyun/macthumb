import asyncio
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image as PILImage
from PIL import ImageDraw
from agent_iphone.backend import CoreDeviceBackend, MockPhoneBackend
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from pymobiledevice3.bonjour import Address, ServiceInstance

from macthumb import hid
from macthumb import link as link_module
from macthumb import server as server_module
from macthumb.link import PhoneLink, Route
from macthumb.mirror import Mirror
from macthumb.safety import navigation_screen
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


def test_tap_point_maps_to_absolute_pointer():
    corner, middle, far = (hid.tap(x, y, (390, 844))[1][0] for x, y in [(0, 0), (195, 422), (390, 844)])

    assert corner == bytes([0xA1, 0x02, 1, 0x00, 0x00, 0x00, 0x00, 0])
    assert middle == bytes([0xA1, 0x02, 1, 0x00, 0x40, 0x00, 0x40, 0])
    assert far == bytes([0xA1, 0x02, 1, 0xFF, 0x7F, 0xFF, 0x7F, 0])


def test_typing_switches_keyboard_between_korean_and_english():
    steps, korean = hid.type_text("안녕 hi", korean=False)

    pressed = [(report[4], report[2]) for report, _ in steps if report[1] == 0x01 and report[4]]
    ctrl_space, space = (0x2C, 0x01), (0x2C, 0)
    dkssud = [(0x07, 0), (0x0E, 0), (0x16, 0), (0x16, 0), (0x18, 0), (0x07, 0)]
    assert pressed == [ctrl_space, *dkssud, space, ctrl_space, (0x0B, 0), (0x0C, 0)]
    assert korean is False


class AckingWindow:
    def __init__(self, mirror, texts=({"text": "메모", "x": 20, "y": 20},), acks=True):
        self.mirror = mirror
        self.texts = list(texts)
        self.acks = acks
        self.hid_error = None
        self.after_hid = None
        self.sent = []
        self.got_hid = asyncio.Event()

    def is_closing(self):
        return False

    def write(self, data):
        message = json.loads(data)
        self.sent.append(message["type"])
        reply = None
        if message["type"] == "hid":
            self.got_hid.set()
            if self.after_hid is not None:
                self.texts, self.after_hid = self.after_hid, None
            if self.acks:
                reply = {"type": "hid-done", "id": message["id"], "error": self.hid_error}
        elif message["type"] == "read":
            reply = {"type": "texts", "id": message["id"], "items": self.texts}
        if reply is not None:
            asyncio.get_running_loop().call_soon(self.mirror.handle, reply)


@pytest.mark.anyio
async def test_bluetooth_taps_only_while_the_link_is_ready():
    backend = MockPhoneBackend()
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror)
    service = make_service(backend)
    service.policy.min_action_interval_ms = 0  # open_app runs again right after a refused tap
    server = build_server(service, mirror)
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})

    with pytest.raises(ToolError, match="BLUETOOTH_NOT_CONNECTED"):
        await server.call_tool("tap", {"x": 100, "y": 700})
    mirror.handle({"type": "bluetooth", "state": "ready"})
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})
    await server.call_tool("tap", {"x": 100, "y": 700})
    mirror.handle({"type": "bluetooth", "state": "waiting"})
    with pytest.raises(ToolError, match="BLOCKED_NAVIGATION"):
        await server.call_tool("tap", {"x": 100, "y": 700})
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})
    with pytest.raises(ToolError, match="BLUETOOTH_NOT_CONNECTED"):
        await server.call_tool("tap", {"x": 100, "y": 700})

    assert [a["action"] for a in backend.actions] == ["launch_app"] * 3
    assert [kind for kind in window.sent if kind in ("connect", "hid")] == ["connect", "hid", "connect"]


@pytest.mark.anyio
async def test_caps_lock_in_the_window_switches_language_only_once_sent():
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    mirror.korean = False
    window = mirror._writer = AckingWindow(mirror)

    mirror.handle({"type": "key", "code": 57})
    await asyncio.gather(*list(mirror._tasks))
    assert mirror.korean is False

    mirror.handle({"type": "bluetooth", "state": "ready"})
    mirror.handle({"type": "key", "code": 57})
    await asyncio.gather(*list(mirror._tasks))

    assert mirror.korean is True
    assert [kind for kind in window.sent if kind in ("connect", "hid")] == ["connect", "hid"]


@pytest.mark.anyio
async def test_cancelled_bluetooth_input_lets_go_of_keys():
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror, acks=False)
    mirror.handle({"type": "bluetooth", "state": "ready"})

    press = asyncio.ensure_future(mirror.press(hid.tap(10, 10, (390, 844))))
    await asyncio.wait_for(window.got_hid.wait(), 5)
    press.cancel()
    with pytest.raises(asyncio.CancelledError):
        await press

    assert window.sent[-1] == "cancel"


@pytest.fixture(autouse=True)
def no_settle_after_taps(monkeypatch):
    monkeypatch.setattr(server_module, "AFTER_TAP_SETTLE", 0)


class BankInstalledBackend(MockPhoneBackend):
    async def list_apps(self, **_):
        return [{"bundle_id": "com.apple.mobilenotes", "name": "메모"}, {"bundle_id": "com.wooribank.won", "name": "우리WON"}]


@pytest.mark.anyio
async def test_bluetooth_tap_refused_anywhere_while_a_blocked_app_is_named_on_screen():
    banner = [{"text": "메모", "x": 60, "y": 400}, {"text": "우리WON · 입금 알림", "x": 195, "y": 60}]
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror, banner)
    mirror.handle({"type": "bluetooth", "state": "ready"})
    server = build_server(make_service(BankInstalledBackend()), mirror)
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})

    with pytest.raises(ToolError, match="BLOCKED_SENSITIVE_APP"):
        await server.call_tool("tap", {"x": 60, "y": 400})
    window.texts = banner[:1]
    await server.call_tool("tap", {"x": 60, "y": 400})

    assert window.sent.count("hid") == 1


@pytest.mark.anyio
async def test_agent_tap_that_opens_the_assistive_touch_menu_goes_home_and_locks():
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror)
    window.after_hid = [{"text": label, "x": 195, "y": 300 + 60 * i} for i, label in enumerate(["알림 센터", "기기", "제어 센터", "홈"])]
    mirror.handle({"type": "bluetooth", "state": "ready"})
    server = build_server(make_service(BankInstalledBackend()), mirror)
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})

    with pytest.raises(ToolError, match="BLOCKED_NAVIGATION"):
        await server.call_tool("tap", {"x": 60, "y": 400})

    assert window.sent.count("hid") == 2
    assert mirror.navigation_locked


@pytest.mark.anyio
async def test_cancelled_agent_tap_locks_agent_input():
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror, acks=False)
    mirror.handle({"type": "bluetooth", "state": "ready"})
    server = build_server(make_service(MockPhoneBackend()), mirror)
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})

    tap = asyncio.ensure_future(server.call_tool("tap", {"x": 60, "y": 400}))
    await asyncio.wait_for(window.got_hid.wait(), 5)
    tap.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tap

    assert mirror.navigation_locked


@pytest.mark.anyio
async def test_return_that_leads_out_of_the_app_goes_home_and_locks():
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror)
    window.after_hid = [{"text": "‘우리WON’에서 열겠습니까?", "x": 195, "y": 400}]
    mirror.handle({"type": "bluetooth", "state": "ready"})
    server = build_server(make_service(BankInstalledBackend()), mirror)
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})

    with pytest.raises(ToolError, match="BLOCKED_NAVIGATION"):
        await server.call_tool("type_text", {"text": "notes\n", "keyboard": "en"})

    assert window.sent.count("hid") == 2
    assert mirror.navigation_locked


@pytest.mark.anyio
async def test_person_tap_in_the_window_locks_agent_input():
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror)
    mirror.handle({"type": "bluetooth", "state": "ready"})
    server = build_server(make_service(MockPhoneBackend()), mirror)
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})
    mirror.screen = (390, 844)

    mirror.handle({"type": "tap", "x": 100, "y": 200})
    await asyncio.gather(*list(mirror._tasks))

    with pytest.raises(ToolError, match="BLOCKED_NAVIGATION"):
        await server.call_tool("tap", {"x": 60, "y": 400})
    assert window.sent.count("hid") == 1


@pytest.mark.anyio
async def test_typing_a_link_is_refused():
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror)
    mirror.handle({"type": "bluetooth", "state": "ready"})
    server = build_server(make_service(MockPhoneBackend()), mirror)
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})

    with pytest.raises(ToolError, match="BLOCKED_NAVIGATION"):
        await server.call_tool("type_text", {"text": "a://b", "keyboard": "en"})

    assert "hid" not in window.sent


@pytest.mark.anyio
async def test_moving_the_phone_to_wifi_ends_a_running_call_as_reconnecting(monkeypatch):
    monkeypatch.setattr(server_module, "PHONE_POLL", 0)
    backend, link = StuckBackend(), FakeLink()
    async with Client(build_server(make_service(backend), Mirror(), link)) as client:
        running = asyncio.ensure_future(client.call_tool("screenshot", {}))
        await asyncio.wait_for(backend.capturing.wait(), 5)
        link.route = Route("wifi", "phone", "10.0.0.7", 49152)
        result = await asyncio.wait_for(running, 5)

    assert "PHONE_RECONNECTING" in result.content[0].text


@pytest.mark.anyio
async def test_typing_needs_the_keyboard_language_until_it_is_known():
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror)
    mirror.handle({"type": "bluetooth", "state": "ready"})
    server = build_server(make_service(MockPhoneBackend()), mirror)
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})

    with pytest.raises(ToolError, match="KEYBOARD_LANGUAGE_UNKNOWN"):
        await server.call_tool("type_text", {"text": "hi"})
    await server.call_tool("type_text", {"text": "hi", "keyboard": "en"})
    assert mirror.korean is False
    window.hid_error = "write failed"
    with pytest.raises(ToolError, match="BLUETOOTH_ERROR"):
        await server.call_tool("type_text", {"text": "안녕"})

    assert mirror.korean is None


@pytest.mark.anyio
async def test_agent_input_locked_after_home_until_open_app():
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror)
    mirror.handle({"type": "bluetooth", "state": "ready"})
    server = build_server(make_service(MockPhoneBackend()), mirror)

    with pytest.raises(ToolError, match="BLOCKED_NAVIGATION"):
        await server.call_tool("tap", {"x": 60, "y": 400})
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})
    await server.call_tool("tap", {"x": 60, "y": 400})
    await server.call_tool("home", {})
    with pytest.raises(ToolError, match="BLOCKED_NAVIGATION"):
        await server.call_tool("type_text", {"text": "hi", "keyboard": "en"})

    assert window.sent.count("hid") == 2


class NoAppsBackend(MockPhoneBackend):
    async def list_apps(self, **_):
        return []


@pytest.mark.anyio
async def test_bluetooth_tap_refused_when_the_phone_lists_no_apps():
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror)
    mirror.handle({"type": "bluetooth", "state": "ready"})
    server = build_server(make_service(NoAppsBackend()), mirror)
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})

    with pytest.raises(ToolError, match="SCREEN_UNREADABLE"):
        await server.call_tool("tap", {"x": 60, "y": 400})

    assert "hid" not in window.sent


@pytest.mark.anyio
async def test_agent_return_refused_on_a_search_screen():
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror, [{"text": "Siri 제안", "x": 100, "y": 200}])
    mirror.handle({"type": "bluetooth", "state": "ready"})
    server = build_server(make_service(MockPhoneBackend()), mirror)
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})

    with pytest.raises(ToolError, match="search screen"):
        await server.call_tool("type_text", {"text": "notes\n", "keyboard": "en"})

    assert "hid" not in window.sent


def jpeg_with_block(at=None):
    image = PILImage.new("L", (390, 844), 30)
    if at is not None:
        ImageDraw.Draw(image).rectangle([at[0] - 20, at[1] - 20, at[0] + 20, at[1] + 20], fill=230)
    out = io.BytesIO()
    image.save(out, format="JPEG")
    return out.getvalue()


@pytest.mark.anyio
async def test_bluetooth_tap_refused_when_its_spot_changed_since_the_screenshot(monkeypatch):
    frames = [jpeg_with_block()]

    async def capture(service, scale=1):
        return frames[-1], (390, 844)

    monkeypatch.setattr(server_module, "capture_jpeg", capture)
    mirror = Mirror(bluetooth="cc:be:61:01:05:d7")
    window = mirror._writer = AckingWindow(mirror)
    mirror.handle({"type": "bluetooth", "state": "ready"})
    server = build_server(make_service(MockPhoneBackend()), mirror)
    await server.call_tool("open_app", {"bundle_id": "com.apple.mobilenotes"})
    await server.call_tool("screenshot", {})
    frames.append(jpeg_with_block(at=(300, 200)))

    with pytest.raises(ToolError, match="SCREEN_CHANGED"):
        await server.call_tool("tap", {"x": 300, "y": 200})
    await server.call_tool("tap", {"x": 60, "y": 700})

    assert window.sent.count("hid") == 1


def test_bluetooth_settings_and_pairing_prompts_are_screens_the_agent_leaves_alone():
    def screen(*captions):
        return navigation_screen([{"text": c} for c in captions], set())

    assert screen("Bluetooth 페어링 요청", "취소") == "Bluetooth settings"
    assert screen("Pair", "Cancel") == "Bluetooth settings"
    assert screen("dnp-jidohyun의 MacBook Pro", "이 기기 지우기") == "Bluetooth settings"
    assert screen("Forget This Device", "Disconnect") == "Bluetooth settings"
    assert screen("Wi-Fi", "Bluetooth", "셀룰러", "개인용 핫스팟") is None
