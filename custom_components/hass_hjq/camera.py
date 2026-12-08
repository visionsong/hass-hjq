"""Support for HeJiaQin Cameras."""

import asyncio
import logging
import time

import aiohttp
from haffmpeg.tools import IMAGE_JPEG
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.ffmpeg import async_get_image
from homeassistant.components.stream import Stream
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .hjqapi import HJQAuthError, HJQApi

_LOGGER = logging.getLogger(__name__)

#: How often the keep-alive loop wakes up.
KEEPALIVE_INTERVAL = 20


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
):
    """Set up HeJiaQin cameras."""
    hejiaqin_api: HJQApi = hass.data[DOMAIN][entry.entry_id]
    await hejiaqin_api.get_video_auth()
    cameras = await hejiaqin_api.get_camera_info()
    # 拿不到设备列表时必须让 config entry 失败，交给 HA 按退避重试；
    # 静默创建 0 个实体在界面上表现为“集成装上了但没有摄像头”。
    if cameras is None:
        raise ConfigEntryNotReady("获取摄像头列表失败（响应异常），稍后重试")
    if not cameras:
        # 登录成功但名下确实没有绑定设备，属于正常情况，不要无限重试。
        _LOGGER.warning("该账号下没有已绑定的摄像头")
    entities = []
    for camera in cameras or []:
        dev_info = await hejiaqin_api.get_device_info(
            camera["baseUrl"], camera["jwtoken"], camera["mac_id"]
        )
        e = HeJiaQinCamera(hass, camera, dev_info, hejiaqin_api)
        entities.append(e)
    async_add_entities(entities)


class HeJiaQinCamera(Camera):
    """Representation of a HeJiaQin Camera."""

    _attr_is_streaming = True

    def __init__(self, hass, camera, dev_info, api):
        """Initialize the camera."""
        super().__init__()
        self.hass = hass
        self._camera = camera
        # ``get_device_info`` returns None when the cloud answers with an error
        # payload.  Keeping a dict here means a failed detail lookup can only
        # cost the device metadata, never the entity itself.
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
            "ip_address": self._dev_info.get("ip_address"),  # 自定义字段：设备的 IP 地址
            "mac_address": self._dev_info.get("mac_addr"),  # 设备的 MAC 地址
        }

    async def async_added_to_hass(self):
        """When entity is added to hass."""
        # 实体启用时启动保活任务
        self.hass.async_create_task(self.keep_live_addr())

    async def async_will_remove_from_hass(self):
        """Stop the task when entity is removed."""
        # 实体被禁用或删除时停止保活任务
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
        return await async_get_image(
            self.hass,
            source,
            output_format=IMAGE_JPEG,
            width=width,
            height=height,
        )

    async def async_create_stream(self) -> Stream | None:
        """
        Create a Stream for stream_source.
        Full name: homeassistant.components.camera.Camera.async_create_stream
        """
        _LOGGER.info(f"{self._camera['mac_name']} 开始获取直播流...... {self._stream_source}")
        try:
            if self.stream:
                await self.stream.stop()
            self.stream = None
            self.stream = await super().async_create_stream()
            self.stream.dynamic_stream_settings.preload_stream = True
            # if not await self.check_live_addr():
            #     await self.async_update()
            #     _LOGGER.info(f"视频地址已过期, 更新播放地址: {self._stream_source}")
            return self.stream
        except Exception as e:
            _LOGGER.error(f"Error opening stream for {self._name}: {e}")
            return self.stream

    @staticmethod
    def _is_auth_error(err) -> bool:
        """Return True when the failure looks like an expired auth token (401)."""
        return getattr(err, "status", None) == 401 or "401" in str(err)

    async def _async_reauth(self):
        """Force a complete re-login, refreshing the session token as well.

        Clearing only ``api.auth`` is not enough: when the underlying session
        token has expired too, a light refresh hands back the same dead
        credential.  ``HJQApi.async_reauth`` escalates to a password login
        only when that is actually needed, so ``passwdLogin`` is not rate
        limited on every expiry.
        """
        return await self._api.async_reauth()

    async def _async_refresh_camera(self) -> bool:
        """Re-query the camera list so the per camera ``jwtoken`` is renewed.

        ``AuthorizationToken`` and the per camera ``jwtoken`` expire on
        different schedules, so refreshing only the former still leaves every
        ``getLiveAddress`` call signed with a dead ``jwtoken``.
        """
        try:
            cameras = await self._api.get_camera_info() or []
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
        """Call the live address API, re-logging in once if auth expired."""
        try:
            return await self._api.get_live_addr(
                self._camera["baseUrl"],
                self._camera["jwtoken"],
                self._camera["mac_id"],
            )
        except Exception as err:  # noqa: BLE001
            if not self._is_auth_error(err):
                raise
            _LOGGER.warning(
                f"{self._camera['mac_name']} 直播流鉴权失效(401)，重新登录后重试"
            )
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
            f"{self._camera['mac_name']} 获取到直播流（{self._stream_expire - int(time.time())}s 后过期）"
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
            except Exception:
                code = 404
            return code == 200

    async def keep_live_addr(self):
        """Continuously keep the live address alive."""
        await asyncio.sleep(3)  # 初始等待时间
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
                    # 一次失败就把保活循环抛死，地址会一路躺到彻底过期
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
                    # 签名刷新失败不能让保活循环退出，否则摄像头就再也回不来了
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
