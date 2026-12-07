import pytest
from agent_iphone.backend import MockPhoneBackend
from mcp.server.mcpserver.exceptions import ToolError

from macthumb.server import build_server, make_service


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_control_tools_only_with_allow_control():
    read_only = build_server(make_service(MockPhoneBackend()), allow_control=False)
    control = build_server(make_service(MockPhoneBackend()), allow_control=True)

    assert {t.name for t in await read_only.list_tools()} == {"screenshot", "ui_tree", "open_app", "home"}
    assert {t.name for t in await control.list_tools()} == {"screenshot", "ui_tree", "open_app", "home", "tap", "type_text"}


@pytest.mark.anyio
async def test_open_app_refuses_blocked_app():
    backend = MockPhoneBackend()
    server = build_server(make_service(backend), allow_control=True)

    with pytest.raises(ToolError, match="BLOCKED_SENSITIVE_APP"):
        await server.call_tool("open_app", {"bundle_id": "com.google.Authenticator"})
    assert backend.actions == []


@pytest.mark.anyio
async def test_tap_refused_on_account_screen():
    backend = MockPhoneBackend()
    backend.mock_ax_elements = [{"label": "로그인 및 보안", "role": "button", "caption": "로그인 및 보안, button"}]
    server = build_server(make_service(backend), allow_control=True)

    with pytest.raises(ToolError, match="BLOCKED_SENSITIVE_SCREEN"):
        await server.call_tool("tap", {"x": 100, "y": 200})
    assert backend.actions == []
