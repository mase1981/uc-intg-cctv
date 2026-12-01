"""
Local MJPEG server behind the camera web view entities.

One producer per camera fetches snapshots while somebody is watching and shares
the latest frame with every viewer; it stops shortly after the last viewer leaves.

:copyright: (c) 2026 by Meir Miyara.
:license: MPL-2.0, see LICENSE for more details.
"""

import asyncio
import hmac
import io
import logging
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from html import escape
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
_RTSP_POOL = ThreadPoolExecutor(max_workers=WEBVIEW_MAX_VIEWERS, thread_name_prefix="cctv-rtsp")

PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>html,body{{margin:0;height:100%;background:#000}}
img{{display:block;width:100%;height:100%;object-fit:contain}}</style></head>
<body><img id="v" alt="{title}">
<script>
var v=document.getElementById('v'),src={src},beat={beat},vid=Math.random().toString(36).slice(2),cid='',n=0,timer=null,on=false,h=window.deviceHost;
function want(){{return !(document.hidden||(h&&h.screen==='off'));}}
function stop(){{on=false;clearTimeout(timer);v.removeAttribute('src');}}
function load(){{clearTimeout(timer);on=true;cid=vid+'-'+(++n);v.src=src+'&vid='+cid+'&r='+Date.now();}}
function sync(){{if(want()){{if(!on){{load();}}}}else if(on){{stop();}}}}
setInterval(function(){{if(on){{new Image().src=beat+'&vid='+cid+'&r='+Date.now();}}}},{beat_ms});
v.onerror=function(){{if(on){{timer=setTimeout(load,2000);}}}};
document.addEventListener('visibilitychange',sync);
document.addEventListener('freeze',stop);
document.addEventListener('resume',sync);
window.addEventListener('pagehide',stop);
window.addEventListener('pageshow',sync);
window.addEventListener('online',sync);
if(h&&h.addEventListener){{
h.addEventListener('suspend',stop);
h.addEventListener('resume',function(){{setTimeout(sync,500);}});
h.addEventListener('screenchange',sync);
}}
sync();
</script></body></html>"""


def make_stream_jpeg(data: bytes) -> bytes | None:
    """Downscale a snapshot to the web view width and re-encode it as JPEG."""
    try:
        img = Image.open(io.BytesIO(data))
        if img.format == "JPEG":
            img.draft("RGB", (WEBVIEW_FRAME_WIDTH * 2, WEBVIEW_FRAME_WIDTH * 2))
        if img.mode != "RGB":
            img = img.convert("RGB")
        if img.width > WEBVIEW_FRAME_WIDTH:
            height = max(1, round(img.height * WEBVIEW_FRAME_WIDTH / img.width))
            img = img.resize((WEBVIEW_FRAME_WIDTH, height), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=WEBVIEW_JPEG_QUALITY)
        return buf.getvalue()
    except Exception as err:  # pylint: disable=broad-exception-caught
        _LOG.warning("Stream frame encoding failed: %s", err)
        return None


class FrameHub:
    """Latest frame of one camera, shared by all viewers of that camera."""

    def __init__(self, device: "CCTVDevice", index: int) -> None:
        self._device = device
        self._index = index
        self._cond = asyncio.Condition()
        self._seq = 0
        self._jpeg = b""
        self._viewers = 0
        self._last_viewer = time.monotonic()
        self._task: asyncio.Task | None = None

    @property
    def viewers(self) -> int:
        return self._viewers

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
        interval = 1.0 / WEBVIEW_MAX_FPS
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
        self._sock: socket.socket | None = None
        self._runner: web.AppRunner | None = None
        self._start_lock = asyncio.Lock()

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

    async def start(self) -> None:
        async with self._start_lock:
            if self._runner or not self._sock:
                return
            app = web.Application()
            app.add_routes([
                web.get("/view/{device}/{camera}", self._view),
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
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        if self._sock:
            self._sock.close()
            self._sock = None

    def _authorized(self, request: web.Request, device: "CCTVDevice") -> bool:
        expected = device.webview_token
        supplied = request.headers.get(WEBVIEW_TOKEN_HEADER) or request.query.get("t", "")
        return bool(expected) and hmac.compare_digest(expected.encode(), supplied.encode())

    def _lookup(self, request: web.Request) -> tuple["CCTVDevice", int]:
        device = self._devices.get(request.match_info["device"])
        try:
            index = int(request.match_info["camera"]) - 1
        except ValueError:
            raise web.HTTPNotFound() from None
        if device is None or not 0 <= index < len(device.camera_names):
            raise web.HTTPNotFound()
        if not self._authorized(request, device):
            raise web.HTTPForbidden()
        return device, index

    async def _beat(self, request: web.Request) -> web.Response:
        self._lookup(request)
        vid = request.query.get("vid", "")
        if vid:
            now = time.monotonic()
            self._beats[vid] = now
            if len(self._beats) > 64:
                cutoff = now - WEBVIEW_BEAT_TIMEOUT * 4
                self._beats = {k: v for k, v in self._beats.items() if v > cutoff}
        return web.Response(status=204)

    def _beat_lost(self, vid: str, joined: float) -> bool:
        return bool(vid) and time.monotonic() - self._beats.get(vid, joined) > WEBVIEW_BEAT_TIMEOUT

    async def _health(self, _request: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def _view(self, request: web.Request) -> web.Response:
        device, index = self._lookup(request)
        src = f"/stream/{device.identifier}/{index + 1}.mjpg?t={device.webview_token}"
        beat = f"/beat/{device.identifier}/{index + 1}?t={device.webview_token}"
        page = PAGE.format(title=escape(device.camera_names[index]), src=repr(src), beat=repr(beat),
                           beat_ms=WEBVIEW_BEAT_SECONDS * 1000)
        return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def _stream(self, request: web.Request) -> web.StreamResponse:
        device, index = self._lookup(request)
        key = (device.identifier, index)
        hub = self._hubs.get(key)
        if hub is None:
            hub = self._hubs[key] = FrameHub(device, index)
        if sum(h.viewers for h in self._hubs.values()) >= WEBVIEW_MAX_VIEWERS:
            raise web.HTTPServiceUnavailable()

        resp = web.StreamResponse(headers={
            "Content-Type": f"multipart/x-mixed-replace; boundary={BOUNDARY}",
            "Cache-Control": "no-store",
        })
        await resp.prepare(request)
        await hub.join()
        _LOG.info("[%s] Viewer joined camera %d (%d watching)", device.name, index + 1, hub.viewers)
        seq = 0
        vid = request.query.get("vid", "")
        joined = time.monotonic()
        try:
            while True:
                if self._beat_lost(vid, joined):
                    _LOG.info("[%s] Viewer of camera %d stopped responding", device.name, index + 1)
                    break
                try:
                    seq, jpeg = await asyncio.wait_for(hub.next_frame(seq), 5)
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
            _LOG.info("[%s] Viewer left camera %d (%d watching)", device.name, index + 1, hub.viewers)
        return resp
