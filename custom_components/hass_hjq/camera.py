"""Support for HeJiaQin Cameras."""

import asyncio
import logging
import time

import aiohttp
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.stream import Stream
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .hjqapi import HJQApi, HJQAuthError

_LOGGER = logging.getLogger(__name__)

#: How often the keep-alive loop wakes up.
KEEPALIVE_INTERVAL = 20


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
):
    """Set up HeJiaQin cameras."""
    hejiaqin_api: HJQApi = hass.data[DOMAIN][entry.entry_id]

    # 拿不到设备列表时必须让 config entry 失败，交给 HA 按退避重试；
    # 以前静默创建 0 个实体，界面上表现为“集成装上了但没有摄像头”。
    try:
        cameras = await hejiaqin_api.get_camera_info()
    except HJQAuthError as err:
        raise ConfigEntryNotReady(f"和家亲账号鉴权失败: {err}") from err
    except Exception as err:  # noqa: BLE001
        raise ConfigEntryNotReady(f"获取摄像头列表失败: {err}") from err

    if cameras is None:
        raise ConfigEntryNotReady("获取摄像头列表失败（响应异常），稍后重试")
    if not cameras:
        # 登录成功但名下确实没有绑定设备，属于正常情况，不要无限重试。
        _LOGGER.warning("该账号下没有已绑定的摄像头")

    entities = []
    for camera in cameras:
        try:
            dev_info = await hejiaqin_api.get_device_info(
                camera["baseUrl"], camera["jwtoken"], camera["mac_id"]
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(f"{camera.get('mac_name')} 获取设备信息失败: {err}")
            dev_info = None
        if not dev_info:
            # 设备详情拿不到时仍然登记实体，避免一条坏数据让整台摄像头消失
            dev_info = {}
        entities.append(HeJiaQinCamera(hass, camera, dev_info, hejiaqin_api))

    async_add_entities(entities)


class HeJiaQinCamera(Camera):
    """Representation of a HeJiaQin Camera."""

    _attr_is_streaming = True

    def __init__(self, hass, camera, dev_info, api):
        """Initialize the camera."""
        super().__init__()
        self.hass = hass
        self._camera = camera
        self._dev_info = dev_info or {}
        self._api: HJQApi = api
        self._name = camera["mac_name"]
        self._unique_id = camera["mac_id"]
        self._attr_available = True
        self._stream_source = None
        self._stream_expire = 0
        self._attr_supported_features = CameraEntityFeature.STREAM
        self._stop_task = False

    @property
    def name(self):
        """Return the name of this camera."""
        return self._name

    @property
    def unique_id(self):
        """Return a unique ID."""
        return self._unique_id

    @property
    def use_stream_for_stills(self):
        return True

    @property
    def device_info(self):
        """Return device info for this camera."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.unique_id)},
            name=self.name,
            manufacturer=self._dev_info.get("mac_model") or "HeJiaQin",
            model=self._dev_info.get("mac_model") or "HeJiaQin Camera",
            sw_version=self._dev_info.get("firmware_model"),
        )

    @property
    def extra_state_attributes(self):
        """Return the extra state attributes of the camera."""
        return {
            "ip_address": self._dev_info.get("ip_address"),
            "mac_address": self._dev_info.get("mac_addr"),
        }

    async def async_added_to_hass(self):
        """When entity is added to hass."""
        self.hass.async_create_task(self.keep_live_addr())

    async def async_will_remove_from_hass(self):
        """Stop the task when entity is removed."""
        _LOGGER.info(f"{self._camera['mac_name']} 实体被禁用或删除时停止保活任务")
        self._stop_task = True
        if self.stream:
            await self.stream.stop()
            self.stream = None

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a still image response from the camera."""
        source = await self.stream_source()
        if not source:
            return None

        # ``ffmpeg``/``haffmpeg`` are imported lazily on purpose.  A missing
        # ffmpeg binary or a missing ``ha-ffmpeg`` package must only cost us
        # the still image, never the whole camera platform: a module level
        # import here would make Home Assistant fail to load this platform
        # and the entity would silently never appear.
        try:
            from haffmpeg.tools import IMAGE_JPEG
            from homeassistant.components.ffmpeg import async_get_image
        except ImportError as err:
            _LOGGER.warning(
                "%s 无法获取截图，缺少 ffmpeg 支持：%s（直播流不受影响）",
                self._name,
                err,
            )
            return None

        return await async_get_image(
            self.hass,
            source,
            output_format=IMAGE_JPEG,
            width=width,
            height=height,
        )

    async def async_create_stream(self) -> Stream | None:
        """Create a Stream for stream_source."""
        _LOGGER.info(
            f"{self._camera['mac_name']} 开始获取直播流...... {self._stream_source}"
        )
        try:
            if self.stream:
                await self.stream.stop()
            self.stream = None
            self.stream = await super().async_create_stream()
            self.stream.dynamic_stream_settings.preload_stream = True
            return self.stream
        except Exception as e:  # noqa: BLE001
            _LOGGER.error(f"{self._camera['mac_name']} 打开直播流失败: {e}")
            return self.stream

    @staticmethod
    def _is_auth_error(err) -> bool:
        """Return True when the failure looks like an expired token."""
        if isinstance(err, HJQAuthError) or getattr(err, "status", None) == 401:
            return True
        return any(code in str(err) for code in ("401", "403"))

    async def _async_reauth(self):
        """Force a complete re-login, refreshing the session token as well.

        Clearing only ``api.auth`` was not enough: when the underlying session
        token had expired the re-login silently returned the same stale token.
        """
        return await self._api.async_reauth()

    async def _async_refresh_camera(self) -> bool:
        """Re-query the camera list so the per camera ``jwtoken`` is renewed."""
        try:
            cameras = await self._api.get_camera_info() or []
        except HJQAuthError as err:
            _LOGGER.warning(f"{self._name} 刷新摄像头列表鉴权失败: {err}")
            return False
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(f"{self._name} 刷新摄像头列表失败: {err}")
            return False

        for camera in cameras:
            if camera.get("mac_id") == self._camera.get("mac_id"):
                self._camera = camera
                try:
                    dev_info = await self._api.get_device_info(
                        camera["baseUrl"], camera["jwtoken"], camera["mac_id"]
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug(f"{self._name} 刷新设备信息失败: {err}")
                else:
                    if dev_info:
                        self._dev_info = dev_info
                return True

        _LOGGER.warning(f"{self._name} 已不在设备列表中")
        return False

    async def _async_get_live_addr(self):
        """Fetch a live address, re-logging in once if the token expired."""
        try:
            return await self._api.get_live_addr(
                self._camera["baseUrl"],
                self._camera["jwtoken"],
                self._camera["mac_id"],
            )
        except Exception as err:  # noqa: BLE001
            if not self._is_auth_error(err):
                raise
            _LOGGER.warning(f"{self._camera['mac_name']} 直播流鉴权失效，重新登录后重试")
            await self._async_reauth()
            # 摄像头自身的 jwtoken 也可能一起过期了，先换新再取地址
            await self._async_refresh_camera()
            return await self._api.get_live_addr(
                self._camera["baseUrl"],
                self._camera["jwtoken"],
                self._camera["mac_id"],
            )

    async def async_refresh_stream_source(self) -> str | None:
        """Fetch a fresh live address and remember when it expires."""
        addr = await self._async_get_live_addr()
        if not addr:
            _LOGGER.warning(f"{self._camera['mac_name']} 获取直播流失败")
            return None
        self._stream_source = addr
        self._stream_expire = self._api.live_expire or int(time.time()) + 3300
        _LOGGER.info(
            f"{self._camera['mac_name']} 获取到直播流"
            f"（{self._stream_expire - int(time.time())}s 后过期）"
        )
        _LOGGER.debug(f"{self._camera['mac_name']} 直播流地址：{addr}")
        return addr

    async def stream_source(self) -> str | None:
        # 地址只返回一次有效签名，1 小时后必定失效，提前 60 秒换新地址
        if not self._stream_source or time.time() >= self._stream_expire - 60:
            await self.async_refresh_stream_source()
        return self._stream_source

    async def async_update(self):
        return

    async def check_live_addr(self) -> bool:
        if not self._stream_source:
            return False
        timeout = aiohttp.ClientTimeout(total=3)
        code = 0
        async with aiohttp.ClientSession(timeout=timeout) as session:
            try:
                async with session.get(self._stream_source) as response:
                    code = response.status
            except Exception:  # noqa: BLE001
                code = 404
            return code == 200

    async def keep_live_addr(self):
        """Continuously keep the live address alive."""
        await asyncio.sleep(3)
        _LOGGER.info(f"{self._camera['mac_name']} 开始保活 {self._stream_source}")

        while not self._stop_task:
            if self.hass.is_stopping:
                _LOGGER.info(f"{self._camera['mac_name']} HA 正在停止，结束保活循环")
                break
            if self.entity_id is None or self.hass.states.get(self.entity_id) is None:
                _LOGGER.info(f"{self._camera['mac_name']} 已被删除，停止保活循环")
                break
            if not self._stream_source:
                _LOGGER.warning(f"{self._camera['mac_name']} 播放地址为空，重新获取...")
                try:
                    await self.async_refresh_stream_source()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(f"{self._camera['mac_name']} 获取播放地址失败: {err}")
                await asyncio.sleep(10)
                continue

            # 地址临近过期（1 小时后失效）或已不可用时换新地址
            if time.time() >= self._stream_expire - 120 or not await self.check_live_addr():
                _LOGGER.warning(
                    f"{self._camera['mac_name']} 播放地址即将过期或已失效，更新地址中..."
                )
                if not await self._async_refresh_camera():
                    await asyncio.sleep(20)
                    continue

                addr = None
                try:
                    addr = await self.async_refresh_stream_source()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(f"{self._camera['mac_name']} 更新播放地址失败: {err}")
                if addr and self.stream is not None:
                    self.stream.update_source(addr)
                    _LOGGER.info(f"{self._camera['mac_name']} 更新播放地址为: {addr}")

            # 调用 API 保持地址活跃状态
            try:
                await self._api.keep_live_addr(
                    self._camera["baseUrl"],
                    self._camera["jwtoken"],
                    self._camera["mac_id"],
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(f"{self._camera['mac_name']} 保活请求失败: {err}")

            _LOGGER.debug(f"{self._camera['mac_name']} 正在保活")
            await asyncio.sleep(KEEPALIVE_INTERVAL)
