"""Mock tests for the hass_hjq camera platform.

Runs without Home Assistant installed: every ``homeassistant.*`` module is
pre-injected into ``sys.modules`` as a MagicMock *before* the integration is
imported, so no ModuleNotFoundError can escape from the sandbox.
"""

import asyncio
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# --------------------------------------------------------------------------
# 1. Pre-seed sys.modules with MagicMock stand-ins for Home Assistant.
# --------------------------------------------------------------------------
_HA_MODULES = [
    "homeassistant",
    "homeassistant.components",
    "homeassistant.components.camera",
    "homeassistant.components.ffmpeg",
    "homeassistant.components.stream",
    "homeassistant.config_entries",
    "homeassistant.const",
    "homeassistant.core",
    "homeassistant.helpers",
    "homeassistant.helpers.entity",
    "homeassistant.helpers.entity_platform",
    "homeassistant.helpers.config_validation",
    "homeassistant.exceptions",
    "haffmpeg",
    "haffmpeg.tools",
    "httpx",
]

for _name in _HA_MODULES:
    _mod = MagicMock(name=_name)
    _mod.__path__ = []          # make it look like a package
    _mod.__spec__ = None        # not importable via finders
    sys.modules[_name] = _mod


def _wire(parent_name, child_name):
    """Attach module ``child_name`` as an attribute of ``parent_name``."""
    parent = sys.modules[parent_name]
    setattr(parent, child_name, sys.modules[f"{parent_name}.{child_name}"])
    return sys.modules[f"{parent_name}.{child_name}"]


_wire("homeassistant", "components")
_wire("homeassistant", "config_entries")
_wire("homeassistant", "const")
_wire("homeassistant", "core")
_wire("homeassistant", "helpers")
_wire("homeassistant.helpers", "entity")
_wire("homeassistant.helpers", "entity_platform")
_wire("homeassistant.helpers", "config_validation")
_wire("homeassistant.components", "camera")
_wire("homeassistant.components", "ffmpeg")
_wire("homeassistant.components", "stream")
_wire("haffmpeg", "tools")

import enum  # noqa: E402


# --------------------------------------------------------------------------
# 2. Replace the few symbols that must be *real* objects, not MagicMocks.
# --------------------------------------------------------------------------
class _FakeCamera:
    """Minimal stand-in for homeassistant.components.camera.Camera."""

    def __init__(self, *args, **kwargs):
        self.hass = None
        self.entity_id = None
        self.stream = None
        self._attr_available = True

    async def async_create_stream(self):
        stream = MagicMock(name="Stream")
        stream.update_source = MagicMock()
        return stream

    async def async_internal_added_to_hass(self):
        return None


class _CameraEntityFeature(enum.IntFlag):
    ON_OFF = 1
    STREAM = 2


_camera_mod = sys.modules["homeassistant.components.camera"]
_camera_mod.Camera = _FakeCamera
_camera_mod.CameraEntityFeature = _CameraEntityFeature

sys.modules["homeassistant.components.ffmpeg"].async_get_image = AsyncMock(
    name="async_get_image"
)
sys.modules["homeassistant.components.stream"].Stream = type("Stream", (), {})
sys.modules["haffmpeg.tools"].IMAGE_JPEG = "jpeg"
sys.modules["homeassistant.core"].HomeAssistant = type("HomeAssistant", (), {})
sys.modules["homeassistant.config_entries"].ConfigEntry = type(
    "ConfigEntry", (), {}
)
sys.modules["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object
sys.modules["homeassistant.helpers.entity"].DeviceInfo = MagicMock(name="DeviceInfo")
sys.modules["homeassistant.const"].CONF_USERNAME = "username"
sys.modules["homeassistant.const"].CONF_PASSWORD = "password"
sys.modules["homeassistant.helpers.config_validation"].config_entry_only_config_schema = (
    lambda domain: {}
)

# --------------------------------------------------------------------------
# 3. Import the code under test (integration package + camera platform).
# --------------------------------------------------------------------------
sys.path.insert(0, ".")

from custom_components.hass_hjq import camera as camera_module  # noqa: E402
from custom_components.hass_hjq.camera import HeJiaQinCamera  # noqa: E402
from custom_components.hass_hjq.hjqapi import HJQApi, HJQAuthError  # noqa: E402

CAMERA_ROW = {
    "mac_id": "mac-001",
    "mac_name": "客厅摄像头",
    "baseUrl": "https://fake-base.example.com",
    "jwtoken": "fake-jwt",
}
DEV_INFO = {
    "mac_model": "HJQ-Cam",
    "firmware_model": "1.0.0",
    "ip_address": "192.168.1.10",
    "mac_addr": "AA:BB:CC:DD:EE:FF",
}


def _fake_api(**overrides):
    api = MagicMock(name="HJQApi")
    api.auth = "video-auth-token"
    api.hjq_token = "hjq-token"
    api.pass_id = "pass-id"
    api.live_expire = 0
    async def _get_video_auth():
        api.auth = "video-auth-token-refreshed"
        return api.auth

    api.get_video_auth = AsyncMock(side_effect=_get_video_auth)
    api.get_camera_info = AsyncMock(return_value=None)
    api.get_device_info = AsyncMock(return_value=DEV_INFO)
    api.get_live_addr = AsyncMock(return_value="http://fake-stream.m3u8")
    api.keep_live_addr = AsyncMock(return_value=None)
    for key, value in overrides.items():
        setattr(api, key, value)
    return api


class SetupEntryTests(unittest.IsolatedAsyncioTestCase):
    """Scenario (a): the device list API may return None."""

    async def test_none_camera_list_does_not_raise_typeerror(self):
        api = _fake_api()  # get_camera_info -> None
        hass = MagicMock(name="hass")
        hass.data = {"hass_hjq": {"entry-1": api}}
        entry = MagicMock(name="entry")
        entry.entry_id = "entry-1"
        added = []

        def _add_entities(entities):
            added.extend(entities)

        await camera_module.async_setup_entry(hass, entry, _add_entities)

        api.get_video_auth.assert_awaited_once()
        api.get_camera_info.assert_awaited_once()
        self.assertEqual(added, [])
        api.get_device_info.assert_not_awaited()

    async def test_populated_camera_list_still_creates_entities(self):
        api = _fake_api(
            get_camera_info=AsyncMock(
                return_value=[
                    dict(CAMERA_ROW),
                    dict(CAMERA_ROW, mac_id="mac-002", mac_name="卧室摄像头"),
                ]
            )
        )
        hass = MagicMock(name="hass")
        hass.data = {"hass_hjq": {"entry-1": api}}
        entry = MagicMock(name="entry")
        entry.entry_id = "entry-1"
        added = []

        def _add_entities(entities):
            added.extend(entities)

        await camera_module.async_setup_entry(hass, entry, _add_entities)

        self.assertEqual(len(added), 2)
        self.assertEqual(
            [e.unique_id for e in added], ["mac-001", "mac-002"]
        )


class StreamSourceTests(unittest.IsolatedAsyncioTestCase):
    """Scenario (b): the m3u8 address returned by the stream API is parsed."""

    async def test_live_addr_is_exposed_as_stream_source(self):
        api = _fake_api()
        cam = HeJiaQinCamera(MagicMock(name="hass"), dict(CAMERA_ROW), DEV_INFO, api)

        source = await cam.stream_source()

        self.assertEqual(source, "http://fake-stream.m3u8")
        api.get_live_addr.assert_awaited_once_with(
            CAMERA_ROW["baseUrl"], CAMERA_ROW["jwtoken"], CAMERA_ROW["mac_id"]
        )
        # second call must hit the cache, not the API
        self.assertEqual(await cam.stream_source(), "http://fake-stream.m3u8")
        api.get_live_addr.assert_awaited_once()

    async def test_cached_address_is_refreshed_when_expired(self):
        api = _fake_api()
        cam = HeJiaQinCamera(MagicMock(name="hass"), dict(CAMERA_ROW), DEV_INFO, api)
        await cam.stream_source()
        cam._stream_expire = 0  # force expiry

        api.get_live_addr = AsyncMock(return_value="http://fake-stream-2.m3u8")
        self.assertEqual(await cam.stream_source(), "http://fake-stream-2.m3u8")
        api.get_live_addr.assert_awaited_once()

    async def test_api_returning_none_yields_none(self):
        api = _fake_api(get_live_addr=AsyncMock(return_value=None))
        cam = HeJiaQinCamera(MagicMock(name="hass"), dict(CAMERA_ROW), DEV_INFO, api)

        self.assertIsNone(await cam.stream_source())


class ReauthOn401Tests(unittest.IsolatedAsyncioTestCase):
    """Scenario (c): a 401 must trigger a token refresh / re-login."""

    async def test_camera_retries_after_401_and_relogs(self):
        api = _fake_api()
        api.get_live_addr = AsyncMock(
            side_effect=[
                HJQAuthError("getLiveAddress unauthorized"),
                "http://fake-stream.m3u8",
            ]
        )
        cam = HeJiaQinCamera(MagicMock(name="hass"), dict(CAMERA_ROW), DEV_INFO, api)

        source = await cam.stream_source()

        self.assertEqual(source, "http://fake-stream.m3u8")
        self.assertEqual(api.get_live_addr.await_count, 2)
        api.get_video_auth.assert_awaited_once()
        self.assertEqual(api.auth, "video-auth-token-refreshed")

    async def test_401_detected_from_plain_exception_message(self):
        api = _fake_api()
        api.get_live_addr = AsyncMock(
            side_effect=[RuntimeError("HTTP 401 Unauthorized"), "http://fake-stream.m3u8"]
        )
        cam = HeJiaQinCamera(MagicMock(name="hass"), dict(CAMERA_ROW), DEV_INFO, api)

        self.assertEqual(await cam.stream_source(), "http://fake-stream.m3u8")
        api.get_video_auth.assert_awaited_once()

    async def test_non_auth_error_is_not_retried(self):
        api = _fake_api()
        api.get_live_addr = AsyncMock(side_effect=RuntimeError("connection reset"))
        cam = HeJiaQinCamera(MagicMock(name="hass"), dict(CAMERA_ROW), DEV_INFO, api)

        with self.assertRaises(RuntimeError):
            await cam.stream_source()
        api.get_video_auth.assert_not_awaited()
        self.assertEqual(api.get_live_addr.await_count, 1)

    async def test_second_401_propagates(self):
        api = _fake_api()
        api.get_live_addr = AsyncMock(
            side_effect=HJQAuthError("getLiveAddress unauthorized")
        )
        cam = HeJiaQinCamera(MagicMock(name="hass"), dict(CAMERA_ROW), DEV_INFO, api)

        with self.assertRaises(HJQAuthError):
            await cam.stream_source()
        self.assertEqual(api.get_live_addr.await_count, 2)


def _fake_response(status, payload):
    resp = MagicMock(name="ClientResponse")
    resp.status = status
    resp.text = AsyncMock(return_value=str(payload))
    resp.json = AsyncMock(return_value=payload)
    resp.headers = {}
    return resp


class ApiLayer401Tests(unittest.IsolatedAsyncioTestCase):
    """The API layer itself must surface HTTP 401 as HJQAuthError."""

    async def test_http_401_raises_hjq_auth_error(self):
        api = HJQApi("13800000000", "secret")
        api.auth = "video-auth-token"
        ctx = MagicMock(name="session_ctx")
        ctx.__aenter__ = AsyncMock(return_value=MagicMock())
        ctx.__aexit__ = AsyncMock(return_value=False)
        client = ctx.__aenter__.return_value
        client.get = AsyncMock(return_value=_fake_response(401, {"code": 401}))

        with patch("aiohttp.ClientSession", return_value=ctx):
            with self.assertRaises(HJQAuthError) as raised:
                await api.get_live_addr("https://base.example.com", "jwt", "mac-001")

        self.assertEqual(raised.exception.status, 401)

    async def test_ok_response_returns_m3u8(self):
        api = HJQApi("13800000000", "secret")
        api.auth = "video-auth-token"
        ctx = MagicMock(name="session_ctx")
        ctx.__aenter__ = AsyncMock(return_value=MagicMock())
        ctx.__aexit__ = AsyncMock(return_value=False)
        client = ctx.__aenter__.return_value
        client.get = AsyncMock(
            return_value=_fake_response(
                200,
                {
                    "code": 200,
                    "data": {
                        "flv": "http://fake-stream.m3u8",
                        "liveFlvExpire": 4102444800,
                    },
                },
            )
        )

        with patch("aiohttp.ClientSession", return_value=ctx):
            self.assertEqual(
                await api.get_live_addr("https://base.example.com", "jwt", "mac-001"),
                "http://fake-stream.m3u8",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
