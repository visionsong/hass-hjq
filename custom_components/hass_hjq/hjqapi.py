"""HeJiaQin cloud API client.

The upstream service hands out several *short lived* credentials:

===============================  ==========================================
``hjq_token`` / ``pass_id``      session cookie from ``passwdLogin``
``API_KEY``                      ``hjq_token`` exchanged via ``loginByApp``
``auth``                         video ``AuthorizationToken`` (loginByHJQToken)
``jwtoken``                      per camera token from ``queryList``
live address signature           valid for roughly one hour
===============================  ==========================================

Historically only the live address was renewed.  Every other credential was
cached in memory forever, so a few hours after startup the integration went
silently dead and only a Home Assistant restart brought it back.

All requests now funnel through :meth:`HJQApi._async_send`, which

* refreshes the video token *before* it is likely to have expired,
* detects an expired token from the HTTP status, the ``code`` field or the
  ``msg`` text,
* performs a *complete* re-login (hjq_token + video auth) and retries once,
* never retries more than once per request, so no recursion is possible.
"""

import asyncio
import hashlib
import json
import logging
import threading
import time
import urllib.parse

import aiohttp

_LOGGER = logging.getLogger(__name__)

LOGIN_URL = "https://base.hjq.komect.com/base/user/passwdLogin"
VIDEO_LOGIN_URL = "https://video.komect.com/user/login/loginByHJQToken"
CAMERA_LIST_URL = "https://video.komect.com/camera/core/api/bind/queryList"
API_KEY_URL = (
    "https://andlink.komect.com/espapi/cloud/json/loginByApp?cloudName=CMCC&keyType=0"
)

VIDEO_SIGN_SECRET = "r8rw4d1kjwqgqqto9dwsq3ew0ip2np1b"
API_KEY_SUFFIX = ":010108:15"

#: Refresh the video token proactively after this many seconds.  The real TTL
#: is not published upstream, so this is deliberately conservative.
AUTH_REFRESH_INTERVAL = 6 * 3600

#: Fallback lifetime of a live address when the API omits ``liveFlvExpire``.
LIVE_ADDR_FALLBACK_TTL = 3300

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)

_TOKEN_ERROR_KEYWORDS = (
    "USER_TOKEN_OUTOFDATE",
    "TOKEN_OUTOFDATE",
    "TOKEN_INVALID",
    "TOKEN_EXPIRED",
    "NOT_LOGIN",
)
_OK_CODES = (None, 0, 200, "0", "200")


class HJQAuthError(Exception):
    """Raised when the upstream API rejects our credentials (HTTP 401)."""

    def __init__(self, message: str = "unauthorized", status: int = 401):
        super().__init__(message)
        self.status = status


class HJQApi:
    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super(HJQApi, cls).__new__(cls)
        return cls._instance

    def __init__(self, tel: str, pwd: str):
        if getattr(self, "initialized", False):
            # The singleton used to keep whatever account registered first,
            # silently ignoring new credentials (e.g. after a password change).
            if tel and pwd and (tel != self.tel or pwd != self.pwd):
                _LOGGER.warning("账号凭据已变更，重置全部鉴权缓存")
                self.tel = tel
                self.pwd = pwd
                self._clear_credentials()
            return

        self.tel = tel
        self.pwd = pwd
        self.hjq_token = None
        self.pass_id = None
        self.auth = None
        self.live_expire = 0
        self._auth_issued_at = 0.0
        self._last_renew_at = 0.0
        self._generation = 0
        self._renew_lock = None
        self._renew_loop = None
        self.initialized = True

    @property
    def _lock_for_renew(self) -> asyncio.Lock:
        """Return a renew lock bound to the *current* event loop.

        This object is a process wide singleton, so a lock created before a
        Home Assistant restart (or in a previous test loop) must not be reused:
        an ``asyncio.Lock`` is bound to the loop that first used it.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._renew_lock is None or self._renew_loop is not loop:
            self._renew_lock = asyncio.Lock()
            self._renew_loop = loop
        return self._renew_lock

    # ------------------------------------------------------------------
    # credential store
    # ------------------------------------------------------------------
    def _clear_credentials(self):
        """Drop every cached credential so the next call re-logs in."""
        self.hjq_token = None
        self.pass_id = None
        self.auth = None
        self.live_expire = 0
        self._auth_issued_at = 0.0

    def _auth_needs_refresh(self) -> bool:
        """True when there is no video token or it is getting old."""
        if not self.auth:
            return True
        return (time.time() - self._auth_issued_at) >= AUTH_REFRESH_INTERVAL

    # ------------------------------------------------------------------
    # low level HTTP
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_session_token(resp) -> str | None:
        """Pull the session cookie out of a ``Set-Cookie`` header."""
        raw = resp.headers.get("Set-Cookie")
        if raw:
            first = raw.split(";")[0]
            if "=" in first:
                _name, _, value = first.partition("=")
                value = value.strip()
                if value:
                    return value
        cookies = getattr(resp, "cookies", None)
        if cookies:
            try:
                for cookie in cookies.values():
                    if getattr(cookie, "value", None):
                        return cookie.value
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("无法读取 cookie jar: %s", err)
        return None

    @staticmethod
    async def _async_read_payload(resp):
        """Return ``(payload, status)`` without ever raising on bad JSON."""
        status = getattr(resp, "status", 0)
        payload = None
        try:
            payload = await resp.json(content_type=None)
        except Exception:  # noqa: BLE001
            try:
                text = await resp.text()
            except Exception:  # noqa: BLE001
                text = ""
            try:
                payload = json.loads(text)
            except Exception:  # noqa: BLE001
                payload = None
            if payload is None:
                _LOGGER.debug("响应不是 JSON (status=%s): %.200s", status, text)
        return payload, status

    @staticmethod
    def _payload_is_auth_error(payload, status: int) -> bool:
        """Detect an expired / rejected token from status, code or message."""
        if status in (401, 403):
            return True
        if not isinstance(payload, dict):
            return False
        code = payload.get("code")
        if code in (401, 403, "401", "403"):
            return True
        # Upstream reports an expired token as ``code: 200`` plus
        # ``msg: "USER_TOKEN_OUTOFDATE"``, so the message must still be
        # inspected even when the code looks healthy.  Only a bare generic
        # "token" mention is ignored, which is what kept real successes
        # (e.g. "获取token成功") from being treated as auth failures.
        msg = str(payload.get("msg") or payload.get("message") or "")
        upper = msg.upper()
        return any(keyword in upper for keyword in _TOKEN_ERROR_KEYWORDS)

    @staticmethod
    def _payload_ok(payload) -> bool:
        if not isinstance(payload, dict):
            return False
        return payload.get("code") in _OK_CODES

    # ------------------------------------------------------------------
    # login
    # ------------------------------------------------------------------
    async def get_hjqtoken_passid(self, force: bool = False):
        """Log in with the phone number / password and cache the session."""
        if self.hjq_token and self.pass_id and not force:
            return self.hjq_token, self.pass_id

        body = json.dumps(
            {
                "virtualAuthdata": self.get_md5(self.pwd),
                "authType": "10",
                "userAccount": self.tel,
                "authdata": self.get_sha1("fetion.com.cn:" + self.pwd),
            }
        )
        headers = {"Content-Type": "application/json"}

        try:
            async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as client:
                resp = await client.post(LOGIN_URL, data=body, headers=headers)
                token = self._extract_session_token(resp)
                payload, status = await self._async_read_payload(resp)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("%s 账号登录请求失败: %s", self.tel, err)
            self.hjq_token = None
            self.pass_id = None
            return None, None

        _LOGGER.debug("passwdLogin (status=%s): %s", status, payload)

        if not token:
            _LOGGER.error(
                "%s 登录失败：未返回会话 cookie (status=%s, payload=%s)",
                self.tel,
                status,
                payload,
            )
            return None, None

        code = payload.get("code") if isinstance(payload, dict) else None
        if str(code) != "1000000":
            _LOGGER.error(
                "%s 登录失败：%s",
                self.tel,
                (payload or {}).get("message") if isinstance(payload, dict) else payload,
            )
            return None, None

        pass_id = ((payload or {}).get("data") or {}).get("passId")
        if not pass_id:
            _LOGGER.error("%s 登录响应缺少 passId: %s", self.tel, payload)
            return None, None

        self.hjq_token = token
        self.pass_id = pass_id
        _LOGGER.info("%s 登录成功，会话已更新", self.tel)
        return self.hjq_token, self.pass_id

    async def get_video_auth(self, force: bool = False):
        """Return the video ``AuthorizationToken``.

        ``force=True`` throws away the cached session token as well, which is
        what makes this a *complete* re-login: refreshing only the video token
        while reusing a dead ``hjq_token`` can never succeed.
        """
        if self.auth and not force:
            return self.auth

        if force:
            self.hjq_token = None
            self.pass_id = None
            self.auth = None

        token, pass_id = await self.get_hjqtoken_passid(force=force)
        if not token or not pass_id:
            self.auth = None
            return None

        payload, status = await self._async_send(
            "POST",
            VIDEO_LOGIN_URL,
            {
                "HJQToken": token,
                "passId": pass_id,
                "userId": self.tel,
            },
            form=True,
            use_auth=False,
            nonce_suffix="abcde",
            retry_on_auth_error=False,
        )

        _LOGGER.debug("loginByHJQToken (status=%s): %s", status, payload)

        data = payload.get("data") if isinstance(payload, dict) else None
        auth = (data or {}).get("token") if isinstance(data, dict) else None
        if not auth:
            _LOGGER.error("%s 获取视频鉴权失败: %s", self.tel, payload)
            self.auth = None
            return None

        self.auth = auth
        self._auth_issued_at = time.time()
        _LOGGER.info("%s 视频鉴权已更新（下次主动刷新: %.0f 秒后）", self.tel, AUTH_REFRESH_INTERVAL)
        return self.auth

    async def async_reauth(self, full: bool = False):
        """Renew the video token, escalating to a full login only if needed.

        ``passwdLogin`` is rate limited: logging in with the account password
        again a few seconds after the config flow already did so gets rejected
        with ``1000001 请求过于频繁``.  Renewing therefore happens in two tiers:

        * light (default) -- keep ``hjq_token`` and exchange it for a fresh
          video token via ``loginByHJQToken``.  No password login, no risk of
          tripping the throttle, and it is enough whenever only the video token
          aged out.
        * full (``full=True``) -- drop everything and log in with the password,
          which is what a dead session cookie actually requires.
        """
        if not full:
            # Only the video token is stale; the session cookie is still good.
            self.auth = None
            self._auth_issued_at = 0.0
            try:
                auth = await self.get_video_auth()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("%s 会话换取视频鉴权失败: %s", self.tel, err)
                auth = None
            if auth:
                return auth
            _LOGGER.info("%s 会话可能已失效，改用账号密码重新登录", self.tel)

        try:
            return await self.get_video_auth(force=True)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("%s 重新登录失败: %s", self.tel, err)
            self._clear_credentials()
            return None

    async def _async_renew_credentials(self) -> bool:
        """Re-login behind a lock, reusing a concurrent caller's result.

        When several cameras are refreshed at once they all hit 401 together.
        Only the first caller logs in; the others detect that the credential
        generation moved while they waited and reuse that fresh token instead
        of logging in again.
        """
        generation = self._generation
        async with self._lock_for_renew:
            if self._generation != generation and self.auth:
                _LOGGER.debug("复用并发任务已完成的重新登录结果")
                return True
            if not await self.async_reauth():
                return False
            self._generation += 1
            return True

    async def get_api_key(self):
        """Exchange the session token for an ``andlink`` API key.

        Previously this method sent the request, logged the body and then fell
        off the end of the function, so the ``API_KEY`` credential layer was
        never actually implemented.
        """
        token, _pass_id = await self.get_hjqtoken_passid()
        if not token:
            return None

        headers = {"API_KEY": token + API_KEY_SUFFIX}
        try:
            connector = aiohttp.TCPConnector(ssl=False)
            async with aiohttp.ClientSession(
                connector=connector, timeout=REQUEST_TIMEOUT
            ) as client:
                resp = await client.get(API_KEY_URL, headers=headers)
                payload, status = await self._async_read_payload(resp)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("loginByApp 请求失败: %s", err)
            return None

        _LOGGER.debug("loginByApp (status=%s): %s", status, payload)
        if isinstance(payload, dict) and payload.get("resultCode") == 0:
            return payload.get("key") or None

        _LOGGER.warning("loginByApp 未返回 API key: %s", payload)
        return None

    # ------------------------------------------------------------------
    # signed video API
    # ------------------------------------------------------------------
    @staticmethod
    def _video_headers(jwt=None, auth=None, form: bool = False) -> dict:
        headers = {
            "AppName": "hejiaqin",
            "DeviceId": "abc",
            "Version": "6.11.1",
            "DeviceType": "ANDROID",
        }
        if auth:
            headers["AuthorizationToken"] = auth
        if jwt:
            headers["AuthorizationJwtoken"] = jwt
        if form:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        return headers

    async def _async_send(
        self,
        method: str,
        api: str,
        base_params=None,
        *,
        jwt=None,
        form: bool = False,
        use_auth: bool = True,
        nonce_suffix: str = "hjq01",
        with_request_time: bool = False,
        retry_on_auth_error: bool = True,
    ):
        """Sign, send and (once) retry a video API call after a re-login.

        Returns ``(payload, status)``.  Raises :class:`HJQAuthError` when the
        token is still rejected after a fresh login.  When
        ``retry_on_auth_error`` is False the raw payload is returned instead,
        which is needed by the login call itself to avoid recursion.
        """
        if use_auth and self._auth_needs_refresh():
            await self._async_renew_credentials()

        last_payload = None
        last_status = 0

        for attempt in (0, 1):
            ts = str(int(time.time() * 1000))
            params = dict(base_params or {})
            params["nonce"] = ts + nonce_suffix
            params["time"] = ts
            if with_request_time:
                params["requestTime"] = ts
            params["sign"] = self.get_video_sign(params, api)

            headers = self._video_headers(
                jwt=jwt if use_auth else None,
                auth=self.auth if use_auth else None,
                form=form,
            )

            try:
                async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as client:
                    if method == "POST":
                        body = urllib.parse.urlencode(params)
                        resp = await client.post(api, data=body, headers=headers)
                    else:
                        resp = await client.get(api, params=params, headers=headers)
                    payload, status = await self._async_read_payload(resp)
            except Exception as err:  # noqa: BLE001
                if attempt == 1:
                    raise
                _LOGGER.debug("请求 %s 失败，重试一次: %s", api, err)
                await asyncio.sleep(1)
                continue

            _LOGGER.debug("%s (status=%s): %s", api, status, payload)
            last_payload, last_status = payload, status

            if not self._payload_is_auth_error(payload, status):
                return payload, status

            if not retry_on_auth_error:
                return payload, status

            if attempt == 1:
                break

            _LOGGER.warning("鉴权失效 (status=%s, %s)，重新登录后重试", status, payload)
            if not await self._async_renew_credentials():
                # A login storm would be worse than failing this one request.
                break

        raise HJQAuthError(
            f"auth failed for {api}: {last_payload}", status=last_status or 401
        )

    # ------------------------------------------------------------------
    # public endpoints
    # ------------------------------------------------------------------
    async def get_camera_info(self):
        """Return the bound camera list, or ``None`` on failure.

        The expired-token branch used to be unreachable: an expired response
        normally carries no ``data`` key, and the function returned ``None``
        before it ever looked at ``msg``.  Detection now happens inside
        :meth:`_async_send`, before any ``data`` check.
        """
        payload, status = await self._async_send(
            "GET",
            CAMERA_LIST_URL,
            {"number": "100", "page": "1", "user_id": self.tel},
            nonce_suffix="m5kjt",
        )

        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("list", "records", "rows"):
                if isinstance(data.get(key), list):
                    return data[key]
            return None

        if not self._payload_ok(payload):
            _LOGGER.warning("queryList 返回异常 (status=%s): %s", status, payload)
        return None

    async def get_live_addr(self, base_url, jwt, mac_id):
        """Return a freshly signed live address and remember its expiry."""
        payload, status = await self._async_send(
            "GET",
            base_url + "/dcs/device/getLiveAddress",
            {"macId": mac_id},
            jwt=jwt,
            nonce_suffix="gs08t",
            with_request_time=True,
        )

        data = payload.get("data") if isinstance(payload, dict) else None
        if not data:
            _LOGGER.warning("getLiveAddress 失败 (status=%s): %s", status, payload)
            self.live_expire = 0
            return None

        # 服务器返回的签名地址约 1 小时后失效，记录过期时间供实体提前续期
        self.live_expire = int(data.get("liveFlvExpire") or 0) or (
            int(time.time()) + LIVE_ADDR_FALLBACK_TTL
        )
        return data.get("flv") or data.get("liveFlv")

    async def keep_live_addr(self, base_url, jwt, mac_id):
        """Keep the live address alive for another interval."""
        payload, status = await self._async_send(
            "POST",
            base_url + "/dcs/device/keepOpenLiveAddress",
            {"macId": mac_id},
            jwt=jwt,
            form=True,
            nonce_suffix="gs08t",
        )
        if not self._payload_ok(payload):
            _LOGGER.debug("keepOpenLiveAddress 返回 (status=%s): %s", status, payload)
        return payload

    async def get_device_info(self, base_url, jwt, mac_id):
        """Return the device detail payload or ``None``.

        Used to index ``["data"]`` directly, which raised ``KeyError`` on any
        error response and aborted entity creation.
        """
        payload, status = await self._async_send(
            "GET",
            base_url + "/dcs/device/fullInfo",
            {"macId": mac_id},
            jwt=jwt,
            nonce_suffix="gs08t",
        )

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or not data:
            _LOGGER.warning("fullInfo 未返回设备信息 (status=%s): %s", status, payload)
            return None
        return data

    # ------------------------------------------------------------------
    # crypto helpers
    # ------------------------------------------------------------------
    @staticmethod
    def get_md5(value):
        md5_hash = hashlib.md5()
        md5_hash.update(value.encode("utf-8"))
        return md5_hash.hexdigest()

    @staticmethod
    def get_sha1(value):
        sha1_hash = hashlib.sha1()
        sha1_hash.update(value.encode("utf-8"))
        return sha1_hash.hexdigest()

    @staticmethod
    def get_video_sign(body, api):
        secret_key = VIDEO_SIGN_SECRET
        s = ""
        for k in sorted(body):
            s += k + str(body[k])
        path = urllib.parse.urlparse(api).path
        s += path + secret_key
        return HJQApi.get_md5(s)
