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
import shutil
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

log = logging.getLogger(__name__)

SOURCE_DIR = Path(__file__).parent / "mirror"
CACHE_DIR = Path.home() / "Library" / "Caches" / "macthumb"
EXECUTABLE = "MacthumbMirror"
FRAME_INTERVAL = 0.7
FAILED_FRAME_INTERVAL = 3.0

Capture = Callable[[], Awaitable[tuple[bytes, tuple[int, int]]]]
AppSource = Callable[[], Awaitable[Path]]


class Mirror:
    """Feeds the window and holds the person's pause switch.

    Without an app source there is no window, and only the pause switch is used.
    """

    def __init__(self, app: AppSource | None = None) -> None:
        self.paused = False
        self._app = app
        self._lock = asyncio.Lock()
        self._writer: asyncio.StreamWriter | None = None
        self._server: asyncio.Server | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._socket_dir: str | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def handle(self, message: dict[str, Any]) -> None:
        if message.get("type") == "pause":
            self.paused = True
        elif message.get("type") == "resume":
            self.paused = False

    @contextlib.asynccontextmanager
    async def step(self, action: str, *, control: bool, **detail: Any) -> AsyncIterator[None]:
        async with self._lock:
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
            self._process = await asyncio.create_subprocess_exec(
                str(app / "Contents" / "MacOS" / EXECUTABLE),
                "--socket",
                socket_path,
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
        self._spawn(self._stream_frames(capture, writer))
        try:
            async for line in reader:
                try:
                    self.handle(json.loads(line))
                except ValueError:
                    log.warning("mirror window sent a line that is not JSON: %r", line[:80])
        finally:
            self._writer = None

    async def _stream_frames(self, capture: Capture, writer: asyncio.StreamWriter) -> None:
        failing = False
        while not writer.is_closing():
            try:
                async with self._lock:
                    jpeg, (width, height) = await capture()
                self._send({"type": "frame", "jpeg": base64.b64encode(jpeg).decode(), "width": width, "height": height})
                await writer.drain()
                failing = False
            except ConnectionError:
                return
            except Exception:
                if not failing:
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
    await _run("codesign", "--force", "--sign", "-", str(staging))
    app.parent.mkdir(parents=True, exist_ok=True)
    try:
        staging.rename(app)
    except OSError:
        if not app.exists():
            raise
    shutil.rmtree(staging.parent, ignore_errors=True)
    return app


async def _run(*command: str) -> None:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    if process.returncode != 0:
        tail = output.decode(errors="replace")[-2000:]
        raise RuntimeError(f"{command[0]} exited with {process.returncode}:\n{tail}")
