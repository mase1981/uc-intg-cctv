"""
Constants for the Security Camera integration.

:copyright: (c) 2026 by Meir Miyara.
:license: MPL-2.0, see LICENSE for more details.
"""

SOURCE_MANUAL = "manual"
SOURCE_SYNOLOGY = "synology"

DEFAULT_REFRESH_RATE = 6
MAX_IMAGE_SIZE_KB = 80
DISPLAY_WIDTH = 480
DISPLAY_HEIGHT = 480
MAX_CONSECUTIVE_FAILURES = 5

SYNOLOGY_AUTH_API = "/webapi/auth.cgi"
SYNOLOGY_ENTRY_API = "/webapi/entry.cgi"
SYNOLOGY_QUERY_API = "/webapi/query.cgi"
SYNOLOGY_DEFAULT_HTTP_PORT = 5000
SYNOLOGY_DEFAULT_HTTPS_PORT = 5001

SYNOLOGY_DEVICE_NAME = "UnfoldedCircle"
SYNOLOGY_AUTH_VERSION = 7
SYNOLOGY_AUTH_VERSION_FALLBACK = 6
SYNOLOGY_DEVICE_TOKEN_FLOOR = 6

# Surveillance Station error codes that mean the session is dead and a silent
# re-login should be attempted: 105 no-permission, 106 timeout, 107 duplicate
# login, 119 invalid session. NOT 400/401/402 - those are DSM login-response
# codes (or, inside the Surveillance API, parameter/execution errors such as
# GetSnapshot returning 401 for cameras that do not support it), so re-authing
# on them would trigger a needless re-login storm and DSM auto-block.
SYNOLOGY_REAUTH_CODES = frozenset({105, 106, 107, 119})
# Error codes that mean retrying is pointless (auto-block / locked account).
SYNOLOGY_TERMINAL_CODES = frozenset({407, 411})

CODEC_H264 = 3
CODEC_H265 = 6


WEBVIEW_DEFAULT_HOST = "127.0.0.1"
WEBVIEW_DEFAULT_PORT = 9421
WEBVIEW_MAX_FPS = 4
WEBVIEW_FRAME_WIDTH = 480
WEBVIEW_JPEG_QUALITY = 70
WEBVIEW_IDLE_SECONDS = 10
WEBVIEW_MAX_VIEWERS = 8
WEBVIEW_TOKEN_HEADER = "X-CCTV-Token"
WEBVIEW_BEAT_SECONDS = 5
WEBVIEW_BEAT_TIMEOUT = 15
WEBVIEW_THUMB_WIDTH = 240
WEBVIEW_THUMB_QUALITY = 60
WEBVIEW_THUMB_TTL = 60.0
WEBVIEW_THUMB_CONCURRENCY = 2
WEBVIEW_QUALITY_EFFICIENT = "efficient"
WEBVIEW_QUALITY_SMOOTH = "smooth"
WEBVIEW_PROFILES = {
    WEBVIEW_QUALITY_EFFICIENT: {"max_fps": 4, "decode_all": False},
    WEBVIEW_QUALITY_SMOOTH: {"max_fps": 10, "decode_all": True},
}
