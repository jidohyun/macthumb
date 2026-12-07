"""The mirror window: a small Mac app that shows a person what the agent is doing on the phone.

The MCP server starts it as a child process and talks to it over a Unix socket, one JSON
object per line (the protocol is described at the top of mirror/Sources/MacthumbMirror/main.swift).
The app is built from the Swift sources shipped in this package the first time it is needed,
then cached per source hash. Any failure here is logged, and the MCP server keeps working
without the window.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import secrets
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

from mcp.server.mcpserver.exceptions import ToolError

from macthumb import hid

log = logging.getLogger(__name__)

SOURCE_DIR = Path(__file__).parent / "mirror"
CACHE_DIR = Path.home() / "Library" / "Caches" / "macthumb"
EXECUTABLE = "MacthumbMirror"
FRAME_INTERVAL = 0.7
FAILED_FRAME_INTERVAL = 3.0
CANCEL_LIMIT = 1.0
SIGNING_NAME = "macthumb local signing"
SIGNING_KEYCHAIN = CACHE_DIR / "signing" / "macthumb.keychain-db"
PERSON_INPUT_STALE = 1.0

DISCONNECTED = (
    "DEVICE_DISCONNECTED: the iPhone is not reachable: it is not plugged in by USB and was not found on Wi-Fi. "
    "Ask the person to plug it in (or put it on this Mac's Wi-Fi if they ran `macthumb pair`). "
    "macthumb reconnects by itself, so try again once they have."
)
WINDOW_NOT_RUNNING = (
    "WINDOW_NOT_RUNNING: Bluetooth input runs in the macthumb window, and the window is not open. "
    "Check the server log for why it could not start (it needs the Xcode Command Line Tools)."
)
SWITCHING = "PHONE_RECONNECTING: macthumb is switching between USB and Wi-Fi to reach the iPhone. Try again now."

BLUETOOTH_NOT_CONNECTED = (
    "BLUETOOTH_NOT_CONNECTED: taps and typing go over Bluetooth, and the iPhone is not connected to this Mac "
    "that way right now. The first time, ask the person to open Settings > Bluetooth on the iPhone and tap this Mac; "
    "after that keep the phone near and unlocked. The macthumb window shows when it is connected."
)

AIRPLAY_NOT_SHOWING = (
    "AIRPLAY_NOT_SHOWING: the phone screen comes from this Mac's AirPlay receiver, and no mirrored iPhone is "
    "showing there. Ask the person to open Control Center on the iPhone, tap Screen Mirroring and choose this Mac."
)
SWITCHING = "PHONE_RECONNECTING: macthumb is switching between USB and Wi-Fi to reach the iPhone. Try again now."

Capture = Callable[[], Awaitable[tuple[bytes, tuple[int, int]]]]
AppSource = Callable[[], Awaitable[Path]]
T = TypeVar("T")


class Mirror:
    """Feeds the window, holds the person's pause switch and gates every phone call on the link.

    `link` is how the phone is reached right now ("usb", "wifi") or None when it is not.
    Without an app source there is no window, and only the switch and the gate are used.
    With a `bluetooth` address the app also acts as a Bluetooth keyboard and pointer for that
    phone; `bluetooth` then holds the link's state as the app reports it ("ready" once usable).
    With `airplay` the app watches the phone mirrored to this Mac's AirPlay receiver, and
    screenshots and screen text come from that window instead of the phone link.
    """

    def __init__(
        self,
        app: AppSource | None = None,
        bluetooth: str | None = None,
        airplay: bool = False,
        phone_name: str | None = None,
    ) -> None:
        self.paused = False
        self.link: str | None = "airplay" if airplay else "usb"
        self.airplay = airplay
        self.bluetooth: str | None = "waiting" if bluetooth else None
        self.screen: tuple[int, int] | None = None
        # The phone keyboard's language as far as macthumb knows: None at first (iOS remembers the last
        # one) and after a switch may have been cut off.
        self.korean: bool | None = None
        self._target = bluetooth
        self._phone_name = phone_name
        self._app_pid: int | None = None
        self._stale_until = 0.0
        # With Bluetooth input the agent acts only inside an app it opened with open_app: the lock is
        # on at the start, after home, and after the person taps in the window.
        self.navigation_locked = bluetooth is not None
        self._replies: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._last_id = 0
        self._switching = False
        self._switching_to: str | None = None
        self._relinked = asyncio.Event()
        self._app = app
        self._lock = asyncio.Lock()
        self._writer: asyncio.StreamWriter | None = None
        self._server: asyncio.Server | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._socket_dir: str | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def handle(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "pause":
            self.paused = True
        elif kind == "resume":
            self.paused = False
        elif kind == "bluetooth" and self.bluetooth is not None:
            self.bluetooth = str(message.get("state"))
            if self.bluetooth != "ready":
                self.navigation_locked = True
        elif kind in ("hid-done", "captured", "texts"):
            reply = self._replies.get(message.get("id", -1))
            if reply is not None and not reply.done():
                reply.set_result(message)
        elif kind == "hello":
            self._app_pid = int(message.get("pid", 0)) or None
        elif kind in ("tap", "key"):
            self._spawn(self._person(message, time.monotonic()))

    async def _request(self, message: dict[str, Any], timeout: float) -> dict[str, Any]:
        if self._writer is None:
            raise ToolError(WINDOW_NOT_RUNNING)
        self._last_id += 1
        request = self._last_id
        reply = self._replies[request] = asyncio.get_running_loop().create_future()
        self._send({**message, "id": request})
        try:
            return await asyncio.wait_for(reply, timeout)
        except TimeoutError:
            self._send({"type": "cancel"})
            raise ToolError(f"WINDOW_NOT_ANSWERING: the macthumb window did not answer {message['type']}.") from None
        finally:
            del self._replies[request]

    async def press(self, steps: list[hid.Step]) -> None:
        """Has the app write `steps` over Bluetooth, returning once they are all sent."""
        if self._writer is None:
            raise ToolError(WINDOW_NOT_RUNNING)
        if self.bluetooth != "ready":
            self._send({"type": "connect"})
            raise ToolError(BLUETOOTH_NOT_CONNECTED)
        reports = [[report.hex(), wait] for report, wait in steps]
        try:
            reply = await self._request({"type": "hid", "reports": reports}, 5 + sum(wait for _, wait in steps) / 1000)
        except BaseException:
            # Timed out, window gone or the tool call cancelled: the app must not leave a key or button down.
            self._send({"type": "cancel"})
            raise
        if reply.get("error"):
            raise ToolError(f"BLUETOOTH_ERROR: {reply['error']}")

    async def window_capture(self) -> tuple[bytes, tuple[int, int]]:
        """The latest frame of the AirPlay window as JPEG, with its size in points."""
        reply = await self._request({"type": "capture"}, 5)
        if reply.get("error"):
            raise ToolError(f"{AIRPLAY_NOT_SHOWING} ({reply['error']})")
        self.screen = (int(reply["width"]), int(reply["height"]))
        return base64.b64decode(reply["jpeg"]), self.screen

    async def read_text(self, jpeg: bytes | None = None) -> list[dict[str, Any]]:
        """Text the app recognizes on `jpeg`, or on the latest AirPlay frame, each with its center in points."""
        message: dict[str, Any] = {"type": "read"}
        if jpeg is not None:
            message["jpeg"] = base64.b64encode(jpeg).decode()
        reply = await self._request(message, 10)
        if reply.get("error"):
            raise ToolError(f"{AIRPLAY_NOT_SHOWING} ({reply['error']})" if jpeg is None else f"SCREEN_UNREADABLE: {reply['error']}")
        return list(reply["items"])

    async def _person(self, message: dict[str, Any], received: float) -> None:
        """Sends a tap or key the person made in the window. Pause holds back only the agent."""
        try:
            async with self._lock:
                now = time.monotonic()
                if received <= self._stale_until or now - received > PERSON_INPUT_STALE:
                    # Everything queued behind a dropped key goes too, so no word arrives with a hole in it.
                    self._stale_until = max(self._stale_until, now)
                    log.info("dropped the person's %s: the screen may have changed while it waited", message["type"])
                    return
                # Any tap or key from the person may bring another app forward (a link, Return,
                # Spotlight), so the agent waits for its next open_app.
                self.navigation_locked = True
                if message["type"] == "tap":
                    sized = (float(message["width"]), float(message["height"])) if "width" in message else self.screen
                    if sized is None:
                        return
                    steps = hid.tap(float(message["x"]), float(message["y"]), sized)
                    switches_language = False
                else:
                    code = int(message["code"])
                    modifiers = list(message.get("modifiers", []))
                    steps = hid.mac_key(code, modifiers)
                    switches_language = code == hid.MAC_CAPS_LOCK or (code == hid.MAC_SPACE and modifiers == ["control"])
                if steps:
                    sending = self.bluetooth == "ready"
                    try:
                        await self.press(steps)
                    except BaseException:
                        if switches_language and sending:
                            self.korean = None
                        raise
                    if switches_language and self.korean is not None:
                        self.korean = not self.korean
        except Exception:
            log.warning("could not send the person's %s to the phone", message.get("type"), exc_info=True)

    @contextlib.asynccontextmanager
    async def step(self, action: str, *, control: bool, **detail: Any) -> AsyncIterator[None]:
        async with self._lock:
            self._refuse_if_unreachable()
            if control and self.paused:
                self._send({"type": "refused", "action": action})
                raise ToolError(
                    "PAUSED_BY_HUMAN: the person watching the phone pressed pause in the macthumb window. "
                    "Do not touch the phone until they press resume."
                )
            self._send({"type": "action", "action": action, **detail})
            try:
                yield
            finally:
                self._send({"type": "done"})

    def _refuse_if_unreachable(self) -> None:
        if self._switching:
            raise ToolError(SWITCHING if self._switching_to else DISCONNECTED)
        if self.link is None:
            raise ToolError(DISCONNECTED)

    async def guard(self, call: Awaitable[T]) -> T:
        """Awaits one phone call, giving up on it the moment the link to the phone changes."""
        try:
            self._refuse_if_unreachable()
        except ToolError:
            if asyncio.iscoroutine(call):
                call.close()
            raise
        relinked = self._relinked
        job = asyncio.ensure_future(call)
        watch = asyncio.ensure_future(relinked.wait())
        try:
            await asyncio.wait({job, watch}, return_when=asyncio.FIRST_COMPLETED)
            finished = job.done()
        finally:
            watch.cancel()
            if not job.done():
                job.cancel()
                await asyncio.wait({job}, timeout=CANCEL_LIMIT)
                job.add_done_callback(lambda left: left.cancelled() or left.exception())
        if not finished:
            raise ToolError(SWITCHING if self._switching_to else DISCONNECTED)
        return job.result()

    async def relink(self, link: str | None, reconnect: Callable[[], Awaitable[None]]) -> None:
        """Switches to a new way of reaching the phone, or to none, cutting off calls on the old one.

        Calls are refused from this moment on, before the lock is ours, so a call queued on the
        lock cannot slip through on the old connection.
        """
        self._switching = True
        self._switching_to = link
        if self.bluetooth is not None:
            self.navigation_locked = True
        self._relinked.set()
        self._relinked = asyncio.Event()
        try:
            async with self._lock:
                await reconnect()
                self.link = link
        finally:
            self._switching = False
        self._send({"type": "phone", "link": link})

    async def start(self, capture: Capture) -> None:
        if self._app is not None:
            self._spawn(self._open_window(self._app, capture))

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._writer is not None:
            self._writer.close()
        if self._server is not None:
            self._server.close()
        if self._process is not None and self._process.returncode is None:
            try:
                await asyncio.wait_for(self._process.wait(), timeout=2)
            except TimeoutError:
                # `open -W` only waits on the app, so the app itself is stopped by its pid.
                if self._app_pid is not None:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(self._app_pid, signal.SIGTERM)
                self._process.terminate()
        if self._socket_dir is not None:
            shutil.rmtree(self._socket_dir, ignore_errors=True)

    def _spawn(self, work: Awaitable[None]) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _send(self, event: dict[str, Any]) -> None:
        if self._writer is not None and not self._writer.is_closing():
            self._writer.write(json.dumps(event, ensure_ascii=False).encode() + b"\n")

    async def _open_window(self, app_source: AppSource, capture: Capture) -> None:
        try:
            app = await app_source()
            self._socket_dir = tempfile.mkdtemp(prefix="macthumb-")
            socket_path = str(Path(self._socket_dir) / "mirror.sock")
            self._server = await asyncio.start_unix_server(
                lambda reader, writer: self._serve(capture, reader, writer), socket_path
            )
            # Through LaunchServices, so macOS asks for Bluetooth and Screen Recording on behalf of
            # macthumb itself rather than whatever terminal or agent started this server.
            self._process = await asyncio.create_subprocess_exec(
                "open",
                "-n",
                "-W",
                "-a",
                str(app),
                "--args",
                "--socket",
                socket_path,
                *(["--bluetooth", self._target] if self._target else []),
                *(["--airplay"] if self.airplay else []),
                *(["--phone-name", self._phone_name] if self.airplay and self._phone_name else []),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except Exception:
            log.warning("macthumb is running without its mirror window", exc_info=True)

    async def _serve(self, capture: Capture, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._writer is not None:
            writer.close()
            return
        self._writer = writer
        self._send({"type": "phone", "link": self.link})
        if not self.airplay:
            self._spawn(self._stream_frames(capture, writer))
        try:
            async for line in reader:
                try:
                    self.handle(json.loads(line))
                except ValueError:
                    log.warning("mirror window sent a line that is not JSON: %r", line[:80])
        finally:
            self._writer = None
            if self.bluetooth is not None:
                self.bluetooth = "waiting"
                self.navigation_locked = True
            for reply in self._replies.values():
                if not reply.done():
                    reply.set_exception(ToolError("WINDOW_CLOSED: the macthumb window closed before it answered."))

    async def _stream_frames(self, capture: Capture, writer: asyncio.StreamWriter) -> None:
        failing = False
        while not writer.is_closing():
            if self.link is None or self._switching:
                await asyncio.sleep(FRAME_INTERVAL)
                continue
            try:
                async with self._lock:
                    jpeg, (width, height) = await self.guard(capture())
                self.screen = (width, height)
                self._send({"type": "frame", "jpeg": base64.b64encode(jpeg).decode(), "width": width, "height": height})
                await writer.drain()
                failing = False
            except ConnectionError:
                return
            except Exception:
                if not failing and self.link is not None and not self._switching:
                    log.warning("mirror window could not get a screen frame; retrying", exc_info=True)
                failing = True
            await asyncio.sleep(FAILED_FRAME_INTERVAL if failing else FRAME_INTERVAL)


async def build_app() -> Path:
    if sys.platform != "darwin":
        raise RuntimeError("the mirror window needs macOS")
    digest = hashlib.sha256()
    for path in sorted(p for p in SOURCE_DIR.rglob("*") if p.is_file() and ".build" not in p.parts):
        digest.update(path.relative_to(SOURCE_DIR).as_posix().encode())
        digest.update(path.read_bytes())
    app = CACHE_DIR / f"mirror-{digest.hexdigest()[:12]}" / "macthumb.app"
    if (app / "Contents" / "MacOS" / EXECUTABLE).exists():
        # A build that had to fall back to an ad-hoc signature gets another try at the stable one.
        if "certificate leaf" not in await _requirement(app):
            await _sign(app)
        return app

    swift = shutil.which("swift")
    if swift is None:
        raise RuntimeError("swift was not found; install the Xcode Command Line Tools to get the mirror window")
    scratch = CACHE_DIR / "build"
    await _run(swift, "build", "-c", "release", "--package-path", str(SOURCE_DIR), "--scratch-path", str(scratch))

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=CACHE_DIR)) / "macthumb.app"
    (staging / "Contents" / "MacOS").mkdir(parents=True)
    shutil.copy2(scratch / "release" / EXECUTABLE, staging / "Contents" / "MacOS" / EXECUTABLE)
    shutil.copy2(SOURCE_DIR / "Info.plist", staging / "Contents" / "Info.plist")
    await _sign(staging)
    app.parent.mkdir(parents=True, exist_ok=True)
    try:
        staging.rename(app)
    except OSError:
        if not app.exists():
            raise
    shutil.rmtree(staging.parent, ignore_errors=True)
    return app


async def _sign(app: Path) -> None:
    """Signs with macthumb's own certificate so every build has the same code identity, and macOS
    asks for Bluetooth once instead of after each rebuild. Falls back to an ad-hoc signature."""
    keychain = SIGNING_KEYCHAIN
    try:
        identity = await _signing_identity()
        # codesign only finds identities in keychains on the search list, so ours joins it for this
        # call; an entry a killed run left behind is dropped first.
        others = [path for path in await _search_list() if path != str(keychain)]
        await _run("security", "list-keychains", "-d", "user", "-s", *others, str(keychain))
        try:
            await _run("codesign", "--force", "--sign", identity, "--keychain", str(keychain), str(app))
        finally:
            rest = [path for path in await _search_list() if path != str(keychain)]
            await _run("security", "list-keychains", "-d", "user", "-s", *rest)
    except Exception:
        log.warning("signing the mirror app ad hoc; macOS will ask for Bluetooth again after updates", exc_info=True)
        await _run("codesign", "--force", "--sign", "-", str(app))
    finally:
        if keychain.exists():
            with contextlib.suppress(RuntimeError):
                await _run("security", "lock-keychain", str(keychain))


async def _requirement(app: Path) -> str:
    try:
        return await _run("codesign", "--display", "--requirements", "-", str(app))
    except RuntimeError:
        return ""


async def _search_list() -> list[str]:
    listed = await _run("security", "list-keychains", "-d", "user")
    return [line.strip().strip('"') for line in listed.splitlines() if line.strip()]


async def _security(*commands: str) -> None:
    """Runs `security` commands read from stdin, so passwords never show up in `ps`."""
    process = await asyncio.create_subprocess_exec(
        "security",
        "-i",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, errors = await process.communicate(("\n".join(commands) + "\n").encode())
    if process.returncode != 0 or errors.strip():
        raise RuntimeError(f"security failed: {errors.decode(errors='replace')[-500:]}")


async def _signing_identity() -> str:
    """A self-signed code signing identity in a keychain of macthumb's own, made the first time.
    Its password lives in the login keychain, not in a file."""
    keychain = SIGNING_KEYCHAIN
    folder = keychain.parent
    if not keychain.exists():
        try:
            await _make_signing_keychain(keychain)
        except BaseException:
            # create-keychain also puts it on the search list; take it off before deleting it.
            with contextlib.suppress(Exception):
                rest = [path for path in await _search_list() if path != str(keychain)]
                await _run("security", "list-keychains", "-d", "user", "-s", *rest)
            shutil.rmtree(folder, ignore_errors=True)
            raise
    password = (await _run("security", "find-generic-password", "-s", SIGNING_NAME, "-a", str(keychain), "-w")).strip()
    await _security(f'unlock-keychain -p {password} "{keychain}"')
    found = await _run("security", "find-identity", "-p", "codesigning", str(keychain))
    identity = next((line.split()[1] for line in found.splitlines() if SIGNING_NAME in line), None)
    if identity is None:
        raise RuntimeError(f"no {SIGNING_NAME!r} identity in {keychain}; delete {folder} to make a new one")
    return identity


async def _make_signing_keychain(keychain: Path) -> None:
    keychain.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    keychain.parent.chmod(0o700)
    password = secrets.token_hex(16)
    # The system LibreSSL, not a Homebrew OpenSSL 3: `security import` cannot read OpenSSL 3's PKCS#12 files.
    openssl = "/usr/bin/openssl"
    with tempfile.TemporaryDirectory() as tmp:
        key, cert, bundle = (str(Path(tmp) / name) for name in ("key.pem", "cert.pem", "id.p12"))
        await _run(
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
            "-keyout", key, "-out", cert, "-subj", f"/CN={SIGNING_NAME}",
            "-addext", "extendedKeyUsage=critical,codeSigning",
            "-addext", "keyUsage=critical,digitalSignature",
        )
        await _run(openssl, "pkcs12", "-export", "-inkey", key, "-in", cert, "-out", bundle, "-passout", "pass:macthumb")
        await _security(
            f'add-generic-password -U -s "{SIGNING_NAME}" -a "{keychain}" -w {password}',
            f'create-keychain -p {password} "{keychain}"',
            f'set-keychain-settings "{keychain}"',
        )
        await _run("security", "import", bundle, "-k", str(keychain), "-P", "macthumb", "-T", "/usr/bin/codesign")


async def _run(*command: str) -> str:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    output, errors = await process.communicate()
    if process.returncode != 0:
        tail = (output + errors).decode(errors="replace")[-2000:]
        raise RuntimeError(f"{command[0]} exited with {process.returncode}:\n{tail}")
    return output.decode(errors="replace")
