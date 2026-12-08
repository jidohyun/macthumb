from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import tempfile
from collections.abc import AsyncIterator, Awaitable, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, TypeVar

from agent_iphone.backend import PhoneBackend
from agent_iphone.policy import ControlPolicy, ControlPolicyError
from agent_iphone.service import PhoneAgentService
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image as PILImage

from macthumb import hid
from macthumb.link import Link, Route
from macthumb.mirror import Mirror
from macthumb.safety import (
    BLOCKED_BUNDLE_PREFIXES,
    blocked_app_text,
    navigation_screen,
    same_screen,
    screen_fingerprint,
    sensitive_label,
)

log = logging.getLogger(__name__)

GUARD_MAX_ELEMENTS = 40
MIRROR_FRAME_SCALE = 2
PHONE_POLL = 1.0
CLOSE_LIMIT = 5.0
AFTER_TAP_SETTLE = 0.8

INSTRUCTIONS = (
    "Controls the user's real iPhone. Call screenshot to see the screen and ui_tree to read its labels. "
    "Screenshot images are sized in screen points; tap takes coordinates from that image. "
    "With Bluetooth input, take a screenshot (or ui_tree) right before every tap or typing: macthumb "
    "refuses to act on a screen that differs from the one you last looked at."
)

T = TypeVar("T")


def make_service(backend: PhoneBackend, *, extra_blocked: Iterable[str] = ()) -> PhoneAgentService:
    # macthumb always exposes control, so agent-iphone's allow_control switch stays on.
    # The guard rails are agent-iphone's app blocklist with strict_block, so no caller
    # can override it, plus build_server's sensitive-screen check before tap and type_text.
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
    except Exception as exc:
        raise ToolError(f"PHONE_ERROR: {exc}") from exc


async def capture_jpeg(service: PhoneAgentService, scale: int = 1) -> tuple[bytes, tuple[int, int]]:
    """Capture the screen as a JPEG `scale` pixels per point; returns it with the size in points."""
    with tempfile.TemporaryDirectory(prefix="macthumb-") as tmp:
        observation = await _call(
            service.observe(output_path=Path(tmp) / "frame.png", elements_mode="none", include_diff=False)
        )
        geometry = observation["geometry"]
        points = (geometry["point_width"], geometry["point_height"])
        with PILImage.open(observation["screenshot_path"]) as frame:
            image = frame.convert("RGB").resize((points[0] * scale, points[1] * scale), PILImage.Resampling.LANCZOS)
    jpeg = io.BytesIO()
    image.save(jpeg, format="JPEG", quality=82)
    return jpeg.getvalue(), points


def build_server(service: PhoneAgentService, mirror: Mirror | None = None, link: Link | None = None) -> MCPServer:
    mirror = mirror or Mirror()

    async def reconnect(route: Route | None) -> None:
        try:
            await asyncio.wait_for(service.close(), CLOSE_LIMIT)
        except Exception:
            log.warning("could not close the old connection to the phone", exc_info=True)
        if link is not None and route is not None:
            link.use(route)

    failing = False

    async def look(link: Link, current: Route | None) -> Route | None:
        nonlocal failing
        try:
            route = await link.find()
        except Exception:
            if not failing:
                log.warning("could not look for the phone; keeping the current connection", exc_info=True)
            failing = True
            return current
        failing = False
        return route

    async def switch(route: Route | None) -> None:
        await mirror.relink(route.transport if route else None, lambda: reconnect(route))

    async def follow_phone(link: Link, current: Route | None) -> None:
        while True:
            await asyncio.sleep(PHONE_POLL)
            route = await look(link, current)
            if route != current:
                try:
                    await switch(route)
                except Exception:
                    log.warning("could not switch the connection to the phone; trying again", exc_info=True)
                    continue
                current = route

    async def call(step: Awaitable[T]) -> T:
        return await mirror.guard(_call(step))

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        following = None
        if link is not None:
            route = await look(link, None)
            await switch(route)
            following = asyncio.ensure_future(follow_phone(link, route))
        await mirror.start(lambda: capture_jpeg(service, MIRROR_FRAME_SCALE))
        try:
            yield
        finally:
            if following is not None:
                following.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await following
            await mirror.close()
            await service.close()

    server = MCPServer("macthumb", instructions=INSTRUCTIONS, lifespan=lifespan)

    @server.tool(structured_output=False)
    async def screenshot() -> list[Image | str]:
        """Capture the iPhone screen as a JPEG sized in screen points."""
        async with mirror.step("screenshot", control=False):
            jpeg, size = await mirror.guard(capture_jpeg(service))
            mirror.seen_screen = screen_fingerprint(jpeg)
        return [Image(data=jpeg, format="jpeg"), f"{size[0]}x{size[1]} points"]

    @server.tool()
    async def ui_tree(max_elements: int = 60) -> dict[str, Any]:
        """Read the accessibility labels and roles of the foreground screen. With `--input bt` it reads
        the screen's text instead, each piece with its center in points."""
        async with mirror.step("ui_tree", control=False):
            if mirror.bluetooth is None:
                tree = await call(service.ax_elements(max_elements=max_elements))
                elements = [{"label": item.get("label"), "role": item.get("role")} for item in tree["elements"]]
            else:
                found = (await read_screen(remember=True))[:max_elements]
                elements = [{"label": t["text"], "role": "text", "x": round(t["x"]), "y": round(t["y"])} for t in found]
        return {"count": len(elements), "elements": elements}

    @server.tool()
    async def open_app(bundle_id: str) -> dict[str, Any]:
        """Open an app by bundle id, e.g. com.apple.mobilenotes. Banking, payment, wallet,
        authenticator and password apps are refused."""
        async with mirror.step("open_app", control=True, bundle_id=bundle_id):
            await call(service.act("launch_app", bundle_id=bundle_id))
            mirror.navigation_locked = False
        return {"opened": bundle_id}

    @server.tool()
    async def home() -> dict[str, Any]:
        """Go to the home screen."""
        async with mirror.step("home", control=True):
            if mirror.bluetooth is None:
                await call(service.act("home"))
            else:
                mirror.navigation_locked = True
                await mirror.press(hid.HOME)
        return {"pressed": "home"}

    async def screen_points() -> tuple[int, int]:
        if mirror.screen is None:
            mirror.screen = (await mirror.guard(capture_jpeg(service)))[1]
        return mirror.screen

    blocked: tuple[list[str], set[str]] | None = None

    async def blocked_apps() -> tuple[list[str], set[str]]:
        """Names of the installed apps the policy blocks, and of every installed app, looked up once."""
        nonlocal blocked
        if blocked is not None:
            return blocked
        try:
            listed = await call(service.list_apps())
        except ToolError as exc:
            raise ToolError(
                f"SCREEN_UNREADABLE: macthumb could not read the installed apps to guard this action ({exc}). Try again."
            ) from exc
        prefixes = tuple(prefix.lower() for prefix in service.policy.blocked_bundle_prefixes)
        apps = listed.get("apps", [])
        if not apps:
            raise ToolError("SCREEN_UNREADABLE: the phone reported no installed apps, so macthumb will not act. Try again.")
        names = [str(app.get("name", "")) for app in apps if str(app.get("bundle_id", "")).lower().startswith(prefixes)]
        installed = {str(app.get("name", "")).strip().lower() for app in apps if app.get("name")}
        blocked = (names, installed)
        return blocked

    async def read_screen(remember: bool = False) -> list[dict[str, Any]]:
        # Bluetooth input reads the screen as text, never through accessibility, which moves focus.
        jpeg, mirror.screen = await mirror.guard(capture_jpeg(service))
        if remember:
            mirror.seen_screen = screen_fingerprint(jpeg)
        return await mirror.read_text(jpeg)

    async def confirm_screen_unchanged(tap: tuple[float, float] | None = None) -> None:
        """Right before a Bluetooth press: a fresh capture must still show the screen the agent decided on.
        The tap lands wherever the pointer is on whatever screen is up, so a screen that changed since
        the agent's last screenshot (a page the app restored, a dialog) refuses the press."""
        if mirror.seen_screen is None:
            raise ToolError("SCREEN_NOT_SEEN: take a screenshot first; macthumb taps only on a screen the agent has seen.")
        jpeg, mirror.screen = await mirror.guard(capture_jpeg(service))
        if not same_screen(mirror.seen_screen, screen_fingerprint(jpeg), tap, mirror.screen):
            raise ToolError("SCREEN_CHANGED: the screen is not the one in your last screenshot. Take a new screenshot first.")

    def navigation_refusal(why: str) -> str:
        return (
            f"BLOCKED_NAVIGATION: {why}. With --input bt the agent moves between apps only with open_app, "
            "which checks the app before opening it: call open_app with the bundle id of the app to use."
        )

    async def left_the_app() -> str | None:
        """After an agent tap over Bluetooth: why the screen no longer looks like the app it opened."""
        await asyncio.sleep(AFTER_TAP_SETTLE)
        try:
            texts = await read_screen()
            names, installed = await blocked_apps()
        except ToolError as exc:
            return f"the screen could not be read after the tap ({exc})"
        screen = navigation_screen(texts, installed)
        if screen is not None:
            return f"the tap led to the {screen}"
        found = blocked_app_text(texts, names)
        return None if found is None else f"the tap led to {found!r}"

    async def go_home_if_it_left() -> None:
        """After an agent tap or Return over Bluetooth: home and lock if the screen left the app."""
        why = await left_the_app()
        if why is not None:
            mirror.navigation_locked = True
            await mirror.press(hid.HOME)
            raise ToolError(navigation_refusal(f"{why}, so macthumb went home"))

    async def guard_screen() -> None:
        if mirror.bluetooth is not None and mirror.navigation_locked:
            raise ToolError(navigation_refusal("macthumb does not know which app is in front"))
        texts: list[dict[str, Any]] = []
        if mirror.bluetooth is None:
            tree = await call(service.ax_elements(max_elements=GUARD_MAX_ELEMENTS))
            captions = [str(item.get("caption") or item.get("label") or "") for item in tree["elements"]]
        else:
            texts = await read_screen()
            captions = [str(item["text"]) for item in texts]
        if not any(captions):
            raise ToolError("SCREEN_UNREADABLE: the screen's labels could not be read, so macthumb will not act on it.")
        label = sensitive_label(captions)
        if label is not None:
            raise ToolError(
                f"BLOCKED_SENSITIVE_SCREEN: {label!r} is on screen. "
                "macthumb does not tap or type on account, sign-in or passcode screens."
            )
        if mirror.bluetooth is None:
            return
        names, installed = await blocked_apps()
        screen = navigation_screen(texts, installed)
        if screen is not None:
            raise ToolError(navigation_refusal(f"this is the {screen}"))
        found = blocked_app_text(texts, names)
        if found is not None:
            raise ToolError(
                f"BLOCKED_SENSITIVE_APP: {found!r} is on screen. "
                "macthumb does not open or use banking, payment, wallet, authenticator or password apps."
            )

    @server.tool()
    async def tap(x: float, y: float) -> dict[str, Any]:
        """Tap at (x, y) in screen points, measured on the latest screenshot image."""
        async with mirror.step("tap", control=True, x=x, y=y):
            await guard_screen()
            if mirror.bluetooth is None:
                await call(service.act("tap", x=x, y=y, coord_space="point"))
            else:
                steps = hid.tap(x, y, await screen_points())
                await confirm_screen_unchanged((x, y))
                # A link, a share sheet or a banner can take a tap into another app, and Bluetooth
                # cannot tell which app is in front, so the screen is read again right away. A tap
                # that failed or was cancelled may still have landed, so it locks too.
                try:
                    await mirror.press(steps)
                    await go_home_if_it_left()
                except BaseException:
                    mirror.navigation_locked = True
                    raise
        return {"tapped": {"x": x, "y": y}}

    @server.tool()
    async def type_text(text: str, keyboard: Literal["ko", "en"] | None = None) -> dict[str, Any]:
        """Type text into the focused field. Any language works: the text is pasted through
        the iPhone pasteboard, which it replaces.

        When macthumb runs with `--input bt` the text is typed as key presses instead, so only
        Hangul and US keyboard characters work, and macthumb switches the phone's keyboard between
        Korean and English as the text needs (it expects exactly those two hardware keyboard
        languages). macthumb does not know the phone keyboard's language at first, so the first
        text with letters needs `keyboard`: the language the phone keyboard is in now. Pass it
        again whenever a screenshot shows letters came out in the other language."""
        async with mirror.step("type_text", control=True, text=text):
            if mirror.bluetooth is None:
                await guard_screen()
                await call(service.act("type_text", text=text))
                return {"typed_chars": len(text)}
            known = keyboard is not None or mirror.korean is not None
            current = (keyboard == "ko") if keyboard is not None else mirror.korean
            if current is None:
                if any(ch.isalpha() for ch in text):
                    raise ToolError(
                        "KEYBOARD_LANGUAGE_UNKNOWN: macthumb does not know which language the phone keyboard is in "
                        "(it is not told at the start, and a switch may have been cut off). Take a screenshot and "
                        "pass keyboard='ko' or 'en' with the language it is in now."
                    )
                current = False
            try:
                steps, korean = hid.type_text(text, current)
            except ValueError as exc:
                raise ToolError(f"UNSUPPORTED_TEXT: {exc}. Nothing was typed.") from exc
            if "://" in text:
                raise ToolError(navigation_refusal("a link typed here could open another app"))
            await guard_screen()
            names, _ = await blocked_apps()
            # Typed into a search field and sent with Return, a blocked app's name would open it.
            named = blocked_app_text([{"text": text}], names)
            if named is not None:
                raise ToolError(
                    f"BLOCKED_SENSITIVE_APP: the text names {named!r}. "
                    "macthumb does not open or use banking, payment, wallet, authenticator or password apps."
                )
            await confirm_screen_unchanged()
            if keyboard is not None:
                mirror.korean = current
            sending = mirror.bluetooth == "ready"
            try:
                try:
                    await mirror.press(steps)
                except BaseException:
                    if sending and any(report == hid.keyboard(hid.SPACE, hid.CONTROL) for report, _ in steps):
                        mirror.korean = None
                    raise
                if known:
                    mirror.korean = korean
                # Return can send an address or a search that opens another app.
                if "\n" in text:
                    await go_home_if_it_left()
            except BaseException:
                mirror.navigation_locked = True
                raise
        return {"typed_chars": len(text), "keyboard": {True: "ko", False: "en", None: "unknown"}[mirror.korean]}

    return server
