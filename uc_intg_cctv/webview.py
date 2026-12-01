"""
Live camera web view entities (Remote firmware 2.14.0+).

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


def create_webviews(device_config: CCTVConfig, device: CCTVDevice) -> list[WebViewEntity]:
    """One live web view per camera; nothing unless the user turned live views on."""
    if not device_config.use_webview or not device_config.webview_token:
        return []

    try:
        port = StreamServer.instance().reserve(device_config.webview_host, device_config.webview_port)
    except OSError as err:
        _LOG.error("Live camera views disabled: %s", err)
        return []

    entities = []
    for number, camera_name in enumerate(device.camera_names, start=1):
        entities.append(WebViewEntity(
            f"webview.{device_config.identifier}.camera_{number}",
            f"{device_config.name} {camera_name} Live",
            options={
                webview.Options.URL: f"http://{device_config.webview_host}:{port}/view/{device_config.identifier}/{number}",
                webview.Options.AUTH: {
                    "type": webview.AuthType.HEADER,
                    "header_name": WEBVIEW_TOKEN_HEADER,
                    "header_value": device_config.webview_token,
                },
                webview.Options.BACKGROUND_COLOR: "#000000",
                webview.Options.USER_AGENT: webview.UserAgent.MOBILE,
                webview.Options.RELOAD_INTERVAL: 0,
                webview.Options.DEVICE_API: True,
            },
            icon="uc:camera",
        ))
    return entities
