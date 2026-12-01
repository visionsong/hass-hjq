"""Mock tests for the hass_hjq camera platform.

Runs without Home Assistant installed: every ``homeassistant.*`` module is
pre-injected into ``sys.modules`` as a MagicMock *before* the integration is
imported, so no ModuleNotFoundError can escape from the sandbox.
"""

import asyncio
import sys
import time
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


class ConfigEntryNotReady(Exception):
    """Real exception class so ``assertRaises`` can match it."""


sys.modules["homeassistant.exceptions"].ConfigEntryNotReady = ConfigEntryNotReady

# --------------------------------------------------------------------------
# 3. Import the code under test (integration package + camera platform).
# --------------------------------------------------------------------------
sys.path.insert(0, ".")

from custom_components.hass_hjq import camera as camera_module  # noqa: E402
from custom_components.hass_hjq.camera import HeJiaQinCamera  # noqa: E402
from custom_components.hass_hjq.hjqapi import (  # noqa: E402
    AUTH_REFRESH_INTERVAL,
    HJQApi,
    HJQAuthError,
)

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

    async def _async_reauth():
        # A complete re-login drops every cached credential, not just auth.
        api.hjq_token = None
        api.pass_id = None
        api.auth = None
        api.auth = "video-auth-token-refreshed"
        api.hjq_token = "hjq-token-2"
        return api.auth

    api.get_video_auth = AsyncMock(side_effect=_get_video_auth)
    api.async_reauth = AsyncMock(side_effect=_async_reauth)
    api.get_camera_info = AsyncMock(return_value=None)
    api.get_device_info = AsyncMock(return_value=DEV_INFO)
    api.get_live_addr = AsyncMock(return_value="http://fake-stream.m3u8")
    api.keep_live_addr = AsyncMock(return_value=None)
    for key, value in overrides.items():
        setattr(api, key, value)
    return api


class SetupEntryTests(unittest.IsolatedAsyncioTestCase):
    """Scenario (a): the device list API may return None."""

    async def test_none_camera_list_raises_not_ready(self):
        """A failed list call must fail setup so HA retries with backoff.

        Previously the integration silently registered zero entities, which in
        the UI looks like "the integration installed but no cameras appear".
        """
        api = _fake_api()  # get_camera_info -> None
        hass = MagicMock(name="hass")
        hass.data = {"hass_hjq": {"entry-1": api}}
        entry = MagicMock(name="entry")
        entry.entry_id = "entry-1"
        added = []

        def _add_entities(entities):
            added.extend(entities)

        with self.assertRaises(ConfigEntryNotReady):
            await camera_module.async_setup_entry(hass, entry, _add_entities)

        # setup must not assume a pre-fetched token: get_camera_info owns the
        # login/refresh cycle now, so only the list call is required here.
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
        # A complete re-login is required, not just dropping api.auth.
        api.async_reauth.assert_awaited_once()
        self.assertEqual(api.auth, "video-auth-token-refreshed")

    async def test_401_detected_from_plain_exception_message(self):
        api = _fake_api()
        api.get_live_addr = AsyncMock(
            side_effect=[RuntimeError("HTTP 401 Unauthorized"), "http://fake-stream.m3u8"]
        )
        cam = HeJiaQinCamera(MagicMock(name="hass"), dict(CAMERA_ROW), DEV_INFO, api)

        self.assertEqual(await cam.stream_source(), "http://fake-stream.m3u8")
        api.async_reauth.assert_awaited_once()

    async def test_non_auth_error_is_not_retried(self):
        api = _fake_api()
        api.get_live_addr = AsyncMock(side_effect=RuntimeError("connection reset"))
        cam = HeJiaQinCamera(MagicMock(name="hass"), dict(CAMERA_ROW), DEV_INFO, api)

        with self.assertRaises(RuntimeError):
            await cam.stream_source()
        api.async_reauth.assert_not_awaited()
        self.assertEqual(api.get_live_addr.await_count, 1)

    async def test_second_401_propagates(self):
        api = _fake_api()
        api.get_live_addr = AsyncMock(
            side_effect=HJQAuthError("getLiveAddress unauthorized")
        )
        cam = HeJiaQinCamera(MagicMock(name="hass"), dict(CAMERA_ROW), DEV_INFO, api)

        with self.assertRaises(HJQAuthError):
            await cam.stream_source()
        # Exactly one retry, never an unbounded recursion.
        self.assertEqual(api.get_live_addr.await_count, 2)
        api.async_reauth.assert_awaited_once()

    async def test_401_also_renews_the_camera_jwtoken(self):
        """The per camera jwtoken expires too; it must be re-fetched."""
        api = _fake_api()
        fresh = dict(CAMERA_ROW, jwtoken="fake-jwt-renewed")
        api.get_camera_info = AsyncMock(return_value=[fresh])
        api.get_live_addr = AsyncMock(
            side_effect=[HJQAuthError("expired"), "http://fake-stream.m3u8"]
        )
        cam = HeJiaQinCamera(MagicMock(name="hass"), dict(CAMERA_ROW), DEV_INFO, api)

        await cam.stream_source()

        self.assertEqual(cam._camera["jwtoken"], "fake-jwt-renewed")
        api.get_camera_info.assert_awaited_once()
        self.assertEqual(
            api.get_live_addr.await_args_list[-1].args[1], "fake-jwt-renewed"
        )


def _fake_response(status, payload, headers=None):
    resp = MagicMock(name="ClientResponse")
    resp.status = status
    resp.text = AsyncMock(return_value=str(payload))
    resp.json = AsyncMock(return_value=payload)
    resp.headers = headers or {}
    resp.cookies = None
    return resp


class _FakeUpstream:
    """Tiny scripted HTTP upstream: one queue of responses per URL fragment."""

    def __init__(self, routes):
        self.routes = {key: list(value) for key, value in routes.items()}
        self.calls = []

    def _match(self, method, url):
        for fragment, queue in self.routes.items():
            if fragment in url:
                self.calls.append((method, fragment))
                if len(queue) > 1:
                    return queue.pop(0)
                return queue[0]
        raise AssertionError(f"unexpected request: {method} {url}")

    def session(self):
        upstream = self

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, **kwargs):
                return upstream._match("GET", url)

            async def post(self, url, **kwargs):
                return upstream._match("POST", url)

        return _Session()


def _login_ok(token, pass_id="pid-1"):
    return _fake_response(
        200,
        {"code": "1000000", "data": {"passId": pass_id}},
        headers={"Set-Cookie": f"SESSION={token}; Path=/"},
    )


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


class ApiKeyRegressionTests(unittest.IsolatedAsyncioTestCase):
    """Regressions for the credential layers that used to die silently."""

    def setUp(self):
        HJQApi._instance = None

    def _patch(self, upstream):
        return patch(
            "aiohttp.ClientSession", side_effect=lambda **kw: upstream.session()
        )

    async def test_expired_list_response_triggers_relogin(self):
        """The old code returned None before it ever checked ``msg``.

        An expired response carries no ``data`` key, so the
        ``USER_TOKEN_OUTOFDATE`` branch was unreachable and the integration
        registered zero camera entities.
        """
        upstream = _FakeUpstream(
            {
                "passwdLogin": [
                    _login_ok("hjq-old", "pid-1"),
                    _login_ok("hjq-new", "pid-1"),
                ],
                "loginByHJQToken": [
                    _fake_response(200, {"data": {"token": "auth-old"}}),
                    _fake_response(200, {"data": {"token": "auth-new"}}),
                ],
                "bind/queryList": [
                    _fake_response(200, {"code": 401, "msg": "USER_TOKEN_OUTOFDATE"}),
                    _fake_response(200, {"code": 200, "data": [dict(CAMERA_ROW)]}),
                ],
            }
        )
        api = HJQApi("13800000000", "secret")

        with self._patch(upstream):
            cameras = await api.get_camera_info()

        self.assertEqual([c["mac_id"] for c in cameras], ["mac-001"])
        self.assertEqual(api.auth, "auth-new")
        # Only the video token was stale, so the still valid session cookie is
        # reused instead of triggering a throttled password login.
        self.assertEqual(api.hjq_token, "hjq-old")
        self.assertEqual(upstream.calls.count(("POST", "passwdLogin")), 1)

    async def test_expired_response_without_data_is_not_mistaken_for_success(self):
        """``msg`` must be inspected even when ``code`` looks healthy."""
        upstream = _FakeUpstream(
            {
                "passwdLogin": [
                    _login_ok("hjq-old", "pid-1"),
                    _login_ok("hjq-new", "pid-1"),
                ],
                "loginByHJQToken": [
                    _fake_response(200, {"data": {"token": "auth-old"}}),
                    _fake_response(200, {"data": {"token": "auth-new"}}),
                ],
                "bind/queryList": [
                    _fake_response(200, {"code": 200, "msg": "USER_TOKEN_OUTOFDATE"}),
                    _fake_response(200, {"code": 200, "data": [dict(CAMERA_ROW)]}),
                ],
            }
        )
        api = HJQApi("13800000000", "secret")

        with self._patch(upstream):
            cameras = await api.get_camera_info()

        self.assertIsNotNone(cameras)
        self.assertEqual(api.auth, "auth-new")

    async def test_relogin_is_attempted_only_once(self):
        """An endlessly rejected token must not recurse forever."""
        upstream = _FakeUpstream(
            {
                "passwdLogin": [_login_ok("hjq-old", "pid-1")],
                "loginByHJQToken": [_fake_response(200, {"data": {"token": "auth-old"}})],
                "bind/queryList": [
                    _fake_response(200, {"code": 401, "msg": "USER_TOKEN_OUTOFDATE"})
                ],
            }
        )
        api = HJQApi("13800000000", "secret")

        with self._patch(upstream):
            with self.assertRaises(HJQAuthError):
                await api.get_camera_info()

        list_calls = [c for c in upstream.calls if c[1] == "bind/queryList"]
        self.assertEqual(len(list_calls), 2)  # original + exactly one retry

    async def test_get_api_key_actually_returns_the_key(self):
        """``get_api_key`` used to send the request and fall off the end."""
        upstream = _FakeUpstream(
            {
                "passwdLogin": [_login_ok("hjq-token", "pid-1")],
                "loginByApp": [
                    _fake_response(200, {"resultCode": 0, "key": "REAL-API-KEY"})
                ],
            }
        )
        api = HJQApi("13800000000", "secret")

        with self._patch(upstream):
            self.assertEqual(await api.get_api_key(), "REAL-API-KEY")

    async def test_device_info_returns_none_instead_of_keyerror(self):
        """``get_device_info`` used to index ``["data"]`` directly."""
        upstream = _FakeUpstream(
            {
                "passwdLogin": [_login_ok("hjq-old")],
                "loginByHJQToken": [_fake_response(200, {"data": {"token": "a"}})],
                "fullInfo": [_fake_response(200, {"code": 500, "msg": "boom"})],
            }
        )
        api = HJQApi("13800000000", "secret")

        with self._patch(upstream):
            self.assertIsNone(
                await api.get_device_info("https://base.example.com", "jwt", "mac-001")
            )

    async def test_live_expire_is_initialised(self):
        """Camera code reads ``api.live_expire`` before any success."""
        self.assertEqual(HJQApi("13800000000", "secret").live_expire, 0)

    async def test_auth_is_refreshed_proactively_before_it_expires(self):
        """A token past its soft TTL is renewed without waiting for a 401."""
        api = HJQApi("13800000000", "secret")
        api.auth = "still-valid"
        api._auth_issued_at = time.time()
        self.assertFalse(api._auth_needs_refresh())

        api._auth_issued_at = time.time() - AUTH_REFRESH_INTERVAL - 1
        self.assertTrue(api._auth_needs_refresh())

        api.auth = None
        self.assertTrue(api._auth_needs_refresh())

    async def test_new_credentials_reset_the_singleton(self):
        """Changing the password used to be silently ignored."""
        first = HJQApi("13800000000", "old-password")
        first.hjq_token = "stale"
        first.pass_id = "stale"
        first.auth = "stale"

        second = HJQApi("13800000001", "new-password")

        self.assertIs(first, second)  # still a singleton
        self.assertEqual(second.tel, "13800000001")
        self.assertEqual(second.pwd, "new-password")
        self.assertIsNone(second.hjq_token)
        self.assertIsNone(second.auth)


class StartupThrottleTests(unittest.IsolatedAsyncioTestCase):
    """Cold start must not log in with the password a second time.

    The config flow already performs a ``passwdLogin``.  Home Assistant then
    starts the platform a second later; logging in with the password again at
    that point is rejected upstream with ``1000001 请求过于频繁``, which left
    ``auth`` empty, made ``queryList`` fail and registered *no* camera
    entities at all -- the "installed but no cameras" regression.
    """

    def setUp(self):
        HJQApi._instance = None

    def _patch(self, upstream):
        return patch(
            "aiohttp.ClientSession", side_effect=lambda **kw: upstream.session()
        )

    async def test_startup_reuses_session_instead_of_relogging(self):
        upstream = _FakeUpstream(
            {
                # Only ONE password login is scripted: a second attempt would
                # raise from the fake upstream instead of returning a response.
                "passwdLogin": [_login_ok("hjq-from-config-flow", "pid-1")],
                "loginByHJQToken": [
                    _fake_response(200, {"data": {"token": "auth-video"}}),
                ],
                "bind/queryList": [
                    _fake_response(200, {"code": 200, "data": [dict(CAMERA_ROW)]}),
                ],
            }
        )
        api = HJQApi("13800000000", "secret")

        with self._patch(upstream):
            # 1. config flow
            token, pass_id = await api.get_hjqtoken_passid()
            self.assertEqual(token, "hjq-from-config-flow")
            # 2. startup: the light renew must reuse the session cookie
            await api.async_reauth()
            cameras = await api.get_camera_info()

        self.assertEqual(upstream.calls.count(("POST", "passwdLogin")), 1)
        self.assertEqual(api.hjq_token, "hjq-from-config-flow")
        self.assertIsNotNone(cameras)
        self.assertEqual(len(cameras), 1)

    async def test_full_reauth_still_recovers_from_a_dead_session(self):
        """A genuinely dead session cookie must still escalate to a login."""
        upstream = _FakeUpstream(
            {
                "passwdLogin": [
                    _login_ok("hjq-old", "pid-1"),
                    _login_ok("hjq-new", "pid-1"),
                ],
                "loginByHJQToken": [
                    # Session cookie is dead: exchange fails.
                    _fake_response(200, {"code": 401, "msg": "USER_TOKEN_OUTOFDATE"}),
                    _fake_response(200, {"data": {"token": "auth-after-login"}}),
                ],
                "bind/queryList": [
                    _fake_response(200, {"code": 200, "data": [dict(CAMERA_ROW)]}),
                ],
            }
        )
        api = HJQApi("13800000000", "secret")

        with self._patch(upstream):
            await api.get_hjqtoken_passid()
            auth = await api.async_reauth()
            cameras = await api.get_camera_info()

        self.assertEqual(auth, "auth-after-login")
        self.assertEqual(api.hjq_token, "hjq-new")
        self.assertEqual(upstream.calls.count(("POST", "passwdLogin")), 2)
        self.assertIsNotNone(cameras)


if __name__ == "__main__":
    unittest.main(verbosity=2)
