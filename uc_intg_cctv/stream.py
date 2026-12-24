"""
Local server behind the camera web views: the viewer app, MJPEG streams and thumbnails.

One producer per camera fetches frames while somebody is watching and shares the
latest frame with every viewer; it stops shortly after the last viewer leaves.

:copyright: (c) 2026 by Meir Miyara.
:license: MPL-2.0, see LICENSE for more details.
"""

import asyncio
import hmac
import io
import json
import logging
import socket
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web
from PIL import Image

from uc_intg_cctv.const import (
    WEBVIEW_BEAT_SECONDS,
    WEBVIEW_BEAT_TIMEOUT,
    WEBVIEW_FRAME_WIDTH,
    WEBVIEW_IDLE_SECONDS,
    WEBVIEW_JPEG_QUALITY,
    WEBVIEW_MAX_FPS,
    WEBVIEW_MAX_VIEWERS,
    WEBVIEW_PROFILES,
    WEBVIEW_THUMB_QUALITY,
    WEBVIEW_THUMB_TTL,
    WEBVIEW_THUMB_WIDTH,
    WEBVIEW_TOKEN_HEADER,
)
from uc_intg_cctv.rtsp_stream import read_keyframes

if TYPE_CHECKING:
    from uc_intg_cctv.device import CCTVDevice

_LOG = logging.getLogger(__name__)

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
FAILURE_BACKOFF_MIN = 1.0
FAILURE_BACKOFF_MAX = 15.0
BOUNDARY = "frame"
RTSP_RETRY_SECONDS = 30.0
RESERVED_PORTS = frozenset(range(8000, 9201)) | {13333}
WRITE_TIMEOUT = 10.0
_RTSP_POOL = ThreadPoolExecutor(max_workers=WEBVIEW_MAX_VIEWERS * 2, thread_name_prefix="cctv-rtsp")

WEB_DIR = Path(__file__).absolute().parent / "web"
ASSETS = {"app.js": "text/javascript", "style.css": "text/css"}
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'"
    ),
}
STALE_SMOOTH_SECONDS = 5.0
STALE_KEYFRAME_SECONDS = 15.0
STALE_FRAME_SECONDS = STALE_SMOOTH_SECONDS
FPS_WINDOW_SECONDS = 6.0
THUMB_PAGE_GRACE_SECONDS = 20.0
THUMB_RETRY_SECONDS = 30.0
THUMB_GAP_SECONDS = 0.3
THUMB_LIVE_GAP_SECONDS = 1.0
THUMB_LIVE_MAX_AGE_SECONDS = 8.0


def make_stream_jpeg(
    data: bytes, width: int = WEBVIEW_FRAME_WIDTH, quality: int = WEBVIEW_JPEG_QUALITY
) -> bytes | None:
    """Downscale a snapshot to the given width and re-encode it as JPEG."""
    try:
        img = Image.open(io.BytesIO(data))
        if img.format == "JPEG":
            img.draft("RGB", (width * 2, width * 2))
        if img.mode != "RGB":
            img = img.convert("RGB")
        if img.width > width:
            height = max(1, round(img.height * width / img.width))
            img = img.resize((width, height), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()
    except Exception as err:  # pylint: disable=broad-exception-caught
        _LOG.warning("Stream frame encoding failed: %s", err)
        return None


class FrameHub:
    """Latest frame of one camera, shared by all viewers of that camera."""

    def __init__(self, device: "CCTVDevice", index: int) -> None:
        self._device = device
        self._index = index
        self._profile = WEBVIEW_PROFILES.get(device.webview_quality, WEBVIEW_PROFILES["efficient"])
        self._cond = asyncio.Condition()
        self._seq = 0
        self._jpeg = b""
        self._viewers = 0
        self._last_viewer = time.monotonic()
        self._task: asyncio.Task | None = None
        self._last_at = 0.0
        self._stamps: deque[float] = deque(maxlen=40)

    @property
    def viewers(self) -> int:
        return self._viewers

    @property
    def stale_after(self) -> float:
        """Seconds without a frame before the picture counts as stalled (key-frame mode is slower)."""
        return STALE_SMOOTH_SECONDS if self._profile["decode_all"] else STALE_KEYFRAME_SECONDS

    @property
    def keyframe_only(self) -> bool:
        return not self._profile["decode_all"]

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def age(self) -> float | None:
        """Seconds since the last frame, or None before the first one."""
        return time.monotonic() - self._last_at if self._last_at else None

    @property
    def fps(self) -> float:
        """Frames per second over the last few seconds; 0 when the picture is stale."""
        age = self.age
        if age is None or age >= self.stale_after:
            return 0.0
        recent = [t for t in self._stamps if t >= self._last_at - FPS_WINDOW_SECONDS]
        if len(recent) < 2 or recent[-1] == recent[0]:
            return 0.0
        return (len(recent) - 1) / (recent[-1] - recent[0])

    @property
    def latest(self) -> bytes:
        return self._jpeg

    async def join(self) -> None:
        self._viewers += 1
        self._last_viewer = time.monotonic()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._produce())

    def leave(self) -> None:
        self._viewers = max(0, self._viewers - 1)
        self._last_viewer = time.monotonic()

    async def next_frame(self, after: int) -> tuple[int, bytes]:
        async with self._cond:
            await self._cond.wait_for(lambda: self._seq > after)
            return self._seq, self._jpeg

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _publish(self, jpeg: bytes) -> None:
        now = time.monotonic()
        self._last_at = now
        self._stamps.append(now)
        async with self._cond:
            self._seq += 1
            self._jpeg = jpeg
            self._cond.notify_all()

    def _idle(self) -> bool:
        return self._viewers == 0 and time.monotonic() - self._last_viewer > WEBVIEW_IDLE_SECONDS

    def _publish_from_thread(self, loop: asyncio.AbstractEventLoop, jpeg: bytes) -> None:
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._publish(jpeg)))

    async def _run_rtsp(self, url: str) -> int:
        """Keep one RTSP connection open and publish its key frames until nobody watches."""
        loop = asyncio.get_running_loop()
        stop = threading.Event()
        future = loop.run_in_executor(
            _RTSP_POOL, read_keyframes, url, self._index + 1,
            lambda jpeg: self._publish_from_thread(loop, jpeg), stop,
            self._profile["max_fps"], self._profile["decode_all"],
        )
        try:
            while not future.done():
                if self._idle():
                    stop.set()
                    break
                await asyncio.wait({future}, timeout=1.0)
            return await future
        finally:
            stop.set()

    async def _snapshot_step(self, backoff: float) -> float:
        """One snapshot fetch; returns the backoff to use next."""
        interval = 1.0 / min(self._profile["max_fps"], WEBVIEW_MAX_FPS * 1.5)
        started = time.monotonic()
        data = await self._device.fetch_frame(self._index)
        jpeg = await asyncio.to_thread(make_stream_jpeg, data) if data else None
        if jpeg:
            await self._publish(jpeg)
            await asyncio.sleep(max(0.0, interval - (time.monotonic() - started)))
            return FAILURE_BACKOFF_MIN
        await asyncio.sleep(backoff)
        return min(backoff * 2, FAILURE_BACKOFF_MAX)

    async def _produce(self) -> None:
        backoff = FAILURE_BACKOFF_MIN
        snapshots_until = 0.0
        try:
            while not self._idle():
                if time.monotonic() >= snapshots_until:
                    url = await self._device.rtsp_target(self._index)
                    if url:
                        frames = await self._run_rtsp(url)
                        if frames == 0:
                            snapshots_until = time.monotonic() + RTSP_RETRY_SECONDS
                            _LOG.debug("[%s] RTSP gave no frames for camera %d, using snapshots for %ds",
                                       self._device.name, self._index + 1, RTSP_RETRY_SECONDS)
                        else:
                            await asyncio.sleep(FAILURE_BACKOFF_MIN)
                        continue
                backoff = await self._snapshot_step(backoff)
            _LOG.debug("[%s] No viewers, stopping stream for camera %d", self._device.name, self._index + 1)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # pylint: disable=broad-exception-caught
            _LOG.error("Stream producer for camera %d crashed: %s", self._index + 1, err)


class StreamServer:
    """HTTP server for the camera web views (one per integration process)."""

    _instance: "StreamServer | None" = None

    @classmethod
    def instance(cls) -> "StreamServer":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self) -> None:
        self._devices: dict[str, "CCTVDevice"] = {}
        self._hubs: dict[tuple[str, int], FrameHub] = {}
        self._beats: dict[str, float] = {}
        self._released: dict[str, float] = {}
        self._thumbs: dict[tuple[str, int], tuple[float, bytes]] = {}
        self._thumb_fails: dict[tuple[str, int], tuple[float, int]] = {}
        self._page_seen: dict[str, float] = {}
        self._tasks: set[asyncio.Task] = set()
        self._workers: set[str] = set()
        self._sock: socket.socket | None = None
        self._runner: web.AppRunner | None = None
        self._start_lock = asyncio.Lock()
        self._index_html = ""

    @property
    def port(self) -> int:
        return self._sock.getsockname()[1] if self._sock else 0

    def reserve(self, host: str, port: int) -> int:
        """Bind the listening socket now so the entity URL can carry the final port."""
        if self._sock:
            return self.port
        bind_host = "127.0.0.1" if host in LOOPBACK_HOSTS else "0.0.0.0"
        for candidate in (port if port not in RESERVED_PORTS else 0, 0):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((bind_host, candidate))
            except OSError as err:
                sock.close()
                _LOG.warning("Stream port %s unavailable on %s: %s", candidate, bind_host, err)
                continue
            self._sock = sock
            _LOG.info("Stream server reserved %s:%d", bind_host, self.port)
            return self.port
        raise OSError("No port available for the stream server")

    def register(self, device: "CCTVDevice") -> None:
        self._devices[device.identifier] = device

    async def stop_hubs(self, identifier: str) -> None:
        for key in [k for k in self._hubs if k[0] == identifier]:
            await self._hubs.pop(key).stop()
        for store in (self._thumbs, self._thumb_fails):
            for key in [k for k in store if k[0] == identifier]:
                store.pop(key, None)

    async def start(self) -> None:
        async with self._start_lock:
            if self._runner or not self._sock:
                return
            try:
                self._index_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
            except OSError as err:
                _LOG.error("Live camera views disabled, viewer files missing: %s", err)
                return
            app = web.Application()
            app.add_routes([
                web.get("/app/{device}", self._app),
                web.get("/app/assets/{name}", self._asset),
                web.get("/view/{device}/{camera}", self._view),
                web.get("/api/{device}/status", self._status),
                web.get("/thumb/{device}/{camera}.jpg", self._thumb),
                web.get("/stream/{device}/{camera}.mjpg", self._stream),
                web.get("/beat/{device}/{camera}", self._beat),
                web.get("/health", self._health),
            ])
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            await web.SockSite(runner, self._sock).start()
            self._runner = runner
            _LOG.info("Stream server listening on port %d", self.port)

    async def stop(self) -> None:
        for hub in list(self._hubs.values()):
            await hub.stop()
        self._hubs.clear()
        for task in list(self._tasks):
            task.cancel()
        self._thumbs.clear()
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        if self._sock:
            self._sock.close()
            self._sock = None

    def _authorized(self, request: web.Request, device: "CCTVDevice") -> bool:
        expected = device.webview_token
        supplied = request.headers.get(WEBVIEW_TOKEN_HEADER) or request.query.get("t", "")
        return bool(expected) and hmac.compare_digest(
            expected.encode(), supplied.encode("utf-8", "surrogateescape")
        )

    def _device(self, request: web.Request) -> "CCTVDevice":
        device = self._devices.get(request.match_info["device"])
        if device is None:
            raise web.HTTPNotFound()
        if not self._authorized(request, device):
            raise web.HTTPForbidden()
        return device

    def _lookup(self, request: web.Request) -> tuple["CCTVDevice", int]:
        device = self._device(request)
        try:
            index = int(request.match_info["camera"]) - 1
        except ValueError:
            raise web.HTTPNotFound() from None
        if not 0 <= index < len(device.camera_names):
            raise web.HTTPNotFound()
        return device, index

    def _hub(self, device: "CCTVDevice", index: int) -> FrameHub:
        key = (device.identifier, index)
        hub = self._hubs.get(key)
        if hub is None:
            hub = self._hubs[key] = FrameHub(device, index)
        return hub

    async def _beat(self, request: web.Request) -> web.Response:
        self._lookup(request)
        vid = request.query.get("vid", "")
        now = time.monotonic()
        if vid and request.query.get("bye"):
            self._released[vid] = now
        elif vid:
            self._beats[vid] = now
        cutoff = now - WEBVIEW_BEAT_TIMEOUT * 4
        if len(self._beats) > 64:
            self._beats = self._newest({k: v for k, v in self._beats.items() if v > cutoff})
        if len(self._released) > 64:
            self._released = self._newest({k: v for k, v in self._released.items() if v > cutoff})
        return web.Response(status=204)

    @staticmethod
    def _newest(entries: dict[str, float], keep: int = 128) -> dict[str, float]:
        if len(entries) <= keep * 2:
            return entries
        return dict(sorted(entries.items(), key=lambda item: item[1])[-keep:])

    def _beat_lost(self, vid: str, joined: float) -> bool:
        if not vid:
            return False
        return vid in self._released or time.monotonic() - self._beats.get(vid, joined) > WEBVIEW_BEAT_TIMEOUT

    async def _health(self, _request: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def _asset(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        content_type = ASSETS.get(name)
        if content_type is None:
            raise web.HTTPNotFound()
        return web.Response(
            body=(WEB_DIR / name).read_bytes(), content_type=content_type, charset="utf-8", headers=PAGE_HEADERS
        )

    def _page(self, device: "CCTVDevice", camera: int, solo: bool) -> web.Response:
        boot = {
            "device": device.identifier,
            "name": device.name,
            "token": device.webview_token,
            "cameras": [{"n": i + 1, "name": name} for i, name in enumerate(device.camera_names)],
            "cam": camera,
            "solo": solo,
            "beat_ms": WEBVIEW_BEAT_SECONDS * 1000,
        }
        data = json.dumps(boot).replace("<", "\\u003c")
        return web.Response(
            text=self._index_html.replace("__BOOT__", data), content_type="text/html", headers=PAGE_HEADERS
        )

    async def _app(self, request: web.Request) -> web.Response:
        device = self._device(request)
        try:
            camera = int(request.query.get("cam", "1"))
        except ValueError:
            camera = 1
        camera = min(max(camera, 1), max(len(device.camera_names), 1))
        solo = request.query.get("solo") == "1"
        if not solo:
            self._page_alive(device)
        return self._page(device, camera, solo)

    async def _view(self, request: web.Request) -> web.Response:
        device, index = self._lookup(request)
        return self._page(device, index + 1, True)

    async def _status(self, request: web.Request) -> web.Response:
        device = self._device(request)
        if request.query.get("grid") == "1":
            self._page_alive(device)
        cameras = []
        for index in range(len(device.camera_names)):
            key = (device.identifier, index)
            hub = self._hubs.get(key)
            age = hub.age if hub else None
            thumb = self._thumbs.get(key)
            cameras.append({
                "thumb": round(thumb[0] * 1000) if thumb else 0,
                "failures": self._thumb_fails.get(key, (0.0, 0))[1],
                "n": index + 1,
                "live": bool(hub and hub.running and age is not None and age < hub.stale_after),
                "fps": round(hub.fps, 1) if hub else 0.0,
                "age": round(age, 1) if age is not None else None,
            })
        return web.json_response(
            {"cameras": cameras, "available": device.state != "UNAVAILABLE"}, headers={"Cache-Control": "no-store"}
        )

    async def _thumb_frame(self, device: "CCTVDevice", index: int) -> bytes | None:
        data = await device.fetch_frame(index)
        if not data:
            return None
        return await asyncio.to_thread(make_stream_jpeg, data, WEBVIEW_THUMB_WIDTH, WEBVIEW_THUMB_QUALITY)

    async def _thumb(self, request: web.Request) -> web.Response:
        device, index = self._lookup(request)
        entry = self._thumbs.get((device.identifier, index))
        if entry is None:
            raise web.HTTPNotFound()
        return web.Response(body=entry[1], content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    def _page_alive(self, device: "CCTVDevice") -> None:
        self._page_seen[device.identifier] = time.monotonic()
        if device.identifier not in self._workers:
            self._workers.add(device.identifier)
            task = asyncio.get_running_loop().create_task(self._thumb_worker(device))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            task.add_done_callback(lambda _t: self._workers.discard(device.identifier))

    def _next_thumb(self, device: "CCTVDevice") -> int | None:
        """The camera whose thumbnail is missing or oldest, once it is due for a refresh."""
        now = time.monotonic()
        due: list[tuple[float, int]] = []
        for index in range(len(device.camera_names)):
            key = (device.identifier, index)
            entry = self._thumbs.get(key)
            failed = self._thumb_fails.get(key)
            if failed and failed[1] and now - failed[0] < min(WEBVIEW_THUMB_TTL, THUMB_RETRY_SECONDS):
                continue
            if entry is None:
                due.append((0.0, index))
            elif now - entry[0] >= WEBVIEW_THUMB_TTL:
                due.append((entry[0], index))
        return min(due)[1] if due else None

    async def _thumb_worker(self, device: "CCTVDevice") -> None:
        """Fill and refresh grid thumbnails one camera at a time while the page is open.

        One grab costs an RTSP session plus a full-size decode on the Remote, so the page
        never triggers grabs itself. While a camera is live the worker slows down so the
        live picture keeps the CPU.
        """
        ident = device.identifier
        try:
            while time.monotonic() - self._page_seen.get(ident, 0.0) < THUMB_PAGE_GRACE_SECONDS:
                running = [hub for key, hub in self._hubs.items() if key[0] == ident and hub.running]
                live = bool(running)
                if any(hub.age is None or hub.age > THUMB_LIVE_MAX_AGE_SECONDS for hub in running):
                    await asyncio.sleep(1.0)
                    continue
                index = self._next_thumb(device)
                if index is None:
                    await asyncio.sleep(3.0)
                    continue
                key = (ident, index)
                jpeg = None
                try:
                    jpeg = await self._thumb_frame(device, index)
                except Exception as err:  # pylint: disable=broad-exception-caught
                    _LOG.debug("Thumbnail for camera %d failed: %s", index + 1, err)
                if jpeg:
                    self._thumbs[key] = (time.monotonic(), jpeg)
                    self._thumb_fails.pop(key, None)
                else:
                    self._thumb_fails[key] = (time.monotonic(), self._thumb_fails.get(key, (0.0, 0))[1] + 1)
                await asyncio.sleep(THUMB_LIVE_GAP_SECONDS if live else THUMB_GAP_SECONDS)
        except asyncio.CancelledError:
            raise

    async def _stop_other_hubs(self, device: "CCTVDevice", keep: FrameHub) -> None:
        """Only one camera decodes at a time in key-frame mode; two at once starve the Remote's UI."""
        for key, other in list(self._hubs.items()):
            if key[0] == device.identifier and other is not keep and other.running:
                await other.stop()

    async def _stream(self, request: web.Request) -> web.StreamResponse:
        device, index = self._lookup(request)
        hub = self._hub(device, index)
        if sum(h.viewers for h in self._hubs.values()) >= WEBVIEW_MAX_VIEWERS:
            raise web.HTTPServiceUnavailable()
        if hub.keyframe_only:
            await self._stop_other_hubs(device, hub)
        await hub.join()

        resp = web.StreamResponse(headers={
            "Content-Type": f"multipart/x-mixed-replace; boundary={BOUNDARY}",
            "Cache-Control": "no-store",
        })
        _LOG.info("[%s] Viewer joined camera %d (%d watching)", device.name, index + 1, hub.viewers)
        seq = 0
        vid = request.query.get("vid", "")
        joined = time.monotonic()
        try:
            await resp.prepare(request)
            while True:
                if self._beat_lost(vid, joined):
                    _LOG.info("[%s] Viewer of camera %d went away", device.name, index + 1)
                    break
                try:
                    seq, jpeg = await asyncio.wait_for(hub.next_frame(seq), 1)
                except asyncio.TimeoutError:
                    if request.transport is None or request.transport.is_closing():
                        break
                    continue
                await asyncio.wait_for(
                    resp.write(
                        f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\n\r\n".encode()
                        + jpeg + b"\r\n"
                    ),
                    WRITE_TIMEOUT,
                )
        except (ConnectionResetError, ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            hub.leave()
            self._released.pop(vid, None)
            self._beats.pop(vid, None)
            _LOG.info("[%s] Viewer left camera %d (%d watching)", device.name, index + 1, hub.viewers)
        return resp
