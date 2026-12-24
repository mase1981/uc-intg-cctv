"""
Persistent RTSP keyframe reader for the live camera web views.

One RTSP connection stays open while a camera is watched. Only key frames are
decoded (a clean picture, and far less work than decoding every frame of an
H.265 stream), and the reader waits at least twice as long as the last frame
took to decode, so a heavy camera can never use more than about a third of a core.
With decode_all every frame is decoded, so the cost follows the camera's frame rate.

:copyright: (c) 2026 by Meir Miyara.
:license: MPL-2.0, see LICENSE for more details.
"""

import io
import logging
import os
import threading
import time
from collections.abc import Callable

import av

from uc_intg_cctv.const import (
    WEBVIEW_FRAME_WIDTH,
    WEBVIEW_JPEG_QUALITY,
    WEBVIEW_MAX_FPS,
)

_LOG = logging.getLogger(__name__)

RTSP_SOCKET_TIMEOUT_US = 5_000_000
DUTY_FACTOR = 1.0
DECODER_NICE = 15


def lower_priority() -> None:
    """Let the Remote's UI and the driver's event loop win over video decoding."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), DECODER_NICE)
    except (AttributeError, OSError):
        pass


def read_keyframes(
    rtsp_url: str,
    camera_id: int,
    on_frame: Callable[[bytes], None],
    stop: threading.Event,
    max_fps: float = WEBVIEW_MAX_FPS,
    decode_all: bool = False,
) -> int:
    """Deliver JPEG frames to on_frame until stopped or the stream ends.

    By default only key frames are decoded. With decode_all every frame is decoded
    (needed for a smooth picture) and a frame is encoded whenever the duty cycle allows.

    Blocking: run it in a worker thread. Returns the number of frames delivered.
    """
    container = None
    delivered = 0
    ready_at = 0.0
    lower_priority()
    opened_at = time.monotonic()
    try:
        container = av.open(
            rtsp_url,
            options={"rtsp_transport": "tcp", "timeout": str(RTSP_SOCKET_TIMEOUT_US)},
            timeout=RTSP_SOCKET_TIMEOUT_US / 1_000_000,
        )
        stream = container.streams.video[0]
        context = stream.codec_context
        connected = time.monotonic()
        context.thread_type = "AUTO"
        context.thread_count = 0 if decode_all else 1
        for packet in container.demux(stream):
            if stop.is_set():
                break
            started = time.monotonic()
            if not decode_all:
                # "ALL" discards the packet without decoding while the duty-cycle wait runs.
                context.skip_frame = "NONKEY" if started >= ready_at else "ALL"
            for frame in packet.decode():
                if decode_all and started < ready_at:
                    break
                scale = min(WEBVIEW_FRAME_WIDTH / frame.width, 1.0)
                image = frame.to_image(
                    width=max(1, round(frame.width * scale)),
                    height=max(1, round(frame.height * scale)),
                )
                buf = io.BytesIO()
                image.save(buf, format="JPEG", quality=WEBVIEW_JPEG_QUALITY)
                on_frame(buf.getvalue())
                delivered += 1
                took = time.monotonic() - started
                if delivered <= 3:
                    _LOG.debug(
                        "RTSP live camera %d frame %d: connect %.1fs, first frame at %.1fs, decode+encode %.1fs (%dx%d)",
                        camera_id, delivered, connected - opened_at, time.monotonic() - opened_at, took,
                        frame.width, frame.height,
                    )
                ready_at = time.monotonic() + max(1.0 / max_fps, took * DUTY_FACTOR)
                break
    except Exception as err:  # pylint: disable=broad-exception-caught
        _LOG.debug("RTSP key frame reader for camera %d ended: %s", camera_id, err)
    finally:
        if container:
            container.close()
    return delivered
