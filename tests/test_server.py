import pytest
from agent_iphone.backend import MockPhoneBackend
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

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
