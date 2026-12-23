"""
Live camera web view entities (Remote firmware 2.14.0+).

One "Cameras" viewer to cycle through every camera, plus one fixed-camera view per camera
for activity widgets. Both open the same viewer app served by the stream server.

:copyright: (c) 2026 by Meir Miyara.
:license: MPL-2.0, see LICENSE for more details.
"""

import logging

from ucapi import webview
from ucapi_framework import WebViewEntity

from uc_intg_cctv.config import CCTVConfig
from uc_intg_cctv.const import WEBVIEW_TOKEN_HEADER
from uc_intg_cctv.device import CCTVDevice
from uc_intg_cctv.stream import StreamServer

_LOG = logging.getLogger(__name__)


BUTTONS = {
    "DPAD_UP": {"action": "key", "key": "ArrowUp"},
    "DPAD_DOWN": {"action": "key", "key": "ArrowDown"},
    "DPAD_LEFT": {"action": "key", "key": "ArrowLeft"},
    "DPAD_RIGHT": {"action": "key", "key": "ArrowRight"},
    "DPAD_MIDDLE": {"action": "key", "key": "Enter"},
    "PLAY": {"action": "key", "key": "MediaPlayPause"},
    "PREV": {"action": "key", "key": "MediaTrackPrevious"},
    "NEXT": {"action": "key", "key": "MediaTrackNext"},
    "VOLUME_UP": {"action": "pass"},
    "VOLUME_DOWN": {"action": "pass"},
    "BACK": {"action": "function", "function": "close"},
}


def _options(device_config: CCTVConfig, url: str) -> dict:
    return {
        webview.Options.URL: url,
        webview.Options.AUTH: {
            "type": webview.AuthType.HEADER,
            "header_name": WEBVIEW_TOKEN_HEADER,
            "header_value": device_config.webview_token,
        },
        webview.Options.BACKGROUND_COLOR: "#0a0c0f",
        webview.Options.USER_AGENT: webview.UserAgent.MOBILE,
        webview.Options.RELOAD_INTERVAL: 0,
        webview.Options.SHOW_NAVIGATION: False,
        webview.Options.DEVICE_API: True,
        webview.Options.BUTTONS: BUTTONS,
    }


def create_webviews(device_config: CCTVConfig, device: CCTVDevice) -> list[WebViewEntity]:
    """The cameras viewer and one fixed view per camera; nothing unless live views are on."""
    if not device_config.use_webview or not device_config.webview_token:
        return []

    try:
        port = StreamServer.instance().reserve(device_config.webview_host, device_config.webview_port)
    except OSError as err:
        _LOG.error("Live camera views disabled: %s", err)
        return []

    base = f"http://{device_config.webview_host}:{port}/app/{device_config.identifier}"
    entities = []
    if len(device.camera_names) > 1:
        entities.append(WebViewEntity(
            f"webview.{device_config.identifier}.cameras",
            f"{device_config.name} Cameras",
            options=_options(device_config, base),
            icon="uc:camera-cctv",
        ))
    for number, camera_name in enumerate(device.camera_names, start=1):
        entities.append(WebViewEntity(
            f"webview.{device_config.identifier}.camera_{number}",
            f"{device_config.name} {camera_name} Live",
            options=_options(device_config, f"{base}?cam={number}&solo=1"),
            icon="uc:camera",
        ))
    return entities
