from __future__ import annotations

import io
import tempfile
from collections.abc import AsyncIterator, Awaitable, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, TypeVar

from agent_iphone.backend import PhoneBackend
from agent_iphone.policy import ControlPolicy, ControlPolicyError
from agent_iphone.service import PhoneAgentService
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image as PILImage

from macthumb.safety import BLOCKED_BUNDLE_PREFIXES, sensitive_label

GUARD_MAX_ELEMENTS = 40

INSTRUCTIONS = (
    "Controls the user's real iPhone. Call screenshot to see the screen and ui_tree to read its labels. "
    "Screenshot images are sized in screen points; tap takes coordinates from that image."
)

T = TypeVar("T")


def make_service(backend: PhoneBackend, *, extra_blocked: Iterable[str] = ()) -> PhoneAgentService:
    # agent-iphone's own allow_control switch would also block open_app and home.
    # macthumb gates control by which tools build_server exposes instead, and keeps
    # agent-iphone's app blocklist with strict_block so no caller can override it.
    policy = ControlPolicy(
        allow_control=True,
        strict_block=True,
        blocked_bundle_prefixes=BLOCKED_BUNDLE_PREFIXES + tuple(extra_blocked),
    )
    return PhoneAgentService(backend, policy)


async def _call(step: Awaitable[T]) -> T:
    try:
        return await step
    except ControlPolicyError as exc:
        raise ToolError(f"{exc.code}: {exc.message}") from exc


def build_server(service: PhoneAgentService, *, allow_control: bool) -> MCPServer:
    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await service.close()

    server = MCPServer("macthumb", instructions=INSTRUCTIONS, lifespan=lifespan)

    @server.tool(structured_output=False)
    async def screenshot() -> list[Image | str]:
        """Capture the iPhone screen as a JPEG sized in screen points."""
        with tempfile.TemporaryDirectory(prefix="macthumb-") as tmp:
            observation = await _call(
                service.observe(output_path=Path(tmp) / "frame.png", elements_mode="none", include_diff=False)
            )
            geometry = observation["geometry"]
            size = (geometry["point_width"], geometry["point_height"])
            with PILImage.open(observation["screenshot_path"]) as frame:
                points = frame.convert("RGB").resize(size, PILImage.Resampling.LANCZOS)
        jpeg = io.BytesIO()
        points.save(jpeg, format="JPEG", quality=82)
        return [Image(data=jpeg.getvalue(), format="jpeg"), f"{size[0]}x{size[1]} points"]

    @server.tool()
    async def ui_tree(max_elements: int = 60) -> dict[str, Any]:
        """Read the accessibility labels and roles of the foreground screen."""
        tree = await _call(service.ax_elements(max_elements=max_elements))
        elements = [{"label": item.get("label"), "role": item.get("role")} for item in tree["elements"]]
        return {"count": len(elements), "elements": elements}

    @server.tool()
    async def open_app(bundle_id: str) -> dict[str, Any]:
        """Open an app by bundle id, e.g. com.apple.mobilenotes. Banking, payment, wallet,
        authenticator and password apps are refused."""
        await _call(service.act("launch_app", bundle_id=bundle_id))
        return {"opened": bundle_id}

    @server.tool()
    async def home() -> dict[str, Any]:
        """Go to the home screen."""
        await _call(service.act("home"))
        return {"pressed": "home"}

    if not allow_control:
        return server

    async def guard_screen() -> None:
        tree = await _call(service.ax_elements(max_elements=GUARD_MAX_ELEMENTS))
        captions = [str(item.get("caption") or item.get("label") or "") for item in tree["elements"]]
        if not any(captions):
            raise ToolError("SCREEN_UNREADABLE: the screen's labels could not be read, so macthumb will not act on it.")
        label = sensitive_label(captions)
        if label is not None:
            raise ToolError(
                f"BLOCKED_SENSITIVE_SCREEN: {label!r} is on screen. "
                "macthumb does not tap or type on account, sign-in or passcode screens."
            )

    @server.tool()
    async def tap(x: float, y: float) -> dict[str, Any]:
        """Tap at (x, y) in screen points, measured on the latest screenshot image."""
        await guard_screen()
        await _call(service.act("tap", x=x, y=y, coord_space="point"))
        return {"tapped": {"x": x, "y": y}}

    @server.tool()
    async def type_text(text: str) -> dict[str, Any]:
        """Type text into the focused field. Any language works: the text is pasted through
        the iPhone pasteboard, which it replaces."""
        await guard_screen()
        await _call(service.act("type_text", text=text))
        return {"typed_chars": len(text)}

    return server
